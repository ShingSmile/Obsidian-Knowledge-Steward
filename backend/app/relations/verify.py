"""T23: verification after B+ -- system C (an agent with read-only actions)
and its control C0 (one model call over both notes' full text).

Both start from one B+ run's judgments. A pair is *escalated* when B+ judged
it merge or supersede, or gave a confidence below ``min_confidence``
(failed and missing judgments are not escalated); every other pair keeps
B+'s judgment unchanged. C and C0 use the same rule, so they look at the same
pairs (task card §1).

C (§3, §4): the generic loop (``app.relations.agent_loop``) with the four
actions of ``app.relations.verify_tools``, bound to the pair's snapshot
commit. The task message is what B+ saw for this one pair, plus B+'s
judgment; the system message is ``verify_v1.md`` plus the same rendered
guide B+ carried. A ``finish`` result is the final relation; no result
(step budget used up, the model service failing, a result rejected twice,
or the snapshot commit missing from the repository) turns a merge/supersede
into ``link`` and keeps any other B+ judgment, flagged ``verify_incomplete``
either way.

C0 (§5): ``c0_v1.md`` plus the guide; the user message carries both notes'
full text (each cut at ``NOTE_CHARS``), where the two sections are, and B+'s
judgment. A reply that is not a valid result is retried once; still invalid
counts as no result, handled as for C.

Every evidence quote must be a verbatim substring of what the model was
shown (the pair's materials; for C also any action's output; for C0 the two
full texts), otherwise the judgment is flagged ``evidence_unverified`` (as
B does). After all pairs are handled, ``enforce_single_l3`` runs once more.

E3b1, for the live analysis (all off by default; the eval scripts never turn
them on, so their requests, judgments and trajectories are unchanged):
``Verifier(vault=LiveVault(...))`` builds C's actions on the vault as it is
on disk now instead of the pair's snapshot commit; ``pair_deadline_s`` gives
each pair a wall-clock limit from the moment its checking starts (the
earlier of that and ``ctx.give_up_at`` goes to the loop as ``give_up_at``;
out of time without a result is "no result" as above); ``guarded=True``
turns on the loop's guards (``run_agent(guarded=True)``) and one check of
its own: when B+ said merge or supersede and C's delivered result says
neither, the retreat stands only with real grounds
(:func:`retreat_has_grounds`) -- otherwise B+'s judgment is kept, flagged
``retreat_unsupported``, and the trajectory records ``"guard"``.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import functools
import json
from pathlib import Path
import time
from typing import Any, Literal

from app.relations.agent_loop import AgentResult, run_agent
from app.relations.contracts import L3, CandidatePair, Evidence, PairJudgment, Relation
from app.relations.guide.schema import render_guide, validate_guide
from app.relations.judges.base import RunContext, enforce_single_l3
from app.relations.judges.single_call import (
    RECALL_REASON_FORMATS,
    RecallReasonFormat,
    _format_candidate_section_block,
    _format_new_section_block,
    _format_recall_reason,
    _require_v2_materials,
    _strip_code_fence,
    recall_reason_format,
)
from app.relations.llm import chat
from app.relations.verify_tools import LiveVault, SnapshotMissing, VaultSnapshot, VaultView, build_tools

PROMPT_DIR = Path(__file__).resolve().parent / "judges" / "prompts"
PROMPT_VERSIONS: dict[str, str] = {"C": "verify_v1", "C0": "c0_v1"}
PROMPT_PATHS: dict[str, Path] = {system: PROMPT_DIR / f"{version}.md" for system, version in PROMPT_VERSIONS.items()}
DEFAULT_MIN_CONFIDENCE = 0.5  # "模型自己说把握不到一半" (task card §1; not tuned)
DEFAULT_MAX_STEPS = 6
DEFAULT_MAX_OBSERVATION_CHARS = 4000
NOTE_CHARS = 12000  # C0: each note's full text is cut here (task card §5)
C0_MAX_ATTEMPTS = 2  # one call, plus "回复不合格时重试一次"
INCOMPLETE_FLAG = "verify_incomplete"
UNVERIFIED_FLAG = "evidence_unverified"
RETREAT_UNSUPPORTED_FLAG = "retreat_unsupported"  # E3b1: guarded C kept B+'s merge/supersede
ACTION_LOCATION = "动作:"  # how an evidence location naming an action's output starts
_RELATIONS = tuple(relation.value for relation in Relation)

System = Literal["C", "C0"]


# ---------------------------------------------------------------------------
# Which pairs are escalated
# ---------------------------------------------------------------------------


def should_escalate(judgment: PairJudgment | None, min_confidence: float = DEFAULT_MIN_CONFIDENCE) -> bool:
    """B+ judged merge/supersede, or said its confidence is below ``min_confidence``.

    A failed judgment, a judgment the model left out (``missing_in_output``)
    and a pair B+ has no judgment for are never escalated. A confidence
    the model did not give is not "below" anything.
    """
    if judgment is None or judgment.status != "ok" or "missing_in_output" in judgment.flags:
        return False
    if judgment.relation in L3:
        return True
    return judgment.confidence is not None and judgment.confidence < min_confidence


# ---------------------------------------------------------------------------
# The verdict format (C's finish args, C0's reply)
# ---------------------------------------------------------------------------


def parse_verdict(args: Any) -> dict[str, Any]:
    """The checked verdict, or ``ValueError`` saying what is wrong (fed back to the model)."""
    if not isinstance(args, dict):
        raise ValueError("结果必须是一个 JSON 对象")
    relation = args.get("relation")
    if relation not in _RELATIONS:
        raise ValueError("relation 只能是 merge / supersede / link / none 之一")
    confidence = args.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise ValueError("confidence 必须是 0 到 1 之间的数")
    changed = args.get("changed")
    if changed is not None and not isinstance(changed, bool):
        raise ValueError("changed 必须是 true 或 false")
    evidence = args.get("evidence", [])
    if not isinstance(evidence, list) or not all(
        isinstance(item, dict) and isinstance(item.get("source"), str) and isinstance(item.get("quote"), str)
        for item in evidence
    ):
        raise ValueError('evidence 必须是数组，每项是 {"source": "…", "quote": "…"}')
    reason = args.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason 必须是一句话")
    return {
        "relation": relation,
        "confidence": float(confidence),
        "changed": changed,
        "evidence": [{"source": item["source"], "quote": item["quote"]} for item in evidence],
        "reason": reason.strip(),
    }


def check_evidence(
    evidence: Sequence[Mapping[str, str]], shown: Sequence[tuple[str, str]]
) -> tuple[list[Evidence], bool]:
    """``(evidence, any unverified)``: each quote checked against the ``(label, text)`` the model saw."""
    items: list[Evidence] = []
    any_unverified = False
    for item in evidence:
        quote = item["quote"]
        location = next((label for label, text in shown if quote and quote in text), None)
        if location is None:
            any_unverified = True
        items.append(Evidence(source=item["source"], quote=quote, location=location or "", verified=location is not None))
    return items, any_unverified


def materials_shown(pair: CandidatePair) -> list[tuple[str, str]]:
    """The texts of B+'s user message for this pair (what C's task message repeats)."""
    materials = pair.materials
    return [
        ("材料:新章节正文", materials.new_note_text),
        ("材料:新笔记目录", materials.new_outline or ""),
        ("材料:候选章节正文", materials.candidate_segments[0].text if materials.candidate_segments else ""),
        ("材料:候选笔记目录", materials.candidate_summary),
    ]


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


# ---------------------------------------------------------------------------
# A retreat from merge / supersede needs real grounds (E3b1)
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def history_points_earlier(output: Mapping[str, Any]) -> bool:
    """One ``section_history`` result says the new section is more like an
    earlier version of the old section than like its current one: some
    earlier version's ``new_section_overlap`` is strictly greater than the
    current version's (the new section is an old copy). An error result,
    or one without numbers, says nothing."""
    if not isinstance(output, Mapping):
        return False
    current = output.get("current")
    now = current.get("new_section_overlap") if isinstance(current, Mapping) else None
    earlier = output.get("earlier_versions")
    if not _is_number(now) or not isinstance(earlier, list):
        return False
    return any(
        isinstance(version, Mapping)
        and _is_number(version.get("new_section_overlap"))
        and version["new_section_overlap"] > now
        for version in earlier
    )


def _field(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, Mapping) else getattr(item, name, None)


def retreat_has_grounds(history_outputs: Iterable[Mapping[str, Any]], evidence: Iterable[Any]) -> bool:
    """A retreat from merge / supersede has real grounds when either

    - one of the ``section_history`` results that were really produced for
      this pair passes :func:`history_points_earlier`, or
    - one evidence item is verified with a location in an action's output
      (``"动作:…"``; each item an :class:`Evidence` or its dict). Materials
      come before action outputs in the evidence check, so this means the
      quote is in a real action result and not in what B+ already saw.

    Pure; the replay script (``eval/relations/verify_guard_replay.py``) uses
    the same function on recorded trajectories.
    """
    if any(history_points_earlier(output) for output in history_outputs):
        return True
    return any(
        _field(item, "verified") is True and str(_field(item, "location") or "").startswith(ACTION_LOCATION)
        for item in evidence
    )


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def system_prompt(system: System, guide: dict[str, Any], prompt_path: Path | None = None) -> str:
    """The prompt file plus the guide, rendered exactly as B+ appends it."""
    text = (prompt_path or PROMPT_PATHS[system]).read_text(encoding="utf-8")
    return text.rstrip("\n") + "\n\n" + render_guide(guide)


def _initial_block(initial: PairJudgment, min_confidence: float) -> str:
    why = (
        "初判是合并或取代"
        if initial.relation in L3
        else f"初判的把握低于 {min_confidence:g}"
    )
    confidence = "（没给）" if initial.confidence is None else f"{initial.confidence:g}"
    rules = "、".join(initial.rule_refs or []) or "（无）"
    return "\n".join([
        "# 初判",
        f"- 关系：{initial.relation.value}",
        f"- 把握：{confidence}",
        f"- 理由：{initial.reason or '（没给）'}",
        f"- 引用的规则：{rules}",
        f"- 送来核实的原因：{why}",
    ])


def c_task_message(
    pair: CandidatePair,
    initial: PairJudgment,
    *,
    max_steps: int,
    min_confidence: float,
    recall_reason: RecallReasonFormat = _format_recall_reason,
) -> str:
    """``recall_reason``: how the upstream B+ run wrote the candidate's recall
    reason (E3a; default the bplus_v1 form), so the material is what it saw."""
    _require_v2_materials(pair)
    return "\n\n".join([
        "下面是要核实的一对章节，材料和初判看到的相同。",
        _format_new_section_block(pair),
        "# 候选章节（共 1 个）",
        _format_candidate_section_block(1, pair, recall_reason),
        _initial_block(initial, min_confidence),
        "新笔记不在库里，动作看不到它；它的正文就是上面给的。"
        f"候选笔记的路径是 {pair.candidate.path}。"
        f"你最多可以走 {max_steps} 步（每回复一次算一步）。请开始。",
    ])


def _cut_note(content: str) -> tuple[str, str]:
    if len(content) <= NOTE_CHARS:
        return content, ""
    return content[:NOTE_CHARS], f"（已截断：全文共 {len(content)} 字，这里只有前 {NOTE_CHARS} 字）"


def c0_shown_texts(pair: CandidatePair) -> tuple[str, str]:
    return _cut_note(pair.new_note.content)[0], _cut_note(pair.candidate.content)[0]


def c0_user_message(pair: CandidatePair, initial: PairJudgment, *, min_confidence: float) -> str:
    _require_v2_materials(pair)
    blocks = []
    for label, section_label, note, section in (
        ("新笔记", "新章节", pair.new_note, pair.new_section),
        ("候选笔记", "候选章节", pair.candidate, pair.candidate_section),
    ):
        text, cut = _cut_note(note.content)
        blocks.append("\n".join([
            f"# {label}（全文）",
            f"- 标题：{note.title}",
            f"- 路径：{note.path}",
            f"- 文件夹：{note.folder}",
            f"- 入库时间：{note.first_add_time.isoformat()}",
            f"- 标签：{'、'.join(note.tags) or '（无）'}",
            f"- {section_label}的位置：{(section.heading_path if section else '') or '（无标题路径）'}",
            f"- 全文{cut}：",
            text,
        ]))
    blocks.append(_initial_block(initial, min_confidence))
    blocks.append("请只根据这两篇全文重新判断新章节和候选章节的关系，按 system 段的格式只输出一个 json 对象。")
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# One pair
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    judgment: PairJudgment
    trajectory: dict[str, Any]
    delivered: bool  # the verifier handed in an accepted result
    snapshot_missing: bool = False


def carry_over(initial: PairJudgment, run_id: str, system: System) -> PairJudgment:
    """B+'s judgment, unchanged, under this run (not escalated)."""
    return initial.model_copy(update={"run_id": run_id, "system": system, "escalated": False})


