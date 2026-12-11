from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field, model_validator


def _is_none(value: object) -> bool:
    return value is None


def _omitted_when_none() -> Any:
    """Default ``None``, and the key is left out of the dumped dict / JSON
    when the value is ``None`` (T18). Used only for the optional fields T18
    added (and the three ``UsageRecord`` fields E0 added, and E4a's
    ``UsageRecord.cached_from``), so every record
    written before them dumps byte-for-byte as it always did; fields that
    already existed keep writing ``null``."""
    return Field(default=None, exclude_if=_is_none)


class Relation(str, Enum):
    """The four relations a candidate pair can be judged as (design doc §3)."""

    MERGE = "merge"
    SUPERSEDE = "supersede"
    LINK = "link"
    NONE = "none"


# Relations whose execution rewrites a note's content or which note "counts"
# as current (risk level L3 in the design doc; always requires user approval).
L3: frozenset[Relation] = frozenset({Relation.MERGE, Relation.SUPERSEDE})


class NoteVersion(BaseModel):
    """A full-text snapshot of one note at a specific commit."""

    note_key: str
    path: str
    title: str
    commit: str
    first_add_time: datetime
    folder: str
    tags: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    properties: dict[str, Any] = Field(default_factory=dict)
    content: str
    char_count: int


class RecallChannelHit(BaseModel):
    """One retrieval channel's hit on a candidate note."""

    channel: Literal["title", "bm25", "vector", "link"]
    rank: int
    score: float
    detail: dict[str, Any] = Field(default_factory=dict)


class RecallInfo(BaseModel):
    """Fused recall result across all channels for one candidate pair."""

    fused_rank: int
    fused_score: float
    channels: list[RecallChannelHit] = Field(default_factory=list)


class Segment(BaseModel):
    """One excerpt of a note's text, used to build judge-facing materials."""

    source: Literal["new", "candidate"]
    heading_path: str | None = None
    start_line: int
    end_line: int
    text: str


class Materials(BaseModel):
    """Pre-built reading materials handed to a relation judge for one pair."""

    new_note_text: str
    new_note_truncated: bool
    candidate_summary: str
    candidate_segments: list[Segment] = Field(default_factory=list)
    # v2 (section-pair) semantics only: the new note's own title + first 20
    # headings, so a judge reading one of its sections can still see where
    # that section sits in the whole note. Optional and unset by v1
    # Materials (whole-note pairs have no separate "outline" to show).
    new_outline: str | None = None


class SectionRef(BaseModel):
    """One heading-delimited section of a note (v2: the judgment unit).

    ``section_id`` is this section's stable identifier within its note;
    ``heading_path`` is its full heading breadcrumb (e.g. ``"H1 > H2"``);
    ``start_line``/``end_line`` locate it in the note's full text;
    ``char_count`` is ``len(text)``, kept alongside rather than recomputed
    so callers never need the full text just to report a length.
    """

    section_id: str
    heading_path: str
    start_line: int
    end_line: int
    text: str
    char_count: int


class CandidatePair(BaseModel):
    """One (new note, candidate note) pair awaiting judgment or labeling.

    ``new_section``/``candidate_section`` are the v2 (section-pair) judgment
    unit -- both optional so a v1 (whole-note) pair, frozen before this
    field existed, still parses unchanged with both resolving to ``None``.
    v2's own ``build_pairs.py --check`` is expected to require both set;
    this contract itself does not enforce that (T11 scope: contract only,
    no pair-building changes -- see the task card).

    W6b (W2 评审稿第 8 节, user-confirmed 2026-12-01) widened three fields so
    the live analysis (``app.writeback.analyze``) can build its pairs with this
    same type and hand them to the same judge: ``source`` and ``split`` also
    accept ``"live"``, and ``snapshot_commit`` may be ``""`` (a live pair is
    read off the vault on disk, not a commit; plain ``str`` already allowed
    that). Widening only: every frozen replay pair parses and serializes
    exactly as before. Live pairs use ``dataset_version="live-v2"``.

    T18 (M3 hard sets) adds two ``source`` values: ``"revision"`` (pairs
    replayed from a note's own revisions, ``dataset_version="revision-v1"``)
    and ``"planted"`` (pairs from a small library with planted cases,
    ``dataset_version="planted-v1"``). Both are section pairs.
    """

    pair_id: str
    dataset_version: str
    source: Literal["replay", "live", "revision", "planted"] = "replay"
    split: Literal["dev", "test", "live"]
    # "" for a live pair (no commit); a replay pair always has its commit.
    snapshot_commit: str
    new_note: NoteVersion
    candidate: NoteVersion
    new_section: SectionRef | None = None
    candidate_section: SectionRef | None = None
    recall: RecallInfo
    materials: Materials

    def for_annotation(self) -> dict[str, Any]:
        """Build the blind annotation-page view of this pair.

        Deliberately excludes ``recall``, ``materials``, ``split`` and any
        score field: the annotator must stay blind to retrieval signals and
        the dev/test split, and must not see the judge-facing materials
        (which are built by a different, possibly biased, pipeline step).

        When ``new_section`` and ``candidate_section`` are both set (v2),
        also includes each section's ``heading_path``/``text`` under
        ``new_section``/``candidate_section`` -- nothing else off
        ``SectionRef`` (no ``section_id``, line numbers or ``char_count``),
        the same "just enough to read, nothing retrieval- or
        scoring-shaped" rule as the rest of this view. A v1 pair (either
        field ``None``) keeps the exact pre-v2 output: neither key appears.
        """

        def _note_view(note: NoteVersion) -> dict[str, Any]:
            return {
                "title": note.title,
                "path": note.path,
                "folder": note.folder,
                "first_add_time": note.first_add_time,
                "content": note.content,
            }

        def _section_view(section: SectionRef) -> dict[str, Any]:
            return {"heading_path": section.heading_path, "text": section.text}

        view: dict[str, Any] = {
            "pair_id": self.pair_id,
            "new_note": _note_view(self.new_note),
            "candidate": _note_view(self.candidate),
        }
        if self.new_section is not None and self.candidate_section is not None:
            view["new_section"] = _section_view(self.new_section)
            view["candidate_section"] = _section_view(self.candidate_section)
        return view


