"""T21a: model-free history scan of a git repository of Markdown notes.

Turns a vault's git history, up to a cutoff commit, into a table of facts the
vault-guide agent (T21b) reads to infer the owner's habits: a per-folder
overview, and one *overlap event* per time a newly added note had a section
that largely repeated a section already in the vault at that moment, together
with what happened afterwards (still before the cutoff). Nothing here
interprets the facts; that is the agent's job.

Read-only: every git call is ``log`` / ``rev-list`` / ``rev-parse`` /
``show -s`` / ``cat-file`` against the repository it is given. Nothing checks
out, writes into, or otherwise touches a scanned repository's working tree.
No model calls, no network.

Time boundary: the history walk starts *at* the cutoff commit
(``git log <until>``), so commits after it are never read at all -- not read
and then filtered. Only the first-parent chain is walked, with the same
``git log`` options as :func:`app.relations.timeline.build_lineage`. That
function itself always walks ``HEAD`` and takes no revision, which is why
this module repeats its walk (reusing its raw-log parser) instead of calling
it.

Overlap events. A note N added (``A``; a rename is not an add) by commit C is
compared against the vault as it stood just before C -- the same "snapshot =
parent of the add commit" rule the replay uses. For each section s of N whose
body reaches ``MIN_NEW_SECTION_BODY_CHARS`` (``live_inputs.eligible_sections``),
the section t of another note sharing the most sentences with s is found
(ties: smallest path, then document order). With S and T their sentence
sets, ``overlap = |S & T| / |S|``; an event is kept when
``overlap >= min_overlap`` and ``|S & T| >= min_shared``.

Sentences: a section's body (heading lines dropped) is split on the Chinese
full stop / question mark / exclamation mark / semicolon (``。？！；``), on
line breaks, and on their ASCII forms ``. ? ! ;`` when followed by whitespace
or the end of the text (so ``3.5``, ``a.md`` or ``![[x]]`` are not split);
each piece is stripped, runs of whitespace are collapsed to one space, and a
piece shorter than ``MIN_SENTENCE_CHARS`` characters is dropped.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from typing import Callable, Sequence

from pydantic import BaseModel

from app.indexing.models import ParsedNote
from app.indexing.parser import FRONTMATTER_RE, HEADING_RE, WIKILINK_RE, parse_markdown_note
from app.relations.live_inputs import MIN_NEW_SECTION_BODY_CHARS, eligible_sections
from app.relations.snapshot import commit_time_of
from app.relations.timeline import (
    _HEADER_PREFIX,
    _excluded_by_dir,
    _has_dot_prefixed_dir,
    _note_key,
    _parse_raw_log,
)
from app.tools.backlinks import normalize_wikilink_target

UTC = timezone.utc

DEFAULT_MIN_OVERLAP = 0.5
DEFAULT_MIN_SHARED = 2
MIN_SENTENCE_CHARS = 6
# "旧的那篇后来多出了 s 独有的句子里至少一半" (task card).
ABSORB_MIN_FRACTION = 0.5
FOLDER_TITLE_SAMPLES = 5

_SENTENCE_BREAK_RE = re.compile(r"[。？！；\r\n]|[.?!;](?=\s|$)")
_WHITESPACE_RE = re.compile(r"\s+")
_DIGITS_RE = re.compile(r"\d+")
# A full calendar date somewhere in a file name: separated (2024-03-05,
# 2024.3.5, 2024_03_05, 2024年3月5日) or compact (20240305).
_SEPARATED_DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_./年](\d{1,2})[-_./月](\d{1,2})(?!\d)")
_COMPACT_DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})(?!\d)")


# ---------------------------------------------------------------------------
# Result model (field order is the JSON key order)
# ---------------------------------------------------------------------------


class ScanParams(BaseModel):
    min_overlap: float
    min_shared: int
    min_section_body_chars: int
    min_sentence_chars: int
    absorb_min_fraction: float
    exclude_dirs: list[str]


class ScanCounts(BaseModel):
    commits_scanned: int  # first-parent commits up to and including the cutoff
    commits_with_note_changes: int  # of those, the ones touching a `.md` file
    notes_at_cutoff: int
    folders_at_cutoff: int
    notes_added: int  # `A` entries on non-excluded paths
    notes_added_with_eligible_sections: int  # of those, readable at add time with >=1 eligible section
    events: int
    unreadable_blobs: int  # missing object or not UTF-8: skipped
    unparsable_notes: int  # parser raised: skipped


class FolderOverview(BaseModel):
    folder: str  # parent directory of the note path; "" is the vault root
    notes: int
    added: int
    modified: int
    renamed_in: int  # renames from another folder into this one
    renamed_out: int  # renames from this folder into another one
    deleted: int
    date_named_ratio: float  # share of this folder's notes whose file name contains a calendar date
    title_samples: list[str]  # titles of up to 5 most recently added notes


class OverlapEvent(BaseModel):
    event_id: str
    commit: str  # the commit that added the new note
    new_path: str
    new_folder: str
    new_heading_path: str
    new_section_index: int  # position in the parser's sections_v2 of new_blob
    new_blob: str
    new_added_at: datetime
    old_path: str
    old_folder: str
    old_heading_path: str
    old_section_index: int  # position in the parser's sections_v2 of old_blob
    old_blob: str  # the old note as it was just before `commit`
    old_added_at: datetime
    overlap: float
    shared_sentences: int
    numbers_differ: bool
    new_deleted_days: float | None
    old_deleted_days: float | None
    old_absorbed_new: bool | None  # None: s had no sentence the old note lacked
    old_absorbed_commit: str | None
    old_absorbed_blob: str | None
    old_absorbed_section_index: int | None
    old_links_new_days: float | None
    old_links_new_commit: str | None
    old_links_new_blob: str | None
    old_links_new_section_index: int | None  # None also when the link sits in frontmatter only
    new_links_old: bool
    old_moved_days: float | None
    both_alive: bool


class GroupSummary(BaseModel):
    new_folder: str
    old_folder: str
    events: int
    numbers_differ: int
    new_deleted: int
    old_deleted: int
    old_absorbed_new: int
    old_links_new: int
    new_links_old: int
    old_moved: int
    both_alive: int


class HistoryScan(BaseModel):
    until_commit: str
    until_time: datetime
    params: ScanParams
    counts: ScanCounts
    folders: list[FolderOverview]
    events: list[OverlapEvent]

    def summary(self) -> list[GroupSummary]:
        """Events grouped by (new folder, old folder): most events first, then by folder names."""
        groups: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
        for event in self.events:
            counter = groups[(event.new_folder, event.old_folder)]
            counter["events"] += 1
            counter["numbers_differ"] += event.numbers_differ
            counter["new_deleted"] += event.new_deleted_days is not None
            counter["old_deleted"] += event.old_deleted_days is not None
            counter["old_absorbed_new"] += event.old_absorbed_new is True
            counter["old_links_new"] += event.old_links_new_days is not None
            counter["new_links_old"] += event.new_links_old
            counter["old_moved"] += event.old_moved_days is not None
            counter["both_alive"] += event.both_alive
        count_fields = [name for name in GroupSummary.model_fields if name not in ("new_folder", "old_folder")]
        rows = [
            GroupSummary(
                new_folder=new_folder,
                old_folder=old_folder,
                **{name: counter[name] for name in count_fields},
            )
            for (new_folder, old_folder), counter in groups.items()
        ]
        rows.sort(key=lambda row: (-row.events, row.new_folder, row.old_folder))
        return rows

    def events_for(self, new_folder: str, old_folder: str, limit: int | None = None) -> list[OverlapEvent]:
        """One group's events in history order (the first ``limit`` when given)."""
        selected = [e for e in self.events if e.new_folder == new_folder and e.old_folder == old_folder]
        return selected if limit is None else selected[:limit]

    def event_by_id(self, event_id: str) -> OverlapEvent | None:
        return next((event for event in self.events if event.event_id == event_id), None)

    def to_dict(self) -> dict:
        return {
            "until_commit": self.until_commit,
            "until_time": self.model_dump(mode="json", include={"until_time"})["until_time"],
            "params": self.params.model_dump(mode="json"),
            "counts": self.counts.model_dump(mode="json"),
            "folders": [folder.model_dump(mode="json") for folder in self.folders],
            "summary": [row.model_dump(mode="json") for row in self.summary()],
            "events": [event.model_dump(mode="json") for event in self.events],
        }

    def to_json(self) -> str:
        """Deterministic JSON: fixed key order, no timestamps of the run itself."""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"


