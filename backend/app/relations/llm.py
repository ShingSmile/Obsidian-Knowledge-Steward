"""OpenAI-compatible chat-completions client with retries and per-attempt
cost-ledger recording (T03). See the task card
(``.handover/modules/relation/tasks/T03-模型客户端与成本账本.md``) for the
full spec this implements.

Deliberately urllib-only (no httpx / openai SDK -- this task's "不加依赖"
constraint) and modelled on ``app.services.ask``'s
``_request_chat_completion_payload`` / ``app.benchmark.ask_answer_benchmark_judge``'s
``score_answer_with_judge`` urllib style. This client additionally retries
when the request went out but no complete answer came back (429 / 5xx /
timeout / the connection dropped or was reset mid-reply, W9 item 1), reads
``usage`` in both the OpenAI and the DeepSeek cached-token shapes, and
writes one cost-ledger row per HTTP attempt -- none of which ``ask.py``'s
simpler helper needs, which is why this lives in its own module rather than
touching ``ask.py`` (out of scope for T03).

A reply cut off mid-read (``http.client.IncompleteRead``) is recorded with
only byte counts in ``error`` -- how many bytes arrived and how many of
those were not whitespace -- never the bytes themselves (they may quote the
note). DeepSeek sends blank keep-alive lines while queueing / generating, so
"non-blank > 0" means the body had started arriving (W9 item 1). For a
chunked reply cut inside a chunk, the bytes that already arrived of that
chunk are counted too (``http.client`` keeps them on the re-raised
exception's ``__cause__``), and the text then carries "more expected" --
the cut came mid-chunk.

Wall-clock limits (E2): ``ChatModelConfig.call_deadline_s`` caps one HTTP
attempt from sending to the last byte read, and ``chat(give_up_at=...)``
caps the whole call (no new attempt, no retry sleep past it). The socket
timeout alone cannot do this: providers send blank keep-alive lines while
queueing / generating, so a socket read never waits long enough to time
out. With a deadline set the reply is read block by block
(``HTTPResponse.read1``) and the clock is checked before each block; when it
runs out the connection is closed and the attempt is recorded as failed
with ``error`` ``"deadline_exceeded(<seconds>s)"`` (retryable, like a
timeout). With neither set, everything below behaves exactly as before:
one ``urlopen(timeout=timeout_s)`` and one ``response.read()``.

Thinking (E3a): ``ChatModelConfig.thinking = "disabled"`` adds
``"thinking": {"type": "disabled"}`` to the request body, so the reply comes
without reasoning (the provider then leaves ``completion_tokens_details``
out, so the ledger row's ``reasoning_tokens`` is ``None``). ``None`` (the
default) leaves the key out: the request body is byte for byte as before.

Judgment cache (E4a, :mod:`app.relations.judge_cache`): ``chat(cache=...)``
looks the request up before calling the model; a hit sends nothing. Writing
is the caller's job (``judge_cache.remember``), once it has accepted the
reply. Without ``cache`` (the default) nothing changes.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import http.client
import json
import os
import random
import re
import time
from typing import Literal
import uuid
from urllib import error as urllib_error
from urllib import request as urllib_request

from app.relations.contracts import UsageRecord
from app.relations.judge_cache import CACHE_HIT_FLAG, JudgeCache, request_key
from app.relations.ledger import Ledger


# Matches a base_url ending in "/v<digits>", e.g. "/v1" or Volcano Ark's
# "/api/v3" -- both get "/chat/completions" appended, same as a base_url
# that already ends in "/chat/completions" (used as-is). Anything else
# gets "/v1/chat/completions" appended.
_VERSION_SUFFIX_RE = re.compile(r"/v\d+$")
_RETRY_BASE_DELAY_SECONDS = 1.0
# Each retry sleep is the base delay times a factor drawn from this range,
# so calls that fail together (concurrent judging, E2) do not retry together.
_RETRY_JITTER_RANGE = (0.5, 1.5)
# Upper bound for one ``read1`` while reading against a deadline.
_READ_BLOCK_BYTES = 65536
DEADLINE_EXCEEDED = "deadline_exceeded"
BUDGET_EXHAUSTED = "budget_exhausted"
# ChatModelConfig.thinking's one value (E3a).
THINKING_DISABLED = "disabled"


@dataclass(frozen=True)
class ChatModelConfig:
    """OpenAI-compatible chat-completions provider + call settings.

    ``call_deadline_s``: wall-clock limit for one HTTP attempt, from sending
    the request to reading the last byte (E2). ``None`` means no limit --
    only the per-read socket timeout ``timeout_s``, as before.

    ``thinking`` (E3a): ``"disabled"`` asks the provider for a reply without
    reasoning (``"thinking": {"type": "disabled"}`` in the request body);
    ``None`` sends no such key -- the provider's default, as before.
    """

    provider: str
    base_url: str
    api_key: str
    model: str
    timeout_s: int = 120
    max_retries: int = 2
    json_mode: bool = True
    max_tokens: int = 8000
    temperature: float = 0.0
    call_deadline_s: float | None = None
    thinking: Literal["disabled"] | None = None

    def __post_init__(self) -> None:
        if self.thinking not in (None, THINKING_DISABLED):
            raise ValueError(f"thinking 只能是 None 或 {THINKING_DISABLED!r}，收到 {self.thinking!r}")


@dataclass(frozen=True)
class ChatResult:
    """One ``chat()`` call's outcome.

    E4a: ``cache_key`` is this request's judgment-cache key (``None`` when no
    cache was given); ``from_cache`` says the reply came from the cache. On a
    hit ``text`` and ``flags`` are the original call's (``truncated`` and the
    like included), so callers parse it exactly as they did then; only the
    ledger row (``usage``) carries ``cache_hit``.
    """

    text: str | None
    usage: UsageRecord
    flags: list[str]
    cache_key: str | None = None
    from_cache: bool = False


def load_chat_config(env: Mapping[str, str] = os.environ) -> ChatModelConfig:
    """Build a ``ChatModelConfig`` from ``KS_RELATION_*`` env vars.

    ``provider`` / ``base_url`` / ``api_key`` / ``model`` each fall back to
    the matching ``KS_CLOUD_*`` var (``KS_CLOUD_PROVIDER_NAME`` /
    ``KS_CLOUD_BASE_URL`` / ``KS_CLOUD_API_KEY`` / ``KS_CLOUD_CHAT_MODEL``)
    when the ``KS_RELATION_*`` one is unset or empty -- the same
    "specific var, else KS_CLOUD_*" pattern as
    ``app.config.QueryParserConfig``. The remaining fields keep
    ``ChatModelConfig``'s own defaults; the task card does not specify env
    vars for them.
    """
    provider = env.get("KS_RELATION_PROVIDER") or env.get("KS_CLOUD_PROVIDER_NAME") or ""
    base_url = env.get("KS_RELATION_BASE_URL") or env.get("KS_CLOUD_BASE_URL") or ""
    api_key = env.get("KS_RELATION_API_KEY") or env.get("KS_CLOUD_API_KEY") or ""
    model = env.get("KS_RELATION_MODEL") or env.get("KS_CLOUD_CHAT_MODEL") or ""
    return ChatModelConfig(provider=provider, base_url=base_url, api_key=api_key, model=model)


def chat(
    messages: list[dict[str, object]],
    *,
    config: ChatModelConfig,
    ledger: Ledger,
    run_id: str,
    system: str,
    new_note_key: str | None,
    prompt_version: str | None,
    give_up_at: float | None = None,
    cache: JudgeCache | None = None,
    cache_not_before: datetime | None = None,
) -> ChatResult:
    """Run one chat completion, retrying when no complete answer came back.

    Retried (see :func:`_is_retryable`): 429 / 5xx, timeouts, and a
    connection dropped or reset after the request went out (including a
    reply cut off mid-read). Not retried: other 4xx, a complete reply that
    is not valid JSON, and a connection that never got established
    (``URLError`` whose reason is not a timeout).

    ``system`` is the judging system this call is billed to
    (``UsageRecord.system``, e.g. ``"B"``) -- it is not a chat "system"
    message; callers put any system prompt they want directly into
    ``messages``.

    Every HTTP attempt is appended to ``ledger`` as its own
    :class:`~app.relations.contracts.UsageRecord` row, including ones that
    get retried (task card acceptance point: "每次 HTTP 尝试都入账").
    ``chat()`` itself never raises for a provider-side failure: the
    attempt that decides the call's outcome -- the first one that
    succeeds, or the last one once retries are exhausted -- is returned as
    ``ChatResult.usage``, with ``status`` "ok"/"failed" and ``text`` set or
    ``None`` to match.

    Retry sleeps are ``1 s, 2 s, ...`` times a random factor in
    ``_RETRY_JITTER_RANGE`` (E2).

    ``give_up_at`` (a ``time.monotonic()`` instant, E2): from then on no new
    attempt is started and no retry sleep is waited out (a sleep that would
    end at or after it is skipped and the call returns at once); the
    attempt in flight stops at the earlier of its own ``call_deadline_s``
    and ``give_up_at``. Running out returns the last failed attempt, never
    raises. If it has already passed before the first attempt, no request
    is sent: one failed row with ``error`` ``"budget_exhausted"`` and
    ``latency_ms`` 0 is recorded and returned, so callers handle it like any
    other failed call. ``None`` (the default) changes nothing.

    ``cache`` (E4a): the request (URL + body) is looked up first -- before
    ``give_up_at`` is checked, since a hit costs no time. A hit sends
    nothing: one ledger row is appended (``status`` "ok", all token counts 0,
    ``latency_ms`` the lookup's, ``flags`` the stored ones plus
    ``"cache_hit"``, ``cached_from`` the original ``call_id``,
    ``served_model`` / ``system_fingerprint`` the stored ones) and the
    original text and flags are returned with ``from_cache=True``. Entries
    written before ``cache_not_before`` count as absent. A miss takes the
    usual path; its result carries the key (``cache_key``) so the caller can
    ``judge_cache.remember`` it once accepted. ``chat()`` itself never
    writes. Without ``cache`` (the default) the request body, the ledger
    rows and the result are exactly as before, and ``cache_not_before`` is
    ignored.
    """
    url = _build_chat_completions_url(config.base_url)
    payload: dict[str, object] = {
        "model": config.model,
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "messages": messages,
    }
    if config.json_mode:
        payload["response_format"] = {"type": "json_object"}
    if config.thinking is not None:
        payload["thinking"] = {"type": config.thinking}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    cache_key: str | None = None
    if cache is not None:
        cache_key = request_key(url, body)
        started_at = datetime.now(timezone.utc)
        lookup_start = time.monotonic()
        hit = cache.get(cache_key, not_before=cache_not_before)
        if hit is not None:
            record = _build_usage_record(
                run_id=run_id,
                system=system,
                new_note_key=new_note_key,
                config=config,
                prompt_version=prompt_version,
                started_at=started_at,
                latency_ms=_elapsed_ms(lookup_start),
                status="ok",
                flags=[*hit.flags, CACHE_HIT_FLAG],
                served_model=hit.served_model,
                system_fingerprint=hit.system_fingerprint,
                cached_from=hit.call_id,
            )
            ledger.append(record)
            return ChatResult(
                text=hit.text, usage=record, flags=list(hit.flags), cache_key=cache_key, from_cache=True
            )

    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"

    attempt_count = config.max_retries + 1
    record: UsageRecord | None = None
    for attempt_index in range(attempt_count):
        if give_up_at is not None and time.monotonic() >= give_up_at:
            if record is None:
                record = _build_usage_record(
                    run_id=run_id,
                    system=system,
                    new_note_key=new_note_key,
                    config=config,
                    prompt_version=prompt_version,
                    started_at=datetime.now(timezone.utc),
                    latency_ms=0,
                    status="failed",
                    error=BUDGET_EXHAUSTED,
                )
                ledger.append(record)
            return ChatResult(text=None, usage=record, flags=list(record.flags), cache_key=cache_key)

        record, response_payload, retryable = _attempt_chat_completion(
            url=url,
            body=body,
            headers=headers,
            config=config,
            run_id=run_id,
            system=system,
            new_note_key=new_note_key,
            prompt_version=prompt_version,
            give_up_at=give_up_at,
        )
        ledger.append(record)

        if record.status == "ok":
            text = _extract_chat_completion_text(response_payload) if response_payload else None
            return ChatResult(text=text, usage=record, flags=list(record.flags), cache_key=cache_key)

        is_last_attempt = attempt_index == attempt_count - 1
        if retryable and not is_last_attempt:
            delay = _RETRY_BASE_DELAY_SECONDS * (2**attempt_index) * _retry_jitter()
            if give_up_at is not None and time.monotonic() + delay >= give_up_at:
                return ChatResult(text=None, usage=record, flags=list(record.flags), cache_key=cache_key)
            time.sleep(delay)
            continue
        return ChatResult(text=None, usage=record, flags=list(record.flags), cache_key=cache_key)

    raise AssertionError("chat() retry loop exited without returning")  # pragma: no cover


def _attempt_chat_completion(
    *,
    url: str,
    body: bytes,
    headers: dict[str, str],
    config: ChatModelConfig,
    run_id: str,
    system: str,
    new_note_key: str | None,
    prompt_version: str | None,
    give_up_at: float | None = None,
) -> tuple[UsageRecord, dict[str, object] | None, bool]:
    """Make one HTTP attempt; never raises -- always returns a record.

    Without a deadline (no ``call_deadline_s``, no ``give_up_at``) this is
    the pre-E2 code path unchanged. With one, see :func:`_read_by_deadline`;
    running out is a failed, retryable attempt (``deadline_exceeded``).
    """
    started_at = datetime.now(timezone.utc)
    start = time.monotonic()
    deadline = _attempt_deadline(start, config.call_deadline_s, give_up_at)
    request = urllib_request.Request(url, data=body, headers=headers, method="POST")

    try:
        if deadline is None:
            with urllib_request.urlopen(request, timeout=config.timeout_s) as response:
                response_payload = json.loads(response.read().decode("utf-8"))
        else:
            raw = _read_by_deadline(request, timeout_s=config.timeout_s, deadline=deadline)
            response_payload = json.loads(raw.decode("utf-8"))
    except _DeadlineExceeded:
        latency_ms = _elapsed_ms(start)
        record = _build_usage_record(
            run_id=run_id,
            system=system,
            new_note_key=new_note_key,
            config=config,
            prompt_version=prompt_version,
            started_at=started_at,
            latency_ms=latency_ms,
            status="failed",
            error=f"{DEADLINE_EXCEEDED}({latency_ms / 1000:.1f}s)",
        )
        return record, None, True
    except (
        urllib_error.HTTPError,
        urllib_error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        json.JSONDecodeError,
        UnicodeError,
        ValueError,
    ) as exc:
        record = _build_usage_record(
            run_id=run_id,
            system=system,
            new_note_key=new_note_key,
            config=config,
            prompt_version=prompt_version,
            started_at=started_at,
            latency_ms=_elapsed_ms(start),
            status="failed",
            error=_failure_text(exc),
        )
        return record, None, _is_retryable(exc)

    latency_ms = _elapsed_ms(start)
    if not isinstance(response_payload, dict):
        record = _build_usage_record(
            run_id=run_id,
            system=system,
            new_note_key=new_note_key,
            config=config,
            prompt_version=prompt_version,
            started_at=started_at,
            latency_ms=latency_ms,
            status="failed",
            error="invalid_chat_completion_response",
        )
        return record, None, False

    input_tokens, cached_input_tokens, output_tokens, usage_missing = _parse_usage(response_payload)
    flags: list[str] = []
    if usage_missing:
        flags.append("usage_missing")
    if _finish_reason_is_length(response_payload):
        flags.append("truncated")

    record = _build_usage_record(
        run_id=run_id,
        system=system,
        new_note_key=new_note_key,
        config=config,
        prompt_version=prompt_version,
        started_at=started_at,
        latency_ms=latency_ms,
        status="ok",
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        flags=flags,
        reasoning_tokens=_parse_reasoning_tokens(response_payload),
        served_model=_non_empty_str(response_payload.get("model")),
        system_fingerprint=_non_empty_str(response_payload.get("system_fingerprint")),
    )
    return record, response_payload, False


def _build_usage_record(
    *,
    run_id: str,
    system: str,
    new_note_key: str | None,
    config: ChatModelConfig,
    prompt_version: str | None,
    started_at: datetime,
    latency_ms: int,
    status: str,
    error: str | None = None,
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    flags: list[str] | None = None,
    reasoning_tokens: int | None = None,
    served_model: str | None = None,
    system_fingerprint: str | None = None,
    cached_from: str | None = None,
) -> UsageRecord:
    return UsageRecord(
        call_id=uuid.uuid4().hex,
        run_id=run_id,
        system=system,
        kind="chat",
        new_note_key=new_note_key,
        provider=config.provider,
        model=config.model,
        prompt_version=prompt_version,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        latency_ms=latency_ms,
        status=status,
        error=error,
        started_at=started_at,
        flags=flags or [],
        reasoning_tokens=reasoning_tokens,
        served_model=served_model,
        system_fingerprint=system_fingerprint,
        cached_from=cached_from,
    )


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _retry_jitter() -> float:
    """The random factor one retry sleep is multiplied by (E2)."""
    return random.uniform(*_RETRY_JITTER_RANGE)


class _DeadlineExceeded(Exception):
    """One attempt ran out of wall-clock time (internal; never leaves ``chat()``)."""


def _attempt_deadline(start: float, call_deadline_s: float | None, give_up_at: float | None) -> float | None:
    """The ``time.monotonic()`` instant one attempt started at ``start`` must end by, or ``None``."""
    ends = [end for end in (None if call_deadline_s is None else start + call_deadline_s, give_up_at) if end is not None]
    return min(ends) if ends else None


def _wait_limit(deadline: float, timeout_s: float) -> tuple[float, bool]:
    """``(socket wait, capped by the deadline?)`` for the next blocking step.

    Raises :class:`_DeadlineExceeded` once the deadline has passed.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DeadlineExceeded
    if remaining < timeout_s:
        return remaining, True
    return timeout_s, False


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, urllib_error.URLError) and isinstance(exc.reason, TimeoutError)


