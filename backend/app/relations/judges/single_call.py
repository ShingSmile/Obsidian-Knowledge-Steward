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

from app.relations.contracts import CandidatePair, Evidence, PairJudgment, Relation, SectionRef, Segment
from app.relations.judges.base import RunContext, is_section_pair
from app.relations.llm import ChatResult, chat

PROMPT_VERSION = "b_v1"  # v1 (whole-note) default; kept for backwards compatibility.
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
# Prompt versions -> files. v1 data (whole-note pairs) uses b_v1, v2 data
# (section pairs, ``dataset_version == "replay-v2"``) uses b_v2 (T15). The two
# M3 hard sets ("revision-v1", "planted-v1"; T18) are section pairs with the
# same record shape as "replay-v2", so they use b_v2 too.
PROMPT_PATHS: dict[str, Path] = {
    "b_v1": PROMPT_DIR / "b_v1.md",
    "b_v2": PROMPT_DIR / "b_v2.md",
    "bplus_v1": PROMPT_DIR / "bplus_v1.md",  # B+ only (T22): b_v2 + vault-guide section.
}
BPLUS_PROMPT_VERSION = "bplus_v1"
DATASET_PROMPT_VERSION: dict[str, str] = {
    "replay-v1": "b_v1",
    "replay-v2": "b_v2",
    "revision-v1": "b_v2",
    "planted-v1": "b_v2",
}
V2_DATASET = "replay-v2"
# Public (no leading underscore): run_judges.py hashes this file into the
# run manifest's ``inputs`` (2026-11-27 审查补充: "inputs 记 pairs 文件和提
# 示词文件的哈希" -- numbers must be traceable to the exact prompt version).
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "b_v1.md"
_MAX_ATTEMPTS = 2  # one call, plus "坏 JSON 重试一次" (task card).
_VALID_EVIDENCE_SOURCES = ("new", "candidate")

# --- vault guide (B+, T22) -------------------------------------------------
# Minimal reader/validator for guide.json (format: T21b card section 2). Kept
# here until T21b's own validator is committed; then merge into one place.
_GUIDE_HABITS: dict[str, tuple[str, ...]] = {
    "duplicate": ("keep_both", "merge"),
    "new_version": ("keep_both", "replace"),
}
_GUIDE_ABOUT_TEXT = {"duplicate": "重复内容", "new_version": "同一个对象的新数值"}
_GUIDE_HABIT_TEXT = {
    ("duplicate", "keep_both"): "两边都留着（这一类重复，库的主人是有意让它们并存的）",
    ("duplicate", "merge"): "并到旧的那篇（这一类重复，库的主人会合并）",
    ("new_version", "keep_both"): "两边都留着（这一类数值不同的记录，库的主人是有意让它们并存的）",
    ("new_version", "replace"): "旧的被换掉（这一类数值不同的记录，库的主人会换掉旧的）",
}
_RULE_REQUIRED_KEYS = ("id", "about", "new_scope", "old_scope", "habit", "statement", "evidence")
_EVIDENCE_REQUIRED_KEYS = ("events", "consistent")


def validate_guide(guide: Any) -> dict[str, Any]:
    """Return ``guide`` if it is a well-formed ``guide.json`` object, else
    raise ``ValueError`` (a half-valid guide must never reach a model call)."""
    if not isinstance(guide, dict):
        raise ValueError("规范必须是 JSON 对象")
    kinds = guide.get("kinds")
    rules = guide.get("rules")
    if not isinstance(kinds, list) or not isinstance(rules, list):
        raise ValueError("规范缺少 kinds 或 rules（必须是数组）")
    for kind in kinds:
        if not isinstance(kind, dict) or not isinstance(kind.get("scope"), str) or not isinstance(kind.get("role"), str):
            raise ValueError("kinds 里每项必须有字符串 scope 和 role")
    seen: set[str] = set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("rules 里每项必须是对象")
        missing = [key for key in _RULE_REQUIRED_KEYS if key not in rule]
        if missing:
            raise ValueError(f"规则缺少必填的键：{missing}")
        rule_id = rule["id"]
        for key in ("id", "new_scope", "old_scope", "statement"):
            if not isinstance(rule[key], str):
                raise ValueError(f"规则 {rule_id!r} 的 {key} 必须是字符串")
        if not rule_id or rule_id in seen:
            raise ValueError(f"规则编号为空或重复：{rule_id!r}")
        seen.add(rule_id)
        if rule["about"] not in _GUIDE_HABITS or rule["habit"] not in _GUIDE_HABITS[rule["about"]]:
            raise ValueError(f"规则 {rule_id} 的 about/habit 组合不合法：{rule['about']!r}/{rule['habit']!r}")
        evidence = rule["evidence"]
        if not isinstance(evidence, dict) or any(
            isinstance(evidence.get(key), bool) or not isinstance(evidence.get(key), int)
            for key in _EVIDENCE_REQUIRED_KEYS
        ):
            raise ValueError(f"规则 {rule_id} 的 evidence 必须带整数 events 和 consistent")
    return guide