class LabelRecord(BaseModel):
    """One annotator's label for one pair. Append-only; latest wins.

    T18: ``annotator="program"`` marks a label given by a program from what
    actually happened in a library (the M3 hard sets), not by a person.
    ``accepted`` lists every relation counted as right on this pair (unset
    means ``[label]``); a program label sometimes only knows "merge or
    supersede" vs "neither", so it may list more than one. It must be
    non-empty and contain ``label``. ``category`` names the hard-case group
    the pair belongs to, for per-group scoring. Both are left out of the
    written JSON when unset, so the human labels read and write unchanged.
    """

    pair_id: str
    annotator: Literal["primary", "second", "program"]
    label: Relation
    sure: bool
    note: str | None = None
    guideline_version: str
    tool_version: str
    labeled_at: datetime
    accepted: list[Relation] | None = _omitted_when_none()
    category: str | None = _omitted_when_none()

    @model_validator(mode="after")
    def _accepted_holds_label(self) -> "LabelRecord":
        if self.accepted is not None:
            if not self.accepted:
                raise ValueError(f"{self.pair_id}: accepted 不能是空列表")
            if self.label not in self.accepted:
                raise ValueError(
                    f"{self.pair_id}: label={self.label.value} 不在 accepted="
                    f"{[relation.value for relation in self.accepted]} 里"
                )
        return self


class Evidence(BaseModel):
    """One quoted, located piece of evidence backing a judgment."""

    source: str
    quote: str
    location: str
    verified: bool


class ReadStep(BaseModel):
    """One step of a judge's read trace (what it looked at and why)."""

    step: int
    action: str
    target: str
    reason: str


class PairJudgment(BaseModel):
    """One system's judgment of one candidate pair, with its evidence trail.

    T18: ``system`` also takes ``"Bplus"`` (shown as "B+" in reports; run ids
    and directory names use it as a prefix, so no "+") and ``"C0"``.
    ``rule_refs`` lists the guide rules the judge says it used: ``[]`` means
    "no rule applied", ``None`` means this judge carries no guide.
    ``escalated`` says whether this pair was sent on for checking. Both are
    left out of the written JSON when ``None``, so existing judgments read
    and write unchanged.
    """

    run_id: str
    system: Literal["A1", "A2", "B", "Bplus", "C", "C0", "D"]
    pair_id: str
    new_note_key: str
    relation: Relation
    confidence: float | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    read_trace: list[ReadStep] = Field(default_factory=list)
    call_ids: list[str] = Field(default_factory=list)
    status: Literal["ok", "failed"]
    flags: list[str] = Field(default_factory=list)
    reason: str | None = None
    rule_refs: list[str] | None = _omitted_when_none()
    escalated: bool | None = _omitted_when_none()


class UsageRecord(BaseModel):
    """One model call (chat or embedding), for the cost ledger."""

    call_id: str
    run_id: str
    # "index" = vectorising the library while building snapshot indexes; it is
    # a one-off cost and is reported separately from per-new-note cost.
    # "guide" (T18) = extracting the writing guide; it goes into the cost ledger.
    system: Literal["A1", "A2", "B", "Bplus", "C", "C0", "D", "index", "guide"]
    kind: Literal["chat", "embedding"]
    new_note_key: str | None = None
    provider: str
    model: str
    prompt_version: str | None = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    status: Literal["ok", "failed"]
    error: str | None = None
    started_at: datetime
    # e.g. "usage_missing" (provider returned no usage), "truncated" (finish_reason=length)
    flags: list[str] = Field(default_factory=list)
    # E0: what the provider reported about a successful chat reply; failed
    # attempts and embedding calls never carry them. ``reasoning_tokens`` is
    # ``usage.completion_tokens_details.reasoning_tokens`` -- already counted
    # in ``output_tokens`` (cost is unchanged), kept on its own so thinking
    # can be compared. ``served_model`` / ``system_fingerprint`` are the
    # reply's top-level ``model`` / ``system_fingerprint`` (which model
    # version answered, for comparing runs across days). Left out of the
    # written JSON when unset, so older rows read and write unchanged.
    reasoning_tokens: int | None = _omitted_when_none()
    served_model: str | None = _omitted_when_none()
    system_fingerprint: str | None = _omitted_when_none()
    # E4a: set only on a judgment-cache hit row (its flags carry "cache_hit";
    # no request was sent, token counts are 0): the ``call_id`` of the call
    # that produced the cached reply. Left out of the written JSON when unset.
    cached_from: str | None = _omitted_when_none()


class RunManifest(BaseModel):
    """Provenance record for one run of a relation-module CLI.

    ``official`` is derived from ``git_dirty``: a run started from a dirty
    working tree can never be official, so its numbers cannot be written
    into the project tracker.
    """

    run_id: str
    argv: list[str]
    started_at: datetime
    finished_at: datetime | None = None
    git_commit: str
    git_dirty: bool
    git_diff_sha256: str | None = None
    inputs: dict[str, str] = Field(default_factory=dict)
    outputs: dict[str, str] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def official(self) -> bool:
        return not self.git_dirty
