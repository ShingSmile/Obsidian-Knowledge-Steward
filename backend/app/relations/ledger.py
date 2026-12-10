"""Cost ledger for model calls (chat + embedding), and its summary stats.

Every model call the relation module makes -- an OpenAI-compatible chat
completion via :func:`app.relations.llm.chat`, or an embedding call made
elsewhere while indexing -- is recorded as one
:class:`~app.relations.contracts.UsageRecord` line in an append-only JSONL
ledger file (one line per HTTP attempt; see the T03 task card,
``.handover/modules/relation/tasks/T03-模型客户端与成本账本.md``). The five
private per-run data types -- including this ledger -- live under
``app.relations.paths.replay_dir()``; this module itself stays agnostic
about the exact file name, since that is a caller choice (``Ledger`` just
takes a path).

``summarize()`` turns those lines into the per-note cost figures the
design doc's "cost_100" metric needs. It never silently prices an unpriced
model's calls at 0: a call whose model has no complete price entry is
tallied separately in ``unpriced_call_count`` and left out of every cost
figure (see ``cost_of``'s docstring for why).
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from statistics import median
from typing import Literal
import json
import threading
import uuid

from app.relations.contracts import UsageRecord
from app.relations.jsonl import append_jsonl, read_jsonl

# One process-wide lock for every ledger append (E2): the live analysis
# judges a note's sections on several threads, and a long row is more than
# one buffered write, so two unlocked appends could interleave inside a line.
_APPEND_LOCK = threading.Lock()


class Ledger:
    """Append-only JSONL store of :class:`UsageRecord` rows at ``path``.

    ``append`` is safe to call from several threads at once: each row is
    written whole before the next one starts (E2).
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def append(self, record: UsageRecord) -> None:
        with _APPEND_LOCK:
            append_jsonl(self.path, [record])

    def records(self) -> list[UsageRecord]:
        if not self.path.exists():
            return []
        rows = read_jsonl(self.path, UsageRecord)
        return [row for row in rows if isinstance(row, UsageRecord)]


def load_prices(path: Path | str) -> dict[str, object]:
    """Load the price table as-is (see ``eval/relations/prices.json``).

    This module never invents or fills in a price: it only reads whatever
    is on disk, which may still be ``null`` for a model nobody has priced
    yet (``cost_of`` then reports that call as unpriced, not free).
    """
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def cost_of(record: UsageRecord, prices: dict[str, object]) -> float | None:
    """Cost of one ledger row in the price table's currency, or ``None``.

    ``cost = (input - cached) * input_per_mtok + cached * cached_input_per_mtok
    + output * output_per_mtok``, with every ``*_per_mtok`` price quoted per
    1,000,000 tokens (task card §"任务方案与取舍").

    Returns ``None`` -- never ``0.0`` -- whenever ``record.model`` is
    missing from ``prices["models"]``, or any of the three ``*_per_mtok``
    fields that model entry needs is still ``null``/non-numeric: an
    unpriced call must never be silently costed at 0, it must be left for
    the caller (``summarize``) to count as unpriced instead.
    """
    models = prices.get("models")
    model_price = models.get(record.model) if isinstance(models, dict) else None
    if not isinstance(model_price, dict):
        return None

    input_per_mtok = model_price.get("input_per_mtok")
    cached_per_mtok = model_price.get("cached_input_per_mtok")
    output_per_mtok = model_price.get("output_per_mtok")
    if not (_is_number(input_per_mtok) and _is_number(cached_per_mtok) and _is_number(output_per_mtok)):
        return None

    uncached_input_tokens = record.input_tokens - record.cached_input_tokens
    total = (
        uncached_input_tokens * input_per_mtok
        + record.cached_input_tokens * cached_per_mtok
        + record.output_tokens * output_per_mtok
    )
    return total / 1_000_000


