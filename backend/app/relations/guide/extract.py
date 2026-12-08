"""T21b: the vault guide, extracted by an agent from the T21a history scan.

The history scan (``guide/scan.py``) is wrapped as four read-only actions
for the generic loop (``app.relations.agent_loop``); the model reads them
and proposes rules (``about`` / ``new_scope`` / ``old_scope`` / ``habit`` /
``statement``) plus one line per kind of note. The model only draws the
conclusions; the numbers behind each rule are counted here, from the scan:
:func:`fill_evidence` counts the events between the rule's two scopes and
how many of them ended the way the rule's habit says (:func:`supports`), and
drops a rule that no event supports. The result is ``guide.json`` (format:
T21b card section 2; checked by ``guide/schema.py``) and its rendering
``guide.md``.

No model call when the scan found no overlap event: the guide then has no
rules.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.relations.agent_loop import AgentResult, run_agent
from app.relations.guide.scan import HistoryScan, OverlapEvent, event_texts
from app.relations.guide.schema import folder_in_scope, validate_guide
from app.relations.judges.base import RunContext

PROMPT_VERSION = "guide_v1"
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "guide_v1.md"
SYSTEM = "guide"  # UsageRecord.system of every call
DEFAULT_MAX_STEPS = 12
DEFAULT_MAX_OBSERVATION_CHARS = 8000
EVENTS_LIMIT_MAX = 5
SECTION_CHARS = 1200  # read_event: each section text is cut to this length
EXAMPLES_MAX = 3
_PROPOSAL_KEYS = ("about", "new_scope", "old_scope", "habit", "statement")
_AFTER_FIELDS = (
    "new_deleted_days",
    "old_deleted_days",
    "old_absorbed_new",
    "old_links_new_days",
    "new_links_old",
    "old_moved_days",
    "both_alive",
)


# ---------------------------------------------------------------------------
# Evidence: counted by the program, never taken from the model
# ---------------------------------------------------------------------------


def supports(event: OverlapEvent, about: str, habit: str) -> bool:
    """Did what happened after ``event`` match ``habit`` (task card §2)?

    ``old_moved_days`` is deliberately not consulted: reorganising folders
    moves many notes at once and says nothing about this pair.
    """
    deleted = event.new_deleted_days is not None or event.old_deleted_days is not None
    if (about, habit) == ("duplicate", "keep_both"):
        return event.both_alive and event.old_absorbed_new is not True
    if (about, habit) == ("duplicate", "merge"):
        return deleted or event.old_absorbed_new is True
    if (about, habit) == ("new_version", "replace"):
        return event.old_links_new_days is not None or (
            event.old_deleted_days is not None and event.new_deleted_days is None
        )
    if (about, habit) == ("new_version", "keep_both"):
        return event.both_alive and event.old_links_new_days is None
    raise ValueError(f"about/habit 组合不合法：{about!r}/{habit!r}")


def _clean_scope(scope: str) -> str:
    return scope.strip().strip("/")


def fill_evidence(proposed: list[dict[str, Any]], scan: HistoryScan) -> tuple[list[dict[str, Any]], int]:
    """``(rules, dropped)``: each proposed rule with ``id`` and ``evidence``
    filled in from ``scan``; rules no event supports are dropped and counted.

    An event is in a rule's range when its new note's folder is under
    ``new_scope`` and its old note's folder under ``old_scope`` (whole path
    components, the same test B+ uses for rule ranges). Ids are R1, R2, ...
    over the kept rules, in the model's order.
    """
    rules: list[dict[str, Any]] = []
    dropped = 0
    for item in proposed:
        about, habit = item["about"], item["habit"]
        new_scope, old_scope = _clean_scope(item["new_scope"]), _clean_scope(item["old_scope"])
        in_range = [
            event
            for event in scan.events
            if folder_in_scope(event.new_folder, new_scope) and folder_in_scope(event.old_folder, old_scope)
        ]
        consistent = [event for event in in_range if supports(event, about, habit)]
        if not consistent:
            dropped += 1
            continue
        rules.append({
            "id": f"R{len(rules) + 1}",
            "about": about,
            "new_scope": new_scope,
            "old_scope": old_scope,
            "habit": habit,
            "statement": item["statement"].strip(),
            "evidence": {
                "events": len(in_range),
                "consistent": len(consistent),
                "examples": [event.event_id for event in consistent[:EXAMPLES_MAX]],
            },
        })
    return rules, dropped


def vault_facts(scan: HistoryScan) -> dict[str, Any]:
    return {
        "until_commit": scan.until_commit,
        "commits_scanned": scan.counts.commits_scanned,
        "notes": scan.counts.notes_at_cutoff,
    }


def _proposal_as_guide(proposal: dict[str, Any], vault: dict[str, Any]) -> dict[str, Any]:
    """The model's ``finish`` args shaped as a guide (placeholder evidence), for validation."""
    rules = proposal.get("rules")
    if not isinstance(rules, list):
        raise ValueError("规范缺少 kinds 或 rules（必须是数组）")
    shaped = []
    for index, item in enumerate(rules, start=1):
        if not isinstance(item, dict):
            raise ValueError("rules 里每项必须是对象")
        rule = {key: item[key] for key in _PROPOSAL_KEYS if key in item}
        if isinstance(rule.get("statement"), str) and not rule["statement"].strip():
            raise ValueError(f"第 {index} 条规则的 statement 是空的")
        shaped.append({"id": f"R{index}", **rule, "evidence": {"events": 0, "consistent": 0, "examples": []}})
    return {"vault": vault, "kinds": proposal.get("kinds"), "rules": shaped}


