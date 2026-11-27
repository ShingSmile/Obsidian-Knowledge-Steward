"""B: one strong-model call per new note, over all its candidates (T08).

The prompt is ``judges/prompts/b_v1.md`` -- fixed, Chinese, loaded once and
sent verbatim as the *system* message so provider-side prefix caching can
key off it (design doc §6.6: "提示词的开头部分保持不变"); the per-call new
note + candidates material goes in the *user* message. See the task card
(``.handover/modules/relation/tasks/T08-判断器A1A2B.md``) for the exact
output JSON contract parsed here.

Retry policy: one :func:`~app.relations.llm.chat` call; if its text cannot
be trusted as our judge JSON (bad JSON, wrong shape, or a truncated
completion), retry once with the same messages. If the retry also fails to
parse, every candidate of that note is recorded as ``relation=none,
status=failed`` -- the ledger still has a row for each HTTP attempt, since
``chat()`` records those itself regardless of outcome.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from app.relations.contracts import CandidatePair, Evidence, PairJudgment, Relation, Segment
from app.relations.judges.base import RunContext
from app.relations.llm import ChatResult, chat

PROMPT_VERSION = "b_v1"
# Public (no leading underscore): run_judges.py hashes this file into the
# run manifest's ``inputs`` (2026-11-27 审查补充: "inputs 记 pairs 文件和提
# 示词文件的哈希" -- numbers must be traceable to the exact prompt version).
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "b_v1.md"
_MAX_ATTEMPTS = 2  # one call, plus "坏 JSON 重试一次" (task card).
_VALID_EVIDENCE_SOURCES = ("new", "candidate")


def _load_prompt(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _tag_list(values: list[str]) -> str:
    return "、".join(values) if values else "（无）"


def _format_recall_reason(pair: CandidatePair) -> str:
    if not pair.recall.channels:
        return "（无召回信息）"
    return "；".join(
        f"{hit.channel} 第{hit.rank}名（分数 {hit.score:.3g}）" for hit in pair.recall.channels
    )


def _format_segment(index: int, segment: Segment) -> str:
    source_label = "新笔记" if segment.source == "new" else "候选笔记"
    heading = segment.heading_path or "（无标题路径）"
    return (
        f"  [{index}] 来源：{source_label}｜位置：{heading}｜"
        f"第 {segment.start_line}-{segment.end_line} 行\n  {segment.text}"
    )


def _format_new_note_block(pair: CandidatePair) -> str:
    note = pair.new_note
    truncated = "（已截断）" if pair.materials.new_note_truncated else ""
    lines = [
        "# 新笔记",
        f"- 标题：{note.title}",
        f"- 路径：{note.path}",
        f"- 文件夹：{note.folder}",
        f"- 入库时间：{note.first_add_time.isoformat()}",
        f"- 标签：{_tag_list(note.tags)}",
        f"- 别名：{_tag_list(note.aliases)}",
        f"- 正文{truncated}：",
        pair.materials.new_note_text,
    ]
    return "\n".join(lines)


def _format_candidate_block(number: int, pair: CandidatePair) -> str:
    candidate = pair.candidate
    lines = [
        f"## 候选 {number}",
        f"- 标题：{candidate.title}",
        f"- 路径：{candidate.path}",
        f"- 文件夹：{candidate.folder}",
        f"- 入库时间：{candidate.first_add_time.isoformat()}",
        f"- 标签：{_tag_list(candidate.tags)}",
        f"- 别名：{_tag_list(candidate.aliases)}",
        f"- 召回原因：{_format_recall_reason(pair)}",
        "- 摘要：",
        pair.materials.candidate_summary,
    ]
    if pair.materials.candidate_segments:
        lines.append("- 相关段落：")
        lines.extend(
            _format_segment(idx, segment)
            for idx, segment in enumerate(pair.materials.candidate_segments, start=1)
        )
    return "\n".join(lines)


def build_user_message(pairs: list[CandidatePair]) -> str:
    """Build the one user-turn message for one new note's whole candidate set.

    ``pairs`` must be non-empty and share one ``new_note``: candidates are
    numbered 1..len(pairs) in the given order, which is also the "candidate"
    numbering the model is asked to answer against.
    """
    if not pairs:
        raise ValueError("build_user_message requires at least one pair")

    blocks = [_format_new_note_block(pairs[0])]
    blocks.append(f"# 候选笔记（共 {len(pairs)} 个，编号 1 到 {len(pairs)}）")
    blocks.extend(_format_candidate_block(number, pair) for number, pair in enumerate(pairs, start=1))
    blocks.append(f"请对以上 {len(pairs)} 个候选逐一判断，按 system 段的输出格式给出 json。")
    return "\n\n".join(blocks)


def _materials_text_for_source(pair: CandidatePair, source: str) -> str:
    """The exact text this pair gave the model for ``source`` ("new" or
    "candidate") -- the only text an ``Evidence.quote`` for that source is
    allowed to be a verbatim substring of.

    Mirrors what ``_format_new_note_block``/``_format_candidate_block``
    actually put in the user message: "candidate"-tagged segments count
    for "candidate" (even though they are rendered inside the candidate
    block, not a separate location), and "new"-tagged segments (relevant
    excerpts of the new note picked for *this* candidate) count for "new".
    """
    if source == "new":
        parts = [pair.materials.new_note_text]
        parts.extend(
            segment.text for segment in pair.materials.candidate_segments if segment.source == "new"
        )
        return "\n".join(parts)
    if source == "candidate":
        parts = [pair.materials.candidate_summary]
        parts.extend(
            segment.text
            for segment in pair.materials.candidate_segments
            if segment.source == "candidate"
        )
        return "\n".join(parts)
    return ""


def _locate_quote(source: str, quote: str, pair: CandidatePair) -> str:
    """Best-effort human-readable location for a verified quote.

    The output JSON contract has no location field, but
    ``Evidence.location`` is required; this falls back to a coarse label
    when the quote cannot be pinned to one segment.
    """
    if source == "new":
        for segment in pair.materials.candidate_segments:
            if segment.source == "new" and quote in segment.text:
                heading = segment.heading_path or "正文"
                return f"new:{heading}:L{segment.start_line}-{segment.end_line}"
        if quote in pair.materials.new_note_text:
            return "new:正文"
        return "new"
    if source == "candidate":
        for segment in pair.materials.candidate_segments:
            if segment.source == "candidate" and quote in segment.text:
                heading = segment.heading_path or "正文"
                return f"candidate:{heading}:L{segment.start_line}-{segment.end_line}"
        if quote in pair.materials.candidate_summary:
            return "candidate:摘要"
        return "candidate"
    return ""


def _verify_evidence_item(source: str, quote: str, pair: CandidatePair) -> bool:
    if source not in _VALID_EVIDENCE_SOURCES or not quote:
        return False
    return quote in _materials_text_for_source(pair, source)


def _strip_code_fence(text: str) -> str:
    """Defensive only: json_mode should already stop the model from
    wrapping its output in a markdown fence, but stripping one costs
    nothing and avoids an avoidable retry if a provider ever slips.
    """
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _parse_structured_response(result: ChatResult) -> dict[str, Any] | None:
    """``None`` whenever the response cannot be trusted as our judge JSON:
    the HTTP attempt itself failed, the completion was cut off (the
    ``"truncated"`` flag), the text is not valid JSON, or it parses but is
    not ``{"judgments": [...]}``-shaped. All four count as "坏 JSON" for the
    retry-once policy (task card).
    """
    if result.usage.status != "ok" or result.text is None:
        return None
    if "truncated" in result.flags:
        return None
    try:
        payload = json.loads(_strip_code_fence(result.text))
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if not isinstance(payload.get("judgments"), list):
        return None
    return payload


def _coerce_candidate_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _entries_by_candidate_number(payload: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    by_number: dict[int, list[dict[str, Any]]] = {}
    for entry in payload.get("judgments", []):
        if not isinstance(entry, dict):
            continue
        number = _coerce_candidate_number(entry.get("candidate"))
        if number is None:
            continue
        by_number.setdefault(number, []).append(entry)
    return by_number


def _coerce_confidence(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


def _build_evidence(raw_evidence: Any, pair: CandidatePair) -> tuple[list[Evidence], bool]:
    items: list[Evidence] = []
    any_unverified = False
    for raw_item in raw_evidence or []:
        if not isinstance(raw_item, dict):
            continue
        source = raw_item.get("source")
        quote = raw_item.get("quote")
        if not isinstance(source, str) or not isinstance(quote, str) or not quote:
            continue
        verified = _verify_evidence_item(source, quote, pair)
        if not verified:
            any_unverified = True
        items.append(
            Evidence(
                source=source,
                quote=quote,
                location=_locate_quote(source, quote, pair) if verified else "",
                verified=verified,
            )
        )
    return items, any_unverified


def _judgment_from_entry(
    entry: dict[str, Any],
    pair: CandidatePair,
    *,
    ctx: RunContext,
    call_ids: list[str],
    flags: list[str],
) -> PairJudgment:
    relation_value = entry.get("relation")
    try:
        relation = Relation(relation_value)
    except ValueError:
        relation = Relation.NONE
        flags = [*flags, "invalid_relation_in_output"]

    evidence, any_unverified = _build_evidence(entry.get("evidence"), pair)
    if any_unverified:
        flags = [*flags, "evidence_unverified"]

    reason = entry.get("reason")
    if not isinstance(reason, str):
        reason = None

    return PairJudgment(
        run_id=ctx.run_id,
        system="B",
        pair_id=pair.pair_id,
        new_note_key=pair.new_note.note_key,
        relation=relation,
        confidence=_coerce_confidence(entry.get("confidence")),
        evidence=evidence,
        call_ids=list(call_ids),
        status="ok",
        flags=flags,
        reason=reason,
    )


def _missing_judgment(pair: CandidatePair, ctx: RunContext, call_ids: list[str]) -> PairJudgment:
    return PairJudgment(
        run_id=ctx.run_id,
        system="B",
        pair_id=pair.pair_id,
        new_note_key=pair.new_note.note_key,
        relation=Relation.NONE,
        confidence=None,
        call_ids=list(call_ids),
        status="ok",
        flags=["missing_in_output"],
    )


def _judgments_from_payload(
    payload: dict[str, Any],
    pairs: list[CandidatePair],
    ctx: RunContext,
    call_ids: list[str],
) -> list[PairJudgment]:
    by_number = _entries_by_candidate_number(payload)
    judgments: list[PairJudgment] = []
    for number, pair in enumerate(pairs, start=1):
        entries = by_number.get(number)
        if not entries:
            judgments.append(_missing_judgment(pair, ctx, call_ids))
            continue
        flags = ["duplicate_in_output"] if len(entries) > 1 else []
        judgments.append(_judgment_from_entry(entries[0], pair, ctx=ctx, call_ids=call_ids, flags=flags))
    return judgments


def _failed_judgments(pairs: list[CandidatePair], ctx: RunContext, call_ids: list[str]) -> list[PairJudgment]:
    return [
        PairJudgment(
            run_id=ctx.run_id,
            system="B",
            pair_id=pair.pair_id,
            new_note_key=pair.new_note.note_key,
            relation=Relation.NONE,
            confidence=None,
            call_ids=list(call_ids),
            status="failed",
            flags=["unparseable_response"],
        )
        for pair in pairs
    ]


def _append_trace(
    ctx: RunContext,
    *,
    new_note_key: str,
    attempt: int,
    messages: list[dict[str, object]],
    result: ChatResult,
    parsed: dict[str, Any] | None,
) -> None:
    """Append one line to ``traces.jsonl`` under ``ctx.out_dir`` (task card:
    "每次调用把完整 messages、原始回复、解析结果写 traces.jsonl").

    Not one of contracts.py's five formal pydantic data types (no ``Trace``
    model is defined there, and this task must not add one), so this is a
    plain JSON line rather than going through ``app.relations.jsonl``.
    """
    path = ctx.out_dir / "traces.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": ctx.run_id,
        "system": "B",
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


class BJudge:
    """Design doc §7.4's B: 调一次强模型，把所有候选的相关段落一起给它判。"""

    system: Literal["B"] = "B"

    def __init__(self, prompt_path: Path | None = None) -> None:
        self._system_prompt = _load_prompt(prompt_path or PROMPT_PATH)

    def judge_note(self, pairs: list[CandidatePair], ctx: RunContext) -> list[PairJudgment]:
        if not pairs:
            return []
        if ctx.chat_config is None:
            raise ValueError("BJudge.judge_note requires ctx.chat_config to be set")

        new_note_key = pairs[0].new_note.note_key
        messages: list[dict[str, object]] = [
            {"role": "system", "content": self._system_prompt},
            {"role": "user", "content": build_user_message(pairs)},
        ]

        call_ids: list[str] = []
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            result = chat(
                messages,
                config=ctx.chat_config,
                ledger=ctx.ledger,
                run_id=ctx.run_id,
                system="B",
                new_note_key=new_note_key,
                prompt_version=PROMPT_VERSION,
            )
            call_ids.append(result.usage.call_id)
            payload = _parse_structured_response(result)
            _append_trace(
                ctx,
                new_note_key=new_note_key,
                attempt=attempt,
                messages=messages,
                result=result,
                parsed=payload,
            )
            if payload is not None:
                return _judgments_from_payload(payload, pairs, ctx, call_ids)

        return _failed_judgments(pairs, ctx, call_ids)