# ---------------------------------------------------------------------------
# Small text helpers
# ---------------------------------------------------------------------------


def split_sentences(text: str) -> frozenset[str]:
    """The distinct normalized sentences of ``text`` (see the module docstring)."""
    sentences: set[str] = set()
    for piece in _SENTENCE_BREAK_RE.split(text):
        sentence = _WHITESPACE_RE.sub(" ", piece).strip()
        if len(sentence) >= MIN_SENTENCE_CHARS:
            sentences.add(sentence)
    return frozenset(sentences)


def _section_body(text: str) -> str:
    """``text`` without the lines the parser treats as headings."""
    return "\n".join(line for line in text.splitlines() if not HEADING_RE.match(line))


def _link_targets(text: str) -> frozenset[str]:
    """Casefolded file-name part of every ``[[target#heading|alias]]`` in ``text``."""
    targets: set[str] = set()
    for raw in WIKILINK_RE.findall(text):
        normalized = normalize_wikilink_target(raw)
        leaf = normalized.rsplit("/", 1)[-1].strip().casefold()
        if leaf:
            targets.add(leaf)
    return frozenset(targets)


def _folder(path: str) -> str:
    """Parent directory; "" at the vault root (same convention as ``live_inputs._folder_of``)."""
    folder = PurePosixPath(path).parent.as_posix()
    return "" if folder == "." else folder


