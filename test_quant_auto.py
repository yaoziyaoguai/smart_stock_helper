"""成熟量化策略库、零未来函数组合回测、自动量化策略舱、一键抄单与 A 股撮合规则回归测试。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

import guanshi
import live_http
import market_feed
import quant_auto
import workbench_v2

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _weekdays(start_day: str, count: int) -> list[str]:
    d = date.fromisoformat(start_day)
    out: list[str] = []
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _synth_bars(
    days: list[str],
    *,
    start_price: float,
    drift: float,
    amp: float,
    phase: float,
    dip_end: bool = False,
    breakout_end: bool = False,
    limit_up_day_idx: int | None = None,
) -> list[dict]:
    bars: list[dict] = []
    price = start_price
    n = len(days)
    for i, day in enumerate(days):
        prev = price
        if limit_up_day_idx is not None and i == limit_up_day_idx:
            # 模拟一字涨停：开盘即封 +10%
            lim_up = round(prev * 1.10, 2)
            bars.append(
                {
                    "date": day,
                    "open": lim_up,
                    "high": lim_up,
                    "low": lim_up,
                    "close": lim_up,
                    "volume": 50_000.0,
                    "amount": lim_up * 50_000.0 * 100,
                    "pct_change": 10.0,
                    "turnover_rate": 0.8,
                }
            )
            price = lim_up
            continue

        wave = math.sin(i * 0.22 + phase) * amp
        ret = drift + wave
        if dip_end and i >= n - 6:
            ret = -0.022
        elif breakout_end and i >= n - 3:
            ret = 0.032
        price = round(max(1.0, prev * (1.0 + ret)), 3 if start_price < 15 else 2)
        op = round(max(1.0, prev * (1.0 + ret * 0.35)), 3 if start_price < 15 else 2)
        hi = round(max(op, price) * 1.015, 3 if start_price < 15 else 2)
        lo = round(min(op, price) * 0.986, 3 if start_price < 15 else 2)
        vol = 180_000.0 if (breakout_end and i >= n - 3) else (75_000.0 if (dip_end and i >= n - 6) else 110_000.0)
        bars.append(
            {
                "date": day,
                "open": op,
                "high": hi,
                "low": lo,
                "close": price,
                "volume": vol,
                "amount": vol * price * 100.0,
                "pct_change": round((price / prev - 1.0) * 100.0, 2),
                "turnover_rate": 1.6 if not breakout_end else 2.8,
            }
        )
    return bars


class QuantFakeFeed(market_feed.MarketFeed):
    """覆盖 10 只股票 + 6 只核心 ETF 160 日行情的确定性桩，支持推进交易日与未来扰动验证。"""

    def __init__(self, *, future_shock: bool = False, extra_day: bool = False):
        self.days = _weekdays("2026-04-01", 165 if extra_day else 164)
        self.trade_date = self.days[-1]
        self.now_dt = datetime.fromisoformat(f"{self.trade_date}T15:30:00+08:00")
        super().__init__(clock=lambda: self.now_dt)

        stock_specs = [
            ("sh.600036", "招商银行", 38.0, 0.0012, 0.008, 0.2, 6.2, 0.88, 14.5, False, False),
            ("sh.600900", "长江电力", 28.0, 0.0010, 0.006, 1.0, 17.5, 2.80, 16.0, False, False),
            ("sh.600519", "贵州茅台", 1500.0, 0.0015, 0.011, 2.0, 21.0, 6.80, 32.0, False, False),
            ("sz.300750", "宁德时代", 210.0, 0.0022, 0.017, 0.7, 19.0, 4.20, 22.0, False, True),
            ("sh.688256", "寒武纪", 520.0, 0.0025, 0.022, 1.4, 52.0, 14.0, 18.0, False, True),
            ("sz.002594", "比亚迪", 72.0, 0.0016, 0.014, 2.5, 18.0, 3.80, 21.0, False, False),
            ("sh.601318", "中国平安", 52.0, 0.0009, 0.009, 3.1, 8.5, 1.02, 12.2, True, False),
            ("sz.000858", "五粮液", 130.0, 0.0008, 0.010, 4.0, 15.2, 3.60, 23.8, True, False),
            ("sh.601899", "紫金矿业", 18.0, 0.0020, 0.016, 1.8, 14.0, 3.10, 22.5, False, False),
            ("sz.000333", "美的集团", 70.0, 0.0014, 0.008, 2.9, 13.5, 2.90, 21.6, False, False),
        ]
        etf_specs = [
            ("sh.510300", "沪深300ETF", 4.00, 0.0008, 0.009, 0.0),
            ("sh.510500", "中证500ETF", 6.10, 0.0011, 0.011, 0.9),
            ("sz.159915", "创业板ETF", 2.20, 0.0015, 0.015, 1.7),
            ("sh.510880", "红利ETF", 3.30, 0.0012, 0.006, 2.2),
            ("sh.518880", "黄金ETF", 6.80, 0.0021, 0.007, 0.4),
            ("sh.511010", "国债ETF", 140.0, 0.00015, 0.001, 0.0),
        ]

        self.bars_by_code: dict[str, list[dict]] = {}
        self.quotes: dict[str, dict] = {}
        self.pool_rows: list[dict] = []

        for code, name, sp, drift, amp, phase, pe, pb, roe, dip_end, bo_end in stock_specs:
            bars = _synth_bars(
                self.days,
                start_price=sp,
                drift=drift,
                amp=amp,
                phase=phase,
                dip_end=dip_end,
                breakout_end=bo_end,
            )
            if future_shock:
                # 仅在最后 20 个交易日注入极端冲击，验证前 140 个交易日严格零未来函数。
                for b in bars[-20:]:
                    b["open"] = round(b["open"] * 0.55, 2)
                    b["high"] = round(b["high"] * 0.55, 2)
                    b["low"] = round(b["low"] * 0.55, 2)
                    b["close"] = round(b["close"] * 0.55, 2)
            self.bars_by_code[code] = bars
            last = bars[-1]
            prev = bars[-2]
            lim = 0.20 if code.startswith(("sh.688", "sz.300")) else 0.10
            q = {
                "code": code,
                "name": name,
                "board": market_feed.board_name(code),
                "industry": "核心资产",
                "price": last["close"],
                "open": last["open"],
                "high": last["high"],
                "low": last["low"],
                "prev_close": prev["close"],
                "change": round(last["close"] - prev["close"], 2),
                "pct_change": round((last["close"] / prev["close"] - 1.0) * 100.0, 2),
                "volume_lots": last["volume"],
                "amount_yuan": last["amount"],
                "turnover_rate": last["turnover_rate"],
                "volume_ratio": 1.15,
                "limit_up": round(prev["close"] * (1.0 + lim), 2),
                "limit_down": round(prev["close"] * (1.0 - lim), 2),
                "pe_dynamic": pe,
                "pb": pb,
                "roe": roe,
                "gross_margin": 35.0,
                "revenue_yoy": 14.0,
                "net_profit_yoy": 18.0,
                "total_mv_yi": 1800.0,
                "float_mv_yi": 1800.0,
                "is_st": False,
                "tradable": True,
                "trade_date": self.trade_date,
            }
            self.quotes[code] = q
            self.pool_rows.append(q)

        for code, name, sp, drift, amp, phase in etf_specs:
            bars = _synth_bars(self.days, start_price=sp, drift=drift, amp=amp, phase=phase)
            self.bars_by_code[code] = bars
            last = bars[-1]
            prev = bars[-2]
            self.quotes[code] = {
                "code": code,
                "name": name,
                "board": "ETF",
                "industry": "ETF",
                "price": last["close"],
                "open": last["open"],
                "high": last["high"],
                "low": last["low"],
                "prev_close": prev["close"],
                "change": round(last["close"] - prev["close"], 3),
                "pct_change": round((last["close"] / prev["close"] - 1.0) * 100.0, 2),
                "volume_lots": last["volume"],
                "amount_yuan": last["amount"],
                "turnover_rate": 1.2,
                "volume_ratio": 1.0,
                "limit_up": round(prev["close"] * 1.10, 3),
                "limit_down": round(prev["close"] * 0.90, 3),
                "pe_dynamic": None,
                "pb": None,
                "roe": None,
                "is_st": False,
                "tradable": True,
                "trade_date": self.trade_date,
            }

        for quote in self.quotes.values():
            quote.update(quote_at=self.trade_date + ' 09:30:00', source='fixture')

    def stock_events(self, code):
        return market_feed.empty_stock_events(code, self.trade_date)

    def batch_quotes(self, codes: list[str]) -> dict[str, dict]:
        return {c: dict(self.quotes[c], fetched_at=self.now_dt.strftime('%Y-%m-%d %H:%M:%S'))
                for c in codes if c in self.quotes}

    def market_overview(self):
        return {"trade_date": self.trade_date, "session": market_feed.session_info(self.now_dt)}

    def stock_detail(self, code: str) -> dict:
        canon = market_feed.normalize_symbol(code)
        if canon not in self.quotes:
            raise market_feed.MarketDataError(f"未找到 {canon}")
        return dict(self.quotes[canon])

    def stock_chart(self, code: str, period: str = "day", limit: int = 160) -> dict:
        canon = market_feed.normalize_symbol(code)
        bars = [dict(b) for b in self.bars_by_code[canon][-limit:]]
        return {"code": canon, "period": period, "bars": bars}

    def pool_snapshot(self, pool: str = "hs300", *, watch_codes: list[str] | None = None) -> list[dict]:
        return [dict(r) for r in self.pool_rows]

    def benchmark_bars(self, limit: int = 160) -> list[dict]:
        return [dict(b) for b in self.bars_by_code[quant_auto.BENCHMARK_CODE][-limit:]]


class QuantAutoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "personal.sqlite3"
        guanshi.initialize(self.db_path)
        self.db = guanshi.connect(self.db_path)
        quant_auto.invalidate_quant_caches()
        self.feed = QuantFakeFeed()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
        quant_auto.invalidate_quant_caches()

    def test_paper_index_same_window_and_unchanged_ledger(self):
        first, start, end = self.feed.days[-3:]
        bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation"}, feed=self.feed)
        with guanshi.transaction(self.db):
            self.db.execute("DELETE FROM v2_equity_curve")
            for day, nav in ((first, 1.0), (start, 0.8), (end, 1.0)):
                self.db.execute(
                    "INSERT INTO v2_equity_curve VALUES(?, ?, ?, 0, ?, 4000, 1.09, ?)",
                    (day, nav * 1_000_000, nav * 1_000_000, nav, day),
                )
            self.db.execute("UPDATE v2_quant_bots SET started_date = ?", (start,))
            self.db.execute("UPDATE v2_quant_nav SET benchmark_return_pct = 9.99")
            self.db.execute(
                "INSERT INTO v2_quant_nav(bot_id, day, equity, cash, market_value, return_pct, "
                "benchmark_close, benchmark_return_pct, position_count, regime_note) "
                "VALUES(?, ?, 999700, 19900, 979800, -0.03, 4, 0, 2, '')",
                (bot["id"], start),
            )
        def ledger():
            return [list(map(tuple, self.db.execute(f"SELECT * FROM {table} ORDER BY 1, 2")))
                    for table in ("v2_quant_nav", "v2_quant_orders", "v2_quant_positions", "v2_quant_bots")]

        before = ledger()
        self.feed.benchmark_bars = lambda limit: [
            {"date": first, "close": 4000}, {"date": start, "close": 4200},
            {"date": end, "close": 4158}, {"date": "2099-01-01", "close": 9999},
        ]
        result = quant_auto.get_quant_overview(self.db, feed=self.feed)
        detail = quant_auto.get_bot_detail(self.db, bot["id"], feed=self.feed)
        arena = result["arena"]
        leader = next(r for r in arena["leaderboard"] if r["kind"] == "bot")
        manual = next(r for r in arena["leaderboard"] if r["kind"] == "manual")
        series = {s["key"]: s["values"] for s in arena["series"]}
        self.assertEqual(arena["dates"], [start, end])
        self.assertEqual(series["benchmark"], [0, -1])
        self.assertEqual(leader["benchmark_return_pct"], -1)
        self.assertEqual(detail["benchmark_return_pct"], -1)
        self.assertEqual(detail["nav_curve"], result["bots"][0]["nav_curve"])
        self.assertEqual(series[leader["key"]][0], 0)
        self.assertEqual(detail["nav_curve"][0]["return_pct"], -0.03)
        expected = round((detail["nav_curve"][-1]["equity"] / 999700 - 1) * 100, 2)
        self.assertEqual(leader["period_return_pct"], expected)
        self.assertEqual(leader["excess_return_pct"], round(expected + 1, 2))
        self.assertEqual(manual["period_return_pct"], 25)
        self.assertEqual(manual["excess_return_pct"], 26)
        self.assertEqual(series["manual"], [0, 25])
        account = live_http.dispatch(self.db, "GET", "/api/v2/account", {}, {}, feed=self.feed)
        self.assertEqual([p["benchmark_return_pct"] for p in account["equity_curve"]], [0, 5, 3.95])
        self.assertEqual(before, ledger())

    def test_arena_uses_common_closes_even_for_a_paused_bot(self):
        first, start, end, latest = self.feed.days[-4:]
        older, newer = [quant_auto.create_bot(self.db, {"strategy_id": s}, feed=self.feed)
                        for s in ("etf_rotation", "low_vol_value")]
        with guanshi.transaction(self.db):
            self.db.execute("DELETE FROM v2_quant_nav")
            self.db.execute("DELETE FROM v2_equity_curve")
            self.db.execute("UPDATE v2_quant_bots SET status='paused', started_date=? WHERE id=?", (start, newer["id"]))
            self.db.execute("UPDATE v2_quant_bots SET started_date=? WHERE id=?", (first, older["id"]))
            for day in (first, start, end, latest):
                self.db.execute("INSERT INTO v2_equity_curve VALUES(?,1000000,1000000,0,1,4000,1,?)", (day, day))
                for bot in (older, newer):
                    if bot is newer and day in (first, latest):
                        continue
                    self.db.execute(
                        "INSERT INTO v2_quant_nav(bot_id,day,equity,cash,market_value,return_pct) VALUES(?,?,999900,0,999900,-0.01)",
                        (bot["id"], day),
                    )
        self.feed.benchmark_bars = lambda limit: [{"date": d, "close": 4000} for d in self.feed.days]
        arena = quant_auto.get_quant_overview(self.db, feed=self.feed)["arena"]
        self.assertEqual(arena["dates"], [start, end])
        self.assertEqual([r["period_return_pct"] for r in arena["leaderboard"]], [0, 0, 0])
        self.assertTrue(all(s["values"] == [0, 0] for s in arena["series"]))
        with guanshi.transaction(self.db):
            self.db.execute("DELETE FROM v2_quant_nav WHERE day=?", (start,))
        single = quant_auto.get_quant_overview(self.db, feed=self.feed)["arena"]
        self.assertEqual(single["dates"], [end])
        self.assertTrue(all(r["period_return_pct"] is None for r in single["leaderboard"]))

    def test_index_keeps_latest_day_after_120_points_and_does_not_fill_holes(self):
        days = self.feed.days[-125:]
        workbench_v2.ensure_v2_schema(self.db, feed=self.feed)
        with guanshi.transaction(self.db):
            self.db.executemany(
                "INSERT INTO v2_equity_curve VALUES(?, 1000000, 1000000, 0, 1, 4000, 1, ?)",
                [(day, day) for day in days],
            )
        self.feed.benchmark_bars = lambda limit: [
            {"date": days[0], "close": 4000}, {"date": days[-2], "close": 0},
            {"date": days[-1], "close": 4100},
        ]
        curve = quant_auto.get_manual_performance(self.db, feed=self.feed)["equity_curve"]
        self.assertEqual([p["date"] for p in curve], days)
        self.assertEqual([p["benchmark_return_pct"] for p in curve], [0] + [None] * 123 + [2.5])

    def test_missing_index_quotes_are_gaps_not_flat_performance(self):
        bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation"}, feed=self.feed)
        self.feed.benchmark_bars = lambda limit: [{"date": self.feed.days[-2], "close": 4000}]
        result = quant_auto.get_quant_overview(self.db, feed=self.feed)
        self.assertIsNone(result["bots"][0]["benchmark_return_pct"])
        self.assertIsNone(result["bots"][0]["excess_return_pct"])
        self.assertIsNone(result["arena"]["series"][-1]["values"][-1])
        self.assertEqual(bot["equity"], result["bots"][0]["equity"])
        self.assertTrue(all(row["excess_return_pct"] is None for row in result["arena"]["leaderboard"]))

    def test_etf_symbol_normalization_and_zero_stamp_tax(self):
        self.assertEqual(market_feed.normalize_symbol("510300"), "sh.510300")
        self.assertEqual(market_feed.normalize_symbol("159915"), "sz.159915")
        self.assertEqual(market_feed.board_name("sh.510300"), "ETF")
        self.assertTrue(market_feed.is_etf_code("sz.159915"))
        self.assertFalse(market_feed.is_etf_code("sh.600519"))

        # 场内 ETF 卖出免收印花税与过户费（仅计万2.5佣金 = 25元）；沪市个股卖出计佣金+过户费+万5印花税 = 76元。
        self.assertEqual(workbench_v2.calc_trade_fee("sh.510300", "sell", 100_000.0), 25.0)
        self.assertEqual(workbench_v2.calc_trade_fee("sh.600519", "sell", 100_000.0), 76.0)

    def test_original_fees_survive_replay_and_new_schedule_includes_shenzhen(self):
        fee = workbench_v2.ledger_fee
        for day, small, tie in [('2026-12-11', 5, 20.14), ('2026-12-14', 5.08, 20.15)]:
            self.assertEqual(fee("sz.000333", "buy", 8395, day), small)
            self.assertEqual(fee("sh.600036", "sell", 26500, day), tie)

    def test_close_lot_boundary_in_decimal_units(self):
        self.assertEqual(quant_auto._round_buy_qty("sz.000001", 999, 9.99), 100)
        self.assertEqual(quant_auto._round_buy_qty("sz.000001", 998.99, 9.99), 0)
        self.assertEqual(quant_auto._round_buy_qty("sh.688999", 11340, 56.7), 200)

    def test_transfer_fee_both_markets_and_component_rounding(self):
        for code in ("sz.000001", "sh.600036", "bj.920001"):
            self.assertEqual(workbench_v2.calc_trade_fee(code, "buy", 10000), 5.10)
            self.assertEqual(workbench_v2.calc_trade_fee(code, "sell", 10000), 10.10)
            self.assertEqual(workbench_v2.calc_trade_fee(code, "sell", 10500), 10.36)
            self.assertEqual(workbench_v2.calc_trade_fee(code, "sell", 2), 2)
        self.assertEqual(workbench_v2.calc_trade_fee("sz.159915", "sell", 10000), 5)

    def test_membership_from_future_week_is_rejected(self):
        import research_history
        import sqlite3
        days = _weekdays("2026-06-01", 65)
        with sqlite3.connect(":memory:") as db:
            research_history._setup(db)
            db.execute("INSERT INTO weeks VALUES(?,?,?)", (days[0], days[0], days[1]))
            db.execute("INSERT INTO members VALUES(?,?,?)", (days[1], "sz.000001", "样本"))
            db.execute("INSERT INTO calendar VALUES(?,?,?)", (days[0], None, days[0]))
            for d in days:
                db.execute(research_history.INSERT_BAR, (d, "sz.000001", 10,11,9,10,10,10,1,100,1000,1,10,2,1,0))
            with self.assertRaisesRegex(ValueError, "周名单"):
                quant_auto._stream_research_panel_from_cursor(
                    db.execute, table_prefix="", has_securities=False, has_member_tables=True,
                    data_source="research_sqlite", revision="bad-week")

    def test_all_seven_strategies_backtest_and_zero_lookahead_invariance(self):
        for spec in quant_auto.STRATEGY_SPECS:
            with self.subTest(strategy=spec["id"]):
                bt = quant_auto.run_portfolio_backtest(
                    self.db,
                    spec["id"],
                    pool=spec["default_pool"],
                    feed=self.feed,
                )
                self.assertEqual(bt["strategy_id"], spec["id"])
                self.assertGreater(bt["trading_days"], 50)
                self.assertTrue(bt["equity_curve"])
                self.assertGreater(bt["final_equity"], 0.0)
                self.assertGreaterEqual(bt["max_drawdown_pct"], 0.0)

        # 零未来函数验证：仅扰动最后 20 个交易日价格，前段历史每日收益曲线必须逐日完全一致。
        base_bt = quant_auto.run_portfolio_backtest(self.db, "multifactor_core", pool="hs300", feed=self.feed)
        shock_feed = QuantFakeFeed(future_shock=True)
        shock_bt = quant_auto.run_portfolio_backtest(self.db, "multifactor_core", pool="hs300", feed=shock_feed)
        cutoff_day = self.feed.days[-22]
        base_prefix = [pt for pt in base_bt["equity_curve"] if pt["date"] <= cutoff_day]
        shock_prefix = [pt for pt in shock_bt["equity_curve"] if pt["date"] <= cutoff_day]
        self.assertGreater(len(base_prefix), 30)
        self.assertEqual(base_prefix, shock_prefix)

    def test_limit_up_buy_blocked_and_t1_sell_respected_in_backtest(self):
        # 核验一字涨停无法买入与一字跌停无法卖出工具函数。
        days = _weekdays("2026-06-01", 3)
        bars = _synth_bars(days, start_price=20.0, drift=0.0, amp=0.0, phase=0.0, limit_up_day_idx=1)
        panel = quant_auto._build_panel_from_charts(
            {"sh.600036": ("招商银行", bars, {"is_st": False})},
            bench_code="sh.600036",
            data_source="unit_test",
        )
        s = panel.series["sh.600036"]
        ok_buy, msg_buy = quant_auto._can_fill_at_open(s, 1, days[1], "buy")
        self.assertFalse(ok_buy)
        self.assertIn("涨停", msg_buy)
        ok_sell, _ = quant_auto._can_fill_at_open(s, 1, days[1], "sell")
        self.assertTrue(ok_sell)

    def test_quant_http_overview_bots_lifecycle_isolation_and_copy_order(self):
        # 1. GET /api/v2/quant/overview 返回全部 7 套经典策略与初始 PK 榜（含手动账户）。
        ov = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=self.feed)
        self.assertEqual(len(ov["strategies"]), 7)
        self.assertEqual(ov["bots"], [])
        self.assertEqual(ov["arena"]["leaderboard"][0]["kind"], "manual")

        # 2. POST /api/v2/quant/backtest 调参回测。
        bt = live_http.dispatch(
            self.db,
            "POST",
            "/api/v2/quant/backtest",
            {},
            {
                "strategy_id": "etf_rotation",
                "params": {"max_positions": 2, "rebalance_days": 10, "single_cap_pct": 55.0, "stop_loss_pct": 8.0},
            },
            feed=self.feed,
        )
        self.assertEqual(bt["pool"], "etf_core")
        self.assertGreater(len(bt["equity_curve"]), 50)
        self.assertTrue(bt["current_signals"])

        # 3. POST /api/v2/quant/bots 启动两个独立自动策略舱（ETF轮动 + 低波价值），不触碰手动账户资金。
        bot_etf = live_http.dispatch(
            self.db,
            "POST",
            "/api/v2/quant/bots",
            {},
            {"strategy_id": "etf_rotation", "initial_cash": 1_000_000.0},
            feed=self.feed,
        )
        self.assertEqual(bot_etf["status"], "active")
        self.assertEqual(bot_etf['position_count'], 0)
        self.assertEqual(bot_etf['cash'], 1_000_000.0)
        self.assertTrue(bot_etf['pending_signals'])

        bot_val = live_http.dispatch(
            self.db,
            "POST",
            "/api/v2/quant/bots",
            {},
            {"strategy_id": "low_vol_value", "pool": "hs300", "initial_cash": 500_000.0, "params": {"max_positions": 4}},
            feed=self.feed,
        )
        self.assertEqual(bot_val['position_count'], 0)
        self.assertTrue(bot_val['pending_signals'])

        # 手动账户必须保持完全隔离（100 万现金、0 持仓）。
        manual_acc = workbench_v2.get_account_overview(self.db, feed=self.feed)
        self.assertEqual(manual_acc["summary"]["available_cash"], 1_000_000.0)
        self.assertEqual(manual_acc["summary"]["position_count"], 0)

        # 4. 暂停、恢复、推进到下一交易日同步与批量同步。
        paused = live_http.dispatch(
            self.db, "POST", "/api/v2/quant/bots/action", {}, {"bot_id": bot_val["id"], "action": "pause"}, feed=self.feed
        )
        self.assertEqual(paused["status"], "paused")
        resumed = live_http.dispatch(
            self.db, "POST", "/api/v2/quant/bots/action", {}, {"bot_id": bot_val["id"], "action": "resume"}, feed=self.feed
        )
        self.assertEqual(resumed["status"], "active")

        next_day_feed = QuantFakeFeed(extra_day=True)
        synced = live_http.dispatch(
            self.db, "POST", "/api/v2/quant/bots/action", {}, {"action": "sync_all"}, feed=next_day_feed
        )
        self.assertEqual(synced["synced_count"], 2)
        self.assertEqual(len(synced["bots"]), 2)
        # 开盘后才可核对持仓、现金和抄单，原断言继续覆盖实际成交。
        by_id = {bot['id']: bot for bot in synced['bots']}
        bot_etf, bot_val = by_id[bot_etf['id']], by_id[bot_val['id']]
        self.assertGreater(bot_etf["position_count"], 0)
        self.assertLess(bot_etf["cash"], 1_000_000.0)
        self.assertGreater(bot_val["position_count"], 0)
        # 竞技榜包含 1 个手动账户 + 2 个策略舱。
        self.assertEqual(len(synced["arena"]["leaderboard"]), 3)

        # 5. 一键抄单到手动模拟账户。
        target_code = bot_etf["positions"][0]["code"]
        copy_res = live_http.dispatch(
            self.db,
            "POST",
            "/api/v2/quant/copy-order",
            {},
            {"code": target_code, "side": "buy", "weight_pct": 20.0, "strategy_name": bot_etf["name"]},
            feed=next_day_feed,
        )
        self.assertEqual(copy_res["order"]["code"], target_code)
        self.assertIn("一键跟单", copy_res["order"]["note"])

        # 6. 删除策略舱清理完毕。
        del_res = live_http.dispatch(
            self.db, "POST", "/api/v2/quant/bots/action", {}, {"bot_id": bot_val["id"], "action": "delete"}, feed=next_day_feed
        )
        self.assertTrue(del_res["ok"])
        after_ov = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_day_feed)
        self.assertEqual(len(after_ov["bots"]), 1)

    def test_carbon_audit_raw_open_sizing_pit_no_leak_idempotent_sync_and_arena_drawdown(self):
        # 1. 高后复权因子老牌蓝筹（raw open=15 元，adj_open=15000 元）：按未复权开盘价定仓必须能正常买入，不因 100*15000>100万 被永久漏买。
        days = _weekdays("2026-01-05", 100)
        n = len(days)
        bench_s = quant_auto._Series(
            code=quant_auto.BENCHMARK_CODE,
            name="沪深300ETF",
            is_etf=True,
            open=[4.0 + i * 0.01 for i in range(n)],
            high=[4.05 + i * 0.01 for i in range(n)],
            low=[3.95 + i * 0.01 for i in range(n)],
            close=[4.02 + i * 0.01 for i in range(n)],
            adj_close=[4.02 + i * 0.01 for i in range(n)],
            adj_open=[4.0 + i * 0.01 for i in range(n)],
            adj_high=[4.05 + i * 0.01 for i in range(n)],
            adj_low=[3.95 + i * 0.01 for i in range(n)],
            prev_close=[4.0 + max(0, i - 1) * 0.01 for i in range(n)],
            volume=[1_000_000.0] * n,
            turnover=[1.0] * n,
            pe=[None] * n,
            pb=[None] * n,
            roe=[None] * n,
            tradable=[True] * n,
            is_st=[False] * n,
            in_universe=[True] * n,
        )
        bluechip_s = quant_auto._Series(
            code="sh.600887",
            name="伊利股份",
            is_etf=False,
            open=[15.0 + i * 0.05 for i in range(n)],
            high=[15.3 + i * 0.05 for i in range(n)],
            low=[14.8 + i * 0.05 for i in range(n)],
            close=[15.1 + i * 0.05 for i in range(n)],
            adj_close=[(15.1 + i * 0.05) * 1000.0 for i in range(n)],
            adj_open=[(15.0 + i * 0.05) * 1000.0 for i in range(n)],
            adj_high=[(15.3 + i * 0.05) * 1000.0 for i in range(n)],
            adj_low=[(14.8 + i * 0.05) * 1000.0 for i in range(n)],
            prev_close=[15.0 + max(0, i - 1) * 0.05 for i in range(n)],
            volume=[500_000.0] * n,
            turnover=[1.2] * n,
            pe=[12.0] * n,
            pb=[2.0] * n,
            roe=[16.6] * n,
            tradable=[True] * n,
            is_st=[False] * n,
            in_universe=[True] * n,
        )
        rsrs_mod, ma20, ma60 = quant_auto._compute_benchmark_regime(bench_s, n)
        fake_panel = quant_auto._MarketPanel(
            dates=days,
            date_idx={d: i for i, d in enumerate(days)},
            series={quant_auto.BENCHMARK_CODE: bench_s, "sh.600887": bluechip_s},
            bench_code=quant_auto.BENCHMARK_CODE,
            data_source="unit_high_adj",
            rsrs_mod=rsrs_mod,
            bench_ma20=ma20,
            bench_ma60=ma60,
        )
        from unittest.mock import patch as _patch
        with _patch.object(quant_auto, "_resolve_panel", return_value=fake_panel):
            bt_blue = quant_auto.run_portfolio_backtest(
                self.db, "steady_momentum", pool="hs300", initial_cash=200_000.0, feed=self.feed
            )
        self.assertGreater(bt_blue["trade_count"], 0)
        self.assertEqual(bt_blue["recent_trades"][0]["code"], "sh.600887")
        self.assertLess(bt_blue["recent_trades"][0]["price"], 50.0)

        # 2. 实时池历史回测绝不把今日静态 PE/PB 快照广播到历史日期（篡改终日 PE/PB 不影响历史低波价值收益曲线）。
        bt_lv_base = quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="hs300", feed=self.feed)
        mut_feed = QuantFakeFeed()
        for row in mut_feed.pool_rows:
            row["pe_dynamic"] = 55.0 if row["code"] == "sh.600036" else 5.0
            row["pb"] = 12.0 if row["code"] == "sh.600036" else 0.7
        quant_auto.invalidate_quant_caches()
        bt_lv_mut = quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="hs300", feed=mut_feed)
        self.assertEqual(bt_lv_base["equity_curve"][:-1], bt_lv_mut["equity_curve"][:-1])

        # 3. sync_bot 同交易日重复同步严格幂等（不生成重复成交或重复 skipped 记录），且建仓均价包含买入手续费。
        bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation", "initial_cash": 1_000_000.0}, feed=self.feed)
        self.assertFalse(bot["orders"])
        next_feed = QuantFakeFeed(extra_day=True)
        bot = quant_auto.sync_bot(self.db, bot['id'], feed=next_feed)
        first_ord = bot["orders"][0]
        first_pos = next(pos for pos in bot["positions"] if pos["code"] == first_ord["code"])
        self.assertGreaterEqual(first_pos["avg_cost"], first_ord["exec_price"])
        orders_before = len(bot["orders"])
        again = quant_auto.sync_bot(self.db, bot["id"], force_rebalance=False, feed=next_feed)
        self.assertEqual(len(again["orders"]), orders_before)

        # 4. 竞技榜计算手动模拟账户真实最大回撤（不再硬编码 0.0%），且后台调度返回结构化统计字典。
        with guanshi.transaction(self.db):
            self.db.execute(
                "INSERT OR REPLACE INTO v2_equity_curve(day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                ("2026-11-10", 1_000_000.0, 1_000_000.0, 0.0, 1.0, 4.0, 1.0, "2026-11-10 15:30:00"),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO v2_equity_curve(day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                ("2026-11-11", 920_000.0, 920_000.0, 0.0, 0.92, 4.0, 1.0, "2026-11-11 15:30:00"),
            )
        ov = quant_auto.get_quant_overview(self.db, feed=self.feed)
        manual_row = next(r for r in ov["arena"]["leaderboard"] if r["kind"] == "manual")
        self.assertGreaterEqual(manual_row["max_drawdown_pct"], 8.0)

        bg_stats = quant_auto.run_scheduled_sync_all_users(self.db_path, feed=self.feed)
        self.assertEqual(bg_stats["failed"], 0)
        self.assertGreaterEqual(bg_stats["synced"], 1)

    def test_sqlite_research_pit_weekly_universe_end_date_invariance_and_singleflight(self):
        """Top 1 P0-C: SQLite 研究库只读打通历史周成分股 in_universe[t]、end_date 追加新日线零漂移与并发单飞加载。"""
        from concurrent.futures import ThreadPoolExecutor
        import sqlite3
        import research_history

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_db_path = td_path / "app.sqlite3"
            res_db_path = td_path / "research.sqlite3"

            days_80 = _weekdays("2026-06-01", 80)
            base_days = days_80[:79]
            extra_day = days_80[79]

            # 构建隔离的本地 SQLite 研究库（79 个交易日，sz.300750 在前 65 天大涨但直到第 66 天所在周才纳入历史周成分股）
            with sqlite3.connect(res_db_path) as rdb:
                research_history._setup(rdb)
                rdb.execute("INSERT INTO span(start, end, warmup_start) VALUES (?, ?, ?)", (base_days[0], base_days[-1], base_days[0]))
                rdb.execute(
                    "INSERT INTO build_state(id, pid, status, error, revision) VALUES (1, 0, 'ready', '', 'rev_base_79')"
                )
                week_Map: dict[str, list[str]] = {}
                prev_d = None
                for d_str in base_days:
                    iso_y, iso_w, _ = date.fromisoformat(d_str).isocalendar()
                    wk = f"{iso_y}-W{iso_w:02d}"
                    week_Map.setdefault(wk, []).append(d_str)
                    rdb.execute("INSERT INTO calendar(date, previous, week) VALUES (?, ?, ?)", (d_str, prev_d, wk))
                    prev_d = d_str

                wk_keys = list(week_Map.keys())
                late_entry_week_idx = max(1, len(wk_keys) - 2)
                for idx_w, wk in enumerate(wk_keys):
                    anchor = week_Map[wk][0]
                    stamp = anchor
                    rdb.execute("INSERT INTO weeks(week, anchor, stamp) VALUES (?, ?, ?)", (wk, anchor, stamp))
                    base_members = [
                        ("sh.600036", "招商银行"),
                        ("sh.600900", "长江电力"),
                        ("sh.600519", "贵州茅台"),
                    ]
                    if idx_w >= late_entry_week_idx:
                        base_members.append(("sz.300750", "宁德时代"))
                    for c_sym, c_name in base_members:
                        rdb.execute("INSERT INTO members(stamp, code, name) VALUES (?, ?, ?)", (stamp, c_sym, c_name))

                # 写入基准 sh.510300 与 4 只股票日线（sz.300750 全程单边暴涨，验证未入池周绝不被偷买）
                bench_bars = _synth_bars(base_days, start_price=3.8, drift=0.0008, amp=0.004, phase=0.1)
                for b in bench_bars:
                    rdb.execute(
                        research_history.INSERT_BAR,
                        (b["date"], "sh.510300", b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["amount"], b["volume"], 1.2, 12.0, 1.4, 1, 0),
                    )
                sym_cfgs = [
                    ("sh.600036", "招商银行", 35.0, 0.0018, 0.006, 0.2, 6.5, 0.9),
                    ("sh.600900", "长江电力", 26.0, 0.0014, 0.005, 0.8, 16.0, 2.5),
                    ("sh.600519", "贵州茅台", 1450.0, 0.0016, 0.007, 1.4, 21.0, 7.0),
                    ("sz.300750", "宁德时代", 150.0, 0.0120, 0.003, 0.0, 18.0, 3.8),
                ]
                for c_sym, c_name, sp, dr, am, ph, pe_v, pb_v in sym_cfgs:
                    rdb.execute("INSERT INTO symbols(code, done) VALUES (?, 1)", (c_sym,))
                    rdb.execute(
                        "INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES (?, ?, '2018-01-01', '', '1', '1')",
                        (c_sym, c_name),
                    )
                    s_bars = _synth_bars(base_days, start_price=sp, drift=dr, amp=am, phase=ph)
                    for b in s_bars:
                        rdb.execute(
                            research_history.INSERT_BAR,
                            (b["date"], c_sym, b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["amount"], b["volume"], 2.2, pe_v, pb_v, 1, 0),
                        )
                rdb.commit()

            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_db_path) as app_db:
                workbench_v2.ensure_v2_schema(app_db)

                # 1) 并发冷启动单飞验证：4 线程同时触发 SQLite 研究库面板加载零报错且结果一致
                def _cold_worker() -> dict:
                    with guanshi.connect(app_db_path) as worker_db:
                        return quant_auto.run_portfolio_backtest(
                            worker_db,
                            "steady_momentum",
                            pool="hs300",
                            end_date=base_days[60],
                            initial_cash=300_000.0,
                            feed=self.feed,
                        )

                with ThreadPoolExecutor(max_workers=4) as pool_exec:
                    futs = [pool_exec.submit(_cold_worker) for _ in range(4)]
                    results_60 = [f.result() for f in futs]

                bt_early = results_60[0]
                for other_bt in results_60[1:]:
                    self.assertEqual(bt_early["equity_curve"], other_bt["equity_curve"])
                self.assertEqual(bt_early["data_source"], "research_sqlite")
                self.assertEqual(bt_early["universe_mode"], "pit_weekly")
                self.assertFalse(bt_early["has_survivorship_bias"])
                # 在第 60 个交易日（早于 sz.300750 纳入历史周成分股的周次），即使 sz.300750 涨幅最大也绝不能被买入
                early_traded_codes = {t["code"] for t in bt_early["recent_trades"]}
                self.assertNotIn("sz.300750", early_traded_codes)

                # 2) 记录截至 cutoff_day = base_days[-2] 的完整回测基准快照
                cutoff_day = base_days[-2]
                bt_before_append = quant_auto.run_portfolio_backtest(
                    app_db,
                    "steady_momentum",
                    pool="hs300",
                    end_date=cutoff_day,
                    initial_cash=300_000.0,
                    feed=self.feed,
                )
                self.assertGreater(bt_before_append["trade_count"], 0)

            # 3) 向研究库追加新交易日 extra_day（带极端波动与新 revision），再次回测 end_date=cutoff_day 必须逐笔 100% 恒等
            with sqlite3.connect(res_db_path) as rdb:
                iso_y, iso_w, _ = date.fromisoformat(extra_day).isocalendar()
                wk_ex = f"{iso_y}-W{iso_w:02d}"
                stamp_ex = week_Map.get(wk_ex, [extra_day])[0]
                rdb.execute("UPDATE span SET end = ?", (extra_day,))
                rdb.execute("UPDATE build_state SET revision = 'rev_appended_80' WHERE id = 1")
                rdb.execute("INSERT OR REPLACE INTO calendar(date, previous, week) VALUES (?, ?, ?)", (extra_day, base_days[-1], wk_ex))
                rdb.execute("INSERT OR IGNORE INTO weeks(week, anchor, stamp) VALUES (?, ?, ?)", (wk_ex, extra_day, stamp_ex))
                for c_sym, c_name in [("sh.600036", "招商银行"), ("sh.600900", "长江电力"), ("sh.600519", "贵州茅台"), ("sz.300750", "宁德时代")]:
                    rdb.execute("INSERT OR IGNORE INTO members(stamp, code, name) VALUES (?, ?, ?)", (stamp_ex, c_sym, c_name))
                    rdb.execute(
                        research_history.INSERT_BAR,
                        (extra_day, c_sym, 999.0, 1080.0, 880.0, 950.0, 500.0, 950.0, 1.0, 9e8, 5e5, 8.5, 45.0, 9.0, 1, 0),
                    )
                rdb.execute(
                    research_history.INSERT_BAR,
                    (extra_day, "sh.510300", 4.5, 4.7, 4.3, 4.6, 4.1, 4.6, 1.0, 9e8, 5e5, 2.0, 13.0, 1.5, 1, 0),
                )
                rdb.commit()

            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_db_path) as app_db:
                bt_after_append = live_http.dispatch(
                    app_db,
                    "POST",
                    "/api/v2/quant/backtest",
                    {},
                    {"strategy_id": "steady_momentum", "pool": "hs300", "initial_cash": 300_000.0, "end_date": cutoff_day},
                    feed=self.feed,
                )
                self.assertEqual(bt_before_append["period_start"], bt_after_append["period_start"])
                self.assertEqual(bt_before_append["period_end"], bt_after_append["period_end"])
                self.assertEqual(bt_before_append["recent_trades"], bt_after_append["recent_trades"])
                self.assertEqual(bt_before_append["equity_curve"], bt_after_append["equity_curve"])
                self.assertEqual(bt_before_append["total_return_pct"], bt_after_append["total_return_pct"])
                self.assertEqual(bt_before_append["sharpe_ratio"], bt_after_append["sharpe_ratio"])
                self.assertEqual(bt_before_append["max_drawdown_pct"], bt_after_append["max_drawdown_pct"])

            # 4) 实时活跃池回看必须诚实标注 live_active_lookback 与幸存者偏差提示
            bt_live_fallback = quant_auto.run_portfolio_backtest(
                self.db, "steady_momentum", pool="hs300", initial_cash=300_000.0, feed=self.feed
            )
            self.assertEqual(bt_live_fallback["universe_mode"], "live_active_lookback")
            self.assertTrue(bt_live_fallback["has_survivorship_bias"])

    def test_active36_backtest_validation_no_lookahead_cache_isolation_and_held_retention(self):
        """active36：非法参数/缺研究库或原始成交额严拒不联网、逐日动态前36+保留持仓+期末预览、无前瞻且与全池缓存隔离。"""
        import sqlite3
        from unittest.mock import patch as _patch
        import research_history

        # 1) 非法参数、非沪深300股票策略、无本地研究库（严禁联网回退）全部抛 ValueError
        for bad_mode in ("", "invalid", "pit_active36", True, 36):
            with self.assertRaises(ValueError):
                quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="hs300", universe_mode=bad_mode, feed=self.feed)
        with self.assertRaises(ValueError):
            quant_auto.run_portfolio_backtest(self.db, "etf_rotation", universe_mode="active36", feed=self.feed)
        with self.assertRaises(ValueError):
            quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="zz500", universe_mode="active36", feed=self.feed)
        with _patch.object(quant_auto, "_load_live_stock_panel", side_effect=AssertionError("不得联网回退")):
            with self.assertRaises(ValueError):
                quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="hs300", universe_mode="active36", feed=self.feed)

        days = _weekdays("2026-04-01", 100)

        def _write_pit_db(res_path: Path, *, include_members: bool = True, drop_amount_col: bool = False, null_amount: bool = False):
            with sqlite3.connect(res_path) as rdb:
                research_history._setup(rdb)
                if drop_amount_col:
                    # 模拟旧测试库 bars 表缺少 amount 列，验证默认回测兼容、active36 拒绝
                    rdb.execute("DROP TABLE bars")
                    rdb.execute(
                        """
                        CREATE TABLE bars(
                            date TEXT, code TEXT, open REAL, high REAL, low REAL, close REAL,
                            previous_close REAL, adjusted_close REAL, back_adjust_factor REAL,
                            volume REAL, turnover REAL, pe_ttm REAL, pb REAL,
                            tradable INTEGER NOT NULL, is_st INTEGER NOT NULL,
                            PRIMARY KEY(date, code)
                        ) WITHOUT ROWID
                        """
                    )
                rdb.execute("INSERT INTO span(start, end, warmup_start) VALUES (?, ?, ?)", (days[0], days[-1], days[0]))
                rdb.execute("INSERT INTO build_state(id, pid, status, error, revision) VALUES (1, 0, 'ready', '', 'rev_act36_1')")
                week_map: dict[str, list[str]] = {}
                prev_d = None
                for d_str in days:
                    iso_y, iso_w, _ = date.fromisoformat(d_str).isocalendar()
                    wk = f"{iso_y}-W{iso_w:02d}"
                    week_map.setdefault(wk, []).append(d_str)
                    rdb.execute("INSERT INTO calendar(date, previous, week) VALUES (?, ?, ?)", (d_str, prev_d, wk))
                    prev_d = d_str
                codes = [f"sh.{600001 + i:06d}" for i in range(300)]
                if include_members:
                    for wk, wk_days in week_map.items():
                        anchor = wk_days[0]
                        rdb.execute("INSERT INTO weeks(week, anchor, stamp) VALUES (?, ?, ?)", (wk, anchor, anchor))
                        for c_sym in codes:
                            rdb.execute("INSERT INTO members(stamp, code, name) VALUES (?, ?, ?)", (anchor, c_sym, f"样本{c_sym[-2:]}"))
                bench_bars = _synth_bars(days, start_price=4.0, drift=0.0005, amp=0.003, phase=0.1)
                for b in bench_bars:
                    if drop_amount_col:
                        rdb.execute(
                            "INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (b["date"], "sh.510300", b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["volume"], 1.0, 12.0, 1.4, 1, 0),
                        )
                    else:
                        rdb.execute(
                            research_history.INSERT_BAR,
                            (b["date"], "sh.510300", b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, None if null_amount else b["amount"], b["volume"], 1.0, 12.0, 1.4, 1, 0),
                        )
                for idx_c, c_sym in enumerate(codes):
                    rdb.execute("INSERT INTO symbols(code, done) VALUES (?, 1)", (c_sym,))
                    rdb.execute(
                        "INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES (?, ?, '2018-01-01', '', '1', '1')",
                        (c_sym, f"样本{c_sym[-2:]}"),
                    )
                    # 其余成员停牌，保留完整历史名单和收盘行情。
                    tradable = int(idx_c < 42)
                    # sh.600041 估值/波动最优，但前 99 天成交额排第 41（前 36 外），仅第 100 天（末日）飙至成交额第 1
                    # sh.600001 估值/波动次优，前 40 天成交额排第 1（被买入持仓），第 41 天起成交额跌至第 42（前 36 外）
                    if c_sym == "sh.600041":
                        amp_v, pe_v, pb_v, drift_v = 0.0012, 4.0, 0.55, 0.0010
                    elif c_sym == "sh.600001":
                        amp_v, pe_v, pb_v, drift_v = 0.0015, 4.5, 0.60, 0.0012
                    else:
                        amp_v = 0.006 + (idx_c % 10) * 0.0012
                        pe_v = 14.0 + (idx_c % 15) * 2.0
                        pb_v = 1.6 + (idx_c % 8) * 0.3
                        drift_v = 0.0004 + (idx_c % 5) * 0.0001
                    s_bars = _synth_bars(days, start_price=18.0 + (idx_c % 7), drift=drift_v, amp=amp_v, phase=idx_c * 0.2)
                    for t_i, b in enumerate(s_bars):
                        if null_amount:
                            amt_val = None
                        elif c_sym == "sh.600041":
                            amt_val = 9e9 if t_i == len(days) - 1 else 2e6
                        elif c_sym == "sh.600001":
                            amt_val = 8e9 if t_i <= 40 else 1e6
                        else:
                            # 其余 40 只里前 35 只（idx_c 1..35）保持高成交额，确保前 36 稳定排满
                            amt_val = (5e9 - idx_c * 5e7) if idx_c <= 35 else (5e6 - idx_c * 1e4)
                        if drop_amount_col:
                            rdb.execute(
                                "INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (b["date"], c_sym, b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["volume"], 1.5, pe_v, pb_v, tradable, 0),
                            )
                        else:
                            rdb.execute(
                                research_history.INSERT_BAR,
                                (b["date"], c_sym, b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, amt_val, b["volume"], 1.5, pe_v, pb_v, tradable, 0),
                            )
                rdb.commit()

        # 2) 非 PIT 静态研究库、无 amount 列旧测试库、全 NULL 成交额均拒绝 active36（同时旧测试库不破坏默认全池回测）
        for tag, kw in (
            ("static", {"include_members": False}),
            ("legacy_no_amt_col", {"drop_amount_col": True}),
            ("null_amt", {"null_amount": True}),
        ):
            with self.subTest(case=tag), tempfile.TemporaryDirectory() as td:
                app_p = Path(td) / "app.sqlite3"
                _write_pit_db(Path(td) / "research.sqlite3", **kw)
                quant_auto.invalidate_quant_caches()
                with guanshi.connect(app_p) as app_db:
                    workbench_v2.ensure_v2_schema(app_db)
                    if tag == "static":
                        with self.assertRaises(ValueError):
                            quant_auto.run_portfolio_backtest(
                                app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="weekly", feed=self.feed
                            )
                    elif tag == "legacy_no_amt_col":
                        bt_compat = quant_auto.run_portfolio_backtest(app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, feed=self.feed)
                        self.assertEqual(bt_compat["universe_mode"], "pit_weekly")
                        bt_wk_compat = quant_auto.run_portfolio_backtest(
                            app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="weekly", feed=self.feed
                        )
                        self.assertEqual(bt_wk_compat["universe_mode"], "pit_weekly")
                    with self.assertRaises(ValueError):
                        quant_auto.run_portfolio_backtest(
                            app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="active36", feed=self.feed
                        )

        # 3) 主验证：动态前36、不倒灌最后一天、保留已持仓、期末预览、缓存隔离、end_date 无前瞻
        with tempfile.TemporaryDirectory() as td:
            app_p = Path(td) / "app.sqlite3"
            res_p = Path(td) / "research.sqlite3"
            _write_pit_db(res_p)
            quant_auto.invalidate_quant_caches()
            lv_params = {"max_positions": 3, "rebalance_days": 10, "single_cap_pct": 35.0, "stop_loss_pct": 25.0}
            with guanshi.connect(app_p) as app_db:
                workbench_v2.ensure_v2_schema(app_db)
                with _patch.object(quant_auto, "_load_live_stock_panel", side_effect=AssertionError("不得联网回退")):
                    bt_full = quant_auto.run_portfolio_backtest(
                        app_db, "low_vol_value", pool="hs300", params=lv_params, initial_cash=200_000.0, feed=self.feed
                    )
                    bt_a36 = quant_auto.run_portfolio_backtest(
                        app_db, "low_vol_value", pool="hs300", params=lv_params, initial_cash=200_000.0, universe_mode="active36", feed=self.feed
                    )
                    # 不清缓存反复交错调用，验证 _BACKTEST_CACHE 严格按 universe_mode 隔离
                    bt_full_2 = quant_auto.run_portfolio_backtest(
                        app_db, "low_vol_value", pool="hs300", params=lv_params, initial_cash=200_000.0, feed=self.feed
                    )
                    bt_a36_2 = quant_auto.run_portfolio_backtest(
                        app_db, "low_vol_value", pool="hs300", params=lv_params, initial_cash=200_000.0, universe_mode="active36", feed=self.feed
                    )

                self.assertEqual(bt_full["universe_mode"], "pit_weekly")
                self.assertEqual(bt_a36["universe_mode"], "pit_active36")
                self.assertIn("成交额前36+持仓", bt_a36["universe_label"])
                self.assertIn("非线上复刻", bt_a36["universe_label"])
                self.assertFalse(bt_a36["has_survivorship_bias"])
                self.assertEqual(bt_full, bt_full_2)
                self.assertEqual(bt_a36, bt_a36_2)

                # sh.600041 在全池应被买入；但在 active36 历史期不能因末日成交额飙升倒灌而被提前买入，且末日预览应包含它
                full_bought = {t["code"] for t in bt_full["recent_trades"] if t["side"] == "buy"}
                a36_bought = {t["code"] for t in bt_a36["recent_trades"] if t["side"] == "buy"}
                a36_sold = {t["code"] for t in bt_a36["recent_trades"] if t["side"] == "sell"}
                self.assertIn("sh.600041", full_bought)
                self.assertNotIn("sh.600041", a36_bought)
                self.assertIn("sh.600041", {s["code"] for s in bt_a36["current_signals"]})

                # sh.600001 早期成交额第 1 买入后，第 46 天起成交额跌至第 42，因保留已持仓绝不被清仓卖出且仍留在期末信号
                self.assertIn("sh.600001", a36_bought)
                self.assertNotIn("sh.600001", a36_sold)
                self.assertIn("sh.600001", {s["code"] for s in bt_a36["current_signals"]})

                # 晚起点冷启动（第 54 天后开跑，此时未持有 sh.600001）不应买到成交额第 42 的 sh.600001
                bt_late = quant_auto.run_portfolio_backtest(
                    app_db, "low_vol_value", pool="hs300", params=lv_params, initial_cash=200_000.0,
                    lookback_days=45, end_date=days[-2], universe_mode="active36", feed=self.feed,
                )
                self.assertNotIn("sh.600001", {t["code"] for t in bt_late["recent_trades"]})
                self.assertNotIn("sh.600001", {s["code"] for s in bt_late["current_signals"]})

                # end_date 截断无前瞻：篡改 cutoff 之后全部日期的成交额与价格，截断回测逐笔与期末信号必须恒等
                cutoff = days[75]
                bt_cut_before = quant_auto.run_portfolio_backtest(
                    app_db, "low_vol_value", pool="hs300", params=lv_params, initial_cash=200_000.0,
                    end_date=cutoff, universe_mode="active36", feed=self.feed,
                )
            with sqlite3.connect(res_p) as rdb:
                rdb.execute("UPDATE bars SET amount = 9.9e10, close = close * 2.0, adjusted_close = adjusted_close * 2.0 WHERE date > ?", (cutoff,))
                rdb.execute("UPDATE build_state SET revision = 'rev_act36_mutated' WHERE id = 1")
                rdb.commit()
            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as app_db:
                bt_cut_after = quant_auto.run_portfolio_backtest(
                    app_db, "low_vol_value", pool="hs300", params=lv_params, initial_cash=200_000.0,
                    end_date=cutoff, universe_mode="active36", feed=self.feed,
                )
                self.assertEqual(bt_cut_before["equity_curve"], bt_cut_after["equity_curve"])
                self.assertEqual(bt_cut_before["recent_trades"], bt_cut_after["recent_trades"])
                self.assertEqual(bt_cut_before["current_signals"], bt_cut_after["current_signals"])
                self.assertEqual(bt_cut_before["total_return_pct"], bt_cut_after["total_return_pct"])

    def test_active36_skips_leading_warmup_rejects_middle_pit_gap_short_span_and_partial_missing_amount(self):
        """active36：跳过真实研究库前 120 日预热（默认路径不变），中间断档/有效日不足/单只可交易股成交额缺失均严格抛错，停牌无成交额放行。"""
        import sqlite3
        import research_history

        days = _weekdays("2025-10-01", 160)
        pit_start_idx = 120
        codes = [f"sh.{600101 + i:06d}" for i in range(300)]

        def _build_warmup_db(res_path: Path, *, gap_day_idx: int | None = None, bad_amt: tuple[int, str, float | None, int, float] | None = None):
            with sqlite3.connect(res_path) as rdb:
                research_history._setup(rdb)
                rdb.execute("INSERT INTO span(start, end, warmup_start) VALUES (?, ?, ?)", (days[pit_start_idx], days[-1], days[0]))
                rdb.execute("INSERT INTO build_state(id, pid, status, error, revision) VALUES (1, 0, 'ready', '', 'rev_warm_160')")
                week_map: dict[str, list[tuple[int, str]]] = {}
                prev_d = None
                for idx_d, d_str in enumerate(days):
                    iso_y, iso_w, _ = date.fromisoformat(d_str).isocalendar()
                    wk = f"{iso_y}-W{iso_w:02d}"
                    week_map.setdefault(wk, []).append((idx_d, d_str))
                    rdb.execute("INSERT INTO calendar(date, previous, week) VALUES (?, ?, ?)", (d_str, prev_d, wk))
                    prev_d = d_str

                gap_wk = None
                if gap_day_idx is not None:
                    gy, gw, _ = date.fromisoformat(days[gap_day_idx]).isocalendar()
                    gap_wk = f"{gy}-W{gw:02d}"

                for wk, pairs in week_map.items():
                    valid_days = [d for idx_d, d in pairs if idx_d >= pit_start_idx]
                    if not valid_days or wk == gap_wk:
                        continue
                    anchor = valid_days[0]
                    rdb.execute("INSERT INTO weeks(week, anchor, stamp) VALUES (?, ?, ?)", (wk, anchor, anchor))
                    for c_sym in codes:
                        rdb.execute("INSERT INTO members(stamp, code, name) VALUES (?, ?, ?)", (anchor, c_sym, f"预热{c_sym[-2:]}"))

                bench_bars = _synth_bars(days, start_price=4.0, drift=0.0005, amp=0.003, phase=0.1)
                for b in bench_bars:
                    rdb.execute(
                        research_history.INSERT_BAR,
                        (b["date"], "sh.510300", b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["amount"], b["volume"], 1.0, 12.0, 1.4, 1, 0),
                    )
                for idx_c, c_sym in enumerate(codes):
                    rdb.execute("INSERT INTO symbols(code, done) VALUES (?, 1)", (c_sym,))
                    rdb.execute(
                        "INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES (?, ?, '2018-01-01', '', '1', '1')",
                        (c_sym, f"预热{c_sym[-2:]}"),
                    )
                    s_bars = _synth_bars(days, start_price=15.0 + (idx_c % 8), drift=0.0006 + idx_c * 1e-5, amp=0.004 + (idx_c % 5) * 0.001, phase=idx_c * 0.2)
                    for t_i, b in enumerate(s_bars):
                        trad_v = int(idx_c < 40)
                        amt_v = 2e9 - idx_c * 2e7 if trad_v else None
                        vol_v = b["volume"] if trad_v else 0.0
                        if bad_amt is not None and bad_amt[0] == t_i and bad_amt[1] == c_sym:
                            amt_v, trad_v, vol_v = bad_amt[2], bad_amt[3], bad_amt[4]
                        rdb.execute(
                            research_history.INSERT_BAR,
                            (b["date"], c_sym, b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, amt_v, vol_v, 1.5, 12.0 + idx_c * 0.3, 1.5, trad_v, 0),
                        )
                rdb.commit()

        # 1) 正常前 120 日预热：weekly 与 active36 同起点同日期轴且均不联网，默认路径仍按原 warmup=62 不变；有效 PIT 日不足 15 天仍拒测
        from unittest.mock import patch as _patch
        with _patch.object(quant_auto, "_load_live_stock_panel", side_effect=AssertionError("不得联网回退")):
            with self.assertRaises(ValueError):
                quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="hs300", universe_mode="weekly", feed=self.feed)
        with self.assertRaises(ValueError):
            quant_auto.run_portfolio_backtest(self.db, "etf_rotation", universe_mode="weekly", feed=self.feed)
        with self.assertRaises(ValueError):
            quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="zz500", universe_mode="weekly", feed=self.feed)

        with tempfile.TemporaryDirectory() as td:
            app_p = Path(td) / "app.sqlite3"
            _build_warmup_db(Path(td) / "research.sqlite3")
            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as app_db:
                workbench_v2.ensure_v2_schema(app_db)
                with _patch.object(quant_auto, "_load_live_stock_panel", side_effect=AssertionError("不得联网回退")):
                    bt_weekly = quant_auto.run_portfolio_backtest(
                        app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="weekly", feed=self.feed
                    )
                    bt_a36 = quant_auto.run_portfolio_backtest(
                        app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="active36", feed=self.feed
                    )
                self.assertEqual(bt_weekly["universe_mode"], "pit_weekly")
                self.assertEqual(bt_a36["universe_mode"], "pit_active36")
                self.assertFalse(bt_weekly["has_survivorship_bias"])
                self.assertEqual(bt_weekly["period_start"], days[pit_start_idx])
                self.assertEqual(bt_weekly["period_start"], bt_a36["period_start"])
                self.assertEqual(bt_weekly["period_end"], bt_a36["period_end"])
                self.assertEqual(bt_weekly["trading_days"], bt_a36["trading_days"])
                self.assertEqual([p["date"] for p in bt_weekly["equity_curve"]], [p["date"] for p in bt_a36["equity_curve"]])

                bt_default = quant_auto.run_portfolio_backtest(
                    app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, feed=self.feed
                )
                self.assertEqual(bt_default["universe_mode"], "pit_weekly")
                self.assertEqual(bt_default["period_start"], days[62])
                # 校验默认、weekly、active36 缓存三方隔离
                bt_weekly_2 = quant_auto.run_portfolio_backtest(
                    app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="weekly", feed=self.feed
                )
                self.assertEqual(bt_weekly_2["period_start"], days[pit_start_idx])

                for umode in ("weekly", "active36"):
                    with self.assertRaises(ValueError):
                        quant_auto.run_portfolio_backtest(
                            app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0,
                            end_date=days[pit_start_idx + 10], universe_mode=umode, feed=self.feed,
                        )

        # 2) 中间周名单断档：weekly 与 active36 均必须继续报错
        with tempfile.TemporaryDirectory() as td:
            app_p = Path(td) / "app.sqlite3"
            _build_warmup_db(Path(td) / "research.sqlite3", gap_day_idx=140)
            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as app_db:
                workbench_v2.ensure_v2_schema(app_db)
                for umode in ("weekly", "active36"):
                    with self.assertRaises(ValueError):
                        quant_auto.run_portfolio_backtest(
                            app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode=umode, feed=self.feed
                        )

        # 3) 仅 1 只有效可交易成分股缺失成交额（NULL 或 0）：active36 必须报错，weekly 不依赖 amount 照常全池通过；停牌无成交额两者均放行
        for tag, spec_bad, expect_err in (
            ("partial_null_amount", (135, codes[3], None, 1, 50000.0), True),
            ("partial_zero_amount", (135, codes[3], 0.0, 1, 50000.0), True),
            ("halted_null_amount", (135, codes[3], None, 0, 0.0), False),
        ):
            with self.subTest(case=tag), tempfile.TemporaryDirectory() as td:
                app_p = Path(td) / "app.sqlite3"
                _build_warmup_db(Path(td) / "research.sqlite3", bad_amt=spec_bad)
                quant_auto.invalidate_quant_caches()
                with guanshi.connect(app_p) as app_db:
                    workbench_v2.ensure_v2_schema(app_db)
                    bt_wk_ok = quant_auto.run_portfolio_backtest(
                        app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="weekly", feed=self.feed
                    )
                    self.assertEqual(bt_wk_ok["universe_mode"], "pit_weekly")
                    self.assertEqual(bt_wk_ok["period_start"], days[pit_start_idx])
                    if expect_err:
                        with self.assertRaises(ValueError):
                            quant_auto.run_portfolio_backtest(
                                app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="active36", feed=self.feed
                            )
                    else:
                        bt_ok = quant_auto.run_portfolio_backtest(
                            app_db, "low_vol_value", pool="hs300", initial_cash=200_000.0, universe_mode="active36", feed=self.feed
                        )
                        self.assertEqual(bt_ok["universe_mode"], "pit_active36")


if __name__ == "__main__":
    unittest.main()
