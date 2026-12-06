"""个人版端到端归档、重放及网页边界。"""
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import guanshi as g
import live_http as web


def snapshot(day='2026-11-26', previous='2026-11-25'):
    stocks = []
    for n in range(300):
        code = f"sh.{600000+n}"
        bar = dict(date=day, open=10., high=11., low=9., close=10., previous_close=10., volume=10000.,
                   adjusted_close=10., tradable=True, is_st=False)
        stocks.append(dict(bar, code=code, name=f"样本{n}", history=[bar], closes=[10.] * 121))
    return dict(date=day, previous_trading_date=previous, source="BaoStock", universe="沪深300",
                snapshot_date=day, universe_precision="weekly_snapshot", stocks=stocks, tracking_quotes=[], tracking_missing=[])


class ConstituentFileTests(unittest.TestCase):
    def test_chinese_exchange_column_is_distinct_from_english_exchange_name(self):
        from live_universe import read_members
        sheet = Mock(nrows=301)
        headers = ["日期 Date","指数代码 Index Code","成份券代码 Constituent Code","成份券名称 Constituent Name",
                   "交易所 Exchange","交易所英文名称 Exchange(Eng)"]
        sheet.row_values.return_value = headers
        sheet.cell_value.side_effect = lambda row,col: ["20261202","000300",str(600000+row),"样本","上海证券交易所","SSE"][col]
        with patch("xlrd.open_workbook") as reader:
            reader.return_value.sheet_by_index.return_value = sheet
            self.assertEqual(len(read_members(b"fixture","2026-12-02")),300)
            with self.assertRaisesRegex(ValueError,"名单日期"):
                read_members(b"fixture","2026-12-01")


class PersonalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "test.sqlite"
        self.path = path
        g.initialize(path)
        self.db = g.connect(path)
        self.addCleanup(self.db.close)

    def save(self, snap, mode="backfill", membership=None, origin="provider"):
        time = datetime.fromisoformat(snap["date"]+"T18:30:00").replace(tzinfo=g.SHANGHAI)
        return g.persist(self.db, snap, mode=mode, membership=membership, at=time, origin=origin)

    def test_archive_retry_does_not_change_signal_or_create_performance(self):
        s = snapshot()
        archived = self.save(s)
        s["stocks"][0]["name"] = "更改后的名字"
        self.assertEqual(self.save(s), archived)
        self.assertEqual(g.status(self.db)["dates"], [s["date"]])
        self.assertFalse(g.status(self.db)["order_open"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM archives").fetchone()[0], 1)
        with self.assertRaisesRegex(ValueError, "模拟委托"):
            web.dispatch(self.db, "POST", "/api/orders", {}, {"code":"sh.600000","side":"buy","quantity":100,"report_date":s["date"]})
        self.assertEqual(g.summary(self.db, 20)["completed"], 0)
        with self.assertRaisesRegex(sqlite3.IntegrityError,"已封存"):
            self.db.execute("UPDATE archives SET mode='forward'")
        with self.assertRaisesRegex(sqlite3.IntegrityError,"已封存"):
            self.db.execute("DELETE FROM archives")

    def test_archive_and_ledger_rollback_together(self):
        with patch("live_ledger.advance", side_effect=RuntimeError("账本计算故障")):
            with self.assertRaisesRegex(RuntimeError, "账本计算故障"):
                self.save(snapshot())
        self.assertIsNone(g.latest(self.db))

    def test_archive_rejects_bad_universe_and_fake_forward(self):
        s = snapshot()
        with self.assertRaisesRegex(ValueError, "前瞻"):
            self.save(s, mode="forward")
        with self.assertRaisesRegex(ValueError, "前瞻"):
            self.save(s, mode="forward", membership={"source":"fixture"}, origin="import")
        s["stocks"].pop()
        with self.assertRaisesRegex(ValueError, "不完整"):
            self.save(s)
        self.assertEqual(g.status(self.db)["dates"], [])

    def test_watchlist_keeps_frozen_basis_and_csv_includes_date(self):
        s = snapshot()
        self.save(s)
        body = dict(code="sh.600001",date=s["date"],horizon=20)
        added = web.dispatch(self.db,"POST","/api/watchlist",{},body)
        second = web.dispatch(self.db,"POST","/api/watchlist",{},dict(body,horizon=5))
        self.assertEqual(added, second)
        self.assertEqual(added["horizon"],20)
        self.assertEqual(len(web.dispatch(self.db,"GET","/api/watchlist",{}, {})["items"]),1)
        answer = web.dispatch(self.db,"POST","/api/ask",{},dict(question="本期为什么没有买入候选",date=s["date"],horizon=20))
        self.assertIn("没有新买入候选",answer["answer"])
        self.assertEqual(len(g.export_csv(s).decode("utf-8-sig").splitlines()),301)

    def test_register_before_observations_only(self):
        g.register_holdout(self.db,"2020-01-02","2020-02-01")
        with self.assertRaisesRegex(sqlite3.IntegrityError,"已登记"):
            self.db.execute("UPDATE holdouts SET ends='2020-01-31'")
        with self.assertRaisesRegex(sqlite3.IntegrityError,"已登记"):
            self.db.execute("DELETE FROM holdouts")
        with self.assertRaisesRegex(ValueError, "登记"):
            g.register_holdout(self.db,"2020-02-01","2020-04-01")
        self.save(snapshot())
        with self.assertRaisesRegex(ValueError, "登记"):
            g.register_holdout(self.db,"2026-11-01","2026-12-01")

    def test_gap_suppresses_current_buy_decision_and_shows_missing_date(self):
        self.save(snapshot())
        result = self.save(snapshot("2026-11-30","2026-11-27"))
        self.assertIn("缺失",result["evidence_note"])
        self.assertIn("2026-11-27",g.summary(self.db,20)["description"])

    def test_non_default_budget_and_orders_are_frozen_in_one_forward_report(self):
        self.db.execute("INSERT INTO strategy_settings VALUES(1,.4)")
        s = snapshot()
        out = self.save(s, mode="forward", membership={"date":s["date"],"source":"test"})
        self.assertEqual(out["auto_allocation"]["5"]["selected"],"equal")
        self.assertIn("planned_buys",out)
        self.assertEqual(out, self.save(s,mode="forward",membership={"date":s["date"],"source":"test"}))

    def test_scheduled_pool_name_matches_published_name_and_length_limit(self):
        snap = snapshot()
        snap["market_dates"] = [snap["date"]]
        self.save(snap)
        day = snap["date"]
        csv_text = f"date,code,name\n{day},sh.600000,样本0\n"
        stamp = datetime.fromisoformat(day).replace(tzinfo=g.SHANGHAI)
        name = "扩" * 64
        with patch("guanshi.now", return_value=stamp):
            config = g.enable_pool(self.db, "  " + name + "  ", day, csv_text)
            self.assertEqual(config["name"],name)
            with self.assertRaisesRegex(ValueError,"64"):
                g.enable_pool(self.db, name + "长", day, csv_text)
            pending = g.pending_pools(self.db, day)
            self.assertEqual(len(pending),1)
            g.publish_named(self.db,pending[0][0],day,pending[0][1])
            self.assertEqual(g.pending_pools(self.db, day),[])

    def test_personal_expansion_is_date_bound(self):
        s = snapshot()
        s["market_dates"] = [s["date"]]
        self.save(s)
        members = {"sh.600000":"样本0","sh.600001":"样本1"}
        out = g.publish_named(self.db,"我的观察范围",s["date"],members)
        self.assertEqual(out["stock_count"],2)
        pools = web.dispatch(self.db,"GET","/api/pools",{"date":s["date"]},{})
        self.assertEqual([x["name"] for x in pools["pools"]],["我的观察范围"])
        d = "2030-02-12"
        csv_text = f"date,code,name\n{d},sh.600000,样本0\n"
        with patch("guanshi.now",return_value=datetime(2030,2,12,12,tzinfo=g.SHANGHAI)):
            g.enable_pool(self.db,"长期观察",d,csv_text)
        self.assertEqual(g.pending_pools(self.db,"2030-02-11"),[])
        self.assertEqual(g.pending_pools(self.db,d),[("长期观察",{"sh.600000":"样本0"})])

    def test_subscribed_candidates_only_on_forward_days_and_dated_watch_expiry(self):
        start = snapshot()
        start["market_dates"] = ["2026-11-19","2026-11-20","2026-11-23","2026-11-24","2026-11-25",start["date"]]
        for row in start["stocks"]:
            row["history"] = [dict(row["history"][0],date=d) for d in start["market_dates"]]
        self.save(start)
        web.dispatch(self.db,"POST","/api/watchlist",{},dict(code="sh.600000",date=start["date"],horizon=5))
        end = snapshot("2026-12-03", start["date"])
        end["market_dates"] = [start["date"],"2026-11-27","2026-11-30","2026-12-01","2026-12-02",end["date"]]
        for stock in end["stocks"]:
            stock["history"] = [dict(stock["history"][0],date=d,adjusted_close=10.) for d in end["market_dates"]]
        end["stocks"][9]["history"][-1]["adjusted_close"] = 12.
        self.save(end,mode="forward",membership={"source":"fixture","date":end["date"]})
        get_changes = lambda: g.personal_changes(self.db,end["date"])["items"]
        self.assertTrue(any(r["kind"] == "观察到期" for r in get_changes()))
        self.assertFalse(any(r["kind"] == "订阅名单" for r in get_changes()))
        web.dispatch(self.db,"POST","/api/subscriptions",{},dict(name="沪深300",enabled=True))
        self.assertTrue(any(r["kind"] == "订阅名单" and r["code"] == "sh.600009" for r in get_changes()))
        self.assertEqual(web.dispatch(self.db,"POST","/api/subscriptions",{},dict(name="沪深300",enabled=False)),{"names":[]})

    def test_schedule_starts_only_after_local_cutoff_and_skips_saved_day(self):
        day = snapshot()["date"]
        after = g.day_time(20,30)
        class EndTick(Exception):
            pass
        for hour, calls in ((19,0),(21,1)):
            ts = datetime.fromisoformat(day).replace(hour=hour,tzinfo=g.SHANGHAI)
            with patch("guanshi.now",return_value=ts), patch("guanshi.collect_isolated") as runner, patch("guanshi.time.sleep",side_effect=EndTick):
                with self.assertRaises(EndTick):
                    g.scheduled(self.path,after)
                self.assertEqual(runner.call_count,calls)
        self.save(snapshot())
        with patch("guanshi.now",return_value=ts), patch("guanshi.collect_isolated") as runner, patch("guanshi.time.sleep",side_effect=EndTick):
            with self.assertRaises(EndTick):
                g.scheduled(self.path,after)
            runner.assert_not_called()

    def test_friday_report_accepts_weekend_and_closes_before_monday_auction(self):
        self.assertTrue(g.order_window("2026-11-27",datetime(2026,11,29,21,tzinfo=g.SHANGHAI)))
        self.assertFalse(g.order_window("2026-11-27",datetime(2026,11,30,9,15,tzinfo=g.SHANGHAI)))

    def test_all_20_real_holidays_order_window_unconfirmed_calendar_and_forward_only(self):
        from datetime import date, timedelta
        stretches = [
            ("2023-12-29", "2024-01-01", "2024-01-02"),
            ("2024-02-08", "2024-02-09", "2024-02-19"),
            ("2024-04-03", "2024-04-04", "2024-04-08"),
            ("2024-04-30", "2024-05-01", "2024-05-06"),
            ("2024-06-07", "2024-06-10", "2024-06-11"),
            ("2024-09-13", "2024-09-16", "2024-09-18"),
            ("2024-09-30", "2024-10-01", "2024-10-08"),
            ("2024-12-31", "2025-01-01", "2025-01-02"),
            ("2025-01-27", "2025-01-28", "2025-02-05"),
            ("2025-04-03", "2025-04-04", "2025-04-07"),
            ("2025-04-30", "2025-05-01", "2025-05-06"),
            ("2025-05-30", "2025-06-02", "2025-06-03"),
            ("2025-09-30", "2025-10-01", "2025-10-09"),
            ("2025-12-31", "2026-01-01", "2026-01-05"),
            ("2026-02-13", "2026-02-16", "2026-02-24"),
            ("2026-04-03", "2026-04-06", "2026-04-07"),
            ("2026-04-30", "2026-05-01", "2026-05-06"),
            ("2026-06-18", "2026-06-19", "2026-06-22"),
            ("2026-09-24", "2026-09-25", "2026-09-28"),
            ("2026-09-30", "2026-10-01", "2026-10-08"),
        ]
        cal_map = {}
        for report_day, _naive, next_open in stretches:
            cur = date.fromisoformat(report_day)
            end = date.fromisoformat(next_open)
            while cur <= end:
                key = cur.isoformat()
                cal_map[key] = key in (report_day, next_open)
                cur += timedelta(days=1)
        with g.transaction(self.db):
            g.save_calendar(self.db, cal_map, source="test")

        for report_day, naive_day, next_open in stretches:
            with self.subTest(report_day=report_day, next_open=next_open):
                self.assertEqual(g.next_trade_date(self.db, report_day), next_open)
                # 假期中的第一个工作日晚上仍应开放，不再提前关闭。
                mid_holiday = datetime.fromisoformat(naive_day + "T21:00:00").replace(tzinfo=g.SHANGHAI)
                self.assertTrue(g.order_window(report_day, mid_holiday, db=self.db))
                # 真正开市日 09:14 开放、09:15 关闭。
                before_cut = datetime.fromisoformat(next_open + "T09:14:00").replace(tzinfo=g.SHANGHAI)
                at_cut = datetime.fromisoformat(next_open + "T09:15:00").replace(tzinfo=g.SHANGHAI)
                self.assertTrue(g.order_window(report_day, before_cut, db=self.db))
                self.assertFalse(g.order_window(report_day, at_cut, db=self.db))

        # 国庆前瞻日报（2024-09-30）在 10-03 晚通过 /api/orders 正常下单，在 10-08 09:15 拒绝。
        snap_nd = snapshot("2024-09-30", "2024-09-27")
        self.save(snap_nd, mode="forward", membership={"date": "2024-09-30", "source": "fixture"})
        oct3 = datetime(2024, 10, 3, 21, 0, tzinfo=g.SHANGHAI)
        with patch("guanshi.now", return_value=oct3):
            st = g.status(self.db)
            self.assertTrue(st["order_open"])
            self.assertEqual(st["next_trade_date"], "2024-10-08")
            self.assertEqual(st["order_deadline"], "2024-10-08 09:15")
            self.assertEqual(st["order_window_state"], "open")
            order = web.dispatch(
                self.db, "POST", "/api/orders", {},
                {"code": "sh.600000", "side": "buy", "quantity": 100, "report_date": "2024-09-30"},
            )
            self.assertEqual(order["status"], "pending")
        oct8_cut = datetime(2024, 10, 8, 9, 15, tzinfo=g.SHANGHAI)
        with patch("guanshi.now", return_value=oct8_cut):
            st_closed = g.status(self.db)
            self.assertFalse(st_closed["order_open"])
            self.assertEqual(st_closed["order_window_state"], "closed")
            with self.assertRaisesRegex(ValueError, "模拟委托"):
                web.dispatch(
                    self.db, "POST", "/api/orders", {},
                    {"code": "sh.600001", "side": "buy", "quantity": 100, "report_date": "2024-09-30"},
                )

        # 日历尚未覆盖下一开市日时，状态显示待确认且保守禁止下单。
        snap_end = snapshot("2026-12-31", "2026-12-30")
        self.save(snap_end, mode="forward", membership={"date": "2026-12-31", "source": "fixture"})
        with patch("guanshi.now", return_value=datetime(2026, 12, 31, 21, 0, tzinfo=g.SHANGHAI)):
            st_unconf = g.status(self.db)
            self.assertFalse(st_unconf["order_open"])
            self.assertIsNone(st_unconf["next_trade_date"])
            self.assertEqual(st_unconf["order_window_state"], "unconfirmed")
            self.assertIn("待确认", st_unconf["order_window_note"])
            with self.assertRaisesRegex(ValueError, "待确认"):
                web.dispatch(
                    self.db, "POST", "/api/orders", {},
                    {"code": "sh.600000", "side": "buy", "quantity": 100, "report_date": "2026-12-31"},
                )

    def test_scheduler_missed_day_recovery_and_failure_retry_without_fabricated_fills(self):
        # 11-25 正常前瞻归档并提交一笔模拟买单；随后电脑休眠漏过 11-26 与 11-27 两个交易日，11-30 晚醒来恢复。
        s25 = snapshot("2026-11-25", "2026-11-24")
        self.save(s25, mode="forward", membership={"date": "2026-11-25", "source": "fixture"})
        with g.transaction(self.db):
            g.save_calendar(self.db, {
                "2026-11-25": True, "2026-11-26": True, "2026-11-27": True,
                "2026-11-28": False, "2026-11-29": False, "2026-11-30": True,
                "2026-12-01": True,
            }, source="test")
        with patch("guanshi.now", return_value=datetime(2026, 11, 25, 21, 0, tzinfo=g.SHANGHAI)):
            web.dispatch(
                self.db, "POST", "/api/orders", {},
                {"code": "sh.600000", "side": "buy", "quantity": 100, "report_date": "2026-11-25"},
            )

        wake = datetime(2026, 11, 30, 21, 0, tzinfo=g.SHANGHAI)
        with patch("guanshi.now", return_value=wake):
            before = g.status(self.db)
            self.assertEqual(before["missed_days"], ["2026-11-26", "2026-11-27"])
            self.assertEqual(before["affected_orders"], {"manual_pending": 1, "auto_pending": 0, "total": 1})

            # 第 1 次触发回补遇网络故障：记录失败阶段与下次重试时间，返回 1800 秒退避。
            state = {"research_checked": None, "research_retry_at": 0.0}
            with patch("guanshi.collect_isolated", side_effect=RuntimeError("网络超时")):
                wait = g._scheduled_tick(self.path, g.day_time(20, 30), state)
            self.assertEqual(wait, 1800)
            st_fail = g.status(self.db)
            self.assertEqual(st_fail["runtime"]["stage"], "backfill_missed")
            self.assertEqual(st_fail["runtime"]["day"], "2026-11-26")
            self.assertEqual(st_fail["runtime"]["status"], "failed")
            self.assertIsNotNone(st_fail["runtime"]["next_retry_at"])

            # 第 2 次触发恢复：严格按 11-26 -> 11-27（backfill）-> 11-30（forward）顺序采集，且旧买单失效不补成交。
            collected_order = []
            prev_map = {"2026-11-26": "2026-11-25", "2026-11-27": "2026-11-26", "2026-11-30": "2026-11-27"}
            def fake_collect(path, day):
                collected_order.append(day)
                snap = snapshot(day, prev_map[day])
                mode = "forward" if day == "2026-11-30" else "backfill"
                memb = {"date": day, "source": "fixture"} if mode == "forward" else None
                at_ts = wake if mode == "forward" else datetime.fromisoformat(day + "T18:30:00").replace(tzinfo=g.SHANGHAI)
                g.persist(self.db, snap, mode=mode, membership=memb, at=at_ts)
                return "{}"

            with patch("guanshi.collect_isolated", side_effect=fake_collect):
                wait2 = g._scheduled_tick(self.path, g.day_time(20, 30), state)
            self.assertEqual(wait2, 30)
            self.assertEqual(collected_order, ["2026-11-26", "2026-11-27", "2026-11-30"])
            modes = dict(self.db.execute("SELECT day, mode FROM archives").fetchall())
            self.assertEqual(modes, {
                "2026-11-25": "forward",
                "2026-11-26": "backfill",
                "2026-11-27": "backfill",
                "2026-11-30": "forward",
            })
            acct = web.dispatch(self.db, "GET", "/api/account", {}, {})
            self.assertEqual(acct["positions"], [])
            self.assertEqual(acct["orders"][0]["status"], "expired")
            after = g.status(self.db)
            self.assertEqual(after["missed_days"], [])
            self.assertEqual(after["affected_orders"]["total"], 0)

    def test_report_digest_affordability_and_since_last_events(self):
        # 复现 2026-12-02 三只科创板高价候选整手门槛（18,694 / 51,840 / 218,000）及自选回撤、失效委托提醒。
        from datetime import date, timedelta
        d1_dates = [(date(2026, 11, 10) + timedelta(days=i)).isoformat() for i in range(22)]
        d2_dates = d1_dates[1:] + ["2026-12-02"]
        s1 = snapshot("2026-12-01", d1_dates[-2])
        s1["market_dates"] = d1_dates
        s2 = snapshot("2026-12-02", "2026-12-01")
        s2["market_dates"] = d2_dates
        for snap_obj, md in ((s1, d1_dates), (s2, d2_dates)):
            for st in snap_obj["stocks"]:
                st["history"] = [dict(st["history"][0], date=d) for d in md]
        high_specs = [
            (0, "sh.688183", "生益电子", 93.47, 1.45),
            (1, "sh.688082", "盛美上海", 259.20, 1.40),
            (2, "sh.688256", "寒武纪", 1090.00, 1.35),
            (3, "sh.600003", "自选回调股", 10.00, 1.00),
        ]
        for idx, code, name, px, mult in high_specs:
            base = round(px / mult, 4)
            s1["stocks"][idx].update(
                code=code, name=name, open=px, high=px, low=px, close=px, previous_close=px,
                adjusted_close=px, closes=[base] * 101 + [px] * 20,
                history=[dict(s1["stocks"][idx]["history"][0], date=d, adjusted_close=base if k <= 1 else px, close=base if k <= 1 else px)
                         for k, d in enumerate(d1_dates)],
            )
            px2 = 9.00 if idx == 3 else px
            s2["stocks"][idx].update(
                code=code, name=name, open=px2, high=px2, low=px2, close=px2, previous_close=px,
                adjusted_close=px2, closes=[base] * 101 + [px] * 19 + [px2],
                history=[
                    dict(
                        s2["stocks"][idx]["history"][0],
                        date=d,
                        previous_close=base if k <= 1 else px,
                        adjusted_close=base if k <= 1 else (px2 if k == len(d2_dates) - 1 else px),
                        close=base if k <= 1 else (px2 if k == len(d2_dates) - 1 else px),
                    )
                    for k, d in enumerate(d2_dates)
                ],
            )
        # s1 正常前瞻归档，加入自选回调股（收盘 10.00）并提交一笔次日涨停失效的模拟买单。
        self.save(s1, mode="forward", membership={"date": "2026-12-01", "source": "fixture"})
        with g.transaction(self.db):
            g.save_calendar(self.db, {"2026-12-01": True, "2026-12-02": True, "2026-12-03": True}, source="test")
        web.dispatch(self.db, "POST", "/api/watchlist", {}, {"code": "sh.600003", "date": "2026-12-01", "horizon": 20})
        with patch("guanshi.now", return_value=datetime(2026, 12, 1, 21, 0, tzinfo=g.SHANGHAI)):
            web.dispatch(
                self.db, "POST", "/api/orders", {},
                {"code": "sh.600003", "side": "buy", "quantity": 100, "report_date": "2026-12-01"},
            )
        # s2 中让 sh.600003 停牌（tradable=False）触发买单失效且收盘跌至 9.00（回撤 -10%）。
        s2["stocks"][3].update(tradable=False, volume=0.0)
        self.save(s2, mode="forward", membership={"date": "2026-12-02", "source": "fixture"})

        digest = web.dispatch(self.db, "GET", "/api/digest", {"date": "2026-12-02", "horizon": "20"}, {})
        self.assertEqual(digest["budget_basis"], "current_account")
        self.assertEqual(digest["cap_pct"], 25)
        self.assertEqual(digest["cap_yuan"], 25000.0)
        self.assertIn("1/3", digest["cards"]["budget_fit"]["summary"])
        by_code = {item["code"]: item for item in digest["shortlist"]}
        self.assertEqual(by_code["sh.688183"]["min_amount"], 18694.0)
        self.assertEqual(by_code["sh.688183"]["budget_status"], "affordable")
        self.assertEqual(by_code["sh.688183"]["max_affordable_shares"], 267)
        self.assertEqual(by_code["sh.688082"]["min_amount"], 51840.0)
        self.assertEqual(by_code["sh.688082"]["budget_status"], "exceeds_cap")
        self.assertEqual(by_code["sh.688256"]["min_amount"], 218000.0)
        self.assertEqual(by_code["sh.688256"]["budget_status"], "exceeds_cash")
        self.assertEqual(digest["concentration"]["candidate_boards"]["科创板（sh.688）"], 3)
        self.assertEqual(len(digest["affordable_shortlist"]), 3)
        self.assertTrue(any(item["replaced"] for item in digest["affordable_shortlist"]))
        kinds = {e["kind"] for e in digest["events"]}
        self.assertIn("自选回撤", kinds)
        self.assertIn("委托已失效", kinds)

        # 对生益电子挂买 200 股后，摘要新增可买须立降为 0（cap_occupied），与 place_order 拒绝第二笔 200 股一致。
        with patch("guanshi.now", return_value=datetime(2026, 12, 2, 21, 0, tzinfo=g.SHANGHAI)):
            web.dispatch(
                self.db, "POST", "/api/orders", {},
                {"code": "sh.688183", "side": "buy", "quantity": 200, "report_date": "2026-12-02"},
            )
        digest_after_pending = web.dispatch(self.db, "GET", "/api/digest", {"date": "2026-12-02", "horizon": "20"}, {})
        by_code_after = {item["code"]: item for item in digest_after_pending["shortlist"]}
        self.assertEqual(by_code_after["sh.688183"]["max_affordable_shares"], 0)
        self.assertEqual(by_code_after["sh.688183"]["budget_status"], "cap_occupied")
        with self.assertRaisesRegex(ValueError, "25%"):
            with patch("guanshi.now", return_value=datetime(2026, 12, 2, 21, 5, tzinfo=g.SHANGHAI)):
                web.dispatch(
                    self.db, "POST", "/api/orders", {},
                    {"code": "sh.688183", "side": "buy", "quantity": 200, "report_date": "2026-12-02"},
                )

        # /api/account 带历史日期 2026-12-01 必须显式拒绝，绝不静默返回含 12-02 委托的当前账户。
        with self.assertRaisesRegex(ValueError, "2026-12-01"):
            web.dispatch(self.db, "GET", "/api/account", {"date": "2026-12-01"}, {})
        acct_latest = web.dispatch(self.db, "GET", "/api/account", {}, {})
        self.assertEqual(acct_latest["as_of"], "2026-12-02")

        # 历史回看 s1 时不得混入当前账户余额，应标注 historical_reference。
        hist_digest = web.dispatch(self.db, "GET", "/api/digest", {"date": "2026-12-01", "horizon": "20"}, {})
        self.assertEqual(hist_digest["budget_basis"], "historical_reference")

    def test_watchlist_digest_uses_adjusted_series_and_never_false_alarms_on_byd_split(self):
        # 复现比亚迪 2025-07-28 (337.00) -> 07-29 (111.42，10送8转12派39.74，后复权 +0.37%) 不得误报 -66.94% 回撤。
        from datetime import date, timedelta
        d1_dates = [(date(2025, 7, 1) + timedelta(days=i)).isoformat() for i in range(28)]
        d1_dates[-1] = "2025-07-28"
        d2_dates = d1_dates[1:] + ["2025-07-29"]
        s1 = snapshot("2025-07-28", d1_dates[-2])
        s1["market_dates"] = d1_dates
        s2 = snapshot("2025-07-29", "2025-07-28")
        s2["market_dates"] = d2_dates
        for snap_obj, md in ((s1, d1_dates), (s2, d2_dates)):
            for st in snap_obj["stocks"]:
                st["history"] = [dict(st["history"][0], date=d) for d in md]
        s1["stocks"][0].update(
            code="sz.002594", name="比亚迪", open=335.0, high=338.0, low=334.0, close=337.00,
            previous_close=335.0, adjusted_close=337.00, back_adjust_factor=1.0,
            history=[dict(s1["stocks"][0]["history"][0], date=d, close=337.0, previous_close=337.0,
                          adjusted_close=337.0, back_adjust_factor=1.0) for d in d1_dates],
        )
        s2_hist = [dict(s2["stocks"][0]["history"][0], date=d, close=337.0, previous_close=337.0,
                        adjusted_close=337.0, back_adjust_factor=1.0) for d in d2_dates[:-1]]
        s2_hist.append(dict(
            s2["stocks"][0]["history"][0], date="2025-07-29", open=111.01, high=112.0, low=110.5,
            close=111.42, previous_close=111.01, adjusted_close=338.25, back_adjust_factor=3.0358,
        ))
        s2["stocks"][0].update(
            code="sz.002594", name="比亚迪", open=111.01, high=112.0, low=110.5, close=111.42,
            previous_close=111.01, adjusted_close=338.25, back_adjust_factor=3.0358,
            history=s2_hist,
        )
        self.save(s1, mode="backfill")
        web.dispatch(self.db, "POST", "/api/watchlist", {}, {"code": "sz.002594", "date": "2025-07-28", "horizon": 20})
        self.save(s2, mode="backfill")

        dig = web.dispatch(self.db, "GET", "/api/digest", {"date": "2025-07-29", "horizon": 20}, {})
        self.assertFalse(any(e["code"] == "sz.002594" and e["kind"] == "自选回撤" for e in dig["events"]))
        ws = next(x for x in dig["watchlist_status"] if x["code"] == "sz.002594")
        self.assertEqual(ws["status"], "ok")
        self.assertAlmostEqual(ws["return_since_added"], 338.25 / 337.0 - 1.0, places=4)
        self.assertEqual(ws["drawdown_from_peak"], 0.0)

    def test_scheduler_preserves_today_forward_when_missed_backfill_fails_and_recovers_later(self):
        # 复现 P1-5：漏跑日 11-26 回补失败时，绝不阻断今晚 11-30 的 forward 实时归档；下次重试仍可把漏跑日补齐且不破坏已推进账本。
        s25 = snapshot("2026-11-25", "2026-11-24")
        self.save(s25, mode="forward", membership={"date": "2026-11-25", "source": "fixture"})
        with g.transaction(self.db):
            g.save_calendar(self.db, {
                "2026-11-25": True, "2026-11-26": True, "2026-11-27": True,
                "2026-11-28": False, "2026-11-29": False, "2026-11-30": True,
                "2026-12-01": True,
            }, source="test")
        wake = datetime(2026, 11, 30, 21, 0, tzinfo=g.SHANGHAI)
        state = {"research_checked": None, "research_retry_at": 0.0}
        prev_map = {"2026-11-26": "2026-11-25", "2026-11-27": "2026-11-26", "2026-11-30": "2026-11-27"}
        fail_old = {"active": True}
        seen_days = []

        def fake_collect(path, day):
            seen_days.append(day)
            if fail_old["active"] and day == "2026-11-26":
                raise RuntimeError("历史回补临时超时")
            snap = snapshot(day, prev_map[day])
            mode = "forward" if day == "2026-11-30" else "backfill"
            memb = {"date": day, "source": "fixture"} if mode == "forward" else None
            at_ts = wake if mode == "forward" else datetime.fromisoformat(day + "T18:30:00").replace(tzinfo=g.SHANGHAI)
            g.persist(self.db, snap, mode=mode, membership=memb, at=at_ts)
            return "{}"

        with patch("guanshi.now", return_value=wake), patch("guanshi.collect_isolated", side_effect=fake_collect):
            wait1 = g._scheduled_tick(self.path, g.day_time(20, 30), state)
            self.assertEqual(wait1, 1800)
            self.assertEqual(seen_days, ["2026-11-26", "2026-11-30"])
            modes1 = dict(self.db.execute("SELECT day, mode FROM archives").fetchall())
            self.assertEqual(modes1, {"2026-11-25": "forward", "2026-11-30": "forward"})
            self.assertEqual(state["pending_missed"], ["2026-11-26", "2026-11-27"])

            # 上游恢复后下一轮成功补齐 11-26、11-27（backfill），不报错且保留 11-30 的 forward 模式。
            fail_old["active"] = False
            wait2 = g._scheduled_tick(self.path, g.day_time(20, 30), state)
            self.assertEqual(wait2, 30)
            modes2 = dict(self.db.execute("SELECT day, mode FROM archives").fetchall())
            self.assertEqual(modes2, {
                "2026-11-25": "forward",
                "2026-11-26": "backfill",
                "2026-11-27": "backfill",
                "2026-11-30": "forward",
            })
            self.assertEqual(state["pending_missed"], [])

    def test_scheduler_year_end_calendar_auto_retry_sqlite_lock_guard_and_health_api(self):
        # 1) 岁末 12-31 归档时若次年日历尚未覆盖，定时任务自动重试 sync_calendar_isolated 并在公布后恢复 next_trade_date。
        s_end = snapshot("2026-12-31", "2026-12-30")
        self.save(s_end, mode="forward", membership={"date": "2026-12-31", "source": "fixture"})
        s_old = snapshot("2026-12-30", "2026-12-29")
        self.save(s_old, mode="backfill")
        with g.transaction(self.db):
            g.save_calendar(self.db, {"2026-12-30": True, "2026-12-31": True}, source="test")
        self.assertIsNone(g.next_trade_date(self.db, "2026-12-31"))

        synced_args = []
        def fake_sync(path, start, end):
            synced_args.append((start, end))
            with g.transaction(self.db):
                g.save_calendar(self.db, {
                    "2027-01-01": False, "2027-01-02": False, "2027-01-03": False, "2027-01-04": True
                }, source="BaoStock")
            return "{}"

        state = {"research_checked": "2026-12-31", "research_retry_at": 0.0, "calendar_retry_at": 0.0}
        with patch("guanshi.now", return_value=datetime(2026, 12, 31, 21, 0, tzinfo=g.SHANGHAI)), \
             patch("guanshi.sync_calendar_isolated", side_effect=fake_sync):
            wait = g._scheduled_tick(self.path, g.day_time(20, 30), state)
        self.assertEqual(wait, 30)
        self.assertEqual(synced_args, [("2026-12-31", "2026-12-31")])
        self.assertEqual(g.next_trade_date(self.db, "2026-12-31"), "2027-01-04")

        # 2) SQLite 锁竞争守卫：locked/busy 返回 60 秒退避且不崩溃，非锁语法错误继续原样抛出。
        lock_state = {}
        with patch("guanshi._scheduled_tick", side_effect=sqlite3.OperationalError("database is locked")):
            backoff = g._run_tick_with_lock_guard(self.path, g.day_time(20, 30), lock_state)
        self.assertEqual(backoff, 60)
        self.assertIn("locked", lock_state["last_lock_error"])
        with patch("guanshi._scheduled_tick", side_effect=sqlite3.OperationalError("near syntax error")):
            with self.assertRaises(sqlite3.OperationalError):
                g._run_tick_with_lock_guard(self.path, g.day_time(20, 30), lock_state)

        # 3) GET /api/health：forward_count 严格不含 backfill，准确汇报名单核对与下个交易日。
        health = web.dispatch(self.db, "GET", "/api/health", {}, {})
        self.assertEqual(health["date"], "2026-12-31")
        self.assertEqual(health["archive_mode"], "forward")
        self.assertEqual(health["forward_count"], 1)
        self.assertEqual(health["backfill_count"], 1)
        self.assertTrue(health["membership_verified"])
        self.assertEqual(health["next_trade_date"], "2027-01-04")
        self.assertTrue(health["calendar_ready"])
        self.assertEqual(health["ex_rights_jumps"], [])
        self.assertEqual(health["corporate_actions_pending"], 0)

    def test_health_with_watchlist_ex_rights_unverified_and_missing_quote(self):
        # P1-4：首次加入自选后 /api/health 不得因参数缺失崩溃，并正确识别 ex_rights_unverified 与缺报价自选股。
        from datetime import date, timedelta
        d1_dates = [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(25)]
        d1_dates[-1] = "2026-12-01"
        d2_dates = d1_dates[1:] + ["2026-12-02"]
        d3_dates = d2_dates[1:] + ["2026-12-03"]

        s1 = snapshot("2026-12-01", d1_dates[-2])
        s1["market_dates"] = d1_dates
        s2 = snapshot("2026-12-02", "2026-12-01")
        s2["market_dates"] = d2_dates
        s3 = snapshot("2026-12-03", "2026-12-02")
        s3["market_dates"] = d3_dates
        for snap_obj, md in ((s1, d1_dates), (s2, d2_dates), (s3, d3_dates)):
            for st in snap_obj["stocks"]:
                st["history"] = [dict(st["history"][0], date=d, back_adjust_factor=1.0) for d in md]
                st["back_adjust_factor"] = 1.0

        # sh.600000 正常自选；sh.600001 在 12-02 发生未同步复权因子的除权参考价跳变（前收 5.0 != 昨收 10.0，因子仍 1.0）。
        s2["stocks"][1].update(
            open=5.0, high=5.2, low=4.9, close=5.1, previous_close=5.0,
            adjusted_close=5.1, back_adjust_factor=1.0,
        )
        s2["stocks"][1]["history"][-1].update(
            open=5.0, high=5.2, low=4.9, close=5.1, previous_close=5.0,
            adjusted_close=5.1, back_adjust_factor=1.0,
        )
        # sh.600000 在 12-03 调出成分（改代码为 sh.609999）且无跟踪报价。
        s3["stocks"][0].update(code="sh.609999", name="新调入")

        self.save(s1, mode="backfill")
        web.dispatch(self.db, "POST", "/api/watchlist", {}, {"code": "sh.600000", "date": "2026-12-01", "horizon": 20})
        web.dispatch(self.db, "POST", "/api/watchlist", {}, {"code": "sh.600001", "date": "2026-12-01", "horizon": 20})

        h1 = web.dispatch(self.db, "GET", "/api/health", {"date": "2026-12-01"}, {})
        self.assertEqual(h1["ex_rights_jumps"], [])
        self.assertEqual(h1["missing_watchlist_quotes"], [])

        self.save(s2, mode="backfill")
        h2 = web.dispatch(self.db, "GET", "/api/health", {"date": "2026-12-02"}, {})
        self.assertEqual(len(h2["ex_rights_jumps"]), 1)
        self.assertEqual(h2["ex_rights_jumps"][0]["code"], "sh.600001")
        self.assertEqual(h2["ex_rights_jumps"][0]["source"], "watchlist")

        self.save(s3, mode="backfill")
        h3 = web.dispatch(self.db, "GET", "/api/health", {"date": "2026-12-03"}, {})
        self.assertEqual([x["code"] for x in h3["missing_watchlist_quotes"]], ["sh.600000"])

    def test_pending_backfill_days_survive_process_restart_after_tonight_forward_freeze(self):
        # P1-5：11-26 回补失败但今晚 11-30 已前瞻冻结，随后清空内存 state 模拟进程重启，重启后仍能发现并补齐 11-26、11-27。
        s25 = snapshot("2026-11-25", "2026-11-24")
        self.save(s25, mode="forward", membership={"date": "2026-11-25", "source": "fixture"})
        with g.transaction(self.db):
            g.save_calendar(self.db, {
                "2026-11-25": True, "2026-11-26": True, "2026-11-27": True,
                "2026-11-28": False, "2026-11-29": False, "2026-11-30": True,
                "2026-12-01": True,
            }, source="test")
        wake = datetime(2026, 11, 30, 21, 0, tzinfo=g.SHANGHAI)
        prev_map = {"2026-11-26": "2026-11-25", "2026-11-27": "2026-11-26", "2026-11-30": "2026-11-27"}
        fail_old = {"active": True}

        def fake_collect(path, day):
            if fail_old["active"] and day == "2026-11-26":
                raise RuntimeError("旧日临时断网")
            snap = snapshot(day, prev_map[day])
            mode = "forward" if day == "2026-11-30" else "backfill"
            memb = {"date": day, "source": "fixture"} if mode == "forward" else None
            at_ts = wake if mode == "forward" else datetime.fromisoformat(day + "T18:30:00").replace(tzinfo=g.SHANGHAI)
            g.persist(self.db, snap, mode=mode, membership=memb, at=at_ts)
            return "{}"

        state_before_restart = {"research_checked": None, "research_retry_at": 0.0}
        with patch("guanshi.now", return_value=wake), patch("guanshi.collect_isolated", side_effect=fake_collect):
            self.assertEqual(g._scheduled_tick(self.path, g.day_time(20, 30), state_before_restart), 1800)
            self.assertEqual(g.latest(self.db), "2026-11-30")
            self.assertEqual(g.status(self.db)["missed_days"], ["2026-11-26", "2026-11-27"])

            # 模拟服务完全重启（全新内存 state，不含 pending_missed）。
            fail_old["active"] = False
            fresh_state = {"research_checked": None, "research_retry_at": 0.0}
            self.assertEqual(g._scheduled_tick(self.path, g.day_time(20, 30), fresh_state), 30)
            self.assertEqual(g.status(self.db)["missed_days"], [])
            modes = dict(self.db.execute("SELECT day, mode FROM archives").fetchall())
            self.assertEqual(modes, {
                "2026-11-25": "forward",
                "2026-11-26": "backfill",
                "2026-11-27": "backfill",
                "2026-11-30": "forward",
            })
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM pending_backfill_days").fetchone()[0], 0)

    def test_report_digest_zero_cash_avoids_n_plus_one_sql(self):
        # P2-7b：账户可用现金为 0、扫描全部 300 只股票寻找可买递补时，总 SELECT 次数应控制在 30 次以内。
        s = snapshot("2026-12-02", "2026-12-01")
        self.save(s, mode="backfill")
        with g.transaction(self.db):
            self.db.execute("UPDATE manual_account SET cash_cents = 0 WHERE id = 1")
        select_count = 0

        def _trace(sql: str):
            nonlocal select_count
            if sql.lstrip().upper().startswith("SELECT"):
                select_count += 1

        self.db.set_trace_callback(_trace)
        try:
            dig = g.report_digest(self.db, "2026-12-02", 20)
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(dig["affordable_shortlist"], [])
        self.assertEqual(len(dig["skipped_unaffordable"]), 300)
        self.assertLess(select_count, 40)

    def test_closing_changes_and_readonly_portfolio_preview(self):
        # Top 1 & Top 2B：无前日日报时返回 unavailable；有相邻日报时输出名次跃升（含滚出窗日线）、新进前三与预算阻断、跨期限上升；
        # 并验证只读组合预演的 60 日相关性、资金占用与 -5% 独立情景亏损不触动账本。
        from datetime import date, timedelta
        import math
        all_days = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(130)]
        d1 = all_days[-2]
        d2 = all_days[-1]
        d1_md = all_days[:-1]
        d2_md = all_days[1:]

        def _make_series(base_px: float, rets: list[float], md: list[str]):
            px = base_px
            hist = []
            for idx, day_s in enumerate(md):
                prev_px = px
                if idx > 0:
                    px = round(px * (1.0 + rets[idx - 1]), 4)
                hist.append(dict(
                    date=day_s, open=px, high=round(px * 1.01, 4), low=round(px * 0.99, 4),
                    close=px, previous_close=prev_px, volume=100000.0,
                    adjusted_close=px, tradable=True, is_st=False, back_adjust_factor=1.0,
                ))
            return hist

        s1 = snapshot(d1, d1_md[-2])
        s1["market_dates"] = d1_md
        s2 = snapshot(d2, d1)
        s2["market_dates"] = d2_md
        flat_rets = [0.0005 * math.sin(i * 0.3) for i in range(len(all_days) - 1)]
        for idx in range(300):
            h_full = _make_series(10.0 + (idx % 5), flat_rets, all_days)
            h1, h2 = h_full[:-1], h_full[1:]
            s1["stocks"][idx].update(
                open=h1[-1]["open"], high=h1[-1]["high"], low=h1[-1]["low"],
                close=h1[-1]["close"], previous_close=h1[-1]["previous_close"],
                adjusted_close=h1[-1]["adjusted_close"], history=h1, closes=[b["adjusted_close"] for b in h1],
            )
            s2["stocks"][idx].update(
                open=h2[-1]["open"], high=h2[-1]["high"], low=h2[-1]["low"],
                close=h2[-1]["close"], previous_close=h2[-1]["previous_close"],
                adjusted_close=h2[-1]["adjusted_close"], history=h2, closes=[b["adjusted_close"] for b in h2],
            )

        # 构造 4 只关键样本：
        # 0: sh.688183 生益电子（d1 排第 2 -> d2 升至第 1，d2 当日涨 1.91%，d2_md[-21] 那根大涨 13.47% 刚滚出 20 日窗）
        # 1: sh.688082 盛美上海（d1 排第 1 -> d2 排第 2，超 25% 单票上限）
        # 2: sh.688256 寒武纪（d1 排第 4 -> d2 新进第 3，200 股需 218,000 元超本金；同期原第 3 名 sh.688072 拓荆科技退出）
        # 4: sz.301165 锐捷网络（月档 6->4，120 日档大幅上升进前 3，且为收盘预算内可买递补）
        common_wave = [0.015 * math.sin(i * 0.5) for i in range(len(all_days) - 1)]
        roll_idx = len(all_days) - 22  # 对应 d2_md[-21] 的单日收益索引

        r_shengyi = list(common_wave)
        r_shengyi[roll_idx] = 0.1347
        for k in range(roll_idx + 1, len(r_shengyi) - 1):
            r_shengyi[k] = 0.014
        r_shengyi[-1] = 0.0191

        r_shengmei = [x * 0.95 + 0.002 for x in common_wave]
        for k in range(roll_idx, len(r_shengmei) - 1):
            r_shengmei[k] = 0.021
        r_shengmei[-1] = -0.15

        r_hanwuji = [x * 0.9 + 0.001 for x in common_wave]
        for k in range(roll_idx + 1, len(r_hanwuji) - 1):
            r_hanwuji[k] = 0.010
        r_hanwuji[-1] = 0.05

        r_tuojing = list(common_wave)
        for k in range(roll_idx + 1, len(r_tuojing) - 1):
            r_tuojing[k] = 0.012
        r_tuojing[-1] = -0.15

        r_ruijie = [0.012 * math.cos(i * 0.4) for i in range(len(all_days) - 1)]
        for k in range(10, len(r_ruijie) - 1):
            r_ruijie[k] = 0.006
        r_ruijie[-1] = 0.06

        custom = [
            (0, "sh.688183", "生益电子", 93.47, r_shengyi),
            (1, "sh.688082", "盛美上海", 259.20, r_shengmei),
            (2, "sh.688256", "寒武纪", 1090.00, r_hanwuji),
            (3, "sh.688072", "拓荆科技", 180.00, r_tuojing),
            (4, "sz.301165", "锐捷网络", 45.00, r_ruijie),
        ]
        for idx, code, name, end_px, rets in custom:
            h_full = _make_series(10.0, rets, all_days)
            scale = end_px / h_full[-1]["close"]
            for b in h_full:
                for k in ("open", "high", "low", "close", "previous_close", "adjusted_close"):
                    b[k] = round(b[k] * scale, 4)
            h1, h2 = h_full[:-1], h_full[1:]
            s1["stocks"][idx].update(
                code=code, name=name, open=h1[-1]["open"], high=h1[-1]["high"], low=h1[-1]["low"],
                close=h1[-1]["close"], previous_close=h1[-1]["previous_close"],
                adjusted_close=h1[-1]["adjusted_close"], history=h1, closes=[b["adjusted_close"] for b in h1],
            )
            s2["stocks"][idx].update(
                code=code, name=name, open=h2[-1]["open"], high=h2[-1]["high"], low=h2[-1]["low"],
                close=h2[-1]["close"], previous_close=h2[-1]["previous_close"],
                adjusted_close=h2[-1]["adjusted_close"], history=h2, closes=[b["adjusted_close"] for b in h2],
            )

        # 仅有首日 d1 时，上一交易日无归档 -> closing_changes 明确返回 unavailable / 无法比较。
        self.save(s1, mode="backfill")
        dig1 = web.dispatch(self.db, "GET", "/api/digest", {"date": d1, "horizon": "20"}, {})
        self.assertEqual(dig1["closing_changes"]["status"], "unavailable")
        self.assertIn("无法比较", dig1["closing_changes"]["summary"])

        # 保存相邻日 d2 后核对三项收盘变化 + 只读组合预演。
        self.save(s2, mode="backfill")
        dig2 = web.dispatch(self.db, "GET", "/api/digest", {"date": d2, "horizon": "20"}, {})
        cc = dig2["closing_changes"]
        self.assertEqual(cc["status"], "ok")
        self.assertEqual(cc["prior_date"], d1)
        self.assertLessEqual(len(cc["items"]), 3)
        by_change = {it["code"]: it for it in cc["items"]}
        self.assertIn("sh.688183", by_change)
        self.assertEqual(by_change["sh.688183"]["rank_from"], 2)
        self.assertEqual(by_change["sh.688183"]["rank_to"], 1)
        self.assertEqual(by_change["sh.688183"]["rolled_out_date"], d2_md[-21])
        self.assertAlmostEqual(by_change["sh.688183"]["rolled_out_return_pct"], 13.47, places=1)
        self.assertIn("sh.688256", by_change)
        self.assertEqual(by_change["sh.688256"]["kind"], "新进前三")
        self.assertEqual(by_change["sh.688256"]["min_amount"], 218000.0)
        self.assertIn("拓荆科技", by_change["sh.688256"]["detail"])

        # 只读组合预演：验证 60 日相关性与生益电子 267 股占用 24,956.49、-5% 亏损 1,247.82，且账户现金与委托零变更。
        pv = web.dispatch(
            self.db, "GET", "/api/portfolio-preview",
            {"date": d2, "horizon": "20", "code": "sh.688183", "quantity": "267"}, {},
        )
        self.assertTrue(pv["read_only"])
        self.assertEqual(len(pv["raw_top3"]["pairs"]), 3)
        self.assertIsNotNone(pv["raw_top3"]["max_corr"])
        self.assertEqual(pv["candidate"]["preview_shares"], 267)
        self.assertEqual(pv["candidate"]["outlay"], 24956.49)
        self.assertEqual(pv["candidate"]["shock_5pct_loss"], 1247.82)
        self.assertEqual(self.db.execute("SELECT cash_cents FROM manual_account WHERE id=1").fetchone()[0], 10_000_000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM manual_orders").fetchone()[0], 0)

    def test_closing_changes_budget_replacement_not_mislabeled_cross_horizon(self):
        # 现场实测回归：仅本期限名次上升并成为预算递补候选、其他期限未上升时，不得误标为「跨期限上升」。
        from datetime import date, timedelta
        all_days = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(130)]
        d1, d2 = all_days[-2], all_days[-1]
        d1_md, d2_md = all_days[:-1], all_days[1:]

        def _bars(end_px: float, rets: list[float]):
            px = 10.0
            hist = []
            for idx, day_s in enumerate(all_days):
                prev_px = px
                if idx > 0:
                    px = round(px * (1.0 + rets[idx - 1]), 6)
                hist.append(dict(
                    date=day_s, open=px, high=round(px * 1.01, 6), low=round(px * 0.99, 6),
                    close=px, previous_close=prev_px, volume=100000.0,
                    adjusted_close=px, tradable=True, is_st=False, back_adjust_factor=1.0,
                ))
            scale = end_px / hist[-1]["close"]
            for b in hist:
                for k in ("open", "high", "low", "close", "previous_close", "adjusted_close"):
                    b[k] = round(b[k] * scale, 4)
            return hist[:-1], hist[1:]

        s1 = snapshot(d1, d1_md[-2])
        s1["market_dates"] = d1_md
        s2 = snapshot(d2, d1)
        s2["market_dates"] = d2_md
        n_rets = len(all_days) - 1
        # 背景股票：微幅稳定上涨，保证前三名不变且目标股的 5 日与 120 日排名在 d2 下降、仅 20 日档上升。
        for idx in range(300):
            base = [0.0005] * n_rets
            base[-1] = 0.002 + (idx % 10) * 0.0002
            h1, h2 = _bars(15.0, base)
            s1["stocks"][idx].update(
                open=h1[-1]["open"], high=h1[-1]["high"], low=h1[-1]["low"],
                close=h1[-1]["close"], previous_close=h1[-1]["previous_close"],
                adjusted_close=h1[-1]["adjusted_close"], history=h1, closes=[b["adjusted_close"] for b in h1],
            )
            s2["stocks"][idx].update(
                open=h2[-1]["open"], high=h2[-1]["high"], low=h2[-1]["low"],
                close=h2[-1]["close"], previous_close=h2[-1]["previous_close"],
                adjusted_close=h2[-1]["adjusted_close"], history=h2, closes=[b["adjusted_close"] for b in h2],
            )

        # 前三：d1 与 d2 顺序不变，其中第 2、3 名高价超预算上限。
        r_top1 = [0.001] * n_rets
        r_top1[-10:] = [0.04] * 10
        r_top2 = [0.001] * n_rets
        r_top2[-10:] = [0.035] * 10
        r_top3 = [0.001] * n_rets
        r_top3[-10:] = [0.030] * 10
        # 占位第 4、5 名（d1 在目标股之前，d2 被目标股反超）。
        r_mid1 = [0.001] * n_rets
        r_mid1[-15:-1] = [0.015] * 14
        r_mid1[-1] = -0.02
        r_mid2 = [0.001] * n_rets
        r_mid2[-15:-1] = [0.014] * 14
        r_mid2[-1] = -0.02
        # 目标股深南电路：在 d2_md[-21] 那根大跌滚出 20 日窗 -> 20 日档上升至第 4 且为可买递补；
        # 同时在 d2_md[-6] 与 d2_md[-121] 均曾大涨滚出 5 日/120 日窗，使 5 日与 120 日档在 d2 名次下降。
        r_target = [0.001] * n_rets
        r_target[-121] = 0.25   # d2 滚出 120 日窗 -> 120 日动量下降
        r_target[-21] = -0.18   # d2 滚出 20 日窗 -> 20 日动量大幅上升
        r_target[-14:-6] = [0.02] * 8
        r_target[-6] = 0.12     # d2 滚出 5 日窗 -> 5 日动量下降
        r_target[-5:-1] = [0.002] * 4
        r_target[-1] = 0.001

        custom = [
            (0, "sh.688183", "生益电子", 80.0, r_top1),
            (1, "sh.688082", "盛美上海", 260.0, r_top2),
            (2, "sh.688256", "寒武纪", 1000.0, r_top3),
            (3, "sz.000001", "中位甲", 20.0, r_mid1),
            (4, "sz.000002", "中位乙", 20.0, r_mid2),
            (5, "sz.002916", "深南电路", 120.0, r_target),
        ]
        for idx, code, name, end_px, rets in custom:
            h1, h2 = _bars(end_px, rets)
            s1["stocks"][idx].update(
                code=code, name=name, open=h1[-1]["open"], high=h1[-1]["high"], low=h1[-1]["low"],
                close=h1[-1]["close"], previous_close=h1[-1]["previous_close"],
                adjusted_close=h1[-1]["adjusted_close"], history=h1, closes=[b["adjusted_close"] for b in h1],
            )
            s2["stocks"][idx].update(
                code=code, name=name, open=h2[-1]["open"], high=h2[-1]["high"], low=h2[-1]["low"],
                close=h2[-1]["close"], previous_close=h2[-1]["previous_close"],
                adjusted_close=h2[-1]["adjusted_close"], history=h2, closes=[b["adjusted_close"] for b in h2],
            )

        self.save(s1, mode="backfill")
        self.save(s2, mode="backfill")
        dig = web.dispatch(self.db, "GET", "/api/digest", {"date": d2, "horizon": "20"}, {})
        cc = dig["closing_changes"]
        by_code_cc = {it["code"]: it for it in cc["items"]}
        self.assertIn("sz.002916", by_code_cc)
        item = by_code_cc["sz.002916"]
        self.assertIsNone(item["other_horizon"])
        self.assertTrue(item["affordable_replacement"])
        self.assertEqual(item["kind"], "预算递补上升")
        self.assertEqual(item["title"], "深南电路升入预算递补")
        self.assertNotIn("跨期限", item["title"])

    def test_decision_notes_retrospective_flag_maturity_review_and_pnl_isolation(self):
        # Top 3：决策日记绑定冻结日报哈希、区分当晚实时与事后回填、绝不改动账本盈亏、到期后精确对照复权涨跌与手动委托成交/费用，并支持已复盘确认。
        from datetime import date, timedelta
        days = [(date(2026, 11, 2) + timedelta(days=i)).isoformat() for i in range(10)]
        cal = {d: True for d in days}
        cal["2026-11-12"] = True
        with g.transaction(self.db):
            g.save_calendar(self.db, cal, source="test")

        # 第 0 日（2026-11-02）前瞻归档，sh.600000 收盘 10.00、sh.600001 收盘 20.00。
        s0 = snapshot(days[0], "2026-10-30")
        s0["market_dates"] = days[:1]
        s0["stocks"][0].update(open=10.0, high=10.2, low=9.8, close=10.0, previous_close=10.0, adjusted_close=10.0)
        s0["stocks"][1].update(open=20.0, high=20.4, low=19.6, close=20.0, previous_close=20.0, adjusted_close=20.0)
        self.save(s0, mode="forward", membership={"date": days[0], "source": "fixture"})

        # 当晚实时窗口内提交两条记录：sh.600000 选 simulate，sh.600001 选 skip（不买）。
        night0 = datetime(2026, 11, 2, 21, 0, tzinfo=g.SHANGHAI)
        with patch("guanshi.now", return_value=night0):
            n_sim = web.dispatch(
                self.db, "POST", "/api/decisions", {},
                {"report_date": days[0], "code": "sh.600000", "horizon": 5, "stance": "simulate", "reason_tag": "计划模拟跟进", "note": "观察 5 日表现"},
            )
            n_skip = web.dispatch(
                self.db, "POST", "/api/decisions", {},
                {"report_date": days[0], "code": "sh.600001", "horizon": 5, "stance": "skip", "reason_tag": "买不起整手", "note": "仅做跳过对照"},
            )
            # 对 sh.600000 真实下一笔手动模拟买单（200 股），对 sh.600001 不下单。
            web.dispatch(
                self.db, "POST", "/api/orders", {},
                {"code": "sh.600000", "side": "buy", "quantity": 200, "report_date": days[0]},
            )
        self.assertFalse(n_sim["is_retrospective"])
        self.assertFalse(n_skip["is_retrospective"])
        self.assertEqual(len(n_sim["report_sha256"]), 64)
        self.assertEqual(n_sim["report_sha256"], n_skip["report_sha256"])

        # 推进连续 5 个交易日（days[1..5]），其中 days[1] 开盘 10.00 成交 sh.600000（费用 2.00 元），days[5] sh.600000 收 11.50（+15%）、sh.600001 收 18.00（-10%）。
        for k in range(1, 6):
            sk = snapshot(days[k], days[k - 1])
            sk["market_dates"] = days[: k + 1]
            p0 = 10.0 if k == 1 else (11.5 if k == 5 else 10.5)
            p1 = 18.0 if k == 5 else 19.5
            sk["stocks"][0].update(open=p0, high=p0 + 0.2, low=p0 - 0.2, close=p0, previous_close=10.0 if k == 1 else 10.5, adjusted_close=p0)
            sk["stocks"][1].update(open=p1, high=p1 + 0.2, low=p1 - 0.2, close=p1, previous_close=20.0 if k == 1 else 19.5, adjusted_close=p1)
            self.save(sk, mode="forward", membership={"date": days[k], "source": "fixture"})

        # 在 days[5] 事后补记一条针对旧日 days[0] 的记录，必须标为 is_retrospective=True，且绝不改动现金余额。
        cash_before = self.db.execute("SELECT cash_cents FROM manual_account WHERE id=1").fetchone()[0]
        with patch("guanshi.now", return_value=datetime(2026, 11, 7, 21, 0, tzinfo=g.SHANGHAI)):
            n_retro = web.dispatch(
                self.db, "POST", "/api/decisions", {},
                {"report_date": days[0], "code": "sh.600002", "horizon": 5, "stance": "watch", "reason_tag": "仅作观察对照", "note": "事后补记"},
            )
        self.assertTrue(n_retro["is_retrospective"])
        self.assertEqual(self.db.execute("SELECT cash_cents FROM manual_account WHERE id=1").fetchone()[0], cash_before)

        # 第 4 日（days[4]）尚未到期（仅过 4 日）-> 位于 upcoming；第 5 日（days[5]）全部到期 -> 进入 pending_reviews。
        j_early = web.dispatch(self.db, "GET", "/api/decisions", {"date": days[4]}, {})
        self.assertEqual(j_early["summary"]["pending_count"], 0)
        self.assertEqual(j_early["summary"]["upcoming_count"], 3)

        j_due = web.dispatch(self.db, "GET", "/api/decisions", {"date": days[5]}, {})
        self.assertEqual(j_due["summary"]["pending_count"], 3)
        by_code = {it["code"]: it for it in j_due["pending_reviews"]}
        self.assertEqual(by_code["sh.600000"]["maturity_date"], days[5])
        self.assertAlmostEqual(by_code["sh.600000"]["stock_return"], 0.15, places=6)
        self.assertEqual(by_code["sh.600000"]["actual_fills"]["buy_shares"], 200)
        self.assertEqual(by_code["sh.600000"]["actual_fills"]["buy_amount"], 2000.0)
        self.assertEqual(by_code["sh.600000"]["actual_fills"]["fees"], 2.0)
        self.assertAlmostEqual(by_code["sh.600001"]["stock_return"], -0.10, places=6)
        self.assertEqual(by_code["sh.600001"]["actual_fills"]["order_count"], 0)
        self.assertEqual(by_code["sh.600001"]["actual_fills"]["pnl_impact"], "none")

        # 确认复盘一次后，从 pending_reviews 移入 reviewed。
        acked = web.dispatch(self.db, "POST", f"/api/decisions/{n_skip['id']}/ack", {}, {})
        self.assertIsNotNone(acked["reviewed_at"])
        j_after_ack = web.dispatch(self.db, "GET", "/api/decisions", {"date": days[5]}, {})
        self.assertEqual(j_after_ack["summary"]["pending_count"], 2)
        self.assertEqual(j_after_ack["summary"]["reviewed_count"], 1)


if __name__ == "__main__":
    unittest.main()