def load_guide(path: Path) -> dict[str, Any]:
    """Read and validate a ``guide.json`` file (``ValueError`` if unusable)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"读不了规范文件 {path}：{exc}") from exc
    return validate_guide(data)


def render_guide(guide: dict[str, Any]) -> str:
    """Deterministic text of a validated guide, appended after the prompt."""
    lines = ["# 知识库规范", "", "## 文件夹"]
    kinds = guide["kinds"]
    if kinds:
        lines.extend(f"- {kind['scope']}：{kind['role']}" for kind in kinds)
    else:
        lines.append("（未记录）")
    lines.extend(["", "## 规则"])
    rules = guide["rules"]
    if not rules:
        lines.append("这个库还没有归纳出规则。")
    for rule in rules:
        evidence = rule["evidence"]
        lines.extend([
            "",
            f"### {rule['id']}",
            f"- 适用范围：新章节所属笔记的文件夹在「{rule['new_scope']}」下，候选章节所属笔记的文件夹在「{rule['old_scope']}」下",
            f"- 情况：{_GUIDE_ABOUT_TEXT[rule['about']]}",
            f"- 习惯：{_GUIDE_HABIT_TEXT[(rule['about'], rule['habit'])]}",
            f"- 说明：{rule['statement']}",
            f"- 证据：历史里这样的情况 {evidence['events']} 次，{evidence['consistent']} 次如此",
        ])
    return "\n".join(lines) + "\n"


def _folder_in_scope(folder: str, scope: str) -> bool:
    """Path-prefix match on whole path components (empty scope = everywhere)."""
    folder_parts = [part for part in folder.strip("/").split("/") if part]
    scope_parts = [part for part in scope.strip("/").split("/") if part]
    return folder_parts[: len(scope_parts)] == scope_parts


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


def _format_candidate_section_block(number: int, pair: CandidatePair) -> str:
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
        f"- 召回原因：{_format_recall_reason(pair)}",
        "- 所属笔记目录：",
        pair.materials.candidate_summary,
        f"- 章节位置：{segment.heading_path or '（无标题路径）'}",
        f"- 候选章节正文{_truncation_note(segment.text, pair.candidate_section)}：",
        segment.text,
    ]
    return "\n".join(lines)


def build_user_message_v2(pairs: list[CandidatePair]) -> str:
    """User message for one new *section*'s candidate sections (v2 data).

    ``pairs`` must be non-empty, share one new section, and carry the
    section-pair material pack. Text comes only from ``pair.materials``
    (plus metadata and recall reasons); never from note full text.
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
    blocks.extend(_format_candidate_section_block(n, p) for n, p in enumerate(pairs, start=1))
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
    with path.open("a", encoding="utf-8") as handle:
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
        """``prompt_version`` ("b_v1" / "b_v2") picks the prompt file and is
        the version recorded in every ledger row; default b_v1 (v1 data).

        ``system="Bplus"`` (T22) needs a ``guide`` (a ``guide.json`` object),
        defaults the prompt to ``bplus_v1`` and appends the rendered guide to
        the system message; it only judges section pairs. Plain B takes no
        guide and behaves exactly as before."""
        if system not in ("B", "Bplus"):
            raise ValueError(f"未知的方案名：{system}")
        if (system == "Bplus") != (guide is not None):
            raise ValueError("Bplus 必须带规范，B 不能带规范")
        self.system = system
        version = prompt_version or (BPLUS_PROMPT_VERSION if system == "Bplus" else PROMPT_VERSION)
        if (version == BPLUS_PROMPT_VERSION) != (system == "Bplus"):
            raise ValueError(f"提示词版本 {version} 与方案 {system} 不匹配")
        if prompt_path is None:
            if version not in PROMPT_PATHS:
                raise ValueError(f"未知的提示词版本：{version}")
            prompt_path = PROMPT_PATHS[version]
        self.prompt_version = version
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
            user_message = build_user_message_v2(pairs)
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
            result = chat(
                messages,
                config=ctx.chat_config,
                ledger=ctx.ledger,
                run_id=ctx.run_id,
                system=self.system,
                new_note_key=new_note_key,
                prompt_version=self.prompt_version,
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
                return _judgments_from_payload(payload, pairs, ctx, call_ids, self.system, self._guide_rules)

        return _failed_judgments(pairs, ctx, call_ids, self.system, self._guide_rules)