def _set_read_timeout(response: object, seconds: float) -> None:
    """Best effort: make the next socket read of ``response`` wait at most ``seconds``.

    ``http.client.HTTPResponse`` keeps its socket only privately
    (``fp.raw._sock``); anything without one (a fake in tests, a response
    already read to the end) is left alone, and the deadline is then still
    checked between blocks.
    """
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    settimeout = getattr(sock, "settimeout", None)
    if settimeout is None:
        return
    try:
        settimeout(seconds)
    except OSError:
        pass


def _read_by_deadline(request: urllib_request.Request, *, timeout_s: float, deadline: float) -> bytes:
    """Send ``request`` and read the whole reply body, giving up at ``deadline``.

    Every blocking step (connecting and waiting for the headers, then each
    ``read1`` block of at most ``_READ_BLOCK_BYTES``) waits at most the
    smaller of ``timeout_s`` and the time left; the clock is checked before
    each block. Out of time -- before a block, or a socket timeout that the
    deadline had shortened -- raises :class:`_DeadlineExceeded`; leaving the
    ``with`` block closes the response and with it the connection. A socket
    timeout that ``timeout_s`` caused is re-raised as before.

    A cut-off reply raises ``http.client.IncompleteRead`` shaped like the one
    ``response.read()`` would have raised (whole body so far in ``partial``,
    the original exception as ``__cause__``; a ``Content-Length`` body that
    ended short reports the bytes still owed), so :func:`_failure_text` and
    :func:`_is_retryable` treat it exactly as on the no-deadline path.
    """
    wait, capped = _wait_limit(deadline, timeout_s)
    try:
        opened = urllib_request.urlopen(request, timeout=wait)
    except OSError as exc:
        if capped and _is_timeout(exc):
            raise _DeadlineExceeded from exc
        raise
    with opened as response:
        parts: list[bytes] = []
        while True:
            wait, capped = _wait_limit(deadline, timeout_s)
            _set_read_timeout(response, wait)
            try:
                block = response.read1(_READ_BLOCK_BYTES)
            except TimeoutError as exc:
                if capped:
                    raise _DeadlineExceeded from exc
                raise
            except http.client.IncompleteRead as exc:
                # Same shape as HTTPResponse._read_chunked's re-raise; a cut
                # inside a chunk also reports what that chunk still owed.
                chunk_left = getattr(response, "chunk_left", None)
                expected = chunk_left if exc.expected is None and _is_int(chunk_left) and chunk_left > 0 else None
                raise http.client.IncompleteRead(b"".join(parts), expected) from exc
            if not block:
                break
            parts.append(block)
        body = b"".join(parts)
        length_left = getattr(response, "length", None)
        if _is_int(length_left) and length_left > 0:
            raise http.client.IncompleteRead(body, length_left)
        return body


