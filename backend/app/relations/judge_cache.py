"""判断缓存（E4a）：以完整请求内容的哈希为键，记住每一次被调用方采用了的模型回复。

- 键：`request_key(url, body)` = `sha256(请求地址 + "\\n" + 请求体的字节)` 的十六进制。请求体就是
  `llm.chat()` 发出去的那份 JSON（模型名、温度、输出上限、回复格式、思考档位、全部消息），所以规范、提示词、
  新章节、候选、调用参数任何一项变了，键就变了，不用另写“什么时候作废”。
- 值（`CachedReply`）：回复的文字、标记（`truncated` 这类，调用方靠它们解析）、用量、服务方返回的模型名和
  版本指纹、写入时间（UTC）、产生它的那次调用的编号（`call_id`）。没有文字的回复（只有 E3d 那一处会写）文字是
  None，表里记成空串，读回来还是 None（`chat()` 给出的文字不会是空串，所以不会混）。
- 只查不写：`llm.chat(cache=...)` 调模型之前先查（`get`）；写入由调用方在“这条回复被采用了”之后调
  `remember(cache, result)` 做——读不了的、被拒的、不完整的回复不进缓存，再分析一次时会被重新问。
  例外（E3d）：互链取舍里带思考的那一次写不完（`truncated`）时，调用方用 `remember(..., even_without_text=True)`
  把它也记下（常常一个字的正文都没有），下次同样的请求直接拿到“写不完”，见 `app.writeback.link_select`。
- 同一个文件里还有一张表：笔记路径 → 第一次见到时取到的入库时间（`first_seen`），线上分析用它让请求里的
  “入库时间”不随修改时间变。
- 文件：`<线上数据目录>/judge_cache.sqlite3`（`FILENAME`）。它是能重新算出来的派生数据，删掉只是下次多花钱。
  不设过期、不清理。
- 线程安全：一个连接加一把锁，所有读写都在锁里（判断和查证都用线程池）。
- 出任何错都不让调用方失败：打不开、读错、写错一律当成“没命中 / 没写成”，日志里只记异常类名（不记键、不记内容）。

表结构：

    reply(key TEXT PRIMARY KEY, text TEXT /* 没有文字时是空串 */, flags TEXT /* JSON 数组 */, input_tokens INTEGER,
          cached_input_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER /* 可空 */,
          served_model TEXT /* 可空 */, system_fingerprint TEXT /* 可空 */,
          written_at TEXT /* UTC，ISO 8601，到微秒 */, call_id TEXT)
    first_seen(path TEXT PRIMARY KEY, first_add_time TEXT /* ISO 8601 */)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # llm.py imports this module; only the type is needed here
    from app.relations.llm import ChatResult

FILENAME = "judge_cache.sqlite3"
# 命中时账本行多带的标记（`llm.chat()` 加在存下来的标记后面）。
CACHE_HIT_FLAG = "cache_hit"

_logger = logging.getLogger(__name__)

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS reply (
        key TEXT PRIMARY KEY,
        text TEXT NOT NULL,
        flags TEXT NOT NULL,
        input_tokens INTEGER NOT NULL,
        cached_input_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        reasoning_tokens INTEGER,
        served_model TEXT,
        system_fingerprint TEXT,
        written_at TEXT NOT NULL,
        call_id TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS first_seen (
        path TEXT PRIMARY KEY,
        first_add_time TEXT NOT NULL
    )
    """,
)


@dataclass(frozen=True)
class CachedReply:
    """一条缓存的回复。`flags` 是当初那次调用的标记（不含 `CACHE_HIT_FLAG`）。`text` 是当初那次调用的文字，
    没有文字时是 None（E3d；表里记成空串，`put` / `get` 来回换）。"""

    text: str | None
    flags: tuple[str, ...]
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_tokens: int | None
    served_model: str | None
    system_fingerprint: str | None
    written_at: datetime
    call_id: str


def request_key(url: str, body: bytes) -> str:
    """`sha256(url + "\\n" + body)` 的十六进制。"""
    return hashlib.sha256(url.encode("utf-8") + b"\n" + body).hexdigest()


def _utc(moment: datetime) -> datetime:
    """带时区的转成 UTC；不带时区的当成 UTC。"""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _log_failure(operation: str, exc: BaseException) -> None:
    _logger.warning("judge cache %s failed: %s", operation, exc.__class__.__name__)


