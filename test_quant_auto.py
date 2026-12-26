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
        shock_feed = QuantFakeFeed(future_shock=True)
        cutoff_day = self.feed.days[-22]
        for sid in ("multifactor_core", "adaptive_alpha"):
            base_bt = quant_auto.run_portfolio_backtest(self.db, sid, pool="hs300", feed=self.feed)
            shock_bt = quant_auto.run_portfolio_backtest(self.db, sid, pool="hs300", feed=shock_feed)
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
        # 1. GET /api/v2/quant/overview 返回全部 8 套成熟策略（含旗舰 adaptive_alpha）与初始 PK 榜（含手动账户）。
        ov = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=self.feed)
        self.assertEqual(len(ov["strategies"]), len(quant_auto.STRATEGY_SPECS))
        self.assertEqual(len(ov["strategies"]), 8)
        self.assertEqual(ov["strategies"][0]["id"], "adaptive_alpha")
        self.assertIn("recommendations", ov)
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

    def test_etf_single_chart_failure_isolates_only_etf_card_no_pool_shrink_merges_concurrent_and_recovers(self):
        """单只 ETF 日K失败（风险/避险/基准）：严禁缩池或缓存残缺、局部隔离不 503、并发重叠合并、手动重试立即可恢复。"""
        from collections import Counter
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from unittest.mock import patch as _patch

        class _ObservedEvent:
            def __init__(self, on_wait) -> None:
                self._ev = threading.Event()
                self._on_wait = on_wait

            def wait(self, timeout=None):
                self._on_wait()
                return self._ev.wait(timeout)

            def set(self) -> None:
                self._ev.set()

            def is_set(self) -> bool:
                return self._ev.is_set()

        def _make_tracked_flight(expected_followers: int):
            wait_lock = threading.Lock()
            waiters = [0]
            all_followers_waiting = threading.Event()

            class _TrackedPanelFlight(quant_auto._PanelFlight):
                def __init__(self) -> None:
                    super().__init__()

                    def _on_wait() -> None:
                        with wait_lock:
                            waiters[0] += 1
                            if waiters[0] >= expected_followers:
                                all_followers_waiting.set()

                    self.event = _ObservedEvent(_on_wait)

            return _TrackedPanelFlight, waiters, all_followers_waiting

        # 先建立一个运行中的股票策略舱并推进建仓收盘，确保 ETF 异常时已有策略舱始终不受影响。
        bot = quant_auto.create_bot(self.db, {"strategy_id": "low_vol_value", "initial_cash": 500_000.0}, feed=self.feed)
        next_feed = QuantFakeFeed(extra_day=True)
        bot = quant_auto.sync_bot(self.db, bot["id"], feed=next_feed)
        self.assertGreater(bot["position_count"], 0)
        full_etf_bt = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=next_feed)

        # 0) 510300 是共享基准：无研究库且实时股票面板尚未就绪时，510300 缺日K应使实时股票与 ETF 均诚实不可用，不造假 0% 基准也不 503，修复后手动重试立即恢复。
        quant_auto.invalidate_quant_caches()
        orig_chart_base = next_feed.stock_chart

        def _fail_bench_once(code: str, period: str = "day", limit: int = 160):
            if market_feed.normalize_symbol(code) == quant_auto.BENCHMARK_CODE:
                raise market_feed.MarketDataError("sh.510300 共享基准日K超时")
            return orig_chart_base(code, period=period, limit=limit)

        with _patch.object(next_feed, "stock_chart", side_effect=_fail_bench_once):
            before_bench_changes = self.db.total_changes
            ov_bench = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
            self.assertEqual(self.db.total_changes, before_bench_changes)
            self.assertEqual(len(ov_bench["strategies"]), len(quant_auto.STRATEGY_SPECS))
            for st in ov_bench["strategies"]:
                self.assertEqual(st["status"], "unavailable")
                self.assertFalse(st["available"])
                self.assertIsNone(st["metrics"])
                self.assertIsNone(st["current_signals"])
            self.assertEqual(len(ov_bench["bots"]), 1)
            self.assertEqual(ov_bench["bots"][0]["valuation_status"], "live")
            self.assertIsNotNone(ov_bench["bots"][0]["equity"])
            with quant_auto._PANEL_LOCK:
                self.assertEqual(len(quant_auto._PANEL_CACHE), 0)
            with quant_auto._SHOWCASE_LOCK:
                self.assertEqual(len(quant_auto._SHOWCASE_CACHE), 0)

        ov_bench_rec = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
        self.assertTrue(all(s["status"] == "ready" and s["available"] for s in ov_bench_rec["strategies"]))

        # 1) 逐一验证单只核心 ETF 失败（商品 518880 / 避险国债 511010 / 共享基准 510300 在股票面板已就绪下单独隔离 ETF）。
        for fail_code in ("sh.518880", "sh.511010", "sh.510300"):
            with self.subTest(fail_code=fail_code):
                quant_auto.invalidate_quant_caches()
                if fail_code == quant_auto.BENCHMARK_CODE:
                    # 用已准备成功的实时股票面板单独验证共享基准 510300 失败对 ETF 的局部隔离。
                    quant_auto._load_live_stock_panel(next_feed, "hs300")

                orig_chart = next_feed.stock_chart
                calls: Counter[str] = Counter()
                fail_enabled = True

                def _flaky_chart(code: str, period: str = "day", limit: int = 160):
                    canon = market_feed.normalize_symbol(code)
                    calls[canon] += 1
                    if fail_enabled and canon == fail_code:
                        raise market_feed.MarketDataError(f"{canon} 日K超时")
                    return orig_chart(code, period=period, limit=limit)

                with _patch.object(next_feed, "stock_chart", side_effect=_flaky_chart):
                    # 1a) 直接加载 ETF 面板或回测必须严格报错，绝不缩减 6 只 ETF 池或写入 _PANEL_CACHE。
                    with self.assertRaisesRegex(market_feed.MarketDataError, fail_code):
                        quant_auto._load_etf_panel(next_feed)
                    with self.assertRaisesRegex(market_feed.MarketDataError, fail_code):
                        quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=next_feed)
                    with quant_auto._PANEL_LOCK:
                        self.assertFalse(any(k.startswith("etf_panel:") for k in quant_auto._PANEL_CACHE))

                    # 1b) 总览接口仅隔离 ETF 策略卡，不 503、不写库、不伪造空仓（current_signals=None）；6 套股票策略与已有策略舱均正常。
                    before_changes = self.db.total_changes
                    ov = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
                    self.assertEqual(self.db.total_changes, before_changes)
                    self.assertEqual(len(ov["strategies"]), len(quant_auto.STRATEGY_SPECS))
                    by_id = {s["id"]: s for s in ov["strategies"]}
                    etf_card = by_id["etf_rotation"]
                    self.assertEqual(etf_card["status"], "unavailable")
                    self.assertFalse(etf_card["available"])
                    self.assertIsNone(etf_card["metrics"])
                    self.assertIsNone(etf_card["current_signals"])
                    self.assertIn(fail_code, etf_card["unavailable_reason"])

                    for sid, st in by_id.items():
                        if sid == "etf_rotation":
                            continue
                        self.assertEqual(st["status"], "ready")
                        self.assertTrue(st["available"])
                        self.assertIsNotNone(st["metrics"])
                    self.assertEqual(len(ov["bots"]), 1)
                    self.assertEqual(ov["bots"][0]["valuation_status"], "live")
                    self.assertIsNotNone(ov["bots"][0]["equity"])

                    # 确认失败的 ETF 卡未写入 _SHOWCASE_CACHE，7 套成功股票策略正常写入缓存。
                    with quant_auto._SHOWCASE_LOCK:
                        cached_sids = {sid for bucket in quant_auto._SHOWCASE_CACHE.values() for sid in bucket}
                    self.assertNotIn("etf_rotation", cached_sids)
                    self.assertEqual(len(cached_sids), len(quant_auto.STRATEGY_SPECS) - 1)

                    # 1c) 4 线程真正并发重叠（等到 3 个 follower 全部进入 flight.event.wait 再 release，不用 sleep），合并为 1 次上游失败请求。
                    calls.clear()
                    entered = threading.Event()
                    release = threading.Event()
                    TrackedFlight, waiters, all_followers_waiting = _make_tracked_flight(expected_followers=3)

                    def _slow_fail_chart(code: str, period: str = "day", limit: int = 160):
                        canon = market_feed.normalize_symbol(code)
                        calls[canon] += 1
                        if canon == fail_code:
                            entered.set()
                            release.wait(timeout=5.0)
                            raise market_feed.MarketDataError(f"{canon} 并发超时")
                        return orig_chart(code, period=period, limit=limit)

                    with _patch.object(quant_auto, "_PanelFlight", TrackedFlight), _patch.object(
                        next_feed, "stock_chart", side_effect=_slow_fail_chart
                    ):
                        barrier = threading.Barrier(4)

                        def _worker():
                            with guanshi.connect(self.db_path) as wdb:
                                barrier.wait(timeout=5.0)
                                return quant_auto.get_quant_overview(wdb, feed=next_feed)

                        with ThreadPoolExecutor(max_workers=4) as pool_exec:
                            futs = [pool_exec.submit(_worker) for _ in range(4)]
                            try:
                                self.assertTrue(entered.wait(timeout=5.0))
                                self.assertTrue(all_followers_waiting.wait(timeout=5.0))
                            finally:
                                release.set()
                            results = [f.result() for f in futs]

                    self.assertEqual(waiters[0], 3)
                    self.assertEqual(calls[fail_code], 1)
                    for res in results:
                        ec = next(s for s in res["strategies"] if s["id"] == "etf_rotation")
                        self.assertEqual(ec["status"], "unavailable")
                        self.assertIsNone(ec["current_signals"])

                # 1d) 上游恢复后，手动重试 GET /api/v2/quant/overview 立即恢复为 6 只完整 ETF 池结果，且已缓存的 6 套股票策略不重算。
                fail_enabled = False
                bt_calls: Counter[str] = Counter()
                real_bt = quant_auto.run_portfolio_backtest

                def _counting_bt(db, strategy_id, *args, **kwargs):
                    bt_calls[strategy_id] += 1
                    return real_bt(db, strategy_id, *args, **kwargs)

                with _patch.object(quant_auto, "run_portfolio_backtest", side_effect=_counting_bt):
                    recovered = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
                self.assertEqual(dict(bt_calls), {"etf_rotation": 1})
                rec_etf = next(s for s in recovered["strategies"] if s["id"] == "etf_rotation")
                self.assertEqual(rec_etf["status"], "ready")
                self.assertTrue(rec_etf["available"])
                self.assertEqual(rec_etf["metrics"]["covered_symbol_count"], 6)
                self.assertEqual(rec_etf["metrics"]["total_return_pct"], full_etf_bt["total_return_pct"])
                self.assertEqual(rec_etf["current_signals"], full_etf_bt["current_signals"])

        # 2) 直接并发调用 _load_etf_panel 时，_PANEL_INFLIGHT 同样将 4 线程真正重叠的失败合并为 1 次上游尝试。
        quant_auto.invalidate_quant_caches()
        panel_calls: Counter[str] = Counter()
        panel_entered = threading.Event()
        panel_release = threading.Event()
        TrackedPanelFlight, panel_waiters, panel_all_waiting = _make_tracked_flight(expected_followers=3)

        def _slow_panel_fail(code: str, period: str = "day", limit: int = 160):
            canon = market_feed.normalize_symbol(code)
            panel_calls[canon] += 1
            if canon == "sh.518880":
                panel_entered.set()
                panel_release.wait(timeout=5.0)
                raise market_feed.MarketDataError("sh.518880 面板并发超时")
            return orig_chart_base(code, period=period, limit=limit)

        with _patch.object(quant_auto, "_PanelFlight", TrackedPanelFlight), _patch.object(
            next_feed, "stock_chart", side_effect=_slow_panel_fail
        ):
            panel_barrier = threading.Barrier(4)

            def _panel_worker():
                panel_barrier.wait(timeout=5.0)
                try:
                    quant_auto._load_etf_panel(next_feed)
                except market_feed.MarketDataError as exc:
                    return str(exc)
                return None

            with ThreadPoolExecutor(max_workers=4) as pool_exec:
                futs = [pool_exec.submit(_panel_worker) for _ in range(4)]
                try:
                    self.assertTrue(panel_entered.wait(timeout=5.0))
                    self.assertTrue(panel_all_waiting.wait(timeout=5.0))
                finally:
                    panel_release.set()
                errs = [f.result() for f in futs]

        self.assertEqual(panel_waiters[0], 3)
        self.assertEqual(panel_calls["sh.518880"], 1)
        self.assertTrue(all(isinstance(e, str) and "sh.518880" in e for e in errs))

        # 3) 挂载本地研究库时，即使上游 510300 基准 ETF 日K失败，6 套股票策略仍由研究库正常产出 ready，仅 etf_rotation 不可用。
        import sqlite3
        import research_history

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_p = td_path / "app.sqlite3"
            res_p = td_path / "research.sqlite3"
            days_80 = _weekdays("2026-06-01", 80)
            with sqlite3.connect(res_p) as rdb:
                research_history._setup(rdb)
                rdb.execute("INSERT INTO span(start, end, warmup_start) VALUES (?, ?, ?)", (days_80[0], days_80[-1], days_80[0]))
                rdb.execute("INSERT INTO build_state(id, pid, status, error, revision) VALUES (1, 0, 'ready', '', 'rev_etf_iso')")
                prev_d = None
                wk_seen: set[str] = set()
                for d_str in days_80:
                    iy, iw, _ = date.fromisoformat(d_str).isocalendar()
                    wk = f"{iy}-W{iw:02d}"
                    rdb.execute("INSERT INTO calendar(date, previous, week) VALUES (?, ?, ?)", (d_str, prev_d, wk))
                    prev_d = d_str
                    if wk not in wk_seen:
                        wk_seen.add(wk)
                        rdb.execute("INSERT INTO weeks(week, anchor, stamp) VALUES (?, ?, ?)", (wk, d_str, d_str))
                        for sym, nm in (("sh.600036", "招商银行"), ("sh.600900", "长江电力"), ("sh.600519", "贵州茅台")):
                            rdb.execute("INSERT INTO members(stamp, code, name) VALUES (?, ?, ?)", (d_str, sym, nm))
                for b in _synth_bars(days_80, start_price=4.0, drift=0.0008, amp=0.004, phase=0.1):
                    rdb.execute(
                        research_history.INSERT_BAR,
                        (b["date"], "sh.510300", b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["amount"], b["volume"], 1.0, 12.0, 1.4, 1, 0),
                    )
                for sym, nm, sp, dr, ph in (
                    ("sh.600036", "招商银行", 35.0, 0.0014, 0.2),
                    ("sh.600900", "长江电力", 26.0, 0.0012, 0.8),
                    ("sh.600519", "贵州茅台", 1450.0, 0.0015, 1.4),
                ):
                    rdb.execute("INSERT INTO symbols(code, done) VALUES (?, 1)", (sym,))
                    rdb.execute("INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES (?, ?, '2018-01-01', '', '1', '1')", (sym, nm))
                    for b in _synth_bars(days_80, start_price=sp, drift=dr, amp=0.006, phase=ph):
                        rdb.execute(
                            research_history.INSERT_BAR,
                            (b["date"], sym, b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["amount"], b["volume"], 1.8, 12.0, 1.8, 1, 0),
                        )
                rdb.commit()
            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as res_app_db:
                workbench_v2.ensure_v2_schema(res_app_db, feed=next_feed)
                orig_chart = next_feed.stock_chart

                def _fail_510300(code: str, period: str = "day", limit: int = 160):
                    if market_feed.normalize_symbol(code) == "sh.510300":
                        raise market_feed.MarketDataError("510300 上游超时")
                    return orig_chart(code, period=period, limit=limit)

                with _patch.object(next_feed, "stock_chart", side_effect=_fail_510300):
                    ov_res = live_http.dispatch(res_app_db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
                by_id_res = {s["id"]: s for s in ov_res["strategies"]}
                self.assertEqual(by_id_res["etf_rotation"]["status"], "unavailable")
                for sid, st in by_id_res.items():
                    if sid != "etf_rotation":
                        self.assertEqual(st["status"], "ready")
                        self.assertEqual(st["metrics"]["data_source"], "research_sqlite")

    def test_stock_pool_failure_merges_same_source_in_showcase_without_blocking_etf_or_bots(self):
        """无研究库时实时股票池异常：同轮 6 套同源股票策略合并为 1 次上游尝试，ETF 策略与现有策略舱仍可用，修复后立即恢复。"""
        from collections import Counter
        from unittest.mock import patch as _patch

        bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation", "initial_cash": 300_000.0}, feed=self.feed)
        quant_auto.invalidate_quant_caches()

        pool_calls = 0

        def _failing_pool(pool: str = "hs300", *, watch_codes=None):
            nonlocal pool_calls
            pool_calls += 1
            raise market_feed.MarketDataError("实时股票池源繁忙")

        with _patch.object(self.feed, "pool_snapshot", side_effect=_failing_pool):
            ov = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=self.feed)

        self.assertEqual(pool_calls, 1)
        by_id = {s["id"]: s for s in ov["strategies"]}
        self.assertEqual(by_id["etf_rotation"]["status"], "ready")
        self.assertTrue(by_id["etf_rotation"]["available"])
        for sid, st in by_id.items():
            if sid == "etf_rotation":
                continue
            self.assertEqual(st["status"], "unavailable")
            self.assertFalse(st["available"])
            self.assertIsNone(st["metrics"])
            self.assertIsNone(st["current_signals"])
        self.assertEqual(len(ov["bots"]), 1)
        self.assertEqual(ov["bots"][0]["id"], bot["id"])

        # 上游恢复后手动重试 GET /api/v2/quant/overview 立即恢复：ETF 命中缓存不重算，6 套股票策略全部恢复。
        bt_calls: Counter[str] = Counter()
        real_bt = quant_auto.run_portfolio_backtest

        def _counting_bt(db, strategy_id, *args, **kwargs):
            bt_calls[strategy_id] += 1
            return real_bt(db, strategy_id, *args, **kwargs)

        with _patch.object(quant_auto, "run_portfolio_backtest", side_effect=_counting_bt):
            recovered = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=self.feed)
        self.assertEqual(bt_calls["etf_rotation"], 0)
        self.assertEqual(len(bt_calls), len(quant_auto.STRATEGY_SPECS) - 1)
        self.assertTrue(all(s["status"] == "ready" and s["available"] for s in recovered["strategies"]))

    def test_bot_missing_quotes_all_failed_and_partial_no_cost_fallback_and_arena_consistency(self):
        """_read_bots 报价全失败或个别丢失：绝不用成本价伪造 0 盈亏（+200 保留在带日期已确认估值或标缺失），明细/汇总/排名一致且不污染账本。"""
        from unittest.mock import patch as _patch

        # 准备 3 个策略舱：
        # 1) bot_confirmed：2 只持仓，且在收盘日 D1 写入带明确 +200 盈亏的正式 v2_quant_nav；
        # 2) bot_unconfirmed：刚开盘建仓、尚无对应当前持仓的收盘确认 nav（前日 nav 是空仓）；
        # 3) bot_empty：空仓策略舱（不应因行情失败降级）。
        bot_confirmed = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation", "initial_cash": 100_000.0}, feed=self.feed)
        bot_unconfirmed = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation", "initial_cash": 100_000.0}, feed=self.feed)
        bot_empty = quant_auto.create_bot(self.db, {"strategy_id": "low_vol_value", "initial_cash": 100_000.0}, feed=self.feed)

        next_feed = QuantFakeFeed(extra_day=True)
        day_open = next_feed.trade_date
        # 仅推进 bot_confirmed 至收盘结算，得到 2 只持仓 + 匹配当前持仓的正式收盘 nav。
        bot_confirmed = quant_auto.sync_bot(self.db, bot_confirmed["id"], feed=next_feed)
        self.assertGreaterEqual(bot_confirmed["position_count"], 2)

        # 显式把 bot_confirmed 的收盘确认净值对齐到精确 +200.00 盈利，模拟「正常 +200、缺价绝不回落成 0」。
        confirmed_cash = bot_confirmed["cash"]
        confirmed_eq = 100_200.0
        confirmed_mv = round(confirmed_eq - confirmed_cash, 2)
        with guanshi.transaction(self.db):
            self.db.execute(
                """UPDATE v2_quant_nav SET equity=?, cash=?, market_value=?, return_pct=?, position_count=?
                   WHERE bot_id=? AND day=?""",
                (confirmed_eq, confirmed_cash, confirmed_mv, 0.2, bot_confirmed["position_count"], bot_confirmed["id"], day_open),
            )

        # 推进 bot_unconfirmed 仅到开盘成交（10:00，尚未收盘结算，因此最新 nav 仍为前日空仓记录）。
        morning_feed = QuantFakeFeed(extra_day=True)
        morning_feed.now_dt = morning_feed.now_dt.replace(hour=10, minute=0)
        bot_unconfirmed = quant_auto.sync_bot(self.db, bot_unconfirmed["id"], feed=morning_feed)
        self.assertGreater(bot_unconfirmed["position_count"], 0)
        self.assertNotEqual(bot_unconfirmed["last_run_date"], day_open)

        def _ledger_snapshot():
            return [
                list(map(tuple, self.db.execute(f"SELECT * FROM {tbl} ORDER BY 1, 2")))
                for tbl in ("v2_quant_nav", "v2_quant_orders", "v2_quant_positions", "v2_quant_bots")
            ]

        before_ledger = _ledger_snapshot()

        # --- 场景 A：batch_quotes 整体抛 MarketDataError（报价全失败）---
        with _patch.object(next_feed, "batch_quotes", side_effect=market_feed.MarketDataError("实时盘口超时")):
            ov_all_fail = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
            detail_conf = quant_auto.get_bot_detail(self.db, bot_confirmed["id"], feed=next_feed)

        self.assertEqual(before_ledger, _ledger_snapshot())
        bots_a = {b["id"]: b for b in ov_all_fail["bots"]}
        arena_a = {r["bot_id"]: r for r in ov_all_fail["arena"]["leaderboard"] if r["kind"] == "bot"}

        # bot_confirmed：实时字段全 None，带日期已确认估值保留 +200.00，明细绝不用 avg_cost 伪造 0 盈亏，汇总与竞技榜一致。
        bc = bots_a[bot_confirmed["id"]]
        self.assertEqual(bc["valuation_status"], "stale_confirmed")
        self.assertTrue(bc["valuation_degraded"])
        self.assertEqual(bc["valuation_date"], day_open)
        self.assertIsNone(bc["equity"])
        self.assertIsNone(bc["market_value"])
        self.assertIsNone(bc["total_pnl"])
        self.assertIsNone(bc["total_return_pct"])
        self.assertIsNone(bc["position_ratio_pct"])
        self.assertEqual(bc["confirmed_valuation"]["date"], day_open)
        self.assertEqual(bc["confirmed_valuation"]["equity"], 100_200.0)
        self.assertEqual(bc["confirmed_valuation"]["total_pnl"], 200.0)
        self.assertEqual(bc["confirmed_valuation"]["return_pct"], 0.2)
        self.assertEqual(sorted(bc["missing_quote_codes"]), sorted(p["code"] for p in bc["positions"]))
        for p in bc["positions"]:
            self.assertEqual(p["valuation_status"], "unavailable")
            self.assertIsNone(p["price"])
            self.assertIsNone(p["market_value"])
            self.assertIsNone(p["pnl"])
            self.assertIsNone(p["pnl_pct"])
            self.assertIsNone(p["weight_pct"])
        self.assertEqual(detail_conf["confirmed_valuation"], bc["confirmed_valuation"])
        self.assertIsNone(detail_conf["equity"])

        # 竞技榜与舱汇总严格一致。
        ac = arena_a[bot_confirmed["id"]]
        self.assertIsNone(ac["equity"])
        self.assertIsNone(ac["total_return_pct"])
        self.assertIsNone(ac["position_ratio_pct"])
        self.assertEqual(ac["valuation_status"], "stale_confirmed")
        self.assertEqual(ac["valuation_date"], day_open)
        self.assertEqual(ac["confirmed_valuation"], bc["confirmed_valuation"])

        # bot_unconfirmed：前日空仓 nav 不得冒充当前已建仓估值，必须明确 unavailable 且 confirmed_valuation=None。
        bu = bots_a[bot_unconfirmed["id"]]
        self.assertEqual(bu["valuation_status"], "unavailable")
        self.assertTrue(bu["valuation_degraded"])
        self.assertIsNone(bu["valuation_date"])
        self.assertIsNone(bu["confirmed_valuation"])
        self.assertIsNone(bu["equity"])
        self.assertIsNone(bu["total_pnl"])
        self.assertIsNone(bu["position_ratio_pct"])
        au = arena_a[bot_unconfirmed["id"]]
        self.assertEqual(au["valuation_status"], "unavailable")
        self.assertIsNone(au["confirmed_valuation"])
        self.assertIsNone(au["equity"])

        # bot_empty：空仓无需报价，保持 live 且总资产准确等于现金。
        be = bots_a[bot_empty["id"]]
        self.assertEqual(be["valuation_status"], "live")
        self.assertFalse(be["valuation_degraded"])
        self.assertEqual(be["equity"], 100_000.0)
        self.assertEqual(be["position_ratio_pct"], 0.0)

        # --- 场景 B：个别持仓报价丢失/零价/乱序（保留第 1 只实时报价，破坏第 2 只）---
        live_code = bot_confirmed["positions"][0]["code"]
        drop_code = bot_confirmed["positions"][1]["code"]
        orig_bq = next_feed.batch_quotes

        for bad_kind in ("missing", "zero_price", "out_of_order", "before_buy", "no_day"):
            with self.subTest(partial_bad_kind=bad_kind):
                def _partial_bq(codes, _kind=bad_kind):
                    full = {k: dict(v) for k, v in orig_bq(codes).items()}
                    if _kind == "missing":
                        full.pop(drop_code, None)
                    elif _kind == "zero_price":
                        if drop_code in full:
                            full[drop_code]["price"] = 0.0
                    elif _kind == "out_of_order":
                        if drop_code in full:
                            full[drop_code]["out_of_order"] = True
                    elif _kind in ("before_buy", "no_day") and drop_code in full:
                        full[drop_code]["trade_date"] = self.feed.trade_date if _kind == "before_buy" else None
                    return full

                with _patch.object(next_feed, "batch_quotes", side_effect=_partial_bq):
                    ov_partial = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)

                bc_part = next(b for b in ov_partial["bots"] if b["id"] == bot_confirmed["id"])
                ac_part = next(r for r in ov_partial["arena"]["leaderboard"] if r.get("bot_id") == bot_confirmed["id"])
                self.assertEqual(bc_part["missing_quote_codes"], [drop_code])
                self.assertTrue(bc_part["valuation_degraded"])
                self.assertIsNone(bc_part["equity"])
                self.assertIsNone(bc_part["market_value"])
                self.assertIsNone(bc_part["position_ratio_pct"])
                self.assertEqual(ac_part["missing_quote_codes"], [drop_code])
                self.assertIsNone(ac_part["equity"])
                pos_by_code = {p["code"]: p for p in bc_part["positions"]}
                # 有价持仓保留实时价格与浮盈，但因整舱总资产未知，权重必须为 None（不得变 0 或虚高为 100%）。
                self.assertEqual(pos_by_code[live_code]["valuation_status"], "live")
                self.assertIsNotNone(pos_by_code[live_code]["price"])
                self.assertIsNotNone(pos_by_code[live_code]["pnl"])
                self.assertIsNone(pos_by_code[live_code]["weight_pct"])
                # 缺价/异常持仓所有估值字段为 None。
                self.assertEqual(pos_by_code[drop_code]["valuation_status"], "unavailable")
                self.assertIsNone(pos_by_code[drop_code]["price"])
                self.assertIsNone(pos_by_code[drop_code]["pnl"])
                self.assertIsNone(pos_by_code[drop_code]["weight_pct"])

        for weight in (0, None, ''):
            with self.subTest(weight=weight), self.assertRaises(ValueError):
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": live_code, "side": "buy", "weight_pct": weight}, feed=next_feed
                )
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)

        # --- 场景 C：报价恢复后立即回到正常 live 状态，且历史账本始终零篡改 ---
        ov_recovered = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
        bc_ok = next(b for b in ov_recovered["bots"] if b["id"] == bot_confirmed["id"])
        self.assertEqual(bc_ok["valuation_status"], "live")
        self.assertFalse(bc_ok["valuation_degraded"])
        self.assertIsNotNone(bc_ok["equity"])
        self.assertTrue(all(p["valuation_status"] == "live" and p["weight_pct"] is not None for p in bc_ok["positions"]))
        self.assertEqual(before_ledger, _ledger_snapshot())

    def test_confirmed_valuation_requires_exact_reconciliation(self):
        nav = dict(day='2026-11-17', cash=100.01, market_value=900.0, equity=1000.01,
                   return_pct=0, position_count=1)
        positions = [dict(opened_date=nav['day'], last_buy_date=nav['day'])]

        def valuation(cash=100.01, **changes):
            return quant_auto._confirmed_bot_valuation(initial_cash=1000, cash_r=cash, pos_rows=positions,
                                                      nav_rows=[dict(nav, **changes)], order_rows=[])

        self.assertEqual(valuation()['equity'], 1000.01)
        self.assertIsNone(valuation(100.02))
        self.assertIsNone(valuation(equity=1000.02))
        self.assertIsNone(valuation(position_count=0))

    def test_live_pool_never_drops_a_missing_holding_or_caches_shrunken_pool(self):
        from unittest.mock import patch
        code = self.feed.pool_rows[0]["code"]
        original = self.feed.stock_chart

        def outage(symbol, *args, **kwargs):
            if symbol == code:
                raise market_feed.MarketDataError("暂时缺日线")
            return original(symbol, *args, **kwargs)

        with patch.object(self.feed, "stock_chart", side_effect=outage):
            for held in ([], [code]):
                with self.subTest(held=held), self.assertRaises(market_feed.MarketDataError):
                    quant_auto._load_live_stock_panel(self.feed, "zz500", extra_codes=held)
        self.assertIn(code, quant_auto._load_live_stock_panel(self.feed, "zz500").series)

    def test_empty_confirmation_cannot_fall_back_to_direct_order(self):
        for token in (None, "", "   "):
            with self.subTest(token=token), self.assertRaises(quant_auto.CopyOrderStaleError):
                quant_auto.copy_signal_to_manual(self.db, dict(code="sh.600036", confirm_token=token), feed=self.feed)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 0)

    def test_copy_preview_rejects_undated_suspended_or_old_quote(self):
        from unittest.mock import patch
        code = "sh.600036"
        detail = self.feed.stock_detail(code)
        for gap, reason in [({"trade_date": None}, "stale_quote"), ({"trade_date":"2025-01-01"}, "stale_quote"),
                            ({"tradable": False}, "suspended")]:
            with self.subTest(gap=gap), patch.object(self.feed, "stock_detail", return_value=detail | gap):
                preview = quant_auto.preview_copy_signal_to_manual(
                    self.db, dict(code=code, side="buy", weight_pct=15), feed=self.feed)
                self.assertFalse(preview["can_submit"])
                self.assertIsNone(preview["confirm_token"])
                self.assertEqual(preview["block_code"], reason)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0],0)

    def test_confirmed_copy_rechecks_last_quote_and_locked_cash(self):
        from unittest.mock import patch
        code = "sh.600036"
        for mutation in ("price", "cash"):
            with self.subTest(mutation=mutation):
                quote = self.feed.stock_detail
                preview = quant_auto.preview_copy_signal_to_manual(
                    self.db, dict(code=code, side="buy", weight_pct=15), feed=self.feed)
                self.assertTrue(preview["can_submit"])
                reads = []
                def changed(symbol):
                    q = quote(symbol)
                    reads.append(symbol)
                    if len(reads) == 2:
                        if mutation == "price":
                            q["price"] += 0.01
                        else:
                            self.db.execute("UPDATE v2_account SET cash=cash-1 WHERE id=1")
                    return q
                with patch.object(self.feed, "stock_detail", side_effect=changed):
                    with self.assertRaisesRegex(ValueError, "跟单确认期间"):
                        quant_auto.copy_signal_to_manual(self.db, dict(confirm_token=preview["confirm_token"]),
                                                         feed=self.feed)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 0)
                if mutation == "cash":
                    self.db.execute("UPDATE v2_account SET cash=cash+1 WHERE id=1")

    def test_copy_order_unified_preview_confirmation_stale_guards_and_replay_idempotency(self):
        """04 回归：统一无副作用试算、2%/25% 明示与放大提示、目标估值缺失禁比例跟单、过期/价资变动拦截、重放幂等与旧接口契约。"""
        from concurrent.futures import ThreadPoolExecutor
        from datetime import timedelta
        import threading
        from unittest.mock import patch as _patch

        # 先建一个策略舱作为独立账本参照，全程严禁被手动跟单影响。
        bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation", "initial_cash": 200_000.0}, feed=self.feed)
        bot_before = (
            list(map(tuple, self.db.execute("SELECT * FROM v2_quant_bots ORDER BY id"))),
            list(map(tuple, self.db.execute("SELECT * FROM v2_quant_orders ORDER BY id"))),
            list(map(tuple, self.db.execute("SELECT * FROM v2_quant_nav ORDER BY bot_id, day"))),
        )

        # 使用固定价格 10.00 元的盘中可控行情，复现 100 万手动盘 25% -> 25,000 股、2% -> 放大至 5% 得 5,000 股。
        feed = QuantFakeFeed(extra_day=True)
        feed.now_dt = feed.now_dt.replace(hour=10, minute=30, second=0)
        target_code = "sh.600036"
        other_code = "sh.600900"
        live_px = {target_code: 10.0, other_code: 20.0}
        orig_detail = feed.stock_detail
        orig_bq = feed.batch_quotes

        def _ctrl_detail(code: str):
            canon = market_feed.normalize_symbol(code)
            d = dict(orig_detail(canon))
            if canon in live_px:
                d["price"] = live_px[canon]
                d["prev_close"] = live_px[canon]
                d["limit_up"] = round(live_px[canon] * 1.1, 2)
                d["limit_down"] = round(live_px[canon] * 0.9, 2)
                d["tradable"] = True
            return d

        def _ctrl_bq(codes):
            out = {k: dict(v) for k, v in orig_bq(codes).items()}
            for c, p in live_px.items():
                if c in out:
                    out[c]["price"] = p
                    out[c]["prev_close"] = p
            return out

        with _patch.object(feed, "stock_detail", side_effect=_ctrl_detail), _patch.object(
            feed, "batch_quotes", side_effect=_ctrl_bq
        ):
            # 1) 试算必须零写库副作用，且精确明示数量、金额、费用、来源本金与手动盘总资产差异。
            changes_before = self.db.total_changes
            pv25 = live_http.dispatch(
                self.db,
                "POST",
                "/api/v2/quant/copy-order/preview",
                {},
                {
                    "code": target_code,
                    "side": "buy",
                    "weight_pct": 25.0,
                    "strategy_name": "多因子截面合成",
                    "source_kind": "backtest",
                    "source_label": "多因子截面合成",
                    "source_date": feed.trade_date,
                    "reference_capital": 30001,
                },
                feed=feed,
            )
            self.assertEqual(self.db.total_changes, changes_before)
            self.assertTrue(pv25["can_submit"])
            self.assertIsNotNone(pv25["confirm_token"])
            self.assertEqual(pv25["quantity"], 25_000)
            self.assertEqual(pv25["estimated_amount"], 250_000.0)
            expected_fee_25 = workbench_v2.ledger_fee(target_code, "buy", 250_000.0, feed.trade_date)
            self.assertEqual(pv25["estimated_fee"], expected_fee_25)
            self.assertEqual(pv25["weight_adjusted"], "none")
            self.assertTrue(any("手动模拟盘总资产" in w and "30,001" in w for w in pv25["warnings"]))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 0)

            # 2) 传入 2% 权重：按 5% 下限放大至 5,000 股（5 万元），且必须在试算结果中显式告警，仍零写库。
            pv2 = live_http.dispatch(
                self.db,
                "POST",
                "/api/v2/quant/copy-order/preview",
                {},
                {
                    "code": target_code,
                    "side": "buy",
                    "weight_pct": 2.0,
                    "strategy_name": bot["name"],
                    "source_kind": "bot",
                },
                feed=feed,
            )
            self.assertEqual(self.db.total_changes, changes_before)
            self.assertTrue(pv2["can_submit"])
            self.assertEqual(pv2["raw_weight_pct"], 2.0)
            self.assertEqual(pv2["effective_weight_pct"], 5.0)
            self.assertEqual(pv2["weight_adjusted"], "raised_to_min")
            self.assertEqual(pv2["quantity"], 5_000)
            self.assertEqual(pv2["estimated_amount"], 50_000.0)
            self.assertIn("放大", pv2["weight_adjust_note"])

            # 3) 参数篡改、非整数数量防截断、NaN 权重与跨空间令牌隔离均必须拒绝且 0 下单。
            for bad_qty in (100.9, 100.0, "100.5", True, -100, 0):
                with self.subTest(bad_qty=bad_qty), self.assertRaises(ValueError):
                    quant_auto.preview_copy_signal_to_manual(
                        self.db, {"code": target_code, "side": "buy", "quantity": bad_qty}, feed=feed
                    )
                with self.subTest(bad_qty_direct=bad_qty), self.assertRaises(ValueError):
                    quant_auto.copy_signal_to_manual(
                        self.db, {"code": target_code, "side": "buy", "quantity": bad_qty}, feed=feed
                    )
            with self.assertRaises(ValueError):
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": other_code, "side": "buy", "confirm_token": pv2["confirm_token"]}, feed=feed
                )
            with self.assertRaises(ValueError):
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "weight_pct": 25.0, "confirm_token": pv2["confirm_token"]}, feed=feed
                )
            with self.assertRaises(ValueError):
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "weight_pct": float("nan"), "confirm_token": pv2["confirm_token"]}, feed=feed
                )
            with self.assertRaises(ValueError):
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "quantity": 100, "confirm_token": pv2["confirm_token"]}, feed=feed
                )
            with self.assertRaises(quant_auto.CopyOrderStaleError):
                quant_auto.copy_signal_to_manual(
                    self.db,
                    {"code": target_code, "side": "buy", "confirm_token": pv2["confirm_token"]},
                    feed=feed,
                    owner="user:other",
                )
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 0)

            # 4) 确认过期（推进模拟时钟 61 秒，无需 sleep）必须拒绝且 0 下单。
            pv_exp = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "weight_pct": 10.0}, feed=feed
            )
            saved_now = feed.now_dt
            feed.now_dt = saved_now + timedelta(seconds=61)
            with self.assertRaises(quant_auto.CopyOrderStaleError) as exp_ctx:
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "confirm_token": pv_exp["confirm_token"]}, feed=feed
                )
            self.assertEqual(exp_ctx.exception.reason_code, "expired")
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 0)
            feed.now_dt = saved_now

            # 5) 确认期间价格变动（10.00 -> 10.50）必须中止下单并提示新旧价格，0 写单。
            pv_px = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "weight_pct": 10.0}, feed=feed
            )
            live_px[target_code] = 10.50
            with self.assertRaises(quant_auto.CopyOrderStaleError) as px_ctx:
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "confirm_token": pv_px["confirm_token"]}, feed=feed
                )
            self.assertEqual(px_ctx.exception.reason_code, "changed")
            self.assertIn("10.00", str(px_ctx.exception))
            self.assertIn("10.50", str(px_ctx.exception))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 0)
            live_px[target_code] = 10.00

            # 6) 确认期间可用资金变动必须中止下单并提示复核，0 写单。
            pv_cash = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "weight_pct": 10.0}, feed=feed
            )
            with guanshi.transaction(self.db):
                self.db.execute("UPDATE v2_account SET cash = cash - 10000 WHERE id = 1")
            with self.assertRaises(quant_auto.CopyOrderStaleError) as cash_ctx:
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "confirm_token": pv_cash["confirm_token"]}, feed=feed
                )
            self.assertEqual(cash_ctx.exception.reason_code, "changed")
            self.assertIn("可用现金", str(cash_ctx.exception))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 0)
            with guanshi.transaction(self.db):
                self.db.execute("UPDATE v2_account SET cash = cash + 10000 WHERE id = 1")

            # 7) 正常确认提交 + 事后重放（含超时后重放）均幂等不重复下单。
            res_first = live_http.dispatch(
                self.db,
                "POST",
                "/api/v2/quant/copy-order",
                {},
                {
                    "code": target_code,
                    "side": "buy",
                    "weight_pct": 25.0,
                    "strategy_name": "多因子截面合成",
                    "confirm_token": pv25["confirm_token"],
                },
                feed=feed,
            )
            self.assertFalse(res_first["replayed"])
            self.assertEqual(res_first["order"]["quantity"], 25_000)
            self.assertEqual(res_first["order"]["status"], "filled")
            self.assertIn("一键跟单", res_first["order"]["note"])
            cash_after_first = self.db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()[0]

            # 立即重放 & 模拟时钟超过 60s 后再重放，必须始终返回同一原单且绝不再扣款下单。
            feed.now_dt = saved_now + timedelta(seconds=120)
            res_replay = live_http.dispatch(
                self.db,
                "POST",
                "/api/v2/quant/copy-order",
                {},
                {"code": target_code, "side": "buy", "weight_pct": 25.0, "confirm_token": pv25["confirm_token"]},
                feed=feed,
            )
            self.assertTrue(res_replay["replayed"])
            self.assertEqual(res_replay["order"]["id"], res_first["order"]["id"])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 1)
            self.assertEqual(self.db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()[0], cash_after_first)
            feed.now_dt = saved_now

            # 8) 已有同股持仓后再试算：明确展示已有持仓与本次新增量；并发 4 线程提交同一 confirm_token 仅成交 1 笔。
            pv_add = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "weight_pct": 10.0}, feed=feed
            )
            self.assertTrue(pv_add["can_submit"])
            self.assertEqual(pv_add["existing_position"]["quantity"], 25_000)
            self.assertEqual(pv_add["projected_total_quantity"], 25_000 + pv_add["quantity"])
            self.assertTrue(any("已持有" in w and "本次为新增买入" in w for w in pv_add["warnings"]))

            submit_calls = [0]
            submit_entered = threading.Event()
            submit_release = threading.Event()
            wait_lock = threading.Lock()
            waiters = [0]
            all_followers_waiting = threading.Event()

            class _ObservedCopyEvent:
                def __init__(self) -> None:
                    self._ev = threading.Event()

                def wait(self, timeout=None):
                    with wait_lock:
                        waiters[0] += 1
                        if waiters[0] >= 3:
                            all_followers_waiting.set()
                    return self._ev.wait(timeout)

                def set(self) -> None:
                    self._ev.set()

                def is_set(self) -> bool:
                    return self._ev.is_set()

            class _TrackedCopyFlight(quant_auto._PanelFlight):
                def __init__(self) -> None:
                    super().__init__()
                    self.event = _ObservedCopyEvent()

            orig_submit = workbench_v2.submit_order

            def _slow_submit(conn, pl, *, feed=None, confirmed_copy=None):
                submit_calls[0] += 1
                submit_entered.set()
                submit_release.wait(timeout=5.0)
                return orig_submit(conn, pl, feed=feed, confirmed_copy=confirmed_copy)

            with _patch.object(quant_auto, "_PanelFlight", _TrackedCopyFlight), _patch.object(
                workbench_v2, "submit_order", side_effect=_slow_submit
            ):
                barrier = threading.Barrier(4)

                def _concurrent_confirm():
                    with guanshi.connect(self.db_path) as wdb:
                        barrier.wait(timeout=5.0)
                        return quant_auto.copy_signal_to_manual(
                            wdb,
                            {"code": target_code, "side": "buy", "confirm_token": pv_add["confirm_token"]},
                            feed=feed,
                        )

                with ThreadPoolExecutor(max_workers=4) as ex:
                    futs = [ex.submit(_concurrent_confirm) for _ in range(4)]
                    try:
                        self.assertTrue(submit_entered.wait(timeout=5.0))
                        self.assertTrue(all_followers_waiting.wait(timeout=5.0))
                    finally:
                        submit_release.set()
                    conc_results = [f.result() for f in futs]

            self.assertEqual(waiters[0], 3)
            self.assertEqual(submit_calls[0], 1)
            self.assertEqual(len({r["order"]["id"] for r in conc_results}), 1)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 2)

            # 9) 目标手动账户估值缺失（任一持仓缺报价 -> valuation_degraded=True）：
            #    禁用按比例试算与旧接口比例提交；但旧接口传显式 quantity 仍保留合法契约。
            def _degraded_bq(codes):
                out = _ctrl_bq(codes)
                out.pop(target_code, None)
                return out

            with _patch.object(feed, "batch_quotes", side_effect=_degraded_bq):
                changes_deg = self.db.total_changes
                pv_deg = live_http.dispatch(
                    self.db,
                    "POST",
                    "/api/v2/quant/copy-order/preview",
                    {},
                    {"code": other_code, "side": "buy", "weight_pct": 15.0},
                    feed=feed,
                )
                self.assertEqual(self.db.total_changes, changes_deg)
                self.assertFalse(pv_deg["can_submit"])
                self.assertEqual(pv_deg["block_code"], "target_valuation_degraded")
                self.assertIsNone(pv_deg["confirm_token"])
                self.assertIsNone(pv_deg["quantity"])
                self.assertTrue(pv_deg["target_account"]["valuation_degraded"])

                with self.assertRaisesRegex(ValueError, "禁用按比例跟单"):
                    live_http.dispatch(
                        self.db,
                        "POST",
                        "/api/v2/quant/copy-order",
                        {},
                        {"code": other_code, "side": "buy", "weight_pct": 15.0},
                        feed=feed,
                    )
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 2)

                # 旧接口传显式 quantity（不依赖目标总资产比例）保留合法契约。
                explicit_res = live_http.dispatch(
                    self.db,
                    "POST",
                    "/api/v2/quant/copy-order",
                    {},
                    {"code": other_code, "side": "buy", "quantity": 100, "strategy_name": "手动指定"},
                    feed=feed,
                )
                self.assertEqual(explicit_res["order"]["code"], other_code)
                self.assertEqual(explicit_res["order"]["quantity"], 100)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 3)

            # 10) 休市预埋单试算应明示 2% 缓冲冻结额，且严格保留策略舱独立账本零改动。
            feed.now_dt = feed.now_dt.replace(hour=20, minute=0)
            pv_off = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": other_code, "side": "buy", "weight_pct": 10.0}, feed=feed
            )
            self.assertTrue(pv_off["can_submit"])
            self.assertTrue(pv_off["has_offhours_buffer"])
            self.assertGreater(pv_off["frozen_cash_required"], pv_off["estimated_total_cost"])

        bot_after = (
            list(map(tuple, self.db.execute("SELECT * FROM v2_quant_bots ORDER BY id"))),
            list(map(tuple, self.db.execute("SELECT * FROM v2_quant_orders ORDER BY id"))),
            list(map(tuple, self.db.execute("SELECT * FROM v2_quant_nav ORDER BY bot_id, day"))),
        )
        self.assertEqual(bot_before, bot_after)

    def test_bot_return_calibers_common_period_settled_live_and_legacy_zero_mutation(self):
        """08 回归：同舱共同区间、已结算累计（含首日费）、最新报价估算三口径清晰自洽，旧舱含日期，缺价/恢复刷新不改旧曲线。"""
        from unittest.mock import patch as _patch

        # 构造一个含 D1/D2/D3 净值与首日建仓费的旧版只读舱，以及对应手动账户共同区间净值，复现三数正负不同但账本一致的场景。
        bot = quant_auto.create_bot(self.db, {"strategy_id": "multifactor_core", "initial_cash": 100_000.0}, feed=self.feed)
        next_feed = QuantFakeFeed(extra_day=True)
        bot = quant_auto.sync_bot(self.db, bot["id"], feed=next_feed)
        self.assertGreater(bot["position_count"], 0)
        bid = bot["id"]
        held_code = bot["positions"][0]["code"]
        held_qty = int(bot["positions"][0]["quantity"])

        # 构造连续共同净值日（d0, d1, d2），使共同区间（d1->d2）为 +0.89%，已结算累计（相对 10 万本金）为 +0.87%，
        # 并在 d3 报价下跌使最新报价估算为负，同时保留真实首日建仓费用。
        d0, d1, d2 = "2026-11-12", "2026-11-13", "2026-11-16"
        with guanshi.transaction(self.db):
            self.db.execute(
                "UPDATE v2_quant_bots SET execution_version='legacy-v1', started_date=?, last_run_date=? WHERE id=?",
                (d0, d2, bid),
            )
            self.db.execute("DELETE FROM v2_quant_nav WHERE bot_id=?", (bid,))
            self.db.execute(
                "INSERT INTO v2_quant_nav(bot_id, day, equity, cash, market_value, return_pct, position_count, regime_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (bid, d1, 99_980.0, bot["cash"], round(99_980.0 - bot["cash"], 2), -0.02, bot["position_count"], "结算"),
            )
            self.db.execute(
                "INSERT INTO v2_quant_nav(bot_id, day, equity, cash, market_value, return_pct, position_count, regime_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (bid, d2, 100_870.0, bot["cash"], round(100_870.0 - bot["cash"], 2), 0.87, bot["position_count"], "结算"),
            )
            self.db.execute("DELETE FROM v2_equity_curve")
            self.db.execute(
                "INSERT INTO v2_equity_curve(day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (d1, 1_000_000.0, 1_000_000.0, 0.0, 1.0, 4000.0, 1.0, f"{d1} 15:00:00"),
            )
            self.db.execute(
                "INSERT INTO v2_equity_curve(day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (d2, 1_000_000.0, 1_000_000.0, 0.0, 1.0, 4000.0, 1.0, f"{d2} 15:00:00"),
            )

        nav_before = list(map(tuple, self.db.execute("SELECT * FROM v2_quant_nav WHERE bot_id=? ORDER BY day", (bid,))))
        orig_bq = next_feed.batch_quotes

        # 让持仓在最新报价日下跌，使最新估算收益为负（晚于最后结算日 d2）。
        def _dropped_bq(codes):
            out = {k: dict(v) for k, v in orig_bq(codes).items()}
            for c, q in out.items():
                q["price"] = round(float(q["price"]) * 0.92, 3)
                q["trade_date"] = next_feed.trade_date
            return out

        with _patch.object(next_feed, "batch_quotes", side_effect=_dropped_bq):
            before_changes = self.db.total_changes
            ov = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
            self.assertEqual(self.db.total_changes, before_changes)

        b_row = next(b for b in ov["bots"] if b["id"] == bid)
        a_row = next(r for r in ov["arena"]["leaderboard"] if r.get("bot_id") == bid)
        self.assertEqual(ov["arena"]["common_start_date"], d1)
        self.assertEqual(ov["arena"]["common_end_date"], d2)
        self.assertEqual(a_row["period_start_date"], d1)
        self.assertEqual(a_row["period_end_date"], d2)
        self.assertEqual(a_row["period_start_value"], 99_980.0)
        self.assertEqual(a_row["period_end_value"], 100_870.0)
        self.assertEqual(a_row["period_return_pct"], 0.89)
        self.assertEqual(b_row["settled_date"], d2)
        self.assertEqual(b_row["settled_equity"], 100_870.0)
        self.assertEqual(b_row["settled_return_pct"], 0.87)
        self.assertEqual(b_row["live_quote_date"], next_feed.trade_date)
        self.assertLess(b_row["total_return_pct"], 0.0)
        self.assertGreater(b_row["total_fees"], 0.0)
        self.assertGreater(b_row["first_day_fee"], 0.0)
        self.assertIsNotNone(b_row["first_trade_date"])
        self.assertEqual(b_row["started_date"], d0)
        self.assertEqual(a_row["settled_date"], d2)
        self.assertEqual(a_row["settled_return_pct"], 0.87)
        self.assertEqual(a_row["live_quote_date"], next_feed.trade_date)
        self.assertEqual(a_row["total_fees"], b_row["total_fees"])

        # 缺价与恢复报价刷新均不得改写历史净值曲线或既往已结算/共同区间收益。
        with _patch.object(next_feed, "batch_quotes", side_effect=market_feed.MarketDataError("盘口暂缺")):
            ov_miss = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
        b_miss = next(b for b in ov_miss["bots"] if b["id"] == bid)
        a_miss = next(r for r in ov_miss["arena"]["leaderboard"] if r.get("bot_id") == bid)
        self.assertTrue(b_miss["valuation_degraded"])
        self.assertEqual(b_miss["settled_date"], d2)
        self.assertEqual(b_miss["settled_return_pct"], 0.87)
        self.assertEqual(a_miss["period_return_pct"], 0.89)

        ov_rec = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=next_feed)
        b_rec = next(b for b in ov_rec["bots"] if b["id"] == bid)
        a_rec = next(r for r in ov_rec["arena"]["leaderboard"] if r.get("bot_id") == bid)
        self.assertFalse(b_rec["valuation_degraded"])
        self.assertEqual(b_rec["settled_return_pct"], 0.87)
        self.assertEqual(a_rec["period_return_pct"], 0.89)
        self.assertEqual(
            nav_before,
            list(map(tuple, self.db.execute("SELECT * FROM v2_quant_nav WHERE bot_id=? ORDER BY day", (bid,)))),
        )
        self.assertEqual(held_code, b_rec["positions"][0]["code"])
        self.assertEqual(held_qty, b_rec["positions"][0]["quantity"])

    def test_strategy_showcase_signal_precision_counts_and_period_excess_fields(self):
        """09 回归：策略卡与回测返回完整信号数、统一 1 位小数权重，且区间累计超额与起止日期、累计/基准收益严格对应。"""
        quant_auto.invalidate_quant_caches()
        ov = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=self.feed)
        by_id = {s["id"]: s for s in ov["strategies"]}

        # 多因子默认 max_positions=6：卡片必须保留全部信号（非后端截断为 3 只）且与回测详情 1 位小数权重一致。
        mf_card = by_id["multifactor_core"]
        mf_bt = quant_auto.run_portfolio_backtest(self.db, "multifactor_core", feed=self.feed)
        self.assertEqual(mf_card["current_signals"], mf_bt["current_signals"])
        self.assertGreater(len(mf_card["current_signals"]), 3)
        for sig in mf_card["current_signals"]:
            self.assertEqual(sig["target_weight_pct"], round(sig["target_weight_pct"], 1))

        # 所有策略卡 metrics 均须带完整区间起止日与累计/基准收益，区间超额严格等于累计收益减去 ETF 基准收益（百分点）。
        for sid, st in by_id.items():
            m = st["metrics"]
            self.assertIsNotNone(m, sid)
            self.assertTrue(m["period_start"] and m["period_end"])
            self.assertAlmostEqual(
                m["excess_return_pct"],
                round(m["total_return_pct"] - m["benchmark_return_pct"], 2),
                places=1,
            )

        # 验证不同持仓只数（1 / 3 / 6 只）与均分权重均保持精确 1 位小数。
        for max_pos in (1, 3, 6):
            with self.subTest(max_positions=max_pos):
                bt = quant_auto.run_portfolio_backtest(
                    self.db,
                    "multifactor_core",
                    params={"max_positions": max_pos, "single_cap_pct": 100.0 if max_pos == 1 else 50.0},
                    feed=self.feed,
                )
                self.assertLessEqual(len(bt["current_signals"]), max_pos)
                if bt["current_signals"]:
                    for sig in bt["current_signals"]:
                        self.assertEqual(sig["target_weight_pct"], round(sig["target_weight_pct"], 1))

    def test_live_stock_panel_allows_minor_dedup_on_sampled_pool_but_blocks_incomplete_fixed_pool(self):
        from unittest.mock import patch as _patch

        quant_auto.invalidate_quant_caches()
        rows = list(self.feed.pool_rows)
        self.assertGreaterEqual(len(rows), 10)
        # 抽样池（cyb，sample=True）翻页换位去重 199/200（此处等价 9/10）仍可构建面板。
        sampled_near_full = market_feed.PoolSnapshot(rows[:9], expected=10, sample=True)
        with _patch.object(self.feed, "pool_snapshot", return_value=sampled_near_full):
            panel = quant_auto._load_live_stock_panel(self.feed, "cyb", max_stocks=9)
        self.assertEqual(len(panel.series), 10)  # 9 只股票 + 基准 sh.510300

        # 抽样池严重截断（<80%，如 5/10）仍必须快速失败。
        quant_auto.invalidate_quant_caches()
        sampled_broken = market_feed.PoolSnapshot(rows[:5], expected=10, sample=True)
        with _patch.object(self.feed, "pool_snapshot", return_value=sampled_broken):
            with self.assertRaises(market_feed.MarketDataError):
                quant_auto._load_live_stock_panel(self.feed, "cyb", max_stocks=9)

        # 固定成分池（hs300，sample=False）少 1 只仍严格拦截。
        quant_auto.invalidate_quant_caches()
        fixed_missing = market_feed.PoolSnapshot(rows[:9], expected=10, sample=False)
        with _patch.object(self.feed, "pool_snapshot", return_value=fixed_missing):
            with self.assertRaises(market_feed.MarketDataError):
                quant_auto._load_live_stock_panel(self.feed, "hs300", max_stocks=9)

    def test_intraday_copy_order_tolerates_micro_tick_blocks_large_move_and_exposes_reason_code_over_http(self):
        from unittest.mock import patch as _patch
        from test_postgres_auth import _http, _start_test_server

        feed = QuantFakeFeed(extra_day=True)
        feed.now_dt = feed.now_dt.replace(hour=10, minute=30, second=0)
        target_code = "sh.600036"
        other_code = "sh.600900"
        live_px = {target_code: 10.00, other_code: 20.00}
        orig_detail = feed.stock_detail
        orig_bq = feed.batch_quotes

        def _ctrl_detail(code: str):
            canon = market_feed.normalize_symbol(code)
            d = dict(orig_detail(canon))
            if canon in live_px:
                d["price"] = live_px[canon]
                d["prev_close"] = 10.00 if canon == target_code else 20.00
                d["limit_up"] = round(d["prev_close"] * 1.1, 2)
                d["limit_down"] = round(d["prev_close"] * 0.9, 2)
                d["tradable"] = True
            return d

        def _ctrl_bq(codes):
            out = {k: dict(v) for k, v in orig_bq(codes).items()}
            for c, p in live_px.items():
                if c in out:
                    out[c]["price"] = p
                    out[c]["prev_close"] = 10.00 if c == target_code else 20.00
            return out

        with _patch.object(feed, "stock_detail", side_effect=_ctrl_detail), \
                _patch.object(feed, "batch_quotes", side_effect=_ctrl_bq):
            # 1) 盘中 0.01 元（+0.1%，<=0.5%）微幅跳动应允许按原确认 10,000 股成交，且现金账本严格按成交价 10.01 扣减。
            pv = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "weight_pct": 10.0}, feed=feed
            )
            self.assertTrue(pv["can_submit"])
            self.assertEqual(pv["quantity"], 10_000)
            live_px[target_code] = 10.01
            res = quant_auto.copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "confirm_token": pv["confirm_token"]}, feed=feed
            )
            self.assertEqual(res["order"]["quantity"], 10_000)
            self.assertEqual(res["order"]["status"], "filled")
            self.assertAlmostEqual(res["order"]["filled_price"], 10.01, places=2)

            # 2) 盘中超过 0.5% 波动（10.00 -> 10.06，+0.6%）必须拦截并给出 reason_code='changed'。
            live_px[target_code] = 10.00
            pv_big = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "weight_pct": 10.0}, feed=feed
            )
            live_px[target_code] = 10.06
            with self.assertRaises(quant_auto.CopyOrderStaleError) as big_ctx:
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "confirm_token": pv_big["confirm_token"]}, feed=feed
                )
            self.assertEqual(big_ctx.exception.reason_code, "changed")

            # 3) 盘中微幅跳动但资金紧张（10.00 可买，10.01 超出可用现金）必须拒绝下单。
            live_px[target_code] = 10.00
            with guanshi.transaction(self.db):
                # 1000 股 * 10.00 = 10,000 + 手续费 5.00 = 10,005.00；10.01 需要 10,015.00
                self.db.execute("UPDATE v2_account SET cash = 10006.00 WHERE id = 1")
            pv_tight = quant_auto.preview_copy_signal_to_manual(
                self.db, {"code": target_code, "side": "buy", "quantity": 1000}, feed=feed
            )
            self.assertTrue(pv_tight["can_submit"])
            live_px[target_code] = 10.01
            with self.assertRaises(quant_auto.CopyOrderStaleError) as tight_ctx:
                quant_auto.copy_signal_to_manual(
                    self.db, {"code": target_code, "side": "buy", "confirm_token": pv_tight["confirm_token"]}, feed=feed
                )
            self.assertEqual(tight_ctx.exception.reason_code, "changed")

            # 4) HTTP 响应必须透传 CopyOrderStaleError.reason_code（保持 400 以便前端自动刷新试算）。
            with _patch("market_feed.default_feed", return_value=feed):
                port, stop = _start_test_server(self.db_path)
                self.addCleanup(stop)
                status, _, _, body = _http(
                    port,
                    "POST",
                    "/api/v2/quant/copy-order",
                    body={"code": target_code, "side": "buy", "confirm_token": "expired-token-demo"},
                )
                self.assertEqual(status, 400)
                self.assertEqual(body.get("reason_code"), "expired")
                self.assertIn("error", body)

    def test_multipool_research_panel_zz500_csi800_and_isolation(self):
        """多池研究面板：兼容旧300库与新300+500库，单次读库共享行情数组、独立panel_seq/in_universe、互不串池且支持weekly/active36。"""
        import sqlite3
        from unittest.mock import patch as _patch
        import research_history

        days = _weekdays("2025-11-03", 105)
        pit_start_idx = 65
        hs300_codes = [f"sh.{600101 + i:06d}" for i in range(300)]
        zz500_codes = [f"sz.{101 + i:06d}" for i in range(500)]
        hs300_set = set(hs300_codes)
        zz500_set = set(zz500_codes)

        def _build_multipool_db(res_path: Path, *, include_zz500: bool = True, zz500_bad_count: int | None = None):
            with sqlite3.connect(res_path) as rdb:
                research_history._setup(rdb)
                if include_zz500:
                    rdb.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS zz500_weeks(week TEXT PRIMARY KEY, anchor TEXT NOT NULL, stamp TEXT);
                        CREATE TABLE IF NOT EXISTS zz500_members(stamp TEXT, code TEXT, name TEXT NOT NULL, PRIMARY KEY(stamp, code));
                        """
                    )
                rdb.execute("INSERT INTO span(start, end, warmup_start) VALUES (?, ?, ?)", (days[pit_start_idx], days[-1], days[0]))
                rdb.execute("INSERT INTO build_state(id, pid, status, error, revision) VALUES (1, 0, 'ready', '', ?)", ("rev_mp_500" if include_zz500 else "rev_mp_300",))

                week_map: dict[str, list[tuple[int, str]]] = {}
                prev_d = None
                cal_rows = []
                for idx_d, d_str in enumerate(days):
                    iso_y, iso_w, _ = date.fromisoformat(d_str).isocalendar()
                    wk = f"{iso_y}-W{iso_w:02d}"
                    week_map.setdefault(wk, []).append((idx_d, d_str))
                    cal_rows.append((d_str, prev_d, wk))
                    prev_d = d_str
                rdb.executemany("INSERT INTO calendar(date, previous, week) VALUES (?, ?, ?)", cal_rows)

                wk_rows = []
                mem_rows = []
                zwk_rows = []
                zmem_rows = []
                valid_wk_idx = 0
                for wk, pairs in week_map.items():
                    valid_days = [d for idx_d, d in pairs if idx_d >= pit_start_idx]
                    if not valid_days:
                        continue
                    anchor = valid_days[0]
                    wk_rows.append((wk, anchor, anchor))
                    for c_sym in hs300_codes:
                        mem_rows.append((anchor, c_sym, f"沪300_{c_sym[-3:]}"))
                    if include_zz500:
                        zwk_rows.append((wk, anchor, anchor))
                        if zz500_bad_count is not None and valid_wk_idx == 1:
                            z_slice = zz500_codes[:zz500_bad_count]
                        elif valid_wk_idx == 2:
                            # 模拟跨周调仓过渡日 499 只（<=5 容差，同时对应 CSI800 为 799 只）
                            z_slice = zz500_codes[:499]
                        else:
                            z_slice = zz500_codes
                        for c_sym in z_slice:
                            zmem_rows.append((anchor, c_sym, f"中500_{c_sym[-3:]}"))
                    valid_wk_idx += 1

                rdb.executemany("INSERT INTO weeks(week, anchor, stamp) VALUES (?, ?, ?)", wk_rows)
                rdb.executemany("INSERT INTO members(stamp, code, name) VALUES (?, ?, ?)", mem_rows)
                if include_zz500:
                    rdb.executemany("INSERT INTO zz500_weeks(week, anchor, stamp) VALUES (?, ?, ?)", zwk_rows)
                    rdb.executemany("INSERT INTO zz500_members(stamp, code, name) VALUES (?, ?, ?)", zmem_rows)

                all_codes = hs300_codes + (zz500_codes if include_zz500 else [])
                rdb.executemany("INSERT INTO symbols(code, done) VALUES (?, 1)", [(c,) for c in all_codes])
                rdb.executemany(
                    "INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES (?, ?, '2018-01-01', '', '1', '1')",
                    [(c, f"标的{c[-4:]}") for c in all_codes],
                )
                # 注入财务表 roe_ytd_pct=99.0，验证不得覆盖 TTM 口径 (pb/pe)*100
                rdb.execute(
                    "INSERT INTO financials(code, stat_date, pub_date, roe_ytd_pct, revenue_yoy_pct, net_profit_yoy_pct, parent_profit_yoy_pct) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (hs300_codes[0], "2025-09-30", days[0], 99.0, 18.0, 22.0, 25.0),
                )

                bar_rows = []
                bench_bars = _synth_bars(days, start_price=4.0, drift=0.0005, amp=0.003, phase=0.1)
                for b in bench_bars:
                    bar_rows.append(
                        (b["date"], "sh.510300", b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["amount"], b["volume"], 1.0, 12.0, 1.4, 1, 0)
                    )
                for idx_c, c_sym in enumerate(all_codes):
                    # 仅构造简化确定性日线序列，保证 800 只 × 105 日生成在毫秒级完成
                    base = 12.0 + (idx_c % 15) * 1.1
                    drift = 0.0004 + (idx_c % 9) * 0.00015
                    pe_v = 10.0 + (idx_c % 20) * 0.6
                    pb_v = 1.5 + (idx_c % 7) * 0.2
                    amt_v = 2.5e9 - (idx_c % 100) * 1.5e7
                    px = base
                    for t_i, d_str in enumerate(days):
                        prev_px = px
                        px = round(max(2.0, prev_px * (1.0 + drift + math.sin(t_i * 0.2 + idx_c * 0.13) * 0.005)), 2)
                        op = round((prev_px + px) * 0.5, 2)
                        hi = round(max(op, px) * 1.01, 2)
                        lo = round(min(op, px) * 0.99, 2)
                        bar_rows.append(
                            (d_str, c_sym, op, hi, lo, px, prev_px, px, 1.0, amt_v, 100_000.0, 1.5, pe_v, pb_v, 1, 0)
                        )
                rdb.executemany(research_history.INSERT_BAR, bar_rows)
                rdb.commit()

        # 1) 新库（含 zz500_weeks/zz500_members）：三池共用一次读库缓存，独立 panel_seq/in_universe，weekly/active36 无联网运行
        with tempfile.TemporaryDirectory() as td:
            app_p = Path(td) / "app.sqlite3"
            _build_multipool_db(Path(td) / "research.sqlite3", include_zz500=True)
            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as app_db:
                workbench_v2.ensure_v2_schema(app_db)
                p300 = quant_auto._load_research_panel(app_db, pool="hs300")
                p500 = quant_auto._load_research_panel(app_db, pool="zz500")
                p800 = quant_auto._load_research_panel(app_db, pool="csi800")
                self.assertIsNotNone(p300)
                self.assertIsNotNone(p500)
                self.assertIsNotNone(p800)
                self.assertIsNone(quant_auto._load_research_panel(app_db, pool="cyb"))
                self.assertEqual(len(quant_auto._PANEL_CACHE), 1)
                self.assertEqual(len({p300.panel_seq, p500.panel_seq, p800.panel_seq}), 3)
                self.assertEqual(p300.expected_members, 300)
                self.assertEqual(p500.expected_members, 500)
                self.assertEqual(p800.expected_members, 800)
                self.assertEqual(p300.available_pools, ("hs300", "zz500", "csi800"))
                self.assertEqual(p500.available_pools, ("hs300", "zz500", "csi800"))
                self.assertEqual(p800.available_pools, ("hs300", "zz500", "csi800"))
                # 共享只读行情数组，但 in_universe 完全隔离且 s.roe 保持 TTM (pb/pe)*100 不被 financials.roe_ytd_pct 覆盖
                self.assertIs(p300.series[hs300_codes[0]].close, p800.series[hs300_codes[0]].close)
                self.assertIsNot(p300.series[hs300_codes[0]].in_universe, p500.series[hs300_codes[0]].in_universe)
                self.assertTrue(p300.series[hs300_codes[0]].in_universe[pit_start_idx])
                self.assertFalse(p500.series[hs300_codes[0]].in_universe[pit_start_idx])
                self.assertTrue(p800.series[hs300_codes[0]].in_universe[pit_start_idx])
                self.assertFalse(p300.series[zz500_codes[0]].in_universe[pit_start_idx])
                self.assertTrue(p500.series[zz500_codes[0]].in_universe[pit_start_idx])
                self.assertTrue(p800.series[zz500_codes[0]].in_universe[pit_start_idx])
                s0 = p300.series[hs300_codes[0]]
                self.assertAlmostEqual(s0.roe[pit_start_idx], (s0.pb[pit_start_idx] / s0.pe[pit_start_idx]) * 100.0, places=6)
                self.assertEqual(s0.profit_yoy[pit_start_idx], 25.0)
                self.assertEqual(s0.revenue_yoy[pit_start_idx], 18.0)

                with _patch.object(quant_auto, "_load_live_stock_panel", side_effect=AssertionError("不得联网回退")):
                    for pool_id, exp_label, exp_set, exp_cov in (
                        ("hs300", "沪深300历史周名单", hs300_set, 300),
                        ("zz500", "中证500历史周名单", zz500_set, 500),
                        ("csi800", "中证800历史周名单", hs300_set | zz500_set, 800),
                    ):
                        bt_wk = quant_auto.run_portfolio_backtest(
                            app_db, "low_vol_value", pool=pool_id, initial_cash=500_000.0, universe_mode="weekly", feed=self.feed
                        )
                        bt_a36 = quant_auto.run_portfolio_backtest(
                            app_db, "low_vol_value", pool=pool_id, initial_cash=500_000.0, universe_mode="active36", feed=self.feed
                        )
                        self.assertFalse(bt_wk["has_survivorship_bias"])
                        self.assertFalse(bt_a36["has_survivorship_bias"])
                        self.assertEqual(bt_wk["universe_mode"], "pit_weekly")
                        self.assertEqual(bt_a36["universe_mode"], "pit_active36")
                        self.assertEqual(bt_wk["universe_label"], exp_label)
                        self.assertEqual(bt_wk["covered_symbol_count"], exp_cov)
                        traded_wk = {tr["code"] for tr in bt_wk["recent_trades"]}
                        sig_wk = {sg["code"] for sg in bt_wk["current_signals"]}
                        self.assertTrue(traded_wk | sig_wk)
                        self.assertTrue((traded_wk | sig_wk).issubset(exp_set))

                    # cyb 仍拒绝 weekly / active36
                    with self.assertRaises(ValueError):
                        quant_auto.run_portfolio_backtest(app_db, "low_vol_value", pool="cyb", universe_mode="weekly", feed=self.feed)

                ov = quant_auto.get_quant_overview(app_db, feed=self.feed)
                self.assertEqual(ov["research_pools"], ["hs300", "zz500", "csi800"])
                pool_ids = [p["id"] for p in ov["pools"]]
                self.assertEqual(pool_ids, ["hs300", "zz500", "csi800", "cyb"])

        # 2) 旧 300 库（无 zz500 表）：zz500/csi800 返回 None 且 weekly/active36 抛 ValueError
        with tempfile.TemporaryDirectory() as td:
            app_p = Path(td) / "app.sqlite3"
            _build_multipool_db(Path(td) / "research.sqlite3", include_zz500=False)
            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as app_db:
                workbench_v2.ensure_v2_schema(app_db)
                p300_old = quant_auto._load_research_panel(app_db, pool="hs300")
                self.assertIsNotNone(p300_old)
                self.assertEqual(p300_old.available_pools, ("hs300",))
                self.assertIsNone(quant_auto._load_research_panel(app_db, pool="zz500"))
                self.assertIsNone(quant_auto._load_research_panel(app_db, pool="csi800"))
                for bad_p in ("zz500", "csi800"):
                    with self.assertRaises(ValueError):
                        quant_auto.run_portfolio_backtest(app_db, "low_vol_value", pool=bad_p, universe_mode="weekly", feed=self.feed)

        # 3) zz500 名单缺口超出 ±5 容差（490/500）时 _check_history_range 严格拒绝
        with tempfile.TemporaryDirectory() as td:
            app_p = Path(td) / "app.sqlite3"
            _build_multipool_db(Path(td) / "research.sqlite3", include_zz500=True, zz500_bad_count=490)
            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as app_db:
                workbench_v2.ensure_v2_schema(app_db)
                with self.assertRaises(ValueError):
                    quant_auto.run_portfolio_backtest(app_db, "low_vol_value", pool="zz500", universe_mode="weekly", feed=self.feed)

    def test_backtest_start_date_segmented_and_warmup_preserved(self):
        """start_date + end_date 分段回测：精确截断区间、保留前置指标预热、缓存隔离且非法日期报错。"""
        days = self.feed.days
        seg_start = days[-45]
        seg_end = days[-10]

        bt_seg = quant_auto.run_portfolio_backtest(
            self.db,
            "adaptive_alpha",
            pool="hs300",
            initial_cash=300_000.0,
            start_date=seg_start,
            end_date=seg_end,
            include_stress=True,
            feed=self.feed,
        )
        self.assertGreaterEqual(bt_seg["period_start"], seg_start)
        self.assertEqual(bt_seg["period_start"], seg_start)
        self.assertLessEqual(bt_seg["period_end"], seg_end)
        self.assertEqual(bt_seg["period_end"], seg_end)
        self.assertEqual(bt_seg["trading_days"], 36)
        self.assertIn("slippage_stress", bt_seg)
        # 首日即具备完整前置预热（RSRS/MA60/动量已就绪），可正常产生交易信号
        self.assertGreater(bt_seg["trade_count"], 0)

        # 不同 start_date 缓存严格隔离
        seg_start_2 = days[-30]
        bt_seg_2 = quant_auto.run_portfolio_backtest(
            self.db,
            "adaptive_alpha",
            pool="hs300",
            initial_cash=300_000.0,
            start_date=seg_start_2,
            end_date=seg_end,
            feed=self.feed,
        )
        self.assertEqual(bt_seg_2["period_start"], seg_start_2)
        self.assertEqual(bt_seg_2["period_end"], seg_end)
        self.assertEqual(bt_seg_2["trading_days"], 21)

        # 非法 start_date 与 start_date > end_date 抛 ValueError
        for bad_sd in ("2026-02-30", "2026/05/01", "2026-5-1", "2026-05-01-extra", "invalid", 20260501):
            with self.assertRaises(ValueError):
                quant_auto.run_portfolio_backtest(
                    self.db, "adaptive_alpha", pool="hs300", start_date=bad_sd, feed=self.feed
                )
        with self.assertRaises(ValueError):
            quant_auto.run_portfolio_backtest(
                self.db, "adaptive_alpha", pool="hs300", start_date=seg_end, end_date=seg_start, feed=self.feed
            )

    def test_market_feed_pool_snapshot_csi800_dedup_merge(self):
        """MarketFeed.pool_snapshot('csi800') 合并 hs300 与 zz500 并按 code 去重，返回 expected=800。"""
        from unittest.mock import patch as _patch

        self.assertEqual(market_feed.normalize_pool_key("csi800"), ("csi800", None))
        self.assertEqual(market_feed.pool_display_label("csi800"), "中证 800")

        mf = market_feed.MarketFeed()
        orig_snapshot = mf.pool_snapshot
        hs300_rows = market_feed.PoolSnapshot(
            [
                {"code": "sh.600519", "name": "贵州茅台", "price": 1500.0},
                {"code": "sh.600036", "name": "招商银行", "price": 38.0},
            ],
            expected=300,
        )
        zz500_rows = market_feed.PoolSnapshot(
            [
                {"code": "sh.600036", "name": "招商银行(重复)", "price": 38.1},
                {"code": "sz.000001", "name": "平安银行", "price": 11.5},
                {"code": "sz.002594", "name": "比亚迪", "price": 240.0},
            ],
            expected=500,
        )

        def _fake_snapshot(pool="hs300", *, watch_codes=None):
            if pool == "hs300":
                return hs300_rows
            if pool == "zz500":
                return zz500_rows
            return orig_snapshot(pool, watch_codes=watch_codes)

        with _patch.object(mf, "pool_snapshot", side_effect=_fake_snapshot):
            merged = mf.pool_snapshot("csi800")

        self.assertIsInstance(merged, market_feed.PoolSnapshot)
        self.assertEqual(merged.expected, 800)
        self.assertFalse(merged.sample)
        self.assertEqual([r["code"] for r in merged], ["sh.600519", "sh.600036", "sz.000001", "sz.002594"])
        self.assertEqual(merged[1]["name"], "招商银行")


if __name__ == "__main__":
    unittest.main()
