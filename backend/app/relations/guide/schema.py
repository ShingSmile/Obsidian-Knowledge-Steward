"""The vault guide's one format: validation, loading and rendering (T21b).

``guide.json`` (format: T21b card section 2) is written by the guide agent
(``guide/extract.py``) and read by judge B+ (``judges/single_call.py``),
which appends :func:`render_guide`'s text to its system message. The same
text is the ``guide.md`` a person reads, so what the person sees and what
the model sees are the same words.

Moved here unchanged from ``judges/single_call.py`` (T22), plus the stricter
checks T21b asks for: the ``vault`` object and ``evidence.examples``.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

GUIDE_HABITS: dict[str, tuple[str, ...]] = {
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
_VAULT_INT_KEYS = ("commits_scanned", "notes")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_guide(guide: Any) -> dict[str, Any]:
    """Return ``guide`` if it is a well-formed ``guide.json`` object, else
    raise ``ValueError`` (a half-valid guide must never reach a model call)."""
    if not isinstance(guide, dict):
        raise ValueError("规范必须是 JSON 对象")
    vault = guide.get("vault")
    if (
        not isinstance(vault, dict)
        or not isinstance(vault.get("until_commit"), str)
        or not all(_is_int(vault.get(key)) for key in _VAULT_INT_KEYS)
    ):
        raise ValueError("规范缺少 vault，或 vault 没有字符串 until_commit 和整数 commits_scanned、notes")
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
        if rule["about"] not in GUIDE_HABITS or rule["habit"] not in GUIDE_HABITS[rule["about"]]:
            raise ValueError(f"规则 {rule_id} 的 about/habit 组合不合法：{rule['about']!r}/{rule['habit']!r}")
        evidence = rule["evidence"]
        if not isinstance(evidence, dict) or not all(_is_int(evidence.get(key)) for key in _EVIDENCE_REQUIRED_KEYS):
            raise ValueError(f"规则 {rule_id} 的 evidence 必须带整数 events 和 consistent")
        examples = evidence.get("examples")
        if not isinstance(examples, list) or not all(isinstance(item, str) for item in examples):
            raise ValueError(f"规则 {rule_id} 的 evidence.examples 必须是字符串数组")
    return guide


def load_guide(path: Path) -> dict[str, Any]:
    """Read and validate a ``guide.json`` file (``ValueError`` if unusable)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"读不了规范文件 {path}：{exc}") from exc
    return validate_guide(data)


def render_guide(guide: dict[str, Any]) -> str:
    """Deterministic text of a validated guide: B+'s system-message tail and ``guide.md``."""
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


def folder_in_scope(folder: str, scope: str) -> bool:
    """Path-prefix match on whole path components (empty scope = everywhere)."""
    folder_parts = [part for part in folder.strip("/").split("/") if part]
    scope_parts = [part for part in scope.strip("/").split("/") if part]
    return folder_parts[: len(scope_parts)] == scope_parts


__all__ = ["GUIDE_HABITS", "folder_in_scope", "load_guide", "render_guide", "validate_guide"]
