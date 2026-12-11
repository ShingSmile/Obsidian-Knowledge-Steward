"""E4a：判断缓存本体（`app.relations.judge_cache`）。

不调模型：`remember` 用手搭的 `ChatResult`；`chat()` 怎么先查缓存在 `test_relations_llm.py` 里测。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from app.relations.contracts import UsageRecord
from app.relations.judge_cache import (
    CACHE_HIT_FLAG,
    FILENAME,
    CachedReply,
    JudgeCache,
    remember,
    request_key,
)
from app.relations.llm import ChatResult

T0 = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
SECRET = "笔记里的原文：春天播种"


def _reply(text: str = "回复", *, written_at: datetime = T0, call_id: str = "call-1", **extra: object) -> CachedReply:
    fields: dict[str, object] = dict(
        text=text,
        flags=("truncated",),
        input_tokens=100,
        cached_input_tokens=40,
        output_tokens=20,
        reasoning_tokens=7,
        served_model="served-model",
        system_fingerprint="fp_1",
        written_at=written_at,
        call_id=call_id,
    )
    fields.update(extra)
    return CachedReply(**fields)  # type: ignore[arg-type]


def _usage(**overrides: object) -> UsageRecord:
    fields: dict[str, object] = dict(
        call_id="call-9", run_id="r1", system="B", kind="chat", new_note_key="n1", provider="p", model="m",
        prompt_version="b_v3", input_tokens=100, cached_input_tokens=40, output_tokens=20, latency_ms=5,
        status="ok", started_at=T0, flags=[], reasoning_tokens=3, served_model="served", system_fingerprint="fp_9",
    )
    fields.update(overrides)
    return UsageRecord(**fields)  # type: ignore[arg-type]


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "live" / FILENAME

    def open(self) -> JudgeCache:
        cache = JudgeCache(self.path)
        self.addCleanup(cache.close)
        return cache


class RequestKeyTests(unittest.TestCase):
    def test_key_is_sha256_of_url_newline_body(self) -> None:
        url, body = "https://chat.invalid/v1/chat/completions", '{"model": "m", "messages": []}'.encode("utf-8")
        self.assertEqual(request_key(url, body), hashlib.sha256(url.encode("utf-8") + b"\n" + body).hexdigest())
        self.assertNotEqual(request_key(url, body), request_key(url + "x", body))
        self.assertNotEqual(request_key(url, body), request_key(url, body + b" "))
        self.assertEqual(FILENAME, "judge_cache.sqlite3")
        self.assertEqual(CACHE_HIT_FLAG, "cache_hit")


class PutGetTests(_Base):
    def test_put_then_get_returns_every_field(self) -> None:
        cache = self.open()
        self.assertIsNone(cache.get("k"))
        self.assertTrue(cache.put("k", _reply()))
        self.assertEqual(cache.get("k"), _reply())
        self.assertTrue(self.path.is_file())

    def test_optional_fields_may_be_empty(self) -> None:
        cache = self.open()
        reply = _reply(flags=(), reasoning_tokens=None, served_model=None, system_fingerprint=None)
        cache.put("k", reply)
        self.assertEqual(cache.get("k"), reply)

    def test_same_key_is_overwritten(self) -> None:
        cache = self.open()
        cache.put("k", _reply("旧的", call_id="old"))
        cache.put("k", _reply("新的", call_id="new"))
        self.assertEqual((cache.get("k").text, cache.get("k").call_id), ("新的", "new"))
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reply").fetchone()[0], 1)

    def test_not_before_hides_entries_written_earlier(self) -> None:
        cache = self.open()
        cache.put("k", _reply(written_at=T0))
        self.assertIsNotNone(cache.get("k", not_before=T0 - timedelta(seconds=1)))
        self.assertIsNotNone(cache.get("k", not_before=T0))  # written at that very moment still counts
        self.assertIsNone(cache.get("k", not_before=T0 + timedelta(microseconds=1)))
        # A naive moment is read as UTC; another time zone is converted.
        self.assertIsNone(cache.get("k", not_before=datetime(2026, 12, 11, 9, 0)))
        self.assertIsNotNone(cache.get("k", not_before=datetime(2026, 12, 11, 15, 0, tzinfo=timezone(timedelta(hours=8)))))

    def test_put_is_committed_before_it_returns(self) -> None:
        cache = self.open()
        cache.put("k", _reply())
        # Another connection (another process, after a crash) sees it at once.
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT text FROM reply WHERE key = 'k'").fetchone(), ("回复",))
        other = JudgeCache(self.path)
        self.addCleanup(other.close)
        self.assertEqual(other.get("k"), _reply())

    def test_close_is_idempotent_and_a_closed_cache_is_a_miss(self) -> None:
        cache = self.open()
        cache.put("k", _reply())
        cache.close()
        cache.close()
        self.assertIsNone(cache.get("k"))
        self.assertFalse(cache.put("k2", _reply()))


class FirstSeenTests(_Base):
    def test_first_time_is_recorded_and_returned_later(self) -> None:
        cache = self.open()
        first = datetime.fromtimestamp(1_700_000_000.25, tz=timezone.utc)
        later = datetime.fromtimestamp(1_800_000_000, tz=timezone.utc)
        self.assertEqual(cache.first_seen("旧/甲.md", first), first)
        seen = cache.first_seen("旧/甲.md", later)
        self.assertEqual(seen, first)
        self.assertEqual(seen.isoformat(), first.isoformat())  # what the request shows is unchanged
        self.assertEqual(cache.first_seen("旧/乙.md", later), later)  # another path (a rename too) is new
        reopened = JudgeCache(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.first_seen("旧/甲.md", later), first)


class ThreadTests(_Base):
    def test_concurrent_put_and_get_lose_nothing_and_raise_nothing(self) -> None:
        """【测】多个线程同时 put / get 不丢、不抛。"""
        cache = self.open()
        errors: list[BaseException] = []
        start = threading.Barrier(8)

        def work(worker: int) -> None:
            try:
                start.wait()
                for index in range(40):
                    key = f"w{worker}-{index}"
                    self.assertTrue(cache.put(key, _reply(f"{worker}:{index}", call_id=key)))
                    self.assertEqual(cache.get(key).text, f"{worker}:{index}")
                    cache.get(f"w{(worker + 1) % 8}-{index}")  # read what another thread may be writing
                    cache.first_seen(f"笔记{index}.md", T0 + timedelta(seconds=worker))
            except BaseException as exc:  # noqa: BLE001 - collected and reported below
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(worker,)) for worker in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        for worker in range(8):
            for index in range(40):
                self.assertEqual(cache.get(f"w{worker}-{index}").call_id, f"w{worker}-{index}")
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reply").fetchone()[0], 320)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM first_seen").fetchone()[0], 40)


class BrokenFileTests(_Base):
    def test_a_file_that_is_not_a_database_is_a_miss_and_nothing_raises(self) -> None:
        """【测】文件是坏的：打不开不抛；查就是没命中、写就是没写成、入库时间用这次取到的；日志只有异常类名。"""
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"this is not a sqlite file " * 100)
        with self.assertLogs("app.relations.judge_cache", level="WARNING") as logs:
            cache = self.open()
            self.assertIsNone(cache.get("key-abc"))
            self.assertFalse(cache.put("key-abc", _reply(SECRET)))
            self.assertEqual(cache.first_seen("旧/甲.md", T0), T0)
        self.assertEqual(len(logs.output), 1)  # opening failed once; later calls are quiet misses
        self.assertIn("DatabaseError", logs.output[0])
        for line in logs.output:
            self.assertNotIn("key-abc", line)
            self.assertNotIn("春天播种", line)
        self.assertEqual(self.path.read_bytes(), b"this is not a sqlite file " * 100)  # left as it was

    def test_errors_after_opening_are_misses_too(self) -> None:
        cache = self.open()
        cache.put("k", _reply())
        with sqlite3.connect(self.path) as connection:
            connection.execute("DROP TABLE reply")
            connection.execute("DROP TABLE first_seen")
        with self.assertLogs("app.relations.judge_cache", level="WARNING") as logs:
            self.assertIsNone(cache.get("k"))
            self.assertFalse(cache.put("k", _reply(SECRET)))
            self.assertEqual(cache.first_seen("旧/甲.md", T0), T0)
        self.assertEqual(len(logs.output), 3)
        self.assertTrue(all(line.endswith("OperationalError") for line in logs.output))
        self.assertFalse(any(SECRET in line or "'k'" in line for line in logs.output))

    def test_a_directory_in_the_way_is_a_miss(self) -> None:
        self.path.mkdir(parents=True)
        with self.assertLogs("app.relations.judge_cache", level="WARNING"):
            cache = self.open()
        self.assertIsNone(cache.get("k"))
        self.assertFalse(cache.put("k", _reply()))


class RememberTests(_Base):
    def result(self, **overrides: object) -> ChatResult:
        fields: dict[str, object] = dict(text="合格的回复", usage=_usage(), flags=["truncated"], cache_key="key-1")
        fields.update(overrides)
        return ChatResult(**fields)  # type: ignore[arg-type]

    def test_an_accepted_reply_is_written_with_its_flags_usage_and_call_id(self) -> None:
        cache = self.open()
        before = datetime.now(timezone.utc)
        self.assertTrue(remember(cache, self.result()))
        stored = cache.get("key-1")
        self.assertEqual(
            (stored.text, stored.flags, stored.input_tokens, stored.cached_input_tokens, stored.output_tokens,
             stored.reasoning_tokens, stored.served_model, stored.system_fingerprint, stored.call_id),
            ("合格的回复", ("truncated",), 100, 40, 20, 3, "served", "fp_9", "call-9"),
        )
        self.assertGreaterEqual(stored.written_at, before)
        self.assertLessEqual(stored.written_at, datetime.now(timezone.utc))

    def test_nothing_is_written_in_the_five_cases(self) -> None:
        """【测】（E3d）不带 `even_without_text` 时，没有文字的结果仍然不写（现有行为）。"""
        cache = self.open()
        cases = {
            "no cache": (None, self.result()),
            "came from the cache": (cache, self.result(from_cache=True)),
            "no key (called without a cache)": (cache, self.result(cache_key=None)),
            "request failed": (cache, self.result(usage=_usage(status="failed", error="HTTP Error 500"))),
            "no text": (cache, self.result(text=None)),
            "empty text": (cache, self.result(text="")),
        }
        for name, (target, result) in cases.items():
            with self.subTest(case=name):
                self.assertFalse(remember(target, result))
        self.assertIsNone(cache.get("key-1"))

    def test_even_without_text_writes_a_reply_with_no_text_and_gives_it_back_as_none(self) -> None:
        """E3d：`even_without_text=True` 时没有文字的回复也写：表里文字是空串，读回来是 None，标记（truncated）、用量、
        调用号照旧。有文字的照常写。别的几条（没有缓存、从缓存来的、没有键、请求失败）照旧不写。只能按名字传。"""
        cache = self.open()
        self.assertTrue(remember(cache, self.result(text=None), even_without_text=True))
        stored = cache.get("key-1")
        self.assertEqual(
            (stored.text, stored.flags, stored.input_tokens, stored.output_tokens, stored.reasoning_tokens, stored.call_id),
            (None, ("truncated",), 100, 20, 3, "call-9"),
        )
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT text FROM reply WHERE key = 'key-1'").fetchone(), ("",))
        self.assertTrue(remember(cache, self.result(text="写了一半", cache_key="key-2"), even_without_text=True))
        self.assertEqual(cache.get("key-2").text, "写了一半")
        cases = {
            "no cache": (None, self.result(text=None, cache_key="key-3")),
            "came from the cache": (cache, self.result(text=None, cache_key="key-3", from_cache=True)),
            "no key (called without a cache)": (cache, self.result(text=None, cache_key=None)),
            "request failed": (
                cache, self.result(text=None, cache_key="key-3", usage=_usage(status="failed", error="HTTP Error 500"))
            ),
        }
        for name, (target, result) in cases.items():
            with self.subTest(case=name):
                self.assertFalse(remember(target, result, even_without_text=True))
        self.assertIsNone(cache.get("key-3"))
        with self.assertRaises(TypeError):
            remember(cache, self.result(text=None, cache_key="key-3"), True)  # type: ignore[misc]
        self.assertIsNone(cache.get("key-3"))


if __name__ == "__main__":
    unittest.main()