def _delivered_judgment(
    pair: CandidatePair, initial: PairJudgment, verdict: dict[str, Any], shown: Sequence[tuple[str, str]],
    *, ctx: RunContext, system: System, call_ids: list[str],
) -> PairJudgment:
    evidence, any_unverified = check_evidence(verdict["evidence"], shown)
    return PairJudgment(
        run_id=ctx.run_id,
        system=system,
        pair_id=pair.pair_id,
        new_note_key=pair.new_note.note_key,
        relation=Relation(verdict["relation"]),
        confidence=verdict["confidence"],
        evidence=evidence,
        call_ids=[*initial.call_ids, *call_ids],
        status="ok",
        flags=[UNVERIFIED_FLAG] if any_unverified else [],
        reason=verdict["reason"],
        rule_refs=initial.rule_refs,
        escalated=True,
    )


def _incomplete_judgment(initial: PairJudgment, *, ctx: RunContext, system: System, call_ids: list[str]) -> PairJudgment:
    update: dict[str, Any] = {
        "run_id": ctx.run_id,
        "system": system,
        "escalated": True,
        "call_ids": [*initial.call_ids, *call_ids],
        "flags": [*initial.flags, INCOMPLETE_FLAG],
    }
    if initial.relation in L3:
        update["relation"] = Relation.LINK
    return initial.model_copy(update=update)