def _stem(path: str) -> str:
    return PurePosixPath(path).stem


def _looks_dated(stem: str) -> bool:
    for pattern in (_SEPARATED_DATE_RE, _COMPACT_DATE_RE):
        for match in pattern.finditer(stem):
            month, day = int(match.group(2)), int(match.group(3))
            if 1 <= month <= 12 and 1 <= day <= 31:
                return True
    return False


def _days(later: datetime, earlier: datetime) -> float:
    return round((later - earlier).total_seconds() / 86400, 2)


def _event_id(commit: str, new_path: str, new_section_index: int, old_path: str, old_section_index: int) -> str:
    key = f"{commit}|{new_path}|{new_section_index}|{old_path}|{old_section_index}"
    return "ev_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Git object access (read-only)
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _resolve_commit(repo: Path, rev: str) -> str:
    try:
        return _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").strip()
    except subprocess.CalledProcessError as error:
        raise ValueError("scan_history: `until` does not name a commit in the repository") from error


def commit_before(repo: Path | str, before: datetime, *, rev: str = "HEAD") -> str:
    """The last commit on ``rev``'s first-parent chain whose committer time is before ``before``.

    "Last" in chain order: walking back from ``rev``, the first commit that is
    earlier than ``before``. A naive ``before`` is taken as UTC (the replay
    window dates are UTC midnights).
    """
    if before.tzinfo is None:
        before = before.replace(tzinfo=UTC)
    output = _git(Path(repo), "log", "--first-parent", "--format=%H %cI", rev)
    for line in output.splitlines():
        commit, _, iso_time = line.partition(" ")
        if datetime.fromisoformat(iso_time) < before:
            return commit
    raise ValueError("commit_before: no first-parent commit earlier than the given time")


