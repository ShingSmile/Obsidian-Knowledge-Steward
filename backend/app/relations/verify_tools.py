"""T23: the verifying agent's four read-only actions, bound to one pair.

Every action looks at the vault's git repository *as of the pair's snapshot
commit* and nothing later: files come from that commit's tree
(``git ls-tree`` / ``git cat-file``), literal search runs on that tree
(``git grep <commit>``), and a section's history is the log walked back
from that commit (``git log <commit>``), so later commits are never read at
all. Nothing checks out, builds an index, writes into the repository or
touches the network. Notes under the replay config's ``exclude_dirs`` (any
depth) and under any dot-prefixed directory are invisible, as in the replay.

A section is located by its heading path (``"标题 > 小节"``, the form the
pair's ``heading_path`` uses) through the project's one section parser
(``parse_markdown_note`` -> ``sections_v2``), so "the section" means what it
means in the pair data; a heading the parser folds into another section
(an H1, an H5) is read from its heading line to the next heading of the
same or a higher level. A heading path that matches nothing is retried by
its last component when exactly one heading has that name. An empty heading
path is the text before the first heading (the whole note when it has no
heading), the section the pair data gives ``heading_path=""``.

The actions never raise for a bad argument, a missing note or a missing
heading: they return ``{"error": "<一句说明>"}`` so the model can correct
itself (task card §2).

``section_history`` measures how much of the *new* section appears in each
version of the old one: overlap of A in B = shared distinct sentences /
distinct sentences of A, sentences as split by T21a's
:func:`app.relations.guide.scan.split_sentences` over the section body
(heading lines dropped).

E3b1 adds a second view of the vault for the live analysis, :class:`LiveVault`:
the vault directory *as it is on disk now*. Reading, literal search and
backlinks read the files themselves (not git); ``hidden_paths`` (the note
being analysed) are left out of everything, so the actions see what the
first judgment saw. A section's history is the vault's own git log walked
back from ``HEAD`` -- only when the vault directory is the top level of a
git work tree with at least one commit; otherwise there is no history
(``history_available`` is false and ``section_history`` gives the current
version alone). Both views share the visibility rule, path resolution and
the parsed-note cache (:class:`VaultView`); :func:`build_tools` works on
either and is unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import threading
from typing import Any, Callable, Sequence

from app.indexing.models import SectionV2
from app.indexing.parser import FRONTMATTER_RE, HEADING_RE, WIKILINK_RE, parse_markdown_note
from app.relations.guide.scan import split_sentences
from app.tools.backlinks import normalize_wikilink_target

SEARCH_LIMIT = 8  # "最多 8 处" (task card §2)
BACKLINKS_LIMIT = 20
HISTORY_VERSIONS = 5  # "最近最多 5 个不同的版本" (task card §2)
SECTION_CHARS = 3000  # read_section: a longer section is cut and says so
OPENING_CHARS = 600
OUTLINE_MAX = 40
LINE_CHARS = 200  # one matched line in search / backlinks
_ZERO_SHA = "0" * 40
_HEADER = "\x01"
_LIVE_KEY = "live:"  # LiveVault's key for a file on disk (never a git object id)
_BINARY_PROBE = 8000  # like git grep -I: a NUL in the first 8000 characters means binary


class SnapshotMissing(ValueError):
    """The pair's ``snapshot_commit`` is not a commit of the repository."""


def _git(repo: Path, *args: str, ok_codes: Sequence[int] = (0,)) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode not in ok_codes:
        raise RuntimeError(f"git {args[0]} failed ({result.returncode}): {result.stderr.strip()[:200]}")
    return result.stdout


def _short_date(iso_time: str) -> str:
    """``2026-03-05T10:20:30+08:00`` -> ``2026-03-05 10:20`` (the committer's own clock)."""
    try:
        return datetime.fromisoformat(iso_time).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_time


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def section_body(text: str) -> str:
    """``text`` without its heading lines (the body T21a's overlap is computed on)."""
    return "\n".join(line for line in text.splitlines() if not HEADING_RE.match(line))


