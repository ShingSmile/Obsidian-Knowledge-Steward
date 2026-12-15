"""M4d: the small model in the live analysis -- its routing file, the scorer that holds the model, and the routing
of one note.

``app.writeback.analyze._Run._judge`` calls ``route_note`` when ``KS_RELATION_SMALL_MODEL`` is on, before any
first-pass request: every pair of the note is scored, and a new section whose candidates are all accepted is
judged by the small model instead of the strong one. The pieces:

- ``read_routing``: ``<model dir>/routing.json``, written by ``eval/small_model/report.py`` next to its
  ``report.json`` and copied into the model directory by the author. The live side never picks a temperature or a
  threshold itself; a file that is missing, unreadable, lacks the chosen way's threshold, or does not match the
  code (text template, per-side character cut, the three class names) or the model (the order of its scores) means
  falling back.
- ``SmallModelScorer``: loads the model when first needed and keeps it while it is used; ``idle_s`` seconds after
  the last use (default 300, ``KS_RELATION_SMALL_MODEL_IDLE_S``) a timer releases it -- a batch import analyses
  many notes in a row and should not reload for each, and between uses the model should not hold memory. One lock
  covers loading, scoring and releasing, so one thread at a time uses the model. Device as in the training script:
  MPS on Apple silicon, otherwise the CPU; float32. Scoring runs batch by batch and stops at the time limit,
  checked before each batch: that bounds the wait to the limit plus one batch. Scores already complete when the
  last batch ends are used even if it ended past the limit -- the time is spent, and throwing them away would add
  the strong model's cost on top.
- ``route_sections``: the evaluated rule (``app.relations.small_model``: temperature scaling, ``pair_decision``,
  a section's score is its lowest pair score, skipped iff score >= threshold), applied to one note's scores.

Every problem is a ``SmallModelUnavailable`` carrying one of ``FALLBACK_REASONS``; the analysis then sends the
whole note to the strong model (``analyze`` also turns any other exception into ``FALLBACK_SCORE_FAILED``).

torch and transformers are imported only inside ``load_torch_model`` (neither is in the backend's default
environment; ``scripts/install_backend.sh --small-model`` adds them). Nothing here writes a ledger row: the small
model costs nothing per call.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import gc
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Protocol

from app.relations.small_model import (
    CLASS_NAMES,
    ROUTING_FILENAME,
    ROUTING_FORMAT,
    TEXT_TEMPLATE_VERSION,
    char_limit,
    encode,
    pair_decision,
    section_scores,
    skipped_sections,
    softmax,
)

# Why the small model was not used for a note. The analysis counts ``small_model_fallback`` = this tuple's index
# + 1 (0 = it was used), so only ever append to it.
FALLBACK_MISSING_DEPS = "missing_deps"  # torch or transformers not installed
FALLBACK_NO_MODEL_DIR = "no_model_dir"  # KS_RELATION_SMALL_MODEL_DIR empty or not a directory
FALLBACK_BAD_ROUTING = "bad_routing"  # routing.json missing, unreadable, or without the chosen way's threshold
FALLBACK_MISMATCH = "mismatch"  # routing.json does not match the code (template, character cut) or the model's labels
FALLBACK_LOAD_FAILED = "load_failed"
FALLBACK_SCORE_FAILED = "score_failed"  # an exception while scoring, out of memory included
FALLBACK_TIMEOUT = "timeout"
FALLBACK_REASONS: tuple[str, ...] = (
    FALLBACK_MISSING_DEPS,
    FALLBACK_NO_MODEL_DIR,
    FALLBACK_BAD_ROUTING,
    FALLBACK_MISMATCH,
    FALLBACK_LOAD_FAILED,
    FALLBACK_SCORE_FAILED,
    FALLBACK_TIMEOUT,
)

DEFAULT_IDLE_S = 300.0
# Time limit for scoring one note (seconds, the model already loaded). Same rule as the analysis's call deadline:
# 1.5 times the longest measured, rounded up to 10 s. Longest: a note's most pairs (20 sections x 3 candidates =
# 60) at the author's Mac's predict speed with every pair padded to 1,024 tokens (the M4b smoke run: 0.274 s per
# pair on MPS), 16.4 s; x 1.5 = 24.7 -> 30 s. Loading is not counted: after an idle release every note would
# otherwise pay it. Checked before each batch (no new batch starts past it); a finished run is never thrown away.
# The Mac check (eval/small_model/check_scorer.py) prints the real per-pair time.
DEFAULT_SCORE_LIMIT_S = 30.0
# Pairs per forward pass: the training run's --eval-batch-size, so the Mac check's batches (and their padding) are
# the ones the evaluated predictions were made with.
SCORE_BATCH_SIZE = 8


class SmallModelUnavailable(Exception):
    """The small model cannot route this note; ``reason`` is one of ``FALLBACK_REASONS`` (no note text)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def fallback_code(reason: str) -> int:
    """The ``small_model_fallback`` count of a reason: its position in ``FALLBACK_REASONS``, from 1."""
    return FALLBACK_REASONS.index(reason) + 1