def summarize(
    records: Sequence[UsageRecord],
    prices: dict[str, object],
    *,
    kinds: tuple[str, ...] = ("chat",),
) -> dict[str, object]:
    """Aggregate ``records`` into the per-note cost figures T03 needs.

    Only records whose ``kind`` is in ``kinds`` are considered (the
    default, ``("chat",)``, excludes the one-off ``kind="embedding"``,
    ``system="index"`` whole-library vectorising cost, which the design
    doc says to report separately from per-new-note cost).

    Per-note figures (mean / p50 / p95 / cost per 100 notes) are grouped by
    ``new_note_key`` and built only from calls whose cost is known via
    ``cost_of``; a call that comes back unpriced is counted in
    ``unpriced_call_count`` and excluded from every cost figure below
    (never averaged in as 0). A record with no ``new_note_key`` still
    counts toward ``call_count``/``total_cost`` but cannot join any note's
    per-note total.
    """
    scoped = [record for record in records if record.kind in kinds]

    per_note_cost: dict[str, float] = {}
    unpriced_call_count = 0
    priced_call_count = 0
    total_cost = 0.0

    for record in scoped:
        cost = cost_of(record, prices)
        if cost is None:
            unpriced_call_count += 1
            continue
        priced_call_count += 1
        total_cost += cost
        if record.new_note_key is not None:
            per_note_cost[record.new_note_key] = per_note_cost.get(record.new_note_key, 0.0) + cost

    note_costs = sorted(per_note_cost.values())
    note_count = len(note_costs)
    mean_cost_per_note = (sum(note_costs) / note_count) if note_count else 0.0
    p50_cost_per_note = float(median(note_costs)) if note_count else 0.0
    p95_cost_per_note = _nearest_rank_percentile(note_costs, percentile=0.95)

    return {
        "kinds": list(kinds),
        "call_count": len(scoped),
        "priced_call_count": priced_call_count,
        "unpriced_call_count": unpriced_call_count,
        "note_count": note_count,
        "total_cost": round(total_cost, 6),
        "mean_cost_per_note": round(mean_cost_per_note, 6),
        "p50_cost_per_note": round(p50_cost_per_note, 6),
        "p95_cost_per_note": round(p95_cost_per_note, 6),
        "cost_per_100_notes": round(mean_cost_per_note * 100, 6),
    }


def record_embedding_usage(
    ledger: Ledger,
    *,
    run_id: str,
    provider: str,
    model: str,
    input_tokens: int,
    latency_ms: int,
    status: Literal["ok", "failed"],
    error: str | None = None,
    new_note_key: str | None = None,
    flags: Sequence[str] = (),
) -> UsageRecord:
    """Record one embedding call's usage and append it to ``ledger``.

    ``system`` is always ``"index"`` and ``kind`` is always ``"embedding"``
    (embeddings never go through :func:`app.relations.llm.chat`, which is
    chat-only). Pass ``new_note_key`` only when this call is vectorising
    one specific new note, so its cost rolls into that note's per-note
    total in ``summarize()``; leave it ``None`` for the one-off
    whole-library indexing cost, which stays unattributed to any note
    (contracts.py's ``UsageRecord.system`` docstring).

    There is no HTTP call here to time from the inside, so ``started_at``
    is back-computed from ``latency_ms`` (``now - latency_ms``) rather than
    stamped at call time, unlike ``llm.chat()`` which times its own
    request.
    """
    started_at = datetime.now(timezone.utc) - timedelta(milliseconds=latency_ms)
    record = UsageRecord(
        call_id=uuid.uuid4().hex,
        run_id=run_id,
        system="index",
        kind="embedding",
        new_note_key=new_note_key,
        provider=provider,
        model=model,
        prompt_version=None,
        input_tokens=input_tokens,
        cached_input_tokens=0,
        output_tokens=0,
        latency_ms=latency_ms,
        status=status,
        error=error,
        started_at=started_at,
        flags=list(flags),
    )
    ledger.append(record)
    return record


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _nearest_rank_percentile(values: Sequence[float], *, percentile: float) -> float:
    """Nearest-rank percentile, matching ``ask_answer_benchmark_scoring``'s
    ``_nearest_rank_percentile`` (same rank formula, generalised to floats).
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = ceil(percentile * len(ordered))
    index = max(0, min(rank - 1, len(ordered) - 1))
    return ordered[index]
