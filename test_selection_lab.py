from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import guanshi
import live_http
import quant_auto as qa
import research_history
import selection_lab as lab
import workbench_v2
from test_quant_auto import _weekdays
from test_workbench_v2 import FakeMarketFeed


def build_history(path, n=125):
    days = _weekdays("2025-01-06", n)
    with closing(sqlite3.connect(path)) as r, r:
        research_history._setup(r)
        r.execute("INSERT INTO build_state VALUES (1, 0, 'ready', '', 'fixture-v1')")
        r.execute("INSERT INTO span VALUES(?,?,?)", (days[62], days[-1], days[0]))
        r.execute("INSERT INTO weeks VALUES (?,?,?)", (days[62], days[62], days[62]))
        r.executemany("INSERT INTO calendar VALUES (?,?,?)", [
            (d, days[t-1] if t else None, days[62]) for t, d in enumerate(days)])
        for i in range(301):
            px = 4 if i == 0 else (380 if i < 3 else 8 + i % 50)
            code = f"sz.{i:06}" if i else qa.BENCHMARK_CODE
            if i:
                r.execute("INSERT INTO members VALUES(?,?,?)",
                          (days[62], code, f"示例{i}" + ("银行" if i <= 5 else "")))
            points = []
            for t, d in enumerate(days):
                close = px if i in (1, 2) else round(px * (1 + ((i+t) % 5 - 2)*0.001 + (i%7-3)*0.00004), 2)
                points.append((d, code, px, max(px,close), min(px,close), close, px, close,
                               1, 10000000, 100000, .2 + i*.01, 10+i*.2, 1.5, 1, 0))
                px = close
            r.executemany(research_history.INSERT_BAR, points)
    return days


class SelectionTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        p = Path(home.name)/'paper.sqlite3'
        self.history = p.with_name('research.sqlite3')
        guanshi.initialize(p)
        self.db = guanshi.connect(p)
        self.addCleanup(self.db.close)
        self.feed = FakeMarketFeed(datetime.fromisoformat('2026-12-09T10:00:00+08:00'), '2026-12-09')
        workbench_v2.ensure_v2_schema(self.db, feed=self.feed)
        self.addCleanup(qa.invalidate_quant_caches)

    def report(self, **params):
        return live_http.dispatch(self.db, 'POST', '/api/v2/quant/selection', {}, params, feed=self.feed)

    def tonight(self, user=None):
        return live_http.dispatch(self.db, 'GET', '/api/v2/quant/tonight', {}, {}, feed=self.feed, user=user)

    def test_tonight_reads_adjacent_closed_days_without_orders_or_cross_user_rows(self):
        from test_workday_experiment import CODES, seed_signals
        a, b, c = CODES
        seed_signals(self.db, '2026-12-07', {a: 82, b: 90})
        seed_signals(self.db, '2026-12-08', {b: 93.47, c: 100, a: 80})
        seed_signals(self.db, '2026-12-09', {a: 81})
        self.db.execute("UPDATE v2_candidate_runs SET recorded_at='2026-12-08 15:15:00' WHERE snapshot_date='2026-12-08'")
        self.db.execute("UPDATE v2_candidate_snapshots SET risk_flags_json=? WHERE code=?", (json.dumps(["风险"]), c))
        self.db.commit()
        changes = self.db.total_changes
        data = self.tonight()
        self.assertEqual((data["day"], data["previous"]), ('2026-12-08', '2026-12-07'))
        rows = data["sources"][0]["rows"]
        self.assertEqual([(r["code"], r["change"]) for r in rows], [(b, "up"), (c, "new"), (a, "held")])
        self.assertEqual(rows[1]["risks"], ["风险"])
        fee = round(100 * workbench_v2.calc_trade_fee(b, "buy", 18694))
        self.assertEqual((rows[0]["minimum_fen"], rows[0]["fee_fen"]), (1869400 + fee, fee))
        self.assertEqual([r["key"] for r in self.tonight(dict(role="user", id=19))["sources"]], ["quiet"])
        self.assertEqual(self.db.total_changes, changes)

    def test_tonight_unknown_empty_failed_version_and_backfill_are_distinct(self):
        from test_workday_experiment import CODES, seed_signals
        seed_signals(self.db, '2026-12-04', {CODES[1]: 10})
        seed_signals(self.db, '2026-12-08', {CODES[0]: 20})
        def swing():
            return self.tonight()["sources"][0]
        self.assertEqual(swing()["rows"][0]["change"], "first")
        seed_signals(self.db, '2026-12-07', {}, status="empty_valid")
        self.assertEqual(swing()["rows"][0]["change"], "new")
        self.db.execute("UPDATE v2_candidate_runs SET status='failed' WHERE snapshot_date='2026-12-07'")
        self.assertEqual(swing()["rows"][0]["change"], "first")
        self.db.execute("DELETE FROM v2_candidate_runs WHERE snapshot_date='2026-12-07'")
        seed_signals(self.db, '2026-12-07', {CODES[1]: 10})
        self.db.execute("UPDATE v2_candidate_snapshots SET rule_version='old' WHERE snapshot_date='2026-12-07'")
        self.assertEqual(swing()["rows"][0]["change"], "first")
        self.db.execute("UPDATE v2_candidate_runs SET item_count=2 WHERE snapshot_date='2026-12-08'")
        self.assertFalse(swing()["ready"])
        self.db.execute("UPDATE v2_candidate_runs SET item_count=1,provenance='backfill' WHERE snapshot_date='2026-12-08'")
        self.assertFalse(swing()["ready"])
        self.assertEqual(lab.tonight(self.db, "2026-12-06 17:00:00", owner="local")["day"], "2026-12-04")
        self.assertIsNone(lab.tonight(self.db, "2040-02-08 17:00:00", owner="local")["day"])

    def test_industry_visibility_matches_archive_time_in_lab_and_digest(self):
        day = "2026-12-16"
        self.db.execute("""INSERT INTO archives(day,mode,strategy,created,fingerprint,verified,origin,snapshot,compact,report)
            VALUES(?,'forward','fixture',?,'test',1,'provider',?,?,?)""",
            (day, day+"T15:05:00+08:00", b"test", b"test", b"test"))
        times = [" 13:50:00", "T13:50:00+08:00", "T07:05:00+00:00", " 15:05:00",
                 " 15:05:01", " 17:30:00"]
        codes = [f"sh.{600001+i}" for i in range(6)]
        self.db.executemany("INSERT INTO industry_classifications VALUES(?,?,?,?,?,?)",
            [(c, "样本", "材料", day, day+suffix, "合成") for c, suffix in zip(codes, times)])
        self.assertEqual(set(guanshi._industries_map_for_day(self.db, day)), set(codes[:4]))
        self.assertEqual(set(lab._classification(self.db, day)), set(codes[:4]))
        self.assertIsNone(guanshi._industry_for(self.db, codes[-1], day)["source"])
        self.assertEqual(set(lab._classification(self.db, "2026-12-17")), set(codes))

    def test_industry_no_future_classification_or_unknown_overwrite(self):
        code = "sh.600001"
        self.db.executemany("INSERT INTO industry_classifications VALUES(?,?,?,?,?,?)", [
            (code, "标准", "旧行业", "2026-12-14", "2026-12-14", "合成"),
            (code, "标准", "未知", "2026-12-15", "2026-12-15 10:00:00", "合成"),
            (code, "标准", "新行业", "2026-12-16", "2026-12-16 20:00:00", "合成"),
        ])
        current = lab._classification(self.db, "2026-12-16", as_of="2026-12-16 19:59:59")
        self.assertEqual(current[code], "旧行业 · 标准")
        self.assertEqual(lab._classification(self.db, "2026-12-16")[code], "新行业 · 标准")

    def test_tonight_requires_actual_forward_archive_and_contemporaneous_quiet_rank(self):
        code = "sh.688001"
        for day, mode in (("2026-12-07", "backfill"), ("2026-12-08", "forward")):
            compact = guanshi.encoded(dict(date=day, source="BaoStock", stocks=[dict(code=code, name="合成")]))
            self.db.execute("""INSERT INTO archives(day,mode,strategy,created,fingerprint,verified,origin,snapshot,compact,report)
                VALUES(?,?,'fixture',?,'test',1,'provider',?,?,?)""",
                (day, mode, day+" 20:31:00", compact, compact, guanshi.encoded({})))
            self.db.execute("INSERT INTO selection_observations(day,version,recorded_at,revision,ranking) VALUES(?,?,?,?,?)",
                            (day, lab.VERSION, day+" 20:32:00", "test", json.dumps({"quiet": [[code, 10]]})))
        def latest(stamp):
            return lab.tonight(self.db, stamp, owner="user:19")["sources"][0]
        self.assertFalse(latest("2026-12-07 20:33:00")["ready"])
        self.assertFalse(latest("2026-12-08 20:31:59")["ready"])
        self.assertEqual(latest("2026-12-08 20:32:00")["rows"][0]["name"], "合成")

        import action_center
        from test_workday_experiment import seed_signals
        seed_signals(self.db, day, {"sh.688002": 20, "sh.688003": 30, "sh.688004": 40, code: 10})
        self.db.execute("UPDATE v2_candidate_snapshots SET risk_flags_json=? WHERE code=?", (json.dumps(["风险"]), code))
        self.assertTrue(self.tonight()["sources"][-1]["rows"][0]["risks"])
        self.assertEqual(latest("2026-12-08 20:34:00")["rows"][0]["risks"], [])
        action_center.emit(self.db, "holding_risk", "held", 1, code=code, observed_at=day+" 20:35:00",
                           reason="不可外传", owner="user:19")
        self.assertEqual(latest("2026-12-08 20:34:59")["rows"][0]["risks"], [])
        risks = latest("2026-12-08 20:35:00")["rows"][0]["risks"]
        self.assertTrue(risks)
        self.assertNotIn("不可外传", str(risks))
        self.assertEqual(self.tonight(dict(role="user", id=17))["sources"][0]["rows"][0]["risks"], [])

    def test_default_cutoff_uses_confirmed_close_keeps_explicit_weekend(self):
        build_history(self.history)
        for now, expected in [("2026-12-13T16:00:00", "2026-12-11"), ("2026-12-14T09:00:00", "2026-12-11"),
                              ("2026-12-14T15:00:00", "2026-12-14"), ("2026-10-02T16:00:00","2026-09-30")]:
            self.feed.advance_clock(datetime.fromisoformat(now+"+08:00"),now[:10])
            data=self.report()
            self.assertEqual((data["cutoff"],data["cutoff_source"]), (expected,"calendar"))
            self.assertLess(data["end"], expected)
        data = self.report(as_of="2025-07-06")
        self.assertEqual((data["cutoff"],data["cutoff_source"]), ("2025-07-06","selected"))

    def test_explicit_ranges_reject_damaged_week_list_benchmark_or_coverage(self):
        days = build_history(self.history)
        panel = qa._load_research_panel(self.db)
        for mode in ("weekly", "active36"):
            with self.subTest(mode=mode), patch.object(qa, "_load_research_panel", return_value=panel):
                def run():
                    return live_http.dispatch(self.db, "POST", "/api/v2/quant/backtest", {},
                                              dict(strategy_id=lab.CONTROL, universe_mode=mode), feed=self.feed)
                t = days.index(days[-2])
                panel.member_counts[t] -= 1
                with self.assertRaisesRegex(ValueError, "周名单不完整"):
                    run()
                panel.member_counts[t] += 1
                bench = panel.series[qa.BENCHMARK_CODE].adj_close
                price, bench[t] = bench[t], None
                with self.assertRaisesRegex(ValueError, "基准"):
                    run()
                bench[t] = price
                missing = [(s, s.close[t]) for s in panel.series.values() if not s.is_etf][:31]
                for stock, _ in missing:
                    stock.close[t] = None
                with self.assertRaisesRegex(ValueError, "行情不足"):
                    run()
                for stock, value in missing:
                    stock.close[t] = value

    def test_no_live_fallback_and_no_arbitrary_parameters(self):
        with patch.object(qa, '_load_live_stock_panel', side_effect=AssertionError):
            self.assertFalse(self.report()['ready'])
            for bad in (dict(cash=False), dict(cash=100.1), dict(cash=0), dict(as_of='2026-12-09'),
                        dict(as_of='2025-04-35'), dict(start_bot=True)):
                with self.assertRaises(ValueError):
                    self.report(**bad)

    def test_same_budget_real_engine_cache_and_no_writes(self):
        days = build_history(self.history, 310)
        before = self.db.total_changes
        report = self.report(cash=30000)
        self.assertTrue(report['ready'])
        self.assertEqual((report['days'], report['start'], report['windows']), (248, days[62], 1))
        base, quiet, blend, refill = report['results']
        native = qa.run_portfolio_backtest(self.db, lab.CONTROL, pool="hs300", initial_cash=30000,
                                           lookback_days=248, feed=self.feed, restated_fees=True)
        self.assertEqual(native["total_return_pct"], base["total"])
        self.assertEqual(native["max_drawdown_pct"], base["drawdown"])
        self.assertEqual(report["dates"], days[62:])
        daily = dict(zip(report["dates"], base["curve"], strict=True))
        self.assertEqual([daily[p["date"]] for p in native["equity_curve"]],
                         [p["strategy_return_pct"] for p in native["equity_curve"]])
        self.assertEqual(len(report['dates']), len(blend['curve']))
        self.assertEqual(quiet['candidates']['rows'][0]['code'], 'sz.000001')
        self.assertFalse(quiet['candidates']['rows'][0]['affordable'])
        self.assertEqual(refill['candidates']['affordable'], 6)
        self.assertGreater(refill['candidates']['skipped'], 0)
        self.assertEqual(refill['candidates']['classified'], 0)
        self.assertGreater(quiet['diagnostics']['fees_fen'], 0)
        self.assertEqual(len(quiet['diagnostics']['leaders']), 3)
        json.dumps(report,allow_nan=False)
        quiet['diagnostics']['leaders'].clear()
        self.assertEqual(len(self.report(cash=30000)['results'][1]['diagnostics']['leaders']), 3)
        self.assertEqual(self.db.total_changes, before)
        self.assertNotIn('diagnostics', native)
        self.assertEqual(self.db.execute("SELECT count(*) FROM v2_quant_bots").fetchone()[0], 0)

    def test_truncation_no_future_and_missing_coverage(self):
        days = build_history(self.history)
        cutoff = days[-8]
        data = self.report(as_of=cutoff)
        self.assertTrue(data['ready'])
        self.assertEqual(data['windows'], 0)
        self.assertIsNone(data['results'][1]['median_delta'])
        with closing(sqlite3.connect(self.history)) as r, r:
            r.execute("UPDATE bars SET close=999, adjusted_close=999, turnover=99 WHERE date>?", (cutoff,))
        qa.invalidate_quant_caches()
        self.assertEqual(data,self.report(as_of=cutoff))
        with closing(sqlite3.connect(self.history)) as r, r:
            r.execute("UPDATE bars SET turnover=NULL WHERE date=?", (cutoff,))
        qa.invalidate_quant_caches()
        self.assertFalse(self.report()['ready'])

    def test_missing_adjusted_price_cannot_pass_field_or_benchmark_gate(self):
        day = build_history(self.history)[-1]
        def change(sql, *params):
            with closing(sqlite3.connect(self.history)) as r, r:
                r.execute("UPDATE bars SET " + sql, (day, *params))
            qa.invalidate_quant_caches()

        change("pb=NULL WHERE date=? AND code BETWEEN 'sz.000002' AND 'sz.000031'")
        change("close=10, open=10, adjusted_close=20, back_adjust_factor=2 WHERE date=? AND code='sz.000001'")
        self.assertEqual(self.report()["min_fields"], 270)
        change("adjusted_close=NULL WHERE date=? AND code='sz.000001'")
        panel = qa._load_research_panel(self.db)
        self.assertIsNone(panel.series["sz.000001"].adj_close[-1])
        self.assertEqual(lab._coverage(panel, len(panel.dates)-1, len(panel.dates))[1], [269])
        self.assertIn("少于 270", self.report()["reason"])
        change("adjusted_close=NULL WHERE date=? AND code=?", qa.BENCHMARK_CODE)
        self.assertIn("基准缺收盘价", self.report()["reason"])

    def test_calendar_uses_month_end_equity_and_recovery(self):
        curve = [dict(date=day, equity_fen=fen) for day, fen in [
            ("2026-01-30",10000),("2026-02-02",13000),("2026-02-27",11000),
            ("2026-03-02",9900),("2026-04-01",13000),("2026-04-02",12700)]]
        report = lab._monthly(curve,100)
        self.assertEqual([m["pct"] for m in report["months"]], [0,10,-10,28.28])
        self.assertEqual([m["index"] for m in report["months"]], [0,2,3,5])
        self.assertEqual((report["longest"], report["current"]), (2,1))

    def test_new_entry_filter_keeps_existing_ranks(self):
        build_history(self.history)
        panel = qa._load_research_panel(self.db)
        cache = {}
        a, b = (lab.Study(panel,k,cache) for k in ('base','refill'))
        args = (panel, 100, lab.CONTROL, qa.normalize_strategy_params(lab.CONTROL))
        original = a.rank(*args,prev_regime='risk_on')[2]
        rows = b.rank(*args,prev_regime='risk_on')[2]
        affordable = b.entries(rows,100,30000,6,.2)
        self.assertEqual(original, rows)
        self.assertGreater(len(original), len(affordable))
        self.assertTrue(all(panel.series[r['code']].close[100] * 100 <= 5000 for r in affordable))
        self.assertEqual(original, a.entries(rows,100,30000,6,.2))

    def test_freeze_requires_same_evening_and_no_backfill_or_replacement(self):
        from test_workday_experiment import seed_open
        days = build_history(self.history)
        day = days[-1]
        at = datetime.fromisoformat(day + 'T20:30:00+08:00')
        clock = lambda: at
        self.assertFalse(lab.freeze(self.db, clock))
        seed_open(self.db, day, {qa.BENCHMARK_CODE: (4, {})})
        self.assertFalse(lab.freeze(self.db, lambda: at.replace(hour=19)))
        from datetime import timedelta
        self.assertFalse(lab.freeze(self.db, lambda: at + timedelta(days=3)))
        crossing = iter([at, at+timedelta(days=1)])
        self.assertFalse(lab.freeze(self.db, lambda: next(crossing)))
        self.assertTrue(lab.freeze(self.db, clock))
        with patch.object(qa, '_load_research_panel', side_effect=AssertionError):
            self.assertTrue(lab.freeze(self.db, clock))
        rows = self.db.execute("SELECT day,revision,ranking FROM selection_observations").fetchall()
        self.assertEqual(len(rows), 1)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "已封存"):
            self.db.execute("UPDATE selection_observations SET ranking='{}'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "已封存"):
            self.db.execute("DELETE FROM selection_observations")
        self.assertEqual(rows[0]["revision"], "fixture-v1")
        self.assertEqual(json.loads(rows[0]["ranking"])["quiet"][0], ["sz.000001",380])
        self.assertEqual(self.report(as_of=days[-2])['forward']['frozen'],0)
        today = self.report(as_of=day)['forward']
        self.assertEqual((today['frozen'], today['waiting'],today['results']), (1,1,[]))

    def test_paired_only_after_verified_exit_and_never_backfill(self):
        from test_workday_experiment import seed_sample, DAY, END, OPEN_DAYS, CODES, PRICES
        seed_sample(self.db)
        def insert(k):
            rows = {key: [[CODES[k], PRICES[k]]] for key in ('base','quiet','blend')}
            self.db.execute("INSERT INTO selection_observations VALUES (?,?,?,?,?)",
                            (DAY,lab.VERSION,DAY+" 20:45:00","fixture",json.dumps(rows)))
        insert(0)
        report = lambda stamp: lab._forward(self.db,120000,stamp,5)
        self.assertEqual(report(OPEN_DAYS[-1]+" 15:00:00")["paired"],0)
        d = report(END+" 15:00:00")
        self.assertEqual((d["paired"], d["disjoint"], d["delay_pairs"], d["benchmark"]), (1,1,1,5.0))
        self.assertEqual(d["results"][1]["median_delta"], 0)
        self.assertLess(d["results"][1]["delay_delta"], 0)
        fee = workbench_v2.calc_trade_fee
        qty = qa._round_buy_qty(CODES[0],20000,94)
        expected = round(((100-94)*qty - fee(CODES[0],"buy",94*qty) - fee(CODES[0],"sell",100*qty))/1200,4)
        self.assertEqual([v["mean_pct"] for v in d["results"]],[expected]*4)
        with patch("workday_experiment._archive",return_value={}):
            self.assertEqual(report(END+" 15:00:00")["incomplete"],1)

        import workday_experiment as wd
        cutoff = END + " 15:00:00"
        marks = wd._archive(self.db, set(OPEN_DAYS), {CODES[0], qa.BENCHMARK_CODE}, cutoff)
        for code in (CODES[0], qa.BENCHMARK_CODE):
            index = OPEN_DAYS[2], code
            for change in (None, dict(factor=None), dict(factor=2), dict(provenance="backfill")):
                partial = marks.copy()
                value = partial.pop(index)
                if change:
                    partial[index] = {**value, **change}
                with self.subTest(code=code, change=change), patch.object(wd, "_archive", return_value=partial):
                    bad = report(cutoff)
                    self.assertEqual((bad["paired"], bad["incomplete"], bad["results"]), (0,1,[]))

    def test_cash_after_fees_decides_the_last_lot_not_a_fixed_buffer(self):
        day = "2026-12-14"
        cash = 1000000
        for i in range(5):
            qty, gross, fee = qa._funded_buy(f"sh.{600000+i}",16620,166666,cash,day)
            self.assertEqual((qty,gross,fee), (100,166200,502))
            cash -= gross + fee
        self.assertEqual(cash,166490)
        size = lambda code, price: qa._funded_buy(code,price,166666,cash,day)
        self.assertEqual(size("sh.600005",16590), (100,165900,502))
        self.assertEqual(cash - sum(size("sh.600005",16590)[1:]),88)
        self.assertEqual(size("sh.600005",16600), (0,0,0))
        self.assertEqual(size("sh.688001",8100)[0],204)
        self.assertEqual(size("sh.688001",8320)[0],0)
        self.assertEqual(size("bj.920001",12500)[0],132)
        self.assertEqual(size("sz.000001",8310)[0],100)
        self.assertEqual(size("sh.510300",16599), (100,165990,500))

    def test_forward_does_not_unfreeze_slots_when_open_falls(self):
        from test_workday_experiment import DAY, OPEN_DAYS, END, seed_open
        codes = [f"sh.{600000+i}" for i in range(7)]
        rows = {k: [[c,17 if i<6 else 16] for i,c in enumerate(codes)] for k in ("base","quiet","blend")}
        self.db.execute("INSERT INTO selection_observations VALUES (?,?,?,?,?)",
                        (DAY,lab.VERSION,DAY+" 20:45:00","fixture",json.dumps(rows)))
        for day in OPEN_DAYS:
            quotes = {c:(17 if day==OPEN_DAYS[-1] else 16, {}) for c in codes}
            seed_open(self.db, day, {**quotes,qa.BENCHMARK_CODE:(4,{})})
        result = lab._forward(self.db,10000,END+" 21:00:00",5)
        self.assertEqual(result["paired"],1)
        self.assertEqual([v["mean_pct"] for v in result["results"][:3]],[0,0,0])
        self.assertGreater(result["results"][3]["mean_pct"],0)