def overlap(new_sentences: frozenset[str], text: str) -> float | None:
    """Share of ``new_sentences`` that appear verbatim among ``text``'s body sentences."""
    if not new_sentences:
        return None
    return round(len(new_sentences & split_sentences(section_body(text))) / len(new_sentences), 2)


def normalize_heading_path(heading_path: str) -> str:
    parts = [part.strip().lstrip("#").strip() for part in heading_path.split(">")]
    return " > ".join(part for part in parts if part)


def _leaf(heading_path: str) -> str:
    return heading_path.rsplit(" > ", 1)[-1].strip()


# ---------------------------------------------------------------------------
# One parsed note
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Heading:
    index: int  # 0-based line index in ``content``
    level: int
    path: str


@dataclass(frozen=True)
class ParsedNote:
    content: str  # frontmatter removed, stripped (as ``NoteVersion.content``)
    title: str
    headings: tuple[_Heading, ...]
    sections: tuple[SectionV2, ...]

    def heading_paths(self) -> list[str]:
        seen: list[str] = []
        for heading in self.headings:
            if heading.path not in seen:
                seen.append(heading.path)
        return seen

    def find_section(self, heading_path: str) -> tuple[str, str] | None:
        """``(resolved heading path, section text)``, or ``None`` (see the module docstring).

        An empty heading path is the part before the first heading (the whole
        note when it has no heading), which the pair data gives ``heading_path=""``.
        """
        wanted = normalize_heading_path(heading_path)
        if not wanted:
            preamble = self.preamble()
            return ("", preamble) if preamble else None
        for exact in dict.fromkeys((heading_path.strip(), wanted)):  # as given first: a heading may contain ">"
            found = self._exact(exact)
            if found is not None:
                return exact, found
        leaves = {_leaf(wanted), heading_path.strip().lstrip("#").strip()}
        same_leaf = [path for path in self.heading_paths() if _leaf(path) in leaves]
        if len(same_leaf) == 1:
            found = self._exact(same_leaf[0])
            if found is not None:
                return same_leaf[0], found
        return None

    def _exact(self, path: str) -> str | None:
        pieces = [
            section.text
            for section in self.sections
            if section.heading_path == path or path in section.member_heading_paths
        ]
        if pieces:  # a pseudo-split section comes back as all of its pieces
            return "\n\n".join(pieces).strip()
        lines = self.content.splitlines()
        for position, heading in enumerate(self.headings):
            if heading.path != path:
                continue
            end = len(lines)
            for later in self.headings[position + 1 :]:
                if later.level <= heading.level:
                    end = later.index
                    break
            return "\n".join(lines[heading.index : end]).strip()
        return None

    def preamble(self) -> str:
        lines = self.content.splitlines()
        end = self.headings[0].index if self.headings else len(lines)
        return "\n".join(lines[:end]).strip()

    def opening(self) -> str:
        """The first paragraph that is not a heading."""
        paragraph: list[str] = []
        for line in self.content.splitlines():
            if HEADING_RE.match(line) or not line.strip():
                if paragraph:
                    break
                continue
            paragraph.append(line)
        return _clip("\n".join(paragraph), OPENING_CHARS)


def _headings(lines: Sequence[str]) -> tuple[_Heading, ...]:
    stack: list[tuple[int, str]] = []
    headings: list[_Heading] = []
    for index, line in enumerate(lines):
        match = HEADING_RE.match(line)
        if not match:
            continue
        level = len(match.group(1))
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, match.group(2).strip()))
        headings.append(_Heading(index, level, " > ".join(text for _, text in stack)))
    return tuple(headings)


