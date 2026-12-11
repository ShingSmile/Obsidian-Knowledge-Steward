"""A small, generic action loop for the relation module's agents (T21b).

Protocol: the system prompt (the caller's) lists the read-only actions and
their arguments. At every step the model replies with one JSON object

    {"thought": "一句话", "action": "<action name> | finish", "args": {...}}

and the program runs the named action and sends its result back as the next
user message, until the model sends ``finish`` (whose ``args`` are the
result) or the step budget is used up. A reply that goes on after its
first JSON object is not wrong: the first object is run, the rest is dropped
(the step records ``trailing_ignored``) and the history keeps only that
object. One step = one model call: a reply
that has to be corrected (not a JSON object, unknown action, wrong
arguments, a result the caller's check rejects) costs a step like any other.

Every model call goes through :func:`app.relations.llm.chat` and therefore
into ``ctx.ledger`` (one row per HTTP attempt), billed to the caller's
``system`` (``"guide"`` for the vault guide, ``"C"`` for verification).

Built on LangGraph's ``StateGraph``: two nodes, ``think`` (one model call)
and ``act`` (run one action), joined by conditional edges; no checkpointer.
The loop knows nothing about guides or verification -- the caller supplies
the prompt, the task message, the actions and (optionally) a result check.

Two optional guards (E3b1; both off by default, and then every request and
step record is as before):

- ``guarded=True``: a reply's first complete JSON object with an ``action``
  is used even when the reply was cut off (``truncated``) -- whatever follows
  it is dropped and the step records ``trailing_ignored``; only a reply with
  no such first object is unreadable, and an unreadable reply is replaced in
  the history by a fixed placeholder (the step record still keeps its first
  ``REPLY_CHARS`` characters). By default a cut-off reply is unreadable as a
  whole and an unreadable reply stays in the history as sent.
- ``give_up_at`` (a ``time.monotonic()`` instant): checked before every
  model call -- once it has passed no call is made and the loop ends with
  ``stop_reason="deadline"``; it is passed on to ``chat(give_up_at=...)``,
  and a call that fails with the clock past it also ends with ``"deadline"``
  (not ``"error"``).

Judgment cache (E4a): every call passes ``ctx.judge_cache`` /
``ctx.cache_not_before`` on to ``chat()``. A step's reply is written into the
cache only when it was accepted: as an action call the loop runs (status
``ok``) or as an accepted ``finish`` (``finished``); an unreadable reply, an
unknown action, wrong arguments or a rejected result are not written. A
replay of the same task therefore hits step by step. Without a cache (the
guide extraction, the eval scripts) nothing changes.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
import inspect
import json
import time
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from app.relations.judge_cache import remember
from app.relations.judges.base import RunContext
from app.relations.llm import ChatResult, chat

FINISH = "finish"
StopReason = Literal["finished", "budget", "error", "invalid_result", "deadline"]
StepStatus = Literal[
    "ok",  # the action ran; its result was sent back
    "tool_error",  # the action raised; the error was sent back as its result
    "invalid_reply",  # not a JSON object with an "action" (or cut off): corrected
    "unknown_action",  # corrected
    "bad_args",  # corrected
    "finished",  # finish accepted
    "result_rejected",  # finish rejected by the caller's check
    "model_error",  # the model service failed: the loop stops
]
MAX_RESULT_CORRECTIONS = 1  # "不合格的给一次纠正机会" (task card)
DIGEST_CHARS = 200  # default: how much of each observation a step record keeps (run_agent(digest_chars=...))
REPLY_CHARS = 500  # how much of an unusable reply a step record keeps

_REPLY_FORMAT = '请只回一个 JSON 对象：{"thought": "一句话", "action": "动作名或 finish", "args": {…}}。'
_LAST_STEP_NOTE = "\n\n（只剩最后一步了：下一步请直接用 finish 交出结果。）"
_CUT_OFF = "回复太长，被截断了；请回得短一些"
# guarded=True: what the history keeps in place of an unreadable reply.
UNREADABLE_PLACEHOLDER = "（这条回复没法读，已作废；没有执行任何动作）"
DEADLINE_ERROR = "到了截止时刻，没有再调模型"


@dataclass(frozen=True)
class AgentStep:
    """One model call and what came of it."""

    step: int  # 1-based
    call_id: str  # the deciding ledger row of this step's chat() call
    thought: str | None
    action: str | None  # None when the reply could not be read
    args: Any
    status: StepStatus
    observation: str  # the first digest_chars characters of what was sent back
    observation_chars: int  # full length of what the action produced (before truncation)
    truncated: bool  # the observation sent back was cut to max_observation_chars
    reply: str | None = None  # an invalid_reply step's raw reply (first REPLY_CHARS characters)
    trailing_ignored: bool = False  # the reply went on after its first object; the rest was dropped

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AgentResult:
    result: dict[str, Any] | None  # the accepted finish args; None unless stop_reason == "finished"
    stop_reason: StopReason
    steps: list[AgentStep]
    call_ids: list[str]
    error: str | None = None  # model error, the last rejection of the result, or DEADLINE_ERROR


class _State(TypedDict, total=False):
    messages: list[dict[str, Any]]
    steps: list[AgentStep]
    call_ids: list[str]
    pending: dict[str, Any] | None  # an accepted action call waiting for `act`
    rejections: int
    result: dict[str, Any] | None
    stop_reason: StopReason | None
    error: str | None


class _BadReply(ValueError):
    pass


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _parse_reply(result: ChatResult, *, guarded: bool = False) -> tuple[str | None, str, Any, str, bool]:
    """``(thought, action, args, executed_text, trailing)`` of a model reply, or raise :class:`_BadReply`.

    Only the reply's first JSON object counts; whatever follows it (another
    object, text) is dropped and ``trailing`` says so. ``executed_text`` is
    that first object's text, which is all the history keeps of the reply.

    A cut-off reply (``truncated``) is unreadable as a whole -- unless
    ``guarded``: then its first complete object is used like any other and
    ``trailing`` is set (the reply did go on); only when there is no such
    object is it unreadable, as cut off.
    """
    cut = "truncated" in result.flags
    if cut and not guarded:
        raise _BadReply(_CUT_OFF)
    try:
        thought, action, args, executed, trailing = _first_object(result.text)
    except _BadReply:
        if cut:
            raise _BadReply(_CUT_OFF) from None
        raise
    return thought, action, args, executed, trailing or cut


def _first_object(reply: str | None) -> tuple[str | None, str, Any, str, bool]:
    if not reply:
        raise _BadReply("回复是空的")
    text = _strip_code_fence(reply)
    try:
        payload, end = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError as exc:
        raise _BadReply(f"不是合法的 JSON：{exc.msg}") from exc
    if not isinstance(payload, dict):
        raise _BadReply("不是 JSON 对象")
    action = payload.get("action")
    if not isinstance(action, str) or not action.strip():
        raise _BadReply("缺少 action")
    thought = payload.get("thought")
    trailing = bool(text[end:].strip())
    return (thought if isinstance(thought, str) else None), action.strip(), payload.get("args", {}), text[:end], trailing


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n…（结果太长，已截断：共 {len(text)} 字，这里只给了前 {limit} 字）", True


def _digest(text: str, limit: int = DIGEST_CHARS) -> str:
    return " ".join(text.split())[:limit]


def run_agent(
    *,
    system_prompt: str,
    task: str,
    tools: Mapping[str, Callable[..., Any]],
    ctx: RunContext,
    system: str,
    prompt_version: str,
    max_steps: int,
    max_observation_chars: int,
    new_note_key: str | None = None,
    check_result: Callable[[dict[str, Any]], None] | None = None,
    digest_chars: int = DIGEST_CHARS,
    guarded: bool = False,
    give_up_at: float | None = None,
) -> AgentResult:
    """Run the loop until ``finish``, the step budget, or a model failure.

    ``tools`` maps action names to plain functions whose keyword arguments
    and return values are JSON-able; ``args`` from the model are passed as
    keyword arguments. ``check_result``, when given, raises ``ValueError``
    for a ``finish`` result it does not accept; the model then gets one
    correction (one step), and a second rejection ends the loop with
    ``stop_reason="invalid_result"``. ``digest_chars`` is how much of each
    observation (whitespace collapsed) a step record keeps.

    ``guarded`` and ``give_up_at`` (E3b1, off by default): see the module
    docstring.
    """
    if ctx.chat_config is None:
        raise ValueError("run_agent requires ctx.chat_config to be set")
    if max_steps < 1 or max_observation_chars < 1 or digest_chars < 1:
        raise ValueError("run_agent: max_steps, max_observation_chars and digest_chars must be positive")
    if FINISH in tools:
        raise ValueError("run_agent: no action may be called 'finish'")
    signatures = {name: inspect.signature(fn) for name, fn in tools.items()}
    action_names = "、".join([*tools, FINISH])

    def user_message(text: str, steps_done: int) -> dict[str, Any]:
        if max_steps - steps_done == 1:
            text += _LAST_STEP_NOTE
        return {"role": "user", "content": text}

    def past_deadline() -> bool:
        return give_up_at is not None and time.monotonic() >= give_up_at

    def think(state: _State) -> dict[str, Any]:
        if past_deadline():  # no model call once the deadline has passed
            return {"stop_reason": "deadline", "error": DEADLINE_ERROR}
        messages = list(state["messages"])
        steps = list(state["steps"])
        number = len(steps) + 1
        result = chat(
            messages,
            config=ctx.chat_config,
            ledger=ctx.ledger,
            run_id=ctx.run_id,
            system=system,
            new_note_key=new_note_key,
            prompt_version=prompt_version,
            give_up_at=give_up_at,
            cache=ctx.judge_cache,
            cache_not_before=ctx.cache_not_before,
        )
        call_id = result.usage.call_id
        call_ids = [*state["call_ids"], call_id]
        if result.usage.status != "ok":
            error = result.usage.error or "model call failed"
            steps.append(AgentStep(number, call_id, None, None, None, "model_error", _digest(error, digest_chars), len(error), False))
            stop: StopReason = "deadline" if past_deadline() else "error"
            return {"steps": steps, "call_ids": call_ids, "stop_reason": stop, "error": error}

        thought: str | None = None
        action: str | None = None
        args: Any = None
        trailing = False
        history_text = result.text or ""  # a readable reply is kept as its first object only
        try:
            thought, action, args, history_text, trailing = _parse_reply(result, guarded=guarded)
        except _BadReply as exc:
            status, correction = "invalid_reply", f"你的上一条回复没法读：{exc}。{_REPLY_FORMAT}"
            if guarded:  # nothing of an unreadable reply stays in the history
                history_text = UNREADABLE_PLACEHOLDER
        else:
            status, correction = check_call(action, args)
        if status in ("ok", "finished"):  # E4a: only an accepted reply goes into the cache
            remember(ctx.judge_cache, result)

        messages.append({"role": "assistant", "content": history_text})
        if status == "ok":  # a valid action call: `act` runs it and records the step
            pending = {
                "step": number, "call_id": call_id, "thought": thought, "action": action, "args": args,
                "trailing_ignored": trailing,
            }
            return {"messages": messages, "call_ids": call_ids, "pending": pending}
        if status == "finished":
            steps.append(AgentStep(number, call_id, thought, action, args, status, "", 0, False, None, trailing))
            return {"messages": messages, "steps": steps, "call_ids": call_ids, "result": args, "stop_reason": "finished"}

        reply = (result.text or "")[:REPLY_CHARS] if status == "invalid_reply" else None
        steps.append(
            AgentStep(number, call_id, thought, action, args, status, _digest(correction, digest_chars), len(correction), False, reply, trailing)
        )
        update: dict[str, Any] = {"messages": messages, "steps": steps, "call_ids": call_ids}
        if status == "result_rejected":
            update["rejections"] = state["rejections"] + 1
            update["error"] = correction
            if update["rejections"] > MAX_RESULT_CORRECTIONS:
                update["stop_reason"] = "invalid_result"
                return update
        messages.append(user_message(correction, len(steps)))
        if len(steps) >= max_steps:
            update["stop_reason"] = "budget"
        return update

    def check_call(action: str, args: Any) -> tuple[StepStatus, str]:
        """``(status, correction text)`` for a parsed reply; "ok" and "finished" need no correction."""
        if action != FINISH and action not in tools:
            return "unknown_action", f"没有叫「{action}」的动作。能用的动作：{action_names}。{_REPLY_FORMAT}"
        if not isinstance(args, dict):
            return "bad_args", f"「{action}」的 args 必须是一个 JSON 对象。{_REPLY_FORMAT}"
        if action == FINISH:
            try:
                if check_result is not None:
                    check_result(args)
            except ValueError as exc:
                return "result_rejected", f"交出的结果没有通过检查：{exc}。请改正后再用 finish 交一次。"
            return "finished", ""
        try:
            signatures[action].bind(**args)
        except TypeError as exc:
            return "bad_args", f"动作「{action}」的参数不对：{exc}。"
        return "ok", ""

    def act(state: _State) -> dict[str, Any]:
        pending = state["pending"]
        assert pending is not None
        action, args = pending["action"], pending["args"]
        try:
            text = json.dumps(tools[action](**args), ensure_ascii=False)
            status: StepStatus = "ok"
            body = f"动作「{action}」的结果：\n"
        except Exception as exc:  # noqa: BLE001 - an action error is fed back, never fatal
            text = f"{type(exc).__name__}: {exc}"
            status = "tool_error"
            body = f"动作「{action}」执行出错：\n"
        shown, truncated = _truncate(text, max_observation_chars)
        steps = [
            *state["steps"],
            AgentStep(
                pending["step"], pending["call_id"], pending["thought"], action, args, status,
                _digest(shown, digest_chars), len(text), truncated, None, pending["trailing_ignored"],
            ),
        ]
        messages = [*state["messages"], user_message(body + shown, len(steps))]
        update: dict[str, Any] = {"messages": messages, "steps": steps, "pending": None}
        if len(steps) >= max_steps:
            update["stop_reason"] = "budget"
        return update

    def after_think(state: _State) -> str:
        if state.get("stop_reason"):
            return END
        return "act" if state.get("pending") else "think"

    def after_act(state: _State) -> str:
        return END if state.get("stop_reason") else "think"

    graph = StateGraph(_State)
    graph.add_node("think", think)
    graph.add_node("act", act)
    graph.add_edge(START, "think")
    graph.add_conditional_edges("think", after_think, {"think": "think", "act": "act", END: END})
    graph.add_conditional_edges("act", after_act, {"think": "think", END: END})
    final: _State = graph.compile().invoke(
        {
            "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": task}],
            "steps": [],
            "call_ids": [],
            "pending": None,
            "rejections": 0,
            "result": None,
            "stop_reason": None,
            "error": None,
        },
        config={"recursion_limit": 2 * max_steps + 4},
    )
    stop_reason = final["stop_reason"]
    return AgentResult(
        result=final.get("result") if stop_reason == "finished" else None,
        stop_reason=stop_reason,  # type: ignore[arg-type]
        steps=list(final["steps"]),
        call_ids=list(final["call_ids"]),
        error=final.get("error") if stop_reason != "finished" else None,
    )


__all__ = ["DEADLINE_ERROR", "FINISH", "UNREADABLE_PLACEHOLDER", "AgentResult", "AgentStep", "StopReason", "run_agent"]
