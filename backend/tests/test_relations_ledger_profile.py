"""E0b：账本画像（eval/relations/ledger_profile.py）。

全部是编造的账本，写在临时目录里，不读 data/private/。手算过程见各用例的注释：

十二行 chat 账本（价格 m：输入 1 元、命中缓存 0.1 元、输出 4 元，每百万 token）：
成功 6 行，(输出千 token, 耗时秒) = (1,10) (2,20) (3,30) (4,40) (0.5,4) (4,60)；
失败 7 行：429 两次、HTTP 500 一次、超时一次、IncompleteRead 与 Remote end closed 各一次、其他一次。
"""
from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest

from app.relations.contracts import UsageRecord
from app.relations.ledger import Ledger

_SCRIPT = Path(__file__).resolve().parents[2] / "eval" / "relations" / "ledger_profile.py"
_spec = importlib.util.spec_from_file_location("relations_ledger_profile_under_test", _SCRIPT)
lp = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = lp  # dataclass 要从 sys.modules 找到模块
_spec.loader.exec_module(lp)

PRICES = {
    "models": {
        "m": {"input_per_mtok": 1.0, "cached_input_per_mtok": 0.1, "output_per_mtok": 4.0},
    }
}


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _row(call_id: str, **kw) -> UsageRecord:
    fields = dict(
        call_id=call_id,
        run_id="r",
        system="A1",
        kind="chat",
        new_note_key="n_secretkey",
        provider="p",
        model="m",
        prompt_version="v1",
        status="ok",
        started_at=_utc(2026, 6, 1, 2),
    )
    fields.update(kw)
    return UsageRecord(**fields)


def _ledger_rows() -> tuple[list[UsageRecord], list[UsageRecord]]:
    first = [
        # 周一北京 10:00，高峰
        _row("1", latency_ms=10000, input_tokens=1000, output_tokens=1000, reasoning_tokens=400,
             served_model="S1", system_fingerprint="f1", started_at=_utc(2026, 6, 1, 2)),
        # 周一北京 11:00，高峰
        _row("2", latency_ms=20000, input_tokens=1000, cached_input_tokens=900, output_tokens=2000,
             reasoning_tokens=1000, served_model="S1", system_fingerprint="f1", started_at=_utc(2026, 6, 1, 3)),
        # 周一北京 18:00 整，终点不含，空闲
        _row("3", latency_ms=30000, input_tokens=1000, cached_input_tokens=900, output_tokens=3000,
             reasoning_tokens=1500, served_model="S1", system_fingerprint="f2", started_at=_utc(2026, 6, 1, 10)),
        # 周六，空闲
        _row("4", latency_ms=40000, input_tokens=1000, output_tokens=4000, reasoning_tokens=2000,
             served_model="S1", system_fingerprint="f2", started_at=_utc(2026, 6, 6, 3)),
        _row("7", status="failed", latency_ms=500, error="HTTP Error 429: Too Many Requests"),
        _row("8", status="failed", latency_ms=500, error="HTTP Error 429: Too Many Requests"),
        _row("9", status="failed", latency_ms=500, error="HTTP Error 500: Internal Server Error"),
    ]
    second = [
        # 没有价格的模型、没有推理 / 服务方字段（老账本），周二北京 21:00，空闲
        _row("5", model="nop", system="A2", prompt_version="v2", latency_ms=4000, input_tokens=500,
             output_tokens=500, started_at=_utc(2026, 6, 2, 13)),
        # 被截断，周二北京 14:00 整，起点含，高峰
        _row("6", system="A2", prompt_version="v2", latency_ms=60000, input_tokens=2000,
             cached_input_tokens=1800, output_tokens=4000, flags=["truncated"], served_model="S2",
             started_at=_utc(2026, 6, 2, 6)),
        _row("10", status="failed", latency_ms=500, error="<urlopen error timed out>"),
        _row("11", status="failed", latency_ms=500, error="IncompleteRead(10 bytes read, 10 non-blank, 5 more expected)"),
        _row("12", status="failed", latency_ms=500, error="Remote end closed connection without response"),
        _row("13", status="failed", latency_ms=500, error="boom /vault/私密/笔记.md"),
        # 向量化的行不看
        _row("14", kind="embedding", system="index", prompt_version=None, latency_ms=999999, input_tokens=99999),
    ]
    return first, second