def parse_note(raw: str, file_name: str) -> ParsedNote:
    """Parse one note's raw text (frontmatter included) under its file name."""
    content = FRONTMATTER_RE.sub("", raw, count=1).strip()
    with tempfile.TemporaryDirectory(prefix="verify-") as tmp:
        target = Path(tmp) / (file_name or "note.md")
        target.write_text(content, encoding="utf-8")
        parsed = parse_markdown_note(target)
    return ParsedNote(content, parsed.title, _headings(content.splitlines()), tuple(parsed.sections_v2))


def heading_path_at_line(raw: str, line_number: int) -> str:
    """Heading path of the section that holds 1-based ``line_number`` of ``raw``."""
    lines = raw.splitlines()
    start = 0
    match = FRONTMATTER_RE.match(raw)
    if match:
        start = match.group(0).count("\n")
    stack: list[tuple[int, str]] = []
    for line in lines[start : max(line_number, 0)]:
        heading = HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading.group(2).strip()))
    return " > ".join(text for _, text in stack)


# ---------------------------------------------------------------------------
# What the actions read: a view of the vault
# ---------------------------------------------------------------------------


def _exclude_set(exclude_dirs: Sequence[str]) -> frozenset[str]:
    return frozenset(name.strip("/") for name in exclude_dirs if name.strip("/"))


def _first_parent_history(repo: Path, rev: str, path: str) -> list[tuple[str, str, str, str]]:
    """``(commit, committer time, blob, path then)`` of every first-parent change to
    ``path``'s note up to ``rev``, oldest first (renames followed, deletes skipped)."""
    output = _git(
        repo, "log", "--first-parent", "--diff-merges=first-parent", "--follow", "--raw", "--no-abbrev",
        f"--format={_HEADER}%H{_HEADER}%cI", rev, "--", f":(literal){path}",
    )
    versions: list[tuple[str, str, str, str]] = []
    commit = time = ""
    for line in output.splitlines():
        if line.startswith(_HEADER):
            _, commit, time = line.split(_HEADER)
            continue
        if not line.startswith(":"):
            continue
        meta, _, paths = line.partition("\t")
        fields = meta.split()
        if len(fields) < 5 or fields[3] == _ZERO_SHA:
            continue
        versions.append((commit, time, fields[3], paths.split("\t")[-1]))
    versions.reverse()
    return versions


class VaultView:
    """What :func:`build_tools` reads: the visible notes (path -> a key for
    :meth:`raw`), their text, the parsed notes, literal search and a note's
    history. Subclasses give ``exclude`` and ``_parsed`` and the four
    methods :meth:`blobs`, :meth:`raw`, :meth:`grep`, :meth:`history`.
    """

    exclude: frozenset[str]
    _parsed: dict[tuple[str, str], ParsedNote | None]

    def visible(self, path: str) -> bool:
        directories = PurePosixPath(path).parts[:-1]
        return not (self.exclude.intersection(directories) or any(part.startswith(".") for part in directories))

    def blobs(self) -> dict[str, str]:
        raise NotImplementedError

    def raw(self, blob: str) -> str | None:
        raise NotImplementedError

    def grep(self, text: str) -> list[tuple[str, int, str]]:
        raise NotImplementedError

    def history(self, path: str) -> list[tuple[str, str, str, str]]:
        raise NotImplementedError

    def parsed(self, blob: str, path: str) -> ParsedNote | None:
        key = (blob, PurePosixPath(path).name)
        if key not in self._parsed:
            raw = self.raw(blob)
            note: ParsedNote | None = None
            if raw is not None:
                try:
                    note = parse_note(raw, PurePosixPath(path).name)
                except Exception:  # noqa: BLE001 - a note the parser rejects reads as unreadable
                    note = None
            self._parsed[key] = note
        return self._parsed[key]

    def resolve(self, path: Any) -> tuple[str | None, str | None]:
        """``(vault path, None)`` or ``(None, error sentence)`` for a path the model gave.

        Accepts the full path, the path without ``.md``, or a bare file name
        when exactly one visible note has it.
        """
        if not isinstance(path, str) or not path.strip():
            return None, "path 必须是非空的字符串（笔记路径）"
        wanted = path.strip().strip("/")
        blobs = self.blobs()
        for candidate in (wanted, wanted + ".md"):
            if candidate in blobs:
                return candidate, None
        stem = PurePosixPath(wanted).name
        if stem.casefold().endswith(".md"):
            stem = stem[:-3]
        same_name = sorted(p for p in blobs if PurePosixPath(p).stem.casefold() == stem.casefold())
        if len(same_name) == 1:
            return same_name[0], None
        if same_name:
            return None, f"库里有 {len(same_name)} 篇叫「{stem}」的笔记，请给完整路径：{same_name[:5]}"
        return None, f"库里（这一刻）没有这篇笔记：{path}"