# ---------------------------------------------------------------- routing.json


@dataclass(frozen=True)
class Routing:
    """One way of accepting, as ``routing.json`` gives it for the model next to it."""

    rule: str
    temperature: float
    threshold: float
    label_names: tuple[str, ...]  # the order of the model's three scores
    max_length: int
    train_run_id: str | None = None


def _finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def read_routing(model_dir: Path | None, rule: str) -> Routing:
    """``<model_dir>/routing.json`` for ``rule`` (``none_only`` / ``none_link``), checked against this code.

    ``FALLBACK_NO_MODEL_DIR``: no directory. ``FALLBACK_BAD_ROUTING``: no file, not JSON, another format, no entry
    for the rule, a threshold that is not a number (the report found no working point), a non-positive temperature,
    token limit or character cut. ``FALLBACK_MISMATCH``: a text template other than this code's, label names other
    than the three classes, or a per-side character cut other than this code's for that token limit.
    """
    if model_dir is None or not Path(model_dir).is_dir():
        raise SmallModelUnavailable(FALLBACK_NO_MODEL_DIR)
    try:
        data = json.loads((Path(model_dir) / ROUTING_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SmallModelUnavailable(FALLBACK_BAD_ROUTING) from exc
    if not isinstance(data, dict) or data.get("format") != ROUTING_FORMAT or not isinstance(data.get("rules"), dict):
        raise SmallModelUnavailable(FALLBACK_BAD_ROUTING)
    entry = data["rules"].get(rule)
    if not isinstance(entry, dict):
        raise SmallModelUnavailable(FALLBACK_BAD_ROUTING)
    temperature, threshold = entry.get("temperature"), entry.get("threshold")
    max_length, chars_per_side = data.get("max_length"), data.get("chars_per_side")
    label_names = data.get("label_names")
    if not (
        _finite_number(temperature) and temperature > 0 and _finite_number(threshold)
        and _positive_int(max_length) and _positive_int(chars_per_side)
        and isinstance(label_names, list) and all(isinstance(name, str) for name in label_names)
    ):
        raise SmallModelUnavailable(FALLBACK_BAD_ROUTING)
    if (
        data.get("text_template") != TEXT_TEMPLATE_VERSION
        or sorted(label_names) != sorted(CLASS_NAMES)
        or chars_per_side != char_limit(max_length)
    ):
        raise SmallModelUnavailable(FALLBACK_MISMATCH)
    run_id = data.get("train_run_id")
    return Routing(
        rule=rule,
        temperature=float(temperature),
        threshold=float(threshold),
        label_names=tuple(label_names),
        max_length=max_length,
        train_run_id=run_id if isinstance(run_id, str) else None,
    )


# ---------------------------------------------------------------- the rule


def route_sections(
    sections: Sequence[Sequence[str]], logits: Mapping[str, Sequence[float]], routing: Routing
) -> list[list[tuple[str, float]] | None]:
    """Per new section (each a list of pair ids, in order): ``None`` when the strong model has to judge it, else the
    small model's ``(conclusion, confidence)`` for each of its pairs, in order.

    The evaluated rule, step for step as ``eval/small_model/report.py`` applies it: the scores are put in
    ``CLASS_NAMES`` order by ``routing.label_names``, scaled by the temperature (``softmax``), each pair gets
    ``pair_decision``; a section's score is the lowest of its pairs' (``section_scores``) and it is taken iff that
    score >= the threshold (``skipped_sections``) -- only whole sections. The confidence is the pair's score, i.e.
    the calibrated probability of its conclusion (``none_only``: p_none; ``none_link``: the larger of p_none and
    p_link), never below the threshold for a taken section.
    """
    order = [routing.label_names.index(name) for name in CLASS_NAMES]
    decisions: dict[str, tuple[float, str]] = {}
    for pair_ids in sections:
        for pair_id in pair_ids:
            scores = [float(logits[pair_id][index]) for index in order]
            decisions[pair_id] = pair_decision(softmax(scores, routing.temperature), routing.rule)
    section_score = section_scores(dict(enumerate(sections)), {pair_id: d[0] for pair_id, d in decisions.items()})
    taken = set(skipped_sections(section_score, routing.threshold))
    return [
        [(decisions[pair_id][1], decisions[pair_id][0]) for pair_id in pair_ids] if index in taken else None
        for index, pair_ids in enumerate(sections)
    ]


# ---------------------------------------------------------------- the model


class LoadedModel(Protocol):
    """What the scorer needs from a loaded model (``load_torch_model``; the tests use a made-up one)."""

    label_names: tuple[str, ...]  # its scores' order (the config's id2label)
    device: str

    def logits(self, rows: Sequence[tuple[str, str]], max_length: int) -> list[list[float]]: ...

    def close(self) -> None: ...


class _TorchModel:
    def __init__(self, torch: Any, tokenizer: Any, model: Any, device: Any, label_names: tuple[str, ...]) -> None:
        self._torch = torch
        self._tokenizer = tokenizer
        self._model = model
        self._device = device
        self.device = device.type
        self.label_names = label_names

    def logits(self, rows: Sequence[tuple[str, str]], max_length: int) -> list[list[float]]:
        """Raw scores, as the training script's ``score_rows`` makes them for one batch."""
        with self._torch.no_grad():
            batch = encode(self._tokenizer, [{"text_a": a, "text_b": b} for a, b in rows], max_length, self._device)
            return self._model(**batch).logits.float().cpu().tolist()

    def close(self) -> None:
        self._model = self._tokenizer = None
        gc.collect()
        if self.device == "mps":
            self._torch.mps.empty_cache()


def load_torch_model(model_dir: Path) -> LoadedModel:
    """Tokenizer and model from ``model_dir`` (what training saved), float32, on MPS when available else the CPU,
    in eval mode. ``FALLBACK_MISSING_DEPS`` when torch or transformers cannot be imported, ``FALLBACK_LOAD_FAILED``
    for anything else that goes wrong."""
    # As in the training script, before torch is imported: run the few operators MPS lacks on the CPU.
    os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    try:
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
    except ImportError as exc:
        raise SmallModelUnavailable(FALLBACK_MISSING_DEPS) from exc
    try:
        device = torch.device("mps") if torch.backends.mps.is_available() else torch.device("cpu")
        tokenizer = AutoTokenizer.from_pretrained(str(model_dir))
        model = AutoModelForSequenceClassification.from_pretrained(str(model_dir), dtype=torch.float32)
        model.to(device)
        model.eval()
        label_names = tuple(str(model.config.id2label[index]) for index in range(model.config.num_labels))
    except Exception as exc:  # noqa: BLE001 - any loading problem is a fallback, never a failed analysis
        raise SmallModelUnavailable(FALLBACK_LOAD_FAILED) from exc
    return _TorchModel(torch, tokenizer, model, device, label_names)


def _start_daemon_timer(seconds: float, callback: Callable[[], object]) -> threading.Timer:
    timer = threading.Timer(seconds, callback)
    timer.daemon = True
    timer.start()
    return timer


class SmallModelScorer:
    """Holds one model directory's model: loaded on first use, released ``idle_s`` seconds after the last use.

    ``loader``, ``clock`` and ``start_timer`` are for the tests (a made-up model, a fake clock, a timer that does
    not start a thread); ``start_timer(seconds, callback)`` returns something with ``cancel()``. At most one
    release timer is pending at a time.
    """

    def __init__(
        self,
        model_dir: Path,
        *,
        idle_s: float = DEFAULT_IDLE_S,
        loader: Callable[[Path], LoadedModel] | None = None,
        clock: Callable[[], float] = time.monotonic,
        start_timer: Callable[[float, Callable[[], object]], Any] = _start_daemon_timer,
        batch_size: int = SCORE_BATCH_SIZE,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.idle_s = idle_s
        self.batch_size = batch_size
        self._loader = loader or load_torch_model
        self._clock = clock
        self._start_timer = start_timer
        self._lock = threading.Lock()
        self._model: LoadedModel | None = None
        self._timer: Any = None
        self._last_used = 0.0
        self.loads = 0
        self.load_seconds: float | None = None  # how long the last load took
        self.score_seconds: float | None = None  # how long the last scoring took (loading not included)

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str | None:
        model = self._model
        return None if model is None else model.device

    def score(
        self,
        rows: Sequence[tuple[str, str]],
        *,
        max_length: int,
        label_names: Sequence[str],
        limit_s: float | None = DEFAULT_SCORE_LIMIT_S,
    ) -> list[list[float]]:
        """Raw scores for ``(text_a, text_b)`` rows, in the model's label order, in batches of ``batch_size``.

        Loads the model first if needed. ``FALLBACK_MISMATCH`` when the model's labels are not ``label_names``
        (routing.json's order); ``FALLBACK_SCORE_FAILED`` on any exception while scoring (the model is released
        then: an out-of-memory error may have left it in a bad state) or a result that is not one row of finite
        scores per pair; ``FALLBACK_TIMEOUT`` when, before a batch, scoring has already taken longer than
        ``limit_s`` (None: no limit). A run whose last batch ends past the limit still returns its scores.
        """
        with self._lock:
            try:
                model = self._ensure_loaded()
                if tuple(model.label_names) != tuple(label_names):
                    raise SmallModelUnavailable(FALLBACK_MISMATCH)
                started = self._clock()
                logits: list[list[float]] = []
                for start in range(0, len(rows), self.batch_size):
                    if limit_s is not None and self._clock() - started > limit_s:
                        raise SmallModelUnavailable(FALLBACK_TIMEOUT)
                    try:
                        batch = model.logits(rows[start:start + self.batch_size], max_length)
                    except Exception as exc:  # noqa: BLE001 - out of memory included
                        self._drop()
                        raise SmallModelUnavailable(FALLBACK_SCORE_FAILED) from exc
                    logits.extend(batch)
                self.score_seconds = self._clock() - started
                if len(logits) != len(rows) or any(
                    len(row) != len(label_names) or not all(_finite_number(value) for value in row) for row in logits
                ):
                    raise SmallModelUnavailable(FALLBACK_SCORE_FAILED)
                return logits
            finally:
                self._last_used = self._clock()
                if self._model is not None:
                    self._schedule_release(self.idle_s)

    def release_if_idle(self) -> bool:
        """The release timer's callback: release the model if it has not been used for ``idle_s`` seconds; if it has
        been used since (or the timer fired early), check again when that will be the case."""
        with self._lock:
            if self._model is None:
                return False
            left = self.idle_s - (self._clock() - self._last_used)
            if left > 0:
                self._schedule_release(left)
                return False
            self._drop()
            return True

    def release(self) -> None:
        with self._lock:
            self._drop()

    def _ensure_loaded(self) -> LoadedModel:
        if self._model is None:
            started = self._clock()
            try:
                model = self._loader(self.model_dir)
            except SmallModelUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 - a loader that raised anything else
                raise SmallModelUnavailable(FALLBACK_LOAD_FAILED) from exc
            self._model = model
            self.loads += 1
            self.load_seconds = self._clock() - started
        return self._model

    def _schedule_release(self, seconds: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self._start_timer(seconds, self.release_if_idle)

    def _drop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        model, self._model = self._model, None
        if model is not None:
            try:
                model.close()
            except Exception:  # noqa: BLE001 - releasing must not fail the analysis
                pass


_SCORERS: dict[str, SmallModelScorer] = {}
_SCORERS_LOCK = threading.Lock()


def scorer_for(model_dir: Path, idle_s: float) -> SmallModelScorer:
    """The process's scorer for ``model_dir`` (one per directory, so a loaded model is shared by every analysis
    in the process); ``idle_s`` updates the existing one."""
    key = str(Path(model_dir).resolve())
    with _SCORERS_LOCK:
        scorer = _SCORERS.get(key)
        if scorer is None:
            scorer = _SCORERS[key] = SmallModelScorer(Path(key), idle_s=idle_s)
        scorer.idle_s = idle_s
        return scorer


def route_note(
    sections: Sequence[Sequence[tuple[str, str, str]]],
    *,
    model_dir: Path | None,
    rule: str,
    idle_s: float = DEFAULT_IDLE_S,
    limit_s: float | None = DEFAULT_SCORE_LIMIT_S,
) -> list[list[tuple[str, float]] | None]:
    """Route one note: ``sections`` are its new sections in order, each a list of ``(pair_id, text_a, text_b)``
    (``small_model.pair_texts``). Returns ``route_sections``' answer; raises ``SmallModelUnavailable``."""
    routing = read_routing(model_dir, rule)
    assert model_dir is not None
    items = [item for section in sections for item in section]
    logits = scorer_for(model_dir, idle_s).score(
        [(text_a, text_b) for _pair_id, text_a, text_b in items],
        max_length=routing.max_length,
        label_names=routing.label_names,
        limit_s=limit_s,
    )
    by_pair = {pair_id: row for (pair_id, _a, _b), row in zip(items, logits)}
    return route_sections([[pair_id for pair_id, _a, _b in section] for section in sections], by_pair, routing)
