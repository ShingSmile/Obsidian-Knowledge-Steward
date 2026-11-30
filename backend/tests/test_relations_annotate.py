"""Tests for T07/T14: annotation-page export, label import, and
second-annotator sampling (backend/app/relations/annotation.py), plus thin
wiring coverage of the CLI (eval/relations/annotate.py).

T14 upgraded the judgment unit from the whole note (v1) to one section pair
(v2): every ``CandidatePair`` fixture below carries ``new_section`` /
``candidate_section`` by default (``include_sections=False`` opts a
fixture back out, for the tests that specifically exercise the "v1 pairs
are rejected" behavior). Real candidate-pair data does not exist yet (T13,
which builds v2's ``pairs.jsonl``, has not run) -- every fixture here
builds ``CandidatePair`` objects directly, same style as
test_relations_contracts.py (T02).
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from app.relations.annotation import (
    GUIDELINE_VERSION,
    ImportStats,
    TOOL_VERSION,
    export_annotation_page,
    import_labels,
    sample_second,
)
from app.relations.contracts import (
    CandidatePair,
    LabelRecord,
    Materials,
    NoteVersion,
    RecallInfo,
    Relation,
    SectionRef,
)


# ---------------------------------------------------------------------------
# Fixtures (no real pairs.jsonl / labels.*.jsonl exist yet -- T06 not done)
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _note_version(
    note_key: str,
    *,
    title: str | None = None,
    folder: str = "folder",
    content: str = "body text",
) -> NoteVersion:
    return NoteVersion(
        note_key=note_key,
        path=f"{folder}/{note_key}.md",
        title=title or note_key,
        commit="c" * 40,
        first_add_time=_now(),
        folder=folder,
        content=content,
        char_count=len(content),
    )


def _section(
    section_id: str,
    *,
    heading_path: str = "H1",
    text: str = "section text",
) -> SectionRef:
    return SectionRef(
        section_id=section_id,
        heading_path=heading_path,
        start_line=1,
        end_line=2,
        text=text,
        char_count=len(text),
    )


def _pair(
    pair_id: str,
    *,
    new_note_key: str,
    candidate_key: str,
    new_folder: str = "folder",
    candidate_folder: str = "folder",
    new_section_id: str = "s_new",
    candidate_section_id: str = "s_cand",
    new_section_heading: str = "H1 > 新章节",
    candidate_section_heading: str = "H1 > 候选章节",
    new_section_text: str | None = None,
    candidate_section_text: str | None = None,
    include_sections: bool = True,
) -> CandidatePair:
    """One v2 (section-pair) ``CandidatePair`` fixture, sections included by
    default (``include_sections=False`` builds a v1-shaped, section-less
    pair instead, for the "v1 pairs are rejected on export" tests).

    Two pairs built with the same ``new_note_key`` *and* the same
    ``new_section_id`` (the default, unless a test overrides one of them)
    belong to the same v2 annotation group -- see
    ``annotation.py::_group_key``.
    """
    kwargs: dict[str, object] = dict(
        pair_id=pair_id,
        dataset_version="replay-v2",
        split="dev",
        snapshot_commit="c" * 40,
        new_note=_note_version(
            new_note_key, folder=new_folder, content=f"new note body for {pair_id}"
        ),
        candidate=_note_version(
            candidate_key, folder=candidate_folder, content=f"candidate body for {pair_id}"
        ),
        recall=RecallInfo(fused_rank=1, fused_score=0.5),
        materials=Materials(new_note_text="x", new_note_truncated=False, candidate_summary="y"),
    )
    if include_sections:
        kwargs["new_section"] = _section(
            new_section_id,
            heading_path=new_section_heading,
            text=new_section_text
            if new_section_text is not None
            else f"new section text for {pair_id}",
        )
        kwargs["candidate_section"] = _section(
            candidate_section_id,
            heading_path=candidate_section_heading,
            text=candidate_section_text
            if candidate_section_text is not None
            else f"candidate section text for {pair_id}",
        )
    return CandidatePair(**kwargs)  # type: ignore[arg-type]


def _label_record(
    pair_id: str,
    *,
    annotator: str = "primary",
    label: str = "none",
    labeled_at: datetime | None = None,
    sure: bool = True,
    note: str | None = None,
) -> LabelRecord:
    return LabelRecord(
        pair_id=pair_id,
        annotator=annotator,  # type: ignore[arg-type]
        label=label,  # type: ignore[arg-type]
        sure=sure,
        note=note,
        guideline_version=GUIDELINE_VERSION,
        tool_version=TOOL_VERSION,
        labeled_at=labeled_at or _now(),
    )


def _label_payload(pair_id: str, **kwargs: object) -> dict:
    """A raw dict shaped exactly like one object the page's "导出标注"
    button would download (built via the real model so the shape always
    matches LabelRecord, then mutated by individual tests when they want an
    intentionally-broken record)."""
    return json.loads(_label_record(pair_id, **kwargs).model_dump_json())  # type: ignore[arg-type]


_PAIRS_SCRIPT_RE = re.compile(
    r'<script id="ks-annotate-pairs" type="application/json">(.*?)</script>', re.DOTALL
)
_CONFIG_SCRIPT_RE = re.compile(
    r'<script id="ks-annotate-config" type="application/json">(.*?)</script>', re.DOTALL
)


def _extract_pairs_data(html: str) -> list[dict]:
    match = _PAIRS_SCRIPT_RE.search(html)
    if match is None:
        raise AssertionError("ks-annotate-pairs script tag not found in exported HTML")
    return json.loads(match.group(1))


def _extract_config(html: str) -> dict:
    match = _CONFIG_SCRIPT_RE.search(html)
    if match is None:
        raise AssertionError("ks-annotate-config script tag not found in exported HTML")
    return json.loads(match.group(1))


def _all_keys(value: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        keys.update(value.keys())
        for item in value.values():
            keys |= _all_keys(item)
    elif isinstance(value, list):
        for item in value:
            keys |= _all_keys(item)
    return keys


# ---------------------------------------------------------------------------
# Acceptance point 1: embedded JSON keys are exactly pair_id / group_id /
# the two notes' title / path / folder / first_add_time / content / the two
# sections' heading_path / text (v2, T14).
# ---------------------------------------------------------------------------


class ExportedPairsDataKeyTests(unittest.TestCase):
    def test_embedded_pairs_json_has_exactly_the_allowed_keys(self) -> None:
        pairs = [
            _pair("p_1", new_note_key="n_a", candidate_key="c_1"),
            _pair("p_2", new_note_key="n_b", candidate_key="c_2"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "primary.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        allowed = {
            "pair_id",
            "group_id",
            "new_note",
            "candidate",
            "new_section",
            "candidate_section",
            "title",
            "path",
            "folder",
            "first_add_time",
            "content",
            "heading_path",
            "text",
        }
        self.assertEqual(_all_keys(data), allowed)
        self.assertEqual(len(data), 2)

    def test_no_recall_materials_split_or_note_key_anywhere_in_the_blob(self) -> None:
        # Every visible field (title/path/folder/content/heading_path/text)
        # is built here with text unrelated to note_key/section_id --
        # unlike _pair()/_note_version()/_section()'s convenience shortcuts
        # (title defaults to note_key, path embeds it) -- so this test
        # isolates "the raw note_key/section_id must never leak" from "the
        # other, legitimately-shown fields happen to mention it".
        pair = CandidatePair(
            pair_id="p_1",
            dataset_version="replay-v2",
            split="dev",
            snapshot_commit="c" * 40,
            new_note=NoteVersion(
                note_key="n_super_secret_key",
                path="folder/新笔记.md",
                title="新笔记标题",
                commit="c" * 40,
                first_add_time=_now(),
                folder="folder",
                content="new note body",
                char_count=len("new note body"),
            ),
            candidate=NoteVersion(
                note_key="c_super_secret",
                path="folder/候选笔记.md",
                title="候选标题",
                commit="c" * 40,
                first_add_time=_now(),
                folder="folder",
                content="candidate body",
                char_count=len("candidate body"),
            ),
            new_section=SectionRef(
                section_id="sec_super_secret_new",
                heading_path="H1 > 新章节标题",
                start_line=3,
                end_line=5,
                text="new section text",
                char_count=len("new section text"),
            ),
            candidate_section=SectionRef(
                section_id="sec_super_secret_candidate",
                heading_path="H1 > 候选章节标题",
                start_line=7,
                end_line=9,
                text="candidate section text",
                char_count=len("candidate section text"),
            ),
            recall=RecallInfo(fused_rank=1, fused_score=0.5),
            materials=Materials(
                new_note_text="x", new_note_truncated=False, candidate_summary="y"
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "primary.html"
            export_annotation_page([pair], annotator="primary", seed=1, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        serialized = json.dumps(data, ensure_ascii=False)
        for forbidden in (
            "recall",
            "materials",
            "split",
            "snapshot_commit",
            "dataset_version",
            "fused_rank",
            "fused_score",
            "note_key",
            "n_super_secret_key",
            "c_super_secret",
            # SectionRef fields for_annotation() must drop -- only
            # heading_path/text are allowed off a section (contracts.py).
            "section_id",
            "start_line",
            "end_line",
            "char_count",
            "sec_super_secret_new",
            "sec_super_secret_candidate",
        ):
            self.assertNotIn(forbidden, serialized)

    def test_group_id_is_not_the_raw_note_key(self) -> None:
        pairs = [_pair("p_1", new_note_key="n_super_secret_key", candidate_key="c_1")]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "primary.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        self.assertNotEqual(data[0]["group_id"], "n_super_secret_key")
        self.assertRegex(data[0]["group_id"], r"^g\d+$")

    def test_candidates_of_the_same_new_note_and_section_share_one_group_id_others_differ(
        self,
    ) -> None:
        # a_1/a_2 share both new_note_key and (the default) new_section_id,
        # so this also covers the plain "same note" case.
        pairs = [
            _pair("a_1", new_note_key="n_A", candidate_key="ca_1"),
            _pair("a_2", new_note_key="n_A", candidate_key="ca_2"),
            _pair("b_1", new_note_key="n_B", candidate_key="cb_1"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "primary.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        by_id = {item["pair_id"]: item["group_id"] for item in data}
        self.assertEqual(by_id["a_1"], by_id["a_2"])
        self.assertNotEqual(by_id["a_1"], by_id["b_1"])

    def test_same_new_note_but_different_new_section_gets_different_group_ids(self) -> None:
        # v2 groups by (new_note, new_section), not by new_note alone: two
        # sections sampled from the *same* new note must not be merged into
        # one annotation group.
        pairs = [
            _pair("a_1", new_note_key="n_A", candidate_key="ca_1", new_section_id="sec_1"),
            _pair("a_2", new_note_key="n_A", candidate_key="ca_2", new_section_id="sec_2"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "primary.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        by_id = {item["pair_id"]: item["group_id"] for item in data}
        self.assertNotEqual(by_id["a_1"], by_id["a_2"])

    def test_export_rejects_v1_pairs_that_have_no_section_fields(self) -> None:
        pair = _pair("p_1", new_note_key="n_a", candidate_key="c_1", include_sections=False)
        self.assertIsNone(pair.new_section)
        self.assertIsNone(pair.candidate_section)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "x.html"
            with self.assertRaises(ValueError) as ctx:
                export_annotation_page([pair], annotator="primary", seed=1, out=out)
            self.assertIn("请用 v2 数据", str(ctx.exception))
            self.assertFalse(out.exists())

    def test_export_rejects_a_pair_with_only_one_section_set(self) -> None:
        # Should not occur from a real build_pairs.py --check-ed file, but
        # this page has no meaningful partial-section rendering either way.
        base = _pair("p_1", new_note_key="n_a", candidate_key="c_1")
        pair = base.model_copy(update={"candidate_section": None})

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "x.html"
            with self.assertRaises(ValueError) as ctx:
                export_annotation_page([pair], annotator="primary", seed=1, out=out)
            self.assertIn("请用 v2 数据", str(ctx.exception))
            self.assertFalse(out.exists())


# ---------------------------------------------------------------------------
# Acceptance point 2: within-group display order is randomized (independent
# of recall rank / input order) and reproducible for a fixed seed.
# ---------------------------------------------------------------------------


class RandomizedDisplayOrderTests(unittest.TestCase):
    @staticmethod
    def _one_group(n: int = 6) -> list[CandidatePair]:
        # Candidate order c_1..c_n mimics descending recall rank: rank 1
        # (best) is listed first in `pairs`, same as a real pairs.jsonl.
        return [
            _pair(f"p_{i}", new_note_key="n_shared", candidate_key=f"c_{i}")
            for i in range(1, n + 1)
        ]

    def test_order_is_a_permutation_that_differs_from_recall_rank_order(self) -> None:
        pairs = self._one_group()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "p.html"
            export_annotation_page(pairs, annotator="primary", seed=7, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        exported_ids = [item["pair_id"] for item in data]
        input_ids = [pair.pair_id for pair in pairs]
        self.assertEqual(sorted(exported_ids), sorted(input_ids))
        self.assertNotEqual(exported_ids, input_ids)

    def test_same_seed_and_input_reproduce_the_exact_same_order(self) -> None:
        pairs = self._one_group()
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "a.html"
            out2 = Path(tmp) / "b.html"
            export_annotation_page(pairs, annotator="primary", seed=42, out=out1)
            export_annotation_page(pairs, annotator="primary", seed=42, out=out2)
            order1 = [item["pair_id"] for item in _extract_pairs_data(out1.read_text(encoding="utf-8"))]
            order2 = [item["pair_id"] for item in _extract_pairs_data(out2.read_text(encoding="utf-8"))]

        self.assertEqual(order1, order2)

    def test_different_seed_changes_the_order(self) -> None:
        pairs = self._one_group()
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "a.html"
            out2 = Path(tmp) / "b.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out1)
            export_annotation_page(pairs, annotator="primary", seed=2, out=out2)
            order1 = [item["pair_id"] for item in _extract_pairs_data(out1.read_text(encoding="utf-8"))]
            order2 = [item["pair_id"] for item in _extract_pairs_data(out2.read_text(encoding="utf-8"))]

        self.assertNotEqual(order1, order2)

    def test_candidates_stay_grouped_by_new_note_only_within_group_order_shuffles(self) -> None:
        # Every pair here keeps _pair()'s default new_section_id, so "same
        # new_note_key" is also "same (new_note_key, new_section_id)" --
        # the actual v2 grouping key (see the dedicated
        # same-note-different-section test above for the other half).
        pairs = [_pair(f"a_{i}", new_note_key="n_A", candidate_key=f"ca_{i}") for i in range(4)]
        pairs += [_pair(f"b_{i}", new_note_key="n_B", candidate_key=f"cb_{i}") for i in range(4)]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "g.html"
            export_annotation_page(pairs, annotator="primary", seed=3, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        group_sequence = [item["group_id"] for item in data]
        # Exactly one contiguous run per new note -- groups are never
        # interleaved, even though candidates within each are shuffled.
        run_count = 1 + sum(
            1 for prev, cur in zip(group_sequence, group_sequence[1:]) if cur != prev
        )
        self.assertEqual(run_count, 2)
        self.assertEqual(len(set(group_sequence)), 2)


class ExportAnnotationPageBasicsTests(unittest.TestCase):
    def test_creates_missing_parent_directories(self) -> None:
        pairs = [_pair("p_1", new_note_key="n_a", candidate_key="c_1")]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nested" / "dir" / "primary.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out)
            self.assertTrue(out.exists())

    def test_rejects_unknown_annotator(self) -> None:
        pairs = [_pair("p_1", new_note_key="n_a", candidate_key="c_1")]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "x.html"
            with self.assertRaises(ValueError):
                export_annotation_page(pairs, annotator="tertiary", seed=1, out=out)
            self.assertFalse(out.exists())

    def test_config_blob_carries_annotator_guideline_and_tool_version(self) -> None:
        pairs = [_pair("p_1", new_note_key="n_a", candidate_key="c_1")]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "primary.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out)
            config = _extract_config(out.read_text(encoding="utf-8"))

        self.assertEqual(config["annotator"], "primary")
        self.assertEqual(config["guideline_version"], GUIDELINE_VERSION)
        self.assertEqual(config["tool_version"], TOOL_VERSION)
        self.assertEqual(config["pair_count"], 1)

    def test_pairs_digest_separates_pair_sets_of_the_same_size(self) -> None:
        """The page keys its browser-side drafts on ``pairs_digest``: same
        pairs -> same digest (drafts survive a re-export), different pairs
        of the same count -> different digest (no cross-dataset mix-up)."""

        def _digest(pair_ids: list[str], *, seed: int) -> str:
            pairs = [
                _pair(pair_id, new_note_key="n_a", candidate_key=f"c_{index}")
                for index, pair_id in enumerate(pair_ids)
            ]
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "primary.html"
                export_annotation_page(pairs, annotator="primary", seed=seed, out=out)
                html = out.read_text(encoding="utf-8")
            self.assertIn("CONFIG.pairs_digest", html)  # the page actually uses it
            return _extract_config(html)["pairs_digest"]

        same_a = _digest(["p_1", "p_2"], seed=1)
        same_b = _digest(["p_2", "p_1"], seed=7)
        other = _digest(["p_1", "p_3"], seed=1)
        self.assertEqual(same_a, same_b)
        self.assertNotEqual(same_a, other)
        self.assertEqual(len(same_a), 12)

    def test_page_has_no_external_resource_references(self) -> None:
        """Offline requirement: no CDN/font/script network references."""
        pairs = [_pair("p_1", new_note_key="n_a", candidate_key="c_1")]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "primary.html"
            export_annotation_page(pairs, annotator="primary", seed=1, out=out)
            html = out.read_text(encoding="utf-8")

        for forbidden in ("http://", "https://", "<link ", "<script src", "@import", "fonts."):
            self.assertNotIn(forbidden, html)


class VersionConstantsTests(unittest.TestCase):
    """T14 bumped both version constants when it moved to section pairs."""

    def test_guideline_version_is_v2(self) -> None:
        self.assertEqual(GUIDELINE_VERSION, "v2")

    def test_tool_version_is_annotate_v2(self) -> None:
        self.assertEqual(TOOL_VERSION, "annotate-v2")


# ---------------------------------------------------------------------------
# Acceptance point 3 & 4: import rejects unknown pair_id / illegal labels;
# re-importing the same export file does not duplicate.
# ---------------------------------------------------------------------------


class ImportLabelsTests(unittest.TestCase):
    def test_accepts_a_valid_record_for_a_known_pair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            export_file.write_text(json.dumps([_label_payload("p_1")]), encoding="utf-8")
            labels_path = Path(tmp) / "labels.primary.jsonl"

            stats = import_labels(
                export_file, annotator="primary", pairs_index={"p_1"}, labels_path=labels_path
            )

            self.assertEqual(stats.appended, 1)
            self.assertEqual(stats.rejected, 0)
            self.assertEqual(stats.skipped_duplicate, 0)
            self.assertTrue(labels_path.exists())

    def test_rejects_unknown_pair_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            export_file.write_text(
                json.dumps([_label_payload("p_not_in_pool")]), encoding="utf-8"
            )
            labels_path = Path(tmp) / "labels.primary.jsonl"

            stats = import_labels(
                export_file,
                annotator="primary",
                pairs_index={"p_1", "p_2"},
                labels_path=labels_path,
            )

            self.assertEqual(stats.appended, 0)
            self.assertEqual(stats.rejected_unknown_pair_id, 1)
            self.assertFalse(labels_path.exists())

    def test_rejects_illegal_label_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            payload = _label_payload("p_1")
            payload["label"] = "duplicate"  # not one of merge/supersede/link/none
            export_file.write_text(json.dumps([payload]), encoding="utf-8")
            labels_path = Path(tmp) / "labels.primary.jsonl"

            stats = import_labels(
                export_file, annotator="primary", pairs_index={"p_1"}, labels_path=labels_path
            )

            self.assertEqual(stats.appended, 0)
            self.assertEqual(stats.rejected_invalid_label, 1)

    def test_rejects_record_missing_a_required_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            payload = _label_payload("p_1")
            del payload["labeled_at"]
            export_file.write_text(json.dumps([payload]), encoding="utf-8")
            labels_path = Path(tmp) / "labels.primary.jsonl"

            stats = import_labels(
                export_file, annotator="primary", pairs_index={"p_1"}, labels_path=labels_path
            )

            self.assertEqual(stats.appended, 0)
            self.assertEqual(stats.rejected_invalid_label, 1)

    def test_rejects_annotator_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            export_file.write_text(
                json.dumps([_label_payload("p_1", annotator="second")]), encoding="utf-8"
            )
            labels_path = Path(tmp) / "labels.primary.jsonl"

            stats = import_labels(
                export_file, annotator="primary", pairs_index={"p_1"}, labels_path=labels_path
            )

            self.assertEqual(stats.appended, 0)
            self.assertEqual(stats.rejected_annotator_mismatch, 1)

    def test_one_bad_record_does_not_block_the_rest_of_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            good = _label_payload("p_1")
            bad = _label_payload("p_2")
            bad["label"] = "duplicate"
            export_file.write_text(json.dumps([good, bad]), encoding="utf-8")
            labels_path = Path(tmp) / "labels.primary.jsonl"

            stats = import_labels(
                export_file,
                annotator="primary",
                pairs_index={"p_1", "p_2"},
                labels_path=labels_path,
            )

            self.assertEqual(stats.total, 2)
            self.assertEqual(stats.appended, 1)
            self.assertEqual(stats.rejected_invalid_label, 1)

    def test_reimporting_the_exact_same_export_file_does_not_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            export_file.write_text(
                json.dumps(
                    [
                        _label_payload(
                            "p_1", labeled_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
                        ),
                        _label_payload(
                            "p_2", labeled_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
                        ),
                    ]
                ),
                encoding="utf-8",
            )
            labels_path = Path(tmp) / "labels.primary.jsonl"
            pairs_index = {"p_1", "p_2"}

            first = import_labels(
                export_file, annotator="primary", pairs_index=pairs_index, labels_path=labels_path
            )
            second = import_labels(
                export_file, annotator="primary", pairs_index=pairs_index, labels_path=labels_path
            )

            self.assertEqual(first.appended, 2)
            self.assertEqual(second.appended, 0)
            self.assertEqual(second.skipped_duplicate, 2)
            lines = labels_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)

    def test_relabeling_with_a_new_labeled_at_appends_instead_of_deduping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            labels_path = Path(tmp) / "labels.primary.jsonl"
            pairs_index = {"p_1"}

            file1 = Path(tmp) / "export1.json"
            file1.write_text(
                json.dumps(
                    [
                        _label_payload(
                            "p_1",
                            label="link",
                            labeled_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                        )
                    ]
                ),
                encoding="utf-8",
            )
            import_labels(
                file1, annotator="primary", pairs_index=pairs_index, labels_path=labels_path
            )

            file2 = Path(tmp) / "export2.json"
            file2.write_text(
                json.dumps(
                    [
                        _label_payload(
                            "p_1",
                            label="merge",
                            labeled_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
                        )
                    ]
                ),
                encoding="utf-8",
            )
            second = import_labels(
                file2, annotator="primary", pairs_index=pairs_index, labels_path=labels_path
            )

            self.assertEqual(second.appended, 1)
            lines = labels_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)

    def test_pairs_index_may_be_a_pair_id_to_candidate_pair_mapping(self) -> None:
        # The CLI may hand over {pair_id: CandidatePair}; `in` on a dict
        # checks keys, so this must work exactly like a plain set.
        pair = _pair("p_1", new_note_key="n_a", candidate_key="c_1")
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            export_file.write_text(json.dumps([_label_payload("p_1")]), encoding="utf-8")
            labels_path = Path(tmp) / "labels.primary.jsonl"

            stats = import_labels(
                export_file,
                annotator="primary",
                pairs_index={"p_1": pair},
                labels_path=labels_path,
            )

            self.assertEqual(stats.appended, 1)

    def test_non_list_json_root_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "export.json"
            export_file.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
            labels_path = Path(tmp) / "labels.primary.jsonl"

            with self.assertRaises(ValueError):
                import_labels(
                    export_file, annotator="primary", pairs_index={"p_1"}, labels_path=labels_path
                )


class ImportStatsTests(unittest.TestCase):
    def test_rejected_sums_all_three_rejection_reasons(self) -> None:
        stats = ImportStats(
            total=10,
            appended=3,
            skipped_duplicate=2,
            rejected_unknown_pair_id=1,
            rejected_invalid_label=2,
            rejected_annotator_mismatch=2,
        )
        self.assertEqual(stats.rejected, 5)


# ---------------------------------------------------------------------------
# Acceptance point 5: sample_second only draws from allowed_dirs, caps
# non-"none" at max_non_none, fills the rest from "none", seed is fixed.
# ---------------------------------------------------------------------------


class SampleSecondTests(unittest.TestCase):
    def _pairs_and_labels(
        self, *, n_non_none: int, n_none: int, excluded_count: int = 0
    ) -> tuple[list[CandidatePair], dict[str, LabelRecord]]:
        pairs: list[CandidatePair] = []
        labels: dict[str, LabelRecord] = {}
        relations = ["merge", "supersede", "link"]
        for i in range(n_non_none):
            pid = f"nn_{i}"
            pairs.append(_pair(pid, new_note_key=f"note_{i}", candidate_key=f"cand_{i}"))
            labels[pid] = _label_record(pid, label=relations[i % 3])
        for i in range(n_none):
            pid = f"none_{i}"
            pairs.append(_pair(pid, new_note_key=f"note_x_{i}", candidate_key=f"cand_x_{i}"))
            labels[pid] = _label_record(pid, label="none")
        for i in range(excluded_count):
            pid = f"excluded_{i}"
            pairs.append(
                _pair(pid, new_note_key=f"note_e_{i}", candidate_key=f"cand_e_{i}", new_folder="模板")
            )
            labels[pid] = _label_record(pid, label="none")
        return pairs, labels

    def test_caps_non_none_at_max_and_fills_the_rest_with_none(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=40, n_none=40)

        selected = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=1)

        self.assertEqual(len(selected), 50)
        selected_labels = [labels[pid].label for pid in selected]
        self.assertEqual(sum(1 for lbl in selected_labels if lbl != Relation.NONE), 25)
        self.assertEqual(sum(1 for lbl in selected_labels if lbl == Relation.NONE), 25)

    def test_only_samples_from_allowed_dirs(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=5, n_none=5, excluded_count=5)

        selected = sample_second(pairs, labels, allowed_dirs=["folder"], n=50, max_non_none=25, seed=1)

        self.assertEqual(len(selected), 10)
        self.assertTrue(all(not pid.startswith("excluded_") for pid in selected))

    def test_wildcard_allows_every_folder(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=2, n_none=2, excluded_count=3)

        selected = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=1)

        self.assertEqual(len(selected), 7)  # all eligible pairs have a primary label

    def test_pairs_without_a_primary_label_are_excluded(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=3, n_none=0)
        pairs.append(_pair("unlabeled_1", new_note_key="note_u", candidate_key="cand_u"))

        selected = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=1)

        self.assertNotIn("unlabeled_1", selected)
        self.assertEqual(len(selected), 3)

    def test_candidate_folder_outside_allowed_dirs_also_excludes_the_pair(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=2, n_none=0)
        odd_pair = _pair(
            "odd_1", new_note_key="note_odd", candidate_key="cand_odd", candidate_folder="模板"
        )
        pairs.append(odd_pair)
        labels["odd_1"] = _label_record("odd_1", label="link")

        selected = sample_second(pairs, labels, allowed_dirs=["folder"], n=50, max_non_none=25, seed=1)

        self.assertNotIn("odd_1", selected)

    def test_same_seed_is_exactly_reproducible(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=40, n_none=40)

        first = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=99)
        second = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=99)

        self.assertEqual(first, second)

    def test_different_seed_can_change_the_sample(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=40, n_none=40)

        first = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=1)
        second = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=2)

        self.assertNotEqual(first, second)

    def test_fewer_eligible_pairs_than_n_returns_all_of_them(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=3, n_none=2)

        selected = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=1)

        self.assertEqual(len(selected), 5)
        self.assertEqual(set(selected), set(labels.keys()))

    def test_result_contains_no_repeats(self) -> None:
        pairs, labels = self._pairs_and_labels(n_non_none=40, n_none=40)

        selected = sample_second(pairs, labels, allowed_dirs=["*"], n=50, max_non_none=25, seed=5)

        self.assertEqual(len(selected), len(set(selected)))


# ---------------------------------------------------------------------------
# Acceptance point 6: the second annotator's page never carries the
# primary annotator's labels.
# ---------------------------------------------------------------------------


class SecondPageExcludesPrimaryLabelsTests(unittest.TestCase):
    def test_second_export_has_no_label_sure_note_or_annotator_fields_per_pair(self) -> None:
        pairs = [
            _pair("p_1", new_note_key="n_a", candidate_key="c_1"),
            _pair("p_2", new_note_key="n_a", candidate_key="c_2"),
        ]
        # The primary annotator already has opinions on these pairs -- make
        # sure export_annotation_page has no path for that to leak through
        # regardless of which annotator the page is rendered for.
        _primary_opinion_exists = {  # noqa: F841 (documents intent, unused)
            "p_1": _label_record("p_1", label="merge"),
            "p_2": _label_record("p_2", label="none"),
        }

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "second.html"
            export_annotation_page(pairs, annotator="second", seed=1, out=out)
            data = _extract_pairs_data(out.read_text(encoding="utf-8"))

        for item in data:
            for forbidden_key in ("label", "sure", "note", "annotator", "labeled_at"):
                self.assertNotIn(forbidden_key, item)
                self.assertNotIn(forbidden_key, item["new_note"])
                self.assertNotIn(forbidden_key, item["candidate"])
                self.assertNotIn(forbidden_key, item["new_section"])
                self.assertNotIn(forbidden_key, item["candidate_section"])

    def test_second_page_config_blob_only_names_second_as_the_annotator(self) -> None:
        pairs = [_pair("p_1", new_note_key="n_a", candidate_key="c_1")]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "second.html"
            export_annotation_page(pairs, annotator="second", seed=1, out=out)
            config = _extract_config(out.read_text(encoding="utf-8"))

        self.assertEqual(config["annotator"], "second")


# ---------------------------------------------------------------------------
# Thin CLI wiring coverage (eval/relations/annotate.py). Not itself an
# acceptance bullet, but this is what the user's manual import step runs,
# and KS_REPLAY_DIR lets it be exercised fully offline against fixtures.
# ---------------------------------------------------------------------------

_CLI_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _CLI_ROOT / "eval" / "relations" / "annotate.py"


def _load_cli_module() -> object:
    spec = importlib.util.spec_from_file_location("relations_annotate_cli", _CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load CLI module from {_CLI_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_pairs_jsonl(path: Path, pairs: list[CandidatePair]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for pair in pairs:
            handle.write(pair.model_dump_json())
            handle.write("\n")


class AnnotateCliTests(unittest.TestCase):
    def test_export_then_import_round_trip_and_reimport_does_not_duplicate(self) -> None:
        module = _load_cli_module()
        pairs = [
            _pair("p_1", new_note_key="n_a", candidate_key="c_1"),
            _pair("p_2", new_note_key="n_a", candidate_key="c_2"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": tmp}, clear=False):
                # No --version passed below -> must land under the v2
                # default (T14).
                base = Path(tmp) / "v2"
                _write_pairs_jsonl(base / "pairs.jsonl", pairs)

                exit_code = module.main(["export", "--annotator", "primary"])
                self.assertEqual(exit_code, 0)
                self.assertTrue((base / "annotate" / "primary.html").exists())

                export_file = Path(tmp) / "download.json"
                export_file.write_text(
                    json.dumps(
                        [_label_payload("p_1", label="merge"), _label_payload("p_2", label="none")]
                    ),
                    encoding="utf-8",
                )

                exit_code = module.main(
                    ["import", "--annotator", "primary", "--file", str(export_file)]
                )
                self.assertEqual(exit_code, 0)
                labels_path = base / "labels.primary.jsonl"
                self.assertEqual(len(labels_path.read_text(encoding="utf-8").strip().splitlines()), 2)

                # Re-running the identical import must not duplicate.
                exit_code = module.main(
                    ["import", "--annotator", "primary", "--file", str(export_file)]
                )
                self.assertEqual(exit_code, 0)
                self.assertEqual(len(labels_path.read_text(encoding="utf-8").strip().splitlines()), 2)

    def test_import_reports_error_and_nonzero_exit_when_pairs_file_is_missing(self) -> None:
        module = _load_cli_module()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": tmp}, clear=False):
                export_file = Path(tmp) / "download.json"
                export_file.write_text(json.dumps([_label_payload("p_1")]), encoding="utf-8")

                exit_code = module.main(
                    ["import", "--annotator", "primary", "--file", str(export_file)]
                )

        self.assertEqual(exit_code, 1)

    def test_sample_second_cli_writes_second_html_and_second_pairs_json(self) -> None:
        module = _load_cli_module()
        pairs = []
        labels_lines = []
        for i in range(10):
            pid = f"p_{i}"
            pairs.append(_pair(pid, new_note_key=f"n_{i}", candidate_key=f"c_{i}"))
            label_value = "none" if i % 2 == 0 else "link"
            labels_lines.append(_label_record(pid, label=label_value).model_dump_json())

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": tmp}, clear=False):
                # No --version passed below -> must land under the v2
                # default (T14).
                base = Path(tmp) / "v2"
                _write_pairs_jsonl(base / "pairs.jsonl", pairs)
                (base / "labels.primary.jsonl").write_text(
                    "\n".join(labels_lines) + "\n", encoding="utf-8"
                )

                exit_code = module.main(
                    ["sample-second", "--n", "6", "--max-non-none", "3", "--seed", "1"]
                )

                self.assertEqual(exit_code, 0)
                html_path = base / "annotate" / "second.html"
                json_path = base / "second_pairs.json"
                self.assertTrue(html_path.exists())
                self.assertTrue(json_path.exists())

                payload = json.loads(json_path.read_text(encoding="utf-8"))
                self.assertEqual(len(payload["pair_ids"]), 6)
                self.assertEqual(payload["seed"], 1)

                config = _extract_config(html_path.read_text(encoding="utf-8"))
                self.assertEqual(config["annotator"], "second")
                self.assertEqual(config["pair_count"], 6)

    def test_resolve_allowed_dirs_reads_second_annotator_dirs_from_replay_config(self) -> None:
        module = _load_cli_module()
        with tempfile.TemporaryDirectory() as tmp:
            replay_root = Path(tmp)
            (replay_root / "replay_config.json").write_text(
                json.dumps({"second_annotator_dirs": ["笔记", "日记"]}), encoding="utf-8"
            )
            args = argparse.Namespace(allowed_dirs=None)

            result = module._resolve_allowed_dirs(args, replay_root / "v1")

        self.assertEqual(result, ["笔记", "日记"])

    def test_resolve_allowed_dirs_falls_back_to_wildcard_without_a_config_file(self) -> None:
        module = _load_cli_module()
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(allowed_dirs=None)

            result = module._resolve_allowed_dirs(args, Path(tmp) / "v1")

        self.assertEqual(result, ["*"])

    def test_resolve_allowed_dirs_cli_flag_overrides_the_config_file(self) -> None:
        module = _load_cli_module()
        with tempfile.TemporaryDirectory() as tmp:
            replay_root = Path(tmp)
            (replay_root / "replay_config.json").write_text(
                json.dumps({"second_annotator_dirs": ["笔记"]}), encoding="utf-8"
            )
            args = argparse.Namespace(allowed_dirs="a, b ,c")

            result = module._resolve_allowed_dirs(args, replay_root / "v1")

        self.assertEqual(result, ["a", "b", "c"])

    def test_version_flag_defaults_to_v2(self) -> None:
        module = _load_cli_module()
        parser = module._build_arg_parser()

        args = parser.parse_args(["export", "--annotator", "primary"])

        self.assertEqual(args.version, "v2")

    def test_export_cli_reports_v2_data_error_for_a_v1_pairs_file(self) -> None:
        # A v1 (whole-note) pairs.jsonl has no section fields at all; the
        # CLI must surface annotation.py's ValueError as a clear, non-zero
        # exit rather than a traceback or a silently broken page.
        module = _load_cli_module()
        pair = _pair("p_1", new_note_key="n_a", candidate_key="c_1", include_sections=False)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": tmp}, clear=False):
                base = Path(tmp) / "v2"
                _write_pairs_jsonl(base / "pairs.jsonl", [pair])

                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    exit_code = module.main(["export", "--annotator", "primary"])

        self.assertEqual(exit_code, 1)
        self.assertIn("请用 v2 数据", stderr.getvalue())
        self.assertFalse((base / "annotate" / "primary.html").exists())


if __name__ == "__main__":
    unittest.main()
