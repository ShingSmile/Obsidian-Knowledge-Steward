"""A1 and A2: the two rule-based relation judges (no model calls; T08).

A1 ("标题相同就合并", design doc §7.4) and A2 (A1's rule, OR "两路都排第一"
-> supersede) never set ``confidence`` -- there is no score to calibrate,
just a boolean rule -- so :func:`app.relations.judges.base.enforce_single_l3`
always breaks ties between two A1/A2 merge/supersede judgments purely by
recall rank (task card: "A1 也走这条").

2026-11-27 审查修正: the title match is now symmetric and includes the
filename, not just a one-directional "new note's title vs candidate's
title-or-alias" check -- each note (new and candidate alike) contributes
{title, filename, every alias} to its own identity-token set, and the two
sets only need to intersect. This matches T05's title-recall-channel
convention (a candidate can be title-recalled via its filename too) and
also catches a new note whose *alias* equals the candidate's title, which
the original one-directional check missed.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Literal

from app.relations.contracts import CandidatePair, NoteVersion, PairJudgment, Relation
from app.relations.judges.base import RunContext, is_section_pair

# Mirrors app.services.ingest_proposal.SEARCHABLE_TERM_RE / _normalize_title_token
# exactly (task card: "可以导入或按同样规则实现，不要改那个文件"). Reimplemented
# rather than imported so this offline, dependency-light module does not pull in
# ingest_proposal.py's app.config / app.retrieval.strategy / DB-backed imports --
# keep this regex in sync if ingest_proposal.py's ever changes.
_SEARCHABLE_TERM_RE = re.compile(r"[0-9A-Za-z_一-鿿]+")


def normalize_title_token(value: str) -> str:
    """Casefolded concatenation of a title's alphanumeric/CJK runs."""
    return "".join(_SEARCHABLE_TERM_RE.findall(value)).casefold()


def _filename_token(note: NoteVersion) -> str:
    """The note's filename, extension stripped (``Path.stem`` already
    operates on just the final path segment -- same idiom as
    ``app.services.ingest_proposal._format_related_candidate_brief``'s
    ``Path(candidate.path).stem``)."""
    return Path(note.path).stem


def _note_identity_tokens(note: NoteVersion) -> set[str]:
    """{title, filename, every alias} of one note, each normalized via
    :func:`normalize_title_token`; empty normalizations are dropped so two
    notes that both happen to have an unnamed/symbol-only title+filename
    never "match" on that empty string."""
    raw_values = [note.title, _filename_token(note), *note.aliases]
    tokens = {normalize_title_token(value) for value in raw_values}
    tokens.discard("")
    return tokens


def titles_or_aliases_match(new_note: NoteVersion, candidate: NoteVersion) -> bool:
    """True if the two notes' identity-token sets intersect.

    Each note's identity-token set is {title, filename, every alias},
    normalized via :func:`normalize_title_token` (task card, 2026-11-27
    审查修正: "两篇笔记各取 {标题、文件名、全部别名}...两个集合有交集").
    Symmetric by construction -- a new note whose *alias* equals the
    candidate's *title* matches just as well as the reverse.
    """
    return bool(_note_identity_tokens(new_note) & _note_identity_tokens(candidate))


def section_identity_tokens(pair: CandidatePair, side: str) -> set[str]:
    """Identity tokens of one side ("new" / "candidate") of a v2 section pair.

    The last segment of the section's ``heading_path`` (split on `` > ``),
    normalized; if the path is empty or normalizes to nothing, falls back to
    the owning note's {title, filename, aliases} tokens (T15).
    """
    section = pair.new_section if side == "new" else pair.candidate_section
    note = pair.new_note if side == "new" else pair.candidate
    if section is None:
        raise ValueError(f"{pair.pair_id}: replay-v2 pair 缺少 {side}_section")
    last = normalize_title_token(section.heading_path.split(" > ")[-1]) if section.heading_path else ""
    return {last} if last else _note_identity_tokens(note)


def pair_identity_match(pair: CandidatePair) -> bool:
    """Identity match for one pair: section-level for v2 section pairs
    (``base.is_section_pair``), whole-note for v1. A v2 pair missing its
    section fields raises (no silent fallback)."""
    if is_section_pair(pair):
        return bool(section_identity_tokens(pair, "new") & section_identity_tokens(pair, "candidate"))
    return titles_or_aliases_match(pair.new_note, pair.candidate)


def _match_reason(pair: CandidatePair, *, matched: bool = True) -> str:
    what = "两个章节的{标题末级}" if is_section_pair(pair) else "两篇笔记的{标题/文件名/别名}"
    return f"{what}归一后有交集" if matched else f"{what}归一后没有交集"


def _ranked_first_in_bm25_and_vector(pair: CandidatePair) -> bool:
    """True if this candidate is BM25 rank 1 *and* vector rank 1 for this new
    note (task card: "候选在 BM25 和向量两路都排第 1"). Reads straight off
    this pair's own ``recall.channels`` -- each channel's rank there is
    already scoped to this one new note, no cross-pair lookup needed.
    """
    bm25_first = any(hit.channel == "bm25" and hit.rank == 1 for hit in pair.recall.channels)
    vector_first = any(hit.channel == "vector" and hit.rank == 1 for hit in pair.recall.channels)
    return bm25_first and vector_first


class A1Judge:
    """标题相同就合并 (design doc §7.4), extended to filenames and aliases on
    both sides (see ``titles_or_aliases_match``)."""

    system: Literal["A1"] = "A1"

    def judge_note(self, pairs: list[CandidatePair], ctx: RunContext) -> list[PairJudgment]:
        return [self._judge_pair(pair, ctx) for pair in pairs]

    def _judge_pair(self, pair: CandidatePair, ctx: RunContext) -> PairJudgment:
        matched = pair_identity_match(pair)
        relation = Relation.MERGE if matched else Relation.NONE
        reason = (
            _match_reason(pair)
            if matched
            else _match_reason(pair, matched=False)
        )
        return PairJudgment(
            run_id=ctx.run_id,
            system="A1",
            pair_id=pair.pair_id,
            new_note_key=pair.new_note.note_key,
            relation=relation,
            confidence=None,
            status="ok",
            reason=reason,
        )


class A2Judge:
    """A1 的规则，或者候选在 BM25 和向量两路都排第 1 -> supersede (design doc §7.4)。"""

    system: Literal["A2"] = "A2"

    def judge_note(self, pairs: list[CandidatePair], ctx: RunContext) -> list[PairJudgment]:
        return [self._judge_pair(pair, ctx) for pair in pairs]

    def _judge_pair(self, pair: CandidatePair, ctx: RunContext) -> PairJudgment:
        matched_title = pair_identity_match(pair)
        matched_rank = _ranked_first_in_bm25_and_vector(pair)
        relation = Relation.SUPERSEDE if (matched_title or matched_rank) else Relation.NONE
        if matched_title:
            reason = _match_reason(pair)
        elif matched_rank:
            reason = "候选在 BM25 和向量两路召回里都排第 1"
        else:
            reason = _match_reason(pair, matched=False) + "，且未同时在 BM25 和向量两路排第 1"
        return PairJudgment(
            run_id=ctx.run_id,
            system="A2",
            pair_id=pair.pair_id,
            new_note_key=pair.new_note.note_key,
            relation=relation,
            confidence=None,
            status="ok",
            reason=reason,
        )
