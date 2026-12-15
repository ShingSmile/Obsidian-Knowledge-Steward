"""M4d: the small model's text template, encoding and accepting rule -- the one copy the evaluation and the
live analysis share.

Moved here from ``eval/small_model/`` so the live routing (``app.relations.small_model_scorer``, called from
``app.writeback.analyze``) gives the model the very same text, encodes it the very same way and applies the very
same rule as the evaluated numbers (design doc 7.11): two copies would drift apart, and those numbers would then no
longer describe the live behaviour. Bodies, constant values and messages are what the eval scripts had at
``2273d7e`` (one exception: ``pair_texts`` lost its section-pair check, which stays in ``bundle.py``); the scripts
import them back under their old names:

- text template (``bundle.py``): ``TEXT_TEMPLATE_VERSION``, ``render_side``, ``pair_texts``. ``bundle.pair_texts``
  keeps its check that the pair is a section pair (and its ``BundleError``), then calls this one.
- encoding at predict time (``train_reranker.py``): ``PAD_MULTIPLE``, ``CHARS_PER_TOKEN_CAP``, ``char_limit``,
  ``encode``.
- accepting rule (``report.py``): ``RULES``, ``NEG_INF``, ``softmax`` (the temperature scaling),
  ``pair_decision``, ``section_scores`` (a new section's score is the lowest of its pairs' scores),
  ``skipped_sections`` (skipped iff score >= threshold). ``report.pair_decision`` keeps its ``ReportError`` for an
  unknown rule, then calls this one.

Also the routing file's contract between ``report.py``, which writes ``routing.json`` next to ``report.json``, and
the live scorer, which reads it from the model directory: ``ROUTING_FILENAME``, ``ROUTING_FORMAT``, and
``CLASS_NAMES`` (the order ``pair_decision`` reads the three probabilities in).

Standard library only, and nothing from ``app``: the training script loads this file by its path on the author's
Mac, where only torch and transformers are installed (importing it as ``app.relations.small_model`` would run the
``app.relations`` package's ``__init__``, which needs pydantic). torch is never imported here; ``encode`` only calls
the tokenizer it is given and the tensors' ``.to``.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Any

# ---------------------------------------------------------------- text template (was in bundle.py)

TEXT_TEMPLATE_VERSION = "v1"


def render_side(title: str, folder: str, heading_path: str, text: str) -> str:
    """Text template v1: one side of a pair as one paragraph."""
    return f"标题：{title}\n文件夹：{folder}\n小节：{heading_path}\n\n{text}"


def pair_texts(pair: Any) -> tuple[str, str]:
    """``(text_a, text_b)`` of a section ``CandidatePair``: the new section, then the candidate section."""
    text_a = render_side(pair.new_note.title, pair.new_note.folder, pair.new_section.heading_path,
                         pair.new_section.text)
    text_b = render_side(pair.candidate.title, pair.candidate.folder, pair.candidate_section.heading_path,
                         pair.candidate_section.text)
    return text_a, text_b


# ---------------------------------------------------------------- encoding at predict time (was in train_reranker.py)

# Pad every batch to a multiple of this: MPS keeps one compiled kernel per tensor
# shape and never evicts them, so fewer shapes means less memory (transformers'
# Apple-silicon guide, "Limit graph cache growth").
PAD_MULTIPLE = 64
# Before tokenizing, each side is cut to max_length * this many characters. When
# the tokenizer truncates a pair it also builds every combination of the two
# sides' overflow pieces, so its cost grows with (side length / max_length)^2;
# a 17,000-character section made that seconds per pair. The cut must never
# remove text that would have been kept: a side keeps at most max_length tokens,
# so it is safe while a token averages under this many characters. Chinese runs
# about one character per token and English about four with XLM-R's
# sentencepiece vocabulary; 8 leaves twice the English figure as margin.
CHARS_PER_TOKEN_CAP = 8


def char_limit(max_length: int) -> int:
    return max_length * CHARS_PER_TOKEN_CAP


def encode(tokenizer, rows: list[dict[str, Any]], max_length: int, device, *, pad_to_max: bool = False):  # noqa: ANN001
    """Tokenize ``(text_a, text_b)`` pairs; the longer side is cut first when the pair is too long.

    Each side is first cut to ``char_limit(max_length)`` characters (see
    ``CHARS_PER_TOKEN_CAP``); that never shortens what the tokenizer keeps.
    """
    limit = char_limit(max_length)
    batch = tokenizer(
        [row["text_a"][:limit] for row in rows],
        [row["text_b"][:limit] for row in rows],
        truncation="longest_first",
        max_length=max_length,
        padding="max_length" if pad_to_max else "longest",
        pad_to_multiple_of=None if pad_to_max else PAD_MULTIPLE,
        return_tensors="pt",
    )
    return {key: value.to(device) for key, value in batch.items()}


# ---------------------------------------------------------------- accepting rule (was in report.py)

RULES: tuple[str, ...] = ("none_only", "none_link")
NEG_INF = float("-inf")
# The order ``pair_decision`` reads ``probs`` in; a model's scores are put in this order by their label names.
CLASS_NAMES: tuple[str, ...] = ("none", "link", "handover")


def softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    scaled = [value / temperature for value in logits]
    top = max(scaled)
    exps = [math.exp(value - top) for value in scaled]
    total = sum(exps)
    return [value / total for value in exps]


def pair_decision(probs: Sequence[float], rule: str) -> tuple[float, str]:
    """``(score, conclusion)``: the pair is accepted at threshold t when ``score >= t``."""
    p_none, p_link, p_handover = probs
    if rule == "none_only":
        return p_none, "none"
    if rule == "none_link":
        top = max(p_none, p_link)
        conclusion = "link" if p_link > p_none else "none"
        return (top if top > p_handover else NEG_INF), conclusion
    raise ValueError(f"未知的接法：{rule}")


def section_scores(sections: Mapping[Any, Sequence[str]], pair_scores: Mapping[str, float]) -> dict[Any, float]:
    """A section's score: the lowest score of its pairs (skipped at t iff all its pairs are accepted)."""
    return {key: min(pair_scores[pair_id] for pair_id in pair_ids) for key, pair_ids in sections.items()}


def skipped_sections(scores: Mapping[Any, float], threshold: float) -> list[Any]:
    return sorted((key for key, score in scores.items() if score >= threshold), key=str)


# ---------------------------------------------------------------- routing.json (written by report.py, read live)

ROUTING_FILENAME = "routing.json"
ROUTING_FORMAT = "m4d-routing-v1"
