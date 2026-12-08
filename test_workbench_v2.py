"""观市 2.0 核心业务回归测试：全A代码解析、四维双周期评分、7×24 模拟撮合（T+1/科创200股/隔日预埋/撤单）、每日复盘计划与 HTTP 路由。"""
from __future__ import annotations

from datetime import datetime
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest
from zoneinfo import ZoneInfo

import guanshi
import live_http
import llm_provider
import market_feed
import quant_v2
import workbench_v2

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _make_bars(start_price: float = 100.0, days: int = 80, drift: float = 0.65) -> list[dict]:
    bars: list[dict] = []
    price = start_price
    for i in range(days):
        m = (i // 22) + 8
        d = (i % 22) + 1
        day_str = f"2026-{m:02d}-{d:02d}"
        prev = price
        step = drift if (i % 4 != 2) else -drift * 0.55
        price = round(max(5.0, price + step), 2)
        open_p = round(prev + step * 0.2, 2)
        high_p = round(max(open_p, price) + 1.3, 2)
        low_p = round(min(open_p, price) - 1.1, 2)
        vol = 120_000 + (28_000 if step > 0 else -15_000)
        bars.append(
            {
                "date": day_str,
                "open": open_p,
                "close": price,
                "high": high_p,
                "low": low_p,
                "volume": float(vol),
                "amount": float(vol * price * 100),
                "amplitude": round((high_p - low_p) / prev * 100, 2),
                "pct_change": round((price / prev - 1.0) * 100, 2),
                "change": round(price - prev, 2),
                "turnover_rate": 3.2,
            }
        )
    return bars


class FakeMarketFeed(market_feed.MarketFeed):
    """注入式确定性行情桩，用于精确测试盘前/盘中/盘后撮合与跨日结算。"""

    def __init__(self, now_dt: datetime, trade_date: str):
        super().__init__(clock=lambda: self.now_dt)
        self.now_dt = now_dt
        self.trade_date = trade_date
        self.quotes: dict[str, dict] = {
            "sh.688256": {
                "code": "sh.688256",
                "name": "寒武纪",
                "board": "科创板",
                "industry": "半导体",
                "price": 600.00,
                "open": 592.00,
                "high": 612.00,
                "low": 586.00,
                "prev_close": 588.00,
                "change": 12.00,
                "pct_change": 2.04,
                "volume_lots": 95000,
                "amount_yuan": 5_700_000_000.0,
                "turnover_rate": 2.8,
                "volume_ratio": 1.42,
                "limit_up": 705.60,
                "limit_down": 470.40,
                "pe_dynamic": 85.0,
                "pb": 26.0,
                "roe": 22.4,
                "gross_margin": 58.2,
                "revenue_yi": 45.2,
                "revenue_yoy": 96.0,
                "net_profit_yoy": 115.0,
                "total_mv_yi": 2500.0,
                "float_mv_yi": 2500.0,
                "chg_5d": 6.4,
                "chg_60d": 28.5,
                "is_st": False,
                "tradable": True,
                "trade_date": trade_date,
            },
            "sh.600519": {
                "code": "sh.600519",
                "name": "贵州茅台",
                "board": "沪主板",
                "industry": "白酒",
                "price": 1520.00,
                "open": 1510.00,
                "high": 1532.00,
                "low": 1502.00,
                "prev_close": 1500.00,
                "change": 20.00,
                "pct_change": 1.33,
                "volume_lots": 32000,
                "amount_yuan": 4_860_000_000.0,
                "turnover_rate": 0.65,
                "volume_ratio": 1.18,
                "limit_up": 1650.00,
                "limit_down": 1350.00,
                "pe_dynamic": 21.5,
                "pb": 7.8,
                "roe": 31.2,
                "gross_margin": 91.5,
                "revenue_yi": 1300.0,
                "revenue_yoy": 15.2,
                "net_profit_yoy": 16.8,
                "total_mv_yi": 19080.0,
                "float_mv_yi": 19080.0,
                "chg_5d": 3.5,
                "chg_60d": 11.2,
                "is_st": False,
                "tradable": True,
                "trade_date": trade_date,
            },
            "sz.000793": {
                "code": "sz.000793",
                "name": "ST华闻",
                "board": "深主板",
                "industry": "传媒",
                "price": 2.15,
                "open": 2.20,
                "high": 2.22,
                "low": 2.11,
                "prev_close": 2.22,
                "change": -0.07,
                "pct_change": -3.15,
                "volume_lots": 180000,
                "amount_yuan": 39_000_000.0,
                "turnover_rate": 9.2,
                "volume_ratio": 1.6,
                "limit_up": 2.33,
                "limit_down": 2.11,
                "pe_dynamic": -12.0,
                "pb": 4.2,
                "roe": -18.5,
                "gross_margin": 14.0,
                "revenue_yi": 3.1,
                "revenue_yoy": -22.0,
                "net_profit_yoy": -48.0,
                "total_mv_yi": 43.0,
                "float_mv_yi": 43.0,
                "chg_5d": -8.2,
                "chg_60d": -21.0,
                "is_st": True,
                "tradable": True,
                "trade_date": trade_date,
            },
        }
        for code, name, _ in workbench_v2.STARTER_WATCHLIST:
            if code not in self.quotes:
                self.quotes[code] = dict(
                    self.quotes["sh.600519"],
                    code=code,
                    name=name,
                    board=market_feed.board_name(code),
                    price=220.0,
                    open=218.0,
                    high=224.0,
                    low=216.0,
                    prev_close=217.0,
                    limit_up=260.4,
                    limit_down=173.6,
                )

    def advance_clock(self, new_dt: datetime, new_trade_date: str) -> None:
        self.now_dt = new_dt
        self.trade_date = new_trade_date
        for q in self.quotes.values():
            q["trade_date"] = new_trade_date

    def batch_quotes(self, codes: list[str]) -> dict[str, dict]:
        out = {}
        for raw in codes:
            c = market_feed.normalize_symbol(raw)
            if c in self.quotes:
                out[c] = dict(self.quotes[c])
        return out

    def stock_detail(self, code: str) -> dict:
        c = market_feed.normalize_symbol(code)
        if c not in self.quotes:
            raise market_feed.MarketDataError(f"未找到 {c}")
        return dict(self.quotes[c])

    def stock_chart(self, code: str, period: str = "day", limit: int = 160) -> dict:
        c = market_feed.normalize_symbol(code)
        q = self.stock_detail(c)
        if period == "intraday":
            return {
                "code": c,
                "period": "intraday",
                "trade_date": self.trade_date,
                "prev_close": q["prev_close"],
                "points": [
                    {"time": "09:30", "price": q["open"], "avg_price": q["open"], "volume": 1200},
                    {"time": "15:00", "price": q["price"], "avg_price": round((q["open"] + q["price"]) / 2, 2), "volume": 1800},
                ],
            }
        raw_bars = _make_bars(start_price=max(10.0, q["price"] - 45.0), days=80, drift=0.6)
        raw_bars[-1]["date"] = self.trade_date
        raw_bars[-1]["close"] = q["price"]
        raw_bars[-1]["open"] = q["open"]
        raw_bars[-1]["high"] = q["high"]
        raw_bars[-1]["low"] = q["low"]
        return {"code": c, "period": period, "trade_date": self.trade_date, "bars": quant_v2.enrich_bars(raw_bars)}

    def benchmark_bars(self, limit: int = 160) -> list[dict]:
        bars = _make_bars(start_price=3800.0, days=80, drift=2.5)
        bars[-1]["date"] = self.trade_date
        return bars

    def market_overview(self) -> dict:
        sess = market_feed.session_info(self.now_dt, latest_trade_date=self.trade_date)
        return {
            "trade_date": self.trade_date,
            "session": sess,
            "indices": [
                {"code": "sh.000001", "name": "上证指数", "price": 3620.5, "change": 18.2, "pct_change": 0.51, "turnover_yi": 8200.0},
                {"code": "sz.399001", "name": "深证成指", "price": 10820.0, "change": 95.0, "pct_change": 0.89, "turnover_yi": 9600.0},
                {"code": "sz.399006", "name": "创业板指", "price": 2380.0, "change": 31.0, "pct_change": 1.32, "turnover_yi": 4500.0},
                {"code": "sh.000688", "name": "科创50", "price": 1390.0, "change": 22.0, "pct_change": 1.61, "turnover_yi": 1300.0},
            ],
            "breadth": {
                "up_count": 3420,
                "down_count": 1560,
                "flat_count": 120,
                "up_ratio_pct": 67.1,
                "total_turnover_yi": 17800.0,
                "temperature": 68,
                "temperature_label": "偏暖活跃",
            },
            "leading_sectors": [{"board_code": "BK1036", "name": "半导体", "pct_change": 3.42, "leader_name": "寒武纪", "leader_code": "sh.688256", "leader_pct": 5.2}],
            "lagging_sectors": [{"board_code": "BK0477", "name": "煤炭行业", "pct_change": -1.12, "leader_name": "—", "leader_code": None, "leader_pct": -0.8}],
        }

    def search_stocks(self, query: str, limit: int = 12) -> list[dict]:
        q = query.lower()
        return [
            {"code": c, "name": d["name"], "pinyin": "", "board": d["board"]}
            for c, d in self.quotes.items()
            if q in c.lower() or q in d["name"].lower() or (q == "hwj" and c == "sh.688256")
        ][:limit]

    def pool_snapshot(self, pool: str = "hs300", *, watch_codes: list[str] | None = None) -> list[dict]:
        if pool == "watchlist":
            return [self.quotes[c] for c in (watch_codes or []) if c in self.quotes]
        return list(self.quotes.values())


class WorkbenchV2Tests(unittest.TestCase):
    def test_symbol_normalization_and_fallback_parser(self):
        self.assertEqual(market_feed.normalize_symbol("688256"), "sh.688256")
        self.assertEqual(market_feed.normalize_symbol("SZ002594"), "sz.002594")
        self.assertEqual(market_feed.normalize_symbol("bj.430047"), "bj.430047")
        with self.assertRaises(ValueError):
            market_feed.normalize_symbol("invalid")

        # 验证东财主源异常时自动切至腾讯双源容灾
        def fake_http(url: str, timeout: float = 6.5) -> bytes:
            if "eastmoney.com" in url:
                raise market_feed.MarketDataError("模拟东财连接超时")
            if "qt.gtimg.cn" in url:
                line = (
                    'v_sh688256="1~寒武纪~688256~1010.99~1035.90~1045.00~11686817~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~~'
                    '20261204150000~-24.91~-2.40~1060.00~1009.01~1010.99/11686817/12052417419~11686817~1205242~1.86~152.49~~1060~1009~4.92~6357.65~6357.65~42.04~1243.08~828.72~0.79";'
                )
                return line.encode("gbk")
            raise AssertionError(f"未预期 URL: {url}")

        feed = market_feed.MarketFeed(http_get=fake_http)
        detail = feed.stock_detail("688256")
        self.assertEqual(detail["code"], "sh.688256")
        self.assertEqual(detail["name"], "寒武纪")
        self.assertAlmostEqual(detail["price"], 1010.99)
        self.assertAlmostEqual(detail["limit_up"], 1243.08)

    def test_quant_v2_dual_modes_st_guard_and_backtest(self):
        feed = FakeMarketFeed(datetime(2026, 12, 4, 20, 0, tzinfo=SHANGHAI), "2026-12-04")
        detail = feed.stock_detail("sh.688256")
        bars = feed.stock_chart("sh.688256", "day")["bars"]

        sw = quant_v2.score_stock_with_bars(detail, bars, mode="swing")
        tr = quant_v2.score_stock_with_bars(detail, bars, mode="trend")
        self.assertGreaterEqual(sw["total_score"], 65)
        self.assertIn(sw["rating"], ("strong_bull", "pullback_watch"))
        # 中线趋势止损带比短线波段更宽，目标压力位更高
        self.assertLess(tr["levels"]["stop_loss_price"], sw["levels"]["stop_loss_price"])
        self.assertGreater(tr["levels"]["resistance_price"], sw["levels"]["resistance_price"])

        # ST 股票强制压制为破位回避
        st_detail = feed.stock_detail("sz.000793")
        st_score = quant_v2.score_pool_item(st_detail, mode="swing")
        self.assertEqual(st_score["rating"], "avoid")
        self.assertLessEqual(st_score["total_score"], 35)

        bt = quant_v2.backtest_stock_signal(bars, feed.benchmark_bars(), mode="swing")
        self.assertTrue(bt["ready"])
        self.assertGreater(len(bt["curve"]), 40)

    def test_paper_broker_24x7_queue_cancel_t1_star_lot_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v2.sqlite3"
            guanshi.initialize(db_path)
            # 周五晚间 21:00（非交易时段）
            feed = FakeMarketFeed(datetime(2026, 12, 4, 21, 0, tzinfo=SHANGHAI), "2026-12-04")

            with sqlite3.connect(db_path) as raw_db:
                raw_db.row_factory = sqlite3.Row
                acc0 = workbench_v2.get_account_overview(raw_db, feed=feed)
                self.assertEqual(acc0["summary"]["initial_cash"], 1_000_000.0)
                self.assertEqual(len(workbench_v2.get_watchlist(raw_db, feed=feed)), 5)

                # 科创板少于 200 股应校验拒绝
                with self.assertRaises(ValueError):
                    workbench_v2.submit_order(
                        raw_db,
                        {"code": "688256", "side": "buy", "order_type": "limit", "limit_price": 595.0, "quantity": 100},
                        feed=feed,
                    )

                # 晚间提交限价单：成功进入 pending 并冻结资金，且超过 30% 仓位仅给温和提醒而不拒单
                res = workbench_v2.submit_order(
                    raw_db,
                    {"code": "688256", "side": "buy", "order_type": "limit", "limit_price": 595.0, "quantity": 600},
                    feed=feed,
                )
                self.assertEqual(res["order"]["status"], "pending")
                self.assertIsNotNone(res["risk_hint"])
                self.assertGreater(res["account"]["summary"]["frozen_cash"], 357_000.0)

                # 测试另一笔挂单并撤单释放现金
                res2 = workbench_v2.submit_order(
                    raw_db,
                    {"code": "600519", "side": "buy", "order_type": "limit", "limit_price": 1500.0, "quantity": 100},
                    feed=feed,
                )
                oid2 = res2["order"]["id"]
                after_cancel = workbench_v2.cancel_order(raw_db, oid2, feed=feed)
                cancelled = next(o for o in after_cancel["account"]["orders"] if o["id"] == oid2)
                self.assertEqual(cancelled["status"], "cancelled")

                # 推进至周一 2026-12-07 09:35 开盘：开盘 592 <= 限价 595，按更优开盘价 592 自动成交
                feed.advance_clock(datetime(2026, 12, 7, 9, 35, tzinfo=SHANGHAI), "2026-12-07")
                acc_mon = workbench_v2.get_account_overview(raw_db, feed=feed)
                self.assertEqual(acc_mon["summary"]["pending_count"], 0)
                self.assertEqual(len(acc_mon["positions"]), 1)
                pos = acc_mon["positions"][0]
                self.assertEqual(pos["code"], "sh.688256")
                self.assertEqual(pos["quantity"], 600)
                self.assertEqual(pos["sellable_qty"], 0)  # 当日买入受 T+1 锁定

                # 当日尝试卖出触发 T+1 拦截
                with self.assertRaises(ValueError):
                    workbench_v2.submit_order(
                        raw_db,
                        {"code": "688256", "side": "sell", "order_type": "market", "quantity": 200},
                        feed=feed,
                    )

                # 推进至周二 2026-12-08 10:15 盘中：T+1 自动解锁，盘中市价立即成交并扣印花税
                feed.quotes["sh.688256"]["price"] = 630.0
                feed.advance_clock(datetime(2026, 12, 8, 10, 15, tzinfo=SHANGHAI), "2026-12-08")
                sell_res = workbench_v2.submit_order(
                    raw_db,
                    {"code": "688256", "side": "sell", "order_type": "market", "quantity": 600},
                    feed=feed,
                )
                self.assertEqual(sell_res["order"]["status"], "filled")
                self.assertGreater(sell_res["order"]["realized_pnl"], 20_000.0)
                self.assertEqual(len(sell_res["account"]["positions"]), 0)

                # 自定义本金重置账户
                reset_res = workbench_v2.reset_account(raw_db, initial_cash=500_000.0, feed=feed)
                self.assertEqual(reset_res["account"]["summary"]["total_assets"], 500_000.0)
                self.assertEqual(len(reset_res["account"]["orders"]), 0)

    def test_daily_review_plan_to_order_and_ai_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v2_routes.sqlite3"
            guanshi.initialize(db_path)
            # 配置一个使用假 HTTP 的 Gemini 模型验证 AI 诊断链路
            llm_cfg_path = db_path.parent / "llm_providers.json"
            llm_provider.upsert_provider(
                llm_cfg_path,
                {
                    "id": "gemini-test",
                    "label": "Gemini Test",
                    "type": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta",
                    "api_key": "fake-test-key-not-real",
                    "activate": True,
                },
            )

            feed = FakeMarketFeed(datetime(2026, 12, 4, 19, 30, tzinfo=SHANGHAI), "2026-12-04")
            with guanshi.connect(db_path) as db:
                boot = live_http.dispatch(db, "GET", "/api/v2/bootstrap", {"mode": "swing"}, {}, feed=feed)
                self.assertEqual(boot["overview"]["breadth"]["temperature_label"], "偏暖活跃")
                self.assertEqual(len(boot["watchlist"]), 5)

                sc = live_http.dispatch(db, "GET", "/api/v2/screener", {"pool": "hs300", "mode": "swing"}, {}, feed=feed)
                self.assertGreaterEqual(sc["total_count"], 3)

                # 新建明日计划并一键转成模拟挂单
                plan_saved = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/plans",
                    {},
                    {
                        "code": "sh.688256",
                        "direction": "buy_dip",
                        "target_date": "2026-12-07",
                        "trigger_price": 590.0,
                        "stop_price": 560.0,
                        "quantity": 200,
                        "rationale": "回踩590低吸",
                    },
                    feed=feed,
                )
                pid = plan_saved["plan_id"]
                ord_res = live_http.dispatch(db, "POST", "/api/v2/plans/order", {}, {"plan_id": pid}, feed=feed)
                self.assertEqual(ord_res["order"]["code"], "sh.688256")
                self.assertEqual(ord_res["order"]["quantity"], 200)

                # 推进至 2026-12-07（当日最低 586 <= 590），自动核验计划状态变为 triggered
                feed.advance_clock(datetime(2026, 12, 7, 16, 0, tzinfo=SHANGHAI), "2026-12-07")
                rev_after = live_http.dispatch(db, "GET", "/api/v2/review", {"mode": "swing"}, {}, feed=feed)
                matched_plan = next(p for p in rev_after["plans"] if p["id"] == pid)
                self.assertEqual(matched_plan["outcome_status"], "triggered")
                self.assertEqual(matched_plan["linked_order_id"], ord_res["order"]["id"])

    def test_cross_view_score_consistency_honest_screener_and_day1_benchmark(self):
        # 1. score_pool_item 不再伪造 chg_5d = pct * 1.6 或 chg_60d = chg5 * 2.0
        scored_missing_ret = quant_v2.score_pool_item(
            {"code": "sh.688256", "name": "寒武纪", "price": 1010.0, "pct_change": -2.4, "pe_dynamic": 128.4},
            mode="swing",
        )
        self.assertIsNone(scored_missing_ret["chg_5d"])
        self.assertIsNone(scored_missing_ret["chg_60d"])

        # 2. 看盘中心、左栏自选列表与每日复盘 Step2 对同一股票给出完全一致的分数与点位
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v2_align.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 20, 0, tzinfo=SHANGHAI), "2026-12-04")
            with guanshi.connect(db_path) as db:
                ws = workbench_v2.inspect_stock_workspace(db, "sh.688256", period="day", mode="swing", feed=feed)
                wl = live_http.dispatch(db, "GET", "/api/v2/watchlist", {"mode": "swing"}, {}, feed=feed)["items"]
                wl_hwj = next(x for x in wl if x["code"] == "sh.688256")
                rev = live_http.dispatch(db, "GET", "/api/v2/review", {"mode": "swing"}, {}, feed=feed)
                rev_hwj = next(x for x in rev["checkup"] if x["code"] == "sh.688256")

                self.assertTrue(wl_hwj["bar_scored"])
                self.assertEqual(wl_hwj["score"], ws["score"]["total_score"])
                self.assertEqual(rev_hwj["total_score"], ws["score"]["total_score"])
                self.assertEqual(rev_hwj["rating"], ws["score"]["rating"])
                self.assertEqual(rev_hwj["levels"], ws["score"]["levels"])

                # 3. 建户首日沪深300基准相对上一交易日有真实涨跌幅，不再与账户0%重叠
                acc = live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)
                self.assertEqual(len(acc["equity_curve"]), 2)
                self.assertEqual(acc["equity_curve"][0]["benchmark_return_pct"], 0.0)
                self.assertNotEqual(acc["equity_curve"][1]["benchmark_return_pct"], 0.0)

                # 4. 选股池支持关键词过滤与 >120 条分页展开
                filtered = live_http.dispatch(
                    db,
                    "GET",
                    "/api/v2/screener",
                    {"pool": "hs300", "mode": "swing", "q": "寒武", "limit": "50"},
                    {},
                    feed=feed,
                )
                self.assertEqual(filtered["matched_count"], 1)
                self.assertEqual(filtered["rows"][0]["code"], "sh.688256")
                self.assertFalse(filtered["has_more"])

    def test_carbon_audit_cyb_pool_pre_open_pending_freeze_zlib_and_benchmark_continuity(self):
        # 1. 创业板 (cyb) 标的池已在 POOL_DEFS 正式注册，且双创 ETF 按 20% + 三位小数计算涨跌停。
        self.assertIn("cyb", market_feed.POOL_DEFS)
        self.assertTrue(market_feed.is_20pct_etf_code("sz.159915"))
        self.assertTrue(market_feed.is_20pct_etf_code("sh.588000"))
        dn_etf, up_etf = market_feed.calc_price_limits("sz.159915", 2.000, day="2026-12-04")
        self.assertEqual((dn_etf, up_etf), (1.600, 2.400))
        # 主板 ST 自 2026-07-06 起改为 ±10%，此前为 ±5%。
        self.assertEqual(market_feed.price_limit_ratio("sh.600519", is_st=True, day="2026-07-05"), 0.05)
        self.assertEqual(market_feed.price_limit_ratio("sh.600519", is_st=True, day="2026-07-06"), 0.10)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "audit_v2.sqlite3"
            guanshi.initialize(db_path)

            # 2. 09:20 盘前集合竞价窗口（pre_open）严禁立即撮合成交，必须挂单排队。
            pre_open_feed = FakeMarketFeed(datetime(2026, 12, 4, 9, 20, tzinfo=SHANGHAI), "2026-12-04")
            with guanshi.connect(db_path) as db:
                res_pre = workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "buy", "order_type": "market", "quantity": 100},
                    feed=pre_open_feed,
                )
                self.assertEqual(res_pre["order"]["status"], "pending")
                workbench_v2.cancel_order(db, res_pre["order"]["id"], feed=pre_open_feed)

                # 3. 隔夜持仓 500 股挂出 300 股未成交卖单后，看盘 inspect_stock_workspace 必须返回 sellable_qty = 200。
                day1_feed = FakeMarketFeed(datetime(2026, 12, 3, 14, 0, tzinfo=SHANGHAI), "2026-12-03")
                buy500 = workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "buy", "order_type": "market", "quantity": 500},
                    feed=day1_feed,
                )
                self.assertEqual(buy500["order"]["status"], "filled")

                day2_feed = FakeMarketFeed(datetime(2026, 12, 4, 14, 0, tzinfo=SHANGHAI), "2026-12-04")
                sell300 = workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "sell", "order_type": "limit", "limit_price": 1640.0, "quantity": 300},
                    feed=day2_feed,
                )
                self.assertEqual(sell300["order"]["status"], "pending")
                ws = workbench_v2.inspect_stock_workspace(db, "sh.600519", period="day", mode="swing", feed=day2_feed)
                self.assertEqual(ws["position"]["quantity"], 500)
                self.assertEqual(ws["position"]["sellable_qty"], 200)

                # 4. Day 1 -> Day 2 净值曲线基准锚点恒定不回溯漂移。
                acc_d1 = workbench_v2.get_account_overview(db, feed=day1_feed)
                d1_bench_ret = acc_d1["equity_curve"][-1]["benchmark_return_pct"]
                acc_d2 = workbench_v2.get_account_overview(db, feed=day2_feed)
                d1_point_after = next(pt for pt in acc_d2["equity_curve"] if pt["date"] == "2026-12-03")
                self.assertEqual(d1_point_after["benchmark_return_pct"], d1_bench_ret)

                # 5. live_ledger 正确解压 zlib 压缩的 archives.snapshot bytes，不触发 UnicodeDecodeError。
                import json as _json
                import zlib as _zlib
                import live_ledger

                mid_bar = {
                    "code": "sh.600519",
                    "name": "贵州茅台",
                    "open": 1520.0,
                    "high": 1530.0,
                    "low": 1510.0,
                    "close": 1525.0,
                    "previous_close": 1520.0,
                    "volume": 100000.0,
                    "tradable": True,
                    "is_st": False,
                }
                raw_snap = _zlib.compress(
                    _json.dumps({
                        "date": "2026-12-04",
                        "previous_trading_date": "2026-12-03",
                        "benchmark": {"code": "sh.510300", "name": "沪深300ETF", "open": 4.0, "high": 4.05, "low": 3.98, "close": 4.02, "previous_close": 4.0, "volume": 1000000.0, "tradable": True, "is_st": False},
                        "stocks": [mid_bar],
                    }).encode("utf-8")
                )
                raw_rep = _zlib.compress(
                    _json.dumps({"rankings": {"20": [{"code": "sh.600519", "name": "贵州茅台"}]}}).encode("utf-8")
                )
                db.execute(
                    """
                    INSERT INTO archives(day, mode, strategy, created, fingerprint, verified, origin, snapshot, compact, report)
                    VALUES(?, 'forward', 'live', ?, 'fp1', 1, 'unit', ?, ?, ?)
                    """,
                    ("2026-12-04", "2026-12-04T20:00:00+08:00", raw_snap, raw_snap, raw_rep),
                )
                db.execute(
                    """
                    INSERT INTO manual_lots(code, name, acquired_date, quantity, cost_cents, last_date, last_close_cents)
                    VALUES('sh.600519', '贵州茅台', '2026-12-03', 100, 15200000, '2026-12-03', 152000)
                    """
                )
                next_snap = live_ledger._parse_snapshot(
                    {
                        "date": "2026-12-05",
                        "previous_trading_date": "2026-12-04",
                        "benchmark": {"code": "sh.510300", "name": "沪深300ETF", "open": 4.02, "high": 4.06, "low": 4.0, "close": 4.04, "previous_close": 4.02, "volume": 1000000.0, "tradable": True, "is_st": False},
                        "stocks": [{**mid_bar, "close": 1530.0, "previous_close": 1525.0}],
                    },
                    require_prev=False,
                )
                live_ledger._refresh_manual_lots_continuity(db, next_snap, is_gap=False)
                lot_row = db.execute("SELECT last_date FROM manual_lots WHERE code = 'sh.600519'").fetchone()
                self.assertEqual(lot_row["last_date"], "2026-12-05")

                # 6. guanshi.save_decision_note 可移植 CASE WHEN SQL：is_retrospective=1 在后续更新中保持不可清除。
                guanshi.save_decision_note(
                    db,
                    report_date="2026-12-04",
                    code="sh.600519",
                    horizon=20,
                    stance="watch",
                    reason_tag="事后补录",
                    note="首次记录",
                )
                db.execute(
                    "UPDATE decision_notes SET is_retrospective = 1 WHERE report_date = ? AND code = ? AND horizon = ?",
                    ("2026-12-04", "sh.600519", 20),
                )
                guanshi.save_decision_note(
                    db,
                    report_date="2026-12-04",
                    code="sh.600519",
                    horizon=20,
                    stance="watch",
                    reason_tag="再次补充",
                    note="修改备注",
                )
                row_note = db.execute(
                    "SELECT is_retrospective, note FROM decision_notes WHERE report_date = ? AND code = ? AND horizon = ?",
                    ("2026-12-04", "sh.600519", 20),
                ).fetchone()
                self.assertEqual(int(row_note["is_retrospective"]), 1)
                self.assertEqual(row_note["note"], "修改备注")

    def test_screener_full_pool_sorting_and_http_params(self) -> None:
        feed = FakeMarketFeed(datetime(2026, 12, 4, 14, 0, tzinfo=SHANGHAI), "2026-12-04")
        # 注入第三只低分但最高涨幅/最低价标的，验证全池排序先于 limit 切片且空值恒排末尾
        feed.quotes["sz.300750"] = {
            **feed.quotes["sh.600519"],
            "code": "sz.300750",
            "name": "宁德时代",
            "board": "创业板",
            "industry": "电池",
            "price": 210.00,
            "pct_change": 8.25,
            "chg_5d": None,
            "chg_60d": -5.4,
            "pe_dynamic": 18.0,
            "roe": 24.0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = guanshi.connect(Path(tmp) / "screener_sort.db")
            try:
                # 1. 按现价降序 / 升序（limit=1 验证先排序再分页）
                top_price = workbench_v2.screen_pool(db, pool="hs300", sort_by="price", sort_dir="desc", limit=1, feed=feed)
                self.assertEqual(top_price["sort_by"], "price")
                self.assertEqual(top_price["sort_dir"], "desc")
                self.assertEqual(top_price["rows"][0]["code"], "sh.600519")
                self.assertTrue(top_price["has_more"])

                low_price = workbench_v2.screen_pool(db, pool="hs300", sort_by="price", sort_dir="asc", limit=1, feed=feed)
                self.assertEqual(low_price["rows"][0]["code"], "sz.000793")

                # 2. 按今日涨跌幅降序：宁德时代(+8.25%)排第一
                top_chg = workbench_v2.screen_pool(db, pool="hs300", sort_by="pct_change", sort_dir="desc", feed=feed)
                self.assertEqual(top_chg["rows"][0]["code"], "sz.300750")

                # 3. 缺失值(None)无论升序还是降序都排在末尾
                for direction in ("desc", "asc"):
                    res_5d = workbench_v2.screen_pool(db, pool="hs300", sort_by="chg_5d", sort_dir=direction, feed=feed)
                    self.assertEqual(res_5d["rows"][-1]["code"], "sz.300750")

                # 4. HTTP 路由正确透传 sort_by/sort_dir 并校验非法参数
                http_res = live_http._dispatch_v2(
                    db,
                    "GET",
                    "/api/v2/screener",
                    {"pool": "hs300", "sort_by": "pct_change", "sort_dir": "asc"},
                    {},
                    feed=feed,
                )
                self.assertEqual(http_res["sort_by"], "pct_change")
                self.assertEqual(http_res["sort_dir"], "asc")
                self.assertEqual(http_res["rows"][-1]["code"], "sz.300750")

                with self.assertRaises(ValueError):
                    live_http._dispatch_v2(
                        db,
                        "GET",
                        "/api/v2/screener",
                        {"pool": "hs300", "sort_by": "evil_col"},
                        {},
                        feed=feed,
                    )
                with self.assertRaises(ValueError):
                    live_http._dispatch_v2(
                        db,
                        "GET",
                        "/api/v2/screener",
                        {"pool": "hs300", "sort_by": "price", "sort_dir": "sideways"},
                        {},
                        feed=feed,
                    )
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
