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
``chat()`` records those itself regardless of outcome. When
``RunContext.give_up_at`` is set (E2, live analysis only) it is passed to
``chat()``, and the second ask is skipped once it has passed (the note then
comes back failed the same way).

Judgment cache (E4a): ``RunContext.judge_cache`` / ``cache_not_before`` are
passed to ``chat()``; a reply is written into the cache only when it parsed
*and* every candidate of the unit got a usable judgment (no
:data:`UNJUDGED_FLAGS` flag), so a reply that left a candidate unjudged is
asked again next time instead of being replayed. Without a cache (every eval
script) nothing changes.
"""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import threading
import time
from typing import Any, Literal

from app.relations.contracts import CandidatePair, Evidence, PairJudgment, Relation, SectionRef, Segment
from app.relations.guide.schema import folder_in_scope as _folder_in_scope
from app.relations.guide.schema import load_guide, render_guide, validate_guide
from app.relations.judge_cache import remember
from app.relations.judges.base import RunContext, is_section_pair
from app.relations.llm import ChatResult, chat

PROMPT_VERSION = "b_v1"  # v1 (whole-note) default; kept for backwards compatibility.
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
# Prompt versions -> files. v1 data (whole-note pairs) uses b_v1, v2 data
# (section pairs, ``dataset_version == "replay-v2"``) uses b_v2 (T15). The two
# M3 hard sets ("revision-v1", "planted-v1"; T18) are section pairs with the
# same record shape as "replay-v2", so they use b_v2 too.
#
# E3a: b_v3 / bplus_v2 send the very same system prompt as b_v2 / bplus_v1
# (they point at the same files); the only difference is each candidate's
# "召回原因" line in the user message, which names only the channels that
# recalled it (see RECALL_REASON_FORMATS), without rank or score.
PROMPT_PATHS: dict[str, Path] = {
    "b_v1": PROMPT_DIR / "b_v1.md",
    "b_v2": PROMPT_DIR / "b_v2.md",
    "bplus_v1": PROMPT_DIR / "bplus_v1.md",  # B+ only (T22): b_v2 + vault-guide section.
    "b_v3": PROMPT_DIR / "b_v2.md",  # E3a: b_v2, recall reason = channels only.
    "bplus_v2": PROMPT_DIR / "bplus_v1.md",  # E3a: bplus_v1, recall reason = channels only.
}
BPLUS_PROMPT_VERSION = "bplus_v1"  # B+'s default
BPLUS_PROMPT_VERSIONS = frozenset({"bplus_v1", "bplus_v2"})  # the versions B+ (and only B+) judges with
DATASET_PROMPT_VERSION: dict[str, str] = {
    "replay-v1": "b_v1",
    "replay-v2": "b_v2",
    "revision-v1": "b_v2",
    "planted-v1": "b_v2",
    # M4a: the teacher's section pairs (judges/base.py TEACHER_DATASET_VERSIONS).
    "teacher-early-v1": "b_v2",
    "teacher-holdout-v1": "b_v2",
}
V2_DATASET = "replay-v2"
# Public (no leading underscore): run_judges.py hashes this file into the
# run manifest's ``inputs`` (2026-11-27 审查补充: "inputs 记 pairs 文件和提
# 示词文件的哈希" -- numbers must be traceable to the exact prompt version).
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "b_v1.md"
_MAX_ATTEMPTS = 2  # one call, plus "坏 JSON 重试一次" (task card).
_VALID_EVIDENCE_SOURCES = ("new", "candidate")
# A judgment with status "ok" that was not really judged: the model left the
# candidate out (``missing_in_output``) or gave a relation we do not know
# (``invalid_relation_in_output``, recorded as none). The live analysis makes
# no item for such a pair (``analyze.UNJUDGED_FLAGS`` is this set), and B
# does not cache a reply that produced one (E4a).
UNJUDGED_FLAGS = frozenset({"missing_in_output", "invalid_relation_in_output"})
# E2: the live analysis judges a note's sections on several threads that all
# append to one traces.jsonl; a trace line is far longer than one buffered
# write, so appends take this process-wide lock to keep each line whole.
_TRACE_LOCK = threading.Lock()

# --- vault guide (B+, T22) -------------------------------------------------
# validate_guide / load_guide / render_guide / _folder_in_scope live in
# app.relations.guide.schema (T21b) and are imported above; run_judges.py and
# the tests keep importing them from here.


def _rule_refs_from_entry(
    entry: dict[str, Any], pair: CandidatePair, guide_rules: dict[str, dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """``(rule_refs, extra flags)`` for one parsed B+ judgment entry."""
    raw = entry.get("rules")
    if not isinstance(raw, list):
        return [], ["rules_missing_in_output"]
    refs: list[str] = []
    flags: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in guide_rules:
            if "unknown_rule_ref" not in flags:
                flags.append("unknown_rule_ref")
            continue
        if item in refs:
            continue
        refs.append(item)
        rule = guide_rules[item]
        if not (
            _folder_in_scope(pair.new_note.folder, rule["new_scope"])
            and _folder_in_scope(pair.candidate.folder, rule["old_scope"])
        ) and "rule_scope_mismatch" not in flags:
            flags.append("rule_scope_mismatch")
    return refs, flags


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


def _format_recall_channels(pair: CandidatePair) -> str:
    """E3a's recall reason: only which channels recalled the candidate, in
    ``pair.recall.channels`` order, joined with "、" -- no rank, no score."""
    if not pair.recall.channels:
        return "（无召回信息）"
    return "、".join(hit.channel for hit in pair.recall.channels)


RecallReasonFormat = Callable[[CandidatePair], str]
# Prompt version -> how the user message writes each candidate's recall
# reason. A version not listed here (a caller's own prompt_path) gets the
# original ranked form.
RECALL_REASON_FORMATS: dict[str, RecallReasonFormat] = {
    "b_v1": _format_recall_reason,
    "b_v2": _format_recall_reason,
    "bplus_v1": _format_recall_reason,
    "b_v3": _format_recall_channels,
    "bplus_v2": _format_recall_channels,
}


def recall_reason_format(prompt_version: str | None) -> RecallReasonFormat:
    """The recall-reason writer of ``prompt_version`` (``None`` or an unlisted version: the original one)."""
    if prompt_version is None:
        return _format_recall_reason
    return RECALL_REASON_FORMATS.get(prompt_version, _format_recall_reason)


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


def is_v2_pair(pair: CandidatePair) -> bool:
    """Section pair (v2 user message, v2 evidence check)? See
    :func:`app.relations.judges.base.is_section_pair` (W6b: ``replay-v2`` /
    ``live-v2``, or both section fields set; unchanged for every frozen pair)."""
    return is_section_pair(pair)


def _require_v2_materials(pair: CandidatePair) -> None:
    """A v2 pair must carry the full section-pair material pack; B v2 reads
    nothing else (no ``NoteVersion.content``, no ``SectionRef.text`` -- C will
    read the very same pack, so B/C comparisons stay fair)."""
    if pair.new_section is None or pair.candidate_section is None:
        raise ValueError(f"{pair.pair_id}: replay-v2 pair 缺少 new_section / candidate_section")
    if pair.materials.new_outline is None:
        raise ValueError(f"{pair.pair_id}: replay-v2 pair 的 materials.new_outline 缺失")
    if len(pair.materials.candidate_segments) != 1:
        raise ValueError(
            f"{pair.pair_id}: replay-v2 pair 的 materials.candidate_segments 必须恰好 1 段"
            f"（实际 {len(pair.materials.candidate_segments)}）"
        )


def _truncation_note(shown_text: str, section: SectionRef | None, *, flagged: bool = False) -> str:
    """``"（已截断：…）"`` when the material pack holds less than the whole section.

    Decided from the section's recorded length (a number) alone, never from
    its text: B still reads nothing beyond the material pack, but it is told
    when that pack stops short, so a 1500-character prefix is not mistaken
    for the whole section. ``flagged`` covers a pack that says it was cut
    without the section length to prove it.
    """
    if section is not None and section.char_count > len(shown_text):
        return f"（已截断：原文共 {section.char_count} 字，这里只有前 {len(shown_text)} 字）"
    return "（已截断）" if flagged else ""


def _format_new_section_block(pair: CandidatePair) -> str:
    note = pair.new_note
    section = pair.new_section
    truncated = _truncation_note(
        pair.materials.new_note_text, section, flagged=pair.materials.new_note_truncated
    )
    lines = [
        "# 新章节",
        f"- 所属笔记标题：{note.title}",
        f"- 路径：{note.path}",
        f"- 文件夹：{note.folder}",
        f"- 入库时间：{note.first_add_time.isoformat()}",
        f"- 标签：{_tag_list(note.tags)}",
        f"- 别名：{_tag_list(note.aliases)}",
        f"- 章节位置：{(section.heading_path if section else '') or '（无标题路径）'}",
        "- 所属笔记目录：",
        pair.materials.new_outline or "",
        f"- 新章节正文{truncated}：",
        pair.materials.new_note_text,
    ]
    return "\n".join(lines)


def _format_candidate_section_block(
    number: int, pair: CandidatePair, recall_reason: RecallReasonFormat = _format_recall_reason
) -> str:
    candidate = pair.candidate
    segment = pair.materials.candidate_segments[0]
    lines = [
        f"## 候选章节 {number}",
        f"- 所属笔记标题：{candidate.title}",
        f"- 路径：{candidate.path}",
        f"- 文件夹：{candidate.folder}",
        f"- 入库时间：{candidate.first_add_time.isoformat()}",
        f"- 标签：{_tag_list(candidate.tags)}",
        f"- 别名：{_tag_list(candidate.aliases)}",
        f"- 召回原因：{recall_reason(pair)}",
        "- 所属笔记目录：",
        pair.materials.candidate_summary,
        f"- 章节位置：{segment.heading_path or '（无标题路径）'}",
        f"- 候选章节正文{_truncation_note(segment.text, pair.candidate_section)}：",
        segment.text,
    ]
    return "\n".join(lines)


def build_user_message_v2(
    pairs: list[CandidatePair], recall_reason: RecallReasonFormat = _format_recall_reason
) -> str:
    """User message for one new *section*'s candidate sections (v2 data).

    ``pairs`` must be non-empty, share one new section, and carry the
    section-pair material pack. Text comes only from ``pair.materials``
    (plus metadata and recall reasons); never from note full text.
    ``recall_reason`` writes each candidate's "召回原因" (default: the
    b_v2 / bplus_v1 form; see :func:`recall_reason_format`).
    """
    if not pairs:
        raise ValueError("build_user_message_v2 requires at least one pair")
    for pair in pairs:
        _require_v2_materials(pair)
    first = pairs[0]
    if any(
        (p.new_note.note_key, p.new_section.section_id)  # type: ignore[union-attr]
        != (first.new_note.note_key, first.new_section.section_id)  # type: ignore[union-attr]
        for p in pairs
    ):
        raise ValueError("build_user_message_v2: pairs 必须属于同一个新章节")
    blocks = [_format_new_section_block(first)]
    blocks.append(f"# 候选章节（共 {len(pairs)} 个，编号 1 到 {len(pairs)}）")
    blocks.extend(_format_candidate_section_block(n, p, recall_reason) for n, p in enumerate(pairs, start=1))
    blocks.append(f"请对以上 {len(pairs)} 个候选章节逐一判断，按 system 段的输出格式给出 json。")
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
    if is_v2_pair(pair):
        # Only the texts the v2 user message actually shows.
        if source == "new":
            return "\n".join([pair.materials.new_note_text, pair.materials.new_outline or ""])
        if source == "candidate":
            return "\n".join(
                [pair.materials.candidate_segments[0].text, pair.materials.candidate_summary]
            )
        return ""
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
    if is_v2_pair(pair):
        if source == "new":
            return "new:章节正文" if quote in pair.materials.new_note_text else "new:目录"
        if source == "candidate":
            segment = pair.materials.candidate_segments[0]
            if quote in segment.text:
                return f"candidate:{segment.heading_path or '章节正文'}:L{segment.start_line}-{segment.end_line}"
            return "candidate:目录"
        return ""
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
    system: str = "B",
    guide_rules: dict[str, dict[str, Any]] | None = None,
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

    rule_refs: list[str] | None = None
    if guide_rules is not None:
        rule_refs, rule_flags = _rule_refs_from_entry(entry, pair, guide_rules)
        flags = [*flags, *rule_flags]

    return PairJudgment(
        run_id=ctx.run_id,
        system=system,  # type: ignore[arg-type]
        pair_id=pair.pair_id,
        new_note_key=pair.new_note.note_key,
        relation=relation,
        confidence=_coerce_confidence(entry.get("confidence")),
        evidence=evidence,
        call_ids=list(call_ids),
        status="ok",
        flags=flags,
        reason=reason,
        rule_refs=rule_refs,
    )


def _missing_judgment(
    pair: CandidatePair,
    ctx: RunContext,
    call_ids: list[str],
    system: str = "B",
    guide_rules: dict[str, dict[str, Any]] | None = None,
) -> PairJudgment:
    return PairJudgment(
        run_id=ctx.run_id,
        system=system,  # type: ignore[arg-type]
        pair_id=pair.pair_id,
        new_note_key=pair.new_note.note_key,
        relation=Relation.NONE,
        confidence=None,
        call_ids=list(call_ids),
        status="ok",
        flags=["missing_in_output"],
        rule_refs=None if guide_rules is None else [],
    )


def _judgments_from_payload(
    payload: dict[str, Any],
    pairs: list[CandidatePair],
    ctx: RunContext,
    call_ids: list[str],
    system: str = "B",
    guide_rules: dict[str, dict[str, Any]] | None = None,
) -> list[PairJudgment]:
    by_number = _entries_by_candidate_number(payload)
    judgments: list[PairJudgment] = []
    for number, pair in enumerate(pairs, start=1):
        entries = by_number.get(number)
        if not entries:
            judgments.append(_missing_judgment(pair, ctx, call_ids, system, guide_rules))
            continue
        flags = ["duplicate_in_output"] if len(entries) > 1 else []
        judgments.append(
            _judgment_from_entry(
                entries[0], pair, ctx=ctx, call_ids=call_ids, flags=flags, system=system, guide_rules=guide_rules
            )
        )
    return judgments


def _failed_judgments(
    pairs: list[CandidatePair],
    ctx: RunContext,
    call_ids: list[str],
    system: str = "B",
    guide_rules: dict[str, dict[str, Any]] | None = None,
) -> list[PairJudgment]:
    return [
        PairJudgment(
            run_id=ctx.run_id,
            system=system,  # type: ignore[arg-type]
            pair_id=pair.pair_id,
            new_note_key=pair.new_note.note_key,
            relation=Relation.NONE,
            confidence=None,
            call_ids=list(call_ids),
            status="failed",
            flags=["unparseable_response"],
            rule_refs=None if guide_rules is None else [],
        )
        for pair in pairs
    ]


def _append_trace(
    ctx: RunContext,
    *,
    new_note_key: str,
    new_section_id: str | None = None,
    attempt: int,
    messages: list[dict[str, object]],
    result: ChatResult,
    parsed: dict[str, Any] | None,
    system: str = "B",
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
        "system": system,
        "new_note_key": new_note_key,
        "attempt": attempt,
        "call_id": result.usage.call_id,
        "status": result.usage.status,
        "flags": list(result.flags),
        "messages": messages,
        "raw_response": result.text,
        "parsed": parsed,
    }
    if new_section_id is not None:
        record["new_section_id"] = new_section_id
    with _TRACE_LOCK, path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str))
        handle.write("\n")


class BJudge:
    """Design doc §7.4's B: 调一次强模型，把所有候选的相关段落一起给它判。"""

    system: Literal["B", "Bplus"] = "B"

    def __init__(
        self,
        prompt_path: Path | None = None,
        prompt_version: str | None = None,
        *,
        system: Literal["B", "Bplus"] = "B",
        guide: dict[str, Any] | None = None,
    ) -> None:
        """``prompt_version`` ("b_v1" / "b_v2" / "b_v3") picks the prompt file
        and is the version recorded in every ledger row; default b_v1 (v1
        data). It also picks how section pairs' recall reasons are written
        (``RECALL_REASON_FORMATS``: b_v3 / bplus_v2 name the channels only).

        ``system="Bplus"`` (T22) needs a ``guide`` (a ``guide.json`` object),
        defaults the prompt to ``bplus_v1`` (``bplus_v2`` also is a B+
        version) and appends the rendered guide to the system message; it
        only judges section pairs. Plain B takes no guide and behaves exactly
        as before."""
        if system not in ("B", "Bplus"):
            raise ValueError(f"未知的方案名：{system}")
        if (system == "Bplus") != (guide is not None):
            raise ValueError("Bplus 必须带规范，B 不能带规范")
        self.system = system
        version = prompt_version or (BPLUS_PROMPT_VERSION if system == "Bplus" else PROMPT_VERSION)
        if (version in BPLUS_PROMPT_VERSIONS) != (system == "Bplus"):
            raise ValueError(f"提示词版本 {version} 与方案 {system} 不匹配")
        if prompt_path is None:
            if version not in PROMPT_PATHS:
                raise ValueError(f"未知的提示词版本：{version}")
            prompt_path = PROMPT_PATHS[version]
        self.prompt_version = version
        self._recall_reason = recall_reason_format(version)
        self._system_prompt = _load_prompt(prompt_path)
        self._guide_rules: dict[str, dict[str, Any]] | None = None
        if guide is not None:
            validate_guide(guide)
            self._guide_rules = {rule["id"]: rule for rule in guide["rules"]}
            self._system_prompt = self._system_prompt.rstrip("\n") + "\n\n" + render_guide(guide)

    def judge_note(self, pairs: list[CandidatePair], ctx: RunContext) -> list[PairJudgment]:
        if not pairs:
            return []
        if ctx.chat_config is None:
            raise ValueError("BJudge.judge_note requires ctx.chat_config to be set")

        new_note_key = pairs[0].new_note.note_key
        new_section_id: str | None = None
        if any(is_v2_pair(pair) != is_v2_pair(pairs[0]) for pair in pairs):
            raise ValueError("BJudge.judge_note: 同一次调用里混了不同数据版本的 pair")
        if is_v2_pair(pairs[0]):
            user_message = build_user_message_v2(pairs, self._recall_reason)
            new_section_id = pairs[0].new_section.section_id  # type: ignore[union-attr]
        elif self.system == "Bplus":
            raise ValueError("BJudge(Bplus) 只判断章节对数据")
        else:
            user_message = build_user_message(pairs)
        messages: list[dict[str, object]] = [
            {"role": "system", "content": self._system_prompt},
            {"role": "user", "content": user_message},
        ]

        call_ids: list[str] = []
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            if attempt > 1 and ctx.give_up_at is not None and time.monotonic() >= ctx.give_up_at:
                break  # E2: ctx.give_up_at has passed -- no second ask; the unit comes back failed
            result = chat(
                messages,
                config=ctx.chat_config,
                ledger=ctx.ledger,
                run_id=ctx.run_id,
                system=self.system,
                new_note_key=new_note_key,
                prompt_version=self.prompt_version,
                give_up_at=ctx.give_up_at,
                cache=ctx.judge_cache,
                cache_not_before=ctx.cache_not_before,
            )
            call_ids.append(result.usage.call_id)
            payload = _parse_structured_response(result)
            _append_trace(
                ctx,
                new_note_key=new_note_key,
                new_section_id=new_section_id,
                attempt=attempt,
                messages=messages,
                result=result,
                parsed=payload,
                system=self.system,
            )
            if payload is not None:
                judgments = _judgments_from_payload(payload, pairs, ctx, call_ids, self.system, self._guide_rules)
                if all_judged(judgments):  # E4a: only a reply that judged every candidate is cached
                    remember(ctx.judge_cache, result)
                return judgments

        return _failed_judgments(pairs, ctx, call_ids, self.system, self._guide_rules)


def all_judged(judgments: list[PairJudgment]) -> bool:
    """Every judgment is usable: status ok and no :data:`UNJUDGED_FLAGS` flag (E4a's "write" condition)."""
    return all(judgment.status == "ok" and not UNJUDGED_FLAGS.intersection(judgment.flags) for judgment in judgments)
