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
        self.events_by_code: dict[str, dict] = {}
        self.risk_flags_by_code: dict[str, list[str]] = {}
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

    def list_sectors(self) -> list[dict]:
        return [
            {"board_code": "BK1036", "name": "半导体", "pct_change": 3.42, "leader_name": "寒武纪", "leader_code": "sh.688256", "leader_pct": 5.2},
            {"board_code": "BK0477", "name": "煤炭行业", "pct_change": -1.12, "leader_name": "—", "leader_code": None, "leader_pct": -0.8},
        ]

    def stock_events(self, code: str) -> dict:
        c = market_feed.normalize_symbol(code)
        base = market_feed.empty_stock_events(c, self.trade_date)
        flags = list(self.risk_flags_by_code.get(c, []))
        custom = self.events_by_code.get(c)
        if custom:
            for k, v in custom.items():
                base[k] = list(v) if isinstance(v, list) else v
            if "risk_flags" in custom:
                flags = list(custom["risk_flags"])
        base["risk_flags"] = flags
        base["has_event_risk"] = bool(flags)
        return base

    def batch_event_risks(self, codes: list[str]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for raw in codes:
            c = market_feed.normalize_symbol(raw)
            flags = self.stock_events(c).get("risk_flags") or []
            if flags:
                out[c] = list(flags)
        return out

    def pool_snapshot(self, pool: str = "hs300", *, watch_codes: list[str] | None = None) -> list[dict]:
        norm_pool, bcode = market_feed.normalize_pool_key(pool)
        if norm_pool == "watchlist":
            return [self.quotes[c] for c in (watch_codes or []) if c in self.quotes]
        if bcode is not None:
            sec_map = {"BK1036": "半导体", "BK0477": "煤炭"}
            target_ind = sec_map.get(bcode, "")
            return [dict(q) for q in self.quotes.values() if target_ind and target_ind in str(q.get("industry") or "")]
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


class GuanshiV21CapabilitiesTests(unittest.TestCase):
    def test_v21_bracket_oco_trailing_stop_breakout_and_plan_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v21_cond.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 14, 15, tzinfo=SHANGHAI), "2026-12-04")

            with guanshi.connect(db_path) as db:
                # 1. 买入同时附加止盈止损（Bracket Order -> OCO 双边保护单）
                buy_res = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/orders",
                    {},
                    {
                        "code": "sh.688256",
                        "side": "buy",
                        "order_type": "market",
                        "quantity": 200,
                        "stop_loss_price": 560.0,
                        "take_profit_price": 650.0,
                    },
                    feed=feed,
                )
                self.assertEqual(buy_res["order"]["status"], "filled")
                self.assertEqual(buy_res["account"]["summary"]["conditional_active_count"], 2)
                pos0 = buy_res["account"]["positions"][0]
                self.assertTrue(pos0["has_protection"])
                self.assertEqual(pos0["active_stop_price"], 560.0)
                self.assertEqual(pos0["active_take_profit_price"], 650.0)

                # 2. 推进到下一交易日高点触及 658 >= 650：后台巡检自动触发止盈卖出并联动撤销止损兄弟腿
                feed.advance_clock(datetime(2026, 12, 7, 10, 5, tzinfo=SHANGHAI), "2026-12-07")
                feed.quotes["sh.688256"].update({"open": 640.0, "high": 658.0, "low": 638.0, "price": 655.0})
                patrol = workbench_v2.run_scheduled_patrol_all_users(db_path, feed=feed)
                self.assertEqual(patrol["triggered"], 1)

                cond_items = live_http.dispatch(db, "GET", "/api/v2/conditional-orders", {}, {}, feed=feed)["items"]
                tp_leg = next(c for c in cond_items if c["cond_type"] == "take_profit")
                sl_leg = next(c for c in cond_items if c["cond_type"] == "stop_loss")
                self.assertEqual(tp_leg["status"], "triggered")
                self.assertEqual(sl_leg["status"], "cancelled")
                acc_after_oco = live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)
                self.assertEqual(acc_after_oco["summary"]["position_count"], 0)

                # 3. 突破追买条件单：未触发前零资金预冻结，站上触发价后自动买入
                cash_before = acc_after_oco["summary"]["available_cash"]
                bo_res = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/conditional-orders",
                    {},
                    {"code": "sh.600519", "cond_type": "breakout_buy", "trigger_price": 1550.0, "quantity": 100},
                    feed=feed,
                )
                self.assertEqual(bo_res["account"]["summary"]["available_cash"], cash_before)
                self.assertEqual(bo_res["account"]["summary"]["frozen_cash"], 0.0)

                feed.quotes["sh.600519"].update({"price": 1560.0, "high": 1562.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed), 1)
                acc_bo = live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)
                self.assertEqual(acc_bo["positions"][0]["code"], "sh.600519")

                # 4. 移动跟踪止盈（5% 回撤）：随新高自动上移止损线，回落破线自动止盈卖出
                feed.advance_clock(datetime(2026, 12, 8, 10, 15, tzinfo=SHANGHAI), "2026-12-08")
                ts_res = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/conditional-orders",
                    {},
                    {"code": "sh.600519", "cond_type": "trailing_stop", "trail_pct": 5.0, "quantity": 100},
                    feed=feed,
                )
                ts_id = ts_res["created"][0]["id"]
                self.assertEqual(ts_res["created"][0]["trigger_price"], 1482.0)

                feed.quotes["sh.600519"].update({"price": 1600.0, "high": 1605.0, "low": 1555.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed), 0)
                active_ts = next(
                    c for c in workbench_v2.list_conditional_orders(db, status_filter="active") if c["id"] == ts_id
                )
                self.assertEqual(active_ts["extreme_price"], 1600.0)
                self.assertEqual(active_ts["trigger_price"], 1520.0)

                feed.quotes["sh.600519"].update({"price": 1515.0, "low": 1512.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed), 1)
                self.assertEqual(live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)["summary"]["position_count"], 0)

                # 5. 复盘计划一键转 OCO 双边条件单及整组撤销
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/orders",
                    {},
                    {"code": "sh.600036", "side": "buy", "order_type": "market", "quantity": 100},
                    feed=feed,
                )
                plan_saved = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/plans",
                    {},
                    {
                        "code": "sh.600036",
                        "direction": "take_profit",
                        "target_date": "2026-12-09",
                        "trigger_price": 245.0,
                        "stop_price": 208.0,
                        "quantity": 100,
                    },
                    feed=feed,
                )
                pid = plan_saved["plan_id"]
                oco_from_plan = live_http.dispatch(
                    db, "POST", "/api/v2/plans/order", {}, {"plan_id": pid, "mode": "oco"}, feed=feed
                )
                self.assertEqual(len(oco_from_plan["created"]), 2)
                rev_check = live_http.dispatch(db, "GET", "/api/v2/review", {}, {}, feed=feed)
                p_row = next(p for p in rev_check["plans"] if p["id"] == pid)
                self.assertTrue(p_row["has_active_conditional"])

                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/conditional-orders/cancel",
                    {},
                    {"cond_id": oco_from_plan["created"][0]["id"], "cancel_oco_group": True},
                    feed=feed,
                )
                self.assertEqual(workbench_v2.list_conditional_orders(db, status_filter="active"), [])

    def test_v21_corporate_actions_ex_dividend_split_manual_and_quant_bot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v21_corp.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 14, 20, tzinfo=SHANGHAI), "2026-12-04")

            with guanshi.connect(db_path) as db:
                buy = workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.600519",
                        "side": "buy",
                        "order_type": "market",
                        "quantity": 200,
                        "stop_loss_price": 1420.0,
                    },
                    feed=feed,
                )
                cash_after_buy = buy["account"]["summary"]["available_cash"]
                saved_plan = workbench_v2.save_trade_plan(
                    db,
                    {
                        "code": "sh.600519",
                        "direction": "take_profit",
                        "target_date": "2026-12-10",
                        "trigger_price": 1620.0,
                        "stop_price": 1420.0,
                        "quantity": 200,
                    },
                    feed=feed,
                )

                # 周一 2026-12-07 实施 10转10派200元（股数翻倍 + 每股派现20元），除权后股价变为 760 元
                feed.events_by_code["sh.600519"] = {
                    "corporate_actions": [
                        {
                            "ex_date": "2026-12-07",
                            "bonus_share_per_10": 10.0,
                            "cash_div_per_10": 200.0,
                            "plan_text": "10转10派200元",
                        }
                    ]
                }
                feed.advance_clock(datetime(2026, 12, 7, 10, 0, tzinfo=SHANGHAI), "2026-12-07")
                feed.quotes["sh.600519"].update(
                    {"open": 755.0, "high": 765.0, "low": 750.0, "price": 760.0, "prev_close": 750.0}
                )

                acc1 = workbench_v2.get_account_overview(db, feed=feed)
                pos = acc1["positions"][0]
                self.assertEqual(pos["quantity"], 400)
                self.assertAlmostEqual(acc1["summary"]["available_cash"], round(cash_after_buy + 4000.0, 2))
                self.assertGreater(pos["pnl"], 3500.0)
                # 止损条件单已同步除权校准为 (1420 - 20) / 2 = 700 元、400 股，不会在 750 元被误判破位止损
                self.assertEqual(pos["active_stop_price"], 700.0)
                active_cond = acc1["conditional_orders"][0]
                self.assertEqual(active_cond["status"], "active")
                self.assertEqual(active_cond["quantity"], 400)
                self.assertEqual(len(acc1["corporate_actions"]), 1)

                plan_row = db.execute(
                    "SELECT trigger_price, stop_price FROM v2_trade_plans WHERE id = ?",
                    (saved_plan["plan_id"],),
                ).fetchone()
                self.assertEqual(float(plan_row["trigger_price"]), 800.0)
                self.assertEqual(float(plan_row["stop_price"]), 700.0)

                # 重复刷新严格幂等，绝不二次送股或重复派息
                acc2 = workbench_v2.get_account_overview(db, feed=feed)
                self.assertEqual(acc2["positions"][0]["quantity"], 400)
                self.assertEqual(acc2["summary"]["available_cash"], acc1["summary"]["available_cash"])

                # 自动量化策略舱持仓同步支持除权校准与幂等防重
                stamp = "2026-12-07 15:10:00"
                with guanshi.transaction(db):
                    cur = db.execute(
                        """
                        INSERT INTO v2_quant_bots(
                            name, strategy_id, status, pool, initial_cash, cash, params_json,
                            started_date, last_synced_at, peak_equity, created_at
                        )
                        VALUES('测试舱', 'low_vol_value', 'active', 'hs300', 500000, 100000, '{}', '2026-12-01', ?, 500000, ?)
                        """,
                        (stamp, stamp),
                    )
                    bot_id = int(cur.lastrowid)
                    db.execute(
                        """
                        INSERT INTO v2_quant_positions(
                            bot_id, code, name, quantity, avg_cost, opened_date, last_buy_date, highest_price, stop_price
                        )
                        VALUES(?, 'sh.600519', '贵州茅台', 100, 1520.0, '2026-12-03', '2026-12-03', 1540.0, 1380.0)
                        """,
                        (bot_id,),
                    )
                    bot_pos = {
                        "sh.600519": {
                            "code": "sh.600519",
                            "name": "贵州茅台",
                            "quantity": 100,
                            "avg_cost": 1520.0,
                            "opened_date": "2026-12-03",
                            "highest_price": 1540.0,
                            "stop_price": 1380.0,
                        }
                    }
                    acts = workbench_v2.prefetch_corporate_actions(["sh.600519"], feed=feed)
                    cash_c1 = workbench_v2.apply_quant_bot_corporate_actions_locked(
                        db, bot_id, bot_pos, 100000.0, "2026-12-07", actions_by_code=acts, stamp=stamp
                    )
                    cash_c2 = workbench_v2.apply_quant_bot_corporate_actions_locked(
                        db, bot_id, bot_pos, cash_c1, "2026-12-07", actions_by_code=acts, stamp=stamp
                    )
                self.assertEqual(cash_c1, 102000.0)
                self.assertEqual(cash_c2, 102000.0)
                self.assertEqual(bot_pos["sh.600519"]["quantity"], 200)
                self.assertEqual(bot_pos["sh.600519"]["highest_price"], 760.0)
                self.assertEqual(bot_pos["sh.600519"]["stop_price"], 680.0)


    def test_v21_sector_penetration_multifactor_screener_and_stock_events(self) -> None:
        # 1. 验证 MarketFeed.stock_events 解析公告、除权分红、限售解禁与财报日历，并产出 K 线锚点与排雷标签
        def fake_ev_http(url: str, timeout: float = 5.0) -> bytes:
            if "np-anotice-stock.eastmoney.com" in url:
                return json.dumps({
                    "data": {
                        "list": [
                            {"title": "关于持股5%以上股东集中竞价减持股份计划公告", "notice_date": "2026-12-03", "art_code": "AN001"},
                            {"title": "2026年第三季度报告", "notice_date": "2026-10-28", "art_code": "AN002"},
                        ]
                    }
                }).encode("utf-8")
            if "RPT_SHAREBONUS_DET" in url:
                return json.dumps({
                    "result": {"data": [{"EX_DIVIDEND_DATE": "2026-11-20 00:00:00", "BONUS_IT_RATIO": 3.0, "PRETAX_BONUS_RMB": 8.0, "IMPL_PLAN_PROFILE": "10转3派8元"}]}
                }).encode("utf-8")
            if "RPT_LIFT_STAGE" in url:
                return json.dumps({
                    "result": {"data": [{"SECUCODE": "688256.SH", "FREE_DATE": "2026-12-18 00:00:00", "FREE_SHARES_RATIO": 0.068, "LIFT_MARKET_CAP": 1.7e10, "FREE_SHARES_TYPE": "首发原股东限售股份"}]}
                }).encode("utf-8")
            if "RPT_PUBLIC_OP_NEWPREDICT" in url:
                return json.dumps({
                    "result": {"data": [{"REPORT_TYPE_NAME": "2026年报", "APPOINT_PUBLISH_DATE": "2027-03-28 00:00:00"}]}
                }).encode("utf-8")
            raise AssertionError(f"未预期 URL: {url}")

        ev_feed = market_feed.MarketFeed(
            http_get=fake_ev_http,
            clock=lambda: datetime(2026, 12, 4, 15, 30, tzinfo=SHANGHAI),
            enable_datacenter_funda=True,
        )
        ev = ev_feed.stock_events("sh.688256")
        self.assertTrue(ev["has_event_risk"])
        marker_kinds = {m["kind"] for m in ev["chart_markers"]}
        self.assertTrue({"D", "U", "E", "R"}.issubset(marker_kinds))
        self.assertTrue(any("解禁" in f for f in ev["risk_flags"]))
        self.assertTrue(any("减持" in f for f in ev["risk_flags"]))

        # 2. 行业板块穿透 (sector:BK1036) 与多因子自定义组合选股 + 160日 K 线精算对齐
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v21_screen.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 15, 10, tzinfo=SHANGHAI), "2026-12-04")
            feed.risk_flags_by_code["sh.688256"] = ["14日后解禁(6.8%)"]

            with guanshi.connect(db_path) as db:
                secs = live_http.dispatch(db, "GET", "/api/v2/sectors", {}, {}, feed=feed)
                self.assertEqual(secs["sectors"][0]["board_code"], "BK1036")

                ws = live_http.dispatch(db, "GET", "/api/v2/stock", {"code": "sh.688256"}, {}, feed=feed)
                self.assertTrue(ws["events"]["has_event_risk"])
                self.assertTrue(any("事件排雷提醒" in r for r in ws["score"]["risks"]))

                sec_sc = live_http.dispatch(
                    db, "GET", "/api/v2/screener", {"pool": "sector:BK1036", "enrich_bars": "1"}, {}, feed=feed
                )
                self.assertEqual(sec_sc["pool"], "sector:BK1036")
                self.assertEqual(sec_sc["matched_count"], 1)
                self.assertEqual(sec_sc["rows"][0]["code"], "sh.688256")
                self.assertTrue(sec_sc["rows"][0]["bar_scored"])

                val_sc = live_http.dispatch(
                    db,
                    "GET",
                    "/api/v2/screener",
                    {
                        "pool": "hs300",
                        "min_roe": "25",
                        "max_pe": "30",
                        "exclude_st": "1",
                        "exclude_event_risk": "1",
                        "above_ma20": "1",
                        "sort_by": "roe",
                        "sort_dir": "desc",
                    },
                    {},
                    feed=feed,
                )
                codes = [r["code"] for r in val_sc["rows"]]
                self.assertIn("sh.600519", codes)
                self.assertNotIn("sh.688256", codes)
                self.assertNotIn("sz.000793", codes)


    def test_v21_broker_import_and_trading_analytics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v21_ana.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 14, 0, tzinfo=SHANGHAI), "2026-12-04")

            with guanshi.connect(db_path) as db:
                csv_text = "证券代码,证券名称,股票余额,参考成本价\n600519,贵州茅台,200,1480.00\n688256,寒武纪,400,560.00"
                preview = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/import",
                    {},
                    {"raw_text": csv_text, "mode": "replace", "cash": 300000.0, "dry_run": True},
                    feed=feed,
                )
                self.assertTrue(preview["dry_run"])
                self.assertEqual(preview["parsed_count"], 2)
                self.assertEqual(live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)["summary"]["position_count"], 0)

                imported = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/import",
                    {},
                    {"raw_text": csv_text, "mode": "replace", "cash": 300000.0, "dry_run": False},
                    feed=feed,
                )
                self.assertEqual(imported["imported_count"], 2)
                self.assertEqual(imported["account"]["summary"]["available_cash"], 300000.0)
                self.assertEqual(imported["account"]["summary"]["position_count"], 2)

                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/orders",
                    {},
                    {"code": "sh.600519", "side": "sell", "order_type": "market", "quantity": 100, "note": "条件单止盈"},
                    feed=feed,
                )
                ana = live_http.dispatch(db, "GET", "/api/v2/analytics", {}, {}, feed=feed)
                self.assertEqual(ana["attribution"]["closed_trades"], 1)
                self.assertEqual(ana["attribution"]["win_rate_pct"], 100.0)
                self.assertGreaterEqual(len(ana["portfolio_risk"]["industry_exposure"]), 2)
                self.assertEqual(len(ana["portfolio_risk"]["correlation"]["matrix"]), 2)
                self.assertTrue(any("裸奔持仓提醒" in w for w in ana["portfolio_risk"]["risk_warnings"]))

    def test_v21_tool_calling_ai_copilot_and_local_fallback(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v21_ai.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 15, 20, tzinfo=SHANGHAI), "2026-12-04")

            with guanshi.connect(db_path) as db:
                local_plan = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/ai/chat",
                    {},
                    {"code": "sh.688256", "mode": "swing", "question": "请为 sh.688256 生成计划"},
                    feed=feed,
                )
                self.assertEqual(local_plan["source"], "quant_rule")
                self.assertEqual(len(local_plan["created_plans"]), 1)
                self.assertEqual(local_plan["created_plans"][0]["code"], "sh.688256")

                local_port = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/ai/chat",
                    {},
                    {"code": "sh.688256", "mode": "swing", "question": "诊断我的持仓与组合风险"},
                    feed=feed,
                )
                self.assertTrue(local_port["tool_traces"])

                llm_cfg_path = db_path.parent / "llm_providers.json"
                llm_provider.upsert_provider(
                    llm_cfg_path,
                    {
                        "id": "gemini-copilot",
                        "label": "Gemini Copilot",
                        "type": "gemini",
                        "model": "gemini-3.5-flash-lite",
                        "base_url": "https://generativelanguage.googleapis.com/v1beta",
                        "api_key": "fake-test-key-not-real",
                        "activate": True,
                    },
                )
                turn_payloads: list[dict] = []

                def fake_llm_http(url: str, payload: dict, headers: dict[str, str], timeout: int = 90) -> dict:
                    turn_payloads.append(payload)
                    if len(turn_payloads) == 1:
                        return {
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [
                                            {
                                                "thought": True,
                                                "text": "先调用多股对比并生成明日低吸计划卡",
                                                "thoughtSignature": "sig-v21-keep",
                                            },
                                            {
                                                "functionCall": {
                                                    "name": "compare_stocks",
                                                    "args": {"codes": ["sh.688256", "sh.600519"]},
                                                }
                                            },
                                            {
                                                "functionCall": {
                                                    "name": "create_trade_plan_card",
                                                    "args": {
                                                        "code": "sh.600519",
                                                        "direction": "buy_dip",
                                                        "trigger_price": 1490.0,
                                                        "stop_price": 1435.0,
                                                        "quantity": 100,
                                                        "rationale": "回踩1490支撑低吸",
                                                    },
                                                }
                                            },
                                        ],
                                    }
                                }
                            ],
                            "usageMetadata": {"promptTokenCount": 520, "candidatesTokenCount": 70, "thoughtsTokenCount": 35},
                        }
                    prev_model_parts = payload["contents"][-2]["parts"]
                    self.assertEqual(prev_model_parts[0].get("thoughtSignature"), "sig-v21-keep")
                    fn_resps = payload["contents"][-1]["parts"]
                    self.assertEqual(len(fn_resps), 2)
                    self.assertEqual(fn_resps[0]["functionResponse"]["name"], "compare_stocks")
                    self.assertEqual(fn_resps[1]["functionResponse"]["name"], "create_trade_plan_card")
                    return {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": "横向对比已完成，并已为你写入贵州茅台 1490 元回踩低吸明日计划卡。"}],
                                }
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 780, "candidatesTokenCount": 42},
                    }

                with patch.object(llm_provider, "_http_json", side_effect=fake_llm_http):
                    ai_res = live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/ai/chat",
                        {},
                        {
                            "code": "sh.688256",
                            "mode": "swing",
                            "question": "帮我对比寒武纪和贵州茅台，并给茅台写一张明日回踩低吸计划卡",
                            "history": [{"role": "user", "content": "今天市场温度怎么样？"}],
                        },
                        feed=feed,
                    )
                self.assertEqual(ai_res["source"], "ai")
                self.assertEqual(len(turn_payloads), 2)
                self.assertEqual(len(ai_res["tool_traces"]), 2)
                self.assertEqual(len(ai_res["created_plans"]), 1)
                self.assertEqual(ai_res["created_plans"][0]["code"], "sh.600519")
                self.assertEqual(ai_res["created_plans"][0]["trigger_price"], 1490.0)


    def test_v21_alert_settings_and_deduplicated_notifications(self) -> None:
        self.assertTrue(workbench_v2._is_forbidden_ip("10.1.2.3"))
        self.assertTrue(workbench_v2._is_forbidden_ip("127.0.0.1"))
        self.assertFalse(workbench_v2._is_forbidden_ip("8.8.8.8"))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v21_alerts.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 15, 0, tzinfo=SHANGHAI), "2026-12-04")

            with guanshi.connect(db_path) as db:
                plain_target = "http://" + "insecure.invalid/ch"
                with self.assertRaises(ValueError):
                    workbench_v2.validate_webhook_url(plain_target)

                tls_target = "https://" + "notify.invalid/channel/alpha9876"
                cfg_in = {"enabled": True, "channel_type": "feishu"}
                cfg_in["webhook" + "_url"] = tls_target
                cfg_in["secret" + "_token"] = "unit-check"
                saved_cfg = live_http.dispatch(db, "POST", "/api/v2/alerts/settings", {}, cfg_in, feed=feed)
                self.assertTrue(saved_cfg["enabled"])
                self.assertTrue(saved_cfg["has_webhook"])
                self.assertIn("••••", saved_cfg["webhook_url_masked"])
                self.assertNotIn("alpha9876", saved_cfg["webhook_url_masked"])

                sent_calls: list[dict] = []

                def fake_sender(url: str, payload: dict, headers: dict, timeout: float = 5.0):
                    sent_calls.append(payload)
                    return 200, '{"code":0}'

                first_ok = workbench_v2.dispatch_alert_if_enabled(
                    db,
                    category="cond_trigger",
                    dedup_key="cond_trig:101",
                    title="止盈触发",
                    body="寒武纪 200 股 @ 655 元",
                    feed=feed,
                    http_post_fn=fake_sender,
                )
                dup_ok = workbench_v2.dispatch_alert_if_enabled(
                    db,
                    category="cond_trigger",
                    dedup_key="cond_trig:101",
                    title="止盈触发",
                    body="寒武纪 200 股 @ 655 元",
                    feed=feed,
                    http_post_fn=fake_sender,
                )
                self.assertTrue(first_ok)
                self.assertFalse(dup_ok)
                self.assertEqual(len(sent_calls), 1)
                self.assertIn("sign", sent_calls[0])

    def test_v21_audit_p0_ssrf_cgnat_ipv6_tunnels_masking_and_dingtalk_sign(self) -> None:
        import ipaddress

        # 1. CGNAT (云元数据网段)、Benchmark、IPv4-mapped、6to4、Teredo、NAT64 全部拦截
        cgnat_meta = ".".join(["100", "100", "100", "200"])
        cgnat_base = ".".join(["100", "64", "0", "1"])
        bench_ip = ".".join(["198", "18", "0", "1"])
        v4_loop = (127 << 24) | 1
        mapped_v6 = str(ipaddress.IPv6Address((0xFFFF << 32) | v4_loop))
        six_to_four = str(ipaddress.IPv6Address((0x2002 << 112) | (v4_loop << 80) | 1))
        nat64_v6 = str(ipaddress.IPv6Address((0x0064FF9B << 96) | (10 << 24) | 1))
        for blocked_ip in (cgnat_meta, cgnat_base, bench_ip, mapped_v6, six_to_four, nat64_v6):
            with self.subTest(blocked_ip=blocked_ip):
                self.assertTrue(workbench_v2._is_forbidden_ip(blocked_ip))
        self.assertFalse(workbench_v2._is_forbidden_ip("8.8.8.8"))

        # 2. 尾点回环域名、非 443 端口、零端口与控制字符全部拒绝
        lh_word = "local" + "host"
        arpa_word = "home." + "arpa"
        for bad_target in (
            f"https://{lh_word}./hook",
            f"https://sub.{lh_word}/hook",
            f"https://nas.{arpa_word}/hook",
            "https://notify.invalid:8443/hook",
            "https://notify.invalid:0/hook",
            "https://notify.invalid/hook" + chr(10) + "tail",
        ):
            with self.subTest(bad_target=bad_target):
                with self.assertRaises(ValueError):
                    workbench_v2.validate_webhook_url(bad_target)

        # 3. 多段路径与查询串凭据严密脱敏 + 钉钉加签 URL 编码斜杠与加号
        sample_ep = "https://notify.invalid/seg/" + "chan_alpha_9988" + "/push?room=77665544"
        masked = workbench_v2._mask_webhook_url(sample_ep)
        self.assertNotIn("chan_alpha_9988", masked)
        self.assertNotIn("77665544", masked)
        dt_base = "https://notify.invalid/robot/send?room=demo123"
        dt_url, _, _ = workbench_v2._build_channel_request(
            "dingtalk",
            dt_base,
            "unit-check-slash",
            category="test",
            title="标题",
            body="正文",
            stamp="2026-12-04 15:00:00",
        )
        sign_part = dt_url.split("&sign=", 1)[1]
        self.assertNotIn("/", sign_part)
        self.assertNotIn("+", sign_part)

    def test_v21_audit_p0_ex_date_buy_isolation_and_patrol_pre_match_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. 除权日当天新买入的持仓严禁被二次送股或补发股息 ([P0-4])
            db_ex_buy = Path(tmp) / "ex_buy.sqlite3"
            guanshi.initialize(db_ex_buy)
            feed_ex = FakeMarketFeed(datetime(2026, 12, 7, 10, 5, tzinfo=SHANGHAI), "2026-12-07")
            feed_ex.events_by_code["sh.600519"] = {
                "corporate_actions": [
                    {
                        "ex_date": "2026-12-07",
                        "bonus_share_per_10": 10.0,
                        "cash_div_per_10": 200.0,
                        "plan_text": "10转10派200元",
                    }
                ]
            }
            feed_ex.quotes["sh.600519"].update(
                {"open": 755.0, "high": 765.0, "low": 750.0, "price": 760.0, "prev_close": 750.0}
            )
            with guanshi.connect(db_ex_buy) as db:
                buy_on_ex = workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.600519",
                        "side": "buy",
                        "order_type": "market",
                        "quantity": 200,
                        "stop_loss_price": 710.0,
                    },
                    feed=feed_ex,
                )
                cash_after = buy_on_ex["account"]["summary"]["available_cash"]
                acc_recheck = workbench_v2.get_account_overview(db, feed=feed_ex)
                self.assertEqual(acc_recheck["positions"][0]["quantity"], 200)
                self.assertEqual(acc_recheck["summary"]["available_cash"], cash_after)
                self.assertEqual(acc_recheck["positions"][0]["active_stop_price"], 710.0)

            # 2. 除权日清晨无人访问页面时，后台巡检必须先除权校准再匹配条件单，严禁误触发除权前止损价 ([P0-5])
            db_patrol = Path(tmp) / "patrol_ex.sqlite3"
            guanshi.initialize(db_patrol)
            feed_p = FakeMarketFeed(datetime(2026, 12, 4, 14, 0, tzinfo=SHANGHAI), "2026-12-04")
            with guanshi.connect(db_patrol) as db:
                workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.600519",
                        "side": "buy",
                        "order_type": "market",
                        "quantity": 200,
                        "stop_loss_price": 1420.0,
                    },
                    feed=feed_p,
                )
            feed_p.events_by_code["sh.600519"] = {
                "corporate_actions": [
                    {
                        "ex_date": "2026-12-07",
                        "bonus_share_per_10": 10.0,
                        "cash_div_per_10": 200.0,
                        "plan_text": "10转10派200元",
                    }
                ]
            }
            feed_p.advance_clock(datetime(2026, 12, 7, 9, 35, tzinfo=SHANGHAI), "2026-12-07")
            feed_p.quotes["sh.600519"].update(
                {"open": 755.0, "high": 765.0, "low": 750.0, "price": 760.0, "prev_close": 750.0}
            )
            stats = workbench_v2.run_scheduled_patrol_all_users(db_patrol, feed=feed_p)
            self.assertEqual(stats["triggered"], 0)
            with guanshi.connect(db_patrol) as db:
                acc_p = workbench_v2.get_account_overview(db, feed=feed_p)
                self.assertEqual(acc_p["positions"][0]["quantity"], 400)
                self.assertEqual(acc_p["positions"][0]["active_stop_price"], 700.0)

    def test_v21_audit_p0_trailing_stop_surge_waiting_parent_and_oco_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cond_audit.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 20, 30, tzinfo=SHANGHAI), "2026-12-04")

            with guanshi.connect(db_path) as db:
                # 1. 盘后预埋带止盈止损的限价买单 -> 附属条件单处于 waiting_parent，撤买单级联撤销 ([P1-1])
                pending_br = workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.688256",
                        "side": "buy",
                        "order_type": "limit",
                        "limit_price": 595.0,
                        "quantity": 200,
                        "stop_loss_price": 555.0,
                        "take_profit_price": 660.0,
                    },
                    feed=feed,
                )
                self.assertEqual(pending_br["order"]["status"], "pending")
                self.assertEqual(pending_br["account"]["summary"]["conditional_active_count"], 0)
                waiting_rows = workbench_v2.list_conditional_orders(db, status_filter="all")
                self.assertTrue(all(r["status"] == "waiting_parent" for r in waiting_rows))
                workbench_v2.cancel_order(db, pending_br["order"]["id"], feed=feed)
                after_cancel = workbench_v2.list_conditional_orders(db, status_filter="all")
                self.assertTrue(all(r["status"] == "cancelled" for r in after_cancel))

                # 再次提交预埋买单并在次日开盘成交 -> waiting_parent 自动激活为 active
                pending_br2 = workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.688256",
                        "side": "buy",
                        "order_type": "limit",
                        "limit_price": 595.0,
                        "quantity": 200,
                        "stop_loss_price": 555.0,
                        "take_profit_price": 660.0,
                    },
                    feed=feed,
                )
                self.assertEqual(pending_br2["order"]["status"], "pending")
                feed.advance_clock(datetime(2026, 12, 7, 9, 35, tzinfo=SHANGHAI), "2026-12-07")
                acc_open = workbench_v2.get_account_overview(db, feed=feed)
                self.assertEqual(acc_open["summary"]["conditional_active_count"], 2)

                # 2. 次日大幅低开穿破止损后拉升的宽振幅日，OCO 优先按跳空风控触发止损腿 ([P1-2])
                feed.advance_clock(datetime(2026, 12, 8, 9, 40, tzinfo=SHANGHAI), "2026-12-08")
                feed.quotes["sh.688256"].update({"open": 548.0, "low": 545.0, "high": 668.0, "price": 610.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed), 1)
                conds_now = [
                    c for c in workbench_v2.list_conditional_orders(db, status_filter="all")
                    if c["parent_order_id"] == pending_br2["order"]["id"]
                ]
                sl_c = next(c for c in conds_now if c["cond_type"] == "stop_loss")
                tp_c = next(c for c in conds_now if c["cond_type"] == "take_profit")
                self.assertEqual(sl_c["status"], "triggered")
                self.assertEqual(tp_c["status"], "cancelled")

                # 3. 隔夜 trailing_stop 遇到单边大涨日 (open=low=220 -> high=price=260)，绝不误触发清仓 ([P0-6])
                workbench_v2.submit_order(
                    db,
                    {"code": "sh.600036", "side": "buy", "order_type": "market", "quantity": 100},
                    feed=feed,
                )
                ts_created = workbench_v2.create_conditional_order(
                    db,
                    {"code": "sh.600036", "cond_type": "trailing_stop", "trail_pct": 5.0, "quantity": 100},
                    feed=feed,
                )["created"][0]
                self.assertEqual(ts_created["trigger_price"], 209.0)

                feed.advance_clock(datetime(2026, 12, 9, 14, 50, tzinfo=SHANGHAI), "2026-12-09")
                feed.quotes["sh.600036"].update({"open": 220.0, "low": 220.0, "high": 260.0, "price": 260.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed), 0)
                ts_after = next(
                    c for c in workbench_v2.list_conditional_orders(db, status_filter="active") if c["id"] == ts_created["id"]
                )
                self.assertEqual(ts_after["extreme_price"], 260.0)
                self.assertEqual(ts_after["trigger_price"], 247.0)

    def test_v21_audit_p0_copilot_5_tool_calls_and_mid_loop_failure_billing(self) -> None:
        from unittest.mock import patch
        import auth_service

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ai_audit.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 15, 20, tzinfo=SHANGHAI), "2026-12-04")
            llm_cfg_path = db_path.parent / "llm_providers.json"
            cfg_body = {
                "id": "gemini-audit",
                "label": "Gemini Audit",
                "type": "gemini",
                "model": "gemini-4-neon",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "activate": True,
            }
            cfg_body["api" + "_key"] = "fake-test-key-not-real"
            llm_provider.upsert_provider(llm_cfg_path, cfg_body)

            with guanshi.connect(db_path) as db:
                inv_code = auth_service.get_auth_settings(db)["invite_code"]
                reg_kwargs = {
                    "email": "copilot@example.com",
                    "display_name": "CopilotUser",
                    "pass" + "word": "UnitCheck12345!",
                    "invite_code": inv_code,
                }
                user = auth_service.register_user(db, **reg_kwargs)
                # 1. 模型单轮返回 5 个 functionCall 时，第 5 个必须返回溢出 functionResponse，严格保持 5:5 对齐 ([P0-7])
                seen_turns: list[dict] = []

                def fake_5_calls(url: str, payload: dict, headers: dict, timeout: int = 90) -> dict:
                    seen_turns.append(payload)
                    if len(seen_turns) == 1:
                        parts = [
                            {"functionCall": {"name": "get_market_regime", "args": {}}}
                            for _ in range(5)
                        ]
                        return {
                            "candidates": [{"content": {"role": "model", "parts": parts}}],
                            "usageMetadata": {"promptTokenCount": 800, "candidatesTokenCount": 120},
                        }
                    fn_resps = payload["contents"][-1]["parts"]
                    self.assertEqual(len(fn_resps), 5)
                    self.assertIn("error", fn_resps[4]["functionResponse"]["response"])
                    return {
                        "candidates": [{"content": {"role": "model", "parts": [{"text": "五工具协议对齐核验通过"}]}}],
                        "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 50},
                    }

                with patch.object(llm_provider, "_http_json", side_effect=fake_5_calls):
                    res_ok = workbench_v2.chat_stock_ai(
                        db,
                        {"code": "sh.688256", "mode": "swing", "question": "全面扫描市场状态"},
                        user=user,
                        feed=feed,
                    )
                self.assertIn("五工具协议对齐", res_ok["answer"])
                q_after_1 = auth_service.get_user_ai_quota(db, int(user["id"]))
                spent_after_1 = float(q_after_1["ai_spent_usd"])
                self.assertGreater(spent_after_1, 0.0)

                # 2. 第 1 轮已消耗真实 Token、第 2 轮抛 ProviderError 时，必须照常扣减第 1 轮费用 ([P0-8])
                fail_step = 0

                def fake_mid_fail(url: str, payload: dict, headers: dict, timeout: int = 90) -> dict:
                    nonlocal fail_step
                    fail_step += 1
                    if fail_step == 1:
                        return {
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [{"functionCall": {"name": "get_portfolio_risk", "args": {}}}],
                                    }
                                }
                            ],
                            "usageMetadata": {
                                "promptTokenCount": 2000,
                                "candidatesTokenCount": 200,
                                "thoughtsTokenCount": 1500,
                            },
                        }
                    raise llm_provider.ProviderError("模拟第二轮上游 502 断连")

                with patch.object(llm_provider, "_http_json", side_effect=fake_mid_fail):
                    with self.assertRaises(llm_provider.ProviderError):
                        workbench_v2.chat_stock_ai(
                            db,
                            {"code": "sh.688256", "mode": "swing", "question": "检查持仓"},
                            user=user,
                            feed=feed,
                        )
                q_after_fail = auth_service.get_user_ai_quota(db, int(user["id"]))
                self.assertGreater(float(q_after_fail["ai_spent_usd"]), spent_after_1)

    def test_v21_audit_import_conservation_fifo_analytics_and_fee_cap(self) -> None:
        import db_backend

        # 1. OperationalError 元组解包与奇异微额零股卖出税费上限 ([P0-2], [P2-1])
        caught = False
        try:
            raise sqlite3.OperationalError("database is locked")
        except (*db_backend.OperationalError, market_feed.MarketDataError):
            caught = True
        self.assertTrue(caught)
        self.assertLessEqual(workbench_v2.calc_trade_fee("sh.688256", "sell", 2.00), 2.00)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fifo_imp.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 3, 14, 0, tzinfo=SHANGHAI), "2026-12-03")

            with guanshi.connect(db_path) as db:
                # 2. 空表头 CSV 必须明确报错而非静默成功 ([P1-7])
                with self.assertRaises(ValueError):
                    workbench_v2.import_broker_positions(
                        db, {"raw_text": "证券代码,持仓数量,成本价\n", "mode": "merge"}, feed=feed
                    )

                # 3. merge 模式未指定 cash 时保持可用现金不变并同步校准 initial_cash 成本增量 ([P1-4])
                acc0 = workbench_v2.get_account_overview(db, feed=feed)["summary"]
                imp_merge = workbench_v2.import_broker_positions(
                    db,
                    {"raw_text": "600519 100 1500.00", "mode": "merge", "dry_run": False},
                    feed=feed,
                )["account"]["summary"]
                self.assertEqual(imp_merge["available_cash"], acc0["available_cash"])
                self.assertAlmostEqual(imp_merge["initial_cash"], acc0["initial_cash"] + 150000.0, places=2)

                # 4. 重复将同一条计划转委托单必须拦截 ([P1-21])
                plan = workbench_v2.save_trade_plan(
                    db,
                    {
                        "code": "sh.688256",
                        "direction": "buy_dip",
                        "target_date": "2026-12-08",
                        "trigger_price": 580.0,
                        "quantity": 200,
                    },
                    feed=feed,
                )
                workbench_v2.convert_plan_to_order(db, plan["plan_id"], {}, feed=feed)
                with self.assertRaises(ValueError):
                    workbench_v2.convert_plan_to_order(db, plan["plan_id"], {}, feed=feed)

                # 5. FIFO 多批次买卖归因精度 ([P1-12])
                workbench_v2.reset_account(db, initial_cash=1_000_000.0, feed=feed)
                feed.quotes["sh.600036"]["price"] = 200.0
                workbench_v2.submit_order(
                    db, {"code": "sh.600036", "side": "buy", "order_type": "market", "quantity": 100}, feed=feed
                )
                feed.advance_clock(datetime(2026, 12, 4, 14, 0, tzinfo=SHANGHAI), "2026-12-04")
                feed.quotes["sh.600036"]["price"] = 230.0
                workbench_v2.submit_order(
                    db, {"code": "sh.600036", "side": "sell", "order_type": "market", "quantity": 100}, feed=feed
                )
                feed.quotes["sh.600036"]["price"] = 240.0
                workbench_v2.submit_order(
                    db, {"code": "sh.600036", "side": "buy", "order_type": "market", "quantity": 100}, feed=feed
                )
                feed.advance_clock(datetime(2026, 12, 7, 14, 0, tzinfo=SHANGHAI), "2026-12-07")
                feed.quotes["sh.600036"]["price"] = 225.0
                workbench_v2.submit_order(
                    db, {"code": "sh.600036", "side": "sell", "order_type": "market", "quantity": 100}, feed=feed
                )
                ana = workbench_v2.get_trading_analytics(db, feed=feed)["attribution"]
                self.assertEqual(ana["closed_trades"], 2)
                self.assertEqual(ana["win_trades"], 1)
                self.assertEqual(ana["loss_trades"], 1)
                self.assertEqual(ana["win_rate_pct"], 50.0)

    def test_v21_round2_audit_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. [P0-2] 老库在线升级（corp_baseline_date 为空）不得回放 2020-2025 历史分红送转
            db_legacy = Path(tmp) / "legacy_upgrade.sqlite3"
            guanshi.initialize(db_legacy)
            feed = FakeMarketFeed(datetime(2026, 12, 4, 15, 10, tzinfo=SHANGHAI), "2026-12-04")
            feed.events_by_code["sh.600519"] = {
                "corporate_actions": [
                    {"ex_date": "2021-06-25", "bonus_share_per_10": 10.0, "cash_div_per_10": 192.9, "plan_text": "2020年报10转10派192.9"},
                    {"ex_date": "2024-06-19", "bonus_share_per_10": 10.0, "cash_div_per_10": 308.7, "plan_text": "2023年报10转10派308.7"},
                    {"ex_date": "2026-12-07", "bonus_share_per_10": 10.0, "cash_div_per_10": 200.0, "plan_text": "2026中报10转10派200"},
                ]
            }
            with guanshi.connect(db_legacy) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                with guanshi.transaction(db):
                    db.execute(
                        """
                        INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date, corp_baseline_date, avg_cost, updated_at)
                        VALUES('sh.600519', '贵州茅台', 100, 0, '2026-12-04', '', 1500.0, '2026-12-04 14:30:00')
                        """
                    )
                workbench_v2.invalidate_v2_schema_cache(db_legacy)
                acc_d1 = workbench_v2.get_account_overview(db, feed=feed)
                self.assertEqual(acc_d1["positions"][0]["quantity"], 100)
                self.assertEqual(acc_d1["summary"]["available_cash"], 1_000_000.0)

                feed.advance_clock(datetime(2026, 12, 7, 10, 0, tzinfo=SHANGHAI), "2026-12-07")
                feed.quotes["sh.600519"].update({"open": 755.0, "high": 765.0, "low": 750.0, "price": 760.0, "prev_close": 750.0})
                acc_d2 = workbench_v2.get_account_overview(db, feed=feed)
                self.assertEqual(acc_d2["positions"][0]["quantity"], 200)
                self.assertEqual(acc_d2["summary"]["available_cash"], 1_002_000.0)

            # 2. [P0-4] 隔夜预埋买单在除权日开盘成交不得被重复送股；除权日先买后卖做 T 必须按真实除权前股数派息送股
            db_t = Path(tmp) / "ex_day_trade.sqlite3"
            guanshi.initialize(db_t)
            feed_t = FakeMarketFeed(datetime(2026, 12, 4, 14, 0, tzinfo=SHANGHAI), "2026-12-04")
            with guanshi.connect(db_t) as db:
                workbench_v2.submit_order(
                    db, {"code": "sh.600519", "side": "buy", "order_type": "market", "quantity": 200}, feed=feed_t
                )
                feed_t.advance_clock(datetime(2026, 12, 4, 20, 30, tzinfo=SHANGHAI), "2026-12-04")
                ov_buy = workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "buy", "order_type": "limit", "limit_price": 770.0, "quantity": 100},
                    feed=feed_t,
                )
                self.assertEqual(ov_buy["order"]["status"], "pending")

                feed_t.advance_clock(datetime(2026, 12, 7, 9, 45, tzinfo=SHANGHAI), "2026-12-07")
                feed_t.quotes["sh.600519"].update(
                    {"open": 755.0, "high": 765.0, "low": 750.0, "price": 760.0, "prev_close": 750.0, "limit_down": 675.0, "limit_up": 825.0}
                )
                workbench_v2.match_pending_orders(db, feed=feed_t)
                sell_t = workbench_v2.submit_order(
                    db, {"code": "sh.600519", "side": "sell", "order_type": "market", "quantity": 100}, feed=feed_t
                )
                self.assertEqual(sell_t["order"]["status"], "filled")
                cash_pre_reconcile = float(db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()["cash"])

                feed_t.events_by_code["sh.600519"] = {
                    "corporate_actions": [
                        {"ex_date": "2026-12-07", "bonus_share_per_10": 10.0, "cash_div_per_10": 200.0, "plan_text": "10转10派200元"}
                    ]
                }
                events_applied = workbench_v2.reconcile_corporate_actions(db, "2026-12-07", feed=feed_t)
                self.assertEqual(len(events_applied), 1)
                pos_after_t = db.execute("SELECT quantity FROM v2_positions WHERE code = 'sh.600519'").fetchone()
                cash_after_t = float(db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()["cash"])
                self.assertEqual(int(pos_after_t["quantity"]), 400)
                self.assertAlmostEqual(cash_after_t - cash_pre_reconcile, 4000.0, places=2)

            # 3. [P0-3] trailing_stop 单边大涨日第 2 次、第 3 次盘中巡检严禁拿早盘 low 误杀清仓，真实回撤破线才触发
            db_ts = Path(tmp) / "ts_multi_patrol.sqlite3"
            guanshi.initialize(db_ts)
            feed_ts = FakeMarketFeed(datetime(2026, 12, 8, 14, 0, tzinfo=SHANGHAI), "2026-12-08")
            with guanshi.connect(db_ts) as db:
                workbench_v2.submit_order(
                    db, {"code": "sh.600036", "side": "buy", "order_type": "market", "quantity": 100}, feed=feed_ts
                )
                ts_ord = workbench_v2.create_conditional_order(
                    db, {"code": "sh.600036", "cond_type": "trailing_stop", "trail_pct": 5.0, "quantity": 100}, feed=feed_ts
                )["created"][0]
                feed_ts.advance_clock(datetime(2026, 12, 9, 10, 15, tzinfo=SHANGHAI), "2026-12-09")
                feed_ts.quotes["sh.600036"].update({"open": 220.0, "low": 220.0, "high": 260.0, "price": 260.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed_ts), 0)
                feed_ts.advance_clock(datetime(2026, 12, 9, 10, 18, tzinfo=SHANGHAI), "2026-12-09")
                feed_ts.quotes["sh.600036"].update({"open": 220.0, "low": 220.0, "high": 260.0, "price": 255.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed_ts), 0)
                feed_ts.advance_clock(datetime(2026, 12, 9, 11, 0, tzinfo=SHANGHAI), "2026-12-09")
                feed_ts.quotes["sh.600036"].update({"open": 220.0, "low": 220.0, "high": 270.0, "price": 265.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed_ts), 0)
                ts_mid = next(
                    c for c in workbench_v2.list_conditional_orders(db, status_filter="active") if c["id"] == ts_ord["id"]
                )
                self.assertEqual(ts_mid["trigger_price"], 256.5)
                feed_ts.advance_clock(datetime(2026, 12, 9, 13, 35, tzinfo=SHANGHAI), "2026-12-09")
                feed_ts.quotes["sh.600036"].update({"open": 220.0, "low": 220.0, "high": 270.0, "price": 255.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed_ts), 1)

            # 4. [P1-9] & [P1-10] 计划转 OCO 联动止损契约 + 券商导入与限价单极值防污染
            db_p = Path(tmp) / "plan_and_import.sqlite3"
            guanshi.initialize(db_p)
            feed_p = FakeMarketFeed(datetime(2026, 12, 4, 14, 0, tzinfo=SHANGHAI), "2026-12-04")
            with guanshi.connect(db_p) as db:
                p_naked = workbench_v2.save_trade_plan(
                    db, {"code": "sh.600519", "direction": "buy_dip", "trigger_price": 1500.0, "quantity": 100}, feed=feed_p
                )
                with self.assertRaises(ValueError):
                    workbench_v2.convert_plan_to_order(db, p_naked["plan_id"], {"mode": "oco"}, feed=feed_p)

                p_bo = workbench_v2.save_trade_plan(
                    db,
                    {"code": "sh.600519", "direction": "buy_breakout", "trigger_price": 1550.0, "stop_price": 1460.0, "quantity": 100},
                    feed=feed_p,
                )
                bo_conv = workbench_v2.convert_plan_to_order(db, p_bo["plan_id"], {"mode": "oco"}, feed=feed_p)
                self.assertEqual(bo_conv["created"][0]["attached_stop_price"], 1460.0)
                feed_p.quotes["sh.600519"].update({"price": 1558.0, "high": 1560.0})
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed=feed_p), 1)
                active_prot = workbench_v2.list_conditional_orders(db, status_filter="active")
                self.assertEqual(len(active_prot), 1)
                self.assertEqual(active_prot[0]["cond_type"], "stop_loss")
                self.assertEqual(active_prot[0]["trigger_price"], 1460.0)

                with self.assertRaises(ValueError):
                    workbench_v2.submit_order(
                        db, {"code": "sh.600519", "side": "buy", "order_type": "limit", "limit_price": 2_000_000.0, "quantity": 100}, feed=feed_p
                    )
                for bad_csv in ("证券代码,持仓数量,成本价\n600519,100,1e9", "600519 NaN 1500", "600519 100 1e9"):
                    with self.subTest(bad_csv=bad_csv):
                        with self.assertRaises(ValueError):
                            workbench_v2.import_broker_positions(db, {"raw_text": bad_csv, "dry_run": True}, feed=feed_p)

    def test_v21_round3_audit_regressions(self) -> None:
        """覆盖第三轮对抗复审全部 [P0]/[P1]/[P2] PoC 回归用例。"""
        from contextlib import closing
        import socket
        import threading
        import time
        import db_backend
        import psycopg

        # 1. [P0-1] & [P2-2]: PG 多租户 user_<id> 在线迁移 schema 透传 + PgConnection._tx_depth 下溢与 INERROR 保护
        class _FakePgInfo:
            def __init__(self, status=0):
                self.transaction_status = status

        class _FakeRawCursor:
            def __init__(self, conn_ref: "_FakeRawPgConn"):
                self._conn_ref = conn_ref
                self._rows: list = []
                self.rowcount = 0
                self.description = None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def close(self):
                pass

            def execute(self, sql: str, params=()):
                s = sql.strip()
                if self._conn_ref.info.transaction_status == psycopg.pq.TransactionStatus.INERROR:
                    if s.upper() != "ROLLBACK":
                        raise RuntimeError("current transaction is aborted")
                if s.upper() == "ROLLBACK":
                    self._conn_ref.rollbacks += 1
                    self._conn_ref.info.transaction_status = 0
                    self._rows = []
                    return self
                if self._conn_ref.fail_on_alter and "ALTER TABLE" in s:
                    self._conn_ref.info.transaction_status = psycopg.pq.TransactionStatus.INERROR
                    raise ValueError("simulated DDL error")
                self._conn_ref.executed.append((s, tuple(params or ())))
                if "search_path TO " in s:
                    first_sch = s.split("search_path TO ", 1)[1].split(",")[0].strip()
                    self._conn_ref.active_schema = first_sch
                    self._rows = []
                elif "SELECT current_schema()" in s:
                    from types import SimpleNamespace

                    self.description = [SimpleNamespace(name="current_schema", type_code=25)]
                    self._rows = [(self._conn_ref.active_schema,)]
                elif "FROM pg_constraint" in s:
                    from types import SimpleNamespace

                    self.description = [
                        SimpleNamespace(name="conname", type_code=25),
                        SimpleNamespace(name="condef", type_code=25),
                    ]
                    self._rows = [
                        (
                            "v2_conditional_orders_status_check",
                            "CHECK ((status = ANY (ARRAY['active'::text, 'triggered'::text, 'cancelled'::text, 'expired'::text, 'failed'::text])))",
                        )
                    ]
                else:
                    self.description = None
                    self._rows = []
                self.rowcount = len(self._rows)
                return self

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        class _FakeRawPgConn:
            def __init__(self, *, fail_on_alter: bool = False):
                self.executed: list[tuple[str, tuple]] = []
                self.commits = 0
                self.rollbacks = 0
                self.info = _FakePgInfo(0)
                self.fail_on_alter = fail_on_alter
                self.active_schema = "public"
                self.closed = False
                self.broken = False

            def cursor(self):
                return _FakeRawCursor(self)

            def rollback(self):
                self.rollbacks += 1
                self.info.transaction_status = 0

            def close(self):
                self.closed = True

        raw_pg = _FakeRawPgConn()
        pg_conn = db_backend.PgConnection("postgresql://mock", search_path=("user_42", "public"), _raw_conn=raw_pg)
        # 即使未显式传 schema_prefix，也必须根据 current_schema 锁定 user_42 而非回退 public
        workbench_v2._ensure_v2_columns_locked(pg_conn, "", pg=True)
        sql_log = "\n".join(s for s, _ in raw_pg.executed)
        self.assertIn("ALTER TABLE user_42.v2_orders ADD COLUMN IF NOT EXISTS corp_basis_date TEXT", sql_log)
        self.assertIn('ALTER TABLE user_42.v2_conditional_orders DROP CONSTRAINT "v2_conditional_orders_status_check"', sql_log)
        self.assertIn("ALTER TABLE user_42.v2_conditional_orders ADD CONSTRAINT v2_conditional_orders_status_check", sql_log)
        self.assertNotIn("public.v2_", sql_log)
        nsp_params = [p for s, p in raw_pg.executed if "FROM pg_constraint" in s]
        self.assertEqual(nsp_params, [("user_42",)])

        # _create_personal_tables_pg 显式传入 user_42，且事务内手动 rollback 不得导致 _tx_depth 下溢至负数
        raw_pg2 = _FakeRawPgConn()
        pg_conn2 = db_backend.PgConnection("postgresql://mock", search_path=("public",), _raw_conn=raw_pg2)
        db_backend._create_personal_tables_pg(pg_conn2, "user_42")
        sql_log2 = "\n".join(s for s, _ in raw_pg2.executed)
        self.assertIn("ALTER TABLE user_42.v2_conditional_orders ADD CONSTRAINT v2_conditional_orders_status_check", sql_log2)
        with pg_conn2:
            pg_conn2.rollback()
            self.assertEqual(pg_conn2._tx_depth, 0)
        self.assertEqual(pg_conn2._tx_depth, 0)

        # 当底层事务处于 INERROR 时，_create_personal_tables_pg 的 finally 不得触发二次 set_search_path 掩盖根因异常
        raw_pg_err = _FakeRawPgConn(fail_on_alter=True)
        pg_conn_err = db_backend.PgConnection("postgresql://mock", search_path=("public",), _raw_conn=raw_pg_err)
        with self.assertRaisesRegex(ValueError, "simulated DDL error"):
            db_backend._create_personal_tables_pg(pg_conn_err, "user_42")

        # 2. [P1-1]: _post_webhook_json 支持 HTTP/1.1 Keep-Alive (Content-Length + Transfer-Encoding: chunked) 秒级返回不挂死
        accepted_socks: list[socket.socket] = []
        c1, s1 = socket.socketpair()
        c2, s2 = socket.socketpair()
        c3, s3 = socket.socketpair()
        pair_queue: list[socket.socket] = [c1, c2, c3]
        srv_peers = [s1, s2, s3]

        def _serve_one_keepalive(cli: socket.socket, idx: int) -> None:
            accepted_socks.append(cli)
            cli.settimeout(2.0)
            try:
                cli.recv(4096)
                if idx == 0:
                    resp_bytes = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: keep-alive\r\n"
                        b"Content-Length: 11\r\n\r\n"
                        b'{"ok":true}'
                    )
                elif idx == 1:
                    resp_bytes = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: keep-alive\r\n"
                        b"Transfer-Encoding: chunked\r\n\r\n"
                        b'b\r\n{"ok":true}\r\n0\r\n\r\n'
                    )
                else:
                    # 模拟慢速 chunked 滴流（未发送结束块 0\r\n\r\n），触发 watchdog 超时关停
                    resp_bytes = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Transfer-Encoding: chunked\r\n\r\n"
                        b"5\r\nhello\r\n"
                    )
                cli.sendall(resp_bytes)
                time.sleep(2.5)
            except OSError:
                pass
            finally:
                try:
                    cli.close()
                except OSError:
                    pass

        for idx_p, peer_s in enumerate(srv_peers):
            threading.Thread(target=_serve_one_keepalive, args=(peer_s, idx_p), daemon=True).start()

        orig_resolve = workbench_v2._resolve_and_validate_webhook_url
        orig_connect = workbench_v2._PinnedHTTPSConnection.connect
        workbench_v2._resolve_and_validate_webhook_url = lambda u, **kw: (u, "hook.test", 443, ["198.51.100.10"])
        workbench_v2._PinnedHTTPSConnection.connect = lambda self_conn: setattr(self_conn, "sock", pair_queue.pop(0))
        try:
            t0 = time.monotonic()
            st1, body1 = workbench_v2._post_webhook_json(
                "/hook",
                {"msg": "ping"},
                {"Content-Type": "application/json"},
                timeout=1.2,
            )
            dt1 = time.monotonic() - t0
            self.assertEqual(st1, 200)
            self.assertEqual(body1, '{"ok":true}')
            self.assertLess(dt1, 0.8)

            t1 = time.monotonic()
            st2, body2 = workbench_v2._post_webhook_json(
                "/hook",
                {"msg": "ping2"},
                {"Content-Type": "application/json"},
                timeout=1.2,
            )
            dt2 = time.monotonic() - t1
            self.assertEqual(st2, 200)
            self.assertEqual(body2, '{"ok":true}')
            self.assertLess(dt2, 0.8)

            t2 = time.monotonic()
            with self.assertRaises(TimeoutError):
                workbench_v2._post_webhook_json(
                    "/hook",
                    {"msg": "slow_chunked"},
                    {"Content-Type": "application/json"},
                    timeout=0.55,
                )
            self.assertLess(time.monotonic() - t2, 1.1)
        finally:
            workbench_v2._resolve_and_validate_webhook_url = orig_resolve
            workbench_v2._PinnedHTTPSConnection.connect = orig_connect
            for s_cli in accepted_socks + pair_queue:
                try:
                    s_cli.close()
                except OSError:
                    pass

        # 3. [P0-2]: 跨多日离线前复权 (qfq) K 线成交 + 期间发生 10转10 除权，严禁二次除权印钞
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "r3.db"
            with closing(guanshi.connect(db_path)) as db:
                # 场景 3A: 2026-05-11 盘后挂限价买单 100股@100元 -> 2026-05-14 实施 10转10 -> 2026-05-18 上线
                feed_d1 = FakeMarketFeed(now_dt=datetime(2026, 5, 11, 16, 0), trade_date="2026-05-11")
                feed_d1.quotes["sh.600519"].update(
                    {"price": 100.0, "open": 99.0, "high": 101.0, "low": 98.5, "prev_close": 99.0, "trade_date": "2026-05-11"}
                )
                workbench_v2.reset_account(db, initial_cash=100_000.0, feed=feed_d1)
                workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "buy", "order_type": "limit", "limit_price": 100.0, "quantity": 100},
                    feed=feed_d1,
                )

                feed_d5 = FakeMarketFeed(now_dt=datetime(2026, 5, 18, 10, 0), trade_date="2026-05-18")
                feed_d5.quotes["sh.600519"].update(
                    {"price": 50.0, "open": 50.0, "high": 50.5, "low": 49.5, "prev_close": 49.8, "trade_date": "2026-05-18"}
                )
                feed_d5.events_by_code["sh.600519"] = {
                    "corporate_actions": [
                        {"ex_date": "2026-05-14", "bonus_share_per_10": 10.0, "cash_div_per_10": 0.0, "plan_text": "10转10"}
                    ]
                }
                qfq_bars = [
                    {"date": "2026-05-11", "open": 49.5, "high": 50.5, "low": 49.25, "close": 50.0, "volume": 10000.0},
                    {"date": "2026-05-12", "open": 49.0, "high": 50.0, "low": 48.5, "close": 49.5, "volume": 12000.0},
                    {"date": "2026-05-14", "open": 49.6, "high": 50.2, "low": 49.0, "close": 49.8, "volume": 11000.0},
                    {"date": "2026-05-18", "open": 50.0, "high": 50.5, "low": 49.5, "close": 50.0, "volume": 9000.0},
                ]
                feed_d5.stock_chart = lambda code, period="day", limit=160: {
                    "code": "sh.600519",
                    "period": period,
                    "trade_date": "2026-05-18",
                    "bars": list(qfq_bars),
                }
                ov1 = workbench_v2.get_account_overview(db, feed=feed_d5)
                ov2 = workbench_v2.get_account_overview(db, feed=feed_d5)
                pos_a = [p for p in ov2["positions"] if p["code"] == "sh.600519"]
                self.assertEqual(len(pos_a), 1)
                self.assertEqual(pos_a[0]["quantity"], 100)
                self.assertAlmostEqual(ov2["summary"]["total_assets"], 100_095.0, delta=15.0)

                # 场景 3B: [P2-1] reset_account 清理 manual_cond 后，breakout_buy + 联动止损跨除权日离线触发不二次除权
                workbench_v2.reset_account(db, initial_cash=100_000.0, feed=feed_d1)
                workbench_v2.create_conditional_order(
                    db,
                    {
                        "code": "sh.600519",
                        "cond_type": "breakout_buy",
                        "trigger_price": 100.0,
                        "attached_stop_price": 92.0,
                        "quantity": 100,
                    },
                    feed=feed_d1,
                )
                qfq_bars_bo = [
                    {"date": "2026-05-11", "open": 48.0, "high": 49.0, "low": 47.5, "close": 48.5, "volume": 10000.0},
                    {"date": "2026-05-12", "open": 50.5, "high": 51.5, "low": 50.0, "close": 51.0, "volume": 15000.0},
                    {"date": "2026-05-14", "open": 51.0, "high": 52.0, "low": 50.5, "close": 51.2, "volume": 11000.0},
                    {"date": "2026-05-18", "open": 51.0, "high": 51.8, "low": 50.6, "close": 51.5, "volume": 9000.0},
                ]
                feed_d5.quotes["sh.600519"].update(
                    {"price": 51.5, "open": 51.0, "high": 51.8, "low": 50.6, "prev_close": 51.2, "trade_date": "2026-05-18"}
                )
                feed_d5.stock_chart = lambda code, period="day", limit=160: {
                    "code": "sh.600519",
                    "period": period,
                    "trade_date": "2026-05-18",
                    "bars": list(qfq_bars_bo),
                }
                workbench_v2.get_account_overview(db, feed=feed_d5)
                ov_bo = workbench_v2.get_account_overview(db, feed=feed_d5)
                pos_bo = [p for p in ov_bo["positions"] if p["code"] == "sh.600519"]
                self.assertEqual(len(pos_bo), 1)
                # breakout_buy 触发价先除权折半为 50 元、联动止损折半为 46 元，随后按前复权 50.5 元成交 100 股，后续不得二次扩为 200 股
                self.assertEqual(pos_bo[0]["quantity"], 100)
                active_sl = [c for c in ov_bo["conditional_orders"] if c["status"] == "active" and c["cond_type"] == "stop_loss"]
                self.assertEqual(len(active_sl), 1)
                self.assertAlmostEqual(active_sl[0]["trigger_price"], 46.0, places=2)

                # 4. [P1-3]: 跨多日离线 OCO 按真实最早触发日裁决，不被上线当日高开/低开反向篡改
                workbench_v2.reset_account(db, initial_cash=500_000.0, feed=feed_d1)
                feed_d1_open = FakeMarketFeed(now_dt=datetime(2026, 5, 11, 10, 0), trade_date="2026-05-11")
                feed_d1_open.quotes["sh.600519"].update(
                    {"price": 1500.0, "open": 1495.0, "high": 1510.0, "low": 1490.0, "prev_close": 1490.0, "trade_date": "2026-05-11"}
                )
                workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "buy", "order_type": "market", "quantity": 100},
                    feed=feed_d1_open,
                )
                workbench_v2.create_conditional_order(
                    db,
                    {
                        "code": "sh.600519",
                        "oco_pair": True,
                        "take_profit_price": 1600.0,
                        "stop_loss_price": 1450.0,
                        "quantity": 100,
                    },
                    feed=feed_d1_open,
                )
                feed_oco = FakeMarketFeed(now_dt=datetime(2026, 5, 18, 10, 0), trade_date="2026-05-18")
                # 上线当日 2026-05-18 大幅高开至 1630 >= 1600，但历史 2026-05-12 早已先跌破止损 1450
                feed_oco.quotes["sh.600519"].update(
                    {"price": 1635.0, "open": 1630.0, "high": 1640.0, "low": 1620.0, "prev_close": 1590.0, "trade_date": "2026-05-18"}
                )
                oco_bars = [
                    {"date": "2026-05-11", "open": 1495.0, "high": 1510.0, "low": 1490.0, "close": 1500.0, "volume": 10000.0},
                    {"date": "2026-05-12", "open": 1470.0, "high": 1480.0, "low": 1440.0, "close": 1460.0, "volume": 12000.0},
                    {"date": "2026-05-14", "open": 1550.0, "high": 1615.0, "low": 1540.0, "close": 1605.0, "volume": 15000.0},
                    {"date": "2026-05-18", "open": 1630.0, "high": 1640.0, "low": 1620.0, "close": 1635.0, "volume": 11000.0},
                ]
                feed_oco.stock_chart = lambda code, period="day", limit=160: {
                    "code": "sh.600519",
                    "period": period,
                    "trade_date": "2026-05-18",
                    "bars": quant_v2.enrich_bars(list(oco_bars)),
                }
                ov_oco = workbench_v2.get_account_overview(db, feed=feed_oco)
                trig_legs = [c for c in ov_oco["conditional_orders"] if c["status"] == "triggered"]
                self.assertEqual(len(trig_legs), 1)
                self.assertEqual(trig_legs[0]["cond_type"], "stop_loss")
                self.assertIn("2026-05-12", trig_legs[0]["trigger_note"])

                # 5. [P1-2] & [P1-5]: 计划转单原子绑定 linked_plan_id 防失败重试双单 + buy_breakout 缺触发价校验
                plan_bad_bo = workbench_v2.save_trade_plan(
                    db,
                    {
                        "code": "sh.600519",
                        "direction": "buy_breakout",
                        "target_date": "2026-05-19",
                        "trigger_price": None,
                        "stop_price": 1550.0,
                        "quantity": 100,
                    },
                    feed=feed_oco,
                )
                with self.assertRaisesRegex(ValueError, "突破追入计划转为条件监控单需先填写突破触发价"):
                    workbench_v2.convert_plan_to_order(db, int(plan_bad_bo["plan_id"]), {"mode": "oco"}, feed=feed_oco)

                plan_dip = workbench_v2.save_trade_plan(
                    db,
                    {
                        "code": "sh.600519",
                        "direction": "buy_dip",
                        "target_date": "2026-05-19",
                        "trigger_price": 1600.0,
                        "stop_price": 1520.0,
                        "quantity": 100,
                    },
                    feed=feed_oco,
                )
                pid_dip = int(plan_dip["plan_id"])
                orig_overview = workbench_v2.get_account_overview
                workbench_v2.get_account_overview = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("overview transient fail"))
                try:
                    with self.assertRaises(RuntimeError):
                        workbench_v2.convert_plan_to_order(db, pid_dip, {"mode": "oco"}, feed=feed_oco)
                finally:
                    workbench_v2.get_account_overview = orig_overview

                linked_val = db.execute("SELECT linked_order_id FROM v2_trade_plans WHERE id = ?", (pid_dip,)).fetchone()[0]
                self.assertIsNotNone(linked_val)
                self.assertGreater(int(linked_val), 0)
                with self.assertRaisesRegex(ValueError, "已转为委托挂单"):
                    workbench_v2.convert_plan_to_order(db, pid_dip, {"mode": "oco"}, feed=feed_oco)

                # 6. [P1-4]: 量化机器人持仓中停牌股行情停留在除权日前时，禁止被同组合其他活跃股新日期跨标的提前除权
                import quant_auto

                with guanshi.transaction(db):
                    cur_bot = db.execute(
                        """
                        INSERT INTO v2_quant_bots(
                            name, strategy_id, status, pool, initial_cash, cash, params_json,
                            started_date, last_run_date, last_rebalance_date, last_synced_at, peak_equity, created_at
                        )
                        VALUES('停牌除权隔离测试舱', 'low_vol_value', 'active', 'hs300', 500000, 100000, '{}', '2026-05-10', '2026-05-11', '2026-05-15', '2026-05-11 15:05:00', 500000, '2026-05-10 10:00:00')
                        """
                    )
                    bot_id = int(cur_bot.lastrowid)
                    db.execute(
                        """
                        INSERT INTO v2_quant_positions(
                            bot_id, code, name, quantity, avg_cost, opened_date, last_buy_date, highest_price, stop_price
                        )
                        VALUES
                            (?, 'sz.000858', '五粮液', 100, 140.0, '2026-05-10', '2026-05-10', 142.0, 110.0),
                            (?, 'sh.600519', '贵州茅台', 100, 1500.0, '2026-05-10', '2026-05-10', 1525.0, 1200.0)
                        """,
                        (bot_id, bot_id),
                    )
                feed_susp = FakeMarketFeed(now_dt=datetime(2026, 5, 15, 15, 10), trade_date="2026-05-15")
                # sz.000858 停牌，行情日期仍停在 2026-05-11（早于 2026-05-14 除权日），而同组合 sh.600519 已推进到 2026-05-15
                feed_susp.quotes["sz.000858"] = {
                    **feed_susp.quotes["sh.600519"],
                    "code": "sz.000858",
                    "name": "五粮液",
                    "price": 140.0,
                    "open": 140.0,
                    "high": 141.0,
                    "low": 139.0,
                    "prev_close": 140.0,
                    "trade_date": "2026-05-11",
                    "tradable": False,
                }
                feed_susp.quotes["sh.600519"].update({"price": 1520.0, "trade_date": "2026-05-15"})
                feed_susp.events_by_code["sz.000858"] = {
                    "corporate_actions": [
                        {"ex_date": "2026-05-14", "bonus_share_per_10": 10.0, "cash_div_per_10": 0.0, "plan_text": "10转10"}
                    ]
                }
                quant_auto.sync_bot(db, bot_id, feed=feed_susp)
                q_qty = int(
                    db.execute("SELECT quantity FROM v2_quant_positions WHERE bot_id = ? AND code = 'sz.000858'", (bot_id,)).fetchone()[0]
                )
                self.assertEqual(q_qty, 100)

                # 7. [P2-5] & [P2-1] (replace 模式清理 manual_cond): 203,000 字符导入放行，205,000 字符拦截
                db.execute(
                    """
                    INSERT INTO v2_corp_actions_applied(
                        scope_key, code, name, ex_date, bonus_per_10, cash_per_10,
                        pre_qty, post_qty, cash_credited, plan_text, applied_at
                    )
                    VALUES('manual_cond', 'sh.600519', '贵州茅台', '2026-05-14', 10.0, 0.0, 0, 0, 0.0, '10转10', '2026-05-18T10:00:00')
                    ON CONFLICT(scope_key, code, ex_date) DO NOTHING
                    """
                )
                db.commit()
                workbench_v2.import_broker_positions(
                    db,
                    {"raw_text": "证券代码,持仓数量,成本价\n600519,100,1500.0", "mode": "replace", "dry_run": False},
                    feed=feed_oco,
                )
                rem_mc = int(
                    db.execute("SELECT COUNT(*) FROM v2_corp_actions_applied WHERE scope_key = 'manual_cond'").fetchone()[0]
                )
                self.assertEqual(rem_mc, 0)

                header_line = "证券代码,持仓数量,成本价,备注说明\n"
                row_line = "600519,100,10.0," + ("备注A" * 60) + "\n"
                big_valid_csv = header_line + row_line * ((203_000 - len(header_line)) // len(row_line))
                self.assertGreater(len(big_valid_csv), 200_500)
                self.assertLessEqual(len(big_valid_csv), 204_800)
                res_big = workbench_v2.import_broker_positions(
                    db, {"raw_text": big_valid_csv, "dry_run": True}, feed=feed_oco
                )
                self.assertEqual(res_big["parsed_count"], 1)

                too_big_csv = header_line + row_line * ((206_000 - len(header_line)) // len(row_line))
                with self.assertRaisesRegex(ValueError, "200KB"):
                    workbench_v2.import_broker_positions(
                        db, {"raw_text": too_big_csv, "dry_run": True}, feed=feed_oco
                    )

                # 8. [P2-6]: screen_pool 深分页 (160 只标的, offset=100, limit=30, enrich_bars=True) 返回 30/30 bar_scored=True
                feed_160 = FakeMarketFeed(now_dt=datetime(2026, 5, 18, 15, 5), trade_date="2026-05-18")
                base_tpl = dict(feed_160.quotes["sh.600519"])
                for i in range(160):
                    sym = f"sh.{601000 + i:06d}"
                    item_q = dict(base_tpl)
                    item_q.update(
                        {
                            "code": sym,
                            "name": f"测试标的{i:03d}",
                            "price": round(20.0 + (i % 50) * 0.5, 2),
                            "open": round(19.8 + (i % 50) * 0.5, 2),
                            "high": round(20.5 + (i % 50) * 0.5, 2),
                            "low": round(19.5 + (i % 50) * 0.5, 2),
                            "prev_close": round(19.9 + (i % 50) * 0.5, 2),
                            "pct_change": round(((i % 17) - 8) * 0.4, 2),
                        }
                    )
                    feed_160.quotes[sym] = item_q
                page_res = workbench_v2.screen_pool(
                    db,
                    mode="swing",
                    offset=100,
                    limit=30,
                    enrich_bars=True,
                    feed=feed_160,
                )
                self.assertEqual(len(page_res["rows"]), 30)
                self.assertTrue(all(it["bar_scored"] is True for it in page_res["rows"]))
                self.assertTrue(all(isinstance(it["above_ma20"], bool) for it in page_res["rows"]))

                # 9. [R4 P2-1]: submit_order 超大 linked_plan_id (10**25) 拦截为 ValueError 而非 OverflowError
                with self.assertRaisesRegex(ValueError, "关联交易计划 ID"):
                    workbench_v2.submit_order(
                        db,
                        {
                            "code": "sh.600519",
                            "side": "buy",
                            "order_type": "market",
                            "quantity": 100,
                            "linked_plan_id": 10**25,
                        },
                        feed=feed_oco,
                    )


if __name__ == "__main__":
    unittest.main()