def _retreat_refused_judgment(
    initial: PairJudgment, *, ctx: RunContext, system: System, call_ids: list[str]
) -> PairJudgment:
    """B+'s judgment kept as it was (relation, confidence, reason, evidence, rules), flagged."""
    return initial.model_copy(update={
        "run_id": ctx.run_id,
        "system": system,
        "escalated": True,
        "call_ids": [*initial.call_ids, *call_ids],
        "flags": [*initial.flags, RETREAT_UNSUPPORTED_FLAG],
    })


def _trajectory_head(pair: CandidatePair, initial: PairJudgment, ctx: RunContext, system: System) -> dict[str, Any]:
    return {
        "run_id": ctx.run_id,
        "system": system,
        "pair_id": pair.pair_id,
        "new_note_key": pair.new_note.note_key,
        "new_section_id": pair.new_section.section_id if pair.new_section else None,
        "snapshot_commit": pair.snapshot_commit,
        "new_path": pair.new_note.path,
        "new_heading_path": pair.new_section.heading_path if pair.new_section else None,
        "candidate_path": pair.candidate.path,
        "candidate_heading_path": pair.candidate_section.heading_path if pair.candidate_section else None,
        "initial": {
            "relation": initial.relation.value,
            "confidence": initial.confidence,
            "reason": initial.reason,
            "rule_refs": initial.rule_refs,
        },
    }


