"""Tests for T08: the relation judges (backend/app/relations/judges/).

Mirrors test_relations_llm.py's urllib-mocking style for B (single_call.py):
``urllib.request.urlopen`` is mocked at ``app.relations.llm.urllib_request.urlopen``
(where ``app.relations.llm.chat`` actually looks it up), using the same
``_Response``/payload-building helpers, so B's retry-then-fail behaviour runs
through the real ``chat()`` + ``Ledger`` code (no network, but a real ledger
row per HTTP attempt) rather than a hand-rolled fake of ``chat()`` itself.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from app.relations.contracts import (
    CandidatePair,
    Materials,
    NoteVersion,
    PairJudgment,
    RecallChannelHit,
    RecallInfo,
    Relation,
    Segment,
    SectionRef,
    UsageRecord,
)
from app.relations.judges.base import RunContext, enforce_single_l3
from app.relations.judges.rules import A1Judge, A2Judge, normalize_title_token, titles_or_aliases_match
from app.relations.judges import single_call
from app.relations.judges.single_call import BJudge, build_user_message, build_user_message_v2
from app.relations.ledger import Ledger
from app.relations.llm import ChatModelConfig, ChatResult


# ---------------------------------------------------------------------------
# Shared fixtures (self-contained; not imported by/from other test files, to
# match this repo's existing test_relations_*.py style).
# ---------------------------------------------------------------------------


def _note(
    key: str,
    *,
    title: str,
    aliases: list[str] | None = None,
    content: str = "note body",
    path: str | None = None,
) -> NoteVersion:
    return NoteVersion(
        note_key=key,
        path=path if path is not None else f"{key}.md",
        title=title,
        commit="c" * 40,
        first_add_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        folder="inbox",
        aliases=aliases or [],
        content=content,
        char_count=len(content),
    )


def _pair(
    *,
    pair_id: str,
    new_note: NoteVersion,
    candidate: NoteVersion,
    fused_rank: int = 1,
    channels: list[RecallChannelHit] | None = None,
    new_note_text: str = "new note full text",
    candidate_summary: str = "candidate summary",
    candidate_segments: list[Segment] | None = None,
) -> CandidatePair:
    return CandidatePair(
        pair_id=pair_id,
        dataset_version="replay-v1",
        split="dev",
        snapshot_commit="c" * 40,
        new_note=new_note,
        candidate=candidate,
        recall=RecallInfo(fused_rank=fused_rank, fused_score=1.0, channels=channels or []),
        materials=Materials(
            new_note_text=new_note_text,
            new_note_truncated=False,
            candidate_summary=candidate_summary,
            candidate_segments=candidate_segments or [],
        ),
    )


def _ctx(tmp_dir: str, *, chat_config: ChatModelConfig | None = None) -> RunContext:
    return RunContext(
        run_id="r1",
        ledger=Ledger(Path(tmp_dir) / "ledger.jsonl"),
        chat_config=chat_config,
        out_dir=Path(tmp_dir),
    )


def _chat_config(**overrides: object) -> ChatModelConfig:
    defaults: dict[str, object] = {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com",
        "api_key": "sk-test",
        "model": "deepseek-flash",
        "max_retries": 0,
    }
    defaults.update(overrides)
    return ChatModelConfig(**defaults)  # type: ignore[arg-type]


def _chat_response_payload(
    *, content: str, finish_reason: str = "stop", prompt_tokens: int = 50, completion_tokens: int = 20
) -> bytes:
    body = {
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


class _Response:
    """Fakes the context manager ``urllib.request.urlopen()`` returns."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._payload


