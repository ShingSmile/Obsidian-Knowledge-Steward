"""Where the live vault guide lives, how it is read, and how it gets approved (E3b0).

Everything sits under ``<live_dir>/guide/`` (``live_dir`` = ``Settings.relation_live_dir``):

    draft/        the latest extraction, whole (guide.json, guide.md, scan.json,
                  trace.jsonl). Replaced as a whole by each
                  extraction. Live judging never reads it.
    ledger.jsonl  append-only: every model call of every extraction (kept when the
                  draft is replaced and when approvals change).
    guide.json    the active guide (+ guide.md next to it). Written only by
                  :func:`approve_rules`: the draft's ``vault`` and ``kinds`` plus
                  the rules the owner named, copied unchanged (ids kept).

Approving no rule at all removes the active guide: no guide, rather than a guide
that carries only folder summaries nobody confirmed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from typing import Any, Sequence

from app.relations.guide.schema import load_guide, render_guide, validate_guide


def guide_dir(live_dir: Path) -> Path:
    return Path(live_dir) / "guide"


def draft_dir(live_dir: Path) -> Path:
    return guide_dir(live_dir) / "draft"


def active_guide_path(live_dir: Path) -> Path:
    return guide_dir(live_dir) / "guide.json"


def load_active_guide(live_dir: Path) -> dict[str, Any] | None:
    """The approved guide, ``None`` when there is none; ``ValueError`` when the
    file exists but is unreadable or invalid (a half guide must not reach a model)."""
    path = active_guide_path(live_dir)
    if not path.exists():
        return None
    return load_guide(path)


def load_draft_guide(live_dir: Path) -> dict[str, Any] | None:
    """The draft's guide, ``None`` when there is no draft guide; ``ValueError`` when unusable."""
    path = draft_dir(live_dir) / "guide.json"
    if not path.exists():
        return None
    return load_guide(path)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def approve_rules(live_dir: Path, rule_ids: Sequence[str]) -> dict[str, Any] | None:
    """Write the active guide from the draft's rules named in ``rule_ids`` and return it.

    An id the draft does not have raises ``ValueError`` and nothing is written;
    an empty list removes the active guide and returns ``None``.
    """
    ids = list(dict.fromkeys(rule_ids))
    active = active_guide_path(live_dir)
    if not ids:
        for path in (active, active.with_suffix(".md")):
            path.unlink(missing_ok=True)
        return None
    draft = load_draft_guide(live_dir)
    if draft is None:
        raise ValueError("没有草稿，先运行提取")
    by_id = {rule["id"]: rule for rule in draft["rules"]}
    unknown = [rule_id for rule_id in ids if rule_id not in by_id]
    if unknown:
        raise ValueError(f"草稿里没有这些规则编号：{unknown}")
    chosen = set(ids)
    guide = validate_guide({
        "vault": draft["vault"],
        "kinds": draft["kinds"],
        "rules": [rule for rule in draft["rules"] if rule["id"] in chosen],
    })
    guide_dir(live_dir).mkdir(parents=True, exist_ok=True)
    _atomic_write(active.with_suffix(".md"), render_guide(guide))
    _atomic_write(active, json.dumps(guide, ensure_ascii=False, indent=2) + "\n")
    return guide


def replace_draft(live_dir: Path, new_dir: Path) -> None:
    """Swap ``new_dir`` (a finished extraction output) in as ``draft/``, dropping the old one.

    ``new_dir`` should be on the same filesystem (e.g. made under ``guide_dir``)."""
    target = draft_dir(live_dir)
    old = target.with_name("draft.old")
    shutil.rmtree(old, ignore_errors=True)
    if target.exists():
        os.replace(target, old)
    os.replace(new_dir, target)
    shutil.rmtree(old, ignore_errors=True)


__all__ = [
    "active_guide_path",
    "approve_rules",
    "draft_dir",
    "guide_dir",
    "load_active_guide",
    "load_draft_guide",
    "replace_draft",
]