def _recording(
    tools: Mapping[str, Callable[..., Any]],
    seen: list[tuple[str, str]],
    outputs: list[tuple[str, Any]] | None = None,
) -> dict[str, Callable[..., Any]]:
    """Same actions (same signatures), each output's text also kept in ``seen`` for the evidence check
    and, when ``outputs`` is given, each ``(action name, output)`` appended to it as produced."""

    count = [0]

    def wrap(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)  # keeps fn's signature, which the loop checks the model's args against
        def call(**kwargs: Any) -> Any:
            output = fn(**kwargs)
            count[0] += 1
            label = f"{ACTION_LOCATION}{name}（第 {count[0]} 个动作）"
            seen.append((label, json.dumps(output, ensure_ascii=False)))
            seen.extend((label, text) for text in _strings(output))
            if outputs is not None:
                outputs.append((name, output))
            return output

        return call

    return {name: wrap(name, fn) for name, fn in tools.items()}


class Verifier:
    """System C or C0 over escalated pairs, with one prompt and one guide.

    ``upstream_prompt_version`` (E3a): the prompt version of the B+ run the
    pairs come from; C's task message writes the candidate's recall reason
    the way that run did (``RECALL_REASON_FORMATS``). ``None`` (default) is
    the bplus_v1 form, as before. C0's message carries no recall reason.

    E3b1 (C only; all off by default, see the module docstring): ``vault``
    -- C's actions read this view (the vault on disk now) and never look at
    ``pair.snapshot_commit``; ``repo`` or ``vault`` must be given for C.
    ``guarded`` -- the loop's guards plus the retreat check.
    ``pair_deadline_s`` -- wall-clock seconds per pair, from the start of
    its checking.

    ``hide_new_note`` (M4a, C on the snapshot view only; default off): the
    pair's new note is left out of the snapshot C's actions read, for pairs
    whose snapshot already holds the new note (the teacher's training data),
    so the task message's "新笔记不在库里" stays true there.
    """

    def __init__(
        self,
        system: System,
        guide: dict[str, Any],
        *,
        repo: Path | str | None = None,
        exclude_dirs: Sequence[str] = (),
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_observation_chars: int = DEFAULT_MAX_OBSERVATION_CHARS,
        prompt_path: Path | None = None,
        upstream_prompt_version: str | None = None,
        vault: LiveVault | None = None,
        guarded: bool = False,
        pair_deadline_s: float | None = None,
        hide_new_note: bool = False,
    ) -> None:
        if system not in PROMPT_VERSIONS:
            raise ValueError(f"未知的方案名：{system}")
        if hide_new_note and (system != "C" or vault is not None):
            raise ValueError("hide_new_note 只用于方案 C 读快照的时候")
        if system == "C" and repo is None and vault is None:
            raise ValueError("方案 C 需要库的 git 仓库（repo）或库的现状视图（vault）")
        if system != "C" and (vault is not None or guarded or pair_deadline_s is not None):
            raise ValueError("vault、guarded、pair_deadline_s 只用于方案 C")
        if pair_deadline_s is not None and not pair_deadline_s > 0:
            raise ValueError("pair_deadline_s 必须是正数（秒）")
        if upstream_prompt_version is not None and upstream_prompt_version not in RECALL_REASON_FORMATS:
            raise ValueError(f"不认识的上游提示词版本：{upstream_prompt_version}")
        validate_guide(guide)
        self.system: System = system
        self.upstream_prompt_version = upstream_prompt_version
        self.recall_reason: RecallReasonFormat = recall_reason_format(upstream_prompt_version)
        self.prompt_version = PROMPT_VERSIONS[system]
        self.system_prompt = system_prompt(system, guide, prompt_path)
        self.repo = Path(repo) if repo is not None else None
        self.exclude_dirs = tuple(exclude_dirs)
        self.min_confidence = min_confidence
        self.max_steps = max_steps
        self.max_observation_chars = max_observation_chars
        self.vault = vault
        self.guarded = guarded
        self.pair_deadline_s = pair_deadline_s
        self.hide_new_note = hide_new_note
        self._snapshots: dict[tuple[str, tuple[str, ...]], VaultSnapshot] = {}

    def check(self, pair: CandidatePair, initial: PairJudgment, ctx: RunContext) -> Outcome:
        if self.system == "C":
            return self._check_c(pair, initial, ctx)
        return self._check_c0(pair, initial, ctx)

    # -- C -----------------------------------------------------------------

    def _snapshot(self, commit: str, hidden: tuple[str, ...] = ()) -> VaultSnapshot:
        key = (commit, hidden)
        if key not in self._snapshots:
            assert self.repo is not None
            self._snapshots[key] = VaultSnapshot(self.repo, commit, self.exclude_dirs, hidden_paths=hidden)
        return self._snapshots[key]

    def _give_up_at(self, started: float, ctx: RunContext) -> float | None:
        """The earlier of this pair's own deadline (``pair_deadline_s`` after ``started``) and ``ctx.give_up_at``."""
        ends = [
            end
            for end in (None if self.pair_deadline_s is None else started + self.pair_deadline_s, ctx.give_up_at)
            if end is not None
        ]
        return min(ends) if ends else None

    def _check_c(self, pair: CandidatePair, initial: PairJudgment, ctx: RunContext) -> Outcome:
        started = time.monotonic()
        trajectory = _trajectory_head(pair, initial, ctx, "C")
        view: VaultView
        if self.vault is not None:
            view = self.vault
        else:
            try:
                view = self._snapshot(pair.snapshot_commit, (pair.new_note.path,) if self.hide_new_note else ())
            except SnapshotMissing as exc:
                trajectory.update(stop_reason="snapshot_missing", error=str(exc), steps=[], result=None, call_ids=[], calls=0)
                judgment = _incomplete_judgment(initial, ctx=ctx, system="C", call_ids=[])
                return Outcome(judgment, trajectory, delivered=False, snapshot_missing=True)

        shown = materials_shown(pair)
        outputs: list[tuple[str, Any]] = []
        new_text = pair.new_section.text if pair.new_section is not None else pair.materials.new_note_text
        tools = _recording(build_tools(view, new_text), shown, outputs)
        agent: AgentResult = run_agent(
            system_prompt=self.system_prompt,
            task=c_task_message(
                pair, initial, max_steps=self.max_steps, min_confidence=self.min_confidence,
                recall_reason=self.recall_reason,
            ),
            tools=tools,
            ctx=ctx,
            system="C",
            prompt_version=self.prompt_version,
            max_steps=self.max_steps,
            max_observation_chars=self.max_observation_chars,
            new_note_key=pair.new_note.note_key,
            check_result=parse_verdict,
            # The trajectory keeps each observation as the model saw it (the replayable case).
            digest_chars=self.max_observation_chars,
            guarded=self.guarded,
            give_up_at=self._give_up_at(started, ctx),
        )
        trajectory.update(
            stop_reason=agent.stop_reason,
            error=agent.error,
            steps=[step.to_dict() for step in agent.steps],
            result=agent.result,
            call_ids=list(agent.call_ids),
            calls=len(agent.call_ids),
        )
        if agent.stop_reason == "finished" and agent.result is not None:
            verdict = parse_verdict(agent.result)
            judgment = _delivered_judgment(pair, initial, verdict, shown, ctx=ctx, system="C", call_ids=agent.call_ids)
            if self.guarded and initial.relation in L3 and judgment.relation not in L3:
                history = [output for name, output in outputs if name == "section_history"]
                if not retreat_has_grounds(history, judgment.evidence):
                    trajectory["guard"] = RETREAT_UNSUPPORTED_FLAG  # the model's result stays in "result"
                    judgment = _retreat_refused_judgment(initial, ctx=ctx, system="C", call_ids=agent.call_ids)
            return Outcome(judgment, trajectory, delivered=True)
        return Outcome(_incomplete_judgment(initial, ctx=ctx, system="C", call_ids=agent.call_ids), trajectory, False)

    # -- C0 ----------------------------------------------------------------

    def _check_c0(self, pair: CandidatePair, initial: PairJudgment, ctx: RunContext) -> Outcome:
        assert ctx.chat_config is not None, "C0 needs ctx.chat_config"
        trajectory = _trajectory_head(pair, initial, ctx, "C0")
        messages: list[dict[str, object]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": c0_user_message(pair, initial, min_confidence=self.min_confidence)},
        ]
        new_text, candidate_text = c0_shown_texts(pair)
        shown = [("新笔记全文", new_text), ("候选笔记全文", candidate_text)]
        call_ids: list[str] = []
        attempts: list[dict[str, Any]] = []
        verdict: dict[str, Any] | None = None
        for _ in range(C0_MAX_ATTEMPTS):
            result = chat(
                messages,
                config=ctx.chat_config,
                ledger=ctx.ledger,
                run_id=ctx.run_id,
                system="C0",
                new_note_key=pair.new_note.note_key,
                prompt_version=self.prompt_version,
            )
            call_ids.append(result.usage.call_id)
            problem: str | None = None
            try:
                if result.usage.status != "ok":
                    raise ValueError(result.usage.error or "模型调用失败")
                if "truncated" in result.flags:
                    raise ValueError("回复被截断")
                verdict = parse_verdict(json.loads(_strip_code_fence(result.text or "")))
            except (ValueError, TypeError) as exc:  # json.JSONDecodeError is a ValueError
                problem = str(exc)
                verdict = None
            attempts.append({"call_id": result.usage.call_id, "status": result.usage.status,
                             "reply": result.text, "problem": problem})
            if verdict is not None:
                break
        trajectory.update(
            stop_reason="finished" if verdict is not None else "invalid_result",
            error=None if verdict is not None else attempts[-1]["problem"],
            attempts=attempts,
            result=verdict,
            call_ids=call_ids,
            calls=len(call_ids),
        )
        if verdict is not None:
            judgment = _delivered_judgment(pair, initial, verdict, shown, ctx=ctx, system="C0", call_ids=call_ids)
            return Outcome(judgment, trajectory, delivered=True)
        return Outcome(_incomplete_judgment(initial, ctx=ctx, system="C0", call_ids=call_ids), trajectory, False)


