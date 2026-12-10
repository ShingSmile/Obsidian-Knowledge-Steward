"""Tests for T03: the cost ledger (backend/app/relations/ledger.py).

No network calls here at all (the ledger only ever reads/writes local
JSONL and a local price-table JSON file); tests use
``tempfile.TemporaryDirectory()`` the same way
``test_relations_manifest.py`` does for its on-disk fixtures.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest

from app.relations.contracts import UsageRecord
from app.relations.ledger import Ledger, cost_of, load_prices, record_embedding_usage, summarize


def _record(
    *,
    model: str = "priced-model",
    kind: str = "chat",
    system: str = "B",
    new_note_key: str | None = "note-1",
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    status: str = "ok",
) -> UsageRecord:
    return UsageRecord(
        call_id=f"call-{id(object())}",
        run_id="r1",
        system=system,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        new_note_key=new_note_key,
        provider="deepseek",
        model=model,
        prompt_version="v1",
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        latency_ms=100,
        status=status,  # type: ignore[arg-type]
        started_at=datetime.now(timezone.utc),
    )


# Contribution factors chosen so each bucket's cost is an easy-to-verify
# integer-or-exact-decimal multiple of its token count: input tokens cost
# 1 CNY each, cached-input tokens cost 0.5 CNY each, output tokens cost 2
# CNY each (all expressed as *_per_mtok, i.e. price per 1e6 tokens).
_PRICES: dict[str, object] = {
    "version": "test",
    "currency": "CNY",
    "models": {
        "priced-model": {
            "input_per_mtok": 1_000_000,
            "cached_input_per_mtok": 500_000,
            "output_per_mtok": 2_000_000,
            "source_url": None,
            "checked_at": None,
        },
        "half-priced-model": {
            "input_per_mtok": 1_000_000,
            "cached_input_per_mtok": None,
            "output_per_mtok": 2_000_000,
            "source_url": None,
            "checked_at": None,
        },
    },
}


class LedgerAppendRecordsTests(unittest.TestCase):
    def test_records_returns_empty_list_when_file_does_not_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "nonexistent.jsonl")
            self.assertEqual(ledger.records(), [])

    def test_append_then_records_round_trips_one_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            record = _record(input_tokens=42)

            ledger.append(record)

            loaded = ledger.records()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].call_id, record.call_id)
            self.assertEqual(loaded[0].input_tokens, 42)

    def test_append_multiple_times_preserves_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            first = _record(new_note_key="note-1")
            second = _record(new_note_key="note-2")

            ledger.append(first)
            ledger.append(second)

            loaded = ledger.records()
            self.assertEqual([row.new_note_key for row in loaded], ["note-1", "note-2"])

    def test_append_creates_parent_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "nested" / "dir" / "ledger.jsonl")
            ledger.append(_record())
            self.assertTrue(ledger.path.exists())


class LedgerServedFieldsTests(unittest.TestCase):
    """E0: ``reasoning_tokens`` / ``served_model`` / ``system_fingerprint`` are
    optional; ledgers written before them still read, and rows without them
    are written back unchanged. All values are made up."""

    # One chat row and one embedding row exactly as the pre-E0 code wrote them.
    OLD_LINES = (
        '{"call_id":"c-old-1","run_id":"job_0123456789ab","system":"B","kind":"chat","new_note_key":"a.md",'
        '"provider":"deepseek","model":"deepseek-flash","prompt_version":"b_v2","input_tokens":1200,'
        '"cached_input_tokens":800,"output_tokens":300,"latency_ms":4100,"status":"ok","error":null,'
        '"started_at":"2026-12-09T08:00:00Z","flags":[]}',
        '{"call_id":"c-old-2","run_id":"job_0123456789ab","system":"index","kind":"embedding",'
        '"new_note_key":null,"provider":"siliconflow","model":"BAAI/bge-m3","prompt_version":null,'
        '"input_tokens":64,"cached_input_tokens":0,"output_tokens":0,"latency_ms":350,"status":"failed",'
        '"error":"http_429","started_at":"2026-12-09T08:00:01Z","flags":[]}',
    )

    def test_old_ledger_reads_with_the_three_fields_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            path.write_text("\n".join(self.OLD_LINES) + "\n", encoding="utf-8")
            records = Ledger(path).records()
        self.assertEqual([record.call_id for record in records], ["c-old-1", "c-old-2"])
        for record in records:
            self.assertIsNone(record.reasoning_tokens)
            self.assertIsNone(record.served_model)
            self.assertIsNone(record.system_fingerprint)
        self.assertEqual(records[0].output_tokens, 300)

    def test_old_rows_are_appended_back_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "ledger.jsonl"
            source.write_text("\n".join(self.OLD_LINES) + "\n", encoding="utf-8")
            copy = Ledger(Path(tmp) / "copy.jsonl")
            for record in Ledger(source).records():
                copy.append(record)
            self.assertEqual(copy.path.read_bytes(), source.read_bytes())

    def test_set_fields_round_trip_and_do_not_change_cost(self) -> None:
        plain = _record(input_tokens=1000, cached_input_tokens=400, output_tokens=200)
        served = plain.model_copy(
            update={"reasoning_tokens": 150, "served_model": "deepseek-flash", "system_fingerprint": "fp_x"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            ledger.append(served)
            loaded = ledger.records()[0]
        self.assertEqual(loaded, served)
        self.assertEqual(cost_of(served, _PRICES), cost_of(plain, _PRICES))


class LoadPricesTests(unittest.TestCase):
    def test_reads_json_file_as_is(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prices.json"
            path.write_text(json.dumps(_PRICES), encoding="utf-8")

            loaded = load_prices(path)

            self.assertEqual(loaded, _PRICES)

    def test_real_price_table_cites_a_source_for_every_filled_price(self) -> None:
        table_path = (
            Path(__file__).resolve().parents[2] / "eval" / "relations" / "prices.json"
        )
        if not table_path.exists():
            self.skipTest("eval/relations/prices.json not present")

        loaded = load_prices(table_path)

        self.assertIsInstance(loaded["version"], str)
        self.assertEqual(loaded["currency"], "CNY")
        self.assertIsInstance(loaded["models"], dict)
        price_keys = ("input_per_mtok", "cached_input_per_mtok", "output_per_mtok")
        for model_name, model_price in loaded["models"].items():
            for key in price_keys + ("source_url", "checked_at"):
                self.assertIn(key, model_price, model_name)
            if any(model_price[key] is not None for key in price_keys):
                # A price that cannot be traced back to an official page must not be used.
                self.assertTrue(model_price["source_url"], model_name)
                self.assertTrue(model_price["checked_at"], model_name)


class CostOfTests(unittest.TestCase):
    def test_fully_priced_model_computes_expected_cost(self) -> None:
        record = _record(model="priced-model", input_tokens=100, cached_input_tokens=30, output_tokens=10)

        # (100-30)*1 + 30*0.5 + 10*2 = 70 + 15 + 20 = 105.0
        self.assertEqual(cost_of(record, _PRICES), 105.0)

    def test_zero_token_record_costs_zero(self) -> None:
        record = _record(model="priced-model", input_tokens=0, cached_input_tokens=0, output_tokens=0)
        self.assertEqual(cost_of(record, _PRICES), 0.0)

    def test_model_missing_from_prices_returns_none(self) -> None:
        record = _record(model="unknown-model", input_tokens=100, output_tokens=10)
        self.assertIsNone(cost_of(record, _PRICES))

    def test_model_with_any_null_price_field_returns_none_even_if_that_bucket_is_unused(self) -> None:
        """half-priced-model has cached_input_per_mtok=null; even a call that
        never caches (cached_input_tokens=0) must still come back unpriced,
        because a model missing ANY price field is simply not fully priced
        yet -- cost_of does not assume "0 tokens means the missing price
        doesn't matter"."""
        record = _record(model="half-priced-model", input_tokens=100, cached_input_tokens=0, output_tokens=10)
        self.assertIsNone(cost_of(record, _PRICES))

    def test_prices_without_a_models_key_returns_none(self) -> None:
        record = _record(model="priced-model", input_tokens=10)
        self.assertIsNone(cost_of(record, {"version": "unset", "currency": "CNY"}))