def check_proposal(proposal: dict[str, Any], vault: dict[str, Any]) -> None:
    """Raise ``ValueError`` unless the model's ``finish`` args make a valid guide."""
    validate_guide(_proposal_as_guide(proposal, vault))


def build_guide(proposal: dict[str, Any], scan: HistoryScan) -> tuple[dict[str, Any], int]:
    """``(guide, dropped)`` from an accepted proposal: evidence filled in, then validated."""
    vault = vault_facts(scan)
    check_proposal(proposal, vault)
    rules, dropped = fill_evidence(proposal["rules"], scan)
    kinds = [{"scope": _clean_scope(kind["scope"]), "role": kind["role"].strip()} for kind in proposal["kinds"]]
    return validate_guide({"vault": vault, "kinds": kinds, "rules": rules}), dropped


# ---------------------------------------------------------------------------
# The four read-only actions
# ---------------------------------------------------------------------------


def _prefix(folder: str, depth: int) -> str:
    return "/".join(folder.split("/")[:depth]) if folder else ""


def _cut(text: str | None) -> str | None:
    if text is None or len(text) <= SECTION_CHARS:
        return text
    return text[:SECTION_CHARS] + f"…（已截断：共 {len(text)} 字）"


def build_tools(scan: HistoryScan, repo: Path | str) -> dict[str, Callable[..., Any]]:
    """Action name -> function over ``scan`` (``read_event`` also reads blobs from ``repo``)."""

    def overview() -> dict[str, Any]:
        """Folders, largest first (so a truncated observation keeps the big ones)."""
        folders = sorted(scan.folders, key=lambda folder: (-folder.notes, folder.folder))
        return {
            "commits_scanned": scan.counts.commits_scanned,
            "notes": scan.counts.notes_at_cutoff,
            "events": scan.counts.events,
            "folders": [folder.model_dump(mode="json") for folder in folders],
        }

    def overlap_summary(depth: int = 1) -> list[dict[str, Any]]:
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
            raise ValueError("depth 必须是不小于 1 的整数")
        groups: dict[tuple[str, str], dict[str, Any]] = defaultdict(dict)
        for row in scan.summary():
            key = (_prefix(row.new_folder, depth), _prefix(row.old_folder, depth))
            counts = row.model_dump(exclude={"new_folder", "old_folder"})
            group = groups[key]
            for name, value in counts.items():
                group[name] = group.get(name, 0) + value
        rows = [{"new_folder": new, "old_folder": old, **counts} for (new, old), counts in groups.items()]
        rows.sort(key=lambda row: (-row["events"], row["new_folder"], row["old_folder"]))
        return rows

    def events(new_folder: str, old_folder: str, limit: int = EVENTS_LIMIT_MAX) -> dict[str, Any]:
        if not isinstance(new_folder, str) or not isinstance(old_folder, str):
            raise ValueError("new_folder 和 old_folder 必须是字符串")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit 必须是正整数")
        selected = [
            event
            for event in scan.events
            if folder_in_scope(event.new_folder, new_folder) and folder_in_scope(event.old_folder, old_folder)
        ]
        shown = selected[: min(limit, EVENTS_LIMIT_MAX)]
        return {
            "total": len(selected),
            "shown": len(shown),
            "events": [
                {
                    "event_id": event.event_id,
                    "new_path": event.new_path,
                    "new_heading_path": event.new_heading_path,
                    "old_path": event.old_path,
                    "old_heading_path": event.old_heading_path,
                    "new_added_at": event.new_added_at.date().isoformat(),
                    "overlap": event.overlap,
                    "shared_sentences": event.shared_sentences,
                    "numbers_differ": event.numbers_differ,
                    **{name: getattr(event, name) for name in _AFTER_FIELDS},
                }
                for event in shown
            ],
        }

    def read_event(event_id: str) -> dict[str, Any]:
        event = scan.event_by_id(event_id) if isinstance(event_id, str) else None
        if event is None:
            raise ValueError(f"没有这个事件：{event_id!r}")
        texts = event_texts(repo, event)
        return {
            "event_id": event.event_id,
            "new_path": event.new_path,
            "old_path": event.old_path,
            "new_section": _cut(texts["new_section"]),
            "old_section": _cut(texts["old_section"]),
            "old_section_after_absorbing": _cut(texts["old_section_absorbed"]),
            "old_section_after_linking": _cut(texts["old_section_linked"]),
        }

    return {"overview": overview, "overlap_summary": overlap_summary, "events": events, "read_event": read_event}


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuideExtraction:
    guide: dict[str, Any] | None  # None when the agent did not hand in an accepted result
    agent: AgentResult | None  # None when there was nothing to ask (no events)
    proposed_rules: int
    dropped_rules: int


