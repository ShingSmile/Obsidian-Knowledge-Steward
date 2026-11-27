"""Tests for T02: relation data contracts (backend/app/relations/contracts.py)
and the JSONL helpers built on top of them (backend/app/relations/jsonl.py).
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from pydantic import ValidationError

from app.relations.contracts import (
    L3,
    CandidatePair,
    Evidence,
    LabelRecord,
    Materials,
    NoteVersion,
    PairJudgment,
    ReadStep,
    RecallChannelHit,
    RecallInfo,
    Relation,
    RunManifest,
    Segment,
    UsageRecord,
)
from app.relations.jsonl import append_jsonl, latest_labels, read_jsonl


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _note_version(note_key: str, *, content: str = "body text") -> NoteVersion:
    return NoteVersion(
        note_key=note_key,
        path=f"{note_key}.md",
        title=note_key,
        commit="c" * 40,
        first_add_time=_now(),
        folder="folder",
        content=content,
        char_count=len(content),
    )


def _label(
    *,
    pair_id: str = "p_1",
    annotator: str = "primary",
    label: str = "link",
    labeled_at: datetime | None = None,
) -> LabelRecord:
    return LabelRecord(
        pair_id=pair_id,
        annotator=annotator,  # type: ignore[arg-type]
        label=label,  # type: ignore[arg-type]
        sure=True,
        guideline_version="v1",
        tool_version="v1",
        labeled_at=labeled_at or _now(),
    )


class RelationEnumTests(unittest.TestCase):
    """Relation / L3 (design doc §3: merge, supersede, link, none)."""

    def test_label_accepts_only_four_relation_values(self) -> None:
        for value in ["merge", "supersede", "link", "none"]:
            record = _label(label=value)
            self.assertEqual(record.label, Relation(value))

        for bad_value in ["duplicate", "related", "", "MERGE", "merge "]:
            with self.assertRaises(ValidationError):
                _label(label=bad_value)

    def test_l3_is_merge_and_supersede_only(self) -> None:
        self.assertEqual(L3, {Relation.MERGE, Relation.SUPERSEDE})
        self.assertNotIn(Relation.LINK, L3)
        self.assertNotIn(Relation.NONE, L3)


class NoteVersionTests(unittest.TestCase):
    def test_construct_with_defaults(self) -> None:
        note = _note_version("n_a")
        self.assertEqual(note.tags, [])
        self.assertEqual(note.aliases, [])
        self.assertEqual(note.properties, {})
        self.assertEqual(note.char_count, len("body text"))

    def test_construct_with_full_frontmatter(self) -> None:
        note = NoteVersion(
            note_key="n_a",
            path="a.md",
            title="A",
            commit="c" * 40,
            first_add_time=_now(),
            folder="inbox",
            tags=["#project"],
            aliases=["A alias"],
            properties={"status": "draft"},
            content="hello",
            char_count=5,
        )
        self.assertEqual(note.tags, ["#project"])
        self.assertEqual(note.properties["status"], "draft")


class RecallInfoTests(unittest.TestCase):
    def test_channel_only_accepts_known_values(self) -> None:
        for channel in ["title", "bm25", "vector", "link"]:
            hit = RecallChannelHit(channel=channel, rank=1, score=0.5)  # type: ignore[arg-type]
            self.assertEqual(hit.channel, channel)

        with self.assertRaises(ValidationError):
            RecallChannelHit(channel="fulltext", rank=1, score=0.5)  # type: ignore[arg-type]

    def test_recall_info_collects_channels(self) -> None:
        info = RecallInfo(
            fused_rank=1,
            fused_score=0.75,
            channels=[
                RecallChannelHit(channel="bm25", rank=1, score=0.9),
                RecallChannelHit(channel="vector", rank=2, score=0.6),
            ],
        )
        self.assertEqual(len(info.channels), 2)
        self.assertEqual(info.channels[0].channel, "bm25")


class SegmentMaterialsTests(unittest.TestCase):
    def test_segment_source_only_accepts_new_or_candidate(self) -> None:
        for source in ["new", "candidate"]:
            seg = Segment(source=source, start_line=1, end_line=2, text="x")  # type: ignore[arg-type]
            self.assertEqual(seg.source, source)
        with self.assertRaises(ValidationError):
            Segment(source="old", start_line=1, end_line=2, text="x")  # type: ignore[arg-type]

    def test_materials_defaults_segment_list_empty(self) -> None:
        materials = Materials(
            new_note_text="full text",
            new_note_truncated=False,
            candidate_summary="a short summary",
        )
        self.assertEqual(materials.candidate_segments, [])


def _full_candidate_pair() -> CandidatePair:
    """A pair with every optional/score-bearing field populated, so the
    for_annotation() leak tests below are meaningful."""
    recall = RecallInfo(
        fused_rank=1,
        fused_score=0.93,
        channels=[
            RecallChannelHit(channel="bm25", rank=1, score=12.3, detail={"term": "x"}),
            RecallChannelHit(channel="vector", rank=1, score=0.87),
        ],
    )
    materials = Materials(
        new_note_text="new note body",
        new_note_truncated=False,
        candidate_summary="candidate summary",
        candidate_segments=[
            Segment(source="candidate", heading_path="## H", start_line=1, end_line=3, text="seg"),
        ],
    )
    return CandidatePair(
        pair_id="p_full",
        dataset_version="replay-v1",
        split="dev",
        snapshot_commit="c" * 40,
        new_note=_note_version("n_new", content="new note body"),
        candidate=_note_version("n_cand", content="candidate body"),
        recall=recall,
        materials=materials,
    )


class CandidatePairTests(unittest.TestCase):
    def test_source_defaults_to_replay(self) -> None:
        pair = _full_candidate_pair()
        self.assertEqual(pair.source, "replay")

    def test_split_only_accepts_dev_or_test(self) -> None:
        with self.assertRaises(ValidationError):
            CandidatePair(
                pair_id="p_bad",
                dataset_version="replay-v1",
                split="train",  # type: ignore[arg-type]
                snapshot_commit="c" * 40,
                new_note=_note_version("n_new"),
                candidate=_note_version("n_cand"),
                recall=RecallInfo(fused_rank=1, fused_score=0.1),
                materials=Materials(
                    new_note_text="x", new_note_truncated=False, candidate_summary="y"
                ),
            )

    def test_for_annotation_contains_only_pair_id_and_note_views(self) -> None:
        pair = _full_candidate_pair()
        view = pair.for_annotation()

        self.assertEqual(set(view.keys()), {"pair_id", "new_note", "candidate"})
        expected_note_keys = {"title", "path", "folder", "first_add_time", "content"}
        self.assertEqual(set(view["new_note"].keys()), expected_note_keys)
        self.assertEqual(set(view["candidate"].keys()), expected_note_keys)
        self.assertEqual(view["pair_id"], "p_full")
        self.assertEqual(view["new_note"]["content"], "new note body")

    def test_for_annotation_has_no_recall_materials_split_or_score_fields(self) -> None:
        pair = _full_candidate_pair()
        view = pair.for_annotation()

        # Forbidden top-level keys.
        for forbidden in ("recall", "materials", "split", "source", "snapshot_commit", "dataset_version"):
            self.assertNotIn(forbidden, view)

        # No score-bearing field anywhere, at any nesting depth.
        serialized = str(view)
        for forbidden_token in ("score", "fused_rank", "fused_score", "channel", "rank"):
            self.assertNotIn(forbidden_token, serialized)


class LabelRecordTests(unittest.TestCase):
    def test_note_is_optional(self) -> None:
        record = _label()
        self.assertIsNone(record.note)

    def test_annotator_only_accepts_primary_or_second(self) -> None:
        with self.assertRaises(ValidationError):
            _label(annotator="tertiary")


class EvidenceReadStepTests(unittest.TestCase):
    def test_evidence_requires_quote_and_location(self) -> None:
        evidence = Evidence(source="n_a", quote="exact quote", location="L10-12", verified=True)
        self.assertTrue(evidence.verified)

    def test_read_step_fields(self) -> None:
        step = ReadStep(step=1, action="read_section", target="n_a#intro", reason="check claim")
        self.assertEqual(step.step, 1)


class PairJudgmentTests(unittest.TestCase):
    def test_confidence_defaults_to_none_for_rule_based_systems(self) -> None:
        judgment = PairJudgment(
            run_id="A1-20261126-000000-abc1234",
            system="A1",
            pair_id="p_1",
            new_note_key="n_new",
            relation=Relation.NONE,
            status="ok",
        )
        self.assertIsNone(judgment.confidence)
        self.assertEqual(judgment.evidence, [])
        self.assertEqual(judgment.read_trace, [])

    def test_status_only_accepts_ok_or_failed(self) -> None:
        with self.assertRaises(ValidationError):
            PairJudgment(
                run_id="B-1",
                system="B",
                pair_id="p_1",
                new_note_key="n_new",
                relation=Relation.LINK,
                status="timeout",  # type: ignore[arg-type]
            )

    def test_system_only_accepts_known_systems(self) -> None:
        for system in ["A1", "A2", "B", "C", "D"]:
            judgment = PairJudgment(
                run_id="r",
                system=system,  # type: ignore[arg-type]
                pair_id="p_1",
                new_note_key="n_new",
                relation=Relation.NONE,
                status="ok",
            )
            self.assertEqual(judgment.system, system)
        with self.assertRaises(ValidationError):
            PairJudgment(
                run_id="r",
                system="E",  # type: ignore[arg-type]
                pair_id="p_1",
                new_note_key="n_new",
                relation=Relation.NONE,
                status="ok",
            )


class UsageRecordTests(unittest.TestCase):
    def test_token_and_latency_fields_default_to_zero(self) -> None:
        record = UsageRecord(
            call_id="call_1",
            run_id="B-1",
            system="B",
            kind="chat",
            new_note_key="n_new",
            provider="openai-compatible",
            model="gpt-x",
            prompt_version="v1",
            status="failed",
            error="timeout",
            started_at=_now(),
        )
        self.assertEqual(record.input_tokens, 0)
        self.assertEqual(record.cached_input_tokens, 0)
        self.assertEqual(record.output_tokens, 0)
        self.assertEqual(record.latency_ms, 0)

    def test_kind_only_accepts_chat_or_embedding(self) -> None:
        with self.assertRaises(ValidationError):
            UsageRecord(
                call_id="call_1",
                run_id="B-1",
                system="B",
                kind="completion",  # type: ignore[arg-type]
                new_note_key="n_new",
                provider="openai-compatible",
                model="gpt-x",
                prompt_version="v1",
                status="ok",
                started_at=_now(),
            )

    def test_index_embedding_call_needs_no_note_or_prompt(self) -> None:
        record = UsageRecord(
            call_id="call_2",
            run_id="index-1",
            system="index",
            kind="embedding",
            provider="siliconflow",
            model="BAAI/bge-m3",
            input_tokens=7,
            status="ok",
            started_at=_now(),
        )
        self.assertIsNone(record.new_note_key)
        self.assertIsNone(record.prompt_version)
        self.assertEqual(record.flags, [])


class RunManifestOfficialTests(unittest.TestCase):
    """Formula-level coverage of RunManifest.official = not git_dirty.

    Git-backed, temp-repo coverage of the same formula lives in
    test_relations_manifest.py (acceptance point 4).
    """

    def _manifest(self, *, git_dirty: bool) -> RunManifest:
        return RunManifest(
            run_id="r1",
            argv=["cmd"],
            started_at=_now(),
            git_commit="c" * 40,
            git_dirty=git_dirty,
        )

    def test_official_true_when_not_dirty(self) -> None:
        self.assertTrue(self._manifest(git_dirty=False).official)

    def test_official_false_when_dirty(self) -> None:
        self.assertFalse(self._manifest(git_dirty=True).official)

    def test_official_is_derived_not_settable(self) -> None:
        # official is a computed_field; passing it as a constructor kwarg
        # must not let a caller fake an "official" result out of sync with
        # git_dirty.
        manifest = RunManifest(
            run_id="r1",
            argv=["cmd"],
            started_at=_now(),
            git_commit="c" * 40,
            git_dirty=True,
            official=True,  # type: ignore[call-arg]
        )
        self.assertFalse(manifest.official)


class JsonlReadWriteTests(unittest.TestCase):
    def test_append_then_read_round_trips_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "labels.primary.jsonl"
            first = _label(pair_id="p_1", labeled_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
            second = _label(pair_id="p_2", labeled_at=datetime(2026, 1, 2, tzinfo=timezone.utc))

            append_jsonl(path, [first, second])
            loaded = read_jsonl(path, LabelRecord)

            self.assertEqual(len(loaded), 2)
            self.assertTrue(all(isinstance(item, LabelRecord) for item in loaded))
            self.assertEqual(loaded[0].pair_id, "p_1")
            self.assertEqual(loaded[1].pair_id, "p_2")
            self.assertEqual(loaded[0].labeled_at, first.labeled_at)

    def test_append_is_additive_across_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "labels.primary.jsonl"
            append_jsonl(path, [_label(pair_id="p_1")])
            append_jsonl(path, [_label(pair_id="p_2")])

            loaded = read_jsonl(path, LabelRecord)
            self.assertEqual([r.pair_id for r in loaded], ["p_1", "p_2"])

    def test_append_jsonl_creates_missing_parent_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "nested" / "dir" / "labels.primary.jsonl"
            append_jsonl(path, [_label()])
            self.assertTrue(path.exists())

    def test_read_jsonl_skips_blank_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "labels.primary.jsonl"
            append_jsonl(path, [_label(pair_id="p_1")])
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n   \n")

            loaded = read_jsonl(path, LabelRecord)
            self.assertEqual(len(loaded), 1)


class LatestLabelsTests(unittest.TestCase):
    """latest_labels() acceptance point: newest labeled_at wins per
    (pair_id, annotator)."""

    def test_picks_newest_labeled_at_per_pair_and_annotator(self) -> None:
        older = _label(
            pair_id="p_1",
            annotator="primary",
            label="link",
            labeled_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        newer = _label(
            pair_id="p_1",
            annotator="primary",
            label="merge",
            labeled_at=datetime(2026, 1, 5, tzinfo=timezone.utc),
        )

        result = latest_labels([older, newer])

        self.assertEqual(len(result), 1)
        self.assertEqual(result[("p_1", "primary")].label, Relation.MERGE)

    def test_order_in_input_does_not_matter(self) -> None:
        older = _label(
            pair_id="p_1",
            annotator="primary",
            label="link",
            labeled_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        newer = _label(
            pair_id="p_1",
            annotator="primary",
            label="merge",
            labeled_at=datetime(2026, 1, 5, tzinfo=timezone.utc),
        )

        result = latest_labels([newer, older])
        self.assertEqual(result[("p_1", "primary")].label, Relation.MERGE)

    def test_annotators_are_tracked_independently(self) -> None:
        primary = _label(pair_id="p_1", annotator="primary", label="merge")
        second = _label(pair_id="p_1", annotator="second", label="none")

        result = latest_labels([primary, second])

        self.assertEqual(len(result), 2)
        self.assertEqual(result[("p_1", "primary")].label, Relation.MERGE)
        self.assertEqual(result[("p_1", "second")].label, Relation.NONE)

    def test_empty_input_returns_empty_mapping(self) -> None:
        self.assertEqual(latest_labels([]), {})


if __name__ == "__main__":
    unittest.main()