class FitLineTests(unittest.TestCase):
    def test_collinear_points_give_r2_one_and_exact_coefficients(self) -> None:
        fit = lp.fit_line([(1, 10), (2, 20), (3, 30), (4, 40)])
        self.assertAlmostEqual(fit.a, 0.0)
        self.assertAlmostEqual(fit.b, 10.0)
        self.assertAlmostEqual(fit.r2, 1.0)
        self.assertEqual(fit.n, 4)

    def test_collinear_with_intercept(self) -> None:
        fit = lp.fit_line([(0, 3), (1, 5), (5, 13)])  # y = 3 + 2x
        self.assertAlmostEqual(fit.a, 3.0)
        self.assertAlmostEqual(fit.b, 2.0)
        self.assertAlmostEqual(fit.r2, 1.0)

    def test_degenerate_inputs(self) -> None:
        self.assertIsNone(lp.fit_line([(1, 1)]))
        self.assertIsNone(lp.fit_line([(2, 1), (2, 5)]))  # x 全相同
        self.assertIsNone(lp.fit_line([(1, 7), (2, 7)]).r2)  # y 全相同，R² 无定义


class SmallHelpersTests(unittest.TestCase):
    def test_nearest_rank(self) -> None:
        values = [float(i) for i in range(1, 21)]
        self.assertEqual(lp.nearest_rank(values, 95), 19.0)  # ceil(0.95 × 20) = 19，不被浮点误差带到 20
        self.assertEqual(lp.nearest_rank(values, 50), 10.0)
        self.assertEqual(lp.nearest_rank([5.0], 95), 5.0)

    def test_is_peak_boundaries(self) -> None:
        self.assertTrue(lp.is_peak(_utc(2026, 6, 1, 1, 0)))  # 周一北京 9:00，起点含
        self.assertFalse(lp.is_peak(_utc(2026, 6, 1, 0, 59)))  # 北京 8:59
        self.assertFalse(lp.is_peak(_utc(2026, 6, 1, 4, 0)))  # 北京 12:00，终点不含
        self.assertFalse(lp.is_peak(_utc(2026, 6, 1, 5, 59)))  # 北京 13:59
        self.assertTrue(lp.is_peak(_utc(2026, 6, 1, 6, 0)))  # 北京 14:00
        self.assertFalse(lp.is_peak(_utc(2026, 6, 1, 10, 0)))  # 北京 18:00，无余量
        self.assertFalse(lp.is_peak(_utc(2026, 6, 6, 3, 0)))  # 周六
        self.assertTrue(lp.is_peak(datetime(2026, 6, 1, 2, 0)))  # 没带时区按 UTC

    def test_classify_failure(self) -> None:
        self.assertEqual(lp.classify_failure("HTTP Error 429: Too Many Requests"), ("http", "429"))
        self.assertEqual(lp.classify_failure("<urlopen error timed out>"), ("timeout", None))
        self.assertEqual(lp.classify_failure("TimeoutError"), ("timeout", None))
        self.assertEqual(lp.classify_failure("IncompleteRead(1 bytes read)"), ("disconnect", None))
        self.assertEqual(lp.classify_failure("Remote end closed connection without response"), ("disconnect", None))
        self.assertEqual(lp.classify_failure("???"), ("other", None))
        self.assertEqual(lp.classify_failure(None), ("other", None))


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        first, second = _ledger_rows()
        cls.result = lp.profile(first + second, PRICES)

    def test_counts_and_failure_categories(self) -> None:
        r = self.result
        self.assertEqual(r["chat_rows"], 13)  # embedding 行不算
        self.assertEqual((r["ok"], r["failed"]), (6, 7))
        self.assertEqual(r["failed_by_category"], {"http": 3, "timeout": 1, "disconnect": 2, "other": 1})
        self.assertEqual(r["failed_http_codes"], {"429": 2, "500": 1})
        self.assertEqual(r["failed_429"], 2)

    def test_truncated_share_of_ok_latency(self) -> None:
        # 成功耗时合计 10+20+30+40+4+60 = 164 秒；截断的那行 60 秒
        self.assertEqual(self.result["truncated_ok"], 1)
        self.assertAlmostEqual(self.result["truncated_latency_share"], 60 / 164)

    def test_latency_nearest_rank(self) -> None:
        # 排序 4 10 20 30 40 60，n=6：中位数第 3 个=20，p95 第 ceil(5.7)=6 个=60
        overall = self.result["latency_overall"]
        self.assertEqual((overall["n"], overall["median"], overall["p95"], overall["max"]), (6, 20.0, 60.0, 60.0))
        groups = self.result["latency_by_group"]
        # A1/v1：10 20 30 40，中位数第 2 个=20，p95 第 4 个=40；A2/v2：4 60，中位数第 1 个=4，p95 第 2 个=60
        self.assertEqual((groups["A1/v1"]["median"], groups["A1/v1"]["p95"], groups["A1/v1"]["max"]), (20.0, 40.0, 40.0))
        self.assertEqual((groups["A2/v2"]["median"], groups["A2/v2"]["p95"], groups["A2/v2"]["max"]), (4.0, 60.0, 60.0))
        self.assertEqual(list(groups), ["A1/v1", "A2/v2"])

    def test_fits(self) -> None:
        # 手算（最小二乘）：整体 6 个点 a≈-4.0743 b≈12.9963 R²≈0.8874
        fit = self.result["fit_all"]
        self.assertEqual(fit.n, 6)
        self.assertAlmostEqual(fit.a, -4.074349, places=5)
        self.assertAlmostEqual(fit.b, 12.996283, places=5)
        self.assertAlmostEqual(fit.r2, 0.887402, places=5)
        # 命中率 ≥ 0.8：第 2、3、6 行，(2,20) (3,30) (4,60)：b=20，a=-70/3，R²=12/13
        high = self.result["fit_high_cache"]
        self.assertEqual(high.n, 3)
        self.assertAlmostEqual(high.b, 20.0)
        self.assertAlmostEqual(high.a, -70 / 3)
        self.assertAlmostEqual(high.r2, 12 / 13)
        # 命中率 < 0.8：第 1、4、5 行，(1,10) (4,40) (0.5,4)
        low = self.result["fit_low_cache"]
        self.assertEqual(low.n, 3)
        self.assertAlmostEqual(low.b, 10.186047, places=5)
        self.assertAlmostEqual(low.a, -0.674419, places=5)
        self.assertAlmostEqual(low.r2, 0.999437, places=5)

    def test_reasoning_share_excludes_rows_without_field(self) -> None:
        # 有字段的 4 行：推理 400+1000+1500+2000=4900，输出 1000+2000+3000+4000=10000；没字段的 2 行输出 4500 不进分母
        r = self.result
        self.assertEqual((r["reasoning_rows_with"], r["reasoning_rows_without"]), (4, 2))
        self.assertAlmostEqual(r["reasoning_share"], 0.49)

    def test_cost_parts_and_unpriced(self) -> None:
        # 没命中的输入：1000+100+100+1000+200=2400；命中的输入：90+90+180=360；输出：4000+8000+12000+16000+16000=56000（单位 1e-6 元）
        parts = self.result["cost_parts"]
        self.assertAlmostEqual(parts["uncached_input"], 2400e-6)
        self.assertAlmostEqual(parts["cached_input"], 360e-6)
        self.assertAlmostEqual(parts["output"], 56000e-6)
        self.assertEqual(self.result["unpriced_calls"], 1)  # 第 5 行的 nop 没价格，不按 0 算

    def test_rates_split_by_peak(self) -> None:
        # 高峰：第 1、2、6 行 = 100、100、66.67 token/秒；空闲：第 3、4、5 行 = 100、100、125（第 3 行 18:00 整算空闲）
        self.assertEqual(len(self.result["rate_peak"]), 3)
        self.assertAlmostEqual(self.result["rate_peak"][0], 4000 / 60)
        self.assertEqual(self.result["rate_offpeak"], [100.0, 100.0, 125.0])
        self.assertEqual(self.result["rate_excluded"], 0)

    def test_served_model_and_fingerprint_counts(self) -> None:
        r = self.result
        self.assertEqual(r["served_models"], {"S1": 4, "S2": 1})
        self.assertEqual(r["served_models_missing"], 1)
        self.assertEqual(r["fingerprints"], {"f1": 2, "f2": 2})
        self.assertEqual(r["fingerprints_missing"], 2)

    def test_rows_without_rate_or_input_are_counted_not_zeroed(self) -> None:
        rows = [
            _row("a", latency_ms=1000, input_tokens=0, output_tokens=0),  # 没拿到用量
            _row("b", latency_ms=0, input_tokens=10, output_tokens=5),
        ]
        r = lp.profile(rows, PRICES)
        self.assertEqual(r["rate_excluded"], 2)
        self.assertEqual(r["n_no_input"], 1)
        self.assertEqual((r["n_high_cache"], r["n_low_cache"]), (0, 1))

    def test_cache_hit_rows_are_left_out_of_every_figure_and_counted_on_one_line(self) -> None:
        """【测】E4b1：有判断缓存命中行的账本，画像的各项数不受命中行影响（耗时、拟合、费用、速率、模型名……），
        命中的行单独报一行。命中行照 E4a 写：零 token、耗时几毫秒、带原来那次调用的标记再加 `cache_hit`。"""
        first, second = _ledger_rows()
        hits = [
            _row("h1", latency_ms=3, flags=["cache_hit"], cached_from="1", started_at=_utc(2026, 6, 1, 2)),
            _row("h2", latency_ms=1, flags=["truncated", "cache_hit"], cached_from="6", system="A2", prompt_version="v2"),
            _row("h3", latency_ms=2, model="nop", flags=["cache_hit"], cached_from="5", served_model="S9"),
        ]
        with_hits = lp.profile(first + hits[:2] + second + hits[2:], PRICES)
        self.assertEqual(with_hits["cache_hits"], 3)
        self.assertEqual(self.result["cache_hits"], 0)
        self.assertEqual(
            {key: value for key, value in with_hits.items() if key != "cache_hits"},
            {key: value for key, value in self.result.items() if key != "cache_hits"},
        )
        rows = len(first) + len(second)
        base_lines = lp.render(self.result, 2, rows)
        hit_lines = lp.render(with_hits, 2, rows + 3)
        self.assertEqual(hit_lines[0], "账本 2 份，共 17 行，其中 chat 行 16；同一个 call_id 重复的 0 行已去掉，按 13 行统计")
        self.assertEqual(hit_lines[1], "判断缓存命中的 3 行（没有发请求，耗时接近 0）不在这 13 行里，下面的统计都不含它们")
        self.assertEqual(hit_lines[2:], base_lines[1:])

    def test_without_cache_hit_rows_there_is_no_extra_line(self) -> None:
        """【测】没有命中行的账本：输出和改之前一样（第一行之后直接是空行和第一节，没有多出的那一行）。"""
        lines = lp.render(self.result, 2, 14)
        self.assertEqual(lines[0], "账本 2 份，共 14 行，其中 chat 行 13；同一个 call_id 重复的 0 行已去掉，按 13 行统计")
        self.assertEqual(lines[1:3], ["", "一、调用数"])
        self.assertNotIn("判断缓存", "\n".join(lines))

    def test_empty_ledger(self) -> None:
        r = lp.profile([], PRICES)
        self.assertIsNone(r["latency_overall"])
        self.assertIsNone(r["truncated_latency_share"])
        self.assertIsNone(r["reasoning_share"])
        self.assertIsNone(r["fit_all"])
        lines = lp.render(r, 0, 0)  # 不应抛错
        self.assertTrue(any("没有成功调用" in line for line in lines))


