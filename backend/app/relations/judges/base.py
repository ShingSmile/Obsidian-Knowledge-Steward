"""Judge protocol, per-run context, and the cross-judge single-L3 rule (T08).

Every relation judge (A1, A2, B, ...) implements :class:`Judge`: given one
new note's :class:`~app.relations.contracts.CandidatePair` list, it returns
one :class:`~app.relations.contracts.PairJudgment` per pair. ``judge_note``
always receives *all* of one new note's candidates in one call -- even a
rule-based judge that scores each candidate independently (A1, A2) needs the
full list so callers can apply :func:`enforce_single_l3` afterwards, and B
needs it because it makes exactly one model call per new note (design doc
§3's "一篇新笔记最多一个合并或取代对象"; task card: B 一篇新笔记一次调用).

``enforce_single_l3`` is deliberately *not* run inside any Judge
implementation: it is shared, system-agnostic post-processing (task card:
"A1 也走这条"), applied once by the caller (``eval/relations/run_judges.py``)
over whatever batch of judgments + pairs it has collected, regardless of
which system produced them.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.relations.contracts import L3, CandidatePair, PairJudgment, Relation
from app.relations.ledger import Ledger
from app.relations.llm import ChatModelConfig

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
    """

    run_id: str
    ledger: Ledger
    chat_config: ChatModelConfig | None
    out_dir: Path


class Judge(Protocol):
    """One relation-judging system (A1, A2, B, ...)."""

    system: str

    def judge_note(self, pairs: list[CandidatePair], ctx: RunContext) -> list[PairJudgment]:
        """Judge every candidate of one new note; ``pairs`` share one new_note."""
        ...


def enforce_single_l3(
    judgments: list[PairJudgment], pairs: list[CandidatePair]
) -> list[PairJudgment]:
    """Keep at most one merge/supersede judgment per new note (design doc §3).

    Groups ``judgments`` by ``new_note_key``. Within a group, if more than
    one judgment's relation is L3 (merge or supersede), only the judgment
    with the highest ``confidence`` is kept; ties -- including the
    rule-based judges' A1/A2, whose ``confidence`` is always ``None`` -- are
    broken by the better (lower) ``recall.fused_rank`` of the judgment's own
    pair (task card: "只保留把握最高的（并列取召回名次靠前）"). Every other
    L3 judgment in the group is downgraded to ``link`` with a
    ``"downgraded_l3"`` flag appended; nothing else about it (evidence,
    confidence, reason, call_ids) changes, so the original judgment is still
    visible to a human auditor.

    Judgments that are already link/none, and new notes with zero or one L3
    judgment, are returned unchanged (the same objects, not copies) -- this
    function never mutates its inputs.
    """
    pair_by_id = {pair.pair_id: pair for pair in pairs}

    l3_indices_by_note: dict[str, list[int]] = {}
    for index, judgment in enumerate(judgments):
        if judgment.relation in L3:
            l3_indices_by_note.setdefault(judgment.new_note_key, []).append(index)

    def _priority_key(index: int) -> tuple[float, float]:
        judgment = judgments[index]
        confidence = judgment.confidence if judgment.confidence is not None else -1.0
        pair = pair_by_id.get(judgment.pair_id)
        fused_rank = float(pair.recall.fused_rank) if pair is not None else _UNKNOWN_RECALL_RANK
        return (-confidence, fused_rank)

    downgrade: set[int] = set()
    for indices in l3_indices_by_note.values():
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
