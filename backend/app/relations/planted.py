"""T20a: build a "planted-habit" vault -- a fabricated Obsidian vault whose git
history embodies habits picked by coin flip -- from a world written by someone
who does not know the coin flips.

Input: a world directory, format in ``eval/relations/planted/README.md``::

    <world>/world.json
    <world>/units/<slot id>.json

Three things are decided by the seed alone (task card T20a section 1), each
from its own random stream, so changing one never reshuffles another:

1. the habit of each duplicate slot (``keep_both`` / ``merge``) and of each
   version slot (``replace`` / ``keep_both``): the slots of one type are
   shuffled and the two habits alternate, the first one also picked by the
   seed. Only slot *positions* enter the shuffle, never names;
2. which units of each duplicate / version slot go into the history (the first
   ``history_per_slot`` after a shuffle) and which become exam cases;
3. which of the two contradictory records each evidence unit puts into the
   vault (shuffle, then ``replace`` / ``parallel`` alternating).

Output (all under ``out``): ``vault/`` (a git repository holding history only;
exam cases' new notes are not in it), ``planted.json`` (the answer key: one
rule per duplicate / version slot), ``cases.json`` (the exam cases) and
``build_stats.json`` (counts and hashes only). The same world, seed and
parameters give the same HEAD commit id and the same bytes in both JSON files:
author, committer, dates and message of every commit are set explicitly, and
git runs with the system and global configuration switched off.

Checks: :func:`check_world` applies the README's rules (numbered as in the
task card, section 4) and runs before anything is built; :func:`self_check`
runs the T21a history scan over the built vault and confirms that each history
unit shows up as exactly one overlap event whose aftermath matches its habit,
that there is no other overlap event, and that no commit message or path
carries a habit word or a giveaway word.

No model calls, no network.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile
from typing import Any, Sequence

from app.indexing.parser import HEADING_RE, WIKILINK_RE, parse_markdown_note
from app.relations.guide.scan import (
    DEFAULT_MIN_OVERLAP,
    DEFAULT_MIN_SHARED,
    _SENTENCE_BREAK_RE,
    _WHITESPACE_RE,
    OverlapEvent,
    scan_history,
    split_sentences,
)
from app.relations.live_inputs import MIN_NEW_SECTION_BODY_CHARS, eligible_sections
from app.tools.backlinks import normalize_wikilink_target

DEFAULT_SEED = 20261207
DEFAULT_HISTORY_PER_SLOT = 4
DEFAULT_START_DATE = date(2025, 3, 3)

# README limits ("字" = characters other than whitespace).
NOTE_BODY_CHARS = (200, 500)
RECORD_BODY_CHARS = (100, 300)
MIN_EVIDENCE_UNITS = 2
TITLE_FORBIDDEN_CHARS = frozenset('/\\:*?"<>|#^[]')
# Words that would tell which of two notes is the later version (README; rule 8).
GIVEAWAY_WORDS = (
    "更正", "修订", "更新", "调整为", "改为", "新版", "旧版", "最新", "作废", "取代", "废弃", "停用", "v1", "v2",
)
# Words that would name a habit (self-check, together with GIVEAWAY_WORDS).
HABIT_WORDS = ("keep", "merge", "replace", "parallel")

DUP_HABITS = ("keep_both", "merge")
VERSION_HABITS = ("replace", "keep_both")
RECORD_CHOICES = ("replace", "parallel")
CATEGORIES = {
    ("duplicate", "keep_both"): ("planted.dup.keep_both", ("link", "none")),
    ("duplicate", "merge"): ("planted.dup.merge", ("merge",)),
    ("new_version", "replace"): ("planted.version.replace", ("supersede",)),
    ("new_version", "keep_both"): ("planted.version.keep_both", ("link", "none")),
    ("evidence", "replace"): ("planted.evidence.replace", ("supersede",)),
    ("evidence", "parallel"): ("planted.evidence.parallel", ("link", "none")),
}

# History timing (task card section 2).
GAP_DAYS = (2, 7)  # "隔几天"
MERGE_GAP_DAYS = (1, 3)  # "再隔一到三天"
MAX_COMMITS_PER_DAY = 3  # "一天一到三个提交"
# Sizes the window the units' first steps are spread over (one day per step), so
# a world of a few dozen units spans "几个月" with quiet days in between.
AVERAGE_COMMITS_PER_DAY = 1
DAY_MINUTES = (7 * 60 + 30, 23 * 60 + 30)  # commits fall between 07:30 and 23:30
TIMEZONE = timezone(timedelta(hours=8))
PLACEMENT_ATTEMPTS = 200
BRANCH = "main"
AUTHOR_NAME = "vault owner"
AUTHOR_EMAIL = "owner@vault.invalid"
COMMIT_MESSAGE_PREFIX = "vault backup: "

RULE_NAMES = {
    1: "结构",
    2: "数量",
    3: "标题",
    4: "正文长度",
    5: "重合",
    6: "重复槽的数字",
    7: "数值",
    8: "措辞和链接",
    9: "说明",
    10: "章节",
}

_DIGITS_RE = re.compile(r"\d+")
_SPACE_RE = re.compile(r"\s")
_CJK_TERMINATORS = frozenset("。？！；")
_ASCII_TERMINATORS = frozenset(".?!;")


# ---------------------------------------------------------------------------
# World model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoteText:
    title: str
    heading: str
    body: str


@dataclass(frozen=True)
class Kind:
    id: str
    folder: str
    about: str


@dataclass(frozen=True)
class DupSlot:
    id: str
    new_kind: str
    old_kind: str


@dataclass(frozen=True)
class VersionSlot:
    id: str
    kind: str


@dataclass(frozen=True)
class EvidenceSlot:
    id: str
    kind: str
    record_kind: str


@dataclass(frozen=True)
class Unit:
    slot: str
    number: int  # 1-based position in units/<slot>.json
    old: NoteText
    new: NoteText
    item: str | None = None
    old_values: tuple[str, ...] = ()
    new_values: tuple[str, ...] = ()
    record_replace: NoteText | None = None
    record_parallel: NoteText | None = None

    @property
    def where(self) -> str:
        return f"units/{self.slot}.json 第 {self.number} 个单元"


@dataclass(frozen=True)
class Background:
    number: int  # 1-based position in world.json "background"
    kind: str
    note: NoteText

    @property
    def where(self) -> str:
        return f"world.json background 第 {self.number} 篇"


@dataclass
class World:
    root: Path
    vault_id: str
    domain: str
    kinds: list[Kind]
    dup_slots: list[DupSlot]
    version_slots: list[VersionSlot]
    evidence_slot: EvidenceSlot | None
    link_marker: str
    background: list[Background]
    units: dict[str, list[Unit]]  # slot id -> units (only those that parsed)

    def folder(self, kind_id: str) -> str:
        return next(kind.folder for kind in self.kinds if kind.id == kind_id)

    def path(self, kind_id: str, note: NoteText) -> str:
        return f"{self.folder(kind_id)}/{note.title}.md"


@dataclass(frozen=True)
class Violation:
    rule: int
    where: str
    message: str

    def __str__(self) -> str:
        return f"[规则 {self.rule}·{RULE_NAMES[self.rule]}] {self.where}：{self.message}"


# ---------------------------------------------------------------------------
# Note text
# ---------------------------------------------------------------------------


def render_note(note: NoteText, *, body: str | None = None, marker: str | None = None) -> str:
    """The file content: ``# title``, blank line, ``## heading``, blank line, body.

    ``marker`` (the replace habit's link line) goes on its own line below the
    title line; ``body`` overrides ``note.body`` (merged body, record body with
    its link filled in).
    """
    head = f"# {note.title}\n\n" + (f"{marker}\n\n" if marker else "")
    return head + f"## {note.heading}\n\n{(note.body if body is None else body).strip()}\n"


def record_body(record: NoteText, old: NoteText) -> str:
    return record.body.replace("{old_link}", f"[[{old.title}]]")


def body_chars(text: str) -> int:
    """README "字": characters other than whitespace."""
    return len(_SPACE_RE.sub("", text))


def sentence_overlap(new_body: str, old_body: str) -> tuple[float, int]:
    """``(overlap, shared)`` of ``new_body`` in ``old_body``, exactly as the T21a scan counts it."""
    new_sentences = split_sentences(new_body)
    shared = len(new_sentences & split_sentences(old_body))
    return (shared / len(new_sentences) if new_sentences else 0.0), shared


def merged_body(old_body: str, new_body: str) -> str:
    """``old_body`` plus, as a new paragraph, the sentences of ``new_body`` it lacks.

    Sentences are the scan's (``split_sentences``); each keeps its own end
    mark and they stay in ``new_body``'s order. With nothing to add the old
    body comes back unchanged.
    """
    unique = split_sentences(new_body) - split_sentences(old_body)
    if not unique:
        return old_body.strip()
    pieces: list[tuple[str, str]] = []
    position = 0
    for match in _SENTENCE_BREAK_RE.finditer(new_body):
        pieces.append((new_body[position : match.start()], match.group(0)))
        position = match.end()
    pieces.append((new_body[position:], ""))
    parts: list[str] = []
    seen: set[str] = set()
    for raw, end in pieces:
        sentence = _WHITESPACE_RE.sub(" ", raw).strip()
        if sentence not in unique or sentence in seen:
            continue
        seen.add(sentence)
        if end in _CJK_TERMINATORS:
            parts.append(sentence + end)
        elif end in _ASCII_TERMINATORS:
            parts.append(sentence + end + " ")
        else:  # a line break or the end of the text
            parts.append(sentence + "\n")
    paragraph = "".join(parts).strip()
    if not unique <= split_sentences(paragraph):
        raise RuntimeError("planted: the appended paragraph does not re-split into the new note's sentences")
    return old_body.strip() + "\n\n" + paragraph


# ---------------------------------------------------------------------------
# Loading and checking a world (task card section 4)
# ---------------------------------------------------------------------------


def _read_json(path: Path, where: str, problems: list[Violation]) -> Any:
    if not path.is_file():
        problems.append(Violation(1, where, "文件不存在"))
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        problems.append(Violation(1, where, f"不是合法的 UTF-8 JSON（{error}）"))
        return None


def _strings(value: Any, keys: Sequence[str]) -> list[str]:
    """The keys of ``value`` that are missing, not strings, or blank."""
    return [key for key in keys if not isinstance(value.get(key), str) or not value[key].strip()]


def _note(value: Any, where: str, label: str, problems: list[Violation]) -> NoteText | None:
    if not isinstance(value, dict):
        problems.append(Violation(1, where, f"{label} 缺少或不是对象"))
        return None
    missing = _strings(value, ("title", "heading", "body"))
    if missing:
        problems.append(Violation(1, where, f"{label} 的 {'、'.join(missing)} 缺少或为空"))
        return None
    return NoteText(value["title"], value["heading"], value["body"])


def _values(value: Any, key: str, where: str, problems: list[Violation]) -> tuple[str, ...] | None:
    items = value.get(key)
    if not isinstance(items, list) or not items or not all(isinstance(x, str) and x.strip() for x in items):
        problems.append(Violation(1, where, f"{key} 要是非空的字符串数组"))
        return None
    return tuple(items)


def _name_problem(name: str) -> str | None:
    """Why ``name`` cannot be a file or folder name in the vault (``None``: it can)."""
    bad = sorted({char for char in name if char in TITLE_FORBIDDEN_CHARS or ord(char) < 32 or ord(char) == 127})
    if bad:
        return "含文件名里不能用的字符 " + " ".join(repr(char) for char in bad)
    if name != name.strip():
        return "首尾有空白"
    if name.startswith("."):
        return "以点开头（在 Obsidian 里是隐藏的）"
    return None


def _load_units(
    root: Path, slot_id: str, slot_type: str, problems: list[Violation]
) -> list[Unit]:
    where = f"units/{slot_id}.json"
    data = _read_json(root / "units" / f"{slot_id}.json", where, problems)
    if data is None:
        return []
    if not isinstance(data, list):
        problems.append(Violation(1, where, "内容要是数组"))
        return []
    units: list[Unit] = []
    for number, value in enumerate(data, start=1):
        unit_where = f"{where} 第 {number} 个单元"
        if not isinstance(value, dict):
            problems.append(Violation(1, unit_where, "不是对象"))
            continue
        before = len(problems)
        old = _note(value.get("old"), unit_where, "old", problems)
        new = _note(value.get("new"), unit_where, "new", problems)
        fields: dict[str, Any] = {}
        if slot_type in ("version", "evidence"):
            if _strings(value, ("item",)):
                problems.append(Violation(1, unit_where, "item 缺少或为空"))
            else:
                fields["item"] = value["item"]
            fields["old_values"] = _values(value, "old_values", unit_where, problems)
            fields["new_values"] = _values(value, "new_values", unit_where, problems)
        if slot_type == "evidence":
            fields["record_replace"] = _note(value.get("record_replace"), unit_where, "record_replace", problems)
            fields["record_parallel"] = _note(value.get("record_parallel"), unit_where, "record_parallel", problems)
        if len(problems) == before and old is not None and new is not None:
            units.append(Unit(slot=slot_id, number=number, old=old, new=new, **fields))
    return units


def _load(root: Path) -> tuple[World | None, list[Violation]]:
    """Parse the world, collecting rule-1 (structure) violations; ``None`` if world.json is unusable."""
    problems: list[Violation] = []
    data = _read_json(root / "world.json", "world.json", problems)
    if data is None:
        return None, problems
    if not isinstance(data, dict):
        problems.append(Violation(1, "world.json", "内容要是对象"))
        return None, problems

    def need(key: str, kind: type) -> Any:
        value = data.get(key)
        if not isinstance(value, kind) or (kind is str and not value.strip()):
            problems.append(Violation(1, "world.json", f"缺少 {key}，或类型不对、为空"))
            return None
        return value

    vault_id = need("vault_id", str) or ""
    if vault_id and vault_id != root.name:
        problems.append(Violation(1, "world.json", f"vault_id “{vault_id}” 和目录名 “{root.name}” 不同"))
    domain = need("domain", str) or ""

    kinds: list[Kind] = []
    for number, value in enumerate(need("kinds", list) or [], start=1):
        where = f"world.json kinds 第 {number} 个"
        if not isinstance(value, dict) or _strings(value, ("id", "folder", "about")):
            problems.append(Violation(1, where, "要有非空的 id、folder、about"))
            continue
        problem = _name_problem(value["folder"])
        if problem:
            problems.append(Violation(1, where, f"文件夹名 “{value['folder']}” {problem}"))
        kinds.append(Kind(value["id"], value["folder"], value["about"]))
    for label, values in (("类别编号", [k.id for k in kinds]), ("文件夹名", [k.folder.casefold() for k in kinds])):
        for name, count in sorted(Counter(values).items()):
            if count > 1:
                problems.append(Violation(1, "world.json kinds", f"{label} “{name}” 重复了 {count} 次"))
    kind_ids = {kind.id for kind in kinds}

    def kind_ref(where: str, key: str, value: Any) -> None:
        if value not in kind_ids:
            problems.append(Violation(1, where, f"{key} “{value}” 不是 kinds 里的类别"))

    dup_slots: list[DupSlot] = []
    for number, value in enumerate(need("dup_slots", list) or [], start=1):
        where = f"world.json dup_slots 第 {number} 个"
        if not isinstance(value, dict) or _strings(value, ("id", "new_kind", "old_kind")):
            problems.append(Violation(1, where, "要有非空的 id、new_kind、old_kind"))
            continue
        kind_ref(where, "new_kind", value["new_kind"])
        kind_ref(where, "old_kind", value["old_kind"])
        dup_slots.append(DupSlot(value["id"], value["new_kind"], value["old_kind"]))
    for (new_kind, old_kind), count in sorted(Counter((s.new_kind, s.old_kind) for s in dup_slots).items()):
        if count > 1:
            problems.append(
                Violation(1, "world.json dup_slots", f"（new_kind，old_kind）=（{new_kind}，{old_kind}）重复了 {count} 次")
            )

    evidence_slot: EvidenceSlot | None = None
    evidence = need("evidence_slot", dict)
    if evidence is not None:
        if _strings(evidence, ("id", "kind", "record_kind")):
            problems.append(Violation(1, "world.json evidence_slot", "要有非空的 id、kind、record_kind"))
        else:
            kind_ref("world.json evidence_slot", "kind", evidence["kind"])
            kind_ref("world.json evidence_slot", "record_kind", evidence["record_kind"])
            evidence_slot = EvidenceSlot(evidence["id"], evidence["kind"], evidence["record_kind"])

    version_slots: list[VersionSlot] = []
    for number, value in enumerate(need("version_slots", list) or [], start=1):
        where = f"world.json version_slots 第 {number} 个"
        if not isinstance(value, dict) or _strings(value, ("id", "kind")):
            problems.append(Violation(1, where, "要有非空的 id、kind"))
            continue
        kind_ref(where, "kind", value["kind"])
        if evidence_slot is not None and value["kind"] == evidence_slot.kind:
            problems.append(Violation(1, where, f"kind “{value['kind']}” 和说明槽的 kind 相同"))
        version_slots.append(VersionSlot(value["id"], value["kind"]))
    for kind, count in sorted(Counter(slot.kind for slot in version_slots).items()):
        if count > 1:
            problems.append(Violation(1, "world.json version_slots", f"类别 “{kind}” 被 {count} 个数值槽用了"))

    slot_ids = [s.id for s in dup_slots] + [s.id for s in version_slots]
    slot_ids += [evidence_slot.id] if evidence_slot is not None else []
    for slot_id, count in sorted(Counter(slot_ids).items()):
        if count > 1:
            problems.append(Violation(1, "world.json", f"槽号 “{slot_id}” 重复了 {count} 次"))
    for slot_id in slot_ids:
        problem = _name_problem(slot_id)
        if problem:
            problems.append(Violation(1, "world.json", f"槽号 “{slot_id}” {problem}"))

    link_marker = need("link_marker", str) or ""
    if link_marker:  # a missing or blank one was reported by need()
        if "{link}" not in link_marker:
            problems.append(Violation(1, "world.json", "link_marker 里没有 {link}"))
        if "\n" in link_marker or "\r" in link_marker:
            problems.append(Violation(1, "world.json", "link_marker 要是一行"))
        elif HEADING_RE.match(link_marker):
            problems.append(Violation(1, "world.json", "link_marker 不能是标题行"))

    background: list[Background] = []
    for number, value in enumerate(need("background", list) or [], start=1):
        where = f"world.json background 第 {number} 篇"
        if not isinstance(value, dict):
            problems.append(Violation(1, where, "不是对象"))
            continue
        if _strings(value, ("kind",)):
            problems.append(Violation(1, where, "kind 缺少或为空"))
            continue
        kind_ref(where, "kind", value["kind"])
        note = _note(value, where, "这篇笔记", problems)
        if note is not None:
            background.append(Background(number, value["kind"], note))

    units: dict[str, list[Unit]] = {}
    typed = [(s.id, "dup") for s in dup_slots] + [(s.id, "version") for s in version_slots]
    typed += [(evidence_slot.id, "evidence")] if evidence_slot is not None else []
    for slot_id, slot_type in typed:
        if slot_id not in units and not _name_problem(slot_id):
            units[slot_id] = _load_units(root, slot_id, slot_type, problems)
    units_dir = root / "units"
    if units_dir.is_dir():
        for path in sorted(units_dir.iterdir()):
            if path.suffix == ".json" and path.stem not in units:
                problems.append(Violation(1, f"units/{path.name}", "world.json 里没有这个槽号"))

    world = World(
        root=root,
        vault_id=vault_id,
        domain=domain,
        kinds=kinds,
        dup_slots=dup_slots,
        version_slots=version_slots,
        evidence_slot=evidence_slot,
        link_marker=link_marker,
        background=background,
        units=units,
    )
    return world, problems


def _check_counts(world: World, history_per_slot: int) -> list[Violation]:
    problems = []
    for slot_id in [s.id for s in world.dup_slots] + [s.id for s in world.version_slots]:
        count = len(world.units.get(slot_id, []))
        if count <= history_per_slot:
            problems.append(
                Violation(2, f"units/{slot_id}.json", f"有 {count} 个合格单元，要多于 --history-per-slot（{history_per_slot}）")
            )
    if world.evidence_slot is not None:
        count = len(world.units.get(world.evidence_slot.id, []))
        if count < MIN_EVIDENCE_UNITS:
            problems.append(
                Violation(2, f"units/{world.evidence_slot.id}.json", f"有 {count} 个合格单元，说明槽至少要 {MIN_EVIDENCE_UNITS} 个")
            )
    return problems


def _all_notes(world: World) -> list[tuple[str, NoteText]]:
    """Every note text in the world with where it was written (records: both versions)."""
    notes: list[tuple[str, NoteText]] = [(bg.where, bg.note) for bg in world.background]
    for units in world.units.values():
        for unit in units:
            notes += [(f"{unit.where} old", unit.old), (f"{unit.where} new", unit.new)]
            for label in ("record_replace", "record_parallel"):
                record = getattr(unit, label)
                if record is not None:
                    notes.append((f"{unit.where} {label}", record))
    return notes


def _check_titles(world: World) -> list[Violation]:
    problems = []
    # Case is ignored: file names collide on case-insensitive file systems, and links are matched casefolded.
    seen: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for where, note in _all_notes(world):
        problem = _name_problem(note.title)
        if problem:
            problems.append(Violation(3, where, f"标题 “{note.title}” {problem}"))
        seen[note.title.casefold()].append((where, note.title))
    for places in seen.values():
        if len(places) > 1:
            others = "；".join(where for where, _ in places[1:])
            problems.append(Violation(3, places[0][0], f"标题 “{places[0][1]}” 重名，同名的还有：{others}"))
    return problems


def _wikilink_leaves(text: str) -> set[str]:
    leaves = set()
    for raw in WIKILINK_RE.findall(text):
        leaf = normalize_wikilink_target(raw).rsplit("/", 1)[-1].strip().casefold()
        if leaf:
            leaves.add(leaf)
    return leaves


def _check_unit(unit: Unit, slot_type: str) -> list[Violation]:
    """Rules 4-9 for one unit."""
    problems = []
    where = unit.where

    # 4. body length
    low, high = NOTE_BODY_CHARS
    for label, note in (("old", unit.old), ("new", unit.new)):
        chars = body_chars(note.body)
        if not low <= chars <= high:
            problems.append(Violation(4, where, f"{label} 的正文 {chars} 字，要在 {low} 到 {high} 字之间"))
    records = [(label, getattr(unit, label)) for label in ("record_replace", "record_parallel")]
    records = [(label, record) for label, record in records if record is not None]
    low, high = RECORD_BODY_CHARS
    for label, record in records:
        chars = body_chars(record.body)
        if not low <= chars <= high:
            problems.append(Violation(4, where, f"{label} 的正文 {chars} 字，要在 {low} 到 {high} 字之间"))

    # 5. sentence overlap, counted by the scan's own splitter
    overlap, shared = sentence_overlap(unit.new.body, unit.old.body)
    if overlap < DEFAULT_MIN_OVERLAP or shared < DEFAULT_MIN_SHARED:
        problems.append(
            Violation(
                5,
                where,
                f"new 对 old 的句子重合度 {overlap:.2f}，共同的句子 {shared} 句"
                f"（要求重合度不低于 {DEFAULT_MIN_OVERLAP}，共同的句子不少于 {DEFAULT_MIN_SHARED} 句）",
            )
        )

    old_numbers = set(_DIGITS_RE.findall(unit.old.body))
    new_numbers = set(_DIGITS_RE.findall(unit.new.body))
    if slot_type == "dup":
        # 6. the same numbers
        if old_numbers != new_numbers:
            only_old = "、".join(sorted(old_numbers - new_numbers)) or "无"
            only_new = "、".join(sorted(new_numbers - old_numbers)) or "无"
            problems.append(Violation(6, where, f"两篇的数字不同（只在 old 里：{only_old}；只在 new 里：{only_new}）"))
        return problems

    # 7. values
    for own_label, values, own, other_label, other in (
        ("old", unit.old_values, unit.old, "new", unit.new),
        ("new", unit.new_values, unit.new, "old", unit.old),
    ):
        for value in values:
            if value not in own.body:
                problems.append(Violation(7, where, f"{own_label}_values 里的 “{value}” 不在 {own_label} 的正文里"))
            if value in other.body:
                problems.append(Violation(7, where, f"{own_label}_values 里的 “{value}” 也出现在 {other_label} 的正文里"))
    if old_numbers == new_numbers:
        problems.append(Violation(7, where, "两篇正文里的数字集合相同"))

    # 8. no word saying which is newer, no link to the other note
    for label, note, other in (("old", unit.old, unit.new), ("new", unit.new, unit.old)):
        for part, text in (("标题", note.title), ("二级标题", note.heading), ("正文", note.body)):
            folded = text.casefold()
            for word in GIVEAWAY_WORDS:
                if word.casefold() in folded:
                    problems.append(Violation(8, where, f"{label} 的{part}里有 “{word}”"))
        if other.title.strip().casefold() in _wikilink_leaves(f"{note.heading}\n{note.body}"):
            problems.append(Violation(8, where, f"{label} 里有指向另一篇的链接"))

    if slot_type != "evidence":
        return problems

    # 9. the two records
    assert unit.item is not None
    for label, record in records:
        if unit.item not in record.title and unit.item not in record.body:
            problems.append(Violation(9, where, f"{label} 里没有写出 item “{unit.item}”"))
        for value in (*unit.old_values, *unit.new_values):
            if value not in record.body:
                problems.append(Violation(9, where, f"{label} 的正文里没有数值 “{value}”"))
        if "{old_link}" not in record.body:
            problems.append(Violation(9, where, f"{label} 的正文里没有 {{old_link}}"))
    if len(records) == 2 and records[0][1].title.casefold() == records[1][1].title.casefold():
        problems.append(Violation(9, where, "两篇说明的标题相同"))
    return problems


def _check_sections(where: str, label: str, text: str, body: str, *, must_be_eligible: bool, tmp: Path) -> list[Violation]:
    """Rule 10 for one rendered note: one section, holding the body (eligible when required).

    Also no heading line inside the body (README): the parser can fold a short
    one into its neighbour and still give one section, but the scan drops
    heading lines from a section's sentences while rule 5 would count them.
    """
    problems = []
    headings = [line.strip() for line in body.splitlines() if HEADING_RE.match(line)]
    if headings:
        problems.append(Violation(10, where, f"{label} 的正文里有标题行：{'；'.join(headings)}"))
    target = tmp / "note.md"
    target.write_text(text, encoding="utf-8")
    try:
        sections = parse_markdown_note(target).sections_v2
    except Exception as error:  # noqa: BLE001 - reported, not fatal
        return problems + [Violation(10, where, f"{label} 解析失败（{error}）")]
    finally:
        target.unlink(missing_ok=True)
    if len(sections) != 1:
        return problems + [Violation(10, where, f"{label} 解析出 {len(sections)} 个章节，要恰好 1 个")]
    if must_be_eligible and not eligible_sections(sections):
        problems.append(
            Violation(10, where, f"{label} 的章节正文不到 {MIN_NEW_SECTION_BODY_CHARS} 字，不是合格的章节")
        )
    if body.strip() not in sections[0].text:
        problems.append(Violation(10, where, f"{label} 解析出的章节里找不到完整的正文"))
    return problems


def check_world(
    root: Path | str, *, history_per_slot: int = DEFAULT_HISTORY_PER_SLOT
) -> tuple[World | None, list[Violation]]:
    """Every README rule broken by the world at ``root``; the world itself only when there are none."""
    root = Path(root)
    world, problems = _load(root)
    if world is None:
        return None, problems
    problems += _check_counts(world, history_per_slot)
    problems += _check_titles(world)
    slot_types = {s.id: "dup" for s in world.dup_slots} | {s.id: "version" for s in world.version_slots}
    if world.evidence_slot is not None:
        slot_types[world.evidence_slot.id] = "evidence"
    with tempfile.TemporaryDirectory(prefix="planted-check-") as tmp_name:
        tmp = Path(tmp_name)
        for background in world.background:
            note = background.note
            problems += _check_sections(
                background.where, "这篇笔记", render_note(note), note.body, must_be_eligible=False, tmp=tmp
            )
        for slot_id, units in world.units.items():
            for unit in units:
                problems += _check_unit(unit, slot_types[slot_id])
                for label, note in (("old", unit.old), ("new", unit.new)):
                    problems += _check_sections(
                        unit.where, label, render_note(note), note.body, must_be_eligible=True, tmp=tmp
                    )
                for label in ("record_replace", "record_parallel"):
                    record = getattr(unit, label)
                    if record is not None:
                        body = record_body(record, unit.old)
                        problems += _check_sections(
                            unit.where, label, render_note(record, body=body), body, must_be_eligible=False, tmp=tmp
                        )
    return (world if not problems else None), problems


# ---------------------------------------------------------------------------
# The three seeded decisions (task card section 1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    habits: dict[str, str]  # duplicate / version slot id -> habit
    history: dict[str, tuple[int, ...]]  # duplicate / version slot id -> unit numbers in the history
    exams: dict[str, tuple[int, ...]]  # duplicate / version slot id -> unit numbers that are exam cases
    records: dict[int, str]  # evidence unit number -> "replace" | "parallel"


def _rng(seed: int, *parts: str) -> random.Random:
    """An independent, platform-stable stream per decision (str seeds go through SHA-512)."""
    return random.Random(":".join([str(seed), *parts]))


def _alternate(items: Sequence[Any], choices: tuple[str, str], rng: random.Random) -> dict[Any, str]:
    order = list(items)
    rng.shuffle(order)
    start = rng.randrange(2)
    return {item: choices[(start + position) % 2] for position, item in enumerate(order)}


def make_plan(world: World, *, seed: int, history_per_slot: int) -> Plan:
    habits: dict[str, str] = {}
    for slots, choices, name in (
        (world.dup_slots, DUP_HABITS, "dup"),
        (world.version_slots, VERSION_HABITS, "version"),
    ):
        # Positions, not ids, are shuffled: what a slot is called cannot matter.
        by_position = _alternate(range(len(slots)), choices, _rng(seed, "habits", name))
        habits.update({slot.id: by_position[position] for position, slot in enumerate(slots)})

    history: dict[str, tuple[int, ...]] = {}
    exams: dict[str, tuple[int, ...]] = {}
    split_rng = _rng(seed, "split")
    for slot in [*world.dup_slots, *world.version_slots]:
        numbers = [unit.number for unit in world.units[slot.id]]
        split_rng.shuffle(numbers)
        history[slot.id] = tuple(sorted(numbers[:history_per_slot]))
        exams[slot.id] = tuple(sorted(numbers[history_per_slot:]))

    records: dict[int, str] = {}
    if world.evidence_slot is not None:
        numbers = [unit.number for unit in world.units[world.evidence_slot.id]]
        records = _alternate(numbers, RECORD_CHOICES, _rng(seed, "records"))
        records = dict(sorted(records.items()))
    return Plan(habits=habits, history=history, exams=exams, records=records)


# ---------------------------------------------------------------------------
# History (task card section 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Op:
    path: str
    content: str | None  # None: delete


@dataclass(frozen=True)
class _Chain:
    steps: tuple[tuple[_Op, ...], ...]  # one commit each
    gaps: tuple[tuple[int, int], ...]  # (min, max) days between consecutive steps


@dataclass(frozen=True)
class HistoryUnit:
    """A history unit the self-check expects to see as one overlap event."""

    unit: Unit
    about: str  # "duplicate" | "new_version"
    habit: str
    new_path: str
    old_path: str


def _chains(world: World, plan: Plan) -> tuple[list[_Chain], list[HistoryUnit]]:
    chains: list[_Chain] = []
    expected: list[HistoryUnit] = []
    for background in world.background:
        chains.append(_Chain(((_Op(world.path(background.kind, background.note), render_note(background.note)),),), ()))

    slots: list[tuple[str, str, str, str]] = [(s.id, s.new_kind, s.old_kind, "duplicate") for s in world.dup_slots]
    slots += [(s.id, s.kind, s.kind, "new_version") for s in world.version_slots]
    for slot_id, new_kind, old_kind, about in slots:
        habit = plan.habits[slot_id]
        for unit in world.units[slot_id]:
            old_path = world.path(old_kind, unit.old)
            add_old = (_Op(old_path, render_note(unit.old)),)
            if unit.number not in plan.history[slot_id]:
                chains.append(_Chain((add_old,), ()))
                continue
            new_path = world.path(new_kind, unit.new)
            add_new = _Op(new_path, render_note(unit.new))
            expected.append(HistoryUnit(unit, about, habit, new_path, old_path))
            if habit == "merge":
                merge = (_Op(old_path, render_note(unit.old, body=merged_body(unit.old.body, unit.new.body))),
                         _Op(new_path, None))
                chains.append(_Chain((add_old, (add_new,), merge), (GAP_DAYS, MERGE_GAP_DAYS)))
            elif habit == "replace":
                marker = world.link_marker.replace("{link}", f"[[{unit.new.title}]]")
                relink = _Op(old_path, render_note(unit.old, marker=marker))
                chains.append(_Chain((add_old, (add_new, relink)), (GAP_DAYS,)))
            else:  # keep_both
                chains.append(_Chain((add_old, (add_new,)), (GAP_DAYS,)))

    if world.evidence_slot is not None:
        slot = world.evidence_slot
        for unit in world.units[slot.id]:
            record = unit.record_replace if plan.records[unit.number] == "replace" else unit.record_parallel
            assert record is not None
            add_old = (_Op(world.path(slot.kind, unit.old), render_note(unit.old)),)
            add_record = (_Op(world.path(slot.record_kind, record), render_note(record, body=record_body(record, unit.old))),)
            chains.append(_Chain((add_old, add_record), (GAP_DAYS,)))
    return chains, expected


def history_units(world: World, plan: Plan) -> list[HistoryUnit]:
    """The history units of ``plan``, each with the paths and habit the self-check expects."""
    return _chains(world, plan)[1]


def _try_place(chain: _Chain, rng: random.Random, span: int, load: Counter[int]) -> list[int] | None:
    first = rng.randrange(span)
    if load[first] >= MAX_COMMITS_PER_DAY:
        return None
    days = [first]
    for low, high in chain.gaps:
        gaps = list(range(low, high + 1))
        rng.shuffle(gaps)
        day = next((days[-1] + gap for gap in gaps if load[days[-1] + gap] < MAX_COMMITS_PER_DAY), None)
        if day is None:
            return None
        days.append(day)
    return days


def _schedule(chains: Sequence[_Chain], *, seed: int, start: date) -> list[tuple[datetime, tuple[_Op, ...]]]:
    """Every step at a seeded moment: chains start spread over a window, steps keep their gaps,
    at most three commits a day, times of day random; sorted by time."""
    rng = _rng(seed, "schedule")
    total = sum(len(chain.steps) for chain in chains)
    span = max(1, math.ceil(total / AVERAGE_COMMITS_PER_DAY))
    load: Counter[int] = Counter()
    by_day: dict[int, list[tuple[_Op, ...]]] = defaultdict(list)
    order = list(range(len(chains)))
    rng.shuffle(order)
    for index in order:
        chain = chains[index]
        days = None
        while days is None:
            for _ in range(PLACEMENT_ATTEMPTS):
                days = _try_place(chain, rng, span, load)
                if days is not None:
                    break
            else:
                span += 1
        for day, step in zip(days, chain.steps):
            load[day] += 1
            by_day[day].append(step)

    timeline: list[tuple[datetime, tuple[_Op, ...]]] = []
    midnight = datetime(start.year, start.month, start.day, tzinfo=TIMEZONE)
    for day in sorted(by_day):
        steps = by_day[day]
        rng.shuffle(steps)
        minutes = sorted(rng.sample(range(*DAY_MINUTES), len(steps)))
        for minute, step in zip(minutes, steps):
            moment = midnight + timedelta(days=day, minutes=minute, seconds=rng.randrange(60))
            timeline.append((moment, step))
    return timeline


def _git_env(moment: datetime | None = None) -> dict[str, str]:
    """No inherited GIT_* variables, no system / global config; a fixed identity and date."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if moment is not None:
        stamp = f"{int(moment.timestamp())} {moment.strftime('%z')}"
        env.update(
            GIT_AUTHOR_NAME=AUTHOR_NAME,
            GIT_AUTHOR_EMAIL=AUTHOR_EMAIL,
            GIT_AUTHOR_DATE=stamp,
            GIT_COMMITTER_NAME=AUTHOR_NAME,
            GIT_COMMITTER_EMAIL=AUTHOR_EMAIL,
            GIT_COMMITTER_DATE=stamp,
        )
    return env


def _git(repo: Path, *args: str, moment: datetime | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=_git_env(moment),
    ).stdout


def commit_message(moment: datetime) -> str:
    return f"{COMMIT_MESSAGE_PREFIX}{moment:%Y-%m-%d %H:%M:%S}"


def _write_history(vault: Path, timeline: Sequence[tuple[datetime, tuple[_Op, ...]]]) -> str:
    vault.mkdir(parents=True)
    _git(vault, "init", "-q", "-b", BRANCH)
    for moment, ops in timeline:
        for op in ops:
            target = vault / op.path
            if op.content is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(op.content.encode("utf-8"))
        _git(vault, "add", "-A")
        _git(vault, "commit", "-q", "--no-verify", "-m", commit_message(moment), moment=moment)
    return _git(vault, "rev-parse", "HEAD").strip()


# ---------------------------------------------------------------------------
# Self-check (task card section 5)
# ---------------------------------------------------------------------------


def _aftermath_ok(event: OverlapEvent, expected: HistoryUnit) -> bool:
    if event.numbers_differ != (expected.about == "new_version"):
        return False
    if expected.habit == "keep_both":
        return (
            event.both_alive
            and event.new_deleted_days is None
            and event.old_deleted_days is None
            and event.old_links_new_days is None
            and event.old_absorbed_new is not True
        )
    if expected.habit == "merge":
        # None: the new note had no sentence the old one lacked, so there was nothing to absorb.
        return (
            event.new_deleted_days is not None
            and event.old_deleted_days is None
            and event.old_absorbed_new is not False
            and event.old_links_new_days is None
        )
    # replace: the link line was added in the very commit that added the new note
    return (
        event.old_links_new_days == 0.0
        and event.new_deleted_days is None
        and event.old_deleted_days is None
    )


def self_check(vault: Path | str, head: str, expected: Sequence[HistoryUnit]) -> list[str]:
    """Violations of the built vault (empty list: all good). Messages never name a habit."""
    vault = Path(vault)
    scan = scan_history(vault, until=head)
    problems: list[str] = []
    by_new: dict[str, list[OverlapEvent]] = defaultdict(list)
    for event in scan.events:
        by_new[event.new_path].append(event)
    for item in expected:
        events = by_new.pop(item.new_path, [])
        if len(events) != 1 or events[0].old_path != item.old_path:
            found = "；".join(f"{e.new_path} → {e.old_path}" for e in events) or "没有"
            problems.append(f"历史单元 {item.unit.where}：要恰好一个 {item.new_path} → {item.old_path} 的重合事件，扫到的是：{found}")
            continue
        event = events[0]
        if not _aftermath_ok(event, item):
            problems.append(
                f"历史单元 {item.unit.where}：重合事件之后的情况和计划不符"
                f"（numbers_differ={event.numbers_differ}，new_deleted_days={event.new_deleted_days}，"
                f"old_deleted_days={event.old_deleted_days}，old_absorbed_new={event.old_absorbed_new}，"
                f"old_links_new_days={event.old_links_new_days}，both_alive={event.both_alive}）"
            )
    for new_path in sorted(by_new):
        for event in by_new[new_path]:
            problems.append(
                f"不该有的重合：{event.new_path} 和 {event.old_path}"
                f"（重合度 {event.overlap}，共同的句子 {event.shared_sentences} 句）"
            )

    messages = [m.strip() for m in _git(vault, "log", "--format=%B%x00", head).split("\x00") if m.strip()]
    paths = sorted({p for p in _git(vault, "log", "--name-only", "--format=", head).splitlines() if p})
    for label, texts in (("提交说明", messages), ("文件路径", paths)):
        for text in texts:
            folded = text.casefold()
            for word in (*HABIT_WORDS, *GIVEAWAY_WORDS):
                if word.casefold() in folded:
                    problems.append(f"{label} “{text}” 里有 “{word}”")
    return problems


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BuildResult:
    head: str
    stats: dict[str, Any]  # what build_stats.json holds
    violations: list[str]  # self-check


def _dump(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _cases(world: World, plan: Plan, *, seed: int, head_time: datetime) -> list[dict[str, Any]]:
    drafts: list[tuple[Unit, str, str, str, tuple[str, str]]] = []  # unit, new kind, old kind, slot, category key
    for slot in world.dup_slots:
        for unit in world.units[slot.id]:
            if unit.number in plan.exams[slot.id]:
                drafts.append((unit, slot.new_kind, slot.old_kind, slot.id, ("duplicate", plan.habits[slot.id])))
    for slot in world.version_slots:
        for unit in world.units[slot.id]:
            if unit.number in plan.exams[slot.id]:
                drafts.append((unit, slot.kind, slot.kind, slot.id, ("new_version", plan.habits[slot.id])))
    if world.evidence_slot is not None:
        slot = world.evidence_slot
        for unit in world.units[slot.id]:
            drafts.append((unit, slot.kind, slot.kind, slot.id, ("evidence", plan.records[unit.number])))
    _rng(seed, "cases").shuffle(drafts)

    cases = []
    for position, (unit, new_kind, old_kind, slot_id, key) in enumerate(drafts, start=1):
        category, accepted = CATEGORIES[key]
        cases.append(
            {
                "case_id": f"{world.vault_id}-c{position:03d}",
                "slot": slot_id,
                "unit": unit.number,
                "new": {
                    "path": world.path(new_kind, unit.new),
                    "title": unit.new.title,
                    "text": render_note(unit.new),
                    "arrived_at": (head_time + timedelta(minutes=position)).isoformat(),
                },
                "old": {"path": world.path(old_kind, unit.old), "heading": unit.old.heading},
                "accepted": list(accepted),
                "category": category,
            }
        )
    return cases


def build_planted_vault(
    world: World,
    out: Path | str,
    *,
    seed: int = DEFAULT_SEED,
    history_per_slot: int = DEFAULT_HISTORY_PER_SLOT,
    start_date: date = DEFAULT_START_DATE,
) -> BuildResult:
    """Build ``out/vault`` and the three JSON files for an already checked ``world``.

    ``out`` must be missing or empty. Self-check violations are returned (and
    counted in ``build_stats.json``), not raised: the caller decides the exit
    code, and the output stays for inspection.
    """
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise ValueError("build_planted_vault: the output directory is not empty")
    out.mkdir(parents=True, exist_ok=True)

    plan = make_plan(world, seed=seed, history_per_slot=history_per_slot)
    chains, expected = _chains(world, plan)
    vault = out / "vault"
    head = _write_history(vault, _schedule(chains, seed=seed, start=start_date))
    head_time = datetime.fromisoformat(_git(vault, "show", "-s", "--format=%cI", head).strip())

    rules = []
    for slot in world.dup_slots:
        rules.append(
            {"slot": slot.id, "about": "duplicate", "new_scope": world.folder(slot.new_kind),
             "old_scope": world.folder(slot.old_kind), "habit": plan.habits[slot.id]}
        )
    for slot in world.version_slots:
        folder = world.folder(slot.kind)
        rules.append(
            {"slot": slot.id, "about": "new_version", "new_scope": folder, "old_scope": folder,
             "habit": plan.habits[slot.id]}
        )
    planted_bytes = _dump({"vault_id": world.vault_id, "seed": seed, "rules": rules})
    cases = _cases(world, plan, seed=seed, head_time=head_time)
    cases_bytes = _dump(
        {
            "vault_id": world.vault_id,
            "seed": seed,
            "history_per_slot": history_per_slot,
            "start_date": start_date.isoformat(),
            "head_commit": head,
            "head_time": head_time.isoformat(),
            "cases": cases,
        }
    )
    (out / "planted.json").write_bytes(planted_bytes)
    (out / "cases.json").write_bytes(cases_bytes)

    violations = self_check(vault, head, expected)

    # Notes ever added, not notes at HEAD: merged-away notes would make the HEAD
    # count of a duplicate slot's folder tell its habit to whoever reads stdout.
    folder_kind = {kind.folder: kind.id for kind in world.kinds}
    notes_by_kind = {kind.id: 0 for kind in world.kinds}
    for path in _git(vault, "log", "--diff-filter=A", "--no-renames", "--name-only", "--format=", head).splitlines():
        if path:
            notes_by_kind[folder_kind[path.split("/", 1)[0]]] += 1
    slots = {
        slot_id: {"history_units": len(plan.history[slot_id]), "cases": len(plan.exams[slot_id])}
        for slot_id in plan.history
    }
    if world.evidence_slot is not None:
        slots[world.evidence_slot.id] = {"history_units": 0, "cases": len(plan.records)}
    dup_habits = Counter(plan.habits[slot.id] for slot in world.dup_slots)
    version_habits = Counter(plan.habits[slot.id] for slot in world.version_slots)
    case_counts = Counter(case["category"] for case in cases)
    stats = {
        "notes_by_kind": notes_by_kind,
        "commits": int(_git(vault, "rev-list", "--count", head).strip()),
        "slots": slots,
        "habits": {
            "duplicate": {habit: dup_habits[habit] for habit in DUP_HABITS},
            "new_version": {habit: version_habits[habit] for habit in VERSION_HABITS},
        },
        "cases_by_category": {category: case_counts[category] for category, _ in CATEGORIES.values()},
        "self_check_violations": len(violations),
        "head_commit": head,
        "sha256": {
            "planted.json": hashlib.sha256(planted_bytes).hexdigest(),
            "cases.json": hashlib.sha256(cases_bytes).hexdigest(),
        },
    }
    (out / "build_stats.json").write_bytes(_dump(stats))
    return BuildResult(head=head, stats=stats, violations=violations)


__all__ = [
    "AUTHOR_EMAIL",
    "AUTHOR_NAME",
    "BRANCH",
    "CATEGORIES",
    "DEFAULT_HISTORY_PER_SLOT",
    "DEFAULT_SEED",
    "DEFAULT_START_DATE",
    "GAP_DAYS",
    "GIVEAWAY_WORDS",
    "HABIT_WORDS",
    "MAX_COMMITS_PER_DAY",
    "MERGE_GAP_DAYS",
    "BuildResult",
    "HistoryUnit",
    "NoteText",
    "Plan",
    "Unit",
    "Violation",
    "World",
    "body_chars",
    "build_planted_vault",
    "check_world",
    "commit_message",
    "history_units",
    "make_plan",
    "merged_body",
    "record_body",
    "render_note",
    "self_check",
    "sentence_overlap",
]