def _good_payload_text(entries: list[dict[str, object]]) -> str:
    return json.dumps({"judgments": entries}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# A1 / A2 rule tests ("A1、A2 在夹具上的输出与手算一致（含别名相等、两路都
# 排第一的情形）").
# ---------------------------------------------------------------------------


class NormalizeTitleTokenTests(unittest.TestCase):
    def test_strips_punctuation_and_casefolds(self) -> None:
        self.assertEqual(normalize_title_token("Hybrid-Retrieval Eval!!"), "hybridretrievaleval")
        self.assertEqual(normalize_title_token("混合检索评测"), "混合检索评测")

    def test_empty_or_symbol_only_normalizes_to_empty_string(self) -> None:
        self.assertEqual(normalize_title_token("---"), "")
        self.assertEqual(normalize_title_token(""), "")


class TitlesOrAliasesMatchTests(unittest.TestCase):
    """2026-11-27 审查修正: matching is symmetric and set-based -- each note
    contributes {title, filename, every alias}, and the two sets only need
    to intersect (not just "new note's title vs candidate's title-or-alias")."""

    def test_exact_title_match(self) -> None:
        new_note = _note("n1", title="混合检索评测")
        candidate = _note("c1", title="混合检索评测")
        self.assertTrue(titles_or_aliases_match(new_note, candidate))

    def test_title_match_ignores_case_and_punctuation(self) -> None:
        new_note = _note("n1", title="Hybrid-Retrieval Eval!!")
        candidate = _note("c1", title="hybrid retrieval eval")
        self.assertTrue(titles_or_aliases_match(new_note, candidate))

    def test_new_title_equal_to_candidate_alias_matches(self) -> None:
        new_note = _note("n1", title="混合检索评测")
        candidate = _note("c1", title="评测笔记", aliases=["混合检索评测"])
        self.assertTrue(titles_or_aliases_match(new_note, candidate))

    def test_new_alias_equal_to_candidate_title_matches(self) -> None:
        """The reverse direction of the above -- the original one-directional
        implementation missed this (task card 审查意见 ①; coordinator's
        required test 1: "新笔记的别名等于候选标题")."""
        new_note = _note("n1", title="今天的笔记", aliases=["混合检索评测"])
        candidate = _note("c1", title="混合检索评测")
        self.assertTrue(titles_or_aliases_match(new_note, candidate))

    def test_filename_match_when_titles_and_aliases_differ(self) -> None:
        """Same filename (path's last segment, extension stripped), fully
        different title/aliases on both sides (coordinator's required test
        2: "新笔记文件名等于候选文件名而 title 字段不同")."""
        new_note = _note("n1", title="笔记甲", path="inbox/共享文件名.md")
        candidate = _note("c1", title="笔记乙", path="archive/共享文件名.md")
        self.assertTrue(titles_or_aliases_match(new_note, candidate))

    def test_unrelated_titles_filenames_and_aliases_do_not_match(self) -> None:
        new_note = _note("n1", title="读书摘录")
        candidate = _note("c1", title="接口文档", aliases=["API 文档"])
        self.assertFalse(titles_or_aliases_match(new_note, candidate))

    def test_both_sides_fully_empty_identity_tokens_never_match(self) -> None:
        """Coordinator's required test 3: "两边都只有空标题时不匹配" --
        title AND filename both normalize to "", no aliases on either side,
        so both identity-token sets are empty and an empty intersection is
        never treated as a match."""
        new_note = _note("n1", title="---", path="---.md")
        candidate = _note("c1", title="!!!", path="!!!.md")
        self.assertFalse(titles_or_aliases_match(new_note, candidate))


class A1JudgeTests(unittest.TestCase):
    def test_exact_title_match_is_merge_with_no_confidence(self) -> None:
        new_note = _note("n1", title="混合检索评测")
        candidate = _note("c1", title="混合检索评测")
        pair = _pair(pair_id="p1", new_note=new_note, candidate=candidate)
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A1Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.MERGE)
        self.assertIsNone(judgment.confidence)
        self.assertEqual(judgment.system, "A1")
        self.assertEqual(judgment.status, "ok")

    def test_alias_equal_to_new_title_is_merge(self) -> None:
        new_note = _note("n1", title="混合检索评测")
        candidate = _note("c1", title="评测笔记", aliases=["混合检索评测"])
        pair = _pair(pair_id="p1", new_note=new_note, candidate=candidate)
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A1Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.MERGE)

    def test_filename_match_alone_is_merge(self) -> None:
        """End-to-end check that the symmetric filename match (rules.py
        审查修正) actually flows through the Judge, not just the bare
        titles_or_aliases_match helper."""
        new_note = _note("n1", title="笔记甲", path="inbox/共享文件名.md")
        candidate = _note("c1", title="笔记乙", path="archive/共享文件名.md")
        pair = _pair(pair_id="p1", new_note=new_note, candidate=candidate)
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A1Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.MERGE)

    def test_no_match_is_none_with_no_confidence(self) -> None:
        new_note = _note("n1", title="读书摘录")
        candidate = _note("c1", title="接口文档")
        pair = _pair(pair_id="p1", new_note=new_note, candidate=candidate)
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A1Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.NONE)
        self.assertIsNone(judgment.confidence)

    def test_judges_every_pair_given_for_the_note(self) -> None:
        new_note = _note("n1", title="新笔记")
        match = _note("c1", title="新笔记")
        no_match = _note("c2", title="不相关")
        pairs = [
            _pair(pair_id="p1", new_note=new_note, candidate=match),
            _pair(pair_id="p2", new_note=new_note, candidate=no_match),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            judgments = A1Judge().judge_note(pairs, _ctx(tmp))
        by_id = {j.pair_id: j for j in judgments}
        self.assertEqual(by_id["p1"].relation, Relation.MERGE)
        self.assertEqual(by_id["p2"].relation, Relation.NONE)


class A2JudgeTests(unittest.TestCase):
    def test_title_match_is_supersede_with_no_confidence(self) -> None:
        new_note = _note("n1", title="混合检索评测")
        candidate = _note("c1", title="混合检索评测")
        pair = _pair(pair_id="p1", new_note=new_note, candidate=candidate)
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A2Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.SUPERSEDE)
        self.assertIsNone(judgment.confidence)
        self.assertEqual(judgment.system, "A2")

    def test_alias_match_is_supersede(self) -> None:
        new_note = _note("n1", title="混合检索评测")
        candidate = _note("c1", title="评测笔记", aliases=["混合检索评测"])
        pair = _pair(pair_id="p1", new_note=new_note, candidate=candidate)
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A2Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.SUPERSEDE)

    def test_ranked_first_in_both_bm25_and_vector_is_supersede(self) -> None:
        new_note = _note("n1", title="新笔记标题")
        candidate = _note("c1", title="候选标题")
        pair = _pair(
            pair_id="p1",
            new_note=new_note,
            candidate=candidate,
            channels=[
                RecallChannelHit(channel="bm25", rank=1, score=10.0),
                RecallChannelHit(channel="vector", rank=1, score=0.9),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A2Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.SUPERSEDE)

    def test_ranked_first_in_only_bm25_is_not_enough(self) -> None:
        new_note = _note("n1", title="新笔记标题")
        candidate = _note("c1", title="候选标题")
        pair = _pair(
            pair_id="p1",
            new_note=new_note,
            candidate=candidate,
            channels=[
                RecallChannelHit(channel="bm25", rank=1, score=10.0),
                RecallChannelHit(channel="vector", rank=2, score=0.5),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A2Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.NONE)

    def test_ranked_first_in_only_vector_is_not_enough(self) -> None:
        new_note = _note("n1", title="新笔记标题")
        candidate = _note("c1", title="候选标题")
        pair = _pair(
            pair_id="p1",
            new_note=new_note,
            candidate=candidate,
            channels=[
                RecallChannelHit(channel="bm25", rank=3, score=1.0),
                RecallChannelHit(channel="vector", rank=1, score=0.9),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A2Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.NONE)

    def test_no_title_match_and_not_ranked_first_is_none(self) -> None:
        new_note = _note("n1", title="读书摘录")
        candidate = _note("c1", title="接口文档")
        pair = _pair(
            pair_id="p1",
            new_note=new_note,
            candidate=candidate,
            channels=[RecallChannelHit(channel="bm25", rank=3, score=1.0)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            [judgment] = A2Judge().judge_note([pair], _ctx(tmp))
        self.assertEqual(judgment.relation, Relation.NONE)


# ---------------------------------------------------------------------------
# enforce_single_l3 ("同一新笔记出现两个合并/取代 -> 只保留把握最高的（并列
# 取召回名次靠前）；其余降为互链并加 downgraded_l3；A1 也走这条").
# ---------------------------------------------------------------------------


class EnforceSingleL3Tests(unittest.TestCase):
    def test_keeps_higher_confidence_and_downgrades_the_other(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand_a = _note("ca", title="候选A")
        cand_b = _note("cb", title="候选B")
        pair_a = _pair(pair_id="p_a", new_note=new_note, candidate=cand_a, fused_rank=2)
        pair_b = _pair(pair_id="p_b", new_note=new_note, candidate=cand_b, fused_rank=1)
        judgment_a = PairJudgment(
            run_id="r", system="B", pair_id="p_a", new_note_key="n1",
            relation=Relation.MERGE, confidence=0.6, status="ok",
        )
        judgment_b = PairJudgment(
            run_id="r", system="B", pair_id="p_b", new_note_key="n1",
            relation=Relation.SUPERSEDE, confidence=0.9, status="ok",
        )

        result = enforce_single_l3([judgment_a, judgment_b], [pair_a, pair_b])
        by_id = {j.pair_id: j for j in result}

        self.assertEqual(by_id["p_b"].relation, Relation.SUPERSEDE)
        self.assertNotIn("downgraded_l3", by_id["p_b"].flags)
        self.assertEqual(by_id["p_a"].relation, Relation.LINK)
        self.assertIn("downgraded_l3", by_id["p_a"].flags)
        # Nothing else about the downgraded judgment changes.
        self.assertEqual(by_id["p_a"].confidence, 0.6)

    def test_tie_break_by_recall_rank_when_confidence_is_none_a1_style(self) -> None:
        """A1 also goes through this (task card: "A1 也走这条"): both
        confidences are None, so the tie is broken purely by fused_rank."""
        new_note = _note("n1", title="新笔记")
        cand_a = _note("ca", title="候选A")
        cand_b = _note("cb", title="候选B")
        pair_a = _pair(pair_id="p_a", new_note=new_note, candidate=cand_a, fused_rank=3)
        pair_b = _pair(pair_id="p_b", new_note=new_note, candidate=cand_b, fused_rank=1)
        judgment_a = PairJudgment(
            run_id="r", system="A1", pair_id="p_a", new_note_key="n1",
            relation=Relation.MERGE, confidence=None, status="ok",
        )
        judgment_b = PairJudgment(
            run_id="r", system="A1", pair_id="p_b", new_note_key="n1",
            relation=Relation.MERGE, confidence=None, status="ok",
        )

        result = enforce_single_l3([judgment_a, judgment_b], [pair_a, pair_b])
        by_id = {j.pair_id: j for j in result}

        self.assertEqual(by_id["p_b"].relation, Relation.MERGE)  # fused_rank=1 wins the tie
        self.assertEqual(by_id["p_a"].relation, Relation.LINK)
        self.assertIn("downgraded_l3", by_id["p_a"].flags)

    def test_single_l3_judgment_is_untouched(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand_a = _note("ca", title="候选A")
        pair_a = _pair(pair_id="p_a", new_note=new_note, candidate=cand_a, fused_rank=1)
        judgment_a = PairJudgment(
            run_id="r", system="B", pair_id="p_a", new_note_key="n1",
            relation=Relation.MERGE, confidence=0.5, status="ok",
        )

        result = enforce_single_l3([judgment_a], [pair_a])

        self.assertEqual(result, [judgment_a])

    def test_link_and_none_judgments_are_never_downgraded(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand_a = _note("ca", title="候选A")
        cand_b = _note("cb", title="候选B")
        pair_a = _pair(pair_id="p_a", new_note=new_note, candidate=cand_a)
        pair_b = _pair(pair_id="p_b", new_note=new_note, candidate=cand_b)
        judgment_a = PairJudgment(
            run_id="r", system="B", pair_id="p_a", new_note_key="n1",
            relation=Relation.LINK, confidence=0.9, status="ok",
        )
        judgment_b = PairJudgment(
            run_id="r", system="B", pair_id="p_b", new_note_key="n1",
            relation=Relation.NONE, confidence=0.1, status="ok",
        )

        result = enforce_single_l3([judgment_a, judgment_b], [pair_a, pair_b])

        self.assertEqual(result, [judgment_a, judgment_b])

    def test_different_new_notes_are_not_cross_downgraded(self) -> None:
        note_1 = _note("n1", title="新笔记一")
        note_2 = _note("n2", title="新笔记二")
        cand_1 = _note("c1", title="候选一")
        cand_2 = _note("c2", title="候选二")
        pair_1 = _pair(pair_id="p_1", new_note=note_1, candidate=cand_1, fused_rank=1)
        pair_2 = _pair(pair_id="p_2", new_note=note_2, candidate=cand_2, fused_rank=1)
        judgment_1 = PairJudgment(
            run_id="r", system="A1", pair_id="p_1", new_note_key="n1",
            relation=Relation.MERGE, confidence=None, status="ok",
        )
        judgment_2 = PairJudgment(
            run_id="r", system="A1", pair_id="p_2", new_note_key="n2",
            relation=Relation.SUPERSEDE, confidence=None, status="ok",
        )

        result = enforce_single_l3([judgment_1, judgment_2], [pair_1, pair_2])

        self.assertEqual([j.relation for j in result], [Relation.MERGE, Relation.SUPERSEDE])


# ---------------------------------------------------------------------------
# B (single_call.py) -- fake-model tests.
# ---------------------------------------------------------------------------


class BuildUserMessageTests(unittest.TestCase):
    def test_includes_new_note_text_and_each_candidate_summary(self) -> None:
        new_note = _note("n1", title="新笔记标题")
        cand1 = _note("c1", title="候选一标题")
        cand2 = _note("c2", title="候选二标题")
        pairs = [
            _pair(pair_id="p1", new_note=new_note, candidate=cand1, new_note_text="新笔记正文ABC", candidate_summary="候选一摘要XYZ"),
            _pair(pair_id="p2", new_note=new_note, candidate=cand2, new_note_text="新笔记正文ABC", candidate_summary="候选二摘要QRS"),
        ]
        message = build_user_message(pairs)
        self.assertIn("新笔记正文ABC", message)
        self.assertIn("候选一摘要XYZ", message)
        self.assertIn("候选二摘要QRS", message)
        self.assertIn("候选 1", message)
        self.assertIn("候选 2", message)

    def test_empty_pairs_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_user_message([])


class BJudgeNormalJsonTests(unittest.TestCase):
    def test_normal_json_produces_matching_judgments_and_one_ledger_row(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        cand2 = _note("c2", title="候选二")
        pair1 = _pair(
            pair_id="p1", new_note=new_note, candidate=cand1,
            new_note_text="新笔记正文，记录了实验A的结果。", candidate_summary="候选一的摘要",
        )
        pair2 = _pair(
            pair_id="p2", new_note=new_note, candidate=cand2,
            new_note_text="新笔记正文，记录了实验A的结果。", candidate_summary="候选二的摘要",
        )
        content = _good_payload_text(
            [
                {
                    "candidate": 1,
                    "relation": "link",
                    "confidence": 0.7,
                    "evidence": [{"source": "new", "quote": "记录了实验A的结果"}],
                    "reason": "两篇都提到实验A，但角度不同",
                },
                {"candidate": 2, "relation": "none", "confidence": 0.2, "evidence": [], "reason": "无实质关系"},
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ) as mock_urlopen:
                judgments = BJudge().judge_note([pair1, pair2], ctx)

            self.assertEqual(mock_urlopen.call_count, 1)
            by_pair = {j.pair_id: j for j in judgments}
            self.assertEqual(by_pair["p1"].relation, Relation.LINK)
            self.assertEqual(by_pair["p1"].status, "ok")
            self.assertEqual(len(by_pair["p1"].evidence), 1)
            self.assertTrue(by_pair["p1"].evidence[0].verified)
            self.assertEqual(by_pair["p2"].relation, Relation.NONE)
            self.assertEqual(by_pair["p2"].status, "ok")
            self.assertEqual(len(ctx.ledger.records()), 1)
            trace_lines = (Path(tmp) / "traces.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(trace_lines), 1)
            trace = json.loads(trace_lines[0])
            self.assertEqual(trace["new_note_key"], "n1")
            self.assertIsNotNone(trace["parsed"])


class BPromptWiringTests(unittest.TestCase):
    def test_system_message_is_the_prompt_file_and_user_message_carries_material(self) -> None:
        new_note = _note("n1", title="新笔记标题")
        cand1 = _note("c1", title="候选标题")
        pair1 = _pair(
            pair_id="p1", new_note=new_note, candidate=cand1,
            new_note_text="新笔记正文内容XYZ", candidate_summary="候选摘要内容ABC",
        )
        content = _good_payload_text([{"candidate": 1, "relation": "none", "confidence": 0.1, "evidence": [], "reason": "x"}])

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ) as mock_urlopen:
                BJudge().judge_note([pair1], ctx)

        request = mock_urlopen.call_args.args[0]
        sent_payload = json.loads(request.data.decode("utf-8"))
        system_message, user_message = sent_payload["messages"]
        self.assertEqual(system_message["role"], "system")
        self.assertIn("json", system_message["content"])
        self.assertIn("merge", system_message["content"])
        self.assertIn("supersede", system_message["content"])
        self.assertEqual(user_message["role"], "user")
        self.assertIn("新笔记正文内容XYZ", user_message["content"])
        self.assertIn("候选摘要内容ABC", user_message["content"])
        self.assertEqual(sent_payload["response_format"], {"type": "json_object"})


class BJudgeRetryTests(unittest.TestCase):
    def test_bad_json_then_good_json_retries_once_and_succeeds(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        pair1 = _pair(pair_id="p1", new_note=new_note, candidate=cand1)
        good_content = _good_payload_text(
            [{"candidate": 1, "relation": "none", "confidence": 0.1, "evidence": [], "reason": "无关"}]
        )
        responses = [
            _Response(_chat_response_payload(content="这不是合法的 JSON 字符串")),
            _Response(_chat_response_payload(content=good_content)),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen", side_effect=responses
            ) as mock_urlopen:
                judgments = BJudge().judge_note([pair1], ctx)

            self.assertEqual(mock_urlopen.call_count, 2)
            self.assertEqual(judgments[0].relation, Relation.NONE)
            self.assertEqual(judgments[0].status, "ok")
            self.assertEqual(len(judgments[0].call_ids), 2)
            self.assertEqual(len(ctx.ledger.records()), 2)
            trace_lines = (Path(tmp) / "traces.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(trace_lines), 2)
            self.assertIsNone(json.loads(trace_lines[0])["parsed"])
            self.assertIsNotNone(json.loads(trace_lines[1])["parsed"])

    def test_truncated_then_good_json_retries_and_succeeds(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        pair1 = _pair(pair_id="p1", new_note=new_note, candidate=cand1)
        good_content = _good_payload_text(
            [{"candidate": 1, "relation": "none", "confidence": 0.1, "evidence": [], "reason": "无关"}]
        )
        responses = [
            _Response(_chat_response_payload(content="{\"judgments\": [", finish_reason="length")),
            _Response(_chat_response_payload(content=good_content)),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=responses) as mock_urlopen:
                judgments = BJudge().judge_note([pair1], ctx)

            self.assertEqual(mock_urlopen.call_count, 2)
            self.assertEqual(judgments[0].status, "ok")

    def test_bad_json_twice_fails_whole_note_with_ledger_records(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        cand2 = _note("c2", title="候选二")
        pair1 = _pair(pair_id="p1", new_note=new_note, candidate=cand1)
        pair2 = _pair(pair_id="p2", new_note=new_note, candidate=cand2)
        responses = [
            _Response(_chat_response_payload(content="坏内容1，不是json")),
            _Response(_chat_response_payload(content="坏内容2，还不是json")),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=responses) as mock_urlopen:
                judgments = BJudge().judge_note([pair1, pair2], ctx)

            self.assertEqual(mock_urlopen.call_count, 2)
            self.assertEqual(len(judgments), 2)
            for judgment in judgments:
                self.assertEqual(judgment.relation, Relation.NONE)
                self.assertEqual(judgment.status, "failed")

            records = ctx.ledger.records()
            self.assertEqual(len(records), 2)
            self.assertTrue(all(record.status == "ok" for record in records))  # HTTP itself succeeded


class BJudgeEvidenceVerificationTests(unittest.TestCase):
    def test_quote_not_a_substring_of_materials_is_unverified_and_flagged(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        pair1 = _pair(
            pair_id="p1", new_note=new_note, candidate=cand1,
            new_note_text="新笔记真实正文", candidate_summary="候选一真实摘要",
        )
        content = _good_payload_text(
            [
                {
                    "candidate": 1,
                    "relation": "link",
                    "confidence": 0.5,
                    "evidence": [{"source": "new", "quote": "材料里完全不存在的这句话"}],
                    "reason": "测试",
                }
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ):
                [judgment] = BJudge().judge_note([pair1], ctx)

        self.assertFalse(judgment.evidence[0].verified)
        self.assertIn("evidence_unverified", judgment.flags)

    def test_quote_that_is_a_verbatim_substring_of_new_note_text_is_verified(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        pair1 = _pair(
            pair_id="p1", new_note=new_note, candidate=cand1,
            new_note_text="新笔记真实正文，包含关键句子", candidate_summary="候选一真实摘要",
        )
        content = _good_payload_text(
            [
                {
                    "candidate": 1,
                    "relation": "link",
                    "confidence": 0.5,
                    "evidence": [{"source": "new", "quote": "包含关键句子"}],
                    "reason": "测试",
                }
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ):
                [judgment] = BJudge().judge_note([pair1], ctx)

        self.assertTrue(judgment.evidence[0].verified)
        self.assertNotIn("evidence_unverified", judgment.flags)

    def test_quote_from_candidate_summary_is_verified_against_candidate_material_only(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        pair1 = _pair(
            pair_id="p1", new_note=new_note, candidate=cand1,
            new_note_text="新笔记正文", candidate_summary="候选摘要里的关键信息",
        )
        # A "new"-sourced quote that is only in the candidate's material must
        # NOT verify -- the source tag has to match which side it was given.
        content = _good_payload_text(
            [
                {
                    "candidate": 1,
                    "relation": "link",
                    "confidence": 0.5,
                    "evidence": [{"source": "new", "quote": "候选摘要里的关键信息"}],
                    "reason": "测试",
                }
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ):
                [judgment] = BJudge().judge_note([pair1], ctx)

        self.assertFalse(judgment.evidence[0].verified)
        self.assertIn("evidence_unverified", judgment.flags)


class BJudgeMissingAndDuplicateOutputTests(unittest.TestCase):
    def test_candidate_number_missing_from_output_is_none_with_flag(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        cand2 = _note("c2", title="候选二")
        pair1 = _pair(pair_id="p1", new_note=new_note, candidate=cand1)
        pair2 = _pair(pair_id="p2", new_note=new_note, candidate=cand2)
        content = _good_payload_text(
            [{"candidate": 1, "relation": "none", "confidence": 0.1, "evidence": [], "reason": "x"}]
        )  # candidate 2 never mentioned

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ):
                judgments = BJudge().judge_note([pair1, pair2], ctx)

        by_id = {j.pair_id: j for j in judgments}
        self.assertEqual(by_id["p2"].relation, Relation.NONE)
        self.assertIn("missing_in_output", by_id["p2"].flags)
        self.assertEqual(by_id["p1"].relation, Relation.NONE)
        self.assertNotIn("missing_in_output", by_id["p1"].flags)
        # The whole call still succeeded; a missing candidate is not a
        # call-level failure.
        self.assertEqual(by_id["p1"].status, "ok")
        self.assertEqual(by_id["p2"].status, "ok")

    def test_duplicate_candidate_number_keeps_first_entry_and_flags_it(self) -> None:
        new_note = _note("n1", title="新笔记")
        cand1 = _note("c1", title="候选一")
        pair1 = _pair(pair_id="p1", new_note=new_note, candidate=cand1)
        content = _good_payload_text(
            [
                {"candidate": 1, "relation": "link", "confidence": 0.4, "evidence": [], "reason": "first"},
                {"candidate": 1, "relation": "merge", "confidence": 0.9, "evidence": [], "reason": "second"},
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ):
                [judgment] = BJudge().judge_note([pair1], ctx)

        self.assertEqual(judgment.relation, Relation.LINK)  # first entry wins
        self.assertIn("duplicate_in_output", judgment.flags)


# ---------------------------------------------------------------------------
# T15: v2 (section-pair) fixtures and tests. All text is invented.
# ---------------------------------------------------------------------------


def _section(section_id: str, heading_path: str, text: str = "章节正文") -> SectionRef:
    return SectionRef(
        section_id=section_id, heading_path=heading_path, start_line=1, end_line=5,
        text=text, char_count=len(text),
    )


def _pair_v2(
    *,
    pair_id: str,
    new_note: NoteVersion,
    candidate: NoteVersion,
    new_heading: str = "总览 > 方法",
    cand_heading: str = "概述 > 实验方法",
    new_section_id: str = "s1",
    cand_section_id: str = "t1",
    fused_rank: int = 1,
    channels: list[RecallChannelHit] | None = None,
    new_text: str = "新章节正文：把学习率改为0.01。",
    new_outline: str | None = "新笔记目录：总览 / 方法 / 结果",
    cand_text: str = "候选章节正文：学习率为0.1。",
    cand_outline: str = "候选笔记目录：概述 / 实验方法",
    segments: list[Segment] | None = None,
    with_sections: bool = True,
) -> CandidatePair:
    if segments is None:
        segments = [
            Segment(source="candidate", heading_path=cand_heading, start_line=3, end_line=9, text=cand_text)
        ]
    return CandidatePair(
        pair_id=pair_id,
        dataset_version="replay-v2",
        split="dev",
        snapshot_commit="c" * 40,
        new_note=new_note,
        candidate=candidate,
        new_section=_section(new_section_id, new_heading, "SECRET-NEW-FULL") if with_sections else None,
        candidate_section=_section(cand_section_id, cand_heading, "SECRET-CAND-FULL") if with_sections else None,
        recall=RecallInfo(fused_rank=fused_rank, fused_score=1.0, channels=channels or []),
        materials=Materials(
            new_note_text=new_text,
            new_note_truncated=False,
            candidate_summary=cand_outline,
            candidate_segments=segments,
            new_outline=new_outline,
        ),
    )


def _both_first() -> list[RecallChannelHit]:
    return [
        RecallChannelHit(channel="bm25", rank=1, score=3.0),
        RecallChannelHit(channel="vector", rank=1, score=0.9),
    ]


class SectionRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = _ctx(self.tmp.name)
        self.new = _note("n1", title="笔记甲")
        self.cand = _note("c1", title="笔记乙")

    def test_a1_last_heading_level_normalized_equal_is_merge(self) -> None:
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=self.cand,
                        new_heading="甲 > 实验 方法", cand_heading="乙 > 丙 > 实验-方法")
        self.assertEqual(A1Judge().judge_note([pair], self.ctx)[0].relation, Relation.MERGE)

    def test_a1_different_last_heading_is_none_even_if_notes_share_title(self) -> None:
        cand = _note("c1", title="笔记甲")
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=cand,
                        new_heading="甲 > 方法", cand_heading="乙 > 结果")
        self.assertEqual(A1Judge().judge_note([pair], self.ctx)[0].relation, Relation.NONE)

    def test_a1_empty_heading_falls_back_to_note_identity(self) -> None:
        cand = _note("c1", title="Other", aliases=["笔记甲"])
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=cand,
                        new_heading="", cand_heading="某章节")
        # new side has no heading -> {笔记甲}; candidate side heading "某章节" -> no overlap
        self.assertEqual(A1Judge().judge_note([pair], self.ctx)[0].relation, Relation.NONE)
        pair2 = _pair_v2(pair_id="p2", new_note=self.new, candidate=cand, new_heading="", cand_heading="")
        # both empty -> note tokens {笔记甲} vs {other, c1, 笔记甲}
        self.assertEqual(A1Judge().judge_note([pair2], self.ctx)[0].relation, Relation.MERGE)

    def test_a1_heading_normalizing_to_nothing_falls_back(self) -> None:
        cand = _note("c1", title="笔记甲")
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=cand, new_heading="甲 > ---", cand_heading="")
        self.assertEqual(A1Judge().judge_note([pair], self.ctx)[0].relation, Relation.MERGE)

    def test_a2_heading_match_is_supersede(self) -> None:
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=self.cand,
                        new_heading="甲 > 参数", cand_heading="乙 > 参数")
        self.assertEqual(A2Judge().judge_note([pair], self.ctx)[0].relation, Relation.SUPERSEDE)

    def test_a2_both_channels_first_is_supersede(self) -> None:
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=self.cand,
                        new_heading="甲 > 参数", cand_heading="乙 > 结果", channels=_both_first())
        self.assertEqual(A2Judge().judge_note([pair], self.ctx)[0].relation, Relation.SUPERSEDE)

    def test_a2_single_channel_first_is_none(self) -> None:
        channels = [RecallChannelHit(channel="bm25", rank=1, score=3.0),
                    RecallChannelHit(channel="vector", rank=2, score=0.5)]
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=self.cand,
                        new_heading="甲 > 参数", cand_heading="乙 > 结果", channels=channels)
        self.assertEqual(A2Judge().judge_note([pair], self.ctx)[0].relation, Relation.NONE)

    def test_v2_pair_missing_sections_raises(self) -> None:
        pair = _pair_v2(pair_id="p", new_note=self.new, candidate=self.cand, with_sections=False)
        with self.assertRaises(ValueError):
            A1Judge().judge_note([pair], self.ctx)
        with self.assertRaises(ValueError):
            A2Judge().judge_note([pair], self.ctx)


class EnforceSingleL3SectionTests(unittest.TestCase):
    def _j(self, pair_id: str, relation: Relation, conf: float | None) -> PairJudgment:
        return PairJudgment(run_id="r", system="B", pair_id=pair_id, new_note_key="n1",
                            relation=relation, confidence=conf, status="ok")

    def test_two_sections_of_same_note_each_keep_one_l3(self) -> None:
        new, c1, c2 = _note("n1", title="甲"), _note("c1", title="乙"), _note("c2", title="丙")
        pairs = [
            _pair_v2(pair_id="a1", new_note=new, candidate=c1, new_section_id="s1"),
            _pair_v2(pair_id="a2", new_note=new, candidate=c2, new_section_id="s2"),
        ]
        out = enforce_single_l3(
            [self._j("a1", Relation.MERGE, 0.5), self._j("a2", Relation.SUPERSEDE, 0.6)], pairs
        )
        self.assertEqual([j.relation for j in out], [Relation.MERGE, Relation.SUPERSEDE])
        self.assertTrue(all("downgraded_l3" not in j.flags for j in out))

    def test_two_l3_in_one_section_keeps_only_one(self) -> None:
        new, c1, c2 = _note("n1", title="甲"), _note("c1", title="乙"), _note("c2", title="丙")
        pairs = [
            _pair_v2(pair_id="a1", new_note=new, candidate=c1, new_section_id="s1"),
            _pair_v2(pair_id="a2", new_note=new, candidate=c2, new_section_id="s1"),
        ]
        out = enforce_single_l3(
            [self._j("a1", Relation.MERGE, 0.5), self._j("a2", Relation.MERGE, 0.9)], pairs
        )
        by_id = {j.pair_id: j for j in out}
        self.assertEqual(by_id["a2"].relation, Relation.MERGE)
        self.assertEqual(by_id["a1"].relation, Relation.LINK)
        self.assertIn("downgraded_l3", by_id["a1"].flags)

    def test_v2_pair_without_section_raises(self) -> None:
        new, c1 = _note("n1", title="甲"), _note("c1", title="乙")
        pair = _pair_v2(pair_id="a1", new_note=new, candidate=c1, with_sections=False)
        with self.assertRaises(ValueError):
            enforce_single_l3([self._j("a1", Relation.MERGE, 0.5)], [pair])


class BV2Tests(unittest.TestCase):
    def _pairs(self) -> list[CandidatePair]:
        new = _note("n1", title="新笔记甲")
        return [
            _pair_v2(pair_id="p1", new_note=new, candidate=_note("c1", title="候选乙"),
                     channels=[RecallChannelHit(channel="bm25", rank=2, score=1.5)]),
            _pair_v2(pair_id="p2", new_note=new, candidate=_note("c2", title="候选丙"),
                     cand_text="候选丙章节正文：另一个实验。"),
        ]

    def test_user_message_uses_only_materials(self) -> None:
        message = build_user_message_v2(self._pairs())
        for needle in ("新章节正文：把学习率改为0.01。", "新笔记目录：总览 / 方法 / 结果",
                       "候选章节正文：学习率为0.1。", "候选笔记目录：概述 / 实验方法", "bm25 第2名"):
            self.assertIn(needle, message)
        self.assertNotIn("SECRET", message)
        self.assertNotIn("note body", message)

    def test_user_message_says_when_the_pack_stops_short_of_the_section(self) -> None:
        """B is told a section was cut (from its recorded length alone), on
        either side, and is never handed the uncut text."""
        pair = _pair_v2(pair_id="p1", new_note=_note("n1", title="新笔记甲"),
                        candidate=_note("c1", title="候选乙"))
        shown_new, shown_cand = pair.materials.new_note_text, pair.materials.candidate_segments[0].text
        long_new = pair.new_section.model_copy(update={"char_count": 4321})
        long_cand = pair.candidate_section.model_copy(update={"char_count": 17141})
        cut = pair.model_copy(update={"new_section": long_new, "candidate_section": long_cand})

        message = build_user_message_v2([cut])
        self.assertIn(f"新章节正文（已截断：原文共 4321 字，这里只有前 {len(shown_new)} 字）：", message)
        self.assertIn(f"候选章节正文（已截断：原文共 17141 字，这里只有前 {len(shown_cand)} 字）：", message)
        self.assertNotIn("SECRET", message)

        # A pack that holds the whole section (recorded length == shown length)
        # carries no note at all.
        exact = pair.model_copy(update={
            "new_section": pair.new_section.model_copy(update={"char_count": len(shown_new)}),
            "candidate_section": pair.candidate_section.model_copy(update={"char_count": len(shown_cand)}),
        })
        whole = build_user_message_v2([exact])
        self.assertNotIn("已截断", whole)
        self.assertIn("- 新章节正文：", whole)
        self.assertIn("- 候选章节正文：", whole)

    def test_missing_outline_or_wrong_segment_count_raises(self) -> None:
        new, cand = _note("n1", title="甲"), _note("c1", title="乙")
        with self.assertRaises(ValueError):
            build_user_message_v2([_pair_v2(pair_id="p", new_note=new, candidate=cand, new_outline=None)])
        with self.assertRaises(ValueError):
            build_user_message_v2([_pair_v2(pair_id="p", new_note=new, candidate=cand, segments=[])])

    def test_normal_call_ledger_trace_and_prompt_version(self) -> None:
        content = _good_payload_text([
            {"candidate": 1, "relation": "supersede", "confidence": 0.8,
             "evidence": [{"source": "new", "quote": "把学习率改为0.01"},
                          {"source": "candidate", "quote": "学习率为0.1"}], "reason": "新值"},
            {"candidate": 2, "relation": "none", "confidence": 0.2, "evidence": [], "reason": "无关"},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch("app.relations.llm.urllib_request.urlopen",
                            return_value=_Response(_chat_response_payload(content=content))) as m:
                judgments = BJudge(prompt_version="b_v2").judge_note(self._pairs(), ctx)
            self.assertEqual(m.call_count, 1)
            self.assertEqual([j.relation for j in judgments], [Relation.SUPERSEDE, Relation.NONE])
            self.assertTrue(all(e.verified for e in judgments[0].evidence))
            self.assertEqual(judgments[0].new_note_key, "n1")
            records = ctx.ledger.records()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].prompt_version, "b_v2")
            self.assertEqual(records[0].new_note_key, "n1")
            trace = json.loads((Path(tmp) / "traces.jsonl").read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(trace["new_section_id"], "s1")
            system_text = json.loads(m.call_args.args[0].data.decode("utf-8"))["messages"][0]["content"]
            self.assertIn("新章节", system_text)

    def test_bad_json_retry(self) -> None:
        good = _good_payload_text([
            {"candidate": 1, "relation": "none", "confidence": 0.1, "evidence": [], "reason": "x"},
            {"candidate": 2, "relation": "none", "confidence": 0.1, "evidence": [], "reason": "x"},
        ])
        responses = [_Response(_chat_response_payload(content="不是json")),
                     _Response(_chat_response_payload(content=good))]
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=responses) as m:
                judgments = BJudge(prompt_version="b_v2").judge_note(self._pairs(), ctx)
            self.assertEqual(m.call_count, 2)
            self.assertTrue(all(j.status == "ok" for j in judgments))
            self.assertEqual(len(ctx.ledger.records()), 2)
            lines = (Path(tmp) / "traces.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertTrue(all(json.loads(line)["new_section_id"] == "s1" for line in lines))

    def test_quotes_only_verified_against_given_section_text_and_outlines(self) -> None:
        # Full texts live only on SectionRef.text / NoteVersion.content, never in materials.
        new = _note("n1", title="甲", content="全文里才有的句子NEWFULL")
        cand = _note("c1", title="乙", content="全文里才有的句子CANDFULL")
        pair = _pair_v2(pair_id="p", new_note=new, candidate=cand)
        content = _good_payload_text([{
            "candidate": 1, "relation": "link", "confidence": 0.5, "reason": "r",
            "evidence": [
                {"source": "new", "quote": "把学习率改为0.01"},        # new section text: ok
                {"source": "new", "quote": "总览 / 方法 / 结果"},       # new outline: ok
                {"source": "candidate", "quote": "学习率为0.1"},       # candidate section text: ok
                {"source": "candidate", "quote": "概述 / 实验方法"},    # candidate outline: ok
                {"source": "new", "quote": "全文里才有的句子NEWFULL"},  # full text only: rejected
                {"source": "candidate", "quote": "SECRET-CAND-FULL"},   # SectionRef.text only: rejected
                {"source": "candidate", "quote": "把学习率改为0.01"},   # wrong side: rejected
            ],
        }])
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch("app.relations.llm.urllib_request.urlopen",
                            return_value=_Response(_chat_response_payload(content=content))):
                judgment = BJudge(prompt_version="b_v2").judge_note([pair], ctx)[0]
        self.assertEqual([e.verified for e in judgment.evidence],
                         [True, True, True, True, False, False, False])
        self.assertIn("evidence_unverified", judgment.flags)

    def test_mixed_sections_in_one_call_raises(self) -> None:
        new = _note("n1", title="甲")
        pairs = [
            _pair_v2(pair_id="a", new_note=new, candidate=_note("c1", title="乙"), new_section_id="s1"),
            _pair_v2(pair_id="b", new_note=new, candidate=_note("c2", title="丙"), new_section_id="s2"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                BJudge(prompt_version="b_v2").judge_note(pairs, _ctx(tmp, chat_config=_chat_config()))

    def test_v1_judge_default_still_uses_b_v1(self) -> None:
        self.assertEqual(BJudge().prompt_version, "b_v1")


class RunJudgesCliV2Tests(unittest.TestCase):
    def _write(self, path: Path, pairs: list[CandidatePair]) -> None:
        path.write_text("".join(p.model_dump_json() + "\n" for p in pairs), encoding="utf-8")

    def _run(self, argv: list[str]) -> int:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval" / "relations"))
        import run_judges
        return run_judges.main(argv)

    def test_a1_v2_groups_by_section_limit_and_manifest(self) -> None:
        new = _note("n1", title="甲")
        pairs = [
            _pair_v2(pair_id="a", new_note=new, candidate=_note("c1", title="乙"), new_section_id="s1",
                     new_heading="x > 方法", cand_heading="y > 方法"),
            _pair_v2(pair_id="b", new_note=new, candidate=_note("c2", title="丙"), new_section_id="s2"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path = Path(tmp) / "pairs.jsonl"
            self._write(pairs_path, pairs)
            out = Path(tmp) / "out"
            self.assertEqual(self._run(["--system", "A1", "--pairs", str(pairs_path), "--out", str(out), "--limit", "1"]), 0)
            rows = [json.loads(l) for l in (out / "judgments.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["pair_id"] for r in rows], ["a"])
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(any(k.endswith("b_v2.md") for k in manifest["inputs"]))
            self.assertEqual(manifest["config"]["dataset_version"], "replay-v2")

    def test_mixed_versions_and_missing_section_exit_nonzero(self) -> None:
        new = _note("n1", title="甲")
        v2 = _pair_v2(pair_id="a", new_note=new, candidate=_note("c1", title="乙"))
        v1 = _pair(pair_id="b", new_note=new, candidate=_note("c2", title="丙"))
        bad = _pair_v2(pair_id="c", new_note=new, candidate=_note("c3", title="丁"), with_sections=False)
        for pairs in ([v2, v1], [bad]):
            with tempfile.TemporaryDirectory() as tmp:
                pairs_path = Path(tmp) / "pairs.jsonl"
                self._write(pairs_path, pairs)
                out = Path(tmp) / "out"
                self.assertEqual(self._run(["--system", "A1", "--pairs", str(pairs_path), "--out", str(out)]), 1)
                self.assertFalse(out.exists())

    def test_prompt_version_mismatch_exits_nonzero(self) -> None:
        new = _note("n1", title="甲")
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path = Path(tmp) / "pairs.jsonl"
            self._write(pairs_path, [_pair_v2(pair_id="a", new_note=new, candidate=_note("c1", title="乙"))])
            argv = ["--system", "A1", "--pairs", str(pairs_path), "--out", str(Path(tmp) / "o"),
                    "--prompt-version", "b_v1"]
            self.assertEqual(self._run(argv), 1)


# ---------------------------------------------------------------------------
# T18: the two hard-set dataset names. All text is invented.
# ---------------------------------------------------------------------------


class HardSetDatasetNameTests(unittest.TestCase):
    def test_hard_sets_are_section_pair_datasets_using_b_v2(self) -> None:
        from app.relations.judges.base import SECTION_PAIR_DATASET_VERSIONS, is_section_pair
        from app.relations.judges.single_call import DATASET_PROMPT_VERSION

        for version in ("revision-v1", "planted-v1"):
            self.assertIn(version, SECTION_PAIR_DATASET_VERSIONS)
            self.assertEqual(DATASET_PROMPT_VERSION[version], "b_v2")
            pair = _pair(pair_id="p", new_note=_note("n1", title="甲"), candidate=_note("c1", title="乙")).model_copy(
                update={"dataset_version": version}
            )
            self.assertTrue(is_section_pair(pair))  # by name, even without section fields
        self.assertEqual(DATASET_PROMPT_VERSION["replay-v1"], "b_v1")
        self.assertEqual(DATASET_PROMPT_VERSION["replay-v2"], "b_v2")

    def test_enforce_single_l3_groups_hard_set_pairs_by_new_section(self) -> None:
        new = _note("n1", title="甲")
        pairs = [
            _pair_v2(pair_id=pid, new_note=new, candidate=_note(f"c{pid}", title="乙"), new_section_id=sid,
                     fused_rank=rank, new_heading="x > 方法", cand_heading="y > 方法")
            .model_copy(update={"dataset_version": "planted-v1", "source": "planted"})
            for pid, sid, rank in (("a", "s1", 1), ("b", "s1", 2), ("c", "s2", 1))
        ]
        judgments = [
            PairJudgment(run_id="r", system="A1", pair_id=p.pair_id, new_note_key="n1",
                         relation=Relation.MERGE, status="ok")
            for p in pairs
        ]
        out = {j.pair_id: j.relation for j in enforce_single_l3(judgments, pairs)}
        self.assertEqual(out, {"a": Relation.MERGE, "b": Relation.LINK, "c": Relation.MERGE})


class RunJudgesCliHardSetTests(unittest.TestCase):
    """run_judges.py on revision-v1 / planted-v1."""

    _write = RunJudgesCliV2Tests._write
    _run = RunJudgesCliV2Tests._run

    def _hard_pairs(self, version: str) -> list[CandidatePair]:
        new = _note("n1", title="甲")
        source = "revision" if version == "revision-v1" else "planted"
        return [
            p.model_copy(update={"dataset_version": version, "source": source})
            for p in (
                _pair_v2(pair_id="a", new_note=new, candidate=_note("c1", title="乙"), new_section_id="s1",
                         new_heading="x > 方法", cand_heading="y > 方法"),
                _pair_v2(pair_id="b", new_note=new, candidate=_note("c2", title="丙"), new_section_id="s1"),
                _pair_v2(pair_id="c", new_note=new, candidate=_note("c3", title="丁"), new_section_id="s2"),
            )
        ]

    def test_default_out_is_runs_dir_next_to_the_pairs_file(self) -> None:
        for version in ("revision-v1", "planted-v1"):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                "os.environ", {"KS_REPLAY_DIR": str(Path(tmp) / "replay-root")}
            ):
                data_dir = Path(tmp) / "hard"
                data_dir.mkdir()
                pairs_path = data_dir / "pairs.jsonl"
                self._write(pairs_path, self._hard_pairs(version))
                self.assertEqual(self._run(["--system", "A1", "--pairs", str(pairs_path), "--limit", "1"]), 0)

                run_dirs = list((data_dir / "runs").iterdir())
                self.assertEqual(len(run_dirs), 1)
                self.assertTrue(run_dirs[0].name.startswith("A1-"))
                rows = [json.loads(l) for l in (run_dirs[0] / "judgments.jsonl").read_text(encoding="utf-8").splitlines()]
                # --limit 1 = the first new section (s1: a, b), not the first note.
                self.assertEqual([r["pair_id"] for r in rows], ["a", "b"])
                self.assertEqual([r["relation"] for r in rows], ["merge", "none"])
                manifest = json.loads((run_dirs[0] / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["config"]["dataset_version"], version)
                self.assertTrue(any(k.endswith("b_v2.md") for k in manifest["inputs"]))
                self.assertFalse((Path(tmp) / "replay-root").exists())

    def test_replay_v2_default_out_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            "os.environ", {"KS_REPLAY_DIR": str(Path(tmp) / "replay-root")}
        ):
            data_dir = Path(tmp) / "elsewhere"
            data_dir.mkdir()
            pairs_path = data_dir / "pairs.jsonl"
            new = _note("n1", title="甲")
            self._write(pairs_path, [_pair_v2(pair_id="a", new_note=new, candidate=_note("c1", title="乙"))])
            self.assertEqual(self._run(["--system", "A2", "--pairs", str(pairs_path)]), 0)
            run_dirs = list((Path(tmp) / "replay-root" / "v2" / "runs").iterdir())
            self.assertEqual(len(run_dirs), 1)
            self.assertTrue((run_dirs[0] / "judgments.jsonl").exists())
            self.assertFalse((data_dir / "runs").exists())

    def test_hard_set_pair_without_sections_exits_nonzero(self) -> None:
        bad = _pair_v2(pair_id="a", new_note=_note("n1", title="甲"), candidate=_note("c1", title="乙"),
                       with_sections=False).model_copy(
            update={"dataset_version": "revision-v1"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path = Path(tmp) / "pairs.jsonl"
            self._write(pairs_path, [bad])
            self.assertEqual(self._run(["--system", "A1", "--pairs", str(pairs_path)]), 1)
            self.assertFalse((Path(tmp) / "runs").exists())



# ---------------------------------------------------------------------------
# E2: concurrent trace appends; the per-note budget (RunContext.give_up_at).
# ---------------------------------------------------------------------------


class _BlockResponse(_Response):
    """``_Response`` that can also be read block by block (``read1``), as ``chat()`` does under a deadline."""

    def read1(self, _size: int = -1) -> bytes:
        payload, self._payload = self._payload, b""
        return payload


class TraceConcurrentAppendTests(unittest.TestCase):
    def test_twenty_threads_of_fifty_long_traces_read_back_as_one_thousand_whole_lines(self) -> None:
        threads_n, lines_n = 20, 50
        long_text = "长" * 20000  # far longer than one buffered write
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            start = threading.Barrier(threads_n)

            def append_traces(thread_index: int) -> None:
                start.wait()
                for line_index in range(lines_n):
                    usage = UsageRecord(
                        call_id=f"t{thread_index}-l{line_index}", run_id="r1", system="B", kind="chat",
                        new_note_key="n1", provider="p", model="m", prompt_version="b_v2", input_tokens=0,
                        cached_input_tokens=0, output_tokens=0, latency_ms=0, status="ok",
                        started_at=datetime.now(timezone.utc),
                    )
                    single_call._append_trace(
                        ctx,
                        new_note_key="n1",
                        attempt=1,
                        messages=[{"role": "user", "content": long_text}],
                        result=ChatResult(text=long_text, usage=usage, flags=[]),
                        parsed=None,
                    )

            threads = [threading.Thread(target=append_traces, args=(index,)) for index in range(threads_n)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            lines = (Path(tmp) / "traces.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), threads_n * lines_n)
        traces = [json.loads(line) for line in lines]
        self.assertTrue(all(trace["raw_response"] == long_text for trace in traces))
        self.assertEqual(
            sorted(trace["call_id"] for trace in traces),
            sorted(f"t{t}-l{n}" for t in range(threads_n) for n in range(lines_n)),
        )


class BJudgeBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        new_note = _note("n1", title="新笔记")
        self.pairs = [_pair(pair_id="p1", new_note=new_note, candidate=_note("c1", title="候选一"))]

    def test_give_up_at_is_passed_to_every_chat_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = RunContext(
                run_id="r1", ledger=Ledger(Path(tmp) / "ledger.jsonl"), chat_config=_chat_config(),
                out_dir=Path(tmp), give_up_at=time.monotonic() + 1000,
            )
            bad = single_call.ChatResult(text="不是 JSON", usage=_usage("c1"), flags=[])
            with mock.patch.object(single_call, "chat", return_value=bad) as mock_chat:
                BJudge().judge_note(self.pairs, ctx)
        self.assertEqual([call.kwargs["give_up_at"] for call in mock_chat.call_args_list], [ctx.give_up_at] * 2)

    def test_no_second_ask_once_give_up_at_has_passed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = time.monotonic()
            # chat() itself sees a far-off budget; the judge's own clock says it has passed by the second ask.
            ctx = RunContext(
                run_id="r1", ledger=Ledger(Path(tmp) / "ledger.jsonl"), chat_config=_chat_config(),
                out_dir=Path(tmp), give_up_at=now + 1000,
            )
            fake_time = mock.Mock(monotonic=mock.Mock(return_value=now + 2000))
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[_BlockResponse(_chat_response_payload(content="坏内容，不是json"))],
                ) as mock_urlopen,
                mock.patch.object(single_call, "time", fake_time),
            ):
                judgments = BJudge().judge_note(self.pairs, ctx)
            records = ctx.ledger.records()
            traces = (Path(tmp) / "traces.jsonl").read_text(encoding="utf-8").splitlines()

        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual([j.status for j in judgments], ["failed"])
        self.assertEqual(judgments[0].call_ids, [records[0].call_id])
        self.assertEqual([r.status for r in records], ["ok"])
        self.assertEqual(len(traces), 1)

    def test_budget_already_spent_records_budget_exhausted_and_fails_the_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = RunContext(
                run_id="r1", ledger=Ledger(Path(tmp) / "ledger.jsonl"), chat_config=_chat_config(),
                out_dir=Path(tmp), give_up_at=time.monotonic() - 1,
            )
            with mock.patch("app.relations.llm.urllib_request.urlopen") as mock_urlopen:
                judgments = BJudge().judge_note(self.pairs, ctx)
            records = ctx.ledger.records()
        mock_urlopen.assert_not_called()
        self.assertEqual([(r.status, r.error) for r in records], [("failed", "budget_exhausted")])
        self.assertEqual([j.status for j in judgments], ["failed"])
        self.assertEqual(judgments[0].call_ids, [records[0].call_id])


def _usage(call_id: str) -> UsageRecord:
    return UsageRecord(
        call_id=call_id, run_id="r1", system="B", kind="chat", new_note_key="n1", provider="p", model="m",
        prompt_version="b_v1", input_tokens=0, cached_input_tokens=0, output_tokens=0, latency_ms=0,
        status="ok", started_at=datetime.now(timezone.utc),
    )


if __name__ == "__main__":
    unittest.main()