_BLANK_BYTES = b" \t\r\n"


def _failure_text(exc: Exception) -> str:
    """``UsageRecord.error`` for a failed attempt.

    ``IncompleteRead`` gets byte counts only -- ``exc.partial`` may quote
    the note, so its content is never written. Everything else keeps the
    T03 text (``str(exc)``, or the class name when that is empty).
    """
    if isinstance(exc, http.client.IncompleteRead):
        partial = exc.partial
        expected = exc.expected
        cause = exc.__cause__
        if isinstance(cause, http.client.IncompleteRead):
            # http.client's chunked reader re-raises with only the complete
            # chunks in ``partial``; the chunk it was cut inside is the cause.
            partial = partial + cause.partial
            if expected is None:
                expected = cause.expected
        detail = f"{len(partial)} bytes read, {len(partial.translate(None, _BLANK_BYTES))} non-blank"
        if expected is not None:
            detail += f", {expected} more expected"
        return f"IncompleteRead({detail})"
    return str(exc) or exc.__class__.__name__


def _is_retryable(exc: Exception) -> bool:
    """Retry when the request went out but no complete answer came back.

    Retried: 429 / 5xx, timeouts (bare or wrapped in ``URLError``), and a
    connection dropped or reset after the request was sent --
    ``http.client.HTTPException`` (``IncompleteRead``, ``BadStatusLine``,
    ...) and ``ConnectionError`` (``ConnectionResetError``;
    ``RemoteDisconnected`` is both). Not retried: other 4xx, a complete
    reply that is not valid JSON, and ``URLError`` with a non-timeout reason
    (the connection was never made, e.g. DNS failure or
    ``ConnectionRefusedError``; ``URLError`` itself is not a
    ``ConnectionError``).

    The T03 checks run first and unchanged; the W9 families are only
    consulted for exceptions that used to fall through to "not retryable".
    """
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib_error.HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    if isinstance(exc, urllib_error.URLError):
        return isinstance(exc.reason, TimeoutError)
    return isinstance(exc, (http.client.HTTPException, ConnectionError))


