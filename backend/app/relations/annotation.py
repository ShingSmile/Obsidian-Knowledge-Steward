"""T07: annotation-page export, label import, and second-annotator sampling.

Built on the T02 contracts (``CandidatePair.for_annotation()``,
``LabelRecord``) and the JSONL helpers in ``jsonl.py`` -- this module does
not change either. See ``docs/标注规范.md`` for the labeling guideline shown
to annotators (the page only embeds its three-question summary, never the
full text) and
``.handover/modules/relation/tasks/T07-标注页与第二标注抽样.md`` for the task
this implements.

Three entry points, one per acceptance bullet:

* :func:`export_annotation_page` -- render the single-file HTML page.
* :func:`import_labels` -- validate and append-only import one exported
  label file into ``labels.<annotator>.jsonl``.
* :func:`sample_second` -- stratified sample of pair_ids for the second
  annotator.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import random
from typing import Any

from pydantic import ValidationError

from app.relations.contracts import CandidatePair, LabelRecord, Relation

# Must track docs/标注规范.md's own "版本：vN" header. Kept as a constant
# here (not scraped out of the markdown) so a guideline-text edit cannot
# silently change what gets stamped on exported labels; bump this by hand
# when that document's version changes.
GUIDELINE_VERSION = "v1"

# This module's own export/import format (template structure + JS
# behaviour), independent of the guideline *text* version above.
TOOL_VERSION = "annotate-v1"

ANNOTATORS = ("primary", "second")

_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[3] / "eval" / "relations" / "annotate_template.html"
)

# Markers in annotate_template.html that get replaced with real JSON. Picked
# to be syntactically inert (not valid JSON, not a substring either of our
# own field names or of plausible note content) so a naive second
# replacement pass could never double-substitute.
PAIRS_DATA_PLACEHOLDER = "__KS_PAIRS_DATA_JSON__"
CONFIG_PLACEHOLDER = "__KS_CONFIG_JSON__"


def _check_annotator(annotator: str) -> None:
    if annotator not in ANNOTATORS:
        raise ValueError(f"unknown annotator {annotator!r}; expected one of {ANNOTATORS}")


def _json_safe(value: Any) -> Any:
    """Recursively convert ``datetime`` leaves to ISO strings.

    ``CandidatePair.for_annotation()`` returns a plain dict carrying the
    real ``datetime`` object for ``first_add_time`` (it is not a pydantic
    model, so there is no ``model_dump(mode="json")`` to lean on); this is
    the one conversion needed before the view is JSON-serializable.
    """
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _assign_group_ids(pairs: Sequence[CandidatePair]) -> dict[str, str]:
    """One opaque, sequential group id per distinct new note.

    Assigned by first-appearance order in ``pairs`` -- never the raw
    ``new_note.note_key`` itself, which must not reach the page (it is an
    internal identifier an annotator could use to correlate pairs across
    sessions or guess pool size/ordering).
    """
    group_id_by_note_key: dict[str, str] = {}
    for pair in pairs:
        note_key = pair.new_note.note_key
        if note_key not in group_id_by_note_key:
            group_id_by_note_key[note_key] = f"g{len(group_id_by_note_key) + 1:03d}"
    return group_id_by_note_key


def _build_pair_views(pairs: Sequence[CandidatePair], *, seed: int) -> list[dict[str, Any]]:
    """Blind, grouped, shuffled-within-group list of per-pair page views.

    Grouping (which candidates belong to the same new note) is preserved in
    first-seen order and is never shuffled; only the order of candidates
    *within* a group is randomized, so display order carries no information
    about recall rank, and is exactly reproducible for the same
    ``pairs``/``seed``.
    """
    group_id_by_note_key = _assign_group_ids(pairs)

    grouped: dict[str, list[dict[str, Any]]] = {}
    group_order: list[str] = []
    for pair in pairs:
        group_id = group_id_by_note_key[pair.new_note.note_key]
        view = pair.for_annotation()
        view["group_id"] = group_id
        if group_id not in grouped:
            grouped[group_id] = []
            group_order.append(group_id)
        grouped[group_id].append(_json_safe(view))

    # One shared RNG advanced across groups (rather than one fresh
    # Random(seed) per group) so same-size groups do not all receive an
    # identical shuffle pattern, while the whole sequence stays fully
    # determined by `seed` + the stable group order above.
    rng = random.Random(seed)
    ordered: list[dict[str, Any]] = []
    for group_id in group_order:
        items = grouped[group_id]
        rng.shuffle(items)
        ordered.extend(items)
    return ordered


def _escape_for_inline_script(json_text: str) -> str:
    """Prevent a literal ``</script>`` inside embedded JSON from truncating
    the surrounding ``<script>`` tag early (standard technique; note content
    is arbitrary text we do not control)."""
    return json_text.replace("</", "<\\/")


def export_annotation_page(
    pairs: Sequence[CandidatePair],
    *,
    annotator: str,
    seed: int,
    out: Path,
) -> None:
    """Render the single-file annotation page for ``pairs`` to ``out``.

    Reads ``annotate_template.html`` and substitutes two JSON blobs:

    * the pairs data (``PAIRS_DATA_PLACEHOLDER``) -- a flat list of
      ``{pair_id, group_id, new_note: {...}, candidate: {...}}`` views, each
      exactly ``CandidatePair.for_annotation()``'s output plus ``group_id``.
      Deliberately the *only* data in that blob: no recall rank, no score,
      no materials, no other annotator's label.
    * the page config (``CONFIG_PLACEHOLDER``) -- ``annotator``,
      ``guideline_version``, ``tool_version``, ``seed`` and a few counts,
      kept in a separate blob so it is never mistaken for pair data.

    ``out``'s parent directories are created as needed. Writing the same
    ``pairs``/``annotator``/``seed`` twice produces byte-identical pair
    ordering (only ``exported_at`` in the config blob differs).
    """
    _check_annotator(annotator)

    pair_views = _build_pair_views(pairs, seed=seed)
    config = {
        "annotator": annotator,
        "guideline_version": GUIDELINE_VERSION,
        "tool_version": TOOL_VERSION,
        "seed": seed,
        "pair_count": len(pair_views),
        "exported_at": datetime.now(timezone.utc).isoformat(),
    }

    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    pairs_json = _escape_for_inline_script(json.dumps(pair_views, ensure_ascii=False))
    config_json = _escape_for_inline_script(json.dumps(config, ensure_ascii=False))

    if PAIRS_DATA_PLACEHOLDER not in template or CONFIG_PLACEHOLDER not in template:
        raise RuntimeError(
            f"{_TEMPLATE_PATH} is missing one of the expected placeholders "
            f"({PAIRS_DATA_PLACEHOLDER!r}, {CONFIG_PLACEHOLDER!r})"
        )
    page = template.replace(PAIRS_DATA_PLACEHOLDER, pairs_json).replace(
        CONFIG_PLACEHOLDER, config_json
    )

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")


@dataclass(frozen=True)
class ImportStats:
    """Outcome of one :func:`import_labels` call, for the CLI to print."""

    total: int
    appended: int
    skipped_duplicate: int
    rejected_unknown_pair_id: int
    rejected_invalid_label: int
    rejected_annotator_mismatch: int

    @property
    def rejected(self) -> int:
        return (
            self.rejected_unknown_pair_id
            + self.rejected_invalid_label
            + self.rejected_annotator_mismatch
        )


def _dedup_key(record: LabelRecord) -> tuple[str, str, str]:
    """Identity of one labeling *event*.

    Two records are the same event -- and the second import is a no-op --
    only if pair_id, annotator and labeled_at all match. A genuine relabel
    (same pair, new ``labeled_at``) is a different event and is appended, by
    design: ``labels.<annotator>.jsonl`` is append-only and
    ``latest_labels()`` (jsonl.py) resolves which row wins.
    """
    return (record.pair_id, record.annotator, record.labeled_at.isoformat())


def import_labels(
    file: Path,
    *,
    annotator: str,
    pairs_index: Collection[str] | Mapping[str, Any],
    labels_path: Path,
) -> ImportStats:
    """Validate and append-only import one page-exported label file.

    ``file`` must be a JSON array of objects shaped like ``LabelRecord``
    (exactly what the annotation page's "导出标注" button downloads).
    ``pairs_index`` is anything supporting ``pair_id in pairs_index`` --
    typically the set of valid pair_ids, or a ``{pair_id: CandidatePair}``
    mapping the CLI already has loaded.

    Every record is independently either appended or rejected; one bad line
    never blocks the rest of an otherwise-good export. Rejection reasons:

    * schema-invalid (includes an illegal ``label`` value, e.g. not one of
      merge/supersede/link/none) -- ``rejected_invalid_label``;
    * well-formed but tagged for a different annotator than requested --
      ``rejected_annotator_mismatch`` (guards against importing a
      second-annotator export into ``labels.primary.jsonl`` by mistake, or
      vice versa);
    * ``pair_id`` not in ``pairs_index`` -- ``rejected_unknown_pair_id``;
    * exact duplicate of an already-appended event, old or new --
      ``skipped_duplicate`` (see :func:`_dedup_key`): this is what makes
      re-importing the same export file a no-op.

    Raises ``ValueError`` only for a structurally broken file (not JSON, or
    not a JSON array) -- there is no per-record recovery from that.
    """
    _check_annotator(annotator)

    file = Path(file)
    raw = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(
            f"{file}: expected a JSON array of label records, got {type(raw).__name__}"
        )

    labels_path = Path(labels_path)
    existing: list[LabelRecord] = []
    if labels_path.exists():
        # Local import (not jsonl.read_jsonl) to avoid a circular import
        # between jsonl.py and this module; same one-model-per-line format.
        with labels_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    existing.append(LabelRecord.model_validate_json(line))
    seen_keys = {_dedup_key(record) for record in existing}

    appended = 0
    skipped_duplicate = 0
    rejected_unknown_pair_id = 0
    rejected_invalid_label = 0
    rejected_annotator_mismatch = 0
    to_write: list[LabelRecord] = []

    for item in raw:
        if not isinstance(item, dict):
            rejected_invalid_label += 1
            continue
        try:
            record = LabelRecord.model_validate(item)
        except ValidationError:
            rejected_invalid_label += 1
            continue

        if record.annotator != annotator:
            rejected_annotator_mismatch += 1
            continue
        if record.pair_id not in pairs_index:
            rejected_unknown_pair_id += 1
            continue

        key = _dedup_key(record)
        if key in seen_keys:
            skipped_duplicate += 1
            continue

        seen_keys.add(key)
        to_write.append(record)
        appended += 1

    if to_write:
        labels_path.parent.mkdir(parents=True, exist_ok=True)
        with labels_path.open("a", encoding="utf-8") as handle:
            for record in to_write:
                handle.write(record.model_dump_json())
                handle.write("\n")

    return ImportStats(
        total=len(raw),
        appended=appended,
        skipped_duplicate=skipped_duplicate,
        rejected_unknown_pair_id=rejected_unknown_pair_id,
        rejected_invalid_label=rejected_invalid_label,
        rejected_annotator_mismatch=rejected_annotator_mismatch,
    )


def _folder_allowed(folder: str, allowed_dirs: Sequence[str]) -> bool:
    """Is ``folder`` covered by ``allowed_dirs``?

    ``"*"`` anywhere in ``allowed_dirs`` allows every folder (the confirmed
    real-world setting, Q-002: everything except structural dirs may be
    shown to the second annotator). Otherwise each entry is treated as a
    directory-path prefix, same convention as ``replay_config.json``'s
    ``exclude_dirs`` (T04): a trailing slash is optional and normalized
    away, and an entry matches ``folder`` itself or any sub-folder of it.

    NOTE: T04 (in progress elsewhere) owns the real ``folder`` string
    convention (nesting, trailing slash, separator). This prefix match is a
    reasonable placeholder pending that; see the T07 report's "建议".
    """
    if "*" in allowed_dirs:
        return True
    for entry in allowed_dirs:
        stripped = entry.rstrip("/")
        if folder == stripped or folder.startswith(stripped + "/"):
            return True
    return False


def sample_second(
    pairs: Sequence[CandidatePair],
    primary_labels: Mapping[str, LabelRecord],
    *,
    allowed_dirs: Sequence[str],
    n: int = 50,
    max_non_none: int = 25,
    seed: int,
) -> list[str]:
    """Stratified sample of pair_ids for the second annotator.

    Eligible pairs are those that are (a) already labeled by the primary
    annotator (``pair_id in primary_labels``) and (b) have *both* notes'
    folders covered by ``allowed_dirs`` -- the second annotator reads both
    the new note and the candidate, so both must be shareable.

    Sampling is stratified in two buckets so "none" (by far the most common
    real-world label) cannot dominate the sample and inflate the headline
    agreement rate: non-"none" eligible pairs are capped at
    ``max_non_none``, then the remaining budget up to ``n`` is filled from
    "none"-labeled eligible pairs (fewer than requested in either bucket is
    not an error -- it just means the sample is smaller than ``n``).

    Both draws come from ``random.Random(seed)`` over pair_ids sorted
    lexicographically first, so the result depends only on the *membership*
    of each bucket, never on ``pairs``/``primary_labels`` iteration order,
    and is exactly reproducible for the same inputs and ``seed``.
    """
    eligible_ids = [
        pair.pair_id
        for pair in pairs
        if pair.pair_id in primary_labels
        and _folder_allowed(pair.new_note.folder, allowed_dirs)
        and _folder_allowed(pair.candidate.folder, allowed_dirs)
    ]

    non_none_ids = sorted(
        pair_id for pair_id in eligible_ids if primary_labels[pair_id].label != Relation.NONE
    )
    none_ids = sorted(
        pair_id for pair_id in eligible_ids if primary_labels[pair_id].label == Relation.NONE
    )

    rng = random.Random(seed)
    non_none_sample = rng.sample(non_none_ids, min(max_non_none, len(non_none_ids)))
    remaining = max(n - len(non_none_sample), 0)
    none_sample = rng.sample(none_ids, min(remaining, len(none_ids)))

    return non_none_sample + none_sample