class _ObjectReader:
    """One long-lived ``git cat-file --batch`` process (reads objects, writes nothing)."""

    def __init__(self, repo: Path) -> None:
        self._process = subprocess.Popen(
            ["git", "-C", str(repo), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def read(self, sha: str) -> bytes | None:
        """The blob's bytes, or ``None`` if the object is missing or not a blob."""
        assert self._process.stdin is not None and self._process.stdout is not None
        self._process.stdin.write(sha.encode("ascii") + b"\n")
        self._process.stdin.flush()
        header = self._process.stdout.readline()
        if not header:
            raise RuntimeError("guide scan: `git cat-file --batch` exited unexpectedly")
        parts = header.split()
        if len(parts) != 3:  # "<sha> missing" / "<sha> ambiguous"
            return None
        size = int(parts[2])
        data = self._process.stdout.read(size)
        self._process.stdout.read(1)  # the newline git prints after the content
        return data if parts[1] == b"blob" else None

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        if self._process.stdout is not None:
            self._process.stdout.close()
        self._process.wait()


@dataclass(frozen=True)
class _Section:
    index: int
    heading_path: str
    sentences: frozenset[str]
    numbers: frozenset[str]
    links: frozenset[str]
    eligible: bool


@dataclass(frozen=True)
class _NoteFacts:
    title: str
    sections: tuple[_Section, ...]
    sentences: frozenset[str]  # every section's sentences
    links: frozenset[str]  # whole blob, frontmatter included


class _NoteReader:
    """Blob -> parsed note, through ``parse_markdown_note`` (the one section parser).

    The note body (frontmatter removed, stripped -- as ``note_version_from_raw``
    builds ``NoteVersion.content``) is written to a private temp directory
    under the file's own name and parsed there, like ``candidates._parse_new_note``
    does; ``parse_new_note_stable`` is not used because it writes next to the
    shared replay clone. Parsed facts are cached per (blob, file name).
    """

    def __init__(self, repo: Path) -> None:
        self._objects = _ObjectReader(repo)
        self._tmp = Path(tempfile.mkdtemp(prefix="guide-scan-"))
        self._facts: dict[tuple[str, str], _NoteFacts | None] = {}
        self._canonical: dict[str, str] = {}
        self.unreadable: set[str] = set()
        self.unparsable: set[str] = set()

    def __enter__(self) -> "_NoteReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._objects.close()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def raw(self, blob: str) -> str | None:
        data = self._objects.read(blob)
        if data is None:
            self.unreadable.add(blob)
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            self.unreadable.add(blob)
            return None

    def parsed(self, blob: str, path: str) -> tuple[str, ParsedNote] | None:
        """``(raw text, parser output)``, or ``None`` when unreadable / unparsable (counted)."""
        raw = self.raw(blob)
        if raw is None:
            return None
        content = FRONTMATTER_RE.sub("", raw, count=1).strip()
        target = self._tmp / (PurePosixPath(path).name or "note.md")
        try:
            target.write_text(content, encoding="utf-8")
            return raw, parse_markdown_note(target)
        except Exception:  # noqa: BLE001 - a note the parser cannot handle is skipped, not fatal
            self.unparsable.add(blob)
            return None
        finally:
            target.unlink(missing_ok=True)

    def facts(self, blob: str, path: str) -> _NoteFacts | None:
        key = (blob, PurePosixPath(path).name)
        if key in self._facts:
            return self._facts[key]
        result = self.parsed(blob, path)
        facts: _NoteFacts | None = None
        if result is not None:
            raw, parsed = result
            eligible_ids = {id(section) for section in eligible_sections(parsed.sections_v2)}
            sections = []
            for index, section in enumerate(parsed.sections_v2):
                body = _section_body(section.text)
                sentences = frozenset(self._canonical.setdefault(s, s) for s in split_sentences(body))
                sections.append(
                    _Section(
                        index=index,
                        heading_path=section.heading_path or "",
                        sentences=sentences,
                        numbers=frozenset(_DIGITS_RE.findall(body)),
                        links=_link_targets(section.text),
                        eligible=id(section) in eligible_ids,
                    )
                )
            facts = _NoteFacts(
                title=parsed.title,
                sections=tuple(sections),
                sentences=frozenset().union(*(section.sentences for section in sections)),
                links=_link_targets(raw),
            )
        self._facts[key] = facts
        return facts


# ---------------------------------------------------------------------------
# History walk
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Version:
    ordinal: int  # position of the commit in the walk (oldest = 0)
    commit: str
    time: datetime
    path: str
    blob: str


@dataclass
class _Note:
    key: str
    versions: list[_Version]
    deleted: _Version | None = None  # path/blob of the deleted version, ordinal/commit/time of the delete

    @property
    def current(self) -> _Version:
        return self.versions[-1]


@dataclass(frozen=True)
class _Pending:
    ordinal: int
    commit: str
    time: datetime
    new_key: str
    new_path: str
    new_blob: str
    new_section: _Section
    old_key: str
    old_position: int  # index into the old note's versions of the version compared against
    old_section: _Section
    shared: int
    overlap: float


@dataclass
class _SectionIndex:
    """sentence -> sections (of live, visible notes) containing it, kept in step lazily."""

    postings: dict[str, set[int]] = field(default_factory=dict)
    entries: dict[int, tuple[str, str, _Section]] = field(default_factory=dict)  # uid -> (note key, path, section)
    by_note: dict[str, tuple[tuple[str, str], list[int]]] = field(default_factory=dict)
    next_uid: int = 0

    def drop(self, note_key: str) -> None:
        _, uids = self.by_note.pop(note_key, (None, []))
        for uid in uids:
            _, _, section = self.entries.pop(uid)
            for sentence in section.sentences:
                holders = self.postings[sentence]
                holders.discard(uid)
                if not holders:
                    del self.postings[sentence]

    def put(self, note_key: str, version_id: tuple[str, str], path: str, facts: _NoteFacts | None) -> None:
        uids: list[int] = []
        for section in facts.sections if facts is not None else ():
            uid = self.next_uid
            self.next_uid += 1
            self.entries[uid] = (note_key, path, section)
            for sentence in section.sentences:
                self.postings.setdefault(sentence, set()).add(uid)
            uids.append(uid)
        self.by_note[note_key] = (version_id, uids)

    def indexed_version(self, note_key: str) -> tuple[str, str] | None:
        entry = self.by_note.get(note_key)
        return entry[0] if entry is not None else None


class _Walk:
    def __init__(
        self,
        reader: _NoteReader,
        visible: Callable[[str], bool],
        *,
        min_overlap: float,
        min_shared: int,
    ) -> None:
        self.reader = reader
        self.visible = visible
        self.min_overlap = min_overlap
        self.min_shared = min_shared
        self.notes: dict[str, _Note] = {}
        self.path_to_key: dict[str, str] = {}
        self.index = _SectionIndex()
        self.dirty: set[str] = set()
        self.pending: list[_Pending] = []
        self.folder_ops: dict[str, Counter[str]] = defaultdict(Counter)
        self.notes_added = 0
        self.notes_added_with_eligible = 0

    # -- per commit ---------------------------------------------------------

    def step(self, ordinal: int, commit: str, time: datetime, entries: Sequence) -> None:
        adds = sorted(
            (entry.paths[0], entry.new_blob)
            for entry in entries
            if entry.status == "A" and self.visible(entry.paths[0])
        )
        if adds:
            self._sync_index()
            for path, blob in adds:
                self._match_new_note(ordinal, commit, time, path, blob)
        self._apply(ordinal, commit, time, entries)

    def _apply(self, ordinal: int, commit: str, time: datetime, entries: Sequence) -> None:
        # Free every old path first, so "rename a -> b" plus "add a" in one
        # commit cannot depend on the order git lists them in.
        renames: list[tuple[str, str, str, str | None]] = []
        for entry in entries:
            if entry.status == "D":
                path = entry.paths[0]
                if self.visible(path):
                    self.folder_ops[_folder(path)]["deleted"] += 1
                key = self.path_to_key.pop(path, None)
                if key is not None:
                    note = self.notes[key]
                    note.deleted = _Version(ordinal, commit, time, note.current.path, note.current.blob)
                    self.dirty.add(key)
            elif entry.status == "R":
                old_path, new_path = entry.paths
                renames.append((old_path, new_path, entry.new_blob, self.path_to_key.pop(old_path, None)))

        for old_path, new_path, blob, key in renames:
            if _folder(old_path) != _folder(new_path):
                if self.visible(old_path):
                    self.folder_ops[_folder(old_path)]["renamed_out"] += 1
                if self.visible(new_path):
                    self.folder_ops[_folder(new_path)]["renamed_in"] += 1
            version = _Version(ordinal, commit, time, new_path, blob)
            if key is None:  # unknown rename source (defensive, as in build_lineage)
                key = _note_key(new_path, commit)
                self.notes[key] = _Note(key, [version])
            else:
                self.notes[key].versions.append(version)
            self.path_to_key[new_path] = key
            self.dirty.add(key)

        for entry in entries:
            if entry.status not in ("A", "M", "T"):
                continue
            path = entry.paths[0]
            version = _Version(ordinal, commit, time, path, entry.new_blob)
            key = self.path_to_key.get(path) if entry.status != "A" else None
            if entry.status == "A":
                if self.visible(path):
                    self.folder_ops[_folder(path)]["added"] += 1
                    self.notes_added += 1
            elif self.visible(path):
                self.folder_ops[_folder(path)]["modified"] += 1
            if key is None:  # a real add, or a modify of an unknown path (defensive)
                key = _note_key(path, commit)
                self.notes[key] = _Note(key, [version])
            else:
                self.notes[key].versions.append(version)
            self.path_to_key[path] = key
            self.dirty.add(key)

    def _sync_index(self) -> None:
        for key in sorted(self.dirty):
            note = self.notes[key]
            current = note.current
            alive = note.deleted is None and self.visible(current.path)
            wanted = (current.blob, current.path) if alive else None
            if self.index.indexed_version(key) == wanted:
                continue
            self.index.drop(key)
            if wanted is not None:
                self.index.put(key, wanted, current.path, self.reader.facts(current.blob, current.path))
        self.dirty.clear()

    def _match_new_note(self, ordinal: int, commit: str, time: datetime, path: str, blob: str) -> None:
        facts = self.reader.facts(blob, path)
        if facts is None:
            return
        eligible = [section for section in facts.sections if section.eligible]
        if eligible:
            self.notes_added_with_eligible += 1
        new_key = _note_key(path, commit)
        for section in eligible:
            if len(section.sentences) < self.min_shared:
                continue
            shared_by_uid: Counter[int] = Counter()
            for sentence in section.sentences:
                for uid in self.index.postings.get(sentence, ()):
                    shared_by_uid[uid] += 1
            if not shared_by_uid:
                continue
            best_uid = min(
                shared_by_uid,
                key=lambda uid: (-shared_by_uid[uid], self.index.entries[uid][1], self.index.entries[uid][2].index),
            )
            shared = shared_by_uid[best_uid]
            overlap = shared / len(section.sentences)
            if shared < self.min_shared or overlap < self.min_overlap:
                continue
            old_key, _, old_section = self.index.entries[best_uid]
            self.pending.append(
                _Pending(
                    ordinal=ordinal,
                    commit=commit,
                    time=time,
                    new_key=new_key,
                    new_path=path,
                    new_blob=blob,
                    new_section=section,
                    old_key=old_key,
                    old_position=len(self.notes[old_key].versions) - 1,
                    old_section=old_section,
                    shared=shared,
                    overlap=overlap,
                )
            )

    # -- after the walk -----------------------------------------------------

    def _names(self, note: _Note, *, upto: int) -> set[str]:
        """Casefolded file names and titles ``note`` has had up to commit ``upto``."""
        names: set[str] = set()
        for version in note.versions:
            if version.ordinal > upto:
                break
            names.add(_stem(version.path).strip().casefold())
            facts = self.reader.facts(version.blob, version.path)
            if facts is not None:
                names.add(facts.title.strip().casefold())
        names.discard("")
        return names

    def event(self, pending: _Pending) -> OverlapEvent:
        new_note = self.notes[pending.new_key]
        old_note = self.notes[pending.old_key]
        old_version = old_note.versions[pending.old_position]
        later = old_note.versions[pending.old_position + 1 :]
        old_facts = self.reader.facts(old_version.blob, old_version.path)
        new_facts = self.reader.facts(pending.new_blob, pending.new_path)
        assert old_facts is not None and new_facts is not None  # both were parsed to find the event

        old_folder = _folder(old_version.path)
        moved = next((version for version in later if _folder(version.path) != old_folder), None)

        # Absorbed: a later version of the old note gained at least half of the
        # new section's sentences the old note (any section) did not have yet.
        unique = pending.new_section.sentences - old_facts.sentences
        absorbed: bool | None = None
        absorbed_version: _Version | None = None
        absorbed_section: int | None = None
        if unique:
            absorbed = False
            for version in later:
                facts = self.reader.facts(version.blob, version.path)
                if facts is None or len(unique & facts.sentences) < ABSORB_MIN_FRACTION * len(unique):
                    continue
                absorbed, absorbed_version = True, version
                absorbed_section = max(
                    facts.sections, key=lambda section: (len(section.sentences & unique), -section.index)
                ).index
                break

        # Gained a link: a later version links to the new note by any file name
        # or title it had by then, and the compared version did not.
        link_version: _Version | None = None
        link_section: int | None = None
        for version in later:
            facts = self.reader.facts(version.blob, version.path)
            if facts is None or not facts.links:
                continue
            names = self._names(new_note, upto=version.ordinal)
            if not facts.links & names or old_facts.links & names:
                continue
            link_version = version
            link_section = next((section.index for section in facts.sections if section.links & names), None)
            break

        old_names = {_stem(old_version.path).strip().casefold(), old_facts.title.strip().casefold()} - {""}

        return OverlapEvent(
            event_id=_event_id(
                pending.commit, pending.new_path, pending.new_section.index, old_version.path, pending.old_section.index
            ),
            commit=pending.commit,
            new_path=pending.new_path,
            new_folder=_folder(pending.new_path),
            new_heading_path=pending.new_section.heading_path,
            new_section_index=pending.new_section.index,
            new_blob=pending.new_blob,
            new_added_at=pending.time,
            old_path=old_version.path,
            old_folder=old_folder,
            old_heading_path=pending.old_section.heading_path,
            old_section_index=pending.old_section.index,
            old_blob=old_version.blob,
            old_added_at=old_note.versions[0].time,
            overlap=round(pending.overlap, 4),
            shared_sentences=pending.shared,
            numbers_differ=pending.new_section.numbers != pending.old_section.numbers,
            new_deleted_days=_days(new_note.deleted.time, pending.time) if new_note.deleted else None,
            old_deleted_days=_days(old_note.deleted.time, pending.time) if old_note.deleted else None,
            old_absorbed_new=absorbed,
            old_absorbed_commit=absorbed_version.commit if absorbed_version else None,
            old_absorbed_blob=absorbed_version.blob if absorbed_version else None,
            old_absorbed_section_index=absorbed_section,
            old_links_new_days=_days(link_version.time, pending.time) if link_version else None,
            old_links_new_commit=link_version.commit if link_version else None,
            old_links_new_blob=link_version.blob if link_version else None,
            old_links_new_section_index=link_section,
            new_links_old=bool(new_facts.links & old_names),
            old_moved_days=_days(moved.time, pending.time) if moved else None,
            both_alive=new_note.deleted is None and old_note.deleted is None,
        )

    def folders(self) -> list[FolderOverview]:
        members: dict[str, list[_Note]] = defaultdict(list)
        for note in self.notes.values():
            if note.deleted is None and self.visible(note.current.path):
                members[_folder(note.current.path)].append(note)
        overviews: list[FolderOverview] = []
        for folder in sorted(members):
            notes = members[folder]
            ops = self.folder_ops[folder]
            recent = sorted(notes, key=lambda note: (-note.versions[0].ordinal, note.current.path))
            titles = []
            for note in recent[:FOLDER_TITLE_SAMPLES]:
                facts = self.reader.facts(note.current.blob, note.current.path)
                titles.append(facts.title if facts is not None else _stem(note.current.path))
            dated = sum(1 for note in notes if _looks_dated(_stem(note.current.path)))
            overviews.append(
                FolderOverview(
                    folder=folder,
                    notes=len(notes),
                    added=ops["added"],
                    modified=ops["modified"],
                    renamed_in=ops["renamed_in"],
                    renamed_out=ops["renamed_out"],
                    deleted=ops["deleted"],
                    date_named_ratio=round(dated / len(notes), 4),
                    title_samples=titles,
                )
            )
        return overviews


def scan_history(
    repo: Path | str,
    *,
    until: str,
    exclude_dirs: Sequence[str] = (),
    min_overlap: float = DEFAULT_MIN_OVERLAP,
    min_shared: int = DEFAULT_MIN_SHARED,
) -> HistoryScan:
    """Scan ``repo``'s first-parent history up to and including commit ``until``.

    ``exclude_dirs`` uses the replay config's format (directory names matched
    at any depth); any dot-prefixed directory is always excluded. Unreadable
    blobs and notes the parser rejects are skipped and counted, never fatal.
    """
    if not 0 <= min_overlap <= 1:
        raise ValueError("scan_history: min_overlap must be within [0, 1]")
    if min_shared < 1:
        raise ValueError("scan_history: min_shared must be at least 1")
    repo = Path(repo)
    until_commit = _resolve_commit(repo, until)
    exclude = tuple(sorted({name.strip("/") for name in exclude_dirs if name.strip("/")}))

    @lru_cache(maxsize=None)
    def visible(path: str) -> bool:
        return not _excluded_by_dir({path}, exclude) and not _has_dot_prefixed_dir({path})

    commits = _parse_raw_log(
        _git(
            repo,
            "-c",
            "core.quotepath=false",
            "log",
            "--first-parent",
            "--diff-merges=first-parent",
            "-M",
            "-l0",
            "--reverse",
            "--raw",
            "--no-abbrev",
            "--format=" + _HEADER_PREFIX + "%H" + _HEADER_PREFIX + "%cI",
            until_commit,
            "--",
            "*.md",
        )
    )
    commits_scanned = int(_git(repo, "rev-list", "--first-parent", "--count", until_commit).strip())

    with _NoteReader(repo) as reader:
        walk = _Walk(reader, visible, min_overlap=min_overlap, min_shared=min_shared)
        for ordinal, (commit, commit_time, entries) in enumerate(commits):
            walk.step(ordinal, commit, commit_time, entries)
        events = [walk.event(pending) for pending in walk.pending]
        folders = walk.folders()
        unreadable, unparsable = len(reader.unreadable), len(reader.unparsable)

    return HistoryScan(
        until_commit=until_commit,
        until_time=commit_time_of(repo, until_commit),
        params=ScanParams(
            min_overlap=min_overlap,
            min_shared=min_shared,
            min_section_body_chars=MIN_NEW_SECTION_BODY_CHARS,
            min_sentence_chars=MIN_SENTENCE_CHARS,
            absorb_min_fraction=ABSORB_MIN_FRACTION,
            exclude_dirs=list(exclude),
        ),
        counts=ScanCounts(
            commits_scanned=commits_scanned,
            commits_with_note_changes=len(commits),
            notes_at_cutoff=sum(folder.notes for folder in folders),
            folders_at_cutoff=len(folders),
            notes_added=walk.notes_added,
            notes_added_with_eligible_sections=walk.notes_added_with_eligible,
            events=len(events),
            unreadable_blobs=unreadable,
            unparsable_notes=unparsable,
        ),
        folders=folders,
        events=events,
    )


def event_texts(repo: Path | str, event: OverlapEvent) -> dict[str, str | None]:
    """Re-read one event's sections straight from git objects (no checkout).

    Returns ``new_section`` and ``old_section`` as they were at the event, and
    ``old_section_absorbed`` / ``old_section_linked``: the old note's section
    in the later version where it was first seen absorbing the new content /
    linking to the new note (``None`` when that did not happen, or when the
    link sits only in the frontmatter). A value is also ``None`` if its blob
    can no longer be read.
    """

    def section_text(reader: _NoteReader, blob: str | None, path: str, index: int | None) -> str | None:
        if blob is None or index is None:
            return None
        result = reader.parsed(blob, path)
        if result is None or index >= len(result[1].sections_v2):
            return None
        return result[1].sections_v2[index].text

    with _NoteReader(Path(repo)) as reader:
        return {
            "event_id": event.event_id,
            "new_section": section_text(reader, event.new_blob, event.new_path, event.new_section_index),
            "old_section": section_text(reader, event.old_blob, event.old_path, event.old_section_index),
            "old_section_absorbed": section_text(
                reader, event.old_absorbed_blob, event.old_path, event.old_absorbed_section_index
            ),
            "old_section_linked": section_text(
                reader, event.old_links_new_blob, event.old_path, event.old_links_new_section_index
            ),
        }


__all__ = [
    "ABSORB_MIN_FRACTION",
    "DEFAULT_MIN_OVERLAP",
    "DEFAULT_MIN_SHARED",
    "FOLDER_TITLE_SAMPLES",
    "MIN_SENTENCE_CHARS",
    "FolderOverview",
    "GroupSummary",
    "HistoryScan",
    "OverlapEvent",
    "ScanCounts",
    "ScanParams",
    "commit_before",
    "event_texts",
    "scan_history",
    "split_sentences",
]