class SummarizeTests(unittest.TestCase):
    """Acceptance point 4: hand-calculated per-note mean/p50/p95/cost-per-100,
    and unpriced calls counted separately rather than averaged in as 0.

    Hand calculation (contribution factors from ``_PRICES`` above: input=1
    CNY/token, output=2 CNY/token; cached is unused here, see CostOfTests
    for cached math):
      - note-a: 1 call,  input=1, output=0            -> cost 1.0
      - note-b: 1 call,  input=0, output=1             -> cost 2.0
      - note-c: 2 calls, (input=1,output=0)+(input=0,output=1) -> cost 1.0+2.0 = 3.0
      - note-d: 1 call on "mystery-model" (not in the price table) -> unpriced
      - one more call, kind="embedding"/system="index" -> excluded by the
        default kinds=("chat",) filter entirely (not even unpriced-counted)

    Per-note costs = {1.0, 2.0, 3.0} -> mean 2.0, p50 (median) 2.0,
    p95 (nearest-rank, ceil(0.95*3)=3rd of 3) 3.0, cost_per_100_notes 200.0.
    total_cost = 1+2+1+2 = 6.0 across the 4 priced calls; priced_call_count=4,
    unpriced_call_count=1, call_count=5 (chat only), note_count=3.
    """

    def _records(self) -> list[UsageRecord]:
        return [
            _record(new_note_key="note-a", input_tokens=1, output_tokens=0),
            _record(new_note_key="note-b", input_tokens=0, output_tokens=1),
            _record(new_note_key="note-c", input_tokens=1, output_tokens=0),
            _record(new_note_key="note-c", input_tokens=0, output_tokens=1),
            _record(model="mystery-model", new_note_key="note-d", input_tokens=999, output_tokens=999),
            _record(
                kind="embedding",
                system="index",
                new_note_key=None,
                input_tokens=123_456,
                output_tokens=0,
            ),
        ]

    def test_hand_calculated_example_matches(self) -> None:
        result = summarize(self._records(), _PRICES)

        self.assertEqual(result["kinds"], ["chat"])
        self.assertEqual(result["call_count"], 5)
        self.assertEqual(result["priced_call_count"], 4)
        self.assertEqual(result["unpriced_call_count"], 1)
        self.assertEqual(result["note_count"], 3)
        self.assertEqual(result["total_cost"], 6.0)
        self.assertEqual(result["mean_cost_per_note"], 2.0)
        self.assertEqual(result["p50_cost_per_note"], 2.0)
        self.assertEqual(result["p95_cost_per_note"], 3.0)
        self.assertEqual(result["cost_per_100_notes"], 200.0)

    def test_unpriced_call_is_not_averaged_in_as_zero(self) -> None:
        """If the unpriced note-d call were (wrongly) treated as costing 0
        and folded into the per-note distribution, mean_cost_per_note would
        drop to (1+2+3+0)/4 = 1.5 and note_count would read 4. Neither
        happens: the unpriced call is excluded, not zeroed."""
        result = summarize(self._records(), _PRICES)

        self.assertNotEqual(result["note_count"], 4)
        self.assertNotEqual(result["mean_cost_per_note"], 1.5)

    def test_embedding_kind_is_excluded_by_default_and_can_be_opted_in(self) -> None:
        records = self._records()

        chat_only = summarize(records, _PRICES)
        self.assertEqual(chat_only["call_count"], 5)

        including_index = summarize(records, _PRICES, kinds=("chat", "embedding"))
        self.assertEqual(including_index["call_count"], 6)
        # The embedding record has new_note_key=None, so it still cannot
        # join the per-note distribution even when its kind is included.
        self.assertEqual(including_index["note_count"], 3)

    def test_empty_records_yields_zeroed_summary_without_crashing(self) -> None:
        result = summarize([], _PRICES)

        self.assertEqual(result["call_count"], 0)
        self.assertEqual(result["note_count"], 0)
        self.assertEqual(result["mean_cost_per_note"], 0.0)
        self.assertEqual(result["p50_cost_per_note"], 0.0)
        self.assertEqual(result["p95_cost_per_note"], 0.0)
        self.assertEqual(result["cost_per_100_notes"], 0.0)

    def test_all_unpriced_yields_zero_cost_figures_with_unpriced_count_set(self) -> None:
        records = [_record(model="mystery-model", new_note_key="note-x", input_tokens=5)]

        result = summarize(records, _PRICES)

        self.assertEqual(result["call_count"], 1)
        self.assertEqual(result["unpriced_call_count"], 1)
        self.assertEqual(result["priced_call_count"], 0)
        self.assertEqual(result["note_count"], 0)
        self.assertEqual(result["mean_cost_per_note"], 0.0)


