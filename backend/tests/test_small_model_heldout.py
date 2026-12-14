"""Tests for M4c: the pure parts of eval/small_model/heldout_pairs.py (choosing the notes, reading a job,
tying a rebuilt section to the run's first-pass call).

Every note, request and ledger row here is made up; nothing under ``data/private/`` is read.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

from app.relations.contracts import CandidatePair, NoteVersion, RecallChannelHit, RecallInfo, SectionRef
from app.relations.judges.single_call import build_user_message_v2, recall_reason_format
from app.relations.materials import build_materials_v2

_SMALL_MODEL_DIR = Path(__file__).resolve().parents[2] / "eval" / "small_model"
if str(_SMALL_MODEL_DIR) not in sys.path:
    sys.path.insert(0, str(_SMALL_MODEL_DIR))

import bundle  # noqa: E402
import heldout_pairs as hp  # noqa: E402

T0 = datetime(2026, 9, 24, 8, 0, tzinfo=timezone.utc)


def _note(key: str) -> NoteVersion:
    return NoteVersion(note_key=key, path=f"编造/{key}.md", title=f"标题{key}", commit="", first_add_time=T0,
                       folder="编造", content=f"编造的全文 {key}", char_count=10)


def _section(section_id: str, text: str) -> SectionRef:
    return SectionRef(section_id=section_id, heading_path="一 > 二", start_line=1, end_line=3, text=text,
                      char_count=len(text))


def make_section_pairs(n: int = 3) -> list[CandidatePair]:
    new_note, new_section = _note("new"), _section("ns", "新章节的编造正文，足够长。")
    pairs = []
    for i in range(1, n + 1):
        candidate, cand_section = _note(f"c{i}"), _section(f"cs{i}", f"候选{i}的编造正文。")
        pairs.append(CandidatePair(
            pair_id=f"p_{i}", dataset_version="live-v2", source="live", split="live", snapshot_commit="",
            new_note=new_note, candidate=candidate, new_section=new_section, candidate_section=cand_section,
            recall=RecallInfo(fused_rank=i, fused_score=1.0 / i,
                              channels=[RecallChannelHit(channel="vector", rank=i, score=0.5)]),
            materials=build_materials_v2(new_note, new_section, candidate, cand_section),
        ))
    return pairs


def request_of(pairs: list[CandidatePair]) -> str:
    return build_user_message_v2(pairs, recall_reason_format("bplus_v2"))


def texts(pairs: list[CandidatePair]) -> dict:
    return {"new_text": pairs[0].materials.new_note_text,
            "candidate_texts": [p.materials.candidate_segments[0].text for p in pairs]}


PARSED = {"judgments": [{"candidate": 1, "relation": "none"}, {"candidate": "2", "relation": "merge"},
                        {"candidate": 3, "relation": "link"}]}
LEDGER = {"call-1": "Bplus", "call-2": "Bplus", "verify-1": "C"}


class ChoosingNotesTest(unittest.TestCase):
    def test_test_split_start_is_the_earliest_test_new_note(self) -> None:
        rows = [{"split": "dev", "new_note": {"first_add_time": "2026-01-01T00:00:00+00:00"}},
                {"split": "test", "new_note": {"first_add_time": "2026-09-25T00:00:00+00:00"}},
                {"split": "test", "new_note": {"first_add_time": "2026-09-24T08:00:00+00:00"}}]
        self.assertEqual(hp.test_split_start(rows), T0)
        with self.assertRaises(hp.HeldoutError):
            hp.test_split_start(rows[:1])

    def test_late_notes_keep_the_boundary_and_the_list_order(self) -> None:
        first_add = {"b": T0, "a": datetime(2026, 9, 24, 7, 59, tzinfo=timezone.utc),
                     "c": datetime(2026, 12, 1, tzinfo=timezone.utc), "d": None}
        chosen, unknown = hp.late_notes(["c", "a", "b", "d"], first_add, T0)
        self.assertEqual((chosen, unknown), (["c", "b"], 1))

    def test_note_hash_is_the_bundle_group(self) -> None:
        self.assertEqual(hp.note_hash("编造/键"), bundle.group_of("编造/键"))


class MatchSectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pairs = make_section_pairs()
        self.request = request_of(self.pairs)

    def test_one_call_matches_and_reads_the_first_pass(self) -> None:
        match = hp.match_section([hp.TraceCall(1, "call-1", self.request, PARSED)], ledger_systems=LEDGER,
                                 rebuilt_request=self.request, **texts(self.pairs))
        self.assertTrue(match.ok, match.reason)
        self.assertEqual(match.call_ids, ["call-1"])
        self.assertTrue(match.exact_request)
        self.assertEqual(match.initial_relations, ["none", "merge", "link"])

    def test_a_retry_is_the_same_call(self) -> None:
        attempts = [hp.TraceCall(2, "call-2", self.request, PARSED), hp.TraceCall(1, "call-1", self.request, None)]
        match = hp.match_section(attempts, ledger_systems=LEDGER, **texts(self.pairs))
        self.assertTrue(match.ok)
        self.assertEqual(match.call_ids, ["call-1", "call-2"])
        self.assertFalse(match.exact_request)  # no rebuilt request given

    def test_not_exactly_one_call(self) -> None:
        cases = {
            "two first attempts": [hp.TraceCall(1, "call-1", self.request, PARSED),
                                   hp.TraceCall(1, "call-2", self.request, PARSED)],
            "call not in the ledger": [hp.TraceCall(1, "call-9", self.request, PARSED)],
            "a checking call": [hp.TraceCall(1, "verify-1", self.request, PARSED)],
            "two requests": [hp.TraceCall(1, "call-1", self.request, None),
                             hp.TraceCall(2, "call-2", self.request + " ", PARSED)],
            "no request": [hp.TraceCall(1, "call-1", None, PARSED)],
        }
        for name, attempts in cases.items():
            with self.subTest(name):
                match = hp.match_section(attempts, ledger_systems=LEDGER, **texts(self.pairs))
                self.assertEqual((match.ok, match.reason), (False, "not_one_call"))

    def test_text_must_sit_in_its_own_numbered_block(self) -> None:
        good = texts(self.pairs)
        swapped = {**good, "candidate_texts": [good["candidate_texts"][1], good["candidate_texts"][0],
                                               good["candidate_texts"][2]]}
        fewer = {**good, "candidate_texts": good["candidate_texts"][:2]}
        other_new = {**good, "new_text": "不在请求里的编造正文"}
        new_in_candidates = {**good, "new_text": good["candidate_texts"][0]}
        for name, kwargs in {"swapped": swapped, "fewer": fewer, "other new text": other_new,
                             "new text only among candidates": new_in_candidates}.items():
            with self.subTest(name):
                match = hp.match_section([hp.TraceCall(1, "call-1", self.request, PARSED)], ledger_systems=LEDGER,
                                         **kwargs)
                self.assertEqual((match.ok, match.reason), (False, "text"))

    def test_no_trace_and_unparsed_reply(self) -> None:
        self.assertEqual(hp.match_section(None, ledger_systems=LEDGER, **texts(self.pairs)).reason, "no_trace")
        match = hp.match_section([hp.TraceCall(1, "call-1", self.request, None)], ledger_systems=LEDGER,
                                 **texts(self.pairs))
        self.assertEqual((match.ok, match.reason), (False, "parse"))

    def test_candidate_blocks(self) -> None:
        head, blocks = hp.candidate_blocks(self.request, 3)
        self.assertIn(self.pairs[0].materials.new_note_text, head)
        for pair, block in zip(self.pairs, blocks):
            self.assertIn(pair.materials.candidate_segments[0].text, block)
        self.assertIsNone(hp.candidate_blocks(self.request, 2))
        self.assertIsNone(hp.candidate_blocks(self.request, 4))


class InitialRelationsTest(unittest.TestCase):
    def test_read_as_the_judge_reads_them(self) -> None:
        parsed = {"judgments": [
            {"candidate": "1", "relation": "supersede"},
            {"candidate": 1, "relation": "none"},  # a duplicate: the first one counts
            {"candidate": 3, "relation": "rewrite"},  # unknown relation -> none
            {"candidate": True, "relation": "merge"},  # not a number
            {"candidate": 7, "relation": "merge"},  # no such candidate
        ]}
        relations, flags = hp.initial_relations(parsed, 3)
        self.assertEqual(relations, ["supersede", "none", "none"])
        self.assertEqual(flags, ["", "missing", "invalid"])


class ReadJobTest(unittest.TestCase):
    def _job(self, traces: list, ledger: list, trajectories: list | None = None) -> Path:
        job = Path(tempfile.mkdtemp()) / "job_test"
        job.mkdir()
        for name, rows in (("traces.jsonl", traces), ("ledger.jsonl", ledger), ("trajectories.jsonl", trajectories)):
            if rows is not None:
                (job / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        return job

    def test_first_pass_traces_ledger_and_checks(self) -> None:
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        job = self._job(
            traces=[{"system": "Bplus", "new_note_key": "k", "new_section_id": "s1", "attempt": 1, "call_id": "c1",
                     "messages": messages, "parsed": PARSED},
                    {"system": "link_select", "new_note_key": "k", "attempt": 1, "call_id": "l1",
                     "messages": messages, "parsed": None}],
            ledger=[{"kind": "chat", "call_id": "c1", "system": "Bplus", "new_note_key": "k"},
                    {"kind": "chat", "call_id": "v1", "system": "C", "new_note_key": "k"},
                    {"kind": "embedding", "call_id": "e1", "system": "index", "new_note_key": "k"}],
            trajectories=[{"pair_id": "p_1", "call_ids": ["v1"]}],
        )
        records = hp.read_job(job)
        self.assertEqual((records.job_id, records.note_key), ("job_test", "k"))
        self.assertEqual(list(records.first_pass), ["s1"])
        self.assertEqual(records.first_pass["s1"][0].user_message, "u")
        self.assertEqual([row["call_id"] for row in records.ledger], ["c1", "v1"])
        self.assertEqual(records.check_calls, {"p_1": ["v1"]})

    def test_a_job_must_hold_one_note(self) -> None:
        job = self._job(traces=[], ledger=[{"kind": "chat", "call_id": "a", "new_note_key": "k1"},
                                           {"kind": "chat", "call_id": "b", "new_note_key": "k2"}])
        with self.assertRaises(hp.HeldoutError):
            hp.read_job(job)

    def test_ledger_rows_for_calls_drop_the_note_path(self) -> None:
        row = hp.ledger_row_for_calls({"call_id": "c", "new_note_key": "编造/路径.md", "input_tokens": 3})
        self.assertNotIn("new_note_key", row)
        self.assertEqual((row["call_id"], row["input_tokens"]), ("c", 3))


if __name__ == "__main__":
    unittest.main()
