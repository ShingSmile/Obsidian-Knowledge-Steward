"""互链取舍（W13）：四条规则之后，把一篇新笔记留下的互链整篇交给强模型再挑一次。

只留“有方向、说得出点过去得到什么”的；留下的每条带一句话（`LinkVerdict.sentence`，放进条目现有的
`reason` 字段），没留的由调用方不建条目、只记数。标准和输出格式在提示词 `prompts/link_select_v1.md` 里，
设计见 W13 卡“任务方案与取舍”第 3–5 节。

- 提示词有两版（E3c）：这一次调用带思考时用 `link_select_v1`（和以前逐字节相同）；关掉思考时用
  `link_select_v2`（标准不变，输出里每个候选先写依据、再给结论，见 `prompts/link_select_v2.md`）。
- 调用只走 `app.relations.llm.chat`（和判断同一个入口，每一次 HTTP 尝试都自动进账本）。账本行的 `system`
  写 `"B"`（`UsageRecord.system` 的取值是 relation 模块定死的几种），`prompt_version` 写实际用的那一版
  （`link_select_v1` / `link_select_v2`），这一步的费用靠提示词版本单独数出来。
- 正文长度上限和判断器材料包同一个常量（`app.relations.materials._V2_SECTION_MAX_CHARS`）：取舍看到的
  不比判断看到的多，也不少。
- 重试（总共最多两次）：回复到了但不是合格的结果（不是 JSON、形状不对、带 `truncated` 标记）→ 再调一次，还不行
  就 `failed`；请求本身失败（`chat()` 返回 `usage.status == "failed"`，它内部已经重试过）→ 不再调，直接 `failed`。
  第二次怎么问（E3d）：第一次带思考、回复被截断（`truncated`）→ 关掉思考、换成 `link_select_v2` 问（带思考写满了
  输出上限的，原样再问多半还是写不完）；别的情况（没被截断的不合格回复、第一次本来就不带思考）→ 同样的消息原样再问。
  账本行的版本号、轨迹里的消息都是那一次实际用的。
- 本模块不吞意料之外的异常；线上分析（`analyze._Run`）把取舍里的任何异常都当成失败，退回规则版。
- 思考（E3a）：`select_links(thinking="disabled")` 只让这一次调用关掉思考；线上开关是 `KS_RELATION_LINK_SELECT_THINKING`
  （在 `analyze` 的入口检查里读），检查脚本是 `--thinking off`。默认（None）请求和以前逐字节相同；关掉思考时
  系统消息和版本号换成 v2（E3c）。
- 每次尝试往 `<out_dir>/traces.jsonl` 追加一行（完整消息和原始回复，含原文），字段照
  `app.relations.judges.single_call._append_trace`，`"system"` 写 `"link_select"`。
- 判断缓存（E4a）：`select_links(cache=..., cache_not_before=...)` 原样传给 `chat()`；回复是合格的取舍结果时才写进
  缓存（`judge_cache.remember`），不合格的、请求失败的都不写。例外（E3d）：第一次带思考、被截断的那条回复也写
  （`remember(..., even_without_text=True)`，没有文字的也写）——它说明这条请求在这个输出上限下写不完，下次同样的
  输入两次都命中（第一次拿到“写不完”，跟着走到不带思考的那一问），一次模型都不调；第二次（不带思考）被截断的照旧不写。
  不给缓存（默认）时什么都不写，重试规则一样。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import json
from pathlib import Path
from typing import Any, Literal

from app.relations.judge_cache import JudgeCache, remember
from app.relations.judges.single_call import _coerce_candidate_number, _strip_code_fence
from app.relations.ledger import Ledger
from app.relations.llm import THINKING_DISABLED, ChatModelConfig, ChatResult, chat
from app.relations.materials import _V2_SECTION_MAX_CHARS


# 带思考时的提示词版本（W13 起一直是它）；关掉思考时用 `PROMPT_VERSION_NO_THINKING`（E3c）。
PROMPT_VERSION = "link_select_v1"
PROMPT_VERSION_NO_THINKING = "link_select_v2"
LEDGER_SYSTEM = "B"
TRACE_SYSTEM = "link_select"
PREFIX_FROM_NEW = "读这一节时："
PREFIX_FROM_OLD = "读旧笔记那一节时："
GAIN_MAX_CHARS = 200

PROMPT_DIR = Path(__file__).parent / "prompts"
PROMPT_PATHS: dict[str, Path] = {
    version: PROMPT_DIR / f"{version}.md" for version in (PROMPT_VERSION, PROMPT_VERSION_NO_THINKING)
}
PROMPT_PATH = PROMPT_PATHS[PROMPT_VERSION]
TRACES_FILENAME = "traces.jsonl"
SECTION_MAX_CHARS = _V2_SECTION_MAX_CHARS
STATUS_OK = "ok"
STATUS_FAILED = "failed"
GAP_SIDES = ("new", "old")
NO_HEADING = "（开头部分）"
_MAX_ATTEMPTS = 2  # 一次，加上“回复不合格再调一次”（E3d：带思考写不完时这一次换成不带思考、v2）


# ---------------------------------------------------------------- 类型


@dataclass(frozen=True)
class LinkToSelect:
    """一条待取舍的互链：新章节和旧章节的位置、正文（正文是完整的，截断在 `build_user_message` 里做）。"""

    new_note_path: str
    new_heading_path: str | None
    new_text: str
    old_note_path: str
    old_heading_path: str | None
    old_text: str


@dataclass(frozen=True)
class LinkVerdict:
    """一条互链的结论。`gap_side`：缺东西的是哪一段（`"new"` / `"old"`）；`gain`：清理过的那句话。
    不留时两者都是 None。"""

    keep: bool
    gap_side: str | None
    gain: str | None

    @property
    def sentence(self) -> str | None:
        """放进条目 `reason` 的一句话：方向前缀 + `gain`；不留时为 None。"""
        if not self.keep or self.gain is None:
            return None
        prefix = PREFIX_FROM_NEW if self.gap_side == "new" else PREFIX_FROM_OLD
        return prefix + self.gain


@dataclass(frozen=True)
class LinkSelection:
    """一次取舍的结果。`verdicts` 和输入一一对应（同样的顺序）；`failed` 时为空元组。
    `call_ids` 是这次取舍的每一次 `chat()` 返回的调用号（账本行号，按尝试顺序）。"""

    status: str
    verdicts: tuple[LinkVerdict, ...]
    call_ids: tuple[str, ...]


_DROP = LinkVerdict(keep=False, gap_side=None, gain=None)


# ---------------------------------------------------------------- 提示词、user 段


def prompt_version_for(thinking: Literal["disabled"] | None) -> str:
    """这一次调用的思考设置（`ChatModelConfig.thinking`）→ 用哪一版提示词：关掉思考用 v2，其余用 v1。"""
    return PROMPT_VERSION_NO_THINKING if thinking == THINKING_DISABLED else PROMPT_VERSION


def load_prompt(version: str = PROMPT_VERSION) -> str:
    return PROMPT_PATHS[version].read_text(encoding="utf-8")


def _section_key(link: LinkToSelect) -> tuple[str, str | None, str]:
    return (link.new_note_path, link.new_heading_path, link.new_text)


def display_order(links: Sequence[LinkToSelect]) -> list[int]:
    """user 段里候选的出现顺序：按新章节分组（组按输入里第一次出现的顺序），组内按输入顺序。
    返回输入下标的列表，第 k 个元素是「候选 k+1」对应的输入下标。"""
    groups: dict[tuple[str, str | None, str], list[int]] = {}
    for index, link in enumerate(links):
        groups.setdefault(_section_key(link), []).append(index)
    return [index for indices in groups.values() for index in indices]


def _shown(text: str) -> tuple[str, str]:
    """（给模型看的正文，截断标注）。写法照 `single_call._truncation_note`：按长度判断，截了才标。"""
    if len(text) > SECTION_MAX_CHARS:
        return text[:SECTION_MAX_CHARS], f"（已截断：原文共 {len(text)} 字，这里只有前 {SECTION_MAX_CHARS} 字）"
    return text, ""


def build_user_message(links: Sequence[LinkToSelect]) -> str:
    """一篇新笔记的全部待取舍互链 → 一条 user 消息（`links` 不能为空，要属于同一篇新笔记）。

    开头是新笔记的路径；按新章节分组（`display_order`），每组先给新章节的位置和正文，再给它的候选；候选全篇统一
    从 1 编号，给所在笔记的路径、章节位置、正文。不放判断器的理由和把握。"""
    if not links:
        raise ValueError("build_user_message requires at least one link")
    if len({link.new_note_path for link in links}) != 1:
        raise ValueError("build_user_message: links 必须属于同一篇新笔记")
    order = display_order(links)
    blocks = [f"新笔记：{links[0].new_note_path}"]
    blocks.append(f"下面共 {len(links)} 个候选，编号 1 到 {len(links)}。")
    current: tuple[str, str | None, str] | None = None
    section_number = 0
    for number, index in enumerate(order, start=1):
        link = links[index]
        if _section_key(link) != current:
            current = _section_key(link)
            section_number += 1
            text, note = _shown(link.new_text)
            blocks.append(
                "\n".join(
                    [
                        f"# 新章节 {section_number}",
                        f"- 章节位置：{link.new_heading_path or NO_HEADING}",
                        f"- 正文{note}：",
                        text,
                    ]
                )
            )
        text, note = _shown(link.old_text)
        blocks.append(
            "\n".join(
                [
                    f"## 候选 {number}",
                    f"- 所在笔记：{link.old_note_path}",
                    f"- 章节位置：{link.old_heading_path or NO_HEADING}",
                    f"- 正文{note}：",
                    text,
                ]
            )
        )
    blocks.append(f"请对以上 {len(links)} 个候选逐一决定留还是不留，按 system 段的输出格式只输出 json。")
    return "\n\n".join(blocks)


# ---------------------------------------------------------------- 解析


def clean_gain(value: Any) -> str | None:
    """连续空白（含换行）并成一个空格、去掉首尾空白；超过 `GAIN_MAX_CHARS` 字截断并加 `…`。
    不是字符串、或清理后为空，返回 None。"""
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    if len(cleaned) > GAIN_MAX_CHARS:
        cleaned = cleaned[:GAIN_MAX_CHARS] + "…"
    return cleaned


def _verdict_from_entry(entry: dict[str, Any]) -> LinkVerdict:
    # 两条标准都满足才留：`keep` 必须是 JSON 的 true，方向认得出，那句话不为空；缺一条就不留。
    if entry.get("keep") is not True:
        return _DROP
    gap_side = entry.get("from")
    if gap_side not in GAP_SIDES:
        return _DROP
    gain = clean_gain(entry.get("gain"))
    if gain is None:
        return _DROP
    return LinkVerdict(keep=True, gap_side=gap_side, gain=gain)


def parse_decisions(text: str, count: int) -> tuple[LinkVerdict, ...] | None:
    """模型回复 → 「候选 1」到「候选 count」的结论（按编号，不是按输入顺序）。纯函数。

    不是 JSON、不是 `{"decisions": [...]}` 时返回 None（调用方当成不合格的回复）。编号认整数和纯数字的字符串；
    同一个编号出现几次用第一次；没出现的编号、范围外的编号对应的候选都算不留。"""
    if not isinstance(text, str):
        return None
    try:
        payload = json.loads(_strip_code_fence(text))
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("decisions"), list):
        return None
    first: dict[int, dict[str, Any]] = {}
    for entry in payload["decisions"]:
        if not isinstance(entry, dict):
            continue
        number = _coerce_candidate_number(entry.get("candidate"))
        if number is None or not 1 <= number <= count or number in first:
            continue
        first[number] = entry
    return tuple(
        _verdict_from_entry(first[number]) if number in first else _DROP for number in range(1, count + 1)
    )


# ---------------------------------------------------------------- 调用


def select_links(
    links: Sequence[LinkToSelect],
    *,
    chat_config: ChatModelConfig,
    ledger: Ledger,
    run_id: str,
    new_note_key: str,
    out_dir: Path,
    thinking: Literal["disabled"] | None = None,
    cache: JudgeCache | None = None,
    cache_not_before: datetime | None = None,
) -> LinkSelection:
    """整篇一次调用，返回和 `links` 一一对应的结论。`links` 为空时不调用，返回 ok 和空元组。

    `thinking`（E3a）：`"disabled"` 时只有这一次取舍的调用关掉思考（`chat_config` 本身不变，别的调用不受影响）；
    None（默认）照 `chat_config` 原样发，请求和以前逐字节相同。提示词（E3c）跟着这一次调用实际的思考设置走：
    关掉思考用 `link_select_v2`，带思考用 `link_select_v1`；账本行的版本号是实际用的那一版，轨迹里的消息是那一版的原文。

    重试（最多两次）：回复不合格时再调一次；请求本身失败不再调。第二次（E3d）：第一次带思考、回复被截断时关掉思考、
    换成 `link_select_v2`（user 段不变）；别的不合格回复、第一次本来就不带思考时，同样的消息原样再问。

    `cache` / `cache_not_before`（E4a）：原样传给每一次 `chat()`；合格的回复写进 `cache`，第一次带思考、被截断的
    那条回复也写（E3d，没有文字也写）。None（默认）时不走缓存，重试规则不变。"""
    links = list(links)
    if not links:
        return LinkSelection(status=STATUS_OK, verdicts=(), call_ids=())
    if thinking is not None:
        chat_config = replace(chat_config, thinking=thinking)
    prompt_version = prompt_version_for(chat_config.thinking)
    order = display_order(links)
    user_message = build_user_message(links)
    messages = _messages(prompt_version, user_message)
    call_ids: list[str] = []
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        result = chat(
            messages,
            config=chat_config,
            ledger=ledger,
            run_id=run_id,
            system=LEDGER_SYSTEM,
            new_note_key=new_note_key,
            prompt_version=prompt_version,
            cache=cache,
            cache_not_before=cache_not_before,
        )
        call_ids.append(result.usage.call_id)
        by_number = _usable_decisions(result, len(links))
        _append_trace(
            out_dir,
            run_id=run_id,
            new_note_key=new_note_key,
            attempt=attempt,
            messages=messages,
            result=result,
            parsed=None if by_number is None else [asdict(verdict) for verdict in by_number],
        )
        if result.usage.status != "ok":
            break  # 请求本身失败：chat() 已经按自己的规则重试过，不再调
        if by_number is not None:
            remember(cache, result)  # E4a：合格的取舍结果才写进缓存
            verdicts: list[LinkVerdict] = [_DROP] * len(links)
            for position, index in enumerate(order):
                verdicts[index] = by_number[position]
            return LinkSelection(status=STATUS_OK, verdicts=tuple(verdicts), call_ids=tuple(call_ids))
        if attempt == 1 and chat_config.thinking != THINKING_DISABLED and "truncated" in result.flags:
            # E3d：带思考写不完。记下“这条请求写不完”（常常没有文字），第二次关掉思考、换 v2 问，不原样重问。
            remember(cache, result, even_without_text=True)
            chat_config = replace(chat_config, thinking=THINKING_DISABLED)
            prompt_version = prompt_version_for(chat_config.thinking)
            messages = _messages(prompt_version, user_message)
    return LinkSelection(status=STATUS_FAILED, verdicts=(), call_ids=tuple(call_ids))


def _messages(prompt_version: str, user_message: str) -> list[dict[str, object]]:
    """一次取舍调用的消息：那一版提示词的原文作 system，`build_user_message` 的结果作 user。"""
    return [
        {"role": "system", "content": load_prompt(prompt_version)},
        {"role": "user", "content": user_message},
    ]


def _usable_decisions(result: ChatResult, count: int) -> tuple[LinkVerdict, ...] | None:
    """回复能不能当成取舍结果：请求成功、没被截断、有文本、`parse_decisions` 认得出。"""
    if result.usage.status != "ok" or result.text is None or "truncated" in result.flags:
        return None
    return parse_decisions(result.text, count)


def _append_trace(
    out_dir: Path,
    *,
    run_id: str,
    new_note_key: str,
    attempt: int,
    messages: list[dict[str, object]],
    result: ChatResult,
    parsed: list[dict[str, Any]] | None,
) -> None:
    """往 `<out_dir>/traces.jsonl` 追加一行，字段照 `single_call._append_trace`（普通 JSON 行）。
    `parsed` 是按候选编号排的结论（不合格时为 None）。"""
    path = Path(out_dir) / TRACES_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id,
        "system": TRACE_SYSTEM,
        "new_note_key": new_note_key,
        "attempt": attempt,
        "call_id": result.usage.call_id,
        "status": result.usage.status,
        "flags": list(result.flags),
        "messages": messages,
        "raw_response": result.text,
        "parsed": parsed,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str))
        handle.write("\n")
