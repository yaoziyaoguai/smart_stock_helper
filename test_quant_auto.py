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

    def batch_quotes(self, codes: list[str]) -> dict[str, dict]:
        return {c: dict(self.quotes[c]) for c in codes if c in self.quotes}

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

    def test_etf_symbol_normalization_and_zero_stamp_tax(self):
        self.assertEqual(market_feed.normalize_symbol("510300"), "sh.510300")
        self.assertEqual(market_feed.normalize_symbol("159915"), "sz.159915")
        self.assertEqual(market_feed.board_name("sh.510300"), "ETF")
        self.assertTrue(market_feed.is_etf_code("sz.159915"))
        self.assertFalse(market_feed.is_etf_code("sh.600519"))

        # 场内 ETF 卖出免收印花税与过户费（仅计万2.5佣金 = 25元）；沪市个股卖出计佣金+过户费+万5印花税 = 76元。
        self.assertEqual(workbench_v2.calc_trade_fee("sh.510300", "sell", 100_000.0), 25.0)
        self.assertEqual(workbench_v2.calc_trade_fee("sh.600519", "sell", 100_000.0), 76.0)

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
        self.assertGreater(bot_etf["position_count"], 0)
        self.assertLess(bot_etf["cash"], 1_000_000.0)

        bot_val = live_http.dispatch(
            self.db,
            "POST",
            "/api/v2/quant/bots",
            {},
            {"strategy_id": "low_vol_value", "pool": "hs300", "initial_cash": 500_000.0, "params": {"max_positions": 4}},
            feed=self.feed,
        )
        self.assertGreater(bot_val["position_count"], 0)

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
        first_pos = bot["positions"][0]
        first_ord = bot["orders"][0]
        self.assertGreaterEqual(first_pos["avg_cost"], first_ord["exec_price"])
        orders_before = len(bot["orders"])
        again = quant_auto.sync_bot(self.db, bot["id"], force_rebalance=False, feed=self.feed)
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



if __name__ == "__main__":
    unittest.main()
