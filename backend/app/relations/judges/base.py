"""Judge protocol, per-run context, and the cross-judge single-L3 rule (T08,
extended by T15 for v2 section-pair data).

Every relation judge (A1, A2, B, ...) implements :class:`Judge`: given one
*judgment unit*'s :class:`~app.relations.contracts.CandidatePair` list, it
returns one :class:`~app.relations.contracts.PairJudgment` per pair.
``judge_note`` always receives *all* of one unit's candidates in one call --
even a rule-based judge that scores each candidate independently (A1, A2)
needs the full list so callers can apply :func:`enforce_single_l3`
afterwards, and B needs it because it makes exactly one model call per unit
(design doc §3's "一篇新笔记最多一个合并或取代对象"; task card: B 一篇新笔
记一次调用).

The judgment unit depends on the pairs' ``dataset_version``: for v1
(whole-note, ``dataset_version="replay-v1"``) pairs it is one new note (all
its candidates, across every section there ever was -- v1 has no section
concept); for v2 (section-pair, ``dataset_version="replay-v2"``) pairs it is
one new *section* (T15 task card: "一个新章节一次 B 调用"). Grouping pairs
into units is ``eval/relations/run_judges.py``'s job, not this module's --
every ``Judge`` here just trusts that whatever list it is handed already
shares one unit.

``enforce_single_l3`` is deliberately *not* run inside any Judge
implementation: it is shared, system-agnostic post-processing (task card:
"A1 也走这条"), applied once by the caller (``eval/relations/run_judges.py``)
over whatever batch of judgments + pairs it has collected, regardless of
which system produced them. It groups by the same unit as above (one new
note for v1, one new note's one section for v2 -- task card: "同一新笔记的
两个不同新章节各自可以有一个合并/取代").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from app.relations.contracts import L3, CandidatePair, PairJudgment, Relation
from app.relations.judge_cache import JudgeCache
from app.relations.ledger import Ledger
from app.relations.llm import ChatModelConfig

# Dataset versions whose pairs are always section pairs (W6b): a pair of one of
# these versions that lacks a section field is an error, never silently
# handled as a whole-note pair. "replay-v2" is the frozen replay data;
# "live-v2" is what the live analysis (app.writeback.analyze) builds;
# "revision-v1" / "planted-v1" are the two M3 hard sets (T18), same record
# shape as "replay-v2".
# M4a: the teacher's training data ("teacher-early-v1") and its holdout entry
# ("teacher-holdout-v1"), section pairs of one snapshot in which every new
# note is already present (app.relations.teacher_pairs); run_verify.py hides
# the new note from C's actions on these.
TEACHER_DATASET_VERSIONS: frozenset[str] = frozenset({"teacher-early-v1", "teacher-holdout-v1"})
SECTION_PAIR_DATASET_VERSIONS: frozenset[str] = frozenset(
    {"replay-v2", "live-v2", "revision-v1", "planted-v1"}
) | TEACHER_DATASET_VERSIONS


def is_section_pair(pair: CandidatePair) -> bool:
    """True when ``pair`` is a v2 section pair (judged per new section).

    W6b widened this from ``dataset_version == "replay-v2"`` (W2 评审稿第 8
    节) so the live analysis's pairs take the very same path: a pair counts as
    a section pair when its ``dataset_version`` is one of
    :data:`SECTION_PAIR_DATASET_VERSIONS`, **or** both ``new_section`` and
    ``candidate_section`` are set. Every frozen ``replay-v2`` pair answers
    ``True`` and every frozen ``replay-v1`` pair (no section fields) ``False``,
    exactly as before. The one shared definition for ``single_call.is_v2_pair``,
    :func:`_l3_group_key` and ``rules.pair_identity_match``.
    """
    if pair.dataset_version in SECTION_PAIR_DATASET_VERSIONS:
        return True
    return pair.new_section is not None and pair.candidate_section is not None


# Sentinel recall rank for a judgment whose pair_id is missing from the
# ``pairs`` list handed to enforce_single_l3. Should not happen in normal
# use (every judgment is produced from some pair in the same batch), but
# this keeps the tie-break total instead of raising KeyError on a caller
# bug, and never lets a missing pair win a tie it has no rank evidence for.
_UNKNOWN_RECALL_RANK = float("inf")


@dataclass(frozen=True)
class RunContext:
    """Everything a Judge needs besides the pairs it is judging.

    ``chat_config`` is ``None`` for rule-based judges (A1, A2), which never
    call a model; :class:`~app.relations.judges.single_call.BJudge` requires
    it to be set. ``out_dir`` is the run's private output directory -- B
    writes ``traces.jsonl`` there; A1/A2 do not use it.

    ``give_up_at`` (E2) is a ``time.monotonic()`` instant after which B makes
    no more model calls (passed on to :func:`~app.relations.llm.chat`); the
    live analysis sets it from its per-note budget. ``None`` -- the default,
    and what the eval scripts use -- means no limit.

    ``judge_cache`` / ``cache_not_before`` (E4a) are passed on to every
    :func:`~app.relations.llm.chat` call (``cache`` / ``cache_not_before``);
    B and the agent loop write an accepted reply into ``judge_cache``. Only
    the live analysis sets them; ``None`` -- the default, and what every eval
    script uses -- means no cache: requests, ledger and results as before.
    """

    run_id: str
    ledger: Ledger
    chat_config: ChatModelConfig | None
    out_dir: Path
    give_up_at: float | None = None
    judge_cache: JudgeCache | None = None
    cache_not_before: datetime | None = None


class Judge(Protocol):
    """One relation-judging system (A1, A2, B, ...)."""

    system: str

    def judge_note(self, pairs: list[CandidatePair], ctx: RunContext) -> list[PairJudgment]:
        """Judge every candidate of one new note; ``pairs`` share one new_note."""
        ...


def _l3_group_key(judgment: PairJudgment, pair: CandidatePair | None) -> tuple[str, ...]:
    """The grouping key :func:`enforce_single_l3` uses for one judgment.

    A v1 pair (``pair.new_section is None``) groups by new note alone --
    unchanged from T08. A v2 section pair (:func:`is_section_pair`: a
    ``replay-v2`` / ``live-v2`` pair, or any pair with both section fields)
    groups by ``(new_note_key, new_section.section_id)`` instead, so a
    note's two different new sections are judged for "too many L3s"
    independently (task card: "同一新笔记的两个不同新章节各自可以有一个合
    并/取代"). Falls back to grouping by new note alone when ``pair`` is
    ``None`` (its pair_id was not found in the ``pairs`` list handed to
    ``enforce_single_l3`` -- should not happen in normal use; see
    ``_UNKNOWN_RECALL_RANK``). Raises if ``pair.dataset_version`` is
    ``"replay-v2"`` (or ``"live-v2"``) but ``new_section`` is missing: that
    must error, never silently re-group that judgment by new note alone (task
    card: "v2 pair 缺章节字段时报错，不要静默退回按新笔记分组").
    """
    if pair is None:
        return (judgment.new_note_key,)
    if is_section_pair(pair):
        if pair.new_section is None:
            raise ValueError(
                f"{pair.pair_id}: dataset_version={pair.dataset_version} 但缺少 new_section，"
                "enforce_single_l3 无法按新章节分组"
            )
        return (judgment.new_note_key, pair.new_section.section_id)
    return (judgment.new_note_key,)


def enforce_single_l3(
    judgments: list[PairJudgment], pairs: list[CandidatePair]
) -> list[PairJudgment]:
    """Keep at most one merge/supersede judgment per judgment unit (design
    doc §3; T15: the unit is one new note for v1 pairs, one new note's one
    section for v2 pairs -- see :func:`_l3_group_key`).

    Groups ``judgments`` by that unit. Within a group, if more than one
    judgment's relation is L3 (merge or supersede), only the judgment with
    the highest ``confidence`` is kept; ties -- including the rule-based
    judges' A1/A2, whose ``confidence`` is always ``None`` -- are broken by
    the better (lower) ``recall.fused_rank`` of the judgment's own pair
    (task card: "只保留把握最高的（并列取召回名次靠前）"). Every other L3
    judgment in the group is downgraded to ``link`` with a
    ``"downgraded_l3"`` flag appended; nothing else about it (evidence,
    confidence, reason, call_ids) changes, so the original judgment is still
    visible to a human auditor.

    Judgments that are already link/none, and units with zero or one L3
    judgment, are returned unchanged (the same objects, not copies) -- this
    function never mutates its inputs.
    """
    pair_by_id = {pair.pair_id: pair for pair in pairs}

    l3_indices_by_group: dict[tuple[str, ...], list[int]] = {}
    for index, judgment in enumerate(judgments):
        if judgment.relation in L3:
            key = _l3_group_key(judgment, pair_by_id.get(judgment.pair_id))
            l3_indices_by_group.setdefault(key, []).append(index)

    def _priority_key(index: int) -> tuple[float, float]:
        judgment = judgments[index]
        confidence = judgment.confidence if judgment.confidence is not None else -1.0
        pair = pair_by_id.get(judgment.pair_id)
        fused_rank = float(pair.recall.fused_rank) if pair is not None else _UNKNOWN_RECALL_RANK
        return (-confidence, fused_rank)

    downgrade: set[int] = set()
    for indices in l3_indices_by_group.values():
        if len(indices) <= 1:
            continue
        ordered = sorted(indices, key=_priority_key)
        downgrade.update(ordered[1:])

    if not downgrade:
        return list(judgments)

    result: list[PairJudgment] = []
    for index, judgment in enumerate(judgments):
        if index in downgrade:
            result.append(
                judgment.model_copy(
                    update={
                        "relation": Relation.LINK,
                        "flags": [*judgment.flags, "downgraded_l3"],
                    }
                )
            )
        else:
            result.append(judgment)
    return result
