"""盘后对照只用合成行情，不读取个人库或请求外部服务。"""
from contextlib import closing, redirect_stdout
from datetime import timedelta
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import hithink_observation as obs
from test_provider_hithink import NOW, fake, ms, th


def trading_days(clock):
    days = (clock - timedelta(days=i) for i in reversed(range(31)))
    return [d.date().isoformat() for d in days if d.weekday() < 5]


def fake_source(path, params, clock=NOW):
    if "calendar" in path:
        return dict(item=[dict(date=d.replace("-", ""), date_ms=ms(d)) for d in trading_days(clock)])
    codes = (params.get("thscodes") or params["thscode"]).split(",")
    if "historical" in path:
        return dict(interval="1d", adjust="none", item=[
            dict(thscode=c, item=[dict(date_ms=ms(str(clock.date())), close_price=42, volume=31)])
            for c in reversed(codes)])
    with patch("test_provider_hithink.CODES", codes):
        data = fake(path, params)
    data["timestamp"] = ms(f"{clock.date()}T15:00:01")
    if "prices" in path:
        for item in data["item"]:
            item["last_price"] = 42
    return data


def quotes(codes, clock=NOW):
    return {code: dict(code=code, price=42, quote_at=f"{clock.date()} 15:02:00",
                       trade_date=str(clock.date()), source="tencent", tradable=True) for code in codes}


def collect(clock=NOW):
    return obs.observe(lambda p, q: fake_source(p, q, clock), lambda c: quotes(c, clock), clock=lambda: clock)


class ObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / obs.FILENAME

    def test_full_sample_budget_order_units_and_coverage(self):
        calls = []

        def request(path, params):
            calls.append(path)
            if "historical" in path or "financials" in path:
                self.assertEqual(len(params["thscodes"].split(",")), 10)
            if "historical" in path:
                self.assertEqual((params["adjust"], params["interval"]), ("none", "1d"))
                self.assertEqual(params["start"], ms("2026-12-16"))
            return fake_source(path, params)

        result = obs.observe(request, quotes, clock=lambda: NOW)
        self.assertEqual((result["planned"], result["succeeded"], len(calls)), (16, 16, 16))
        self.assertEqual(len(set(obs.CODES)), 30)
        self.assertFalse(any("notice" in path for path in calls))
        self.assertEqual([s["code"] for s in result["rows"]], obs.CODES)
        self.assertEqual(obs._stats(result["rows"]), dict(
            matched=30, different=0, conflict=0, snapshot_missing=0, missing=0, expected=30, complete=30, mixed=30))
        self.assertEqual(result["rows"][-1]["verification"]["reference_fen"], 4200)

    def test_agreement_requires_trade_date_valid_clock_and_two_sources(self):
        stock = collect()["rows"][0]
        ref = quotes(["sh.600519"])["sh.600519"]

        def check(daily=4200, **changes):
            return obs._compare(stock, {"daily_fen": daily}, {**ref, **changes}, NOW)
        self.assertEqual(check(price=42.01)["delta_fen"], -1)
        self.assertEqual(check(price=41.99)["state"], "within")
        self.assertEqual(check(price=41.98)["state"], "different")
        self.assertEqual(check(daily=4199)["snapshot_state"], "conflict")
        self.assertEqual(check(daily=4199)["state"], "within")
        for bad in [dict(price=0), dict(price=True), dict(price=float("inf")), dict(price=42.001),
                    dict(tradable=False), dict(out_of_order=True), dict(code="sh.600036"),
                    dict(trade_date="2026-12-15"), dict(source="unknown"),
                    *[dict(quote_at=t) for t in ("2026-12-16 14:59:59", "2026-12-16 16:70:01",
                                                "2026-12-16 18:00:01", None)]]:
            with self.subTest(bad=bad):
                self.assertEqual(check(**bad)["state"], "missing")
        stock["quotes"]["timestamp"] = "2026-12-15 15:00:00"
        self.assertEqual(check()["snapshot_state"], "missing")
        self.assertEqual(check()["state"], "within")

    def test_snapshot_problems_never_hide_an_independent_price_difference(self):
        def request(path, params):
            data = fake_source(path, params)
            if path.endswith("prices/snapshot"):
                data["item"][0]["last_price"] = 41.98
                data["item"][1]["volume"] = 0
            return data

        def mismatched(codes):
            refs = quotes(codes)
            for code in codes[-2:]:
                refs[code]["price"] = 41.97
            return refs
        result = obs.observe(request, mismatched, clock=lambda: NOW)
        stats, _ = obs.save(self.directory, result)
        self.assertEqual((stats["matched"], stats["different"], stats["comparable"]), (28, 2, 30))
        self.assertEqual((stats["agreement"], stats["conflict"], stats["snapshot_missing"]), (93.33, 1, 1))

    def test_daily_wrong_symbol_date_or_units_and_incomplete_batch(self):
        code = obs.CODES[0]
        data = fake_source("historical", {"thscodes": code})
        for wrong in (dict(adjust="forward"), dict(interval="1m"), dict(item=data["item"] * 2),
                      dict(item=[{"thscode": "000001.SZ"}])):
            with self.assertRaises(th.SourceError):
                obs._daily_rows({**data, **wrong}, [code], str(NOW.date()))
        self.assertIn("reason", obs._daily_rows(data, [code], "2026-12-15")[code])
        data["item"][0]["item"][0]["volume"] = 0
        self.assertIn("reason", obs._daily_rows(data, [code], "2026-12-16")[code])

        def request(path, params):
            if "historical" in path and code in params["thscodes"]:
                raise th.SourceError("日线未取得")
            return fake_source(path, params)
        result = obs.observe(request, quotes, clock=lambda: NOW)
        stats, _ = obs.save(self.directory, result)
        self.assertEqual((stats["matched"], stats["missing"], stats["expected"]), (20, 10, 30))

    def test_block_invalid_day_partial_calendar_and_permission(self):
        for now in (NOW.replace(hour=15, minute=4), NOW.replace(day=19)):
            with self.assertRaises(ValueError):
                obs.observe(lambda *_: self.fail("不应联网"), quotes, clock=lambda: now)
        for days in (["2026-12-16"], ["2026-12-15"], ["2026-12-12", "2026-12-16"],
                     ["2026-12-16", "2026-12-16"]):
            with self.assertRaises(th.SourceError):
                obs._calendar(lambda *_: dict(item=[dict(date=d.replace("-", ""), date_ms=ms(d))
                                                    for d in days]), NOW.date())
        ticks = iter([NOW, NOW, NOW, NOW + timedelta(days=1)])
        with self.assertRaisesRegex(ValueError, "跨日"):
            obs.observe(fake_source, quotes, clock=lambda: next(ticks))
        for endpoint in ("financials", "historical"):
            failed = []

            def request(path, params):
                if endpoint in path:
                    failed.append(path)
                    return th._response(200, b'{"code":2003}')
                return fake_source(path, params)
            with self.assertRaises(th.SourceError):
                obs.observe(request, quotes, clock=lambda: NOW)
            self.assertEqual(len(failed), 1)
        self.assertFalse(self.path.exists())

    def test_offline_status_does_not_create_or_collect_and_duplicate_requires_retry(self):
        with patch.object(th, "local_client", side_effect=AssertionError("不应获取密钥")):
            with self.assertRaises(ValueError):
                obs.run(self.directory, status=True)
            self.assertFalse(self.path.exists())
            result = obs.observe(fake_source, lambda _: {}, clock=lambda: NOW)
            summary, report = obs.save(self.directory, result)
            self.assertIsNone(summary["agreement"])
            first = report.read_bytes()
            with self.assertRaisesRegex(ValueError, "已完成"), patch.object(obs, "_now", return_value=NOW):
                obs.run(self.directory)
            summary, new_report = obs.save(self.directory, collect(), retry=True)
            self.assertNotEqual(report, new_report)
            self.assertEqual(first, report.read_bytes())
            self.assertEqual((summary["observed"], summary["matched"], summary["expected"]), (1, 30, 30))
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(obs.run(self.directory, status=True), 0)
            self.assertIn("第 2 版", out.getvalue())
            self.assertIn("累计可比", new_report.read_text())
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)

    def test_ten_day_window_retains_missed_sessions_then_rolls(self):
        for i in range(15):
            clock = NOW + timedelta(days=i)
            if clock.weekday() > 4 or i == 2:
                continue
            summary, _ = obs.save(self.directory, collect(clock))
            if i == 13:
                self.assertEqual(summary["observed"], 9)
                self.assertEqual((summary["expected"], summary["matched"], summary["missing"]), (300, 270, 30))
                self.assertEqual(summary["days"][2]["version"], 0)
        self.assertEqual(summary["days"][0]["day"], "2026-12-17")
        self.assertEqual((summary["lifetime"], summary["first"]), (10, "2026-12-16"))
        with self.assertRaisesRegex(ValueError, "更晚"):
            obs.save(self.directory, collect(), retry=True)

    def test_report_collision_rolls_back_and_other_database_is_untouched(self):
        report = self.directory / "guanshi-2026-12-16-v1.html"
        report.write_text("用户文件")
        with self.assertRaises(FileExistsError):
            obs.save(self.directory, collect())
        with closing(obs._checked(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 0)
        self.assertEqual(report.read_text(), "用户文件")
        other = self.directory / "other.sqlite3"
        with closing(sqlite3.connect(other)) as db:
            db.execute("CREATE TABLE unrelated(i INTEGER)")
        before = other.read_bytes()
        with self.assertRaises(ValueError):
            obs._open(other)
        self.assertEqual(other.read_bytes(), before)
