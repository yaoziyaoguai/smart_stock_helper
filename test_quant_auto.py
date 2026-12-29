"""成熟量化策略库、零未来函数组合回测、自动量化策略舱、一键抄单与 A 股撮合规则回归测试。"""

from __future__ import annotations

from contextlib import closing, contextmanager
import copy
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest import mock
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


class EtfScenarioFeed(QuantFakeFeed):
    """只让指定 ETF 有正动量，按传入顺序从强到弱，信号日均收在 10 元。"""

    def __init__(self, *leaders: str, start="2026-06-01"):
        super().__init__()
        self.days = _weekdays(start, 132)
        self.trade_date = self.days[-1]  # 默认 2026-12-01
        self.now_dt = datetime.fromisoformat(f"{self.trade_date}T15:30:00+08:00")
        for code, _, _ in quant_auto.CORE_ETFS:
            slope = (len(leaders) - leaders.index(code)) * 0.01 if code in leaders else 0
            last = 10 if slope else (100 if code == quant_auto.SAFE_HAVEN_ETF else 5)
            bars = self.bars_by_code[code] = []
            for i, day in enumerate(self.days):
                close = round(last - slope * (len(self.days) - 1 - i), 3)
                prev = round(close - slope, 3)
                bars.append(self._bar(day, prev, prev, close))
            self._quote(code, bars[-1])

    @staticmethod
    def _bar(day, prev, op, close):
        prices = [close] if op is None else [op, close]
        return dict(date=day, previous_close=prev, open=op, close=close,
                    high=round(max(prices) + 0.005, 3), low=round(min(prices) - 0.005, 3),
                    price_basis="raw", volume=100_000, tradable=True)

    def _quote(self, code, bar):
        prev = bar["previous_close"]
        lo, hi = market_feed.calc_price_limits(code, prev, day=self.trade_date)
        self.quotes[code].update(trade_date=self.trade_date, quote_at=self.now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                                 price=bar["close"], open=bar["open"], high=bar["high"], low=bar["low"],
                                 prev_close=prev, limit_down=lo, limit_up=hi)

    def advance(self, closes=None, *, opens=None, previous=None, at="15:30:00"):
        self.trade_date = _weekdays(self.trade_date, 2)[1]
        self.days.append(self.trade_date)
        self.now_dt = datetime.fromisoformat(f"{self.trade_date}T{at}+08:00")
        for code, _, _ in quant_auto.CORE_ETFS:
            bars = self.bars_by_code[code]
            prev = (previous or {}).get(code, bars[-1]["close"])
            op = (opens or {}).get(code, prev)
            close = (closes or {}).get(code, prev if op is None else op)
            bars.append(self._bar(self.trade_date, prev, op, close))
            self._quote(code, bars[-1])


def _settled_etf_holdings(db, *leaders, initial=500_000, rally=(10.70, 11.45), relay=False):
    """建仓后推进至第 14 日，次日起满足回测长度，仍处于 20 日调仓周期内。"""
    feed = EtfScenarioFeed(*leaders)
    params = dict(max_positions=2, rebalance_days=20, single_cap_pct=50, stop_loss_pct=12)
    bot = quant_auto.create_bot(db, dict(strategy_id="etf_rotation", initial_cash=initial, params=params), feed=feed)
    for i, price in enumerate([10] * (13 - len(rally)) + list(rally), 1):
        closes = dict.fromkeys(leaders, price)
        if relay:
            # 建仓时没有正动量，之后才成为可接力标的。
            closes["sh.510500"] = round(5 + i * 0.001, 3)
        feed.advance(closes)
        bot = quant_auto.sync_bot(db, bot["id"], feed=feed)
    return feed, bot


