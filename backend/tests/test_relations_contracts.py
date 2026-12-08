"""Tests for T02: relation data contracts (backend/app/relations/contracts.py)
and the JSONL helpers built on top of them (backend/app/relations/jsonl.py).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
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
    SectionRef,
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

    def test_materials_new_outline_defaults_to_none(self) -> None:
        """v1 semantics (whole-note pairs have no separate outline)."""
        materials = Materials(
            new_note_text="full text",
            new_note_truncated=False,
            candidate_summary="a short summary",
        )
        self.assertIsNone(materials.new_outline)

    def test_materials_new_outline_can_be_set(self) -> None:
        """v2 semantics (design doc §2): new note's title + first 20 headings."""
        materials = Materials(
            new_note_text="full text",
            new_note_truncated=False,
            candidate_summary="a short summary",
            new_outline="新笔记标题\n- H1\n- H2",
        )
        self.assertEqual(materials.new_outline, "新笔记标题\n- H1\n- H2")


class SectionRefTests(unittest.TestCase):
    """SectionRef (design doc §2): section_id, heading_path, start_line,
    end_line, text, char_count -- the v2 judgment unit."""

    def test_construct_with_all_fields(self) -> None:
        section = SectionRef(
            section_id="s_1",
            heading_path="H1 > H1.1",
            start_line=5,
            end_line=12,
            text="section body",
            char_count=len("section body"),
        )
        self.assertEqual(section.section_id, "s_1")
        self.assertEqual(section.heading_path, "H1 > H1.1")
        self.assertEqual(section.start_line, 5)
        self.assertEqual(section.end_line, 12)
        self.assertEqual(section.text, "section body")
        self.assertEqual(section.char_count, len("section body"))

    def test_missing_required_field_raises(self) -> None:
        with self.assertRaises(ValidationError):
            SectionRef(  # type: ignore[call-arg]
                heading_path="H1",
                start_line=1,
                end_line=2,
                text="x",
                char_count=1,
            )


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


