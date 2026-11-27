from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field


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


class CandidatePair(BaseModel):
    """One (new note, candidate note) pair awaiting judgment or labeling."""

    pair_id: str
    dataset_version: str
    source: Literal["replay"] = "replay"
    split: Literal["dev", "test"]
    snapshot_commit: str
    new_note: NoteVersion
    candidate: NoteVersion
    recall: RecallInfo
    materials: Materials

    def for_annotation(self) -> dict[str, Any]:
        """Build the blind annotation-page view of this pair.

        Deliberately excludes ``recall``, ``materials``, ``split`` and any
        score field: the annotator must stay blind to retrieval signals and
        the dev/test split, and must not see the judge-facing materials
        (which are built by a different, possibly biased, pipeline step).
        """

        def _note_view(note: NoteVersion) -> dict[str, Any]:
            return {
                "title": note.title,
                "path": note.path,
                "folder": note.folder,
                "first_add_time": note.first_add_time,
                "content": note.content,
            }

        return {
            "pair_id": self.pair_id,
            "new_note": _note_view(self.new_note),
            "candidate": _note_view(self.candidate),
        }


class LabelRecord(BaseModel):
    """One annotator's label for one pair. Append-only; latest wins."""

    pair_id: str
    annotator: Literal["primary", "second"]
    label: Relation
    sure: bool
    note: str | None = None
    guideline_version: str
    tool_version: str
    labeled_at: datetime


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
    """One system's judgment of one candidate pair, with its evidence trail."""

    run_id: str
    system: Literal["A1", "A2", "B", "C", "D"]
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


class UsageRecord(BaseModel):
    """One model call (chat or embedding), for the cost ledger."""

    call_id: str
    run_id: str
    # "index" = vectorising the library while building snapshot indexes; it is
    # a one-off cost and is reported separately from per-new-note cost.
    system: Literal["A1", "A2", "B", "C", "D", "index"]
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