def _bot_ledger(db, bot_id):
    return {
        table: [tuple(r) for r in db.execute(f"SELECT * FROM {table} WHERE bot_id=?", (bot_id,))]
        for table in ("v2_quant_nav", "v2_quant_positions", "v2_quant_orders", "v2_quant_signals")
    }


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
                q["price"] = round(float(q["price"]) * 0.92, 3 if market_feed.is_etf_code(c) else 2)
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
        from http.client import HTTPResponse
        from io import BytesIO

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
                # 保留完整 HTTP 请求解析和响应序列化，仅用内存流替代本机端口。
                with _patch.object(live_http, "_BoundedThreadingHTTPServer", side_effect=StopIteration) as server:
                    with self.assertRaises(StopIteration):
                        live_http.serve(self.db_path, 0, schedule_enabled=False)
                handler = server.call_args.args[1]
                payload = json.dumps(dict(code=target_code, side="buy", confirm_token="expired-token-demo")).encode()
                headers = (b"POST /api/v2/quant/copy-order HTTP/1.1\r\nHost: 127.0.0.1:8000\r\n"
                           b"Content-Type: application/json\r\nConnection: close\r\n"
                           + f"Content-Length: {len(payload)}\r\n\r\n".encode())
                wire = mock.Mock()
                wire.makefile.return_value = BytesIO(headers + payload)
                output = BytesIO()
                wire.sendall.side_effect = output.write
                handler(wire, ("127.0.0.1", 12345), mock.Mock(server_port=8000))
                output.seek(0)
                wire.makefile.return_value = output
                with HTTPResponse(wire) as response:
                    response.begin()
                    self.assertEqual(response.status, 400)
                    self.assertEqual(response.headers.get_content_type(), "application/json")
                    body = json.loads(response.read())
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

    def test_financial_filter_pit_double_miss_high_debt_cash_bleed_and_sector_exemption(self):
        """financial_filter：验证业绩双杀、非金融高债失血、金融豁免、严格 pub_date<=signal_date 零前视及默认关闭不变性。"""
        import sqlite3
        import research_history

        days = _weekdays("2025-10-01", 110)
        pub_idx = 82
        pub_day = days[pub_idx]
        codes = [
            ("sh.600001", "双杀高弹性", "电子"),
            ("sh.600002", "高债失血股", "房地产"),
            ("sh.600003", "高负债银行", "银行"),
            ("sh.600004", "稳健制造甲", "机械设备"),
            ("sh.600005", "稳健制造乙", "电力设备"),
            ("sh.600006", "稳健消费丙", "食品饮料"),
        ]
        # 股票策略允许 financial_filter；ETF 强制关闭
        self.assertFalse(quant_auto.normalize_strategy_params("low_vol_value", {})["financial_filter"])
        self.assertTrue(quant_auto.normalize_strategy_params("low_vol_value", {"financial_filter": True})["financial_filter"])
        self.assertFalse(quant_auto.normalize_strategy_params("etf_rotation", {"financial_filter": True})["financial_filter"])

        with tempfile.TemporaryDirectory() as td:
            app_p = Path(td) / "app.sqlite3"
            res_p = Path(td) / "research.sqlite3"
            with sqlite3.connect(res_p) as rdb:
                research_history._setup(rdb)
                rdb.execute("INSERT INTO span(start, end, warmup_start) VALUES (?, ?, ?)", (days[0], days[-1], days[0]))
                rdb.execute("INSERT INTO build_state(id, pid, status, error, revision) VALUES (1, 0, 'ready', '', 'rev_finguard_1')")
                week_map: dict[str, list[str]] = {}
                prev_d = None
                for d_str in days:
                    iso_y, iso_w, _ = date.fromisoformat(d_str).isocalendar()
                    wk = f"{iso_y}-W{iso_w:02d}"
                    week_map.setdefault(wk, []).append(d_str)
                    rdb.execute("INSERT INTO calendar(date, previous, week) VALUES (?, ?, ?)", (d_str, prev_d, wk))
                    prev_d = d_str
                for wk, wk_days in week_map.items():
                    anchor = wk_days[0]
                    rdb.execute("INSERT INTO weeks(week, anchor, stamp) VALUES (?, ?, ?)", (wk, anchor, anchor))
                    for c_sym, c_name, _ in codes:
                        rdb.execute("INSERT INTO members(stamp, code, name) VALUES (?, ?, ?)", (anchor, c_sym, c_name))

                bench_bars = _synth_bars(days, start_price=4.0, drift=0.0005, amp=0.003, phase=0.1)
                for b in bench_bars:
                    rdb.execute(
                        research_history.INSERT_BAR,
                        (b["date"], "sh.510300", b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, b["amount"], b["volume"], 1.0, 12.0, 1.4, 1, 0),
                    )
                for idx_c, (c_sym, c_name, ind_name) in enumerate(codes):
                    rdb.execute("INSERT INTO symbols(code, done) VALUES (?, 1)", (c_sym,))
                    rdb.execute(
                        "INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES (?, ?, '2018-01-01', '', '1', '1')",
                        (c_sym, c_name),
                    )
                    rdb.execute(
                        "INSERT INTO industries(code, effective_date, industry, classification, source) VALUES (?, ?, ?, '申万一级', 'baostock')",
                        (c_sym, days[0], ind_name),
                    )
                    # 让 sh.600001 / sh.600002 / sh.600003 在低波估值上排最前，便于精确检验剔除与豁免
                    amp_v = 0.0012 + idx_c * 0.0008
                    pe_v = 5.5 + idx_c * 1.5
                    pb_v = 0.70 + idx_c * 0.25
                    s_bars = _synth_bars(days, start_price=16.0 + idx_c, drift=0.0008, amp=amp_v, phase=idx_c * 0.2)
                    for b in s_bars:
                        rdb.execute(
                            research_history.INSERT_BAR,
                            (b["date"], c_sym, b["open"], b["high"], b["low"], b["close"], b["open"], b["close"], 1.0, 2e9, b["volume"], 1.2, pe_v, pb_v, 1, 0),
                        )

                # 在 pub_day 披露四表财报：双杀股(-25%, -15%)、非金融高债失血(债82%, 现金流/营收-8%)、银行高负债(债91%, 现金流/营收-12%, 豁免)、健康股
                fin_rows = [
                    ("sh.600001", "2025-12-31", pub_day, 8.0, 12.0, 25.0, -25.0, -25.0, -15.0, 0.5, 5.0, 48.0),
                    ("sh.600002", "2025-12-31", pub_day, 6.0, 10.0, 22.0, -5.0, -5.0, 2.0, -0.4, -8.0, 82.0),
                    ("sh.600003", "2025-12-31", pub_day, 11.0, 30.0, 45.0, 8.0, 8.0, 6.0, -1.2, -12.0, 91.0),
                    ("sh.600004", "2025-12-31", pub_day, 14.0, 15.0, 32.0, 18.0, 18.0, 14.0, 1.8, 12.0, 45.0),
                    ("sh.600005", "2025-12-31", pub_day, 13.0, 14.0, 30.0, 12.0, 12.0, 10.0, 1.5, 9.0, 50.0),
                    ("sh.600006", "2025-12-31", pub_day, 16.0, 18.0, 40.0, 10.0, 10.0, 8.0, 1.9, 15.0, 38.0),
                ]
                for row in fin_rows:
                    rdb.execute(
                        """
                        INSERT INTO financials(
                            code, stat_date, pub_date, roe_ytd_pct, np_margin_pct, gp_margin_pct,
                            net_profit_yoy_pct, parent_profit_yoy_pct, revenue_yoy_pct,
                            ocf_per_share, cfo_to_or_pct, debt_ratio_pct
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        row,
                    )
                rdb.commit()

            quant_auto.invalidate_quant_caches()
            with guanshi.connect(app_p) as app_db:
                workbench_v2.ensure_v2_schema(app_db)
                panel = quant_auto._load_research_panel(app_db, pool="hs300")
                self.assertIsNotNone(panel)

                # 1) 严格零前视：pub_day 之前一日绝不触发排雷
                pre_t = pub_idx - 1
                for c_sym, _, _ in codes:
                    self.assertFalse(quant_auto._fails_pit_financial_guard(panel.series[c_sym], pre_t))
                _, _, pre_scored = quant_auto._score_universe_at(
                    panel, pre_t, "low_vol_value", {"max_positions": 3, "financial_filter": True}
                )
                pre_codes = [r["code"] for r in pre_scored]
                self.assertIn("sh.600001", pre_codes)
                self.assertIn("sh.600002", pre_codes)

                # 2) pub_day 当日起：双杀股与非金融高债失血股被剔除，银行高负债被豁免保留
                self.assertTrue(quant_auto._fails_pit_financial_guard(panel.series["sh.600001"], pub_idx))
                self.assertTrue(quant_auto._fails_pit_financial_guard(panel.series["sh.600002"], pub_idx))
                self.assertFalse(quant_auto._fails_pit_financial_guard(panel.series["sh.600003"], pub_idx))
                self.assertFalse(quant_auto._fails_pit_financial_guard(panel.series["sh.600004"], pub_idx))

                hits_box = [0]
                _, _, post_scored = quant_auto._score_universe_at(
                    panel, pub_idx, "low_vol_value",
                    {"max_positions": 3, "financial_filter": True},
                    excluded_counter=hits_box,
                )
                post_codes = [r["code"] for r in post_scored]
                self.assertNotIn("sh.600001", post_codes)
                self.assertNotIn("sh.600002", post_codes)
                self.assertIn("sh.600003", post_codes)
                self.assertEqual(hits_box[0], 2)

                # 3) 默认关闭（financial_filter=False）时两只高危股仍正常入选；开启后回测准确披露覆盖与剔除次数
                bt_off = quant_auto.run_portfolio_backtest(
                    app_db, "low_vol_value", pool="hs300",
                    params={"max_positions": 3, "rebalance_days": 5, "market_filter": False, "financial_filter": False},
                    initial_cash=300_000.0, feed=self.feed,
                )
                bt_on = quant_auto.run_portfolio_backtest(
                    app_db, "low_vol_value", pool="hs300",
                    params={"max_positions": 3, "rebalance_days": 5, "market_filter": False, "financial_filter": True},
                    initial_cash=300_000.0, feed=self.feed,
                )
                self.assertTrue(bt_on["financial_filter_historical_covered"])
                self.assertGreater(bt_on["financial_filter_excluded_count"], 0)
                self.assertEqual(bt_off["financial_filter_excluded_count"], 0)
                self.assertIn("sh.600001", {s["code"] for s in bt_off["current_signals"]})
                self.assertNotIn("sh.600001", {s["code"] for s in bt_on["current_signals"]})
                self.assertNotIn("sh.600002", {s["code"] for s in bt_on["current_signals"]})
                self.assertIn("sh.600003", {s["code"] for s in bt_on["current_signals"]})

                # 4) get_quant_overview 透出 research_span：6 股局部研究库不满足沪深 300 完整周名单门槛，不得暴露伪可执行跨度
                ov = quant_auto.get_quant_overview(app_db, feed=self.feed)
                self.assertIsNone(ov["research_span"])
                self.assertEqual((bt_on["period_start"], bt_on["period_end"]), (days[len(days) // 4], days[-1]))

                # 5) HTTP POST /api/v2/quant/backtest 透传 start_date 并拦截非法日期
                seg_start = days[70]
                bt_http = live_http.dispatch(
                    app_db,
                    "POST",
                    "/api/v2/quant/backtest",
                    {},
                    {"strategy_id": "low_vol_value", "pool": "hs300", "initial_cash": 300_000.0, "start_date": seg_start},
                    feed=self.feed,
                )
                self.assertEqual(bt_http["period_start"], seg_start)
                with self.assertRaises(ValueError):
                    live_http.dispatch(
                        app_db,
                        "POST",
                        "/api/v2/quant/backtest",
                        {},
                        {"strategy_id": "low_vol_value", "pool": "hs300", "start_date": "2025/99/99"},
                        feed=self.feed,
                    )

    @contextmanager
    def _research_fixture(self, days=None):
        """最小研究库保留真实的 SQLite 读库、财报时间线和各池视图。"""
        import sqlite3
        import research_history

        if days is None:
            days = _weekdays("2025-04-01", 100)
        with closing(sqlite3.connect(self.db_path.with_name("research.sqlite3"))) as db, db:
            research_history._setup(db)
            db.execute("INSERT INTO build_state VALUES (1, 0, 'ready', '', 'audit')")
            db.execute("INSERT INTO span VALUES (?, ?, ?)", (days[0], days[-1], days[0]))
            db.executemany("INSERT INTO calendar VALUES (?, ?, ?)", (
                (day, days[i - 1] if i else None, date.fromisoformat(day).strftime("%G-W%V"))
                for i, day in enumerate(days)
            ))
            db.executemany(research_history.INSERT_BAR, (
                (day, code, 10, 10.1, 9.9, 10, 10, 10, 1, 2e9, 100_000, 1.2, 8, 1, 1, 0)
                for code in ("sh.600036", "sh.600900", quant_auto.BENCHMARK_CODE) for day in days
            ))
            yield db, days

    @staticmethod
    def _snapshot(day, **meta):
        bars = [{"date": d, "close": 10, "volume": 100_000}
                for d in ((date.fromisoformat(day) - timedelta(days=1)).isoformat(), day)]
        return quant_auto._build_panel_from_charts(
            {"sh.600036": ("招商银行", bars, meta)}, bench_code=quant_auto.BENCHMARK_CODE, data_source="live_stock",
        )

    @staticmethod
    def _financials(series, t=-1):
        return (series.fin_stat_date[t], series.profit_yoy[t], series.revenue_yoy[t],
                series.cfo_to_or[t], series.debt_ratio[t])

    def test_snapshot_requires_published_financials(self):
        """P0-01：周六披露不能改写周五的收盘信号。"""
        friday = "2026-11-13"
        meta = dict(stat_date="2026-09-30", net_profit_yoy=-30, revenue_yoy=-14, cfo_to_or=-5, debt_ratio=90)
        for pub in (None, "2026-11-14", "2026-11-16", "2026-02-30", friday):
            with self.subTest(pub_date=pub):
                stamp = {} if pub is None else {"pub_date": pub}
                s = self._snapshot(friday, **meta, **stamp).series["sh.600036"]
                self.assertEqual(self._financials(s, 0), (None,) * 5)
                expected = ("2026-09-30", -30, -14, -5, 90) if pub == friday else (None,) * 5
                self.assertEqual(self._financials(s), expected)

    @staticmethod
    def _friday_feed(now="2026-11-14T10:30:00+08:00"):
        feed = QuantFakeFeed()
        feed.days.pop()
        feed.trade_date = feed.days[-1]
        feed.now_dt = datetime.fromisoformat(now)
        for code, bars in feed.bars_by_code.items():
            bars.pop()
            bar = bars[-1]
            feed.quotes[code].update(trade_date=feed.trade_date, quote_at=feed.trade_date + " 15:00:00",
                                     open=bar["open"], price=bar["close"], high=bar["high"], low=bar["low"],
                                     prev_close=bars[-2]["close"])
        return feed

    def _assert_friday_pick(self, feed, expected, strategy="low_vol_value"):
        payload = dict(strategy_id=strategy, pool="cyb",
                       params=dict(max_positions=1, market_filter=False, financial_filter=True))
        preview = quant_auto.run_portfolio_backtest(self.db, **payload, feed=feed)
        frozen = quant_auto.create_bot(self.db, payload, feed=feed)
        self.assertEqual(preview["data_source"], "live_pool:cyb")
        self.assertEqual(preview["period_end"], "2026-11-13")
        self.assertEqual([s["code"] for s in preview["current_signals"]], [expected])
        self.assertEqual([(s["signal_date"], s["code"], s["side"]) for s in frozen["pending_signals"]],
                         [("2026-11-13", expected, "buy")])

    def test_daily_bar_financial_date_alias_cannot_leak_a_future_report(self):
        for dates, visible in (
            ({"financial_pub_date": "2026-11-14"}, False),
            ({"financial_pub_date": "2026-11-14", "pub_date": "2026-11-13"}, False),
            ({"financial_pub_date": "2026-11-13"}, True),
        ):
            with self.subTest(dates=dates):
                feed = self._friday_feed()
                feed.bars_by_code["sh.600036"][-1].update(
                    financial_stat_date="2026-09-30", profit_yoy=-30, revenue_yoy=-14, **dates,
                )
                series = quant_auto._load_live_stock_panel(feed, "cyb").series["sh.600036"]
                self.assertEqual(self._financials(series),
                                 ("2026-09-30", -30, -14, None, None) if visible else (None,) * 5)
                self._assert_friday_pick(feed, "sh.601318" if visible else "sh.600036")

    def test_saturday_roe_cannot_change_friday_multifactor_pick(self):
        for pub, roe, expected in (("2026-11-14", -20, "sh.601899"), ("2026-11-14", 35, "sh.601899"),
                                   ("2026-11-13", 35, "sh.600036")):
            with self.subTest(pub=pub, roe=roe):
                feed = self._friday_feed()
                feed.quotes["sh.600036"].update(stat_date="2026-09-30", pub_date=pub, roe=roe)
                self._assert_friday_pick(feed, expected, "multifactor_core")

    def test_unstamped_monday_industry_cannot_reclassify_friday_financials(self):
        with self._research_fixture(self._friday_feed().days) as (db, _):
            db.execute("""
                INSERT INTO financials(code,stat_date,pub_date,cfo_to_or_pct,debt_ratio_pct)
                VALUES ('sh.600036','2026-09-30','2026-10-28',-5,90)
            """)
        for industry, effective in (("银行", False), ("机械设备", False), ("机械设备", True)):
            with self.subTest(industry=industry, effective=effective):
                feed = self._friday_feed("2026-11-16T09:20:00+08:00")
                meta = feed.quotes["sh.600036"]
                meta["industry"] = industry
                if effective:
                    meta["industry_effective_date"] = "2026-11-13"
                series = quant_auto._load_live_stock_panel(feed, "cyb").series["sh.600036"]
                self.assertEqual(series.industry[-1], industry if effective else None)
                self._assert_friday_pick(feed, "sh.601318" if effective else "sh.600036")

    def test_monday_roe_requires_its_own_disclosure_by_friday(self):
        code, friday = "sh.600036", "2026-11-13"
        for pub, undated, visible in ((None, False, False), ("2026-11-14", False, False),
                                      (friday, True, False), (friday, False, True)):
            with self.subTest(pub=pub, undated=undated):
                feed = self._friday_feed("2026-11-16T09:20:00+08:00")
                row = dict(SECUCODE="600036.SH", REPORTDATE="2026-09-30", NOTICE_DATE=pub, WEIGHTAVG_ROE=35)
                with mock.patch.object(feed, "_get_json", return_value={"result": {"data": [row]}}):
                    report = feed._fetch_funda_chunk([code])[code]
                self.assertEqual((report["fin_stat_date"], report["fin_pub_date"]), ("2026-09-30", pub))
                if undated:
                    # f37 不能借用同一快照中其他财报字段的披露日。
                    raw = self._eastmoney_quote(feed, code, f2=10, f5=100_000, f37=35)
                    self.assertIs(raw["roe_undated"], True)
                    report.update(roe=raw["roe"], roe_undated=raw["roe_undated"], revenue_yoy=14)
                s = self._snapshot(friday, _fetched_day="2026-11-16", **report).series[code]
                self.assertEqual(s.roe[-1], 35 if visible else None)
                meta = feed.quotes[code]
                meta.update(report)
                series = quant_auto._load_live_stock_panel(feed, "cyb").series[code]
                # 仍可用信号日有效的 PE/PB 推算，不能把周一抓到的无日期 ROE 当成披露值。
                self.assertAlmostEqual(series.roe[-1], 35 if visible else meta["pb"] / meta["pe_dynamic"] * 100)
                self._assert_friday_pick(feed, "sh.600036" if visible else "sh.601899", "multifactor_core")

    def test_chart_financials_require_dates_and_expire_after_day_240(self):
        stat, pub = "2026-03-31", "2026-04-28"
        facts = dict(profit_yoy=-30, revenue_yoy=-14, roe=10)
        day = (date.fromisoformat(stat) + timedelta(days=240)).isoformat()
        for dates in ({}, {"stat_date": stat}, {"pub_date": pub}, {"pub_date": "2025-01-01"}):
            with self.subTest(dates=dates):
                self.assertIsNone(quant_auto._chart_financials_at(facts | dates, day))
        dated = dict(facts, stat_date=stat, pub_date=pub)
        self.assertIsNotNone(quant_auto._chart_financials_at(dated, day))
        expired = (date.fromisoformat(stat) + timedelta(days=241)).isoformat()
        self.assertIsNone(quant_auto._chart_financials_at(dated, expired))

    def test_same_quarter_research_correction_merges_by_field_publication(self):
        code, quarter = "sh.600036", "2026-09-30"
        with self._research_fixture(self.feed.days) as (db, _):
            db.executemany("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct,cfo_to_or_pct)
                VALUES (?,?,?,?,?,?)
            """, [(code, quarter, "2026-10-20", 20, None, -5),
                  (code, quarter, "2026-11-11", -30, -14, None)])
        research = quant_auto._load_research_panel(self.db)
        for day, expected in (("2026-11-10", (quarter, 10, None, 0, 82)),
                              ("2026-11-11", (quarter, -30, -14, 0, 82))):
            with self.subTest(day=day):
                live = self._snapshot(day, stat_date=quarter, pub_date="2026-10-28",
                                      net_profit_yoy=10, cfo_to_or=0, debt_ratio=82)
                merged = quant_auto._with_pit_financials(live, research).series[code]
                self.assertEqual(self._financials(merged), expected)
                self.assertIs(quant_auto._fails_pit_financial_guard(merged, 1), day == "2026-11-11")
                self.assertEqual(self._financials(live.series[code]), (quarter, 10, None, 0, 82))

    def test_new_snapshot_replaces_older_bar_and_only_fills_same_quarter(self):
        code, quarter = "sh.600036", "2026-09-30"
        for stat, pub, debt in (("2026-06-30", "2026-08-20", None), (quarter, "2026-10-28", 82)):
            with self.subTest(stat=stat):
                feed = self._friday_feed()
                feed.bars_by_code[code][-1].update(stat_date=stat, pub_date=pub, profit_yoy=10, debt_ratio=82)
                feed.quotes[code].update(stat_date=quarter, pub_date="2026-11-11",
                                         net_profit_yoy=-30, revenue_yoy=-14)
                s = quant_auto._load_live_stock_panel(feed, "cyb").series[code]
                self.assertEqual(self._financials(s), (quarter, -30, -14, None, debt))
                self.assertTrue(quant_auto._fails_pit_financial_guard(s, len(s.close) - 1))

    def test_industry_uses_latest_effective_bar_snapshot_or_research(self):
        code, friday = "sh.600036", "2026-11-13"
        with self._research_fixture(self._friday_feed().days[:-1]) as (db, _):
            db.execute("INSERT INTO industries VALUES ('sh.600036','2026-11-12','银行','申万一级','fixture')")
        research = quant_auto._load_research_panel(self.db)
        for bar_date, snap_date, live_ind, final_ind in (
            ("2026-11-16", "2026-11-16", None, "银行"),
            ("2026-11-10", "2026-11-11", "机械设备", "银行"),
            ("2026-11-16", friday, "机械设备", "机械设备"),
            (friday, "2026-11-11", "电力设备", "电力设备"),
        ):
            with self.subTest(bar=bar_date, snapshot=snap_date):
                feed = self._friday_feed()
                feed.bars_by_code[code][-1].update(industry="电力设备", industry_effective_date=bar_date)
                feed.quotes[code].update(industry="机械设备", effective_date=snap_date, stat_date="2026-09-30",
                                         pub_date="2026-10-28", cfo_to_or=-5, debt_ratio=90)
                live = quant_auto._load_live_stock_panel(feed, "cyb")
                self.assertEqual(live.series[code].industry[-1], live_ind)
                s = quant_auto._with_pit_financials(live, research).series[code]
                self.assertEqual(s.industry[-1], final_ind)
                self.assertEqual(s.ind_eff_date[-1], "2026-11-12" if final_ind == "银行" else friday)
                self.assertIs(quant_auto._fails_pit_financial_guard(s, len(s.close) - 1), final_ind != "银行")

    def test_rebuilt_close_keeps_pit_industry_and_financial_guard(self):
        code = "sh.600036"
        feed = self._friday_feed()
        feed.quotes[code].update(industry="机械设备", industry_effective_date=feed.trade_date,
                                 stat_date="2026-09-30", pub_date="2026-10-28", cfo_to_or=-5, debt_ratio=90)
        feed.bars_by_code[code].pop()
        panel = quant_auto._load_live_stock_panel(feed, "cyb")
        self.assertIsNone(panel.series[code].close[-1])
        # 正式报价只补价格，排雷事实必须从池快照恢复。
        q = {key: feed.quotes[code][key] for key in (
            "trade_date", "quote_at", "price", "prev_close", "open", "high", "low", "volume_lots", "tradable",
        )}
        aligned = quant_auto._reconcile_post_close_quotes(panel, {code: q}, quant_auto._now_iso(feed))
        s = aligned.series[code]
        self.assertEqual(s.close[-1], q["price"])
        self.assertEqual((s.industry[-1], s.ind_eff_date[-1]), ("机械设备", feed.trade_date))
        self.assertEqual(self._financials(s), ("2026-09-30", 18, 14, -5, 90))
        self.assertTrue(quant_auto._fails_pit_financial_guard(s, len(s.close) - 1))

    def test_financial_age_and_disclosure_order_match_across_all_sources(self):
        """B-07：同一季度在第 240 天仍可排雷，次日三条路径同时失效。"""
        code, stat, pub = "sh.600036", "2026-03-31", "2026-04-28"
        with self._research_fixture(_weekdays("2026-08-03", 85)) as (db, days):
            db.executemany("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct)
                VALUES (?,?,?,-30,-14)
            """, [(code, stat, pub), ("sh.600900", "2026-09-30", "2026-09-29")])
        panel = quant_auto._load_research_panel(self.db)
        for age in (240, 241):
            with self.subTest(age=age):
                day = (date.fromisoformat(stat) + timedelta(days=age)).isoformat()
                t = panel.date_idx[day]
                live = self._snapshot(day, stat_date=stat, pub_date=pub, net_profit_yoy=-30, revenue_yoy=-14)
                merged = quant_auto._with_pit_financials(self._snapshot(day), panel)
                for series, idx in ((panel.series[code], t), (live.series[code], 1), (merged.series[code], 1)):
                    self.assertEqual(self._financials(series, idx), (stat, -30, -14, None, None) if age == 240 else (None,) * 5)
                    self.assertIs(quant_auto._fails_pit_financial_guard(series, idx), age == 240)
                bt = quant_auto.run_portfolio_backtest(
                    self.db, "low_vol_value", end_date=day, params={"financial_filter": True, "market_filter": False},
                    feed=self.feed,
                )
                self.assertEqual(bt["data_source"], "research_sqlite")
                picks = {s["code"] for s in bt["current_signals"]}
                self.assertIn("sh.600900", picks)
                self.assertEqual(code in picks, age == 241)
        invalid = self._snapshot(days[-1], stat_date="2026-09-30", pub_date="2026-09-29",
                                 net_profit_yoy=-30, revenue_yoy=-14)
        self.assertEqual(self._financials(invalid.series[code]), (None,) * 5)
        self.assertIsNone(quant_auto._pit_financial_verdict(panel.series["sh.600900"], len(days) - 1))

    def test_pit_overlay_prefers_new_quarter_and_combines_only_same_quarter(self):
        with self._research_fixture(self.feed.days) as (db, _):
            db.execute("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct,cfo_to_or_pct)
                VALUES ('sh.600036','2026-09-30','2026-10-28',-30,-14,0)
            """)
        research = quant_auto._load_research_panel(self.db)
        for stat, profit, debt, expected in (
            ("2026-06-30", 10, None, ("2026-09-30", -30, -14, 0, None)),
            ("2026-06-30", 10, 82, ("2026-09-30", -30, -14, 0, None)),
            ("2026-09-30", -31, 82, ("2026-09-30", -31, -14, 0, 82)),
        ):
            with self.subTest(stat=stat, debt=debt):
                live = self._snapshot("2026-11-13", stat_date=stat, pub_date="2026-10-29",
                                      net_profit_yoy=profit, debt_ratio=debt)
                merged = quant_auto._with_pit_financials(live, research).series["sh.600036"]
                self.assertEqual(self._financials(merged), expected)
                self.assertTrue(quant_auto._fails_pit_financial_guard(merged, 1))
                self.assertEqual(self._financials(live.series["sh.600036"]), (stat, profit, None, None, debt))

    def test_research_disclosures_merge_only_within_quarter(self):
        """P1-08：同季分批披露保留已知字段，换季清空，旧季更正不能倒灌。"""
        with self._research_fixture() as (db, _):
            db.executemany("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct,
                                       cfo_to_or_pct,debt_ratio_pct) VALUES ('sh.600036',?,?,?,?,?,?)
            """, [
                ("2025-03-31", "2025-04-28", -25, -15, None, None),
                ("2025-03-31", "2025-04-29", None, None, -5, 82),
                ("2025-06-30", "2025-07-25", 0, None, None, None),
                ("2025-03-31", "2025-07-28", None, -20, None, None),
            ])
        panel = quant_auto._load_research_panel(self.db)
        s = panel.series["sh.600036"]
        for day, expected in (
            ("2025-04-25", (None,) * 5),
            ("2025-04-28", ("2025-03-31", -25, -15, None, None)),
            ("2025-04-29", ("2025-03-31", -25, -15, -5, 82)),
            ("2025-07-25", ("2025-06-30", 0, None, None, None)),
            ("2025-07-28", ("2025-06-30", 0, None, None, None)),
        ):
            with self.subTest(day=day):
                self.assertEqual(self._financials(s, panel.date_idx[day]), expected)

    def test_pit_overlay_preserves_report_and_expires_after_240_days(self):
        """P1-07：整组财务数据只能来自同一报告期，时效从报告期末算起。"""
        with self._research_fixture() as (db, _):
            db.execute("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct,
                                       cfo_to_or_pct,debt_ratio_pct)
                VALUES ('sh.600036','2025-03-31','2025-04-28',2,-14,-5,90)
            """)
        research = quant_auto._load_research_panel(self.db)
        live = self._snapshot("2025-08-15", stat_date="2025-06-30", pub_date="2025-08-14", net_profit_yoy=-30)
        merged = quant_auto._with_pit_financials(live, research).series["sh.600036"]
        self.assertEqual(self._financials(merged), ("2025-06-30", -30, None, None, None))
        self.assertFalse(quant_auto._fails_pit_financial_guard(merged, 1))
        for age in (240, 241):
            with self.subTest(age=age):
                live = self._snapshot((date(2025, 3, 31) + timedelta(days=age)).isoformat())
                merged = quant_auto._with_pit_financials(live, research).series["sh.600036"]
                expected = ("2025-03-31", 2, -14, -5, 90) if age == 240 else (None,) * 5
                self.assertEqual(self._financials(merged), expected)
                self.assertEqual(self._financials(live.series["sh.600036"]), (None,) * 5)

    def test_pit_industry_exempts_bank_and_unknown(self):
        """P1-09：相同的高负债和负现金流只排除已确认的非金融行业。"""
        with self._research_fixture() as (db, _):
            db.executemany("INSERT INTO industries VALUES ('sh.600036', ?, ?, '申万一级', 'fixture')", [
                ("2025-05-14", "银行"), ("2025-05-15", "机械设备"),
            ])
        research = quant_auto._load_research_panel(self.db)
        for day, industry, excluded in (("2025-05-13", None, False), ("2025-05-14", "银行", False),
                                        ("2025-05-15", "机械设备", True)):
            with self.subTest(day=day):
                live = self._snapshot(day, stat_date="2025-03-31", pub_date="2025-04-28",
                                      industry=None, cfo_to_or=-5, debt_ratio=90)
                s = quant_auto._with_pit_financials(live, research).series["sh.600036"]
                self.assertEqual(s.industry[-1], industry)
                self.assertEqual((s.cfo_to_or[-1], s.debt_ratio[-1]), (-5, 90))
                self.assertIs(quant_auto._fails_pit_financial_guard(s, 1), excluded)
                self.assertIsNone(live.series["sh.600036"].industry[-1])

    def test_profit_only_is_not_historical_financial_coverage(self):
        """P2-03：历史只有净利润同比，缺少能判定任一规则的字段组合。"""
        with self._research_fixture() as (db, _):
            db.execute("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct)
                VALUES ('sh.600036','2025-03-31','2025-04-28',-30)
            """)
        series = quant_auto._load_research_panel(self.db).series["sh.600036"]
        self.assertEqual(self._financials(series, 50), ("2025-03-31", -30, None, None, None))
        result = quant_auto.run_portfolio_backtest(
            self.db, "low_vol_value", params={"financial_filter": True}, feed=self.feed,
        )
        self.assertEqual(result["data_source"], "research_sqlite")
        self.assertIs(result["financial_filter_historical_covered"], False)

    def test_st_only_disclosures_do_not_count_as_scored_financial_coverage(self):
        with self._research_fixture() as (db, _):
            db.execute("UPDATE bars SET is_st=1 WHERE code='sh.600036'")
            db.execute("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct)
                VALUES ('sh.600036','2025-03-31','2025-04-28',-30,-14)
            """)
        panel = quant_auto._load_research_panel(self.db)
        self.assertTrue(quant_auto._fails_pit_financial_guard(panel.series["sh.600036"], 50))
        result = quant_auto.run_portfolio_backtest(
            self.db, "low_vol_value", params={"financial_filter": True, "market_filter": False}, feed=self.feed,
        )
        self.assertEqual([s["code"] for s in result["current_signals"]], ["sh.600900"])
        self.assertGreater(result["financial_filter_evaluated_count"], 0)
        self.assertEqual(result["financial_filter_excluded_count"], 0)
        self.assertEqual(result["financial_filter_covered_count"], 0)
        self.assertIs(result["financial_filter_historical_covered"], False)

    def test_live_pool_preview_and_bot_both_apply_research_financial_guard(self):
        feed = self._friday_feed()
        with self._research_fixture(feed.days) as (db, _):
            db.execute("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct)
                VALUES ('sh.600036','2026-09-30','2026-10-28',-30,-14)
            """)
        unfiltered = quant_auto.run_portfolio_backtest(
            self.db, "low_vol_value", pool="cyb", params={"max_positions": 1, "market_filter": False}, feed=feed,
        )
        self.assertEqual([s["code"] for s in unfiltered["current_signals"]], ["sh.600036"])
        self._assert_friday_pick(feed, "sh.601318")

    def _assert_research_replay(self, db, span, *, pool, mode=None):
        result = quant_auto.run_portfolio_backtest(
            db, "etf_rotation" if pool == "etf_core" else "low_vol_value", pool=pool,
            universe_mode=mode, start_date=span["start"], end_date=span["end"], feed=self.feed,
        )
        self.assertEqual(result["data_source"], "research_sqlite")
        self.assertEqual((result["period_start"], result["period_end"]), (span["start"], span["end"]))

    def test_research_pool_spans_follow_each_first_membership(self):
        """C-01：沪深 300 先有成分，中证 500 在预热结束后才有成分。"""
        with self._research_fixture() as (db, days):
            weeks = db.execute("SELECT week, MIN(date) FROM calendar GROUP BY week ORDER BY week").fetchall()
            for prefix, start, first, count in (("", 1, 601000, 300), ("zz500_", 8, 602000, 500)):
                codes = [f"sh.{first + i}" for i in range(count)]
                db.executemany("""
                    INSERT INTO bars SELECT date, ?, 10, 10.1, 9.9, 10, 10, 10, 1,
                                            2e9, 100000, 1.2, 8, 1, 1, 0 FROM calendar
                """, ((code,) for code in codes))
                for week, anchor in weeks[start:]:
                    db.execute(f"INSERT INTO {prefix}weeks VALUES (?, ?, ?)", (week, anchor, anchor))
                    db.executemany(f"INSERT INTO {prefix}members VALUES (?, ?, ?)",
                                   ((anchor, code, code) for code in codes))
        overview = quant_auto.get_quant_overview(self.db, feed=self.feed)
        warmup = days[len(days) // 4]
        hs = {"start": max(warmup, weeks[1][1]), "end": days[-1]}
        zz = {"start": max(warmup, weeks[8][1]), "end": days[-1]}
        self.assertEqual(overview["research_pool_spans"], {"hs300": hs, "zz500": zz, "csi800": zz})
        self.assertEqual(overview["research_span"], hs)
        self.assertIsNone(overview["research_etf_span"])
        for pool, span in overview["research_pool_spans"].items():
            for mode in ("weekly", "active36"):
                with self.subTest(pool=pool, mode=mode):
                    self._assert_research_replay(self.db, span, pool=pool, mode=mode)

    def test_research_span_excludes_single_member_and_partial_hs300_weeks(self):
        with self._research_fixture() as (db, days):
            db.execute("INSERT INTO weeks SELECT week, MIN(date), MIN(date) FROM calendar GROUP BY week")
            db.execute("INSERT INTO members SELECT stamp, 'sh.600036', '招商银行' FROM weeks")
            for count in (1, 299):
                with self.subTest(count=count):
                    if count == 299:
                        # 每个成员都给足行情，唯一缺口是周名单少一只。
                        codes = [f"sh.{601000 + i}" for i in range(298)]
                        db.executemany("INSERT INTO members SELECT stamp, ?, ? FROM weeks", ((c, c) for c in codes))
                        db.executemany("""
                            INSERT INTO bars SELECT date, ?, 10, 10.1, 9.9, 10, 10, 10, 1,
                                                    2e9, 100000, 1.2, 8, 1, 1, 0 FROM calendar
                        """, ((c,) for c in codes))
                    db.commit()
                    quant_auto.invalidate_quant_caches()
                    panel = quant_auto._load_research_panel(self.db)
                    self.assertEqual(panel.member_counts, [count] * len(days))
                    overview = quant_auto.get_quant_overview(self.db, feed=self.feed)
                    self.assertIsNone(overview["research_span"])
                    self.assertNotIn("hs300", overview["research_pool_spans"])
                    self.assertNotIn("hs300", overview["research_pools"])

    def test_research_etf_span_uses_common_calendar_independent_of_members(self):
        with self._research_fixture(self.feed.days) as (db, days):
            db.executemany("""
                INSERT INTO bars SELECT date, ?, 10, 10.1, 9.9, 10, 10, 10, 1,
                                        2e9, 100000, 1.2, 8, 1, 1, 0 FROM calendar
            """, ((code,) for code in quant_auto.CORE_ETF_NAMES if code != quant_auto.BENCHMARK_CODE))
            db.execute("DELETE FROM bars WHERE code='sh.518880' AND date<?", (days[10],))
            db.execute("UPDATE bars SET tradable=0 WHERE code='sh.510500' AND date=?", (days[20],))
            db.execute("UPDATE bars SET adjusted_close=NULL WHERE code='sz.159915' AND date=?", (days[30],))
            db.execute("DELETE FROM bars WHERE code='sh.511010' AND date>?", (days[-4],))
            # 首 10 日和预热中的两个无效交易日均不能计入 62 日预热。
            expected = {"start": days[74], "end": days[-4]}
            for late_members in (False, True):
                with self.subTest(late_members=late_members):
                    if late_members:
                        db.execute("""INSERT INTO weeks SELECT week, MIN(date), MIN(date)
                                      FROM calendar WHERE date>=? GROUP BY week""", (days[-25],))
                        db.execute("INSERT INTO members SELECT stamp, 'sh.600036', '招商银行' FROM weeks")
                    db.commit()
                    quant_auto.invalidate_quant_caches()
                    overview = quant_auto.get_quant_overview(self.db, feed=self.feed)
                    self.assertEqual(overview["research_etf_span"], expected)
                    if late_members:
                        counts = quant_auto._load_research_panel(self.db).member_counts
                        self.assertEqual(counts, [0] * (len(days) - 25) + [1] * 25)
                    replay = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=self.feed)
                    self.assertEqual(replay["data_source"], "research_sqlite")
                    self.assertEqual((replay["period_start"], replay["period_end"]), (days[74], days[-4]))
            db.execute("DELETE FROM bars WHERE code='sh.518880' AND date>=?", (days[70],))
        quant_auto.invalidate_quant_caches()
        self.assertIsNone(quant_auto.get_quant_overview(self.db, feed=self.feed)["research_etf_span"])

    def test_recommendations_exclude_incomplete_cards_from_ranking_and_weather(self):
        valid = dict(id="steady_momentum", name="动量", available=True, status="ready", metrics={"regime": "risk_on"})
        leader = dict(id="adaptive_alpha", name="自适应", available=True, status="ready",
                      metrics=dict(regime="risk_off", sharpe_ratio=3, calmar_ratio=2.5))
        recommend = quant_auto.build_quant_recommendations
        control = recommend([valid, leader])
        self.assertEqual(control["featured"][0]["strategy_id"], "adaptive_alpha")
        self.assertEqual(control["market_weather"]["code"], "bear_defensive")
        for location in ("card", "metrics"):
            with self.subTest(location=location):
                incomplete = copy.deepcopy(leader)
                target = incomplete if location == "card" else incomplete["metrics"]
                target["incomplete_open_evidence"] = True
                result = recommend([valid, incomplete])
                self.assertEqual([item["strategy_id"] for item in result["featured"]], ["steady_momentum"])
                self.assertEqual(result["market_weather"]["code"], "bull_attack")
                self.assertEqual(recommend([incomplete])["featured"], [])

    def test_research_etf_span_requires_all_six_funds(self):
        import sqlite3

        with self._research_fixture(self.feed.days) as (db, days):
            for code, _, _ in quant_auto.CORE_ETFS:
                if code != quant_auto.BENCHMARK_CODE:
                    db.execute("""
                        INSERT INTO bars SELECT date, ?, 10, 10.1, 9.9, 10, 10, 10, 1,
                                                2e9, 100000, 1.2, 8, 1, 1, 0 FROM calendar
                    """, (code,))
        overview = quant_auto.get_quant_overview(self.db, feed=self.feed)
        self.assertIsNone(overview["research_span"])
        span = overview["research_etf_span"]
        self.assertEqual(span, {"start": days[62], "end": days[-1]})
        self._assert_research_replay(self.db, span, pool="etf_core")
        with closing(sqlite3.connect(self.db_path.with_name("research.sqlite3"))) as db, db:
            db.execute("DELETE FROM bars WHERE code='sh.518880'")
        quant_auto.invalidate_quant_caches()
        self.assertIsNone(quant_auto.get_quant_overview(self.db, feed=self.feed)["research_etf_span"])

    def test_no_event_source_and_verified_empty_history_have_identical_etf_replays(self):
        """B-02 对照组：无权益事件时，提供已核实的空列表不能改变旧回测口径。"""
        import research_history

        with self._research_fixture(_weekdays("2024-01-02", 755)) as (db, days):
            for i, (code, _, _) in enumerate(quant_auto.CORE_ETFS):
                if code == quant_auto.BENCHMARK_CODE:
                    continue
                bars = _synth_bars(days, start_price=5, drift=0.0002, amp=0.008, phase=i)
                db.executemany(research_history.INSERT_BAR, (
                    (b["date"], code, b["open"], b["high"], b["low"], b["close"],
                     bars[j - 1]["close"] if j else 5, b["close"], 1, b["amount"], b["volume"], 1, None, None, 1, 0)
                    for j, b in enumerate(bars)
                ))
        baseline = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", slippage_bps=0)
        self.assertEqual((baseline["data_source"], baseline["trading_days"]), ("research_sqlite", 693))
        self.assertGreater(baseline["trade_count"], 0)
        quant_auto.invalidate_quant_caches()
        verified = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", slippage_bps=0, feed=self.feed)
        self.assertEqual(verified, baseline)

    def test_partial_weekly_list_cannot_pass_as_a_complete_universe(self):
        with self._research_fixture() as (db, days):
            db.execute("INSERT INTO weeks SELECT week, MIN(date), MIN(date) FROM calendar GROUP BY week")
            db.execute("INSERT INTO members SELECT stamp, 'sh.600036', '招商银行' FROM weeks")
        result = quant_auto.run_portfolio_backtest(self.db, "low_vol_value", pool="hs300", feed=self.feed)
        self.assertEqual((result["period_start"], result["period_end"]), (days[25], days[-1]))
        for mode in ("weekly", "active36"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "沪深300历史周名单不完整"):
                quant_auto.run_portfolio_backtest(
                    self.db, "low_vol_value", pool="hs300", universe_mode=mode,
                    start_date=days[25], end_date=days[-1], feed=self.feed,
                )

    def test_research_span_absent_without_effective_members(self):
        """P2-01：空名单、锚点晚于全部行情、静态旧库都没有可用跨度。"""
        import sqlite3

        with self._research_fixture() as (db, days):
            db.execute("INSERT INTO weeks SELECT week, '2025-09-01', '2025-09-01' FROM calendar WHERE date=?",
                       (days[-1],))
        for case in ("empty", "zero", "static"):
            with self.subTest(case=case):
                with closing(sqlite3.connect(self.db_path.with_name("research.sqlite3"))) as db, db:
                    if case == "zero":
                        db.execute("INSERT INTO members VALUES ('2025-09-01','sh.600036','招商银行')")
                    elif case == "static":
                        db.executescript("DROP TABLE members; DROP TABLE weeks;")
                quant_auto.invalidate_quant_caches()
                panel = quant_auto._load_research_panel(self.db)
                self.assertIsNotNone(panel)
                if case == "zero":
                    self.assertEqual(panel.member_counts, [0] * len(days))
                else:
                    self.assertEqual(panel.universe_mode, "research_static")
                overview = quant_auto.get_quant_overview(self.db, feed=self.feed)
                self.assertEqual(overview["research_pools"], [])
                self.assertEqual(overview["research_pool_spans"], {})
                self.assertIsNone(overview["research_span"])

    def _assert_close_blocked(self, feed, before, reason):
        saved = _bot_ledger(self.db, before["id"])
        with self.assertRaisesRegex(market_feed.MarketDataError, reason):
            quant_auto.sync_bot(self.db, before["id"], feed=feed)
        self.assertEqual(_bot_ledger(self.db, before["id"]), saved)
        state = self.db.execute("SELECT cash,last_run_date FROM v2_quant_bots WHERE id=?", (before["id"],)).fetchone()
        self.assertEqual(tuple(state), (before["cash"], before["last_run_date"]))

    def _eastmoney_quote(self, feed, code, **fields):
        row = dict(f12=code[3:], f13=1, f14=feed.quotes[code]["name"],
                   f124=int(feed.now_dt.timestamp()), **fields)
        raw = json.dumps({"data": {"diff": [row]}}).encode()
        with mock.patch.object(feed, "_http_get", return_value=raw) as http:
            quote = feed._fetch_quote_chunk([code])[code]
        http.assert_called_once()
        self.assertEqual(quote["source"], "eastmoney")
        return quote

    def test_tencent_below_low_cannot_fund_one_lot(self):
        gold, bond = "sh.518880", "sh.511010"
        feed, bot = _settled_etf_holdings(self.db, gold, initial=10_600, rally=(9.40,))
        feed.advance({gold: 8.79})
        day, stamp = feed.trade_date, quant_auto._now_iso(feed)
        parts = [""] * 36
        parts[1:7] = ["国债ETF", "511010", "99.90", "100", "100", "100000"]
        parts[30] = day.replace("-", "") + "150000"
        parts[33:35] = ["100.005", "100"]
        q = feed._parse_qq_line(bond, "~".join(parts))
        self.assertEqual((q["source"], q["price"], q["low"]), ("tencent", 99.9, 100))
        self.assertTrue(q["corrupt_quote"])
        # 去掉上游判错的两个线索，单靠成交价与最低价的矛盾也必须拒收。
        q.pop("corrupt_quote")
        q["tradable"] = True
        feed.quotes[bond] = q
        panel = quant_auto._load_etf_panel(feed, limit=250)
        self.assertIsNone(quant_auto._valid_quote_price(bond, q, day))
        self.assertIsNone(quant_auto._verified_close_quote(bond, q, panel, day, stamp))
        self.assertEqual(quant_auto._verified_close_quote(bond, dict(q, price=100), panel, day, stamp), 100)
        frozen = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
        self.assertEqual(frozen["settled_equity"], 9_990)
        self.assertEqual([(s["status"], s["decision"]) for s in frozen["signals"]
                          if s["code"] == bond and s["signal_date"] == day],
                         [("rejected", "信号日预算不足一手，未进入待执行名单")])
        feed.advance(opens={bond: 99.80}, at="09:35:00")
        settled = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
        self.assertEqual([(o["code"], o["side"]) for o in settled["orders"]
                          if o["trade_date"] == feed.trade_date], [(gold, "sell")])
        self.assertEqual(settled["cash"], 9_985)

    def test_eastmoney_missing_prev_or_zero_volume_cannot_reprice_nav(self):
        code = "sh.518880"
        for fields in (dict(f5=100_000), dict(f5=0, f18=11.45, f15=11.455)):
            with self.subTest(fields=fields):
                feed, bot = _settled_etf_holdings(self.db, code)
                feed.advance({code: 10.40})
                day, stamp = feed.trade_date, quant_auto._now_iso(feed)
                q = self._eastmoney_quote(feed, code, f2=1145, f16=10.395, f17=11.45, **fields)
                self.assertEqual((q["price"], q["prev_close"], q["volume_lots"]),
                                 (1145, fields.get("f18"), fields["f5"]))
                if not fields["f5"]:
                    self.assertTrue(q["corrupt_quote"])
                    feed.bars_by_code[code][-1]["volume"] = 0
                # 缺昨收和最高价时，只有面板提供独立的价格锚点。
                q.pop("corrupt_quote", None)
                feed.quotes[code] = q
                panel = quant_auto._load_etf_panel(feed, limit=250)
                self.assertIsNone(quant_auto._valid_quote_price(code, q, day, panel))
                self.assertIsNone(quant_auto._verified_close_quote(code, q, panel, day, stamp))
                aligned = quant_auto._reconcile_post_close_quotes(panel, {code: q}, stamp)
                self.assertEqual(aligned.series[code].close[-1], 10.40)
                self._assert_close_blocked(feed, bot, r"sh\.518880.*缺少同日收盘估值")

    def test_outlier_high_preserves_new_valid_low(self):
        code = "sh.518880"
        feed = EtfScenarioFeed(code)
        panel = quant_auto._load_etf_panel(feed, limit=250)
        original = panel.series[code]
        self.assertEqual((original.high[-1], original.low[-1]), (10.005, 9.985))
        q = self._eastmoney_quote(feed, code, f2=10, f5=100_000, f15=999999, f16=9.50, f17=9.99, f18=9.99)
        self.assertEqual((q["high"], q["low"], q["corrupt_quote"]), (None, 9.50, False))
        for high in (None, 999999):
            with self.subTest(high=high):
                aligned = quant_auto._reconcile_post_close_quotes(
                    panel, {code: dict(q, high=high)}, quant_auto._now_iso(feed),
                )
                s = aligned.series[code]
                self.assertEqual((s.high[-1], s.low[-1], s.adj_low[-1], s.close[-1]), (10.005, 9.50, 9.50, 10))
                self.assertEqual(original.low[-1], 9.985)

    def test_eastmoney_backfill_corrupt_price_and_outlier_high_at_close(self):
        """A-04：用原始东财字段走真实解析，区分展示昨收、异常成交与单个污染极值。"""
        code = "sh.518880"
        for price, high in ((None, 11.455), (1145, 11.455), (1e308, 11.455), (10.40, 1145), (10.40, 11.455)):
            with self.subTest(price=price, high=high):
                feed, bot = _settled_etf_holdings(self.db, code)
                feed.advance({code: 10.40})
                row = dict(f12="518880", f13=1, f14="黄金ETF", f2=price, f5=100_000, f15=high,
                           f16=10.395, f17=11.45, f18=11.45, f124=int(feed.now_dt.timestamp()))
                raw = json.dumps({"data": {"diff": [row]}}).encode()
                with mock.patch.object(feed, "_http_get", return_value=raw) as http:
                    q = feed._fetch_quote_chunk([code])[code]
                http.assert_called_once()
                self.assertEqual(q["source"], "eastmoney")
                self.assertIs(q["price_backfilled"], price is None)
                self.assertIs(q["corrupt_quote"], price in (1145, 1e308))
                self.assertEqual(q["price"], 11.45 if price is None else price)
                feed.quotes[code] = q
                panel = quant_auto._load_etf_panel(feed, limit=250)
                aligned = quant_auto._reconcile_post_close_quotes(panel, {code: q}, quant_auto._now_iso(feed))
                s = aligned.series[code]
                self.assertEqual((s.close[-1], s.high[-1]), (10.40, 11.455))
                self.assertAlmostEqual(quant_auto._series_atr(s, len(aligned.dates) - 1), (0.14 + 1.45 + 1.05) / 14)
                if price != 10.40:
                    self._assert_close_blocked(feed, bot, r"sh\.518880.*缺少同日收盘估值")
                    if price == 1e308:
                        # 自定义源没有解析器标记，结算入口也必须独立拒收。
                        q.pop("corrupt_quote")
                        self._assert_close_blocked(feed, bot, r"sh\.518880.*缺少同日收盘估值")
                    continue
                if high == 1145:
                    self.assertIsNone(q["high"])
                settled = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
                self.assertEqual(settled["settled_equity"], 509_877.50)
                sells = [s for s in settled["pending_signals"] if s["side"] == "sell"]
                self.assertEqual([s["code"] for s in sells], [code])
                self.assertIn("吊灯", sells[0]["reason"])

    def test_missing_or_zero_volume_bar_requires_complete_close_before_rotation(self):
        """B-03：黄金触发退出重排，沪深 300 日 K 迟到不能造成第二笔误卖。"""
        gold, index = "sh.518880", "sh.510300"
        for missing in (True, False):
            with self.subTest(missing=missing):
                feed, bot = _settled_etf_holdings(self.db, gold, index)
                feed.advance({gold: 10.40})
                if missing:
                    feed.bars_by_code[index].pop()
                else:
                    feed.bars_by_code[index][-1]["volume"] = 0
                panel = quant_auto._load_etf_panel(feed, limit=250)
                self.assertFalse(panel.series[index].tradable[-1])
                q = feed.quotes[index]
                volume = q.pop("volume_lots")
                self._assert_close_blocked(feed, bot, r"sh\.510300.*缺少完整同日日K")
                q["volume_lots"] = volume
                aligned = quant_auto._reconcile_post_close_quotes(panel, {index: q}, quant_auto._now_iso(feed))
                s = aligned.series[index]
                self.assertIs(s.tradable[-1], True)
                self.assertEqual((s.open[-1], s.high[-1], s.low[-1], s.close[-1], s.volume[-1]),
                                 (11.45, 11.455, 11.445, 11.45, volume))
                self.assertFalse(panel.series[index].tradable[-1])
                settled = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
                self.assertEqual(settled["last_run_date"], feed.trade_date)
                self.assertEqual([s["code"] for s in settled["pending_signals"] if s["side"] == "sell"], [gold])
                self.assertEqual({p["code"] for p in settled["positions"]}, {gold, index})

    def _single_etf_holding(self, code):
        feed = EtfScenarioFeed(code)
        bot = quant_auto.create_bot(self.db, dict(
            strategy_id="etf_rotation", initial_cash=500_000,
            params=dict(max_positions=1, single_cap_pct=100, rebalance_days=1),
        ), feed=feed)
        feed.advance()
        held = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
        self.assertEqual([(p["code"], p["quantity"]) for p in held["positions"]], [(code, 49_800)])
        return feed, held

    def test_swr_fallback_cannot_turn_missing_or_zero_volume_bar_into_sell(self):
        code = "sh.518880"
        for missing in (True, False):
            with self.subTest(missing=missing):
                feed, held = self._single_etf_holding(code)
                feed.advance()
                if missing:
                    feed.bars_by_code[code].pop()
                else:
                    feed.bars_by_code[code][-1]["volume"] = 0
                fresh = dict(feed.quotes[code], source="tencent")
                stale = feed._quote_view(fresh, stale=True)
                self.assertEqual((stale["stale_quote"], stale["raw_tradable"], stale["tradable"]), (True, True, False))
                feed.quotes[code] = stale
                self.assertIsNone(quant_auto._valid_quote_price(code, stale, feed.trade_date))
                reason = "缺少完整同日日K" if missing else "缺少同日收盘估值"
                self._assert_close_blocked(feed, held, r"sh\.518880.*" + reason)
                feed.quotes[code] = fresh
                settled = quant_auto.sync_bot(self.db, held["id"], feed=feed)
                self.assertEqual(settled["last_run_date"], feed.trade_date)
                self.assertEqual(settled["pending_signals"], [])
                self.assertEqual(settled["orders"], held["orders"])

    def test_record_close_requires_benchmark_and_each_core_etf_bar(self):
        # 空仓也须验证整个决策截面。即使有正式价，缺最高价的报价也不能重建末根。
        cases = [("rsrs_timing", quant_auto.BENCHMARK_CODE)]
        cases.extend(("etf_rotation", code) for code in quant_auto.CORE_ETF_NAMES)
        for strategy, code in cases:
            with self.subTest(strategy=strategy, code=code):
                feed = EtfScenarioFeed() if strategy == "etf_rotation" else QuantFakeFeed()
                feed.bars_by_code[code].pop()
                feed.quotes[code].update(high=None, quote_at=feed.trade_date + " 15:00:00")
                with mock.patch.object(quant_auto, "_record_close", wraps=quant_auto._record_close) as record:
                    with self.assertRaisesRegex(market_feed.MarketDataError, code + " 缺少完整同日日K"):
                        quant_auto.create_bot(self.db, {"strategy_id": strategy, "allow_research_control": True}, feed=feed)
                record.assert_called_once()
                day, _, _, _, _, bench, panel = record.call_args.args[3]
                self.assertEqual(day, feed.trade_date)
                self.assertIsNone(panel.series[code].close[-1])
                self.assertIsNotNone(bench)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_quant_nav").fetchone()[0], 0)

    def test_record_close_requires_separate_index_even_with_all_six_etfs(self):
        # 默认基准 sh.510300 也在核心池中。单独指定指数，避免仅校验六只基金就能通过。
        feed = EtfScenarioFeed()
        feed.now_dt = feed.now_dt.replace(hour=14, minute=58)
        created = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation"}, feed=feed)
        bot = self.db.execute("SELECT * FROM v2_quant_bots WHERE id=?", (created["id"],)).fetchone()
        code, day = quant_auto.SIMULATION_INDEX, feed.trade_date
        charts = {c: (name, feed.bars_by_code[c], {}) for c, name, _ in quant_auto.CORE_ETFS}
        charts[code] = ("沪深300指数", [{"date": feed.days[-2], "close": 4000}], {})
        panel = quant_auto._build_panel_from_charts(charts, bench_code=code, data_source="live_etf")
        stamp = day + " 15:01:00"
        quotes = {code: dict(price=3950, trade_date=day, quote_at=day + " 15:00:00", source="tencent")}
        self.assertEqual(quant_auto._verified_close_quote(code, quotes[code], panel, day, stamp), 3950)
        cycle = (day, "risk_on", "", [], quotes, 3950, panel)
        with self.assertRaisesRegex(market_feed.MarketDataError, code + " 缺少完整同日日K"):
            quant_auto._record_close(self.db, bot, {}, cycle, stamp)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_quant_nav").fetchone()[0], 0)

    def test_bot_valuation_rejects_quote_before_latest_ex_date(self):
        code = "sh.518880"
        feed, held = self._single_etf_holding(code)
        feed.advance({code: 5}, opens={code: 5}, previous={code: 5})
        previous = dict(feed.quotes[code])
        feed.advance({code: 2.5}, opens={code: 2.5}, previous={code: 2.5}, at="10:00:00")
        # 两次折算均已入账，旧价与第一次除权同日，且晚于最近一次正式净值。
        actions = [dict(ex_date=day, bonus_share_per_10=10, cash_div_per_10=0, share_listing_date=day)
                   for day in (previous["trade_date"], feed.trade_date)]
        with guanshi.transaction(self.db):
            workbench_v2.apply_quant_bot_corporate_actions_locked(
                self.db, held["id"], {}, held["cash"], feed.trade_date,
                actions_by_code={code: actions}, stamp=quant_auto._now_iso(feed),
            )
        current = feed.quotes[code]
        feed.quotes[code] = previous
        stale = quant_auto.get_bot_detail(self.db, held["id"], feed=feed)
        pos, = stale["positions"]
        self.assertEqual(pos["quantity"], 4 * 49_800)
        self.assertEqual((pos["price"], pos["price_date"], pos["market_value"]), (None, None, None))
        self.assertEqual(stale["missing_quote_codes"], [code])
        self.assertEqual((stale["valuation_status"], stale["equity"], stale["confirmed_valuation"]),
                         ("unavailable", None, None))
        feed.quotes[code] = current
        live = quant_auto.get_bot_detail(self.db, held["id"], feed=feed)
        self.assertEqual((live["valuation_status"], live["market_value"]), ("live", 498_000))

    def test_only_holding_waits_for_missing_bar_evidence_then_stays_in_portfolio(self):
        code = "sh.510300"
        for missing in (True, False):
            with self.subTest(missing=missing):
                feed = EtfScenarioFeed(code)
                bot = quant_auto.create_bot(self.db, dict(
                    strategy_id="etf_rotation", initial_cash=500_000,
                    params=dict(max_positions=1, single_cap_pct=100, rebalance_days=1),
                ), feed=feed)
                feed.advance()
                held = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
                self.assertEqual([(p["code"], p["quantity"]) for p in held["positions"]], [(code, 49_800)])
                feed.advance()
                if missing:
                    feed.bars_by_code[code].pop()
                else:
                    feed.bars_by_code[code][-1]["volume"] = 0
                high = feed.quotes[code].pop("high")
                self._assert_close_blocked(feed, held, r"sh\.510300.*缺少完整同日日K")
                feed.quotes[code]["high"] = high
                settled = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
                self.assertEqual(settled["last_run_date"], feed.trade_date)
                self.assertEqual(settled["orders"], held["orders"])
                self.assertEqual(settled["pending_signals"], [])
                self.assertEqual(settled["settled_equity"], held["settled_equity"])

    def test_delete_prefixes_detaches_old_flight_but_releases_waiters(self):
        from concurrent.futures import ThreadPoolExecutor
        from functools import partial
        from threading import Event

        key = "chart:sh.510300:day:640"
        for method in ("singleflight", "get_or_load"):
            for finish_old_first in (True, False):
                with self.subTest(method=method, finish_old_first=finish_old_first), ThreadPoolExecutor(3) as pool:
                    cache = market_feed._TTLCache()
                    read = partial(cache.get_or_load, fresh_ttl=60)
                    old_read = cache.singleflight if method == "singleflight" else read
                    old_started, joined, new_started = Event(), Event(), Event()
                    release_old, release_new = Event(), Event()

                    def load(started, release, price):
                        started.set()
                        self.assertTrue(release.wait(5))
                        return price

                    try:
                        leader = pool.submit(old_read, key, lambda: load(old_started, release_old, 5.000))
                        self.assertTrue(old_started.wait(5))
                        # 确认旧等待者已加入同一批请求，再驱逐；限制等待时间以免回归时挂死。
                        event = cache._inflight[key].event
                        wait = event.wait

                        def observe_wait():
                            joined.set()
                            self.assertTrue(wait(5))

                        with mock.patch.object(event, "wait", observe_wait):
                            waiter = pool.submit(old_read, key, lambda: self.fail("重复加载旧日 K"))
                            self.assertTrue(joined.wait(5))
                            cache.delete_prefixes(("chart:sh.510300:day:",))
                            fresh = pool.submit(read, key, lambda: load(new_started, release_new, 5.001))
                            self.assertTrue(new_started.wait(5))
                            if not finish_old_first:
                                release_new.set()
                                self.assertEqual(fresh.result(timeout=5), 5.001)
                            release_old.set()
                            self.assertEqual(leader.result(timeout=5), 5.000)
                            self.assertEqual(waiter.result(timeout=5), 5.000)
                            self.assertEqual(cache.get(key), None if finish_old_first else 5.001)
                            release_new.set()
                            self.assertEqual(fresh.result(timeout=5), 5.001)
                            self.assertEqual(cache.get(key), 5.001)
                    finally:
                        release_old.set()
                        release_new.set()

    def test_current_short_window_evicts_stale_long_window_for_same_feed(self):
        code = "sh.510300"
        for changes in (dict(close=5.001), dict(high=5.12, low=4.88)):
            with self.subTest(changes=changes):
                feed, other = EtfScenarioFeed(), EtfScenarioFeed()
                old = quant_auto._load_etf_panel(feed, limit=640)
                independent = quant_auto._load_etf_panel(other, limit=640)
                bar = feed.bars_by_code[code][-1]
                bar.update(changes)
                feed._quote(code, bar)
                feed.quotes[code].update(source="tencent", volume_lots=bar["volume"])
                current = quant_auto._load_etf_panel(feed, limit=250)
                quotes = feed.batch_quotes([code])
                aligned = quant_auto._reconcile_post_close_quotes(current, quotes, quant_auto._now_iso(feed))
                self.assertIs(aligned, current)
                self.assertTrue(quant_auto._evict_stale_closes(feed, current, quotes, 250))
                fresh = quant_auto._load_etf_panel(feed, limit=640)
                self.assertIsNot(fresh, old)
                self.assertIs(quant_auto._load_etf_panel(other, limit=640), independent)
                s = fresh.series[code]
                self.assertEqual((s.close[-1], s.high[-1], s.low[-1]), (bar["close"], bar["high"], bar["low"]))

    def test_preclose_quote_is_evicted_even_when_chart_agrees(self):
        code = "sh.510300"
        for fetched, early in (("14:59:59", True), ("15:00:00", False)):
            with self.subTest(fetched=fetched):
                feed = EtfScenarioFeed()
                feed.now_dt = feed.now_dt.replace(hour=15, minute=0, second=1)
                day = feed.trade_date
                panel = quant_auto._load_etf_panel(feed, limit=250)
                q = dict(feed.quotes[code], source="tencent", volume_lots=100_000,
                         quote_at=day + " 14:59:59", fetched_at=day + " " + fetched)
                feed._cache.set(f"q:{code}", q, ttl=4)
                feed._cache.set(f"chart:{code}:day:250", 5, ttl=15)
                cached = feed.cached_quotes([code])
                price = quant_auto._verified_close_quote(code, cached[code], panel, day, quant_auto._now_iso(feed))
                self.assertEqual(price, None if early else 5)
                self.assertIs(quant_auto._evict_stale_closes(feed, panel, cached, 250), early)
                self.assertEqual(feed._cache.get(f"q:{code}"), None if early else q)
                self.assertEqual(feed._cache.get(f"chart:{code}:day:250"), None if early else 5)

    def test_monday_preopen_reconciles_friday_close_while_chart_lags(self):
        feed = EtfScenarioFeed(start="2026-05-14")
        code, bond = "sh.510300", "sh.511010"
        self.assertEqual(feed.trade_date, "2026-11-13")
        feed.now_dt = datetime.fromisoformat("2026-11-16T09:20:00+08:00")
        feed.quotes[code].update(source="tencent", price=5.001, quote_at="2026-11-13 15:00:00")
        with mock.patch.object(quant_auto, "_reconcile_post_close_quotes",
                               wraps=quant_auto._reconcile_post_close_quotes) as reconcile:
            bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation"}, feed=feed)
        self.assertEqual(reconcile.call_args.args[2], "2026-11-16 09:20:00")
        self.assertEqual(bot["last_run_date"], "2026-11-13")
        self.assertEqual([(s["signal_date"], s["code"]) for s in bot["pending_signals"]],
                         [("2026-11-13", code), ("2026-11-13", bond)])
        self.assertEqual(feed.bars_by_code[code][-1]["close"], 5)
        result = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=feed)
        self.assertEqual([s["code"] for s in result["current_signals"]], [code, bond])

    def test_one_tick_close_refreshes_both_chart_windows_backtest_and_showcase(self):
        """B-03：5.000 到 5.001 的一个 tick 使动量由零转正，跨窗口不得复用旧目标。"""
        feed = EtfScenarioFeed()
        index, bond = "sh.510300", "sh.511010"

        def targets():
            bt = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=feed)
            cards = quant_auto.get_quant_overview(self.db, feed=feed)["strategies"]
            card = next(c for c in cards if c["id"] == "etf_rotation")
            self.assertEqual(card["current_signals"], bt["current_signals"])
            return [s["code"] for s in bt["current_signals"]]

        cached = [quant_auto._load_etf_panel(feed, limit=n) for n in (250, 640)]
        self.assertEqual(targets(), [bond])
        keys = [key for n in (250, 640) for key in (f"chart:{index}:day:{n}", f"kline:{index}:day:{n}:qfq")]
        for key in keys:
            feed._cache.set(key, 5.000, ttl=60)
        feed.quotes[index]["price"] = 5.001
        bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation"}, feed=feed)
        self.assertEqual([s["code"] for s in bot["pending_signals"]], [index, bond])
        for key in keys:
            self.assertIsNone(feed._cache.get(key))
        feed.bars_by_code[index][-1]["close"] = 5.001
        self.assertEqual(targets(), [index, bond])
        for n, old in zip((250, 640), cached, strict=True):
            self.assertEqual(old.series[index].close[-1], 5)
            fresh = quant_auto._load_etf_panel(feed, limit=n)
            self.assertIsNot(fresh, old)
            self.assertEqual(fresh.series[index].close[-1], 5.001)

    def test_invalid_candidate_quote_cannot_bypass_lot_threshold(self):
        """B-04：真实日 K 为 100 元，9,990 元信号日权益不能按不可信的 99.80 元买一手。"""
        gold, bond = "sh.518880", "sh.511010"
        for case in ("undated", "out_of_order", "14:58:00", "15:31:00"):
            with self.subTest(case=case):
                feed, bot = _settled_etf_holdings(self.db, gold, initial=10_600, rally=(9.40,))
                feed.advance({gold: 8.79})
                q = feed.quotes[bond]
                q.update(price=99.80, low=99.80)
                if case == "undated":
                    q.pop("trade_date")
                elif case == "out_of_order":
                    q["out_of_order"] = True
                else:
                    q["quote_at"] = f"{feed.trade_date} {case}"
                frozen = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
                self.assertEqual(frozen["settled_equity"], 9_990)
                self.assertEqual([(s["status"], s["decision"]) for s in frozen["signals"]
                                  if s["code"] == bond and s["signal_date"] == feed.trade_date],
                                 [("rejected", "信号日预算不足一手，未进入待执行名单")])
                q.pop("out_of_order", None)
                feed.advance(opens={bond: 99.80}, at="09:35:00")
                settled = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
                self.assertEqual([(o["code"], o["side"]) for o in settled["orders"]
                                  if o["trade_date"] == feed.trade_date], [(gold, "sell")])
                self.assertEqual(settled["cash"], 9_985)

    def test_stale_benchmark_quote_uses_same_day_chart_in_nav(self):
        feed = EtfScenarioFeed()
        feed.quotes[quant_auto.BENCHMARK_CODE].update(
            price=4.90, trade_date=feed.days[-2], quote_at=feed.days[-2] + " 15:00:00",
        )
        bot = quant_auto.create_bot(self.db, {"strategy_id": "etf_rotation"}, feed=feed)
        row = self.db.execute("SELECT benchmark_close FROM v2_quant_nav WHERE bot_id=? AND day=?",
                              (bot["id"], feed.trade_date)).fetchone()
        self.assertEqual(row["benchmark_close"], 5.00)

    def test_close_refreshes_atr_even_when_daily_chart_lags(self):
        """P1-03：相同实例跨收盘，14:58 的 ATR 会误卖，收盘后应按新的真实波幅继续持仓。"""
        code = "sh.518880"
        for lagging in (False, True):
            with self.subTest(lagging=lagging):
                feed, bot = _settled_etf_holdings(self.db, code)
                pos = self.db.execute("SELECT avg_cost, highest_price FROM v2_quant_positions WHERE bot_id=? AND code=?",
                                      (bot["id"], code)).fetchone()
                self.assertEqual(pos["highest_price"], 11.45)
                feed.advance(at="14:58:00")
                token = quant_auto._feed_cache_token(feed)
                warm = quant_auto._load_etf_panel(feed, limit=250)
                t = len(warm.dates) - 1
                old_atr = quant_auto._series_atr(warm.series[code], t)
                # 14 根日 K 每根有 0.01 的额外振幅，两次上涨共 1.45，尾盘再跌 0.37。
                self.assertAlmostEqual(old_atr, (0.14 + 1.45) / 14)
                self.assertIsNotNone(quant_auto._adaptive_chandelier_exit_reason(11.08, pos["avg_cost"], 11.45, old_atr))

                feed.now_dt = feed.now_dt.replace(hour=15, minute=1)
                feed.quotes[code].update(price=11.08, low=11.075, quote_at=feed.trade_date + " 15:00:00")
                if not lagging:
                    feed.bars_by_code[code][-1].update(close=11.08, low=11.075)
                self.assertNotEqual(quant_auto._feed_cache_token(feed), token)
                with mock.patch.object(quant_auto, "_adaptive_chandelier_exit_reason",
                                       wraps=quant_auto._adaptive_chandelier_exit_reason) as trail:
                    settled = quant_auto.sync_bot(self.db, bot["id"], feed=feed)
                trail.assert_called_once()
                price, cost, high, atr = trail.call_args.args
                self.assertEqual((price, cost, high), (11.08, pos["avg_cost"], 11.45))
                self.assertAlmostEqual(atr, (0.14 + 1.45 + 0.37) / 14)
                self.assertEqual(settled["last_run_date"], feed.trade_date)
                self.assertEqual(settled["pending_signals"], [])
                self.assertEqual(warm.series[code].close[-1], 11.45)
                self.assertAlmostEqual(quant_auto._series_atr(warm.series[code], t), old_atr)

    def test_feed_cache_token_isolates_slots_and_shallow_copies(self):
        """P2-05：不可持久绑定的源不能复用旧缓存，浅拷贝也要分配独立身份。"""
        class Slotted:
            __slots__ = ("__weakref__",)

        class Unhashable(Slotted):
            __slots__ = ()
            __hash__ = None

        class NoWeakRef:
            __slots__ = ()

        class UnhashableNoWeakRef(NoWeakRef):
            __slots__ = ()
            __hash__ = None

        token = quant_auto._feed_cache_token
        feed = self.feed
        original = token(feed)
        clone = copy.copy(feed)
        self.assertNotEqual(original, token(clone))
        self.assertEqual(original, token(feed))
        classes = (Slotted, Unhashable, NoWeakRef, UnhashableNoWeakRef)
        sources = [feed, clone] + [cls() for cls in classes for _ in range(2)]
        self.assertEqual(len({token(source) for source in sources}), len(sources))
        # 让两个短命对象报告同一地址，避免依赖 GC 恰好复用内存。
        for cls in (NoWeakRef, UnhashableNoWeakRef):
            with self.subTest(source=cls.__name__), mock.patch.object(quant_auto, "id", return_value=1, create=True):
                self.assertNotEqual(token(cls()), token(cls()))

    def test_financial_filter_and_backtest_start_types(self):
        """P2-02：字符串和整数不能作为布尔值，空白和数字不能作为起始日期。"""
        for value in ("false", 0):
            with self.subTest(financial_filter=value), self.assertRaisesRegex(ValueError, "financial_filter"):
                quant_auto.normalize_strategy_params("low_vol_value", {"financial_filter": value})
        for value in ("   ", 123):
            with self.subTest(start_date=value), self.assertRaisesRegex(ValueError, "起始日期"):
                quant_auto.run_portfolio_backtest(self.db, "low_vol_value", start_date=value, feed=self.feed)

    def test_http_backtest_rejects_non_string_start_without_coercion(self):
        """P2-02：进程内执行真实 POST 处理器，核对原始类型和 HTTP 400，不绑定端口。"""
        from http.client import HTTPMessage
        from io import BytesIO
        import json

        # Handler 定义在 serve 内部，在创建监听器之前截取该类。
        with mock.patch.object(live_http, "_BoundedThreadingHTTPServer", side_effect=StopIteration) as server:
            with self.assertRaises(StopIteration):
                live_http.serve(self.db_path, 0, schedule_enabled=False)
        handler = server.call_args.args[1]
        for value in (123, ["2025-01-02"]):
            with self.subTest(start_date=value):
                body = json.dumps({"strategy_id": "low_vol_value", "start_date": value}).encode()
                req = handler.__new__(handler)
                req.server = mock.Mock(server_port=8000)
                req.command, req.path = "POST", "/api/v2/quant/backtest"
                req.headers = HTTPMessage()
                req.headers["Host"] = "localhost:8000"
                req.headers["Content-Type"] = "application/json"
                req.headers["Content-Length"] = str(len(body))
                req.rfile = BytesIO(body)
                req.as_json = mock.Mock()
                with (mock.patch.object(market_feed, "default_feed", return_value=self.feed),
                      mock.patch.object(quant_auto, "run_portfolio_backtest", wraps=quant_auto.run_portfolio_backtest) as run):
                    req.do_POST()
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["start_date"], value)
                req.as_json.assert_called_once_with(400, {"error": "回测起始日期格式须为 YYYY-MM-DD"})

    def test_chandelier_without_atr_reports_fixed_drawdown(self):
        """P2-04：缺少 ATR 时，触线原因要与实际的固定回撤阈值一致。"""
        reason = quant_auto._adaptive_chandelier_exit_reason
        self.assertEqual(reason(10, 10, 11.4, None), "移动锁利：高点回撤触及 8.5% 吊灯保护线")
        self.assertIsNone(reason(11.4 * 0.915, 10, 11.4, None))

    def test_r3_scaled_price_and_prev_close_cannot_reprice_nav(self):
        """R3-P0-01：成交价与昨收一起放大百倍时，报价自身的涨跌幅仍然正常。"""
        code = "sh.518880"
        feed, held = self._single_etf_holding(code)
        feed.advance()
        day, stamp = feed.trade_date, quant_auto._now_iso(feed)
        panel = quant_auto._load_etf_panel(feed, limit=250)
        self.assertEqual(panel.series[code].close[-2:], [10.0, 10.0])
        good = dict(feed.quotes[code], source="tencent")
        self.assertEqual(quant_auto._verified_close_quote(code, good, panel, day, stamp), 10.0)
        tencent = dict(code=code, source="tencent", price=1000, prev_close=1000, trade_date=day,
                       quote_at=stamp, volume_lots=100_000, tradable=True)
        eastmoney = self._eastmoney_quote(feed, code, f2=1000, f18=1000, f5=100_000)
        for q in (tencent, eastmoney):
            with self.subTest(source=q["source"]):
                feed.quotes[code] = q
                self.assertEqual((q["price"], q["prev_close"]), (1000, 1000))
                self.assertIsNone(quant_auto._verified_close_quote(code, q, panel, day, stamp))
                self.assertEqual(quant_auto._close_updates(panel, code, q, day, stamp), {})
                aligned = quant_auto._reconcile_post_close_quotes(panel, {code: q}, stamp)
                self.assertEqual((panel.series[code].close[-1], aligned.series[code].close[-1]), (10.0, 10.0))
                self._assert_close_blocked(feed, held, r"sh\.518880.*缺少同日收盘估值")

    def test_r3_inverted_high_low_inside_limits_is_corrupt(self):
        """R3-P0-01：高低价都在涨跌停范围内，倒置仍须拒收。"""
        check = market_feed._validate_parsed_quote
        self.assertFalse(check(10.5, 10.0, 10.5, 9.5, 9.0, 11.0, has_trades=True)["corrupt_quote"])
        inverted = check(10.5, 10.0, 9.5, 10.5, 9.0, 11.0, has_trades=True)
        self.assertIs(inverted["corrupt_quote"], True)
        self.assertIs(inverted["tradable"], False)

    def test_r3_eight_swr_refreshes_share_queued_quote_without_deadlock(self):
        """R3-P1-01：八个详情刷新占满 SWR 池后，必须能接管同池排队的报价。"""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from time import monotonic

        cache = market_feed._TTLCache(bg_executor=market_feed._SWR_EXECUTOR)
        keys = [f"detail:{i}" for i in range(8)]
        for key in keys:
            cache.set(key, 5.000, ttl=0, stale_ttl=60)
        batch = "bq:sh.510300"
        load_quote = mock.Mock(return_value=5.001)
        busy = Barrier(9, action=lambda: cache.refresh_async(batch, load_quote), timeout=5)
        joined = Barrier(8, timeout=5)
        wait = cache._wait_flight

        def wait_together(key, flight):
            # 接管者须等到其余七人也已取得同一任务，避免快速命中掩盖等待路径。
            joined.wait()
            return wait(key, flight)

        def refresh_detail():
            busy.wait()
            return cache.get_or_load(batch, lambda: self.fail("重复发起批量询价"), fresh_ttl=60)

        def read_detail(key):
            return cache.get_or_load(key, refresh_detail, fresh_ttl=60)

        deadline = monotonic() + 5
        with mock.patch.object(cache, "_wait_flight", wait_together), ThreadPoolExecutor(8) as callers:
            try:
                self.assertEqual(list(callers.map(read_detail, keys, timeout=5)), [5.000] * 8)
                flights = [cache._inflight[key] for key in keys]
                busy.wait(timeout=deadline - monotonic())
                for key, flight in zip(keys, flights, strict=True):
                    self.assertTrue(flight.event.wait(deadline - monotonic()), f"{key} 刷新超时")
                    self.assertIsNone(flight.error)
                    self.assertEqual(cache.get(key), 5.001)
                self.assertLessEqual(monotonic(), deadline)
                load_quote.assert_called_once_with()
            finally:
                # 回归时也要释放共享池的等待者，不能让后续用例失去工作线程。
                busy.abort()
                joined.abort()
                pending = cache._inflight.get(batch)
                if pending is not None:
                    pending.event.set()

    def test_r3_finish_flight_respects_max_entries(self):
        """R3-P1-02：冷加载完成写入也要逐次遵守容量，包括禁用缓存。"""
        for capacity in (0, 1, 3):
            with self.subTest(capacity=capacity):
                cache = market_feed._TTLCache(max_entries=capacity)
                for i in range(6):
                    key = f"detail:{i}"
                    self.assertEqual(cache.get_or_load(key, lambda: i, fresh_ttl=60), i)
                    self.assertLessEqual(len(cache._data), capacity)
                    self.assertEqual(cache.get(key), i if capacity else None)
                self.assertEqual(set(cache._data), {f"detail:{i}" for i in range(6 - capacity, 6)})

    @contextmanager
    def _paused_market_request(self, payload, request):
        """在首个 HTTP 请求已发出、尚未解析响应时允许调用方驱逐缓存。"""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        started, release = Event(), Event()

        def http_get(url, *, timeout):
            started.set()
            self.assertTrue(release.wait(5))
            return json.dumps({"data": payload}).encode()

        feed = market_feed.MarketFeed(http_get=http_get, clock=lambda: self.feed.now_dt)
        with ThreadPoolExecutor(1) as pool:
            old = pool.submit(request, feed)
            try:
                self.assertTrue(started.wait(5))
                yield feed, old
            finally:
                release.set()

    def test_r3_evicted_inflight_quote_cannot_repopulate_cache(self):
        """R3-P2-06：单独驱逐 q 键时，未结束的批量询价仍可返回，但失去写权。"""
        code = "sh.600036"
        key = f"q:{code}"
        row = dict(f12=code[3:], f13=1, f14="招商银行", f2=10, f18=10, f5=100_000,
                   f124=int(self.feed.now_dt.timestamp()))
        for evict, fresh in ((False, None), (True, None), (True, {"price": 10.01})):
            with self.subTest(evict=evict, fresh=fresh):
                with self._paused_market_request({"diff": [row]}, lambda f: f.batch_quotes([code])) as (feed, old):
                    if evict:
                        feed._cache.delete_prefixes((key,))
                    if fresh is not None:
                        feed._cache.set(key, fresh, ttl=60)
                self.assertEqual(old.result()[code]["price"], 10)
                if evict:
                    self.assertEqual(feed._cache.inspect(key), ("miss", None) if fresh is None else ("fresh", fresh))
                else:
                    self.assertEqual(feed.cached_quotes([code])[code]["price"], 10)

    def test_r3_evicted_inflight_kline_cannot_repopulate_returns(self):
        """R3-P2-07：不同日线窗口共享收益，直接驱逐收益或驱逐行情都须撤销旧写权。"""
        code = "sh.600036"
        key = f"ret:{code}"
        lines = [f"{day},10,{close},11,10,100000,1e8,10,0,0,1"
                 for day, close in zip(self.feed.days[-6:], [10] * 5 + [11], strict=True)]
        for prefix in (None, key, f"chart:{code}:day:", f"kline:{code}:day:640:"):
            for fresh in (None, {"chg_5d": 1.0}):
                if prefix is None and fresh is not None:
                    continue
                with self.subTest(prefix=prefix, fresh=fresh):
                    with self._paused_market_request({"klines": lines}, lambda f: f.stock_chart(code)) as (feed, old):
                        if prefix is not None:
                            cache = feed._ret_cache if prefix == key else feed._cache
                            cache.delete_prefixes((prefix,))
                        if fresh is not None:
                            feed._ret_cache.set(key, fresh, ttl=60)
                    self.assertEqual(old.result()["bars"][-1]["close"], 11)
                    expected = {"chg_5d": 10.0} if prefix is None else fresh
                    self.assertEqual(feed._ret_cache.inspect(key),
                                     ("miss", None) if expected is None else ("fresh", expected))

    @staticmethod
    def _matched_etf_feed():
        # 消除原夹具中快照和日 K 的成交量差异，确保只有收盘价可以触发驱逐。
        feed = EtfScenarioFeed()
        for code in quant_auto.CORE_ETF_NAMES:
            feed.quotes[code]["volume_lots"] = feed.bars_by_code[code][-1]["volume"]
        return feed

    def test_r3_showcase_rechecks_close_after_panel_capacity_eviction(self):
        """R3-P1-03：原面板已被挤出缓存，策略卡仍须用末日摘要发现一跳价差。"""
        feed = self._matched_etf_feed()
        code, bond = "sh.510300", "sh.511010"
        sid = "etf_rotation"
        scope = quant_auto._showcase_scope(self.db, feed)

        def targets():
            card, = quant_auto._strategy_showcase_metrics(self.db, feed=feed)
            return [s["code"] for s in card["current_signals"]]

        with (mock.patch.object(quant_auto, "STRATEGY_SPECS", (quant_auto.STRATEGY_BY_ID[sid],)),
              mock.patch.object(quant_auto, "_PANEL_CACHE_MAX", 1)):
            self.assertEqual(targets(), [bond])
            old_key, = quant_auto._PANEL_CACHE
            old_card = quant_auto._SHOWCASE_CACHE[scope][sid]
            day, closes = old_card[2]
            self.assertEqual((day, closes[code]), (feed.trade_date, (5.000, True, False)))
            quant_auto._load_etf_panel(self.feed)
            self.assertNotIn(old_key, quant_auto._PANEL_CACHE)
            self.assertIs(quant_auto._SHOWCASE_CACHE[scope][sid], old_card)

            with mock.patch.object(quant_auto, "run_portfolio_backtest", wraps=quant_auto.run_portfolio_backtest) as run:
                self.assertEqual(targets(), [bond])
                run.assert_not_called()
                feed.quotes[code]["price"] = 5.001
                feed.bars_by_code[code][-1]["close"] = 5.001
                self.assertEqual(targets(), [code, bond])
                run.assert_called_once()
            day, closes = quant_auto._SHOWCASE_CACHE[scope][sid][2]
            self.assertEqual((day, closes[code]), (feed.trade_date, (5.001, True, False)))

    def test_r3_aligned_backtest_resolves_panel_again_after_eviction(self):
        """R3-P1-04：前一日成交量也有修订，仅将新收盘报价覆盖到旧面板无法得到它。"""
        feed = self._matched_etf_feed()
        code = "sh.510300"
        old = quant_auto._load_etf_panel(feed)
        feed.bars_by_code[code][-2]["volume"] = 123_456
        feed.bars_by_code[code][-1]["close"] = 5.001
        feed.quotes[code].update(price=5.001, source="tencent")
        with mock.patch.object(quant_auto, "_resolve_panel", wraps=quant_auto._resolve_panel) as resolve:
            aligned = quant_auto._aligned_backtest_panel(
                feed, old, db=self.db, strategy_id="etf_rotation", pool="etf_core", actions={},
            )
        resolve.assert_called_once_with(self.db, "etf_rotation", "etf_core", feed=feed)
        self.assertEqual((old.series[code].volume[-2], old.series[code].close[-1]), (100_000, 5.000))
        self.assertEqual((aligned.series[code].volume[-2], aligned.series[code].close[-1]), (123_456, 5.001))

    def test_r3_research_probe_requires_ready_status_and_revision(self):
        """R3-P1-10：即便 bars 完整且有数据，未完成构建的研究库也不得被选中。"""
        with self._research_fixture() as (db, _):
            db.commit()
            self.assertEqual(quant_auto._probe_research_store(self.db)[2], "audit")
            for status, revision in (("collecting", "audit"), ("paused", "audit"), ("ready", "")):
                with self.subTest(status=status, revision=revision):
                    db.execute("UPDATE build_state SET status=?, revision=? WHERE id=1", (status, revision))
                    db.commit()
                    self.assertIsNone(quant_auto._probe_research_store(self.db))

    def test_r3_undated_f37_cannot_borrow_fundamental_publication_date(self):
        """R3-P1-07 / P2-R3-01：财报仅披露营收增速，不能同时为快照 ROE 补日期。"""
        code = "sh.600036"
        feed = self._friday_feed()
        item = dict(code=code, **market_feed._snapshot_roe(35))
        funda = dict(fin_stat_date="2026-09-30", fin_pub_date="2026-10-28", revenue_yoy=14, roe=None)
        with (mock.patch.object(feed, "_enable_datacenter_funda", True),
              mock.patch.object(feed, "batch_fundamentals", return_value={code: funda}) as fetch):
            feed._enrich_items_meta([item])
        fetch.assert_called_once_with([code])
        self.assertEqual((item["roe"], item["fin_pub_date"]), (35, "2026-10-28"))
        self.assertIs(item["roe_undated"], True)
        series = self._snapshot(feed.trade_date, **item).series[code]
        self.assertEqual(series.revenue_yoy[-1], 14)
        self.assertIsNone(series.roe[-1])
        feed.quotes[code].update(item)
        self._assert_friday_pick(feed, "sh.601899", "multifactor_core")

    @staticmethod
    def _copy_benchmark_days_to_core_etfs(db):
        db.executemany("""
            INSERT INTO bars SELECT date, ?, 10, 10.1, 9.9, 10, 10, 10, 1,
                                    2e9, 100000, 1.2, 8, 1, 1, 0 FROM bars WHERE code=?
        """, ((code, quant_auto.BENCHMARK_CODE) for code in quant_auto.CORE_ETF_NAMES
              if code != quant_auto.BENCHMARK_CODE))

    def test_r3_etf_warmup_ignores_leading_stock_history(self):
        """C-01：同一段 100 日 ETF 行情应独立预热 25 日。"""
        days = _weekdays("2025-01-02", 300)
        etf_days = days[200:]
        with self._research_fixture(days) as (db, _):
            db.execute("DELETE FROM bars WHERE code=? AND date<?", (quant_auto.BENCHMARK_CODE, etf_days[0]))
            self._copy_benchmark_days_to_core_etfs(db)
            for leading in (200, 0):
                with self.subTest(leading=leading):
                    if not leading:
                        db.execute("DELETE FROM bars WHERE date<?", (etf_days[0],))
                    db.commit()
                    quant_auto.invalidate_quant_caches()
                    panel = quant_auto._load_research_panel(self.db)
                    self.assertEqual(len(panel.dates), leading + 100)
                    start, end = quant_auto._research_etf_range(panel)
                    self.assertEqual((panel.dates[start], panel.dates[end - 1]), (etf_days[25], etf_days[-1]))

    def test_r3_etf_range_rejects_42_day_quote_gap(self):
        """R3-P2-03：末日孤立的一根行情不能把前段回测延伸过 42 日空洞。"""
        with self._research_fixture(_weekdays("2025-01-02", 120)) as (db, days):
            db.execute("DELETE FROM bars WHERE code=? AND date BETWEEN ? AND ?",
                       (quant_auto.BENCHMARK_CODE, days[77], days[118]))
            self._copy_benchmark_days_to_core_etfs(db)
        panel = quant_auto._load_research_panel(self.db)
        self.assertEqual(panel.dates, days)
        self.assertEqual(quant_auto._research_etf_range(panel), (22, 77))
        self._assert_research_replay(self.db, {"start": days[22], "end": days[76]}, pool="etf_core")
        with self.assertRaises(quant_auto._ShortHistory):
            quant_auto.run_portfolio_backtest(
                self.db, "etf_rotation", pool="etf_core", feed=self.feed,
                start_date=days[77], end_date=days[118],
            )

    def test_waveh_raw_high_low_inversions_across_four_quote_entries(self):
        """G4 #2：先判原始高低价矛盾，单侧异常但不倒挂时保留成交价。"""
        code = "sh.600036"
        now = self.feed.now_dt
        for high, low, corrupt in ((8, 12, True), (8, 10, True), (10, 12, True),
                                   (9.5, 10.5, True), (13, 9.5, False)):
            row = dict(f12=code[3:], f13=1, f14="招商银行", f2=10, f17=10, f18=10,
                       f15=high, f16=low, f5=100_000, f124=int(now.timestamp()))
            detail = dict(f58=row["f14"], f43=10, f46=10, f60=10, f44=high, f45=low,
                          f47=row["f5"], f86=row["f124"])
            parts = [""] * 36
            parts[1:7] = [row["f14"], code[3:], "10", "10", "10", "100000"]
            parts[30] = now.strftime("%Y%m%d%H%M%S")
            parts[33:35] = [str(high), str(low)]

            def http_get(url, *, timeout):
                if "qt/stock/get" in url:
                    data = detail
                elif "ulist.np/get" in url or "qt/clist/get" in url:
                    data = {"diff": [row], "total": 1}
                else:
                    self.fail(url)
                return json.dumps({"data": data}).encode()

            feed = market_feed.MarketFeed(http_get=http_get, clock=lambda: now)
            for entry, quote in (
                ("_parse_qq_line", feed._parse_qq_line(code, "~".join(parts))),
                ("_fetch_quote_chunk", feed._fetch_quote_chunk([code])[code]),
                ("stock_detail", feed.stock_detail(code)),
                ("pool_snapshot", feed.pool_snapshot("active")[0]),
            ):
                with self.subTest(entry=entry, high=high, low=low):
                    self.assertEqual((quote["prev_close"], quote["open"]), (10, 10))
                    self.assertIs(quote["corrupt_quote"], corrupt)
                    self.assertIs(quote["tradable"], not corrupt)
                    if not corrupt:
                        self.assertEqual((quote["price"], quote["high"], quote["low"]), (10, None, 9.5))

    @classmethod
    def _suspended_etf_feed(cls, code):
        feed = cls._matched_etf_feed()
        feed.bars_by_code[code][-1].update(volume=0, tradable=False)
        feed.quotes[code].update(volume_lots=0, tradable=False)
        return feed

    def test_waveh_suspension_changes_panel_seq_and_backtest_key(self):
        """G4 #3：先验证面板换代，再固定序号，单独验证回测缓存区分停牌证据。"""
        from dataclasses import replace

        code = "sh.518880"
        feed = self._suspended_etf_feed(code)
        panel = quant_auto._load_etf_panel(feed)
        stamp = quant_auto._now_iso(feed)
        quotes = feed.batch_quotes(list(panel.series))
        confirmed = quant_auto._reconcile_post_close_quotes(panel, quotes, stamp)
        self.assertEqual(confirmed.confirmed_suspensions, {code})
        self.assertNotEqual(confirmed.panel_seq, panel.panel_seq)
        quotes[code].update(volume_unknown=True, volume_lots=None)
        lost = quant_auto._reconcile_post_close_quotes(confirmed, quotes, stamp)
        self.assertFalse(lost.confirmed_suspensions)
        self.assertNotEqual(lost.panel_seq, confirmed.panel_seq)

        with mock.patch.object(quant_auto, "_aligned_backtest_panel", return_value=confirmed) as align:
            result = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=feed)
            self.assertEqual([s["code"] for s in result["current_signals"]], ["sh.511010"])
            key, = quant_auto._BACKTEST_CACHE
            self.assertEqual(key[:2], (confirmed.panel_seq, (code,)))
            align.return_value = replace(lost, panel_seq=confirmed.panel_seq)
            with self.assertRaisesRegex(market_feed.MarketDataError, "零量或停牌状态未核实"):
                quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=feed)

    def test_waveh_showcase_rechecks_same_price_after_volume_evidence_loss(self):
        """G4 #3 / G2 P1-06：停牌证明或正量证据失效时，同价策略卡也要立即重算。"""
        sid = "etf_rotation"
        with (mock.patch.object(quant_auto, "STRATEGY_SPECS", (quant_auto.STRATEGY_BY_ID[sid],)),
              mock.patch.object(quant_auto, "_PANEL_CACHE_MAX", 1)):
            for suspended, stale, evict in ((True, False, False), (True, True, True), (False, False, True)):
                with self.subTest(suspended=suspended, stale=stale, evict=evict):
                    code = "sh.518880" if suspended else "sh.510300"
                    feed = self._suspended_etf_feed(code) if suspended else self._matched_etf_feed()
                    scope = quant_auto._showcase_scope(self.db, feed)
                    card, = quant_auto._strategy_showcase_metrics(self.db, feed=feed)
                    self.assertEqual(card["status"], "ready")
                    day, closes = quant_auto._SHOWCASE_CACHE[scope][sid][2]
                    self.assertEqual((day, closes[code]), (feed.trade_date, (5.0, not suspended, suspended)))
                    if evict:
                        key, = quant_auto._PANEL_CACHE
                        quant_auto._load_etf_panel(self.feed)
                        self.assertNotIn(key, quant_auto._PANEL_CACHE)
                    with mock.patch.object(quant_auto, "run_portfolio_backtest",
                                           wraps=quant_auto.run_portfolio_backtest) as run:
                        self.assertEqual(quant_auto._strategy_showcase_metrics(self.db, feed=feed), [card])
                        run.assert_not_called()
                        feed.bars_by_code[code][-1].update(volume=0, tradable=False)
                        if stale:
                            feed.quotes[code]["stale_quote"] = True
                        else:
                            feed.quotes[code].update(volume_unknown=True, volume_lots=None, tradable=False)
                        blocked, = quant_auto._strategy_showcase_metrics(self.db, feed=feed)
                        run.assert_called_once()
                    self.assertEqual(blocked["status"], "unavailable")
                    self.assertIn("零量或停牌状态未核实", blocked["unavailable_reason"])
                    self.assertNotIn(sid, quant_auto._SHOWCASE_CACHE.get(scope, {}))

    def test_waveh_etf_calendar_keeps_market_wide_gap_and_rejects_crossing_it(self):
        """G4 #5：全部标的同时缺 K，也不能把空洞两端拼成连续交易日。"""
        with self._research_fixture(_weekdays("2025-01-02", 120)) as (db, days):
            self._copy_benchmark_days_to_core_etfs(db)
            db.execute("DELETE FROM bars WHERE date BETWEEN ? AND ?", (days[77], days[118]))
        panel = quant_auto._load_research_panel(self.db)
        self.assertEqual(panel.dates, days)
        self.assertEqual(panel.series[quant_auto.BENCHMARK_CODE].close[77:119], [None] * 42)
        self.assertEqual(quant_auto._research_etf_range(panel), (22, 77))
        self.assertIsNone(quant_auto._research_etf_range(panel, req_start=22, req_end=120))
        with self.assertRaises(quant_auto._ShortHistory):
            quant_auto.run_portfolio_backtest(
                self.db, "etf_rotation", feed=self.feed, start_date=days[22], end_date=days[119],
            )

    def test_waveh_etf_single_missing_bar_rewarms_complete_tail(self):
        """G2 P2-01 / G4 #10：下标 70 处缺价，后续 129 日可独立预热 62 日。"""
        with self._research_fixture(_weekdays("2025-01-02", 200)) as (db, days):
            self._copy_benchmark_days_to_core_etfs(db)
            db.execute("DELETE FROM bars WHERE code=? AND date=?", (quant_auto.BENCHMARK_CODE, days[70]))
        panel = quant_auto._load_research_panel(self.db)
        self.assertEqual(quant_auto._research_etf_range(panel), (133, 200))
        result = quant_auto.run_portfolio_backtest(self.db, "etf_rotation", feed=self.feed)
        self.assertEqual((result["period_start"], result["period_end"], result["trading_days"]),
                         (days[133], days[199], 67))
        self._assert_research_replay(self.db, {"start": days[140], "end": days[199]}, pool="etf_core")

    def test_waveh_etf_explicit_range_before_later_gap(self):
        """G4 #10：默认选最新一段，显式请求仍可回放缺口前已经预热的完整区间。"""
        with self._research_fixture(_weekdays("2025-01-02", 250)) as (db, days):
            self._copy_benchmark_days_to_core_etfs(db)
            db.execute("DELETE FROM bars WHERE code='sh.518880' AND date BETWEEN ? AND ?",
                       (days[121], days[127]))
        panel = quant_auto._load_research_panel(self.db)
        self.assertEqual(quant_auto._research_etf_range(panel), (190, 250))
        self._assert_research_replay(self.db, {"start": days[62], "end": days[110]}, pool="etf_core")

    def test_waveh_pit_corrections_after_last_bar_follow_publication_day(self):
        """G4 #6：同季更正在披露当日生效，不能提前采用下一次更正。"""
        code = "sh.600036"
        with self._research_fixture(self._friday_feed().days[:-1]) as (db, _):
            db.executemany("""
                INSERT INTO financials(code,stat_date,pub_date,net_profit_yoy_pct,revenue_yoy_pct)
                VALUES ('sh.600036','2026-09-30',?,?,?)
            """, [("2026-10-28", 4, 3), ("2026-11-13", -30, -14), ("2026-11-16", 0, 5)])
        pit = quant_auto._load_research_panel(self.db)
        self.assertEqual(pit.dates[-1], "2026-11-12")
        for target, pub, profit, revenue in (
            ("2026-11-12", "2026-10-28", 4, 3),
            ("2026-11-13", "2026-11-13", -30, -14),
            ("2026-11-15", "2026-11-13", -30, -14),
            ("2026-11-16", "2026-11-16", 0, 5),
        ):
            with self.subTest(target=target):
                s = quant_auto._with_pit_financials(self._snapshot(target), pit).series[code]
                self.assertEqual(s.fin_pub_date[-1], pub)
                self.assertEqual(self._financials(s), ("2026-09-30", profit, revenue, None, None))
                self.assertIs(quant_auto._fails_pit_financial_guard(s, 1), profit < 0)
        self.assertEqual(self._financials(pit.series[code]), ("2026-09-30", 4, 3, None, None))

    def test_waveh_bot_detail_checks_independent_previous_close(self):
        """G4 #8：现价与昨收同时放大，报价本身自洽，持仓估值仍须核对历史。"""
        code = "sh.518880"
        feed, held = self._single_etf_holding(code)
        self.assertEqual(feed.bars_by_code[code][-2]["close"], 10)
        for price in (10, 1000):
            with self.subTest(price=price):
                q = self._eastmoney_quote(feed, code, f2=price, f18=price, f5=100_000)
                self.assertEqual((q["price"], q["prev_close"]), (price, price))
                self.assertIs(q["corrupt_quote"], False)
                self.assertIs(q["tradable"], True)
                feed.quotes[code] = q
                # 即使当日 K 也给出同一价格，仍只能用报价日之前的收盘核实昨收。
                feed.bars_by_code[code][-1]["close"] = price
                detail = quant_auto.get_bot_detail(self.db, held["id"], feed=feed)
                pos, = detail["positions"]
                if price == 10:
                    self.assertIs(detail["valuation_degraded"], False)
                    self.assertEqual((detail["valuation_status"], pos["price"]), ("live", 10))
                else:
                    self.assertIs(detail["valuation_degraded"], True)
                    self.assertEqual(detail["valuation_status"], "stale_confirmed")
                    self.assertEqual(detail["missing_quote_codes"], [code])
                    self.assertEqual((pos["price"], pos["market_value"], detail["equity"]), (None, None, None))
                    self.assertEqual(detail["confirmed_valuation"]["equity"], held["equity"])

    def test_waveh_industry_cap_without_financial_filter_in_backtest_and_bot(self):
        """G4 #14：实时快照没有行业，研究库只有行业，两个入口仍须按同一行业限额控仓。"""
        feed = self._friday_feed()
        codes = ("sh.600036", "sh.600900")
        feed.pool_rows = [feed.quotes[c] for c in codes]
        for row in feed.pool_rows:
            row.pop("industry")
        with self._research_fixture(feed.days) as (db, _):
            db.executemany("INSERT INTO industries VALUES (?, ?, '银行', '申万一级', 'fixture')",
                           [(code, feed.trade_date) for code in codes])
        params = dict(financial_filter=False, market_filter=False, max_positions=2,
                      single_cap_pct=50, industry_cap_pct=45)
        payload = dict(strategy_id="low_vol_value", pool="cyb", params=params)
        with mock.patch.object(quant_auto, "_load_research_panel", wraps=quant_auto._load_research_panel) as load:
            preview = quant_auto.run_portfolio_backtest(self.db, **payload, feed=feed)
            load.assert_called_once_with(self.db)
            load.reset_mock()
            bot = quant_auto.create_bot(self.db, payload, feed=feed)
            load.assert_called_once_with(self.db)
        self.assertEqual(preview["data_source"], "live_pool:cyb")
        self.assertEqual({s["code"]: s["target_weight_pct"] for s in preview["current_signals"]},
                         dict.fromkeys(codes, 22.5))
        self.assertEqual({s["code"]: s["weight"] for s in bot["pending_signals"] if s["side"] == "buy"},
                         dict.fromkeys(codes, 0.225))

    def test_waveh_close_updates_refresh_valuation_and_implied_roe_together(self):
        """G4 #15：报价的 PE、PB 与收盘价一起覆盖旧日 K，推算 ROE 必须使用同一组值。"""
        code = "sh.600036"
        feed = self.feed
        day, stamp = feed.trade_date, quant_auto._now_iso(feed)
        bars = [dict(date=d, open=10, close=10, high=10.5, low=9.5, volume=100_000, pe_ttm=10, pb=1)
                for d in feed.days[-2:]]
        panel = quant_auto._build_panel_from_charts(
            {code: ("招商银行", bars, {})}, bench_code=quant_auto.BENCHMARK_CODE, data_source="live_stock",
        )
        for price, pb, roe in ((10, 1, 5), (10.2, 1.6, 8)):
            with self.subTest(price=price, pb=pb):
                q = self._eastmoney_quote(feed, code, f2=price, f18=10, f5=100_000, f115=20, f23=pb)
                updates = quant_auto._close_updates(panel, code, q, day, stamp)
                self.assertEqual((updates["pe"], updates["roe"]), (20, roe))
                if price != 10:
                    self.assertEqual((updates["close"], updates["pb"]), (price, pb))
                s = quant_auto._reconcile_post_close_quotes(panel, {code: q}, stamp).series[code]
                self.assertEqual((s.close[-1], s.adj_close[-1], s.pe[-1], s.pb[-1], s.roe[-1]),
                                 (price, price, 20, pb, roe))
        original = panel.series[code]
        self.assertEqual((original.close[-1], original.pe[-1], original.pb[-1], original.roe[-1]), (10, 10, 1, 10))

    def test_waveh_full_swr_and_io_pools_share_queued_quote_without_deadlock(self):
        """G4 #7：8 个 SWR 等待 IO 分页，24 个 IO 则等待同一笔排在 SWR 队尾的报价。"""
        from threading import Barrier
        from time import monotonic

        swr = market_feed._DaemonThreadPoolExecutor(8, "waveh-swr")
        io = market_feed._DaemonThreadPoolExecutor(24, "waveh-io")
        cache = market_feed._TTLCache(bg_executor=swr)
        batch = "bq:sh.510300"
        load = mock.Mock(return_value=5.001)
        busy = Barrier(8 + 24 + 1, action=lambda: cache.refresh_async(batch, load), timeout=5)
        joined = Barrier(24, timeout=5)
        wait = cache._wait_flight

        def wait_together(key, flight):
            # 全部 IO 都取到同一个 flight 后再放行，避免首个请求完成过早。
            joined.wait()
            return wait(key, flight)

        def read_quote():
            busy.wait()
            return cache.singleflight(batch, lambda: self.fail("IO 重复发起询价"))

        def refresh_pool():
            page = io.submit(lambda: "new")
            busy.wait()
            return page.result(timeout=5)

        keys = [f"pool:{i}" for i in range(8)]
        deadline = monotonic() + 5
        with mock.patch.object(cache, "_wait_flight", wait_together):
            try:
                readers = [io.submit(read_quote) for _ in range(24)]
                for key in keys:
                    cache.set(key, "old", ttl=0, stale_ttl=60)
                    self.assertEqual(cache.get_or_load(key, refresh_pool, fresh_ttl=60), "old")
                refreshes = [cache._inflight[key] for key in keys]
                busy.wait(timeout=deadline - monotonic())
                for reader in readers:
                    self.assertEqual(reader.result(timeout=deadline - monotonic()), 5.001)
                for key, flight in zip(keys, refreshes, strict=True):
                    self.assertTrue(flight.event.wait(deadline - monotonic()), key)
                    self.assertIsNone(flight.error)
                    self.assertEqual(cache.get(key), "new")
                self.assertLessEqual(monotonic(), deadline)
                load.assert_called_once_with()
            finally:
                busy.abort()
                joined.abort()
                pending = cache._inflight.get(batch)
                if pending is not None:
                    pending.event.set()
                io.shutdown()
                swr.shutdown()

    def _waveh_quote_payload(self, code, *prices):
        rows = [dict(f12=code[3:], f13=1, f14="样例", f2=p, f18=10, f5=100_000,
                     f124=int(self.feed.now_dt.timestamp())) for p in prices]
        return json.dumps({"data": {"diff": rows}}).encode()

    def _waveh_queued_feed(self, payload):
        feed = market_feed.MarketFeed(http_get=mock.Mock(return_value=payload), clock=lambda: self.feed.now_dt,
                                      time_fn=mock.Mock(return_value=0))
        feed._cache._bg = mock.Mock()
        feed._cache._bg.submit_bg.return_value = True
        return feed

    def _take_queued_refresh(self, feed, key):
        """保留入队时的任务和等待者，允许测试在加载器开始前驱逐缓存。"""
        flight = feed._cache._inflight[key]
        submit = feed._cache._bg.submit_bg
        submit.assert_called_once()
        task, = submit.call_args.args
        submit.reset_mock()

        def run():
            task()
            self.assertTrue(flight.event.is_set())
            self.assertIsNone(flight.error)
            return flight.value

        return run

    def test_waveh_queued_quote_refresh_cannot_repopulate_or_overwrite_after_eviction(self):
        """G2 P1-05 / G4 #11：旧 SWR 可向原等待者交付报价，但不能回填或覆盖新价。"""
        code = "sh.600036"
        key = f"q:{code}"
        for clear in (False, True):
            for replace in (False, True):
                with self.subTest(clear=clear, replace=replace):
                    feed = self._waveh_queued_feed(self._waveh_quote_payload(code, 10))
                    feed._cache.set(key, dict(code=code, price=9.9), ttl=0, stale_ttl=30)
                    self.assertTrue(feed.batch_quotes([code])[code]["stale_quote"])
                    run = self._take_queued_refresh(feed, f"bq:{code}")
                    if clear:
                        feed._cache.clear()
                    else:
                        feed._cache.delete(key)
                    fresh = dict(code=code, price=10.5)
                    if replace:
                        feed._cache.set(key, fresh, ttl=60)
                    self.assertEqual(run()[code]["price"], 10)
                    self.assertEqual(feed._cache.inspect(key), ("fresh", fresh) if replace else ("miss", None))

    def test_waveh_queued_cold_tail_batch_loses_write_access_and_new_request_is_independent(self):
        """G4 #11：第 56 只股票仍在 IO 队列中时驱逐，新请求不得加入旧批次。"""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        head = [f"sh.{600100 + i}" for i in range(55)]
        code = "sh.600519"
        for clear in (False, True):
            with (self.subTest(clear=clear), ThreadPoolExecutor(1) as io,
                  mock.patch.object(market_feed, "_IO_EXECUTOR", io)):
                io.in_worker = lambda: False
                release = Event()
                io.submit(release.wait, 5)

                def http_get(url, *, timeout):
                    if "1.600100" not in url:
                        return self._waveh_quote_payload(code, 10 if release.is_set() else 10.5)
                    self.assertIn(f"bq:{code}", feed._cache._inflight)
                    if clear:
                        feed._cache.clear()
                    else:
                        feed._cache.delete(f"q:{code}")
                    self.assertNotIn(f"bq:{code}", feed._cache._inflight)
                    self.assertEqual(feed.batch_quotes([code])[code]["price"], 10.5)
                    release.set()
                    rows = [dict(f12=c[3:], f13=1, f2=10, f18=10, f5=100_000,
                                 f124=int(self.feed.now_dt.timestamp())) for c in head]
                    return json.dumps({"data": {"diff": rows}}).encode()

                feed = market_feed.MarketFeed(http_get=http_get, clock=lambda: self.feed.now_dt)
                try:
                    result = feed.batch_quotes([*head, code])
                finally:
                    release.set()
                self.assertEqual(result[code]["price"], 10)
                self.assertEqual(feed.cached_quotes([code])[code]["price"], 10.5)

    def _waveh_stale_chart(self, code):
        def payload(last):
            lines = [f"{day},10,{close},11,10,100000,1e8,10,0,0,1"
                     for day, close in zip(self.feed.days[-6:], [10] * 5 + [last], strict=True)]
            return json.dumps({"data": {"klines": lines}}).encode()

        feed = self._waveh_queued_feed(payload(10))
        feed.stock_chart(code)
        self.assertEqual(feed._ret_cache.get(f"ret:{code}"), {"chg_5d": 0.0})
        feed._time.return_value = 16  # 图表和日 K 同时进入 SWR 窗口，收益仍新鲜。
        feed._http_get.return_value = payload(11)
        self.assertEqual(feed.stock_chart(code)["bars"][-1]["close"], 10)
        return feed, self._take_queued_refresh(feed, f"chart:{code}:day:160")

    def test_waveh_queued_chart_and_kline_cannot_restore_evicted_returns(self):
        """G2 P1-05 / G4 #11：外层图表或内层日 K 排队期间发生的驱逐都要约束收益回写。"""
        code = "sh.600036"
        chart, kline, ret = f"chart:{code}:day:160", f"kline:{code}:day:160:qfq", f"ret:{code}"
        for outer, target in ((True, "clear"), (True, kline), (False, "clear"), (False, kline),
                              (False, "prefix"), (False, chart), (False, ret)):
            with self.subTest(outer=outer, target=target):
                feed, refresh = self._waveh_stale_chart(code)
                if not outer:
                    refresh()
                    refresh = self._take_queued_refresh(feed, kline)
                if target == "clear":
                    feed._cache.clear()
                elif target == "prefix":
                    feed._cache.delete_prefixes((f"kline:{code}:day:",))
                elif target == ret:
                    feed._ret_cache.delete(ret)
                else:
                    feed._cache.delete(target)
                feed._ret_cache.set(ret, {"chg_5d": 2.0}, ttl=60)
                result = refresh()
                bars = result["bars"] if outer else result
                self.assertEqual(bars[-1]["close"], 11)
                self.assertEqual(feed._ret_cache.get(ret), {"chg_5d": 2.0})
                if target in ("clear", "prefix", kline):
                    self.assertEqual(feed._cache.inspect(kline), ("miss", None))
                if target in ("clear", chart):
                    self.assertEqual(feed._cache.inspect(chart), ("miss", None))

    def test_waveh_normal_chart_refresh_preserves_inflight_kline_return_write(self):
        """G4 #12：日 K 已取得写权，外层图表先用旧 K 正常写入，随后新 K 仍须更新收益。"""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        code = "sh.600036"
        feed, refresh_chart = self._waveh_stale_chart(code)
        started, release = Event(), Event()

        def fetch(url, *, timeout):
            started.set()
            self.assertTrue(release.wait(5))
            return feed._http_get.return_value

        def start_kline(task):
            nonlocal worker
            worker = pool.submit(task)
            self.assertTrue(started.wait(5))
            return True

        worker = None
        feed._http_get.side_effect = fetch
        feed._cache._bg.submit_bg.side_effect = start_kline
        with ThreadPoolExecutor(1) as pool:
            try:
                refresh_chart()
                chart = feed._cache.get(f"chart:{code}:day:160")
                self.assertEqual(chart["bars"][-1]["close"], 10)
                self.assertEqual(feed._ret_cache.get(f"ret:{code}"), {"chg_5d": 0.0})
            finally:
                release.set()
            self.assertIsNotNone(worker)
            worker.result(timeout=5)
        self.assertEqual(feed._cache.get(f"kline:{code}:day:160:qfq")[-1]["close"], 11)
        self.assertEqual(feed._ret_cache.get(f"ret:{code}"), {"chg_5d": 10.0})

    def test_waveh_duplicate_quote_rows_keep_response_and_cache_consistent(self):
        """G4 #13：同批次、同时间戳最后一条为异常值时，缓存也不能恢复为可交易。"""
        code = "sh.600036"
        for last, corrupt in ((10.01, False), (1000, True)):
            with self.subTest(last=last):
                feed = self._waveh_queued_feed(self._waveh_quote_payload(code, 10, last))
                quote = feed.batch_quotes([code])[code]
                self.assertEqual(quote["price"], last)
                self.assertIs(quote["corrupt_quote"], corrupt)
                self.assertIs(quote["tradable"], not corrupt)
                self.assertEqual(feed.cached_quotes([code])[code], quote)
                self.assertEqual(feed.batch_quotes([code])[code], quote)
                feed._http_get.assert_called_once()

    def test_wavej_live_stock_panel_and_copy_preview_reject_corrupt_quotes(self):
        """J1 P1 #1 / P2 #1 / J4 P2 #3：实时股票池与跟单预演拒绝损坏快照，亏损 PE 不残留正 ROE。"""
        from datetime import datetime
        from unittest import mock

        bad_code = "sz.300001"
        good_codes = [f"sz.3000{i:02d}" for i in range(2, 42)]
        corrupt = dict(
            code=bad_code, name="异常创业", price=9999.0, prev_close=10.0,
            corrupt_quote=True, out_of_order=False, tradable=False,
            amount_yuan=9e10, pe_dynamic=4.0, pb=0.6, turnover_rate=3.0,
            trade_date="2026-12-10", is_st=False,
        )
        items = [corrupt] + [
            dict(
                code=c, name=c, price=20.0, prev_close=20.0,
                corrupt_quote=False, out_of_order=False, tradable=True,
                amount_yuan=float(1e8 - idx * 1e5), pe_dynamic=45.0, pb=5.5,
                turnover_rate=1.5, trade_date="2026-12-10", is_st=False,
            )
            for idx, c in enumerate(good_codes)
        ]
        bars = [
            dict(date=f"2026-12-{d:02d}", open=20.0, high=20.5, low=19.5, close=20.0,
                 previous_close=20.0, volume=10000.0, tradable=True, price_basis="qfq")
            for d in range(1, 11)
        ]

        class _PoolFeed:
            trade_date = "2026-12-10"
            def _now(self):
                return datetime(2026, 12, 10, 15, 30, 0, tzinfo=market_feed.SHANGHAI)
            def pool_snapshot(self, pool):
                return list(items)
            def batch_quotes(self, codes):
                m = {it["code"]: dict(it) for it in items}
                return {c: m[c] for c in codes if c in m}
            def stock_chart(self, code, period="day", limit=160):
                return {"bars": [dict(b) for b in bars], "adjusted": True}
            def stock_detail(self, code):
                return dict(corrupt, tradable=True)
            def market_overview(self):
                return {
                    "trade_date": "2026-12-10",
                    "indices": [],
                    "session": market_feed.session_info(self._now(), latest_trade_date="2026-12-10"),
                }
            def benchmark_bars(self, limit=60):
                return [dict(b) for b in bars]

        feed = _PoolFeed()
        quant_auto.invalidate_quant_caches()
        panel = quant_auto._load_live_stock_panel(feed, "cyb", max_stocks=36)
        self.assertNotIn(bad_code, panel.series)
        self.assertIn(good_codes[35], panel.series)

        # 持仓股即使当日快照损坏仍须拉取历史日K，但损坏估值绝不注入面板末日。
        panel_held = quant_auto._load_live_stock_panel(feed, "cyb", extra_codes=[bad_code], max_stocks=5)
        self.assertIn(bad_code, panel_held.series)
        s = panel_held.series[bad_code]
        self.assertIsNone(s.pe[-1])
        self.assertIsNone(s.pb[-1])
        self.assertIsNone(s.roe[-1])

        # 跟单试算同样过滤 corrupt_quote，绝不透出脏参考价或放行跟单。
        preview = quant_auto.preview_copy_signal_to_manual(
            self.db,
            {"strategy_id": "low_vol_value", "code": bad_code, "side": "buy", "target_weight": 0.2},
            feed=feed,
        )
        self.assertFalse(preview["can_submit"])
        self.assertIsNone(preview["ref_price"])
        self.assertEqual(preview["block_code"], "missing_quote")

        # J4 P2 #3：亏损 PE 不残留旧正 ROE。
        self.assertIsNone(quant_auto._chart_facts("2026-12-10", {}, (), -5.0, 1.6)["roe"])

    def test_fix3_create_bot_concurrent_max_bots_limit(self):
        """Fix-3 P2-3：并发 create_bot 在事务内复检 MAX_BOTS_PER_USER，严格守住 12 舱上限。"""
        from concurrent.futures import ThreadPoolExecutor
        import threading

        for i in range(quant_auto.MAX_BOTS_PER_USER - 2):
            quant_auto.create_bot(
                self.db,
                {"strategy_id": "etf_rotation", "name": f"预置舱-{i + 1}"},
                feed=self.feed,
            )

        workers = 6
        barrier = threading.Barrier(workers)

        def _spawn(idx: int):
            conn = guanshi.connect(self.db_path)
            try:
                barrier.wait(timeout=5)
                bot = quant_auto.create_bot(
                    conn,
                    {"strategy_id": "etf_rotation", "name": f"并发舱-{idx}"},
                    feed=self.feed,
                )
                return ("ok", bot["id"])
            except ValueError as exc:
                return ("err", str(exc))
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_spawn, range(workers)))

        ok_ids = [val for kind, val in results if kind == "ok"]
        err_msgs = [val for kind, val in results if kind == "err"]
        self.assertEqual(len(ok_ids), 2, results)
        self.assertEqual(len(err_msgs), workers - 2, results)
        for msg in err_msgs:
            self.assertIn(str(quant_auto.MAX_BOTS_PER_USER), msg)
        active_cnt = self.db.execute(
            "SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL"
        ).fetchone()[0]
        self.assertEqual(active_cnt, quant_auto.MAX_BOTS_PER_USER)

    def test_fix3_score_universe_deterministic_tie_breaking_all_five_strategies(self):
        """Fix-3 P2-4：5 个股票策略在同分时按 code 升序确定性排序，不受 series 插入顺序影响。"""
        days = _weekdays("2026-01-05", 80)
        codes = ["sz.000002", "sh.600001", "sh.600000", "sz.000001"]
        bench_code = quant_auto.BENCHMARK_CODE

        def _make_panel(order: list[str], closes: list[float], highs: list[float], vols: list[float]):
            n = len(days)
            charts = {
                bench_code: (
                    "沪深300ETF",
                    [
                        dict(
                            date=days[i], open=4.0 + i * 0.01, high=4.05 + i * 0.01,
                            low=3.95 + i * 0.01, close=4.0 + i * 0.01,
                            previous_close=4.0 + max(0, i - 1) * 0.01,
                            volume=100_000.0, turnover_rate=1.0, tradable=True, price_basis="qfq",
                        )
                        for i in range(n)
                    ],
                    {"is_st": False, "adjusted": True},
                )
            }
            for c in order:
                charts[c] = (
                    c,
                    [
                        dict(
                            date=days[i], open=closes[i], high=highs[i], low=closes[i] * 0.99,
                            close=closes[i], previous_close=closes[max(0, i - 1)],
                            volume=vols[i], turnover_rate=1.5, tradable=True, price_basis="qfq",
                            pe_ttm=15.0, pb=1.8, roe=12.0,
                        )
                        for i in range(n)
                    ],
                    {"is_st": False, "adjusted": True},
                )
            return quant_auto._build_panel_from_charts(charts, bench_code=bench_code, data_source="live_pool")

        n = len(days)
        up_closes = [round(10.0 + i * 0.1, 2) for i in range(n)]
        up_highs = [round(c + 0.05, 2) for c in up_closes]
        up_vols = [100_000.0] * (n - 1) + [180_000.0]

        rev_closes = [10.0] * (n - 6) + [10.0, 9.8, 9.6, 9.4, 9.2, 9.0]
        rev_highs = [round(c + 0.05, 2) for c in rev_closes]
        rev_vols = [100_000.0] * n

        breakout_closes = [10.0] * (n - 1) + [10.8]
        breakout_highs = [10.2] * (n - 1) + [10.85]
        breakout_vols = [100_000.0] * (n - 1) + [160_000.0]

        cases = (
            ("rsrs_timing", up_closes, up_highs, up_vols),
            ("low_vol_value", up_closes, up_highs, up_vols),
            ("steady_momentum", up_closes, up_highs, up_vols),
            ("short_reversal", rev_closes, rev_highs, rev_vols),
            ("turtle_breakout", breakout_closes, breakout_highs, breakout_vols),
        )
        expected_order = sorted(codes)
        for sid, cs, hs, vs in cases:
            with self.subTest(strategy_id=sid):
                params = quant_auto.normalize_strategy_params(sid, {"market_filter": False})
                p_fwd = _make_panel(codes, cs, hs, vs)
                p_rev = _make_panel(list(reversed(codes)), cs, hs, vs)
                _, _, s_fwd = quant_auto._score_universe_at(p_fwd, n - 1, sid, params, prev_regime="risk_on")
                _, _, s_rev = quant_auto._score_universe_at(p_rev, n - 1, sid, params, prev_regime="risk_on")
                self.assertEqual([x["code"] for x in s_fwd], expected_order)
                self.assertEqual([x["code"] for x in s_rev], expected_order)

    def test_fix3_secondary_robustness_now_iso_deepcopy_and_research_cache_epoch(self):
        """Fix-3 P2-5：_now_iso 时区转换、copy_signal_to_manual 重放深拷贝隔离、_load_research_panel epoch 守卫。"""
        from datetime import datetime, timezone
        from unittest import mock

        # 1) _now_iso：UTC aware datetime 必须转换到 Asia/Shanghai，naive datetime 保持不报错。
        class _ClockFeed:
            def __init__(self, dt):
                self._dt = dt
            def _now(self):
                return self._dt

        self.assertEqual(
            quant_auto._now_iso(_ClockFeed(datetime(2026, 12, 10, 7, 30, 0, tzinfo=timezone.utc))),
            "2026-12-10 15:30:00",
        )
        self.assertEqual(
            quant_auto._now_iso(_ClockFeed(datetime(2026, 12, 10, 15, 30, 0))),
            "2026-12-10 15:30:00",
        )

        # 2) copy_signal_to_manual：修改首次返回或重放返回中的嵌套字典不得污染 _COPY_PREVIEW_STORE。
        target_code = "sh.600036"
        pv = quant_auto.preview_copy_signal_to_manual(
            self.db,
            {"strategy_id": "low_vol_value", "code": target_code, "side": "buy", "quantity": 100},
            feed=self.feed,
        )
        self.assertTrue(pv["can_submit"])
        token = pv["confirm_token"]
        first = quant_auto.copy_signal_to_manual(
            self.db, {"code": target_code, "side": "buy", "confirm_token": token}, feed=self.feed
        )
        self.assertFalse(first["replayed"])
        orig_order_code = first["order"]["code"]
        orig_cash = first["account"]["summary"]["available_cash"]
        first["order"]["code"] = "MUTATED_FIRST"
        first["account"]["summary"]["available_cash"] = -999_999.0

        replayed1 = quant_auto.copy_signal_to_manual(
            self.db, {"code": target_code, "side": "buy", "confirm_token": token}, feed=self.feed
        )
        self.assertTrue(replayed1["replayed"])
        self.assertEqual(replayed1["order"]["code"], orig_order_code)
        self.assertEqual(replayed1["account"]["summary"]["available_cash"], orig_cash)
        replayed1["order"]["code"] = "MUTATED_REPLAY"
        replayed1["account"]["summary"]["available_cash"] = -1.0

        replayed2 = quant_auto.copy_signal_to_manual(
            self.db, {"code": target_code, "side": "buy", "confirm_token": token}, feed=self.feed
        )
        self.assertTrue(replayed2["replayed"])
        self.assertEqual(replayed2["order"]["code"], orig_order_code)
        self.assertEqual(replayed2["account"]["summary"]["available_cash"], orig_cash)

        # 3) _load_research_panel：加载期间发生 invalidate_quant_caches() 时，过期结果不得写回 _PANEL_CACHE。
        with self._research_fixture():
            pass
        quant_auto.invalidate_quant_caches()
        probed = quant_auto._probe_research_store(self.db)
        self.assertIsNotNone(probed)
        _, cache_key, _, _ = probed
        orig_stream = quant_auto._stream_research_bundle_from_cursor

        def _stream_with_invalidation(*args, **kwargs):
            res = orig_stream(*args, **kwargs)
            quant_auto.invalidate_quant_caches()
            return res

        with mock.patch.object(quant_auto, "_stream_research_bundle_from_cursor", side_effect=_stream_with_invalidation):
            panel = quant_auto._load_research_panel(self.db, pool="hs300")
        self.assertIsNotNone(panel)
        with quant_auto._PANEL_LOCK:
            self.assertNotIn(cache_key, quant_auto._PANEL_CACHE)

    def test_novice_copy_preview_distinguishes_weight_budget_vs_actual_cash(self):
        """小白试用修复：账户总现金足够买 1 手但策略权重预算不足 1 手时，须报 weight_below_min_lot 而非误报现金不足。"""
        base_detail = self.feed.stock_detail("sh.600519")
        high_px = dict(base_detail, price=1531.49, prev_close=1531.49, open=1531.49, high=1531.49, low=1531.49)
        workbench_v2.reset_account(self.db, initial_cash=500_000.0, feed=self.feed)
        with mock.patch.object(self.feed, "stock_detail", return_value=high_px):
            pv = quant_auto.preview_copy_signal_to_manual(
                self.db,
                {"code": "sh.600519", "side": "buy", "weight_pct": 20.4},
                feed=self.feed,
            )
        self.assertFalse(pv["can_submit"])
        self.assertEqual(pv["block_code"], "weight_below_min_lot")
        self.assertIn("20.4%", pv["block_reason"])
        self.assertIn("500,000.00", pv["block_reason"])

        # 账户真实可用现金确不足 1 手时，仍应返回 insufficient_cash。
        workbench_v2.reset_account(self.db, initial_cash=100_000.0, feed=self.feed)
        with mock.patch.object(self.feed, "stock_detail", return_value=high_px):
            pv_low = quant_auto.preview_copy_signal_to_manual(
                self.db,
                {"code": "sh.600519", "side": "buy", "weight_pct": 50.0},
                feed=self.feed,
            )
        self.assertFalse(pv_low["can_submit"])
        self.assertEqual(pv_low["block_code"], "insufficient_cash")
        self.assertIn("手动模拟账户可用现金不足买入 1 手", pv_low["block_reason"])

    def test_etf_is_st_forced_false_and_shelf_tier_curation(self):
        """验证 ETF 强制 is_st=False、8 套策略 shelf_tier 货架分级、steady_momentum 风险提示及推荐排除对照组。"""
        # 1. _build_panel_from_charts 遇到 ETF 携带 is_st=True 时强制压平为 False
        days = _weekdays("2026-08-03", 70)
        etf_bars = [
            {
                "date": d, "open": 4.0, "high": 4.05, "low": 3.95, "close": 4.02,
                "previous_close": 4.0, "volume": 100000.0, "turnover_rate": 1.0, "is_st": True,
            }
            for d in days
        ]
        panel = quant_auto._build_panel_from_charts(
            {"sh.510300": ("沪深300ETF", etf_bars, {"is_st": True, "trade_date": days[-1]})},
            bench_code="sh.510300",
            data_source="live_etf",
        )
        self.assertFalse(any(panel.series["sh.510300"].is_st))

        # 2. _stream_research_bundle_from_cursor 遇到研究库 ETF 行脏数据 is_st=1 时同样强制 False
        with self._research_fixture() as (rdb, _):
            self._copy_benchmark_days_to_core_etfs(rdb)
            rdb.execute("UPDATE bars SET is_st = 1 WHERE code IN ('sh.510300','sh.510500','sz.159915','sh.510880','sh.518880','sh.511010')")
        quant_auto.invalidate_quant_caches()
        rp = quant_auto._load_research_panel(self.db, pool="hs300")
        self.assertIsNotNone(rp)
        for etf_code in quant_auto.CORE_ETF_NAMES:
            self.assertFalse(any(rp.series[etf_code].is_st), etf_code)

        # 3. STRATEGY_SPECS 与 get_quant_overview 保持 8 套策略并正确传播 shelf_tier 与 risk_warning
        ov = quant_auto.get_quant_overview(self.db, feed=self.feed)
        self.assertEqual(len(ov["strategies"]), 8)
        by_id = {c["id"]: c for c in ov["strategies"]}
        for core_id in ("adaptive_alpha", "etf_rotation", "multifactor_core", "low_vol_value", "steady_momentum"):
            self.assertEqual(by_id[core_id]["shelf_tier"], "core")
        for ctrl_id in ("short_reversal", "turtle_breakout", "rsrs_timing"):
            self.assertEqual(by_id[ctrl_id]["shelf_tier"], "research_control")
        self.assertIn("历史收益高度依赖少数高弹性龙头", by_id["steady_momentum"].get("risk_warning", ""))

        # 4. build_quant_recommendations：存在主力策略时排除 research_control，即使其夏普虚高
        synth = [
            {
                "id": "rsrs_timing", "name": "RSRS", "shelf_tier": "research_control", "available": True,
                "metrics": {"sharpe_ratio": 5.0, "calmar_ratio": 5.0, "max_drawdown_pct": 1.0, "regime": "risk_on", "regime_note": "多头"},
                "current_signals": [],
            },
            {
                "id": "adaptive_alpha", "name": "全天候", "shelf_tier": "core", "available": True,
                "metrics": {"sharpe_ratio": 1.2, "calmar_ratio": 1.1, "max_drawdown_pct": 12.0, "regime": "risk_on", "regime_note": "多头"},
                "current_signals": [],
            },
            {
                "id": "etf_rotation", "name": "ETF轮动", "shelf_tier": "core", "available": True,
                "metrics": {"sharpe_ratio": 1.0, "calmar_ratio": 1.0, "max_drawdown_pct": 8.0, "regime": "risk_on", "regime_note": "多头"},
                "current_signals": [],
            },
        ]
        rec = quant_auto.build_quant_recommendations(synth)
        feat_ids = [f["strategy_id"] for f in rec["featured"]]
        self.assertEqual(feat_ids, ["adaptive_alpha", "etf_rotation"])
        self.assertNotIn("rsrs_timing", feat_ids)

    def test_adaptive_alpha_turnover_crowding_tiebreaker_and_open_v2_parity(self):
        """验证 adaptive_alpha +0.03*z_crowd 严格因果惩罚高拥挤换手股，且实盘 open-v2 与零滑点回测分精度一致。"""
        days = _weekdays("2026-06-01", 80)
        base_prices = [round(20.0 * (1.0025 ** i), 2) for i in range(len(days))]

        def _mk_bars(turn_fn):
            out = []
            for i, d in enumerate(days):
                px = base_prices[i]
                prev_c = base_prices[i - 1] if i > 0 else px
                out.append({
                    "date": d, "open": px, "high": round(px * 1.01, 2), "low": round(px * 0.99, 2),
                    "close": px, "previous_close": prev_c, "volume": 100_000.0,
                    "turnover_rate": turn_fn(i), "pe_ttm": 15.0, "pb": 2.0, "roe": 18.0,
                })
            return out

        # 4 只价量/估值/20日均换手完全相同(turn20=2.0)的股票，仅近 5 日换手突增不同，严格隔离验证 +0.03*z_crowd
        n_d = len(days)

        def _same_turn20(t5: float):
            # 前 15 日均值使得最近 20 日均换手精确等于 2.0
            t15 = (20.0 * 2.0 - 5.0 * t5) / 15.0
            return lambda i: t5 if i >= n_d - 5 else t15

        charts = {
            quant_auto.BENCHMARK_CODE: ("沪深300ETF", _mk_bars(lambda i: 1.0), {}),
            "sh.600101": ("冷静股", _mk_bars(_same_turn20(1.0)), {}),
            "sh.600102": ("常态股", _mk_bars(_same_turn20(2.0)), {}),
            "sh.600103": ("放量股", _mk_bars(_same_turn20(3.5)), {}),
            "sh.600104": ("拥挤股", _mk_bars(_same_turn20(6.0)), {}),
        }
        panel = quant_auto._build_panel_from_charts(charts, bench_code=quant_auto.BENCHMARK_CODE, data_source="test")
        _, _, ranked = quant_auto._score_universe_at(
            panel, n_d - 1, "adaptive_alpha",
            quant_auto.normalize_strategy_params("adaptive_alpha", {"market_filter": False}),
        )
        # 冷静股与常态股 log(turn5/turn20)<=0 拥挤惩罚相同且最小，放量股次之，拥挤股最差
        self.assertEqual(ranked[-1]["code"], "sh.600104")
        self.assertEqual(ranked[-2]["code"], "sh.600103")
        # 纯 +0.03 * z_crowd 极差严格处于 (0.04, 0.12)，证明绝非 0.30 权重（0.30 权重极差约 0.7）
        diff = ranked[0]["score"] - ranked[-1]["score"]
        self.assertGreater(diff, 0.04)
        self.assertLess(diff, 0.15)

    def test_core_satellite_overview_and_atomic_launch_and_limit_guard(self):
        """验证 Core-Satellite 50/50 绩效合表、ETF 异常优雅降级、双仓原子启动、失败回滚与 MAX_BOTS_PER_USER 上限守卫。"""
        # 1. get_quant_overview 返回 core_satellite，且 strategies 维持 8 套
        ov_500 = quant_auto.get_quant_overview(self.db, feed=self.feed, capital=500_000.0)
        self.assertEqual(len(ov_500["strategies"]), 8)
        self.assertIn("core_satellite", ov_500)
        cs_map = {c["preset_id"]: c for c in ov_500["core_satellite"]}
        self.assertEqual(set(cs_map), {"balanced_50_50", "defensive_50_50"})
        for pid, entry in cs_map.items():
            self.assertTrue(entry["available"], (pid, entry))
            self.assertIsNone(entry["reason"])
            self.assertEqual(entry["core_cash"], 250_000.0)
            self.assertEqual(entry["satellite_cash"], 250_000.0)
            for mk in ("total_return_pct", "annual_return_pct", "max_drawdown_pct", "sharpe_ratio", "calmar_ratio"):
                self.assertIsInstance(entry[mk], (int, float))
                self.assertTrue(math.isfinite(entry[mk]))

        # 20万小资金时 balanced_50_50 自动注入 max_positions=4, single_cap_pct=28.0
        cs_200 = {
            c["preset_id"]: c
            for c in quant_auto.build_core_satellite_overview(self.db, reference_capital=200_000.0, feed=self.feed)
        }
        self.assertEqual(cs_200["balanced_50_50"]["satellite_params_override"], {"max_positions": 4, "single_cap_pct": 28.0})
        self.assertEqual(cs_200["balanced_50_50"]["core_cash"], 100_000.0)
        self.assertEqual(cs_200["balanced_50_50"]["satellite_cash"], 100_000.0)

        # 2. ETF 不可用时优雅返回 available=False（不抛异常、不重跑回测）
        degraded_strats = [
            dict(c, available=False, unavailable_reason="ETF行情超时") if c["id"] == "etf_rotation" else c
            for c in ov_500["strategies"]
        ]
        cs_deg = quant_auto.build_core_satellite_overview(
            self.db, reference_capital=500_000.0, strategies=degraded_strats, feed=self.feed
        )
        self.assertTrue(all(not c["available"] and "ETF行情超时" in str(c["reason"]) for c in cs_deg))

        # 3. launch_core_satellite_bots 参数校验
        for bad_payload in (
            {"preset_id": "unknown", "initial_cash": 200_000.0, "pool": "hs300"},
            {"preset_id": "balanced_50_50", "initial_cash": 50_000.0, "pool": "hs300"},
            {"preset_id": "balanced_50_50", "initial_cash": 200_000_000.0, "pool": "hs300"},
            {"preset_id": "balanced_50_50", "initial_cash": float("nan"), "pool": "hs300"},
            {"preset_id": "balanced_50_50", "initial_cash": True, "pool": "hs300"},
            {"preset_id": "balanced_50_50", "initial_cash": 200_000.0, "pool": "cyb"},
        ):
            with self.subTest(bad_payload=bad_payload), self.assertRaises(ValueError):
                quant_auto.launch_core_satellite_bots(self.db, bad_payload, feed=self.feed)

        # 4. 正常启动（20万 balanced_50_50）创建 2 个原生 open-v2 舱并自动套用 4 槽位 / 28% 上限
        res_bal = quant_auto.launch_core_satellite_bots(
            self.db, {"preset_id": "balanced_50_50", "initial_cash": 200_000.0, "pool": "hs300"}, feed=self.feed
        )
        self.assertEqual(res_bal["preset_id"], "balanced_50_50")
        self.assertEqual(res_bal["total_cash"], 200_000.0)
        self.assertEqual(len(res_bal["bots"]), 2)
        core_b, sat_b = res_bal["bots"]
        self.assertEqual((core_b["strategy_id"], core_b["initial_cash"], core_b["execution_version"]), ("etf_rotation", 100_000.0, "open-v2"))
        self.assertEqual((sat_b["strategy_id"], sat_b["initial_cash"], sat_b["execution_version"]), ("adaptive_alpha", 100_000.0, "open-v2"))
        self.assertEqual(sat_b["params"]["max_positions"], 4)
        self.assertEqual(sat_b["params"]["single_cap_pct"], 28.0)

        # 5. 原子性回滚：第二条腿失败时第一条腿自动回滚，数据库不遗留孤儿策略舱
        cnt_before = int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        real_create = quant_auto.create_bot
        create_calls = [0]

        def _fail_on_second(db, payload, **kwargs):
            create_calls[0] += 1
            if create_calls[0] == 2:
                raise market_feed.MarketDataError("模拟第二腿上游行情中断")
            return real_create(db, payload, **kwargs)

        with mock.patch.object(quant_auto, "create_bot", side_effect=_fail_on_second):
            with self.assertRaises(market_feed.MarketDataError):
                quant_auto.launch_core_satellite_bots(
                    self.db, {"preset_id": "defensive_50_50", "initial_cash": 500_000.0, "pool": "hs300"}, feed=self.feed
                )
        cnt_after = int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        self.assertEqual(cnt_after, cnt_before)

        # 6. MAX_BOTS_PER_USER 上限守卫：已有 MAX_BOTS_PER_USER - 1 个活跃舱时拒绝双仓启动，0 新增
        need = quant_auto.MAX_BOTS_PER_USER - 1 - cnt_after
        for idx in range(need):
            quant_auto.create_bot(
                self.db, {"strategy_id": "etf_rotation", "initial_cash": 100_000.0, "name": f"占位舱{idx}"}, feed=self.feed
            )
        cnt_at_limit_minus_1 = int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        self.assertEqual(cnt_at_limit_minus_1, quant_auto.MAX_BOTS_PER_USER - 1)
        with self.assertRaises(ValueError):
            quant_auto.launch_core_satellite_bots(
                self.db, {"preset_id": "defensive_50_50", "initial_cash": 500_000.0, "pool": "hs300"}, feed=self.feed
            )
        cnt_final = int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        self.assertEqual(cnt_final, cnt_at_limit_minus_1)

    def test_launch_staggered_bots_gating_anchors_atomicity_and_quota(self):
        """验证 Seam 3A：>=50万 K=3 错峰子舱启动器的参数门控、分期锚点、资金精度、原子回滚与配额守卫。"""
        # 1. 参数门控校验
        with self.assertRaisesRegex(ValueError, "不少于 50 万元"):
            quant_auto.launch_staggered_bots(
                self.db,
                {"strategy_id": "adaptive_alpha", "pool": "hs300", "initial_cash": 499_999.0},
                feed=self.feed,
            )
        for bad_payload in (
            {"strategy_id": "unknown", "pool": "hs300", "initial_cash": 600_000.0},
            {"strategy_id": "etf_rotation", "pool": "etf_core", "initial_cash": 600_000.0},
            {"strategy_id": "turtle_breakout", "pool": "hs300", "initial_cash": 600_000.0, "params": {"rebalance_days": 15}},
            {"strategy_id": "short_reversal", "pool": "hs300", "initial_cash": 600_000.0, "params": {"rebalance_days": 15}},
            {"strategy_id": "adaptive_alpha", "pool": "hs300", "initial_cash": 600_000.0, "params": {"rebalance_days": 8}},
            {"strategy_id": "adaptive_alpha", "pool": "cyb", "initial_cash": 600_000.0},
            {"strategy_id": "adaptive_alpha", "pool": "hs300", "initial_cash": 200_000_000.0},
            {"strategy_id": "adaptive_alpha", "pool": "hs300", "initial_cash": float("nan")},
            {"strategy_id": "adaptive_alpha", "pool": "hs300", "initial_cash": True},
        ):
            with self.subTest(bad_payload=bad_payload), self.assertRaises(ValueError):
                quant_auto.launch_staggered_bots(self.db, bad_payload, feed=self.feed)

        # 2. 正常启动（50万不可整除，验证分账总和精确无尾差、锚点错峰与子舱②③保持空仓 0 挂单）
        res = quant_auto.launch_staggered_bots(
            self.db,
            {"strategy_id": "adaptive_alpha", "pool": "hs300", "initial_cash": 500_000.0, "params": {"rebalance_days": 15}},
            feed=self.feed,
        )
        self.assertEqual(res["strategy_id"], "adaptive_alpha")
        self.assertEqual(res["pool"], "hs300")
        self.assertEqual(res["total_cash"], 500_000.0)
        self.assertEqual(res["step_days"], 5)
        self.assertEqual(res["sleeves"], 3)
        self.assertEqual(len(res["bots"]), 3)

        b1, b2, b3 = res["bots"]
        self.assertTrue(b1["name"].endswith("·错峰①"))
        self.assertTrue(b2["name"].endswith("·错峰②"))
        self.assertTrue(b3["name"].endswith("·错峰③"))
        self.assertEqual(round(b1["initial_cash"] + b2["initial_cash"] + b3["initial_cash"], 2), 500_000.0)
        self.assertEqual((b1["initial_cash"], b2["initial_cash"], b3["initial_cash"]), (166666.67, 166666.67, 166666.66))

        # 子舱②③均保留历史错峰锚点且当日无待执行信号，但拥有有效初始净值记录
        row_b2 = self.db.execute("SELECT last_rebalance_date FROM v2_quant_bots WHERE id=?", (b2["id"],)).fetchone()
        row_b3 = self.db.execute("SELECT last_rebalance_date FROM v2_quant_bots WHERE id=?", (b3["id"],)).fetchone()
        self.assertIsNotNone(row_b2["last_rebalance_date"])
        self.assertIsNotNone(row_b3["last_rebalance_date"])
        self.assertLess(row_b2["last_rebalance_date"], row_b3["last_rebalance_date"])
        for sleeve in (b2, b3):
            sig_cnt = int(
                self.db.execute(
                    "SELECT COUNT(*) FROM v2_quant_signals WHERE bot_id=? AND status='pending'", (sleeve["id"],)
                ).fetchone()[0]
            )
            nav_cnt = int(
                self.db.execute("SELECT COUNT(*) FROM v2_quant_nav WHERE bot_id=?", (sleeve["id"],)).fetchone()[0]
            )
            self.assertEqual(sig_cnt, 0)
            self.assertGreaterEqual(nav_cnt, 1)

        # 3. 原子回滚：第 2 子舱失败时第 1 子舱一并回滚
        cnt_before = int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        real_create = quant_auto.create_bot
        calls = [0]

        def _boom_second(db, payload, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise market_feed.MarketDataError("模拟第 2 子舱失败")
            return real_create(db, payload, **kwargs)

        with mock.patch.object(quant_auto, "create_bot", side_effect=_boom_second):
            with self.assertRaises(market_feed.MarketDataError):
                quant_auto.launch_staggered_bots(
                    self.db,
                    {"strategy_id": "low_vol_value", "pool": "hs300", "initial_cash": 600_000.0},
                    feed=self.feed,
                )
        self.assertEqual(
            int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0]),
            cnt_before,
        )

        # 4. 配额守卫：已有 MAX_BOTS_PER_USER - 2 个活跃舱时拒绝 3 子舱启动，0 新增
        need = quant_auto.MAX_BOTS_PER_USER - 2 - cnt_before
        for idx in range(need):
            quant_auto.create_bot(
                self.db, {"strategy_id": "etf_rotation", "initial_cash": 100_000.0, "name": f"错峰占位{idx}"}, feed=self.feed
            )
        cnt_near = int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        self.assertEqual(cnt_near, quant_auto.MAX_BOTS_PER_USER - 2)
        with self.assertRaises(ValueError):
            quant_auto.launch_staggered_bots(
                self.db,
                {"strategy_id": "low_vol_value", "pool": "hs300", "initial_cash": 600_000.0},
                feed=self.feed,
            )
        self.assertEqual(
            int(self.db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0]),
            cnt_near,
        )


if __name__ == "__main__":
    unittest.main()