def _full_candidate_pair_with_sections() -> CandidatePair:
    """``_full_candidate_pair()`` plus ``new_section``/``candidate_section``
    (v2 section-pair shape), for the for_annotation() v2 tests below."""
    pair = _full_candidate_pair()
    return pair.model_copy(
        update={
            "dataset_version": "replay-v2",
            "new_section": SectionRef(
                section_id="s_new_1",
                heading_path="H1 > H1.1",
                start_line=1,
                end_line=10,
                text="new section text",
                char_count=len("new section text"),
            ),
            "candidate_section": SectionRef(
                section_id="s_cand_1",
                heading_path="H2",
                start_line=20,
                end_line=30,
                text="candidate section text",
                char_count=len("candidate section text"),
            ),
        }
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

    def test_new_section_and_candidate_section_default_to_none(self) -> None:
        """v1 pairs (built before this task) never set these -- both must
        default to None, not be required."""
        pair = _full_candidate_pair()
        self.assertIsNone(pair.new_section)
        self.assertIsNone(pair.candidate_section)

    def test_v1_pair_jsonl_line_without_section_fields_still_parses(self) -> None:
        """Acceptance point 1: a pairs.jsonl line frozen before this task
        (the key is entirely absent, not just null) must still parse, with
        both section fields resolving to None -- the v1 dataset is
        read-only and must never need a migration."""
        pair = _full_candidate_pair()
        v1_style = pair.model_dump(mode="json")
        del v1_style["new_section"]
        del v1_style["candidate_section"]

        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "pairs.jsonl"
            path.write_text(json.dumps(v1_style) + "\n", encoding="utf-8")
            loaded = read_jsonl(path, CandidatePair)

        self.assertEqual(len(loaded), 1)
        reparsed = loaded[0]
        assert isinstance(reparsed, CandidatePair)
        self.assertIsNone(reparsed.new_section)
        self.assertIsNone(reparsed.candidate_section)
        self.assertEqual(reparsed.pair_id, pair.pair_id)

    def test_for_annotation_includes_both_sections_when_both_are_set(self) -> None:
        """Acceptance point 1: for_annotation() on a section-pair (v2) gives
        both sections' heading_path/text, nothing else off SectionRef."""
        pair = _full_candidate_pair_with_sections()
        view = pair.for_annotation()

        self.assertEqual(
            set(view.keys()),
            {"pair_id", "new_note", "candidate", "new_section", "candidate_section"},
        )
        self.assertEqual(set(view["new_section"].keys()), {"heading_path", "text"})
        self.assertEqual(set(view["candidate_section"].keys()), {"heading_path", "text"})
        assert pair.new_section is not None and pair.candidate_section is not None
        self.assertEqual(view["new_section"]["heading_path"], pair.new_section.heading_path)
        self.assertEqual(view["new_section"]["text"], pair.new_section.text)
        self.assertEqual(view["candidate_section"]["heading_path"], pair.candidate_section.heading_path)
        self.assertEqual(view["candidate_section"]["text"], pair.candidate_section.text)

    def test_for_annotation_with_sections_still_has_no_recall_materials_split_or_score_fields(
        self,
    ) -> None:
        pair = _full_candidate_pair_with_sections()
        view = pair.for_annotation()

        for forbidden in ("recall", "materials", "split", "source", "snapshot_commit", "dataset_version"):
            self.assertNotIn(forbidden, view)
        serialized = str(view)
        for forbidden_token in ("score", "fused_rank", "fused_score", "channel", "rank"):
            self.assertNotIn(forbidden_token, serialized)
        # SectionRef's own section_id/start_line/end_line/char_count must not
        # leak either -- for_annotation() only ever shows heading_path/text.
        for forbidden_field in ("section_id", "start_line", "end_line", "char_count"):
            self.assertNotIn(forbidden_field, view["new_section"])
            self.assertNotIn(forbidden_field, view["candidate_section"])

    def test_for_annotation_omits_section_keys_when_only_one_side_is_set(self) -> None:
        """Half-populated sections (should not occur in valid v2 data -- see
        CandidatePair's own docstring) must not leak a one-sided, incomplete
        section view: for_annotation() requires *both* before showing either."""
        pair = _full_candidate_pair_with_sections()
        one_sided = pair.model_copy(update={"candidate_section": None})

        view = one_sided.for_annotation()

        self.assertNotIn("new_section", view)
        self.assertNotIn("candidate_section", view)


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


class T18WideningTests(unittest.TestCase):
    """T18: new literal values and optional fields; old records unchanged.

    The two "old" lines below are written exactly the way the pre-T18 code
    dumped a LabelRecord / PairJudgment (field order, ``null`` for the
    optional fields that already existed). All content is made up.
    """

    OLD_LABEL_LINE = (
        '{"pair_id":"p_old","annotator":"primary","label":"merge","sure":true,"note":null,'
        '"guideline_version":"g1","tool_version":"t1","labeled_at":"2026-11-30T08:00:00Z"}'
    )
    OLD_JUDGMENT_LINE = (
        '{"run_id":"B-20261130-080000-abc1234","system":"B","pair_id":"p_old","new_note_key":"n_new",'
        '"relation":"link","confidence":null,"evidence":[{"source":"new","quote":"made-up quote",'
        '"location":"new:正文","verified":true}],"read_trace":[],"call_ids":["c1"],"status":"ok",'
        '"flags":[],"reason":null}'
    )

    def _judgment(self, **overrides: object) -> PairJudgment:
        fields: dict[str, object] = dict(
            run_id="r", system="B", pair_id="p_1", new_note_key="n_new", relation=Relation.NONE, status="ok"
        )
        fields.update(overrides)
        return PairJudgment(**fields)  # type: ignore[arg-type]

    def test_old_label_and_judgment_lines_round_trip_byte_for_byte(self) -> None:
        self.assertEqual(LabelRecord.model_validate_json(self.OLD_LABEL_LINE).model_dump_json(), self.OLD_LABEL_LINE)
        self.assertEqual(
            PairJudgment.model_validate_json(self.OLD_JUDGMENT_LINE).model_dump_json(), self.OLD_JUDGMENT_LINE
        )

    def test_old_lines_round_trip_through_jsonl_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            for name, line, model in (
                ("labels.jsonl", self.OLD_LABEL_LINE, LabelRecord),
                ("judgments.jsonl", self.OLD_JUDGMENT_LINE, PairJudgment),
            ):
                source = Path(tmp_dir) / name
                source.write_text(line + "\n", encoding="utf-8")
                copy = Path(tmp_dir) / f"copy-{name}"
                append_jsonl(copy, read_jsonl(source, model))
                self.assertEqual(copy.read_bytes(), source.read_bytes())

    def test_unset_new_fields_are_absent_but_old_nulls_stay(self) -> None:
        label_json = json.loads(_label().model_dump_json())
        self.assertNotIn("accepted", label_json)
        self.assertNotIn("category", label_json)
        self.assertIn("note", label_json)
        self.assertIsNone(label_json["note"])
        self.assertNotIn("accepted", _label().model_dump())

        judgment_json = json.loads(self._judgment().model_dump_json())
        self.assertNotIn("rule_refs", judgment_json)
        self.assertNotIn("escalated", judgment_json)
        self.assertIsNone(judgment_json["confidence"])
        self.assertIsNone(judgment_json["reason"])
        self.assertNotIn("rule_refs", self._judgment().model_dump(mode="json"))

    def test_set_new_fields_are_written_and_read_back(self) -> None:
        label = LabelRecord(
            pair_id="p_1", annotator="program", label=Relation.SUPERSEDE, sure=True,
            guideline_version="g", tool_version="t", labeled_at=_now(),
            accepted=[Relation.MERGE, Relation.SUPERSEDE], category="later-version",
        )
        dumped = json.loads(label.model_dump_json())
        self.assertEqual(dumped["accepted"], ["merge", "supersede"])
        self.assertEqual(dumped["category"], "later-version")
        self.assertEqual(LabelRecord.model_validate_json(label.model_dump_json()), label)

        # [] ("no rule applied") and False are real values, not "unset".
        judgment = self._judgment(system="Bplus", rule_refs=[], escalated=False)
        dumped = json.loads(judgment.model_dump_json())
        self.assertEqual(dumped["rule_refs"], [])
        self.assertIs(dumped["escalated"], False)
        with_refs = self._judgment(system="C0", rule_refs=["R1", "R3"], escalated=True)
        self.assertEqual(PairJudgment.model_validate_json(with_refs.model_dump_json()), with_refs)

    def test_new_literal_values_are_accepted_and_others_still_rejected(self) -> None:
        pair = _full_candidate_pair()
        for source in ("revision", "planted"):
            self.assertEqual(CandidatePair.model_validate({**pair.model_dump(), "source": source}).source, source)
        with self.assertRaises(ValidationError):
            CandidatePair.model_validate({**pair.model_dump(), "source": "synthetic"})

        self.assertEqual(_label(annotator="program").annotator, "program")
        for system in ("Bplus", "C0"):
            self.assertEqual(self._judgment(system=system).system, system)
        with self.assertRaises(ValidationError):
            self._judgment(system="B+")

        for system in ("Bplus", "C0", "guide"):
            record = UsageRecord(
                call_id="c", run_id="r", system=system, kind="chat",  # type: ignore[arg-type]
                provider="p", model="m", status="ok", started_at=_now(),
            )
            self.assertEqual(record.system, system)

    def test_accepted_empty_or_without_label_is_rejected_on_read(self) -> None:
        base = json.loads(self.OLD_LABEL_LINE)
        for accepted in ([], ["link", "none"]):  # label is "merge"
            line = json.dumps({**base, "annotator": "program", "accepted": accepted})
            with self.assertRaises(ValidationError):
                LabelRecord.model_validate_json(line)
            with tempfile.TemporaryDirectory() as tmp_dir:
                path = Path(tmp_dir) / "labels.program.jsonl"
                path.write_text(line + "\n", encoding="utf-8")
                with self.assertRaises(ValidationError):
                    read_jsonl(path, LabelRecord)
        ok = LabelRecord.model_validate_json(json.dumps({**base, "accepted": ["merge", "supersede"]}))
        self.assertEqual(ok.accepted, [Relation.MERGE, Relation.SUPERSEDE])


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