# ---------------------------------------------------------------------------
# A whole batch
# ---------------------------------------------------------------------------


@dataclass
class VerifyRun:
    judgments: list[PairJudgment]  # one per pair that B+ has a judgment for, in pair order
    trajectories: list[dict[str, Any]]  # one per escalated pair
    counts: dict[str, int] = field(default_factory=dict)


def model_unavailable_error(trajectory: Mapping[str, Any]) -> str | None:
    """The error text when this pair got no result because the model service failed, else ``None``.

    C: the loop stopped on a failed call. C0: its last attempt was a failed call.
    """
    if trajectory.get("stop_reason") == "error":
        return str(trajectory.get("error") or "model call failed")
    attempts = trajectory.get("attempts") or []
    if trajectory.get("result") is None and attempts and attempts[-1].get("status") != "ok":
        return str(attempts[-1].get("problem") or "model call failed")
    return None


def unit_key(pair: CandidatePair) -> tuple[str, str]:
    return (pair.new_note.note_key, pair.new_section.section_id if pair.new_section else "")


def verify_run(
    pairs: Sequence[CandidatePair],
    upstream: Mapping[str, PairJudgment],
    verifier: Verifier,
    ctx: RunContext,
) -> VerifyRun:
    """Escalate, verify (or carry over), then ``enforce_single_l3`` once over the batch."""
    judgments: list[PairJudgment] = []
    trajectories: list[dict[str, Any]] = []
    counts = {
        "total_pairs": len(pairs),
        "total_new_sections": len({unit_key(pair) for pair in pairs}),
        "upstream_missing": 0,
        "escalated_pairs": 0,
        "escalated_new_sections": 0,
        "escalated_l3": 0,
        "escalated_low_confidence": 0,
        "delivered": 0,
        "changed": 0,
        "incomplete": 0,
        "incomplete_l3_to_link": 0,
        "snapshot_missing": 0,
        "model_unavailable": 0,
        "evidence_unverified": 0,
    }
    escalated_units: set[tuple[str, str]] = set()
    delivered: set[str] = set()
    for pair in pairs:
        initial = upstream.get(pair.pair_id)
        if initial is None:
            counts["upstream_missing"] += 1
            continue
        if not should_escalate(initial, verifier.min_confidence):
            judgments.append(carry_over(initial, ctx.run_id, verifier.system))
            continue
        counts["escalated_pairs"] += 1
        counts["escalated_l3" if initial.relation in L3 else "escalated_low_confidence"] += 1
        escalated_units.add(unit_key(pair))
        outcome = verifier.check(pair, initial, ctx)
        judgments.append(outcome.judgment)
        trajectories.append(outcome.trajectory)
        if outcome.delivered:
            delivered.add(pair.pair_id)
        else:
            counts["incomplete"] += 1
            counts["incomplete_l3_to_link"] += initial.relation in L3
            counts["snapshot_missing"] += outcome.snapshot_missing
            counts["model_unavailable"] += model_unavailable_error(outcome.trajectory) is not None

    judgments = enforce_single_l3(judgments, list(pairs))
    final_by_pair = {judgment.pair_id: judgment for judgment in judgments}
    for trajectory in trajectories:
        final = final_by_pair[trajectory["pair_id"]]
        changed = trajectory["pair_id"] in delivered and final.relation.value != trajectory["initial"]["relation"]
        trajectory["final"] = {
            "relation": final.relation.value,
            "confidence": final.confidence,
            "changed": changed,
            "flags": list(final.flags),
            "evidence": [item.model_dump() for item in final.evidence],
            "reason": final.reason,
        }
        counts["changed"] += changed
    counts["escalated_new_sections"] = len(escalated_units)
    counts["delivered"] = len(delivered)
    counts["evidence_unverified"] = sum(
        1 for judgment in judgments if judgment.pair_id in delivered and UNVERIFIED_FLAG in judgment.flags
    )
    return VerifyRun(judgments, trajectories, counts)


__all__ = [
    "C0_MAX_ATTEMPTS",
    "DEFAULT_MAX_OBSERVATION_CHARS",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_MIN_CONFIDENCE",
    "INCOMPLETE_FLAG",
    "NOTE_CHARS",
    "PROMPT_PATHS",
    "PROMPT_VERSIONS",
    "RETREAT_UNSUPPORTED_FLAG",
    "UNVERIFIED_FLAG",
    "Outcome",
    "Verifier",
    "VerifyRun",
    "c0_user_message",
    "c_task_message",
    "carry_over",
    "check_evidence",
    "history_points_earlier",
    "materials_shown",
    "parse_verdict",
    "retreat_has_grounds",
    "should_escalate",
    "system_prompt",
    "unit_key",
    "verify_run",
]