# ---------------------------------------------------------------------------
# The vault as of one commit
# ---------------------------------------------------------------------------


class VaultSnapshot(VaultView):
    """Read-only view of ``repo`` as it stood at ``commit``.

    ``hidden_paths`` (M4a; vault-relative, default none) are left out of
    everything, like :class:`LiveVault`'s: the teacher's training pairs come
    from a snapshot that already holds the new note, and C must not see it.
    """

    def __init__(
        self, repo: Path | str, commit: str, exclude_dirs: Sequence[str] = (), *, hidden_paths: Sequence[str] = ()
    ) -> None:
        self.repo = Path(repo)
        if not commit:
            raise SnapshotMissing("这一对没有快照提交")
        try:
            resolved = _git(self.repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").strip()
        except RuntimeError as exc:
            raise SnapshotMissing(f"仓库里没有快照提交 {commit[:12]}") from exc
        if not resolved:
            raise SnapshotMissing(f"仓库里没有快照提交 {commit[:12]}")
        self.commit = resolved
        self.exclude = _exclude_set(exclude_dirs)
        self.hidden = frozenset(_clean_relative(path) for path in hidden_paths if path.strip().strip("/"))
        self._blobs: dict[str, str] | None = None
        self._raw: dict[str, str | None] = {}
        self._parsed: dict[tuple[str, str], ParsedNote | None] = {}

    def blobs(self) -> dict[str, str]:
        """Visible ``.md`` path -> blob sha, in the snapshot's tree."""
        if self._blobs is None:
            blobs: dict[str, str] = {}
            for record in _git(self.repo, "ls-tree", "-r", "-z", self.commit).split("\0"):
                meta, _, path = record.partition("\t")
                fields = meta.split()
                if (
                    len(fields) == 3
                    and fields[1] == "blob"
                    and path.endswith(".md")
                    and self.visible(path)
                    and path not in self.hidden
                ):
                    blobs[path] = fields[2]
            self._blobs = blobs
        return self._blobs

    def raw(self, blob: str) -> str | None:
        if blob not in self._raw:
            try:
                self._raw[blob] = _git(self.repo, "cat-file", "-p", blob)
            except RuntimeError:
                self._raw[blob] = None
        return self._raw[blob]

    def grep(self, text: str) -> list[tuple[str, int, str]]:
        """``(path, line number, line)`` of every visible line containing ``text`` (literal, any case)."""
        output = _git(
            self.repo, "grep", "-F", "-i", "-n", "-I", "--no-color", "-z", "-e", text, self.commit, "--", "*.md",
            ok_codes=(0, 1),
        )
        prefix = self.commit + ":"
        hits: list[tuple[str, int, str]] = []
        for line in output.splitlines():
            parts = line.split("\0", 2)
            if len(parts) != 3 or not parts[0].startswith(prefix) or not parts[1].isdigit():
                continue
            path = parts[0][len(prefix) :]
            if path in self.blobs():
                hits.append((path, int(parts[1]), parts[2]))
        return hits

    def history(self, path: str) -> list[tuple[str, str, str, str]]:
        """``(commit, committer time, blob, path then)`` of every first-parent change to
        ``path``'s note up to the snapshot, oldest first (renames followed, deletes skipped)."""
        return _first_parent_history(self.repo, self.commit, path)


# ---------------------------------------------------------------------------
# The vault as it is on disk now (E3b1)
# ---------------------------------------------------------------------------


def _decode(data: bytes) -> str:
    """Bytes of a file as text, decoded the way ``_git`` decodes git's output
    (UTF-8 with replacement, universal newlines), so a file on disk and the
    same content read from git compare equal."""
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _clean_relative(path: str) -> str:
    return PurePosixPath(path.replace("\\", "/").strip().strip("/")).as_posix()


def git_top_level_with_commits(directory: Path) -> bool:
    """``directory`` is the top level of a git work tree whose ``HEAD`` is a commit."""
    try:
        top = _git(directory, "rev-parse", "--show-toplevel").strip()
        _git(directory, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    except (RuntimeError, OSError):
        return False
    return bool(top) and Path(top).resolve() == directory.resolve()


class LiveVault(VaultView):
    """Read-only view of the vault directory as it is on disk now (E3b1).

    Visible notes: every ``.md`` file under ``vault_dir`` (symbolic links not
    followed), minus those under an excluded directory (any depth) or a
    dot-prefixed directory -- the rule of :meth:`VaultSnapshot.visible` --
    and minus ``hidden_paths`` (vault-relative; the live analysis passes the
    note being analysed). Texts are read from disk once and kept in this
    object. ``history`` is the vault's git log from ``HEAD`` when the vault
    directory is the top level of a git work tree with a commit
    (``history_available``), else empty; older versions are read with
    ``git cat-file`` as for a snapshot.

    Safe to share between threads: the file list is built under a lock, and
    every other cache only ever maps a key to the same value, so computing
    one twice is harmless.
    """

    def __init__(
        self, vault_dir: Path | str, exclude_dirs: Sequence[str] = (), *, hidden_paths: Sequence[str] = ()
    ) -> None:
        self.vault_dir = Path(vault_dir)
        if not self.vault_dir.is_dir():
            raise ValueError(f"库目录不存在：{vault_dir}")
        self.exclude = _exclude_set(exclude_dirs)
        self.hidden = frozenset(_clean_relative(path) for path in hidden_paths if path.strip().strip("/"))
        self.history_available = git_top_level_with_commits(self.vault_dir)
        self._lock = threading.Lock()
        self._blobs: dict[str, str] | None = None
        self._raw: dict[str, str | None] = {}
        self._parsed: dict[tuple[str, str], ParsedNote | None] = {}

    def _scan(self) -> list[str]:
        found: list[str] = []
        for root, directories, files in os.walk(self.vault_dir):
            directories[:] = [name for name in directories if not name.startswith(".") and name not in self.exclude]
            base = Path(root)
            for name in files:
                if not name.endswith(".md"):
                    continue
                full = base / name
                if full.is_symlink() or not full.is_file():
                    continue
                path = full.relative_to(self.vault_dir).as_posix()
                if path not in self.hidden and self.visible(path):
                    found.append(path)
        return sorted(found)

    def blobs(self) -> dict[str, str]:
        """Visible ``.md`` path -> its key (``"live:" + path``), sorted by path."""
        if self._blobs is None:
            with self._lock:
                if self._blobs is None:
                    self._blobs = {path: _LIVE_KEY + path for path in self._scan()}
        return self._blobs

    def raw(self, blob: str) -> str | None:
        """A file's text now (key ``"live:<path>"``), or an older version by git blob id."""
        if blob not in self._raw:
            text: str | None
            if blob.startswith(_LIVE_KEY):
                try:
                    text = _decode((self.vault_dir / blob[len(_LIVE_KEY) :]).read_bytes())
                except OSError:
                    text = None
            else:
                try:
                    text = _git(self.vault_dir, "cat-file", "-p", blob)
                except (RuntimeError, OSError):
                    text = None
            self._raw[blob] = text
        return self._raw[blob]

    def grep(self, text: str) -> list[tuple[str, int, str]]:
        """``(path, line number, line)`` of every visible line containing ``text``
        (literal, any case, within one line; by path, then line), as ``git grep -F -i``."""
        needle = text.casefold()
        hits: list[tuple[str, int, str]] = []
        for path, key in self.blobs().items():
            raw = self.raw(key)
            if raw is None or "\0" in raw[:_BINARY_PROBE]:
                continue
            for number, line in enumerate(raw.split("\n"), start=1):
                if needle in line.casefold():
                    hits.append((path, number, line))
        return hits

    def history(self, path: str) -> list[tuple[str, str, str, str]]:
        """As :meth:`VaultSnapshot.history`, walked back from ``HEAD``; empty without git history."""
        if not self.history_available:
            return []
        return _first_parent_history(self.vault_dir, "HEAD", path)


# ---------------------------------------------------------------------------
# The four actions
# ---------------------------------------------------------------------------


def _error(message: str) -> dict[str, str]:
    return {"error": message}


def _cut_section(text: str) -> str:
    if len(text) <= SECTION_CHARS:
        return text
    return text[:SECTION_CHARS] + f"\n…（这一节太长，已截断：共 {len(text)} 字，这里只给了前 {SECTION_CHARS} 字）"


def build_tools(snapshot: VaultView, new_section_text: str) -> dict[str, Callable[..., Any]]:
    """Action name -> function, all bound to ``snapshot`` (one pair's vault at its snapshot
    commit, :class:`VaultSnapshot`; or the vault on disk now, :class:`LiveVault`).

    ``new_section_text`` is the pair's new section, used only by
    ``section_history`` to measure how much of it each old version holds.
    """
    new_sentences = split_sentences(section_body(new_section_text))

    def _note(path: Any) -> tuple[str, ParsedNote] | dict[str, str]:
        resolved, problem = snapshot.resolve(path)
        if resolved is None:
            return _error(problem or "找不到这篇笔记")
        note = snapshot.parsed(snapshot.blobs()[resolved], resolved)
        if note is None:
            return _error(f"这篇笔记读不出来：{resolved}")
        return resolved, note

    def _missing_heading(resolved: str, note: ParsedNote, heading_path: str) -> dict[str, str]:
        paths = note.heading_paths()
        listed = "；".join(paths[:OUTLINE_MAX]) or "（这篇笔记没有标题）"
        return _error(f"{resolved} 里找不到标题「{heading_path}」。这篇笔记的标题有：{listed}")

    def read_section(path: str, heading_path: str | None = None) -> dict[str, Any]:
        found = _note(path)
        if isinstance(found, dict):
            return found
        resolved, note = found
        if heading_path is None or (isinstance(heading_path, str) and not heading_path.strip()):
            outline = note.heading_paths()
            result: dict[str, Any] = {
                "path": resolved,
                "title": note.title,
                "outline": outline[:OUTLINE_MAX],
                "opening": note.opening(),
            }
            if len(outline) > OUTLINE_MAX:
                result["outline_note"] = f"共 {len(outline)} 个标题，只列了前 {OUTLINE_MAX} 个"
            if not outline:  # a note without headings is one section: give all of it
                result["text"] = _cut_section(note.content)
            return result
        if not isinstance(heading_path, str):
            return _error("heading_path 必须是字符串（标题路径），或者不给")
        section = note.find_section(heading_path)
        if section is None:
            return _missing_heading(resolved, note, heading_path)
        return {"path": resolved, "heading_path": section[0], "text": _cut_section(section[1])}

    def search(text: str) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            return _error("text 必须是非空的字符串（要按字面找的一段原文）")
        query = text.strip()
        if "\n" in query or "\r" in query:
            return _error("一次只能找一行之内的文字，请去掉换行")
        hits = snapshot.grep(query)
        shown = []
        for path, line_number, line in hits[:SEARCH_LIMIT]:
            raw = snapshot.raw(snapshot.blobs()[path]) or ""
            shown.append({"path": path, "heading_path": heading_path_at_line(raw, line_number),
                          "line": _clip(line, LINE_CHARS)})
        return {"query": query, "total": len(hits), "shown": len(shown), "hits": shown}

    def backlinks(path: str) -> dict[str, Any]:
        resolved, problem = snapshot.resolve(path)
        if resolved is None:
            return _error(problem or "找不到这篇笔记")
        stem = PurePosixPath(resolved).stem
        links: list[dict[str, str]] = []
        # Lines naming the file at all, then only those with a [[link]] whose
        # file-name part is this note's (so [[stem]], [[dir/stem#h|alias]]).
        for source, line_number, line in snapshot.grep(stem):
            if source == resolved:
                continue
            targets = {normalize_wikilink_target(raw).rsplit("/", 1)[-1].casefold() for raw in WIKILINK_RE.findall(line)}
            if stem.casefold() not in targets:
                continue
            raw = snapshot.raw(snapshot.blobs()[source]) or ""
            links.append({"path": source, "heading_path": heading_path_at_line(raw, line_number),
                          "line": _clip(line, LINE_CHARS)})
        shown = links[:BACKLINKS_LIMIT]
        return {"path": resolved, "total": len(links), "shown": len(shown), "links": shown}

    def section_history(path: str, heading_path: str) -> dict[str, Any]:
        found = _note(path)
        if isinstance(found, dict):
            return found
        resolved, note = found
        if heading_path is None:
            heading_path = ""
        if not isinstance(heading_path, str):
            return _error("heading_path 必须是字符串（标题路径；没有标题的开头部分用空字符串）")
        current = note.find_section(heading_path)
        if current is None:
            if not normalize_heading_path(heading_path):
                return _error(f"{resolved} 在第一个标题之前没有正文；请给标题路径")
            return _missing_heading(resolved, note, heading_path)
        wanted = current[0]
        distinct: list[tuple[str, str]] = []  # (committer time, section text), oldest first
        for _commit, time, blob, path_then in snapshot.history(resolved):
            version = snapshot.parsed(blob, path_then)
            section = version.find_section(wanted) if version is not None else None
            if section is None:
                continue
            if not distinct or distinct[-1][1] != section[1]:
                distinct.append((time, section[1]))
        if not distinct or distinct[-1][1] != current[1]:  # defensive: the log missed the snapshot's own version
            distinct.append(("", current[1]))
        earlier = distinct[:-1][::-1]
        return {
            "path": resolved,
            "heading_path": wanted,
            "edits_before_snapshot": len(distinct) - 1,
            "first_seen": _short_date(distinct[0][0]) if distinct[0][0] else None,
            "overlap_means": "新章节的句子有多大比例原样出现在这一版里（1 = 全部出现，0 = 一句也没有）",
            "current": {
                "since": _short_date(distinct[-1][0]) if distinct[-1][0] else None,
                "chars": len(current[1]),
                "new_section_overlap": overlap(new_sentences, current[1]),
            },
            "earlier_versions_total": len(earlier),
            "earlier_versions": [
                {"date": _short_date(time), "chars": len(text), "new_section_overlap": overlap(new_sentences, text)}
                for time, text in earlier[:HISTORY_VERSIONS]
            ],
        }

    return {
        "read_section": read_section,
        "search": search,
        "backlinks": backlinks,
        "section_history": section_history,
    }


__all__ = [
    "BACKLINKS_LIMIT",
    "HISTORY_VERSIONS",
    "SEARCH_LIMIT",
    "SECTION_CHARS",
    "LiveVault",
    "ParsedNote",
    "SnapshotMissing",
    "VaultSnapshot",
    "VaultView",
    "build_tools",
    "git_top_level_with_commits",
    "heading_path_at_line",
    "normalize_heading_path",
    "overlap",
    "parse_note",
    "section_body",
]