def task_message(scan: HistoryScan, max_steps: int) -> str:
    counts = scan.counts
    return (
        f"这个库截止提交之前有 {counts.commits_scanned} 个提交；截止时有 {counts.notes_at_cutoff} 篇笔记、"
        f"{counts.folders_at_cutoff} 个文件夹；历史里有 {counts.events} 个重合事件。"
        f"你最多可以走 {max_steps} 步（每回复一次算一步）。请开始。"
    )


def extract_guide(
    scan: HistoryScan,
    repo: Path | str,
    ctx: RunContext,
    *,
    max_steps: int = DEFAULT_MAX_STEPS,
    max_observation_chars: int = DEFAULT_MAX_OBSERVATION_CHARS,
    prompt_path: Path = PROMPT_PATH,
) -> GuideExtraction:
    vault = vault_facts(scan)
    if not scan.events:
        return GuideExtraction(validate_guide({"vault": vault, "kinds": [], "rules": []}), None, 0, 0)
    agent = run_agent(
        system_prompt=prompt_path.read_text(encoding="utf-8"),
        task=task_message(scan, max_steps),
        tools=build_tools(scan, repo),
        ctx=ctx,
        system=SYSTEM,
        prompt_version=PROMPT_VERSION,
        max_steps=max_steps,
        max_observation_chars=max_observation_chars,
        check_result=lambda proposal: check_proposal(proposal, vault),
    )
    if agent.result is None:
        return GuideExtraction(None, agent, 0, 0)
    guide, dropped = build_guide(agent.result, scan)
    return GuideExtraction(guide, agent, len(agent.result["rules"]), dropped)


__all__ = [
    "DEFAULT_MAX_STEPS",
    "PROMPT_PATH",
    "PROMPT_VERSION",
    "GuideExtraction",
    "build_guide",
    "build_tools",
    "check_proposal",
    "extract_guide",
    "fill_evidence",
    "supports",
    "vault_facts",
]
