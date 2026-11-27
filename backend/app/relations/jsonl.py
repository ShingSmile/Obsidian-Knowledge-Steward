"""JSONL read/write helpers for the relation module's private data files."""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel

from app.relations.contracts import LabelRecord


def read_jsonl(path: Path, model: type[BaseModel]) -> list[BaseModel]:
    """Read one ``model`` instance per non-blank line of a JSONL file."""
    records: list[BaseModel] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            records.append(model.model_validate_json(line))
    return records


def append_jsonl(path: Path, records: Iterable[BaseModel]) -> None:
    """Append records to a JSONL file, one compact JSON object per line.

    Creates the parent directory and the file itself if they do not exist
    yet (first write for a given annotator/run).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(record.model_dump_json())
            handle.write("\n")


def latest_labels(
    records: Iterable[LabelRecord],
) -> dict[tuple[str, str], LabelRecord]:
    """Collapse label records to the latest one per (pair_id, annotator).

    ``labels.<annotator>.jsonl`` is append-only, so an annotator can relabel
    a pair by appending a new record; only the record with the greatest
    ``labeled_at`` is authoritative for a given ``(pair_id, annotator)`` key.
    On an exact ``labeled_at`` tie, whichever record appears later in
    ``records`` wins.
    """
    latest: dict[tuple[str, str], LabelRecord] = {}
    for record in records:
        key = (record.pair_id, record.annotator)
        current = latest.get(key)
        if current is None or record.labeled_at >= current.labeled_at:
            latest[key] = record
    return latest