class JudgeCache:
    """判断缓存的一个 SQLite 文件（见模块说明）。构造、`get`、`put`、`first_seen`、`close` 都不抛异常。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None
        connection: sqlite3.Connection | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, check_same_thread=False)
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.commit()
        except Exception as exc:  # noqa: BLE001 - a cache that cannot open is just "no cache"
            _log_failure("open", exc)
            if connection is not None:
                try:
                    connection.close()
                except Exception:  # noqa: BLE001
                    pass
            return
        self._connection = connection

    def get(self, key: str, *, not_before: datetime | None = None) -> CachedReply | None:
        """按键取一条；没有、或者给了 `not_before` 而条目的写入时间早于它时，返回 None。出错也返回 None。"""
        with self._lock:
            if self._connection is None:
                return None
            try:
                row = self._connection.execute(
                    "SELECT text, flags, input_tokens, cached_input_tokens, output_tokens, reasoning_tokens,"
                    " served_model, system_fingerprint, written_at, call_id FROM reply WHERE key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    return None
                flags = json.loads(row[1])
                reply = CachedReply(
                    text=row[0] or None,  # 空串 = 当初没有文字
                    flags=tuple(str(flag) for flag in flags),
                    input_tokens=int(row[2]),
                    cached_input_tokens=int(row[3]),
                    output_tokens=int(row[4]),
                    reasoning_tokens=None if row[5] is None else int(row[5]),
                    served_model=row[6],
                    system_fingerprint=row[7],
                    written_at=_utc(datetime.fromisoformat(row[8])),
                    call_id=row[9],
                )
            except Exception as exc:  # noqa: BLE001 - a read error is a miss
                _log_failure("get", exc)
                return None
        if not_before is not None and reply.written_at < _utc(not_before):
            return None
        return reply

    def put(self, key: str, reply: CachedReply) -> bool:
        """写一条（同一个键再写就覆盖）；返回之前已经提交。写成了返回 True，出错返回 False。"""
        with self._lock:
            if self._connection is None:
                return False
            try:
                self._connection.execute(
                    "INSERT OR REPLACE INTO reply (key, text, flags, input_tokens, cached_input_tokens, output_tokens,"
                    " reasoning_tokens, served_model, system_fingerprint, written_at, call_id)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        key,
                        reply.text or "",  # 没有文字记成空串（列不可空），`get` 读回 None
                        json.dumps(list(reply.flags), ensure_ascii=False),
                        reply.input_tokens,
                        reply.cached_input_tokens,
                        reply.output_tokens,
                        reply.reasoning_tokens,
                        reply.served_model,
                        reply.system_fingerprint,
                        _utc(reply.written_at).isoformat(timespec="microseconds"),
                        reply.call_id,
                    ),
                )
                self._connection.commit()
            except Exception as exc:  # noqa: BLE001 - a write error is "not written"
                _log_failure("put", exc)
                self._rollback()
                return False
        return True

    def first_seen(self, path: str, time: datetime) -> datetime:
        """`path` 以前见过就返回记下的入库时间；没见过就记下 `time` 并返回它。出错时返回 `time`。"""
        with self._lock:
            if self._connection is None:
                return time
            try:
                self._connection.execute(
                    "INSERT OR IGNORE INTO first_seen (path, first_add_time) VALUES (?, ?)", (path, time.isoformat())
                )
                self._connection.commit()
                row = self._connection.execute(
                    "SELECT first_add_time FROM first_seen WHERE path = ?", (path,)
                ).fetchone()
                return time if row is None else datetime.fromisoformat(row[0])
            except Exception as exc:  # noqa: BLE001 - fall back to the time taken this time
                _log_failure("first_seen", exc)
                self._rollback()
                return time

    def close(self) -> None:
        with self._lock:
            connection, self._connection = self._connection, None
            if connection is None:
                return
            try:
                connection.close()
            except Exception as exc:  # noqa: BLE001
                _log_failure("close", exc)

    def _rollback(self) -> None:
        try:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.rollback()
        except Exception:  # noqa: BLE001
            pass


def remember(cache: JudgeCache | None, result: ChatResult, *, even_without_text: bool = False) -> bool:
    """调用方确认 `result` 这条回复被采用了之后调：按它的键写进缓存。

    没有缓存、结果本来就是从缓存来的、没有键（调用时没给缓存）、请求失败、没有文字时什么都不做（返回 False）。

    `even_without_text`（E3d，只能按名字传）：True 时没有文字也写，文字记成空串，命中时 `chat()` 返回的文字还是
    None，标记（`truncated` 等）照旧带回来；别的几条照旧不写。只有互链取舍“带思考的那一次写不完”这一处传它。"""
    if cache is None or result.from_cache or result.cache_key is None:
        return False
    usage = result.usage
    if usage.status != "ok" or (not result.text and not even_without_text):
        return False
    return cache.put(
        result.cache_key,
        CachedReply(
            text=result.text or None,
            flags=tuple(result.flags),
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            served_model=usage.served_model,
            system_fingerprint=usage.system_fingerprint,
            written_at=datetime.now(timezone.utc),
            call_id=usage.call_id,
        ),
    )


__all__ = ["CACHE_HIT_FLAG", "FILENAME", "CachedReply", "JudgeCache", "remember", "request_key"]