class CliTests(unittest.TestCase):
    def _write(self, root: Path) -> None:
        first, second = _ledger_rows()
        for row in first:
            Ledger(root / "a" / "ledger.jsonl").append(row)
        for row in second:
            Ledger(root / "b" / "sub" / "ledger.jsonl").append(row)
        # 名字不是 ledger.jsonl 的不读
        Ledger(root / "a" / "other.jsonl").append(_row("zz", latency_ms=777000))
        (root / "prices.json").write_text(
            '{"models": {"m": {"input_per_mtok": 1.0, "cached_input_per_mtok": 0.1, "output_per_mtok": 4.0}}}',
            encoding="utf-8",
        )

    def test_directory_is_searched_recursively_and_output_is_numbers_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root)
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = lp.main(["--ledger", str(root), str(root / "a" / "ledger.jsonl"), "--prices", str(root / "prices.json")])
            text = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("账本 2 份，共 14 行，其中 chat 行 13；同一个 call_id 重复的 0 行已去掉，按 13 行统计", text)  # 重复给的文件只读一次
        self.assertIn("成功 6，失败 7", text)
        self.assertIn("其中 429：2", text)
        self.assertIn("HTTP 状态码 3，超时 1，连接断开 2，其他 1", text)
        self.assertIn("推理 ÷ 输出 = 49.00%", text)
        self.assertIn("没有价格、未计入的调用：1", text)
        # 不泄漏：笔记键、错误原文里的路径、临时目录路径
        for secret in ("n_secretkey", "私密", "笔记.md", tmp, "777"):
            self.assertNotIn(secret, text)

    def test_duplicate_call_ids_across_ledgers_counted_once(self) -> None:
        first, second = _ledger_rows()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root)
            # 第三份账本：原样抄了第 1、2 行（同 call_id，查证的运行就是这样抄上游的行）
            for row in first[:2]:
                Ledger(root / "c" / "ledger.jsonl").append(row)
            def run(*paths: Path) -> list[str]:
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    lp.main(["--ledger", *map(str, paths), "--prices", str(root / "prices.json")])
                return buffer.getvalue().splitlines()
            base = run(root / "a", root / "b")
            dup = run(root / "a", root / "b", root / "c")
        self.assertEqual(dup[0], "账本 3 份，共 16 行，其中 chat 行 15；同一个 call_id 重复的 2 行已去掉，按 13 行统计")
        self.assertEqual(dup[1:], base[1:])  # 除第一行外和只给两份时完全相同

    def test_dedupe_keeps_first_and_empty_call_id(self) -> None:
        a = _row("x", latency_ms=1000)
        b = _row("x", latency_ms=9000)
        c = _row("", latency_ms=1)
        d = _row("", latency_ms=2)
        e = _row("y", kind="embedding", system="index", prompt_version=None)
        kept, dups = lp.dedupe_by_call_id([a, b, c, d, e])
        self.assertEqual([r.latency_ms for r in kept], [1000, 1, 2])  # 留第一次出现的；空 call_id 不去重
        self.assertEqual(dups, 1)

    def test_missing_path_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                lp.find_ledgers([Path(tmp) / "nope"])


if __name__ == "__main__":
    unittest.main()