def _build_chat_completions_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/chat/completions"):
        return normalized
    if _VERSION_SUFFIX_RE.search(normalized):
        return f"{normalized}/chat/completions"
    return f"{normalized}/v1/chat/completions"


def _finish_reason_is_length(response_payload: dict[str, object]) -> bool:
    choices = response_payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        return False
    return first_choice.get("finish_reason") == "length"


def _extract_chat_completion_text(response_payload: dict[str, object]) -> str | None:
    choices = response_payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        return None
    message = first_choice.get("message")
    if not isinstance(message, dict):
        return None

    content = message.get("content")
    if isinstance(content, str):
        return content.strip() or None
    if isinstance(content, list):
        text_parts: list[str] = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            text_value = item.get("text")
            if isinstance(text_value, str) and text_value.strip():
                text_parts.append(text_value.strip())
        joined = "\n".join(text_parts).strip()
        return joined or None
    return None


def _parse_usage(response_payload: dict[str, object]) -> tuple[int, int, int, bool]:
    """Return ``(input_tokens, cached_input_tokens, output_tokens, usage_missing)``.

    Reads both usage shapes the task card calls out: OpenAI's
    ``usage.prompt_tokens_details.cached_tokens`` and DeepSeek's
    ``usage.prompt_cache_hit_tokens`` (checked first; DeepSeek responses
    carry both keys in practice, with equal values, per the 2026-11-26
    smoke test). ``output_tokens`` is ``usage.completion_tokens`` as-is,
    which already includes any
    ``completion_tokens_details.reasoning_tokens`` -- deepseek-flash
    reasons by default, so reasoning cost is simply part of output cost.
    The reasoning count is also recorded on its own
    (``UsageRecord.reasoning_tokens``, E0; see :func:`_parse_reasoning_tokens`),
    without being taken out of ``output_tokens``.
    """
    usage = response_payload.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0, True

    input_tokens = usage.get("prompt_tokens")
    output_tokens = usage.get("completion_tokens")
    if not _is_int(input_tokens) or not _is_int(output_tokens):
        return 0, 0, 0, True

    return input_tokens, _extract_cached_tokens(usage), output_tokens, False


def _extract_cached_tokens(usage: dict[str, object]) -> int:
    cache_hit_tokens = usage.get("prompt_cache_hit_tokens")
    if _is_int(cache_hit_tokens):
        return cache_hit_tokens

    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        cached_tokens = details.get("cached_tokens")
        if _is_int(cached_tokens):
            return cached_tokens
    return 0


def _parse_reasoning_tokens(response_payload: dict[str, object]) -> int | None:
    """``usage.completion_tokens_details.reasoning_tokens`` when it is an int, else ``None``.

    Providers leave ``completion_tokens_details`` out when thinking is off
    (主控 checked against DeepSeek, 2026-12-10), so ``None`` is the usual
    value there, not an error.
    """
    usage = response_payload.get("usage")
    if not isinstance(usage, dict):
        return None
    details = usage.get("completion_tokens_details")
    if not isinstance(details, dict):
        return None
    reasoning_tokens = details.get("reasoning_tokens")
    return reasoning_tokens if _is_int(reasoning_tokens) else None


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