class RecordEmbeddingUsageTests(unittest.TestCase):
    def test_system_is_always_index_and_kind_is_always_embedding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")

            record = record_embedding_usage(
                ledger,
                run_id="r1",
                provider="siliconflow",
                model="BAAI/bge-m3",
                input_tokens=256,
                latency_ms=120,
                status="ok",
            )

            self.assertEqual(record.system, "index")
            self.assertEqual(record.kind, "embedding")
            self.assertEqual(record.input_tokens, 256)
            self.assertEqual(record.cached_input_tokens, 0)
            self.assertEqual(record.output_tokens, 0)
            self.assertIsNone(record.new_note_key)
            self.assertEqual(ledger.records(), [record])

    def test_new_note_key_is_carried_through_when_given(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")

            record = record_embedding_usage(
                ledger,
                run_id="r1",
                provider="siliconflow",
                model="BAAI/bge-m3",
                input_tokens=64,
                latency_ms=50,
                status="ok",
                new_note_key="note-9",
            )

            self.assertEqual(record.new_note_key, "note-9")

    def test_failed_status_carries_the_error_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")

            record = record_embedding_usage(
                ledger,
                run_id="r1",
                provider="siliconflow",
                model="BAAI/bge-m3",
                input_tokens=0,
                latency_ms=30,
                status="failed",
                error="connection refused",
            )

            self.assertEqual(record.status, "failed")
            self.assertEqual(record.error, "connection refused")

    def test_flags_default_to_empty_and_can_be_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")

            default_record = record_embedding_usage(
                ledger, run_id="r1", provider="p", model="m", input_tokens=1, latency_ms=1, status="ok"
            )
            flagged_record = record_embedding_usage(
                ledger,
                run_id="r1",
                provider="p",
                model="m",
                input_tokens=1,
                latency_ms=1,
                status="ok",
                flags=["usage_missing"],
            )

            self.assertEqual(default_record.flags, [])
            self.assertEqual(flagged_record.flags, ["usage_missing"])

    def test_started_at_is_back_computed_from_latency_ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            before = datetime.now(timezone.utc)

            record = record_embedding_usage(
                ledger, run_id="r1", provider="p", model="m", input_tokens=1, latency_ms=5000, status="ok"
            )

            # started_at should be ~5s before "now"; allow generous slack
            # for test-runner scheduling jitter without the assertion going
            # meaningless.
            expected_started_at = before - timedelta(milliseconds=5000)
            self.assertLess(abs((record.started_at - expected_started_at).total_seconds()), 2.0)



class LedgerConcurrentAppendTests(unittest.TestCase):
    """E2: the live analysis judges a note's sections on several threads that
    all append to one ledger; every row must still come out whole."""

    def test_twenty_threads_of_fifty_long_rows_read_back_as_one_thousand_whole_rows(self) -> None:
        threads_n, rows_n = 20, 50
        long_error = "x" * 20000  # far longer than one buffered write
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            start = threading.Barrier(threads_n)

            def append_rows(thread_index: int) -> None:
                start.wait()
                for row_index in range(rows_n):
                    record = _record(new_note_key=f"t{thread_index}-r{row_index}", status="failed")
                    ledger.append(record.model_copy(update={"error": long_error}))

            threads = [threading.Thread(target=append_rows, args=(index,)) for index in range(threads_n)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            lines = ledger.path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), threads_n * rows_n)
            for line in lines:
                self.assertEqual(json.loads(line)["error"], long_error)
            loaded = ledger.records()
        self.assertEqual(
            sorted(row.new_note_key for row in loaded),
            sorted(f"t{t}-r{r}" for t in range(threads_n) for r in range(rows_n)),
        )


if __name__ == "__main__":
    unittest.main()
