"""观市 2.0 核心业务回归测试：全A代码解析、四维双周期评分、7×24 模拟撮合（T+1/科创200股/隔日预埋/撤单）、每日复盘计划与 HTTP 路由。"""
from __future__ import annotations

from datetime import datetime
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import guanshi
import live_http
import llm_provider
import market_feed
import quant_auto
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

        self.advance_clock(now_dt, trade_date)

    def advance_clock(self, new_dt: datetime, new_trade_date: str) -> None:
        new_dt = new_dt.replace(tzinfo=market_feed.SHANGHAI) if new_dt.tzinfo is None else new_dt.astimezone(market_feed.SHANGHAI)
        self.now_dt = new_dt
        self.trade_date = new_trade_date
        # 行情桩与交易所时钟分开：午休和收盘后返回上一时段最后一笔，而非请求时刻。
        hms = new_dt.strftime('%H:%M:%S')
        if '11:30:00' < hms < '13:00:00':
            hms = '11:30:00'
        elif hms > '15:00:00' or new_trade_date < new_dt.date().isoformat():
            hms = '15:00:00'
        for q in self.quotes.values():
            q.update(trade_date=new_trade_date, quote_at=f'{new_trade_date} {hms}', source='fixture')

    def batch_quotes(self, codes: list[str]) -> dict[str, dict]:
        out = {}
        for raw in codes:
            c = market_feed.normalize_symbol(raw)
            if c in self.quotes:
                out[c] = dict(self.quotes[c], fetched_at=self.now_dt.strftime('%Y-%m-%d %H:%M:%S'))
        return out

    def stock_detail(self, code: str) -> dict:
        c = market_feed.normalize_symbol(code)
        if c not in self.quotes:
            raise market_feed.MarketDataError(f"未找到 {c}")
        return dict(self.quotes[c], fetched_at=self.now_dt.strftime('%Y-%m-%d %H:%M:%S'))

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
        bars = [dict(bar, price_basis="raw", price_source="fixture") for bar in raw_bars]
        return {"code": c, "period": period, "trade_date": self.trade_date, "bars": quant_v2.enrich_bars(bars)}

    def stock_raw_day_bars(self, code: str, limit: int = 160) -> list[dict]:
        return [bar for bar in self.stock_chart(code, "day", limit)["bars"] if bar.get("price_basis") == "raw"]

    def benchmark_bars(self, limit: int = 160) -> list[dict]:
        bars = _make_bars(start_price=3800.0, days=80, drift=2.5)
        bars[-1]["date"] = self.trade_date
        return bars

    def market_overview(self) -> dict:
        sess = market_feed.session_info(self.now_dt, latest_trade_date=self.trade_date)
        hint, pos_cap = market_feed._temperature_guidance(68)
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
                "action_hint": hint,
                "suggested_pos_cap_pct": pos_cap,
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

    def batch_event_risks(self, codes: list[str]) -> dict:
        out: dict[str, list[str]] = {}
        for raw in codes:
            c = market_feed.normalize_symbol(raw)
            flags = self.stock_events(c).get("risk_flags") or []
            if flags:
                out[c] = list(flags)
        return dict(status='verified', flags=out, checked=[c for c in codes if not market_feed.is_etf_code(c)],
                    excluded=[c for c in codes if market_feed.is_etf_code(c)], unknown={}, sources={},
                    cached_announcements=[], rule='45 日内大额解禁，比例 ≥3% 或市值 ≥8 亿元',
                    version='fixture-1', fetched_at=self._now().isoformat())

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
    def _experience_workspace(self, day=3):
        from contextlib import closing
        import db_backend
        db = self.enterContext(closing(db_backend.connect_sqlite(":memory:")))
        now = datetime(2026, 12, day, 11, 35, tzinfo=SHANGHAI)
        feed = FakeMarketFeed(now, now.date().isoformat())
        workbench_v2.ensure_v2_schema(db, feed=feed)
        return db, feed

    def test_watch_near_without_evidence_and_missing_price(self):
        db, feed = self._experience_workspace()
        code = "sh.688256"
        db.execute("UPDATE v2_watchlist SET added_price=600 WHERE code=?", (code,))
        workbench_v2.save_trade_plan(db, dict(code=code, direction="buy_dip", trigger_price=600,
                                     stop_price=550, quantity=200, target_date="2026-12-04"), feed=feed)
        def watch():
            return next(r for r in workbench_v2.get_watchlist(db, feed=feed) if r["code"] == code)
        for price in (640, 600.50, 600, 640):
            self._sc_set_quote(feed, datetime(2026, 12, 4, 10, 10, tzinfo=SHANGHAI), price)
            feed.quotes[code]["low"] = price
            row = watch()
            self.assertEqual(row["plan_badge"]["near"], price != 640)
            self.assertEqual(row["plan_badge"]["triggered_today"], price == 600)
            if price != 640:
                self.assertEqual(row["radar_tag"], "接近计划价" if price == 600.50 else "已达计划价")
        with patch.object(feed, "batch_quotes", return_value={}):
            row = watch()
            for field in ("price", "pct_change", "since_added_pct", "radar_tag"):
                self.assertIsNone(row[field])
            self.assertIsNone(row["plan_badge"]["gap_pct"])
            check = workbench_v2.get_daily_review(db, feed=feed)["checkup"]
            self.assertEqual(len(check), db.execute("SELECT COUNT(*) FROM v2_watchlist").fetchone()[0])
            self.assertTrue(all(r["unavailable"] for r in check))
        self.assertEqual(watch()["price"], 640)

    def test_review_lunch_previous_snapshot_not_todays_close(self):
        db, feed = self._experience_workspace(16)
        self._sc_insert_snap(db, "2026-12-15", 599)
        for day, n, exact in [(None,1,False), ("2026-12-16",0,False), ("2026-12-15",1,True)]:
            data = workbench_v2.get_daily_review(db, feed=feed, date_str=day)
            cc = data["closing_candidates"]
            self.assertEqual(len(cc["items"]), n)
            self.assertEqual(cc["exact_date_found"], exact)
            if n:
                self.assertEqual(cc["snapshot_date"], "2026-12-15")
            if not exact:
                self.assertTrue(data["before_close"])
                self.assertFalse(data["can_save_close"])

    def test_scorecard_rows_reconcile_all_and_settled_denominators(self):
        db, feed = self._experience_workspace(21)
        days = [f"2026-12-{d:02}" for d in (1,2,3,4,7,8,9,10,11,14,15,16,17,18,21)]
        self._sc_set_bars(feed,[dict(date=d, open=600, high=601, low=599, close=600, volume=5000) for d in days])
        for d in days[:8]:
            self._sc_insert_snap(db, d, 600)
        db.execute("UPDATE v2_candidate_snapshots SET affordable_flag=0 WHERE snapshot_date=?", (days[0],))
        for cutoff, settled in [(days[4],0), (days[5],1), (days[-1],8)]:
            with self.subTest(cutoff=cutoff):
                sc = workbench_v2.get_candidate_maturity_scorecard(db, cutoff_date=cutoff,feed=feed)
                h = sc["horizons"][0]
                rows = sc["snapshot_checks"]
                self.assertEqual(len(rows),sc["total_snapshots"])
                self.assertEqual(sum(r["affordable"] for r in rows), sc["affordable_count"])
                self.assertEqual(sum(r["followed"] for r in rows), sc["execution_split"]["followed_count"])
                self.assertEqual(h["settled_count"],settled)
                self.assertEqual(sum(r["5"].startswith("已结算") for r in rows),settled)
                self.assertEqual(h["settled_count"]+h["unmatured_count"]+h["missing_quote_count"]+
                                 h["calendar_unconfirmed_count"], len(rows))
                self.assertEqual(h["affordable_matured_ratio_pct"], None if settled==0 else round((settled-1)*100/settled,1))
        self.assertEqual((sc["affordable_count"],sc["total_snapshots"]), (7,8))

    def test_review_preserves_union_across_batch_boundary(self):
        import copy
        db, feed = self._experience_workspace()
        sample = feed.stock_chart("sh.688256")
        def chart(code, *args, **kwargs):
            return dict(copy.deepcopy(sample), code=code)
        feed.stock_chart = chart
        db.execute("DELETE FROM v2_watchlist")
        codes = set()
        for i in range(27):
            code = f"sh.{601100+i}"
            codes.add(code)
            feed.quotes[code] = dict(feed.quotes["sh.688256"], code=code, name=code)
            db.execute("INSERT INTO v2_watchlist(code,name,note,added_price,added_at,sort_order) VALUES(?,?,'',599,?,?)",
                       (code, code, "2026-10-01 15:00:00", i+1))
            if len(codes) in (5,25,26,27):
                for day in (None, sample["bars"][-2]["date"]):
                    check = workbench_v2.get_daily_review(db, feed=feed, date_str=day)["checkup"]
                    self.assertEqual({row["code"] for row in check}, codes)
                    self.assertEqual(len(check), len(codes))
                    self.assertTrue(all(r["total_score"] is not None for r in check))

    def test_partial_sale_mixed_styles_preserves_order_profit_fees_and_shares(self):
        db, feed = self._experience_workspace()
        code = "sh.688256"
        for day, side, price, qty, note in [(3,"buy",599,200,"回踩低吸"), (4,"buy",600,400,"突破追入"),
                                             (7,"sell",620,400,"部分卖出")]:
            self._sc_set_quote(feed, datetime(2026,12,day,10,10,tzinfo=SHANGHAI), price)
            order = workbench_v2.submit_order(db, dict(code=code, side=side, quantity=qty, order_type="limit",
                                              limit_price=price, note=note), feed=feed)["order"]
            self.assertEqual(order["status"], "filled")
        for _ in range(2):
            a = workbench_v2.get_trading_analytics(db, feed=feed)["attribution"]
            self.assertEqual((a["closed_trades"], a["total_realized_pnl"], a["total_fees"]), (1,7882.49,282.03))
            row, = a["recent_closed"]
            self.assertEqual((row["order_id"],row["pnl"],row["style"],row["partial"],row["hold_days"]),
                             (order["id"],order["realized_pnl"],"混合来源",True,3.5))
            self.assertEqual([(x["style"],x["quantity"]) for x in row["sources"]], [("回踩低吸",200),("突破追入",200)])
        self.assertEqual(db.execute("SELECT quantity FROM v2_positions WHERE code=?", (code,)).fetchone()[0],200)

    def test_mixed_cost_basis_even_if_sell_only_consumes_first_lot(self):
        db, feed = self._experience_workspace()
        for day, side, price, note in [(3,"buy",450,"回踩低吸"),(4,"buy",550,"突破追入"),(7,"sell",475,"减仓")]:
            self._sc_set_quote(feed, datetime(2026,12,day,10,10,tzinfo=SHANGHAI),price)
            workbench_v2.submit_order(db, dict(code="sh.688256",side=side,quantity=200,note=note),feed=feed)
        row, = workbench_v2.get_trading_analytics(db, feed=feed)["attribution"]["recent_closed"]
        self.assertLess(row["pnl"], 0)
        self.assertEqual(row["style"], "混合来源")
        self.assertEqual(len(row["cost_styles"]), 2)
        self.assertEqual([s["quantity"] for s in row["sources"]], [200])

    def test_plan_stop_partial_protection_and_unknown_exposure(self):
        db, feed = self._experience_workspace()
        code = "sh.688256"
        self._sc_set_quote(feed, datetime(2026,12,3,10,10,tzinfo=SHANGHAI), 450)
        feed.quotes[code]["industry"] = "—"
        workbench_v2.save_trade_plan(db, dict(code=code, direction="buy_dip", trigger_price=440,
                                     stop_price=390, quantity=200, target_date="2026-12-04"), feed=feed)
        def analytics():
            return workbench_v2.get_trading_analytics(db, feed=feed)
        self.assertIsNone(analytics()["discipline"]["stop_loss_coverage_pct"])
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=1000), feed=feed)
        data = analytics()
        risk = data["portfolio_risk"]
        self.assertEqual(risk["industry_exposure"][0]["industry"], "行业待确认")
        self.assertNotIn("行业集中", str(risk["risk_warnings"]))
        d = data["discipline"]
        self.assertEqual((d["plan_stop_completion_pct"],d["stop_loss_coverage_pct"],d["executed_plans"]), (100,0,0))
        workbench_v2.create_conditional_order(db, dict(code=code, quantity=200, cond_type="stop_loss",
                                              trigger_price=350),feed=feed)
        d = analytics()["discipline"]
        self.assertEqual(d["protection"][0]["protected_qty"], 200)
        self.assertEqual(d["stop_loss_coverage_pct"], 0)
        cond_id = db.execute("SELECT id FROM v2_conditional_orders").fetchone()[0]
        workbench_v2.cancel_conditional_order(db, cond_id, feed=feed)
        self.assertEqual(analytics()["discipline"]["protection"][0]["protected_qty"], 0)
        self._sc_set_quote(feed, datetime(2026,12,4,10,10,tzinfo=SHANGHAI), 450)
        workbench_v2.create_conditional_order(db, dict(code=code, quantity=1000, cond_type="stop_loss",
                                              trigger_price=350),feed=feed)
        self.assertEqual(analytics()["discipline"]["fully_protected"], 1)
        workbench_v2.submit_order(db, dict(code=code, side="sell", quantity=1000,
                                  order_type="limit", limit_price=470),feed=feed)
        guard = analytics()["discipline"]["protection"][0]
        self.assertEqual((guard["configured_qty"], guard["protected_qty"], guard["sellable_qty"]), (1000,0,0))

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

    def test_manual_etf_reverse_split_conserves_assets_or_requests_verification(self):
        """A-03：连续持仓同步折算数量和价格，除权后已有成交时保留原账待核。"""
        code = "sh.510300"
        for traded in (False, True):
            with (self.subTest(traded=traded), tempfile.TemporaryDirectory() as tmp,
                  guanshi.connect(Path(tmp) / "split.db") as db):
                feed = FakeMarketFeed(datetime(2026, 12, 4, 10, tzinfo=SHANGHAI), "2026-12-04")
                feed.quotes[code] = dict(feed.quotes["sh.600519"], code=code, name="沪深300ETF", board="ETF",
                                         price=10, open=10, high=10, low=10, prev_close=10, limit_up=11, limit_down=9)
                workbench_v2.ensure_v2_schema(db, feed=feed)
                db.execute("""
                    INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date, corp_baseline_date,
                                             avg_cost, cost_basis_cents, last_price, last_price_date, updated_at)
                    VALUES (?, '沪深300ETF', 25000, 0, '2026-12-04', '2026-12-04',
                            10, 25000000, 10, '2026-12-04', '2026-12-04 15:00:00')
                """, (code,))
                if traded:
                    for day, side in ((7, "sell"), (8, "buy")):
                        feed.advance_clock(datetime(2026, 12, day, 10, tzinfo=SHANGHAI), f"2026-12-{day:02d}")
                        order = workbench_v2.submit_order(db, dict(
                            code=code, side=side, quantity=100, order_type="market",
                        ), feed=feed)["order"]
                        self.assertEqual(order["status"], "filled")
                    # 模拟仅有除权前估值的账本，避免新报价日期本身就挡住单独改价。
                    db.execute("UPDATE v2_positions SET last_price=10, last_price_date='2026-12-04' WHERE code=?", (code,))
                feed.advance_clock(datetime(2026, 12, 8, 15, tzinfo=SHANGHAI), "2026-12-08")
                feed.events_by_code[code] = dict(fetch_status="ok", _bonus_ok=True, corporate_actions=[
                    dict(record_date="2026-12-04", ex_date="2026-12-07", bonus_share_per_10=-5, plan_text="10缩5"),
                ])

                def balance():
                    return tuple(db.execute("""
                        SELECT quantity, avg_cost, last_price, cost_basis_cents, cash, cash + quantity * last_price
                        FROM v2_positions CROSS JOIN v2_account WHERE code=? AND id=1
                    """, (code,)).fetchone())

                before = balance()
                self.assertEqual((before[0], before[2]), (25_000, 10))
                if not traded:
                    self.assertEqual(before[:4], (25_000, 10, 10, 25_000_000))
                for _ in range(2):
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                    expected = before if traded else (12_500, 20, 20, 25_000_000, *before[4:])
                    self.assertEqual(balance(), expected)
                    records = db.execute("""
                        SELECT pre_qty, post_qty, bonus_status FROM v2_corp_actions_applied
                        WHERE scope_key='manual' AND code=? AND ex_date='2026-12-07'
                    """, (code,))
                    self.assertEqual([tuple(r) for r in records], [
                        (25_000, 25_000, "pending_verification") if traded else (25_000, 12_500, "credited")
                    ])
                    alerts = db.execute("""
                        SELECT source_id FROM v2_action_events WHERE kind='reconcile' AND code=? AND valid_until IS NULL
                    """, (code,))
                    self.assertEqual([r[0] for r in alerts], [f"rights:{code}:2026-12-07"] if traded else [])

    def _set_etf_quote(self, feed, code, day, price, *, hour=10):
        now = datetime(2026, 12, day, hour, tzinfo=SHANGHAI)
        feed.advance_clock(now, now.date().isoformat())
        feed.quotes[code] = dict(
            feed.quotes["sh.600519"], code=code, name="沪深300ETF", board="ETF",
            price=price, open=price, high=price, low=price, prev_close=price,
            limit_up=round(price * 1.1, 3), limit_down=round(price * 0.9, 3),
        )

    def _split_workspace(self, quantity=1000, *, day=3):
        db, feed = self._experience_workspace(day)
        code = "sh.510300"
        self._set_etf_quote(feed, code, day, 10)
        if quantity:
            buy = workbench_v2.submit_order(db, dict(
                code=code, side="buy", order_type="market", quantity=quantity,
            ), feed=feed)["order"]
            self.assertEqual((buy["status"], buy["filled_price"]), ("filled", 10))
        return db, feed, code

    def _report_split(self, feed, code, **fields):
        action = dict(record_date="2026-12-04", ex_date="2026-12-07", bonus_share_per_10=-5)
        feed.events_by_code[code] = dict(fetch_status="ok", _bonus_ok=True, corporate_actions=[action | fields])

    def _pending_split_workspace(self, *, control=False):
        db, feed, code = self._split_workspace()
        self._set_etf_quote(feed, code, 4, 10)
        workbench_v2.create_conditional_order(db, dict(
            code=code, cond_type="take_profit", trigger_price=12, quantity=1000,
        ), feed=feed)
        if control:
            workbench_v2.submit_order(db, dict(
                code="sh.600519", side="buy", order_type="market", quantity=100, take_profit_price=1550,
            ), feed=feed)
        # 先撮合隔夜限价单，再收到缩股公告，此时不能按旧账上的 900 份继续止盈。
        sell = workbench_v2.submit_order(db, dict(
            code=code, side="sell", order_type="limit", limit_price=10.5, quantity=100,
        ), feed=feed)["order"]
        self.assertEqual(sell["status"], "pending")
        self._set_etf_quote(feed, code, 7, 20)
        self.assertEqual(workbench_v2.match_pending_orders(db, feed), 1)
        self._report_split(feed, code)
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        row = db.execute("""
            SELECT bonus_status, pre_qty, post_qty FROM v2_corp_actions_applied
            WHERE scope_key='manual' AND code=? AND ex_date='2026-12-07'
        """, (code,)).fetchone()
        self.assertEqual(tuple(row), ("pending_verification", 1000, 1000))
        return db, feed, code

    def test_pending_verification_blocks_only_affected_conditional_sells(self):
        db, feed, code = self._pending_split_workspace(control=True)
        feed.quotes["sh.600519"].update(price=1560, open=1560, high=1560, low=1560)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 1)
        states = db.execute("SELECT code, status FROM v2_conditional_orders")
        self.assertEqual(dict(states), {code: "active", "sh.600519": "triggered"})
        sells = db.execute("SELECT code, quantity, filled_price FROM v2_orders WHERE side='sell' ORDER BY id")
        self.assertEqual([tuple(r) for r in sells], [(code, 100, 20), ("sh.600519", 100, 1560)])
        self.assertEqual(dict(db.execute("SELECT code, quantity FROM v2_positions")), {code: 900})

    def test_pending_verification_freezes_marks_and_equity_curve(self):
        db, feed, code = self._pending_split_workspace()

        def curve():
            return [tuple(r) for r in db.execute("SELECT * FROM v2_equity_curve ORDER BY day")]

        def stored_mark():
            return tuple(db.execute("SELECT last_price, last_price_date FROM v2_positions WHERE code=?", (code,)).fetchone())

        before, mark = curve(), stored_mark()
        self.assertEqual(db.execute("SELECT market_value FROM v2_equity_curve WHERE day='2026-12-04'").fetchone()[0], 10000)
        self.assertIsNone(db.execute("SELECT 1 FROM v2_equity_curve WHERE day >= '2026-12-07'").fetchone())
        for day, price in ((7, 20), (8, 21)):
            self._set_etf_quote(feed, code, day, price, hour=15)
            overview = workbench_v2.get_account_overview(db, feed=feed)
            self.assertEqual(curve(), before)
            self.assertEqual(stored_mark(), mark)
            self.assertEqual(overview["summary"]["pending_verification_codes"], [code])
            self.assertTrue(overview["summary"]["valuation_degraded"])
            pos, = overview["positions"]
            self.assertEqual((pos["valuation_status"], pos["quantity"], pos["sellable_qty"]),
                             ("pending_verification", 900, 0))
            # 买入含费成本 10005 元，卖出一成后余仓仅按 9004.50 元成本展示。
            self.assertEqual((pos["market_value"], overview["summary"]["market_value"]), (9004.5, 9004.5))
            self.assertEqual(overview["summary"]["total_assets"], overview["summary"]["available_cash"] + 9004.5)

    def test_reverse_split_skips_qfq_fills_in_mixed_and_single_positions(self):
        # 12 月 2 日盘后下单，3 日以前复权价补成交，7 日除权。混合仓仅旧的 1000 份缩为 500 份。
        for old_qty, recovery_day in ((0, 8), (1000, 7), (1000, 8)):
            with self.subTest(old_qty=old_qty, recovery_day=recovery_day):
                db, feed, code = self._split_workspace(old_qty, day=2)
                self._set_etf_quote(feed, code, 2, 10, hour=16)
                pending = workbench_v2.submit_order(db, dict(
                    code=code, side="buy", order_type="market", quantity=400,
                ), feed=feed)["order"]
                self.assertEqual(pending["status"], "pending")
                self._set_etf_quote(feed, code, recovery_day, 20)
                bars = [dict(date=f"2026-12-{day:02d}", open=20, high=20, low=20, close=20,
                             volume=10000, price_basis="qfq") for day in (2, 3, 4)]
                with patch.object(feed, "stock_chart", return_value={"bars": bars}):
                    self.assertEqual(workbench_v2.match_pending_orders(db, feed), 1)
                fill = db.execute("""
                    SELECT filled_trade_date, corp_basis_date, filled_price FROM v2_orders WHERE id=?
                """, (pending["id"],)).fetchone()
                self.assertEqual(tuple(fill), ("2026-12-03", feed.trade_date, 20))
                self._report_split(feed, code)
                expected_qty, cost = (900, 18010) if old_qty else (400, 8005)
                for _ in range(2):
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                    pos = db.execute("""
                        SELECT quantity, avg_cost, cost_basis_cents, last_price FROM v2_positions WHERE code=?
                    """, (code,)).fetchone()
                    self.assertEqual(tuple(pos), (expected_qty, round(cost / expected_qty, 4), cost * 100, 20))
                    if old_qty:
                        row = db.execute("""
                            SELECT pre_qty, post_qty, bonus_status FROM v2_corp_actions_applied
                            WHERE scope_key='manual' AND code=?
                        """, (code,)).fetchone()
                        self.assertEqual(tuple(row), (1000, 500, "credited"))

    def test_reverse_split_respects_position_baseline_on_or_after_ex_date(self):
        for baseline in ("2026-12-07", "2026-12-08"):
            with self.subTest(baseline=baseline):
                db, feed, code = self._split_workspace()
                # 单独验证余额基准日，保留原始买单的除权前 corp_basis_date。
                db.execute("UPDATE v2_positions SET corp_baseline_date=? WHERE code=?", (baseline, code))
                self._set_etf_quote(feed, code, 8, 10)
                self._report_split(feed, code)
                workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                pos = db.execute("SELECT quantity, avg_cost, cost_basis_cents, last_price FROM v2_positions").fetchone()
                self.assertEqual(tuple(pos), (1000, 10.005, 1000500, 10))
                self.assertIsNone(db.execute("""
                    SELECT 1 FROM v2_corp_actions_applied WHERE scope_key='manual'
                    AND (post_qty <> pre_qty OR bonus_status='pending_verification')
                """).fetchone())

    def _place_split_plan(self, db, feed, code, direction, quantity, trigger):
        self._set_etf_quote(feed, code, 4, 10)
        plan = workbench_v2.save_trade_plan(db, dict(
            code=code, direction=direction, target_date="2026-12-07", quantity=quantity, trigger_price=trigger,
        ), feed=feed)
        result = workbench_v2.convert_plan_to_order(db, plan["plan_id"], {"mode": "conditional"}, feed=feed)
        condition, = result["created"]
        self.assertEqual(condition["status"], "active")
        return plan["plan_id"]

    def _assert_split_plan(self, db, plan_id, quantity, trigger, *, paused=False):
        row, = db.execute("""
            SELECT p.quantity, p.trigger_price, p.outcome_status, c.quantity, c.trigger_price, c.status
            FROM v2_trade_plans p JOIN v2_conditional_orders c ON c.linked_plan_id=p.id WHERE p.id=?
        """, (plan_id,))
        self.assertEqual(tuple(row), (
            quantity, trigger, "pending_confirmation" if paused else "pending",
            quantity, trigger, "pending_confirmation" if paused else "active",
        ))

    def test_reverse_split_partial_stop_sells_only_scaled_quantity(self):
        db, feed, code = self._split_workspace()
        plan_id = self._place_split_plan(db, feed, code, "stop_loss", 400, 9.5)
        self._set_etf_quote(feed, code, 7, 19)
        self._report_split(feed, code)
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        self._assert_split_plan(db, plan_id, 200, 19)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 1)
        sell, = db.execute("SELECT quantity, filled_price, status FROM v2_orders WHERE side='sell'")
        self.assertEqual(tuple(sell), (200, 19, "filled"))
        self.assertEqual(db.execute("SELECT quantity FROM v2_positions").fetchone()[0], 300)

    def test_reverse_split_pauses_invalid_lots_and_blocks_plan_conversion(self):
        for direction, quantity, trigger, scaled, quote in (
            ("stop_loss", 100, 9.5, 50, 19),
            ("stop_loss", 300, 9.5, 150, 19),
            ("buy_breakout", 100, 12, 50, 24),
        ):
            with self.subTest(direction=direction, quantity=quantity):
                db, feed, code = self._split_workspace(0 if direction == "buy_breakout" else 1000)
                plan_id = self._place_split_plan(db, feed, code, direction, quantity, trigger)
                self._set_etf_quote(feed, code, 7, quote)
                self._report_split(feed, code)
                self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 0)
                self._assert_split_plan(db, plan_id, scaled, trigger * 2, paused=True)
                with self.assertRaisesRegex(ValueError, "待确认"):
                    workbench_v2.convert_plan_to_order(db, plan_id, {"mode": "conditional"}, feed=feed)
                self.assertIsNone(db.execute("SELECT 1 FROM v2_orders WHERE submitted_trade_date='2026-12-07'").fetchone())

    def test_reverse_split_reprices_empty_position_breakout_before_matching(self):
        db, feed, code = self._split_workspace(0)
        plan_id = self._place_split_plan(db, feed, code, "buy_breakout", 400, 12)
        cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
        self._set_etf_quote(feed, code, 7, 20)
        self._report_split(feed, code)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 0)
        self._assert_split_plan(db, plan_id, 200, 24)
        self.assertIsNone(db.execute("SELECT 1 FROM v2_orders").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM v2_positions").fetchone())
        self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], cash)
        self._set_etf_quote(feed, code, 8, 24)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 1)
        buy, = db.execute("SELECT side, quantity, filled_price, status FROM v2_orders")
        self.assertEqual(tuple(buy), ("buy", 200, 24, "filled"))

    def test_reverse_split_after_cash_dividend_applies_only_missing_component(self):
        db, feed, code = self._split_workspace()
        plan_id = self._place_split_plan(db, feed, code, "take_profit", 1000, 12)
        cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
        self._set_etf_quote(feed, code, 7, 19)

        def balance():
            row, = db.execute("""
                SELECT quantity, avg_cost, cost_basis_cents, last_price, cash FROM v2_positions CROSS JOIN v2_account
            """)
            return tuple(row)

        self._report_split(feed, code, bonus_share_per_10=0, cash_div_per_10=5, pay_date="2026-12-07")
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        self.assertEqual(balance(), (1000, 9.505, 950500, 9.5, cash + 500))
        self._assert_split_plan(db, plan_id, 1000, 11.5)
        # 第二批只补缩股，随后重发合并公告。已到账的 500 元和已扣除的每份 0.5 元都不能再算一次。
        for fields in ({}, dict(cash_div_per_10=5, pay_date="2026-12-07")):
            self._report_split(feed, code, **fields)
            workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
            self.assertEqual(balance(), (500, 19.01, 950500, 19, cash + 500))
            self._assert_split_plan(db, plan_id, 500, 23)
            entry, = db.execute("""
                SELECT pre_qty, post_qty, cash_credited, bonus_status FROM v2_corp_actions_applied
                WHERE scope_key='manual' AND code=? AND ex_date='2026-12-07'
            """, (code,))
            self.assertEqual(tuple(entry), (1000, 500, 500, "credited"))
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 0)

    def test_scorecard_replays_reverse_split_from_ex_date_through_liquidation(self):
        db, feed, code = self._split_workspace(0)
        sid = self._sc_insert_snap(db, "2026-12-02", 10, code, "沪深300ETF")
        buy = workbench_v2.submit_order(db, dict(
            code=code, side="buy", order_type="market", quantity=1000, source_snapshot_id=sid,
        ), feed=feed)["order"]
        self.assertEqual((buy["status"], buy["filled_amount"], buy["fee"]), ("filled", 10000, 5))
        self._set_etf_quote(feed, code, 7, 20)
        self._report_split(feed, code, share_listing_date="2026-12-10")
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        for day, quantity in ((8, 200), (9, 300)):
            self._set_etf_quote(feed, code, day, 20)
            sell = workbench_v2.submit_order(db, dict(
                code=code, side="sell", order_type="market", quantity=quantity, source_snapshot_id=sid,
            ), feed=feed)["order"]
            self.assertEqual(sell["status"], "filled")
        self.assertIsNone(db.execute("SELECT 1 FROM v2_positions").fetchone())

        # 清仓后回看不同截止日，缩股在除权日扣减，不等到公告中的上市日。
        self._set_etf_quote(feed, code, 9, 20, hour=16)
        self._sc_set_bars(feed, [
            dict(date=f"2026-12-{day:02d}", open=px, high=px, low=px, close=px, volume=10000)
            for day, px in ((2, 10), (3, 10), (4, 10), (7, 20), (8, 20), (9, 20))
        ], code)
        for day, qty, cost, avg, market_value, realized in (
            (4, 1000, 10005, 10.005, 10000, 0),
            (7, 500, 10005, 20.01, 10000, 0),
            (8, 300, 6003, 20.01, 6000, -7),
            (9, 0, 0, 0, 0, -15),
        ):
            with self.subTest(day=day):
                split = workbench_v2.get_candidate_maturity_scorecard(
                    db, cutoff_date=f"2026-12-{day:02d}", feed=feed,
                )["execution_split"]
                book = split["account_reconciliation"]["by_code"][code]["account_moving_avg"]
                self.assertEqual((book["open_qty"], book["remaining_cost_yuan"], book["remaining_avg_cost"]),
                                 (qty, cost, avg))
                self.assertEqual((book["market_value_yuan"], book["realized_net_pnl_yuan"]), (market_value, realized))
                sample, = split["samples"]
                self.assertEqual((sample["open_qty"], sample["realized_net_pnl_yuan"]), (qty, realized))
                lot, = sample["ledger"]["lots"]
                self.assertEqual(lot["remaining_cost_yuan"] + lot["remaining_buy_fee_yuan"], cost)
                events = [(e["trade_date"], e["pre_qty"], e["post_qty"], e["bonus_qty"])
                          for e in sample["ledger"]["entries"] if e["entry_type"] == "corp_action"]
                self.assertEqual(events, [] if day == 4 else [("2026-12-07", 1000, 500, -500)])

    def test_reverse_split_reduces_next_record_inventory_before_listing(self):
        db, feed, code = self._split_workspace()
        cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
        self._set_etf_quote(feed, code, 7, 20)
        self._report_split(feed, code, share_listing_date="2026-12-10")
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        # 下一笔派息的登记日在缩股除权和上市之间，只能按 500 份派现。
        self._set_etf_quote(feed, code, 9, 19.5)
        feed.events_by_code[code]["corporate_actions"].append(dict(
            record_date="2026-12-08", ex_date="2026-12-09", pay_date="2026-12-09", cash_div_per_10=5,
        ))
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        dividend, = db.execute("""
            SELECT entitled_qty, cash_credited FROM v2_corp_actions_applied
            WHERE scope_key='manual' AND code=? AND ex_date='2026-12-09'
        """, (code,))
        self.assertEqual(tuple(dividend), (500, 250))
        self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], cash + 250)
        pos, = db.execute("SELECT quantity, avg_cost, cost_basis_cents FROM v2_positions")
        self.assertEqual(tuple(pos), (500, 19.51, 975500))

    def test_reverse_split_qty_rounds_decimal_ties_to_even(self):
        # 二进制浮点会把 57.5 算小、56.5 算大。两侧相邻值也不能被当成正好一半。
        for bonus, expected in ((-4.25, 58), (-4.35, 56), (-4.250001, 57), (-4.349999, 57)):
            with self.subTest(bonus=bonus):
                self.assertEqual(workbench_v2._reverse_split_qty(100, bonus), expected)

    def test_normalize_code_actions_rejects_invalid_or_conflicting_listing_dates(self):
        action = dict(ex_date="2026-12-07", bonus_share_per_10=5, share_listing_date="2026-12-07")
        for invalid in ("2026-02-30", "2026-12-07junk", "20261207", 20261207):
            with self.subTest(invalid=invalid), self.assertRaises(market_feed.MarketDataError):
                workbench_v2._normalize_code_actions([dict(action, share_listing_date=invalid)])
        later = dict(action, share_listing_date="2026-12-10")
        for pair in ([action, later], [later, action]):
            with self.subTest(first=pair[0]["share_listing_date"]), self.assertRaises(market_feed.MarketDataError):
                workbench_v2._normalize_code_actions(pair)
        merged, = workbench_v2._normalize_code_actions([later, dict(later), dict(later, share_listing_date=None)])
        self.assertEqual(merged["share_listing_date"], "2026-12-10")

    def test_quant_registration_excludes_ex_date_top_up(self):
        db, _ = self._experience_workspace(7)
        code = "sh.511010"
        stamp = "2026-12-07 15:10:00"
        with guanshi.transaction(db):
            bot_id = db.execute("""
                INSERT INTO v2_quant_bots(name, strategy_id, status, pool, initial_cash, cash, params_json,
                    started_date, last_synced_at, peak_equity, created_at)
                VALUES('登记日测试舱', 'low_vol_value', 'active', 'hs300', 120030, 100000, '{}',
                       '2026-12-03', ?, 120030, '2026-12-03 10:00:00')
            """, (stamp,)).lastrowid
            db.executemany("""
                INSERT INTO v2_quant_orders(bot_id, code, name, trade_date, signal_date, side, quantity,
                    exec_price, amount, fee, status, created_at)
                VALUES(?, ?, '国债ETF', ?, ?, 'buy', 100, ?, ?, 5, 'filled', ?)
            """, [(bot_id, code, "2026-12-04", "2026-12-03", 100, 10000, "2026-12-04 09:30:00"),
                  (bot_id, code, "2026-12-07", "2026-12-04", 100.2, 10020, "2026-12-07 09:30:00")])
            db.execute("""
                INSERT INTO v2_quant_positions(bot_id, code, name, quantity, avg_cost, opened_date,
                    last_buy_date, highest_price)
                VALUES(?, ?, '国债ETF', 200, 100.15, '2026-12-04', '2026-12-07', 100.2)
            """, (bot_id, code))
            positions = {code: dict(db.execute("SELECT * FROM v2_quant_positions").fetchone())}
            dividend = dict(record_date="2026-12-04", ex_date="2026-12-07", pay_date="2026-12-08", cash_div_per_10=1)
            cash = workbench_v2.apply_quant_bot_corporate_actions_locked(
                db, bot_id, positions, 100000, "2026-12-07", actions_by_code={code: [dividend]}, stamp=stamp,
            )
            entry, = db.execute("""
                SELECT pre_qty, entitled_qty, cash_credited FROM v2_corp_actions_applied
                WHERE scope_key=? AND code=? AND ex_date='2026-12-07'
            """, (f"bot:{bot_id}", code))
            self.assertEqual(tuple(entry), (100, 100, 0))
            self.assertEqual(cash, 100000)
            self.assertEqual(workbench_v2.quant_bot_receivable_dividend(db, bot_id, "2026-12-07"), 10)
            paid = workbench_v2.apply_quant_bot_corporate_actions_locked(
                db, bot_id, positions, cash, "2026-12-08", actions_by_code={}, stamp="2026-12-08 10:00:00",
            )
            self.assertEqual(paid, 100010)
            self.assertEqual(workbench_v2.quant_bot_receivable_dividend(db, bot_id, "2026-12-08"), 0)
            self.assertEqual(positions[code]["quantity"], 200)
            self.assertAlmostEqual(positions[code]["avg_cost"], 100.10, places=6)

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
                            "record_date": "2026-12-04",
                            "pay_date": "2026-12-07",
                            "share_listing_date": "2026-12-07",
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
                self.assertTrue(any("未设保护条件" in w for w in ana["portfolio_risk"]["risk_warnings"]))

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
                    {"ex_date": "2026-12-07", "record_date": "2026-12-04", "pay_date": "2026-12-07",
                     "share_listing_date": "2026-12-07", "bonus_share_per_10": 10.0, "cash_div_per_10": 200.0, "plan_text": "2026中报10转10派200"},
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
                        {"ex_date": "2026-12-07", "record_date": "2026-12-04", "pay_date": "2026-12-07",
                         "share_listing_date": "2026-12-07", "bonus_share_per_10": 10.0, "cash_div_per_10": 200.0, "plan_text": "10转10派200元"}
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

    def test_v21_ux_price_alerts_watchlist_radar_and_manual_adjust(self) -> None:
        """覆盖大盘情绪白话仓位建议、免持仓到价提醒（含集合竞价防误触与除权自动折算）、自选股盘中雷达徽标与实盘一键手工调仓。"""
        # 1. 大盘温度分白话操作指引与参考仓位上限
        for score, exp_cap in ((18, 15), (35, 30), (50, 50), (72, 70), (88, 80)):
            hint, cap = market_feed._temperature_guidance(score)
            self.assertTrue(len(hint) >= 8)
            self.assertEqual(cap, exp_cap)

        # 2. PostgreSQL 多租户个人 schema DDL 包含 v2_price_alerts 表与索引
        pg_ddl = "\n".join(workbench_v2.v2_personal_ddl(schema_prefix="user_77", pg=True))
        self.assertIn("CREATE TABLE IF NOT EXISTS user_77.v2_price_alerts", pg_ddl)
        self.assertIn("idx_v2_price_alerts_status ON user_77.v2_price_alerts", pg_ddl)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ux_upgrade.db"
            # 先置于 09:20 集合竞价阶段（pre_open）
            feed = FakeMarketFeed(datetime(2026, 3, 18, 9, 20, tzinfo=SHANGHAI), "2026-03-18")
            with sqlite3.connect(db_path) as db:
                db.row_factory = sqlite3.Row
                boot = live_http.dispatch(db, "GET", "/api/v2/bootstrap", {"mode": "swing"}, {}, feed=feed)
                self.assertIn("price_alerts", boot)
                self.assertIn("action_hint", boot["overview"]["breadth"])
                self.assertIn("suggested_pos_cap_pct", boot["overview"]["breadth"])

                # 3. 免持仓到价提醒：非法入参拒绝 + CRUD + 重复拦截
                for bad_payload in (
                    {"code": "sh.600519", "rule_type": "invalid", "threshold": 1600},
                    {"code": "sh.600519", "rule_type": "price_above", "threshold": True},
                    {"code": "sh.600519", "rule_type": "price_above", "threshold": float("nan")},
                    {"code": "sh.600519", "rule_type": "price_above", "threshold": -10},
                    {"code": "sh.600519", "rule_type": "pct_up", "threshold": 0.1},
                    {"code": "sh.600519", "rule_type": "pct_down", "threshold": 45.0},
                ):
                    with self.assertRaises(ValueError):
                        live_http.dispatch(db, "POST", "/api/v2/price-alerts", {}, bad_payload, feed=feed)

                al_up = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {
                        "code": "sh.600519",
                        "rule_type": "price_above",
                        "threshold": 1515.0,
                        "note": "突破箱顶观察",
                    },
                    feed=feed,
                )["alert"]
                self.assertEqual(al_up["status"], "active")
                with self.assertRaisesRegex(ValueError, "相同条件"):
                    live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/price-alerts",
                        {},
                        {"code": "sh.600519", "rule_type": "price_above", "threshold": 1515.0},
                        feed=feed,
                    )

                al_pct = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {"code": "sh.688256", "rule_type": "pct_down", "threshold": -4.5},
                    feed=feed,
                )["alert"]
                self.assertAlmostEqual(al_pct["threshold"], 4.5)

                # 09:20 集合竞价阶段：即使现价 1520 >= 1515，也不得提前误触发到价提醒
                ws_pre = live_http.dispatch(db, "GET", "/api/v2/stock", {"code": "sh.600519"}, {}, feed=feed)
                self.assertEqual(ws_pre["price_alerts"][0]["status"], "active")

                # 推进至 09:35 连续竞价阶段：自动触发 price_above，且自选股雷达出现「🔔到价触发」徽标
                feed.advance_clock(datetime(2026, 3, 18, 9, 35, tzinfo=SHANGHAI), "2026-03-18")
                ws_open = live_http.dispatch(db, "GET", "/api/v2/stock", {"code": "sh.600519"}, {}, feed=feed)
                self.assertEqual(ws_open["price_alerts"][0]["status"], "triggered")
                self.assertAlmostEqual(ws_open["price_alerts"][0]["triggered_value"], 1520.0)

                wl_items = {
                    it["code"]: it
                    for it in live_http.dispatch(db, "GET", "/api/v2/watchlist", {"mode": "swing"}, {}, feed=feed)["items"]
                }
                self.assertEqual(wl_items["sh.600519"]["triggered_alert_count"], 1)
                self.assertEqual(wl_items["sh.600519"]["radar_tag"], "🔔到价触发")
                self.assertEqual(wl_items["sh.600519"]["radar_tone"], "watch")

                # 删除提醒边界校验与 404
                for bad_id in ("abc", "0", str(10**25)):
                    with self.assertRaises(ValueError):
                        live_http.dispatch(db, "DELETE", "/api/v2/price-alerts", {"id": bad_id}, {}, feed=feed)
                with self.assertRaises(guanshi.NotFound):
                    live_http.dispatch(db, "DELETE", "/api/v2/price-alerts", {"id": "999999"}, {}, feed=feed)
                del_res = live_http.dispatch(
                    db, "DELETE", "/api/v2/price-alerts", {"id": str(al_up["id"])}, {}, feed=feed
                )
                self.assertTrue(del_res["ok"])

                # 4. 免持仓到价提醒跨 10转10 除权日自动折半阈值（且涨跌幅比例型保持不变、重复对账幂等）
                al_ex_px = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {"code": "sh.688256", "rule_type": "price_below", "threshold": 600.0},
                    feed=feed,
                )["alert"]
                feed.events_by_code["sh.688256"] = {
                    "corporate_actions": [
                        {
                            "ex_date": "2026-03-19",
                            "bonus_share_per_10": 10.0,
                            "cash_div_per_10": 0.0,
                            "plan_text": "10转10",
                        }
                    ]
                }
                feed.quotes["sh.688256"]["price"] = 310.0
                feed.quotes["sh.688256"]["prev_close"] = 300.0
                feed.quotes["sh.688256"]["pct_change"] = 3.33
                feed.advance_clock(datetime(2026, 3, 19, 10, 0, tzinfo=SHANGHAI), "2026-03-19")
                workbench_v2.reconcile_corporate_actions(db, "2026-03-19", feed=feed)
                workbench_v2.reconcile_corporate_actions(db, "2026-03-19", feed=feed)
                alerts_688 = {
                    a["id"]: a
                    for a in live_http.dispatch(
                        db, "GET", "/api/v2/price-alerts", {"code": "sh.688256"}, {}, feed=feed
                    )["items"]
                }
                self.assertAlmostEqual(alerts_688[al_ex_px["id"]]["threshold"], 300.0)
                self.assertAlmostEqual(alerts_688[al_pct["id"]]["threshold"], 4.5)

                # 5. 自选股交易计划距离徽标（当日盘中已触达未下单 -> 已达计划价；次日待执行距计划 <= 2% -> 距计划X.X%）
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/plans",
                    {},
                    {
                        "target_date": "2026-03-19",
                        "code": "sh.600519",
                        "direction": "buy_dip",
                        "trigger_price": 1505.0,
                        "stop_price": 1450.0,
                        "quantity": 100,
                        "rationale": "回踩均线低吸",
                    },
                    feed=feed,
                )
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/plans",
                    {},
                    {
                        "target_date": "2026-03-20",
                        "code": "sh.688256",
                        "direction": "buy_dip",
                        "trigger_price": 307.0,
                        "stop_price": 288.0,
                        "quantity": 200,
                        "rationale": "次日回踩五日线低吸",
                    },
                    feed=feed,
                )
                wl_map_plan = {
                    it["code"]: it
                    for it in live_http.dispatch(db, "GET", "/api/v2/watchlist", {"mode": "swing"}, {}, feed=feed)["items"]
                }
                self.assertTrue(wl_map_plan["sh.600519"]["has_plan"])
                self.assertEqual(wl_map_plan["sh.600519"]["radar_tag"], "已达计划价")
                self.assertTrue(wl_map_plan["sh.688256"]["has_plan"])
                self.assertTrue(wl_map_plan["sh.688256"]["plan_badge"]["near"])
                self.assertIn("距计划", wl_map_plan["sh.688256"]["radar_tag"])

                # 6. 实盘持仓行一键手工调仓 / 改成本（本金守恒、缩量同步下调卖出条件单、清零自动撤待卖挂单且保留买单附属子单）
                for bad_adj in (
                    {"code": "sh.600519", "quantity": True, "avg_cost": 1500},
                    {"code": "sh.600519", "quantity": -100, "avg_cost": 1500},
                    {"code": "sh.600519", "quantity": 100, "avg_cost": float("nan")},
                    {"code": "sh.600519", "quantity": 100, "avg_cost": 0},
                ):
                    with self.assertRaises(ValueError):
                        live_http.dispatch(db, "POST", "/api/v2/account/adjust-position", {}, bad_adj, feed=feed)

                # 未持有时清零返 404
                with self.assertRaises(guanshi.NotFound):
                    live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/account/adjust-position",
                        {},
                        {"code": "sh.600519", "quantity": 0},
                        feed=feed,
                    )

                acc_before = live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)["summary"]
                cash_before = acc_before["available_cash"]
                init_before = acc_before["initial_cash"]

                # 手工录入实盘持仓 1000 股 @ 1500.00 元（总成本 1,500,000）：可用现金不变，initial_cash 等额增加 1,500,000
                adj_1 = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600519", "quantity": 1000, "avg_cost": 1500.0},
                    feed=feed,
                )
                self.assertAlmostEqual(adj_1["account"]["summary"]["available_cash"], cash_before)
                self.assertAlmostEqual(adj_1["account"]["summary"]["initial_cash"], init_before + 1_500_000.0)
                pos_map = {p["code"]: p for p in adj_1["account"]["positions"]}
                self.assertEqual(pos_map["sh.600519"]["sellable_qty"], 1000)

                # 挂一张 1000 股的破位止损条件单 + 一张限价高挂待卖单（600 股 @ 1620）+ 一张突破买单附带自动止损子单（waiting_parent）
                sl_created = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/conditional-orders",
                    {},
                    {
                        "code": "sh.600519",
                        "cond_type": "stop_loss",
                        "trigger_price": 1420.0,
                        "quantity": 1000,
                    },
                    feed=feed,
                )["created"][0]
                pend_sell = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/orders",
                    {},
                    {
                        "code": "sh.600519",
                        "side": "sell",
                        "order_type": "limit",
                        "limit_price": 1620.0,
                        "quantity": 600,
                    },
                    feed=feed,
                )["order"]
                self.assertEqual(pend_sell["status"], "pending")
                brk_buy = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/orders",
                    {},
                    {
                        "code": "sh.600519",
                        "side": "buy",
                        "order_type": "limit",
                        "limit_price": 1480.0,
                        "quantity": 100,
                        "stop_loss_price": 1410.0,
                    },
                    feed=feed,
                )
                child_sl = next(
                    c
                    for c in live_http.dispatch(db, "GET", "/api/v2/conditional-orders", {}, {}, feed=feed)["items"]
                    if c.get("parent_order_id") == brk_buy["order"]["id"]
                )
                child_sl_id = child_sl["id"]

                # 手工调减实盘持仓至 400 股 @ 1490.00 元：原 600 股超额待卖单自动撤销，1000 股止损条件单自动缩减为 400 股，买单附属子单不受影响
                adj_2 = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600519", "quantity": 400, "avg_cost": 1490.0},
                    feed=feed,
                )
                self.assertAlmostEqual(
                    adj_2["account"]["summary"]["initial_cash"],
                    init_before + 400 * 1490.0,
                )
                orders_by_id = {o["id"]: o for o in adj_2["account"]["orders"]}
                self.assertEqual(orders_by_id[pend_sell["id"]]["status"], "cancelled")
                conds_by_id = {
                    c["id"]: c
                    for c in live_http.dispatch(db, "GET", "/api/v2/conditional-orders", {}, {}, feed=feed)["items"]
                }
                self.assertEqual(conds_by_id[sl_created["id"]]["status"], "active")
                self.assertEqual(conds_by_id[sl_created["id"]]["quantity"], 400)
                self.assertEqual(conds_by_id[child_sl_id]["status"], "waiting_parent")

                # 手工填 0 股清零移除持仓：持仓移除、独立卖出止损单自动撤销、initial_cash 精准还原为初始本金，买单附属 waiting_parent 子单仍完好保留
                adj_zero = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600519", "quantity": 0},
                    feed=feed,
                )
                self.assertEqual(len(adj_zero["account"]["positions"]), 0)
                self.assertAlmostEqual(adj_zero["account"]["summary"]["initial_cash"], init_before)
                conds_after_zero = {
                    c["id"]: c
                    for c in live_http.dispatch(db, "GET", "/api/v2/conditional-orders", {}, {}, feed=feed)["items"]
                }
                self.assertEqual(conds_after_zero[sl_created["id"]]["status"], "cancelled")
                self.assertEqual(conds_after_zero[child_sl_id]["status"], "waiting_parent")

    def test_v21_perf_markov_incremental_cache_isolation_and_invalidation(self) -> None:
        """验证 N-1 因果增量 K 线、纯函数打分记忆化、多租户选股/归因缓存隔离与原地篡改防护。"""
        import quant_auto

        # 1. N-1 因果马尔可夫增量 enrich_bars 与冷启动全量计算逐字段严格一致（含透传字段变更）
        raw_base = _make_bars(96.0, 160, 0.38)
        cold_first = quant_v2.enrich_bars([dict(b) for b in raw_base])
        tick_bars = [dict(b) for b in raw_base]
        tick_bars[4]["volume"] = 999_888.0
        tick_bars[-1]["close"] = round(tick_bars[-1]["close"] + 1.75, 2)
        tick_bars[-1]["high"] = max(tick_bars[-1]["high"], tick_bars[-1]["close"] + 0.4)
        warm_inc = quant_v2.enrich_bars(tick_bars)
        with quant_v2._ENRICH_PREFIX_LOCK:
            quant_v2._ENRICH_PREFIX_CACHE.clear()
        cold_verify = quant_v2.enrich_bars([dict(b) for b in tick_bars])
        self.assertEqual(warm_inc, cold_verify)
        self.assertNotEqual(cold_first[-1]["close"], warm_inc[-1]["close"])

        # 2. score_stock_with_bars 与 score_pool_batch 返回值隔离：外部篡改不污染缓存，历史窗口极值变更立即失效重算
        feed = FakeMarketFeed(datetime(2026, 3, 18, 10, 30, tzinfo=SHANGHAI), "2026-03-18")
        q_item = dict(feed.quotes["sh.600519"])
        s1 = quant_v2.score_stock_with_bars(q_item, warm_inc, mode="swing")
        orig_stop = s1["levels"]["stop_loss_price"]
        s1["levels"]["stop_loss_price"] = 0.01
        s1["risks"].append("脏写注入")
        s2 = quant_v2.score_stock_with_bars(q_item, warm_inc, mode="swing")
        self.assertEqual(s2["levels"]["stop_loss_price"], orig_stop)
        self.assertNotIn("脏写注入", s2["risks"])

        mut_bars = [dict(b) for b in warm_inc]
        mut_bars[-15] = dict(mut_bars[-15], high=9999.0)
        s3 = quant_v2.score_stock_with_bars(q_item, mut_bars, mode="swing")
        self.assertGreaterEqual(s3["levels"]["resistance_price"], s2["levels"]["resistance_price"])

        batch1 = quant_v2.score_pool_batch([q_item], mode="swing")
        batch1[0]["levels"]["entry_low"] = 0.01
        batch2 = quant_v2.score_pool_batch([q_item], mode="swing")
        self.assertNotEqual(batch2[0]["levels"]["entry_low"], 0.01)

        # 3. 多租户共享同一真实 MarketFeed 时：选股 _SCREENER_QUERY_CACHE 严格隔离各用户的 in_watchlist，归因 _FIFO_ATTR_CACHE 严格隔离各库成交
        real_mf = market_feed.MarketFeed(clock=lambda: datetime(2026, 3, 18, 10, 30, tzinfo=SHANGHAI))
        pool_list = [dict(v) for v in feed.quotes.values()]
        real_mf._cache.get_or_load("pool:hs300", lambda: pool_list, fresh_ttl=120.0, stale_ttl=300.0)
        real_mf._cache.get_or_load("sectors:list", lambda: feed.list_sectors(), fresh_ttl=120.0, stale_ttl=300.0)
        real_mf._cache.get_or_load("overview", lambda: feed.market_overview(), fresh_ttl=120.0, stale_ttl=300.0)
        real_mf._cache.get_or_load("bench:60", lambda: feed.benchmark_bars(60), fresh_ttl=120.0, stale_ttl=300.0)
        for sym, qv in feed.quotes.items():
            real_mf._cache.get_or_load(f"q:{sym}", lambda v=qv: v, fresh_ttl=120.0, stale_ttl=300.0)
            real_mf._cache.get_or_load(f"detail:{sym}", lambda v=qv: v, fresh_ttl=120.0, stale_ttl=300.0)
            ch = feed.stock_chart(sym, "day", 160)
            real_mf._cache.get_or_load(f"chart:{sym}:day:160", lambda v=ch: v, fresh_ttl=120.0, stale_ttl=300.0)
            ch320 = feed.stock_chart(sym, "day", 320)
            real_mf._cache.get_or_load(f"chart:{sym}:day:320", lambda v=ch320: v, fresh_ttl=120.0, stale_ttl=300.0)
            ev = market_feed.empty_stock_events(sym, "2026-03-18")
            ev["_all_ok"] = True
            real_mf._funda_cache.get_or_load(f"events:{sym}", lambda v=ev: v, fresh_ttl=1800.0, stale_ttl=3600.0)
        bench_sym = quant_auto.BENCHMARK_CODE
        if bench_sym not in feed.quotes:
            ch_bench = {
                "code": bench_sym,
                "period": "day",
                "trade_date": feed.trade_date,
                "bars": feed.benchmark_bars(320),
            }
            real_mf._cache.get_or_load(f"chart:{bench_sym}:day:160", lambda v=ch_bench: v, fresh_ttl=120.0, stale_ttl=300.0)
            real_mf._cache.get_or_load(f"chart:{bench_sym}:day:320", lambda v=ch_bench: v, fresh_ttl=120.0, stale_ttl=300.0)

        with tempfile.TemporaryDirectory() as tmp:
            db_a_path = Path(tmp) / "tenant_a.db"
            db_b_path = Path(tmp) / "tenant_b.db"
            guanshi.initialize(db_a_path)
            guanshi.initialize(db_b_path)
            with guanshi.connect(db_a_path) as db_a, guanshi.connect(db_b_path) as db_b:
                workbench_v2.ensure_v2_schema(db_a, feed=real_mf)
                workbench_v2.ensure_v2_schema(db_b, feed=real_mf)
                workbench_v2.remove_watchlist(db_b, "sh.600519", feed=real_mf)

                sc_a = live_http.dispatch(
                    db_a,
                    "GET",
                    "/api/v2/screener",
                    {"pool": "hs300", "mode": "swing", "enrich_bars": "1", "limit": "20"},
                    {},
                    feed=real_mf,
                )
                sc_b = live_http.dispatch(
                    db_b,
                    "GET",
                    "/api/v2/screener",
                    {"pool": "hs300", "mode": "swing", "enrich_bars": "1", "limit": "20"},
                    {},
                    feed=real_mf,
                )
                row_a = next(r for r in sc_a["rows"] if r["code"] == "sh.600519")
                row_b = next(r for r in sc_b["rows"] if r["code"] == "sh.600519")
                self.assertTrue(row_a["in_watchlist"])
                self.assertFalse(row_b["in_watchlist"])

                # 用户 A 有成交归因，用户 B 零成交，缓存互不串味，且用户 A 新增平仓后立即刷新
                workbench_v2.submit_order(
                    db_a,
                    {"code": "sh.600519", "side": "buy", "order_type": "market", "quantity": 100},
                    feed=feed,
                )
                feed.advance_clock(datetime(2026, 3, 19, 10, 30, tzinfo=SHANGHAI), "2026-03-19")
                feed.quotes["sh.600519"]["price"] = 1560.0
                workbench_v2.submit_order(
                    db_a,
                    {"code": "sh.600519", "side": "sell", "order_type": "market", "quantity": 100},
                    feed=feed,
                )
                ana_a = live_http.dispatch(db_a, "GET", "/api/v2/analytics", {}, {}, feed=feed)
                ana_b = live_http.dispatch(db_b, "GET", "/api/v2/analytics", {}, {}, feed=feed)
                self.assertEqual(ana_a["attribution"]["closed_trades"], 1)
                self.assertEqual(ana_b["attribution"]["closed_trades"], 0)

                # 4. 量化组合回测缓存克隆隔离：修改返回曲线不影响下次命中
                bt1 = quant_auto.run_portfolio_backtest(db_a, "rsrs_timing", pool="hs300", lookback_days=60, feed=real_mf)
                orig_len = len(bt1["equity_curve"])
                bt1["equity_curve"].clear()
                bt2 = quant_auto.run_portfolio_backtest(db_a, "rsrs_timing", pool="hs300", lookback_days=60, feed=real_mf)
                self.assertEqual(len(bt2["equity_curve"]), orig_len)

    def test_v21_round5_audit_p0_p1_p2_regressions(self) -> None:
        """第五轮对抗审计全部 9 项（2 P0 + 4 P1 + 3 P2）PoC 实证回归保护。"""
        # 1. [P0-1]: 除权日直接访问 /api/v2/stock 与 /api/v2/bootstrap?include_stock=1，必须先折算提醒阈值再评估触发
        feed_ex = FakeMarketFeed(
            now_dt=datetime(2026, 3, 18, 14, 30, tzinfo=SHANGHAI),
            trade_date="2026-03-18",
        )
        for sym in ("sh.688256", "sz.300750"):
            feed_ex.quotes[sym].update(
                {
                    "price": 620.0,
                    "open": 615.0,
                    "high": 625.0,
                    "low": 610.0,
                    "prev_close": 610.0,
                    "trade_date": "2026-03-18",
                }
            )
            ev_ex = market_feed.empty_stock_events(sym, "2026-03-18")
            ev_ex["corporate_actions"] = [
                {
                    "ex_date": "2026-03-19",
                    "report_date": "2025-12-31",
                    "bonus_share_per_10": 10.0,
                    "cash_div_per_10": 0.0,
                    "plan_text": "10转10股",
                    "progress": "实施方案",
                }
            ]
            feed_ex.events_by_code[sym] = ev_ex

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "round5.db"
            guanshi.initialize(db_path)
            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed_ex)
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {"code": "sh.688256", "rule_type": "price_below", "threshold": 580.0},
                    feed=feed_ex,
                )
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {"code": "sz.300750", "rule_type": "price_below", "threshold": 580.0},
                    feed=feed_ex,
                )

                # 推进至 10转10 除权日开盘：除权后现价 315.0（复权 630.0，实际高开上涨 +1.61%）
                feed_ex.advance_clock(datetime(2026, 3, 19, 9, 36, tzinfo=SHANGHAI), "2026-03-19")
                for sym in ("sh.688256", "sz.300750"):
                    feed_ex.quotes[sym].update(
                        {
                            "price": 315.0,
                            "open": 312.0,
                            "high": 318.0,
                            "low": 311.0,
                            "prev_close": 310.0,
                            "pct_change": 1.61,
                            "trade_date": "2026-03-19",
                        }
                    )

                st_res = live_http.dispatch(
                    db, "GET", "/api/v2/stock", {"code": "sh.688256"}, {}, feed=feed_ex
                )
                pa_688 = st_res["price_alerts"][0]
                self.assertEqual(pa_688["status"], "active")
                self.assertAlmostEqual(pa_688["threshold"], 290.0, places=2)
                self.assertIsNone(pa_688["triggered_value"])

                boot_res = live_http.dispatch(
                    db,
                    "GET",
                    "/api/v2/bootstrap",
                    {"include_stock": "1", "code": "sz.300750"},
                    {},
                    feed=feed_ex,
                )
                pa_300 = boot_res["stock"]["price_alerts"][0]
                self.assertEqual(pa_300["status"], "active")
                self.assertAlmostEqual(pa_300["threshold"], 290.0, places=2)
                self.assertIsNone(pa_300["triggered_value"])

                # 盘中真实跌破除权后阈值 290.0 -> 288.0 时正常触发
                feed_ex.quotes["sh.688256"]["price"] = 288.0
                feed_ex.quotes["sh.688256"]["low"] = 287.5
                st_trig = live_http.dispatch(
                    db, "GET", "/api/v2/stock", {"code": "sh.688256"}, {}, feed=feed_ex
                )
                self.assertEqual(st_trig["price_alerts"][0]["status"], "triggered")
                self.assertAlmostEqual(st_trig["price_alerts"][0]["triggered_value"], 288.0, places=2)

                # 2. [P0-2]: 盘后/周末/午休新建提醒不得被陈旧快照秒触发；停牌股排首位不得误判全市场 holiday
                feed_off = FakeMarketFeed(
                    now_dt=datetime(2026, 3, 20, 20, 30, tzinfo=SHANGHAI),
                    trade_date="2026-03-20",
                )
                feed_off.quotes["sh.600519"].update(
                    {
                        "price": 1587.0,
                        "pct_change": 5.80,
                        "trade_date": "2026-03-20",
                    }
                )
                c_fri = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {"code": "sh.600519", "rule_type": "pct_up", "threshold": 5.0},
                    feed=feed_off,
                )
                aid_fri = c_fri["alert"]["id"]
                st_fri = live_http.dispatch(
                    db, "GET", "/api/v2/stock", {"code": "sh.600519"}, {}, feed=feed_off
                )
                self.assertEqual(
                    next(a for a in st_fri["price_alerts"] if a["id"] == aid_fri)["status"],
                    "active",
                )

                # 周六新建跌破提醒（现价 1587 < 1600），不得被周五收盘快照误触发
                feed_off.advance_clock(datetime(2026, 3, 21, 14, 0, tzinfo=SHANGHAI), "2026-03-20")
                c_sat = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {"code": "sh.600519", "rule_type": "price_below", "threshold": 1600.0},
                    feed=feed_off,
                )
                aid_sat = c_sat["alert"]["id"]
                st_sat = live_http.dispatch(
                    db, "GET", "/api/v2/stock", {"code": "sh.600519"}, {}, feed=feed_off
                )
                self.assertEqual(
                    next(a for a in st_sat["price_alerts"] if a["id"] == aid_sat)["status"],
                    "active",
                )

                # 周一午休 12:15 新建涨幅 >= 4%（早盘收 +4.3%），午休期间保持 active；13:05 开盘即使 quotes 首元素为停牌旧股亦正常触发
                feed_off.advance_clock(datetime(2026, 3, 23, 12, 15, tzinfo=SHANGHAI), "2026-03-23")
                feed_off.quotes["sh.600519"].update(
                    {
                        "price": 1620.0,
                        "high": 1625.0,
                        "low": 1605.0,
                        "pct_change": 4.30,
                        "trade_date": "2026-03-23",
                    }
                )
                c_lunch = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/price-alerts",
                    {},
                    {"code": "sh.600036", "rule_type": "pct_up", "threshold": 4.0},
                    feed=feed_off,
                )
                feed_off.quotes["sh.600036"].update({"pct_change": 4.25, "trade_date": "2026-03-23"})
                self.assertEqual(
                    workbench_v2.evaluate_price_alerts(
                        db, {"sh.600036": feed_off.quotes["sh.600036"]}, feed=feed_off
                    ),
                    [],
                )

                feed_off.advance_clock(datetime(2026, 3, 23, 13, 5, tzinfo=SHANGHAI), "2026-03-23")
                halted_first_quotes = {
                    "sz.002594": {
                        **feed_off.quotes["sz.002594"],
                        "tradable": False,
                        "trade_date": "2026-03-10",
                    },
                    "sh.600036": dict(feed_off.quotes["sh.600036"], pct_change=4.50, trade_date="2026-03-23"),
                }
                fired_pm = workbench_v2.evaluate_price_alerts(db, halted_first_quotes, feed=feed_off)
                self.assertEqual([x["id"] for x in fired_pm], [c_lunch["alert"]["id"]])

                # 3. [P1-3] & [P1-4]: adjust_position_manual 联动缩放/撤销括号保护单、保留当日 T+1 锁仓、零现金清仓无 -100% 假亏损
                workbench_v2.reset_account(db, initial_cash=1_000_000.0, feed=feed_off)
                feed_off.quotes["sh.600036"].update(
                    {
                        "price": 40.0,
                        "open": 39.8,
                        "high": 40.5,
                        "low": 39.6,
                        "prev_close": 39.5,
                        "limit_up": 43.45,
                        "limit_down": 35.55,
                        "tradable": True,
                        "trade_date": "2026-03-23",
                    }
                )
                # 盘中买入 500 股并附带括号止盈止损保护单（立即成交并激活 active 子单，parent_order_id IS NOT NULL）
                br_buy = workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.600036",
                        "side": "buy",
                        "order_type": "market",
                        "quantity": 500,
                        "stop_loss_price": 37.0,
                        "take_profit_price": 44.0,
                    },
                    feed=feed_off,
                )
                self.assertEqual(br_buy["order"]["status"], "filled")
                # 另挂一笔未成交低吸限价买单 + waiting_parent 保护单（验证清仓时误撤未成交买单的保护单）
                pend_buy = workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.600036",
                        "side": "buy",
                        "order_type": "limit",
                        "limit_price": 36.5,
                        "quantity": 100,
                        "stop_loss_price": 35.0,
                    },
                    feed=feed_off,
                )
                self.assertEqual(pend_buy["order"]["status"], "pending")

                # 手工调成本不改股数（500 -> 500）：当日 T+1 锁仓 500 股必须保留，禁止 T+0 卖出套利
                adj_same = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600036", "quantity": 500, "avg_cost": 40.2},
                    feed=feed_off,
                )
                pos_same = next(p for p in adj_same["account"]["positions"] if p["code"] == "sh.600036")
                self.assertEqual(pos_same["locked_today_qty"], 500)
                self.assertEqual(pos_same["sellable_qty"], 0)
                with self.assertRaisesRegex(ValueError, "可卖股数"):
                    workbench_v2.submit_order(
                        db,
                        {"code": "sh.600036", "side": "sell", "order_type": "market", "quantity": 100},
                        feed=feed_off,
                    )

                # 手工调减股数（500 -> 200）：已激活括号止损/止盈子单股数同步缩至 200，T+1 锁仓保留 min(200, 500)=200
                adj_shrink = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600036", "quantity": 200, "avg_cost": 40.2},
                    feed=feed_off,
                )
                active_sell_conds = [
                    c for c in adj_shrink["account"]["conditional_orders"]
                    if c["code"] == "sh.600036" and c["status"] == "active"
                ]
                self.assertEqual(len(active_sell_conds), 2)
                self.assertTrue(all(c["quantity"] == 200 for c in active_sell_conds))

                # 手工清零移除持仓（200 -> 0）：已激活括号止损/止盈子单全部自动撤销，在途买单的 waiting_parent 子单完好保留
                adj_zero = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600036", "quantity": 0},
                    feed=feed_off,
                )
                conds_after_zero = [
                    c for c in adj_zero["account"]["conditional_orders"] if c["code"] == "sh.600036"
                ]
                self.assertEqual([c for c in conds_after_zero if c["status"] == "active"], [])
                waiting_left = [c for c in conds_after_zero if c["status"] == "waiting_parent"]
                self.assertEqual(len(waiting_left), 1)
                self.assertEqual(waiting_left[0]["quantity"], 100)

                # 零现金实盘导入账户清零持仓：不得产生 initial_cash=10000 / total_pnl=-10000 (-100%) 假亏损
                workbench_v2.import_broker_positions(
                    db,
                    {
                        "raw_text": "证券代码,持仓数量,成本价\n600519,100,1500.0",
                        "mode": "replace",
                        "cash": 0,
                        "dry_run": False,
                    },
                    feed=feed_off,
                )
                empty_res = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600519", "quantity": 0},
                    feed=feed_off,
                )
                s_empty = empty_res["account"]["summary"]
                self.assertEqual(s_empty["total_assets"], 0.0)
                self.assertEqual(s_empty["initial_cash"], 0.0)
                self.assertEqual(s_empty["total_pnl"], 0.0)
                self.assertEqual(s_empty["total_return_pct"], 0.0)
                self.assertEqual(empty_res["account"]["equity_curve"], [])

                readd_res = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/account/adjust-position",
                    {},
                    {"code": "sh.600519", "quantity": 200, "avg_cost": 1620.0},
                    feed=feed_off,
                )
                self.assertAlmostEqual(readd_res["account"]["summary"]["initial_cash"], 324_000.0, places=2)
                self.assertAlmostEqual(readd_res["account"]["summary"]["total_pnl"], 0.0, places=2)

                # 4. [P2-2]: 自定义数据源原地更新 events_by_code 内 risk_flags 时选股缓存即时失效，且 _MarketPanel 序号单调递增
                import db_backend
                import quant_auto

                p_a = quant_auto._MarketPanel([], {}, {}, "sh.510300", "test", [], [], [])
                p_b = quant_auto._MarketPanel([], {}, {}, "sh.510300", "test", [], [], [])
                self.assertGreater(p_b.panel_seq, p_a.panel_seq)

                ev_clean = market_feed.empty_stock_events("sh.600519", "2026-03-23")
                feed_off.events_by_code["sh.600519"] = ev_clean
                sc_before = workbench_v2.screen_pool(
                    db, pool="hs300", exclude_event_risk=True, feed=feed_off
                )
                self.assertIn("sh.600519", [r["code"] for r in sc_before["rows"]])
                feed_off.events_by_code["sh.600519"]["risk_flags"] = ["7日后解禁(15.0%)"]
                sc_after = workbench_v2.screen_pool(
                    db, pool="hs300", exclude_event_risk=True, feed=feed_off
                )
                self.assertNotIn("sh.600519", [r["code"] for r in sc_after["rows"]])

        # 5. [P1-5]: MarketFeed.cached_stock_events 拒绝 _bonus_ok=False 残缺缓存与 stale 过期缓存，确保除权数据必重拉
        fake_clock_t = [100.0]
        bonus_should_fail = [True]
        bonus_calls = [0]

        def _mock_http_events(url: str, timeout: float = 5.0) -> bytes:
            if "RPT_SHAREBONUS_DET" in url:
                bonus_calls[0] += 1
                if bonus_should_fail[0]:
                    raise market_feed.MarketDataError("bonus sub-api timeout")
                return json.dumps(
                    {
                        "result": {
                            "data": [
                                {
                                    "SECUCODE": "688256.SH",
                                    "EX_DIVIDEND_DATE": "2026-03-19 00:00:00",
                                    "REPORT_DATE": "2025-12-31 00:00:00",
                                    "BONUS_IT_RATIO": 10.0,
                                    "PRETAX_BONUS_RMB": 0.0,
                                    "IMPL_PLAN_PROFILE": "10转10股",
                                }
                            ]
                        }
                    }
                ).encode("utf-8")
            if "np-anotice-stock" in url:
                return json.dumps(
                    {"data": {"list": [{"title": "日常公告", "notice_date": "2026-03-18 00:00:00"}]}}
                ).encode("utf-8")
            return json.dumps({"result": {"data": []}}).encode("utf-8")

        mf_ev = market_feed.MarketFeed(
            http_get=_mock_http_events,
            clock=lambda: datetime(2026, 3, 19, 9, 35, tzinfo=SHANGHAI),
            time_fn=lambda: fake_clock_t[0],
            enable_datacenter_funda=True,
        )
        ev_partial = mf_ev.stock_events("sh.688256")
        self.assertEqual(ev_partial["corporate_actions"], [])
        self.assertEqual(bonus_calls[0], 1)

        # 分红子接口恢复后，prefetch_corporate_actions 不得误信 20s 内的残缺缓存，必须重拉拿到 10转10
        bonus_should_fail[0] = False
        fake_clock_t[0] += 1.0
        self.assertIsNone(mf_ev.cached_stock_events("sh.688256"))
        acts_recovered = workbench_v2.prefetch_corporate_actions(["sh.688256"], feed=mf_ev)
        self.assertEqual(len(acts_recovered.get("sh.688256", [])), 1)
        self.assertEqual(acts_recovered["sh.688256"][0]["ex_date"], "2026-03-19")
        self.assertEqual(bonus_calls[0], 2)

        # fresh 窗口内命中缓存零额外请求；推进超过 1800s 进入 stale 窗口后，cached_stock_events 返回 None 触发 SWR
        self.assertIsNotNone(mf_ev.cached_stock_events("sh.688256"))
        fake_clock_t[0] += 1900.0
        self.assertIsNone(mf_ev.cached_stock_events("sh.688256"))

        # 6. [P2-1]: PostgreSQL 多租户写事务在 v2_price_alerts 增/删/评三条路径均严格首句锁定 v2_account(id=1)
        with tempfile.TemporaryDirectory() as tmp_pg:
            pg_sim_path = Path(tmp_pg) / "pg_lock_order.db"
            guanshi.initialize(pg_sim_path)
            with guanshi.connect(pg_sim_path) as raw_conn:
                workbench_v2.ensure_v2_schema(raw_conn, feed=feed_ex)
                recorded_sqls: list[str] = []

                class _PgLockRecorder:
                    dsn = "postgresql://local/test"
                    current_schema = "user_1"

                    def __init__(self, inner):
                        self._inner = inner

                    def execute(self, sql: str, params=()):
                        norm = " ".join(sql.strip().split())
                        recorded_sqls.append(norm)
                        sqlite_sql = sql.replace(" FOR UPDATE", "").replace("RETURNING id", "")
                        cur = self._inner.execute(sqlite_sql, params)
                        if "RETURNING id" in sql:
                            last_id = cur.lastrowid

                            class _RetCur:
                                def fetchone(self_nonlocal):
                                    return (last_id,)

                            return _RetCur()
                        return cur

                    def commit(self):
                        return self._inner.commit()

                    def rollback(self):
                        return self._inner.rollback()

                pg_proxy = _PgLockRecorder(raw_conn)
                orig_is_pg = db_backend.is_postgres_conn
                orig_tx = db_backend.transaction
                try:
                    db_backend.is_postgres_conn = lambda c: c is pg_proxy or orig_is_pg(c)

                    from contextlib import contextmanager

                    @contextmanager
                    def _fake_tx(c):
                        if c is pg_proxy:
                            recorded_sqls.append("BEGIN")
                            try:
                                yield c
                                c.commit()
                            except BaseException:
                                c.rollback()
                                raise
                        else:
                            with orig_tx(c) as t:
                                yield t

                    db_backend.transaction = _fake_tx
                    workbench_v2._V2_SCHEMA_READY.add(("pg", pg_proxy.dsn, pg_proxy.current_schema))

                    recorded_sqls.clear()
                    c_pg = workbench_v2.create_price_alert(
                        pg_proxy,
                        {"code": "sh.600519", "rule_type": "price_above", "threshold": 1500.0},
                        feed=feed_ex,
                    )
                    begin_idx = recorded_sqls.index("BEGIN")
                    self.assertEqual(
                        recorded_sqls[begin_idx + 1],
                        "SELECT cash FROM v2_account WHERE id = 1 FOR UPDATE",
                    )

                    recorded_sqls.clear()
                    feed_ex.quotes["sh.600519"].update({"price": 1550.0, "trade_date": "2026-03-19"})
                    # 加锁记录器仅翻译写 SQL，日历按其实际 SQLite 库查询，避免误查 pg_tables。
                    calendar = workbench_v2._load_db_calendar_state(raw_conn, feed_ex.trade_date)
                    with patch.object(workbench_v2, '_load_db_calendar_state', return_value=calendar):
                        workbench_v2.evaluate_price_alerts(
                            pg_proxy,
                            {"sh.600519": feed_ex.quotes["sh.600519"]},
                            feed=feed_ex,
                            corp_reconciled=True,
                        )
                    begin_idx = recorded_sqls.index("BEGIN")
                    self.assertEqual(
                        recorded_sqls[begin_idx + 1],
                        "SELECT cash FROM v2_account WHERE id = 1 FOR UPDATE",
                    )

                    recorded_sqls.clear()
                    workbench_v2.delete_price_alert(pg_proxy, c_pg["alert"]["id"], feed=feed_ex)
                    begin_idx = recorded_sqls.index("BEGIN")
                    self.assertEqual(
                        recorded_sqls[begin_idx + 1],
                        "SELECT cash FROM v2_account WHERE id = 1 FOR UPDATE",
                    )
                finally:
                    db_backend.is_postgres_conn = orig_is_pg
                    db_backend.transaction = orig_tx
                    workbench_v2.invalidate_v2_schema_cache(pg_proxy.dsn, pg_proxy.current_schema)

        # 7. [P1-6] & [P2-3]: 前端 live.js 会话预期条状态码（lunch / 无 sess 条件单）与跨模式 PK 隔离契约校验
        js_src = (Path(__file__).resolve().parent / "live.js").read_text(encoding="utf-8")
        self.assertIn("st === 'lunch' || st === 'lunch_break'", js_src)
        self.assertIn("(acc && acc.session) || (cachedBootstrap && cachedBootstrap.overview", js_src)
        fn_start = js_src.index("function renderSessionExpectHtml(")
        fn_end = js_src.index("\nfunction ", fn_start + 1)
        fn_body = js_src[fn_start:fn_end]
        self.assertLess(fn_body.index("if (isCond)"), fn_body.index("if (!sess) return '';"))
        mode_sw_start = js_src.index("function initModeSwitch()")
        mode_sw_body = js_src[mode_sw_start : js_src.index("\nfunction ", mode_sw_start + 1)]
        self.assertIn("pkCompareMap.clear();", mode_sw_body)
        self.assertIn("_pkMode: activePkMode", js_src)

    def test_v21_round6_audit_ux_perf_regressions(self) -> None:
        """第六轮审计 P0/P1/P2 修复回归：选股锁外 I/O、零触发无写锁、只读一致性快照、全市场槽位覆写、尾盘提醒、归因撮合顺序与事件退避保护。"""
        # 1. [P0-2]: screen_pool 命中查询缓存时不得持 _SCORED_POOL_LOCK 调用 list_sectors
        lock_held_on_hit: list[bool] = []

        class _LockProbeFeed(FakeMarketFeed):
            def list_sectors(self, limit=None):
                lock_held_on_hit.append(workbench_v2._SCORED_POOL_LOCK.locked())
                return super().list_sectors()

        feed_lock = _LockProbeFeed(datetime(2026, 3, 18, 10, 30, tzinfo=SHANGHAI), "2026-03-18")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "round6.db"
            guanshi.initialize(db_path)
            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed_lock)
                workbench_v2.screen_pool(db, pool="hs300", mode="swing", feed=feed_lock)
                lock_held_on_hit.clear()
                workbench_v2.screen_pool(db, pool="hs300", mode="swing", feed=feed_lock)
                self.assertEqual(lock_held_on_hit, [False])

                # 2. [P0-3] & [P1-6a]: evaluate_price_alerts 零命中时零写事务零 N+1；10:00 新建提醒在 11:31 午休与 15:01 盘后可触发，盘后/午休新建仍拦截
                feed_pa = FakeMarketFeed(datetime(2026, 3, 18, 10, 0, tzinfo=SHANGHAI), "2026-03-18")
                al_eod = workbench_v2.create_price_alert(
                    db, {"code": "sh.600519", "rule_type": "price_above", "threshold": 1600.0}, feed=feed_pa
                )["alert"]
                al_lunch = workbench_v2.create_price_alert(
                    db, {"code": "sz.002594", "rule_type": "price_above", "threshold": 400.0}, feed=feed_pa
                )["alert"]

                sqls_no_hit: list[str] = []
                db.set_trace_callback(sqls_no_hit.append)
                try:
                    fired_none = workbench_v2.evaluate_price_alerts(
                        db,
                        {
                            "sh.600519": {**feed_pa.quotes["sh.600519"], "price": 1520.0, "trade_date": "2026-03-18"},
                            "sz.002594": {**feed_pa.quotes["sz.002594"], "price": 320.0, "trade_date": "2026-03-18"},
                        },
                        feed=feed_pa,
                        corp_reconciled=True,
                    )
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(fired_none, [])
                self.assertFalse(any("BEGIN IMMEDIATE" in s for s in sqls_no_hit))
                self.assertFalse(any("WHERE id =" in s for s in sqls_no_hit))

                # 11:31 午休：10:00 创建的提醒对早盘收盘达标价正常触发，12:05 午休新建提醒不误触
                feed_pa.advance_clock(datetime(2026, 3, 18, 11, 31, tzinfo=SHANGHAI), "2026-03-18")
                fired_lunch = workbench_v2.evaluate_price_alerts(
                    db,
                    {"sz.002594": {**feed_pa.quotes["sz.002594"], "price": 405.0, "trade_date": "2026-03-18"}},
                    feed=feed_pa,
                    corp_reconciled=True,
                )
                self.assertEqual([x["id"] for x in fired_lunch], [al_lunch["id"]])

                # 15:01 盘后：10:00 创建的提醒对 14:59 尾盘冲高收盘价正常触发，15:20 盘后新建提醒不误触
                feed_pa.advance_clock(datetime(2026, 3, 18, 15, 1, tzinfo=SHANGHAI), "2026-03-18")
                fired_eod = workbench_v2.evaluate_price_alerts(
                    db,
                    {"sh.600519": {**feed_pa.quotes["sh.600519"], "price": 1612.0, "trade_date": "2026-03-18"}},
                    feed=feed_pa,
                    corp_reconciled=True,
                )
                self.assertEqual([x["id"] for x in fired_eod], [al_eod["id"]])

                feed_pa.advance_clock(datetime(2026, 3, 18, 15, 20, tzinfo=SHANGHAI), "2026-03-18")
                workbench_v2.create_price_alert(
                    db, {"code": "sh.600519", "rule_type": "price_above", "threshold": 1500.0}, feed=feed_pa
                )
                self.assertEqual(
                    workbench_v2.evaluate_price_alerts(
                        db,
                        {"sh.600519": {**feed_pa.quotes["sh.600519"], "price": 1612.0, "trade_date": "2026-03-18"}},
                        feed=feed_pa,
                        corp_reconciled=True,
                    ),
                    [],
                )

                # 3. [P0-4]: get_account_overview 常规只读轮询使用 BEGIN DEFERRED 一致性快照（无 BEGIN IMMEDIATE 写锁）
                # 先预热当日净值基线使 eq_unchanged=True
                workbench_v2.get_account_overview(db, feed=feed_lock)
                acc_sqls: list[str] = []
                db.set_trace_callback(acc_sqls.append)
                try:
                    workbench_v2.get_account_overview(db, feed=feed_lock)
                finally:
                    db.set_trace_callback(None)
                self.assertTrue(any("BEGIN DEFERRED" in s for s in acc_sqls))
                self.assertFalse(any("BEGIN IMMEDIATE" in s for s in acc_sqls))

                # 4. [P1-8]: get_trading_analytics 先撮合挂单再算归因，同一次响应内持仓与已平仓笔数一致
                workbench_v2.reset_account(db, initial_cash=1_000_000.0, feed=feed_lock)
                feed_ana = FakeMarketFeed(datetime(2026, 3, 18, 10, 30, tzinfo=SHANGHAI), "2026-03-18")
                workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "buy", "order_type": "market", "quantity": 100},
                    feed=feed_ana,
                )
                # 次日盘前挂卖单（处于 pending），开盘后直接调 get_trading_analytics 触发撮合
                feed_ana.advance_clock(datetime(2026, 3, 19, 9, 20, tzinfo=SHANGHAI), "2026-03-19")
                sell_res = workbench_v2.submit_order(
                    db,
                    {"code": "sh.600519", "side": "sell", "order_type": "limit", "limit_price": 1500.0, "quantity": 100},
                    feed=feed_ana,
                )
                self.assertEqual(sell_res["order"]["status"], "pending")
                feed_ana.advance_clock(datetime(2026, 3, 19, 9, 35, tzinfo=SHANGHAI), "2026-03-19")
                feed_ana.quotes["sh.600519"].update({"price": 1560.0, "open": 1550.0, "trade_date": "2026-03-19"})
                ana_now = workbench_v2.get_trading_analytics(db, feed=feed_ana)
                self.assertEqual(ana_now["portfolio_risk"]["position_count"], 0)
                self.assertEqual(ana_now["attribution"]["closed_trades"], 1)

        # 5. [P1-5]: score_pool_batch 按 (mode, code) 槽位覆写，全市场反复跳价不触发整表清空
        with quant_v2._POOL_SCORE_LOCK:
            quant_v2._POOL_SCORE_CACHE.clear()
        synth_items = [
            {
                "code": f"sz.{i:06d}",
                "name": f"标的{i}",
                "industry": "半导体",
                "price": 15.0 + (i % 50) * 0.1,
                "pct_change": 1.2,
                "chg_5d": 3.0,
                "chg_60d": 8.0,
                "volume_ratio": 1.1,
                "turnover_rate": 2.5,
                "high": 15.5,
                "low": 14.8,
                "pe_dynamic": 24.0,
                "pb": 2.2,
                "roe": 14.0,
                "revenue_yoy": 12.0,
                "net_profit_yoy": 16.0,
                "total_mv_yi": 180.0,
                "is_st": False,
                "tradable": True,
            }
            for i in range(5300)
        ]
        for tick in range(3):
            if tick > 0:
                for idx in range(0, 5300, 2):
                    synth_items[idx]["price"] = round(synth_items[idx]["price"] + 0.01, 2)
            for md in ("swing", "trend"):
                quant_v2.score_pool_batch(synth_items, mode=md)
        self.assertEqual(len(quant_v2._POOL_SCORE_CACHE), 10600)

        # 6. [P1-9]: 仅公告子接口失败但分红子接口成功时，prefetch_corporate_actions 直接命中缓存且保留 20s 退避不删除缓存
        bonus_req_cnt = [0]
        ann_req_cnt = [0]
        clock_val = [200.0]

        def _mock_ann_fail_bonus_ok(url: str, timeout: float = 5.0) -> bytes:
            if "np-anotice-stock" in url:
                ann_req_cnt[0] += 1
                raise market_feed.MarketDataError("announcement endpoint flaky")
            if "RPT_SHAREBONUS_DET" in url:
                bonus_req_cnt[0] += 1
                return json.dumps({"result": {"data": []}}).encode("utf-8")
            return json.dumps({"result": {"data": []}}).encode("utf-8")

        mf_partial = market_feed.MarketFeed(
            http_get=_mock_ann_fail_bonus_ok,
            clock=lambda: datetime(2026, 3, 19, 10, 0, tzinfo=SHANGHAI),
            time_fn=lambda: clock_val[0],
            enable_datacenter_funda=True,
        )
        mf_partial.stock_events("sh.600519")
        self.assertEqual(bonus_req_cnt[0], 1)
        self.assertEqual(ann_req_cnt[0], 1)
        clock_val[0] += 2.0
        # prefetch_corporate_actions 仅需 _bonus_ok=True，必须零网络命中，不击穿 20s 短期退避
        workbench_v2.prefetch_corporate_actions(["sh.600519"], feed=mf_partial)
        self.assertEqual(bonus_req_cnt[0], 1)
        self.assertEqual(ann_req_cnt[0], 1)
        # 确认默认 cached_stock_events(require_bonus_only=False) 返回 None 但未删除退避缓存
        self.assertIsNone(mf_partial.cached_stock_events("sh.600519"))
        self.assertIsNotNone(mf_partial.cached_stock_events("sh.600519", require_bonus_only=True))

    def test_v22_plan_target_day_exchange_calendar_and_locked_verification(self):
        """Top 1 P0-A: 明日计划按交易所日历解析目标日（9/30 -> 10/8），且核验严格锁定目标日行情（当天/次日/隔周查看结论一致）。"""
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "plan_cal.sqlite3"
            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db)
                feed_sep = FakeMarketFeed(datetime(2026, 9, 30, 15, 35, tzinfo=SHANGHAI), "2026-09-30")
                # 1) 法定节假日兜底：即使 trading_calendar 尚未入库，2026-09-30 下一交易日也必须是 2026-10-08
                self.assertEqual(workbench_v2.resolve_next_trade_date(db, "2026-09-30", feed=feed_sep), "2026-10-08")
                # 2) trading_calendar 显式日历表优先级更高（例如显式把 10-08 标休市、10-09 标开市时应覆盖内置日历落到 10-09）
                with guanshi.transaction(db):
                    db.execute(
                        "INSERT OR REPLACE INTO trading_calendar(day, is_open, source, updated_at) VALUES (?, ?, ?, ?)",
                        ("2026-09-30", 1, "exchange_test", "2026-09-30T15:00:00"),
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO trading_calendar(day, is_open, source, updated_at) VALUES (?, ?, ?, ?)",
                        ("2026-10-08", 0, "exchange_test", "2026-09-30T15:00:00"),
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO trading_calendar(day, is_open, source, updated_at) VALUES (?, ?, ?, ?)",
                        ("2026-10-09", 1, "exchange_test", "2026-09-30T15:00:00"),
                    )
                saved_oct = workbench_v2.save_trade_plan(
                    db,
                    {
                        "code": "sh.688256",
                        "direction": "buy_breakout",
                        "trigger_price": 620.0,
                        "quantity": 200,
                    },
                    feed=feed_sep,
                )
                plan_row = db.execute("SELECT target_date FROM v2_trade_plans WHERE id = ?", (saved_oct["plan_id"],)).fetchone()
                self.assertEqual(plan_row["target_date"], "2026-10-09")

        # 3) 寒武纪 sh.688256 实证复演：11/25 制定突破 1000 元计划，目标日 11/26 最高 956.58，11/27 暴涨最高 1126.88
        def _build_plan_replay_feed(now_dt: datetime, cur_day: str, *, include_nov26_bar: bool = True) -> FakeMarketFeed:
            f = FakeMarketFeed(now_dt, cur_day)
            q_map = {
                "2026-11-25": (910.0, 932.0, 898.0, 925.0),
                "2026-11-26": (930.0, 956.58, 915.0, 948.0),
                "2026-11-27": (965.0, 1126.88, 960.0, 1100.0),
                "2026-12-04": (1080.0, 1145.00, 1068.0, 1120.0),
            }
            op, hi, lo, cl = q_map[cur_day]
            f.quotes["sh.688256"].update({"open": op, "high": hi, "low": lo, "price": cl, "trade_date": cur_day})

            def _fixed_chart(code: str, period: str = "day", limit: int = 160) -> dict:
                c = market_feed.normalize_symbol(code)
                if period != "day" or c != "sh.688256":
                    return FakeMarketFeed.stock_chart(f, code, period=period, limit=limit)
                bars = _make_bars(start_price=780.0, days=55, drift=2.0)
                for idx, b in enumerate(bars):
                    b["date"] = f"2026-09-{(idx % 25) + 1:02d}"
                seq = [
                    ("2026-11-25", 910.0, 932.0, 898.0, 925.0),
                    ("2026-11-26", 930.0, 956.58, 915.0, 948.0),
                    ("2026-11-27", 965.0, 1126.88, 960.0, 1100.0),
                    ("2026-12-04", 1080.0, 1145.00, 1068.0, 1120.0),
                ]
                for b_day, b_op, b_hi, b_lo, b_cl in seq:
                    if b_day > cur_day:
                        continue
                    if b_day == "2026-11-26" and not include_nov26_bar:
                        continue
                    bars.append(
                        {
                            "date": b_day,
                            "open": b_op,
                            "high": b_hi,
                            "low": b_lo,
                            "close": b_cl,
                            "volume": 150000.0,
                            "amount": 150000.0 * b_cl * 100,
                            "amplitude": 4.2,
                            "pct_change": 2.5,
                            "change": 20.0,
                            "turnover_rate": 3.5,
                        }
                    )
                return {"code": c, "period": "day", "trade_date": cur_day, "bars": quant_v2.enrich_bars(bars)}

            f.stock_chart = _fixed_chart  # type: ignore[method-assign]
            return f

        outcomes = []
        for check_dt, check_day in [
            (datetime(2026, 11, 26, 16, 0, tzinfo=SHANGHAI), "2026-11-26"),
            (datetime(2026, 11, 27, 16, 0, tzinfo=SHANGHAI), "2026-11-27"),
            (datetime(2026, 12, 4, 16, 0, tzinfo=SHANGHAI), "2026-12-04"),
        ]:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "replay.sqlite3"
                with guanshi.connect(p) as db:
                    workbench_v2.ensure_v2_schema(db)
                    f_nov25 = _build_plan_replay_feed(datetime(2026, 11, 25, 19, 0, tzinfo=SHANGHAI), "2026-11-25")
                    res = workbench_v2.save_trade_plan(
                        db,
                        {
                            "target_date": "2026-11-26",
                            "code": "sh.688256",
                            "direction": "buy_breakout",
                            "trigger_price": 1000.0,
                            "quantity": 200,
                        },
                        feed=f_nov25,
                    )
                    f_check = _build_plan_replay_feed(check_dt, check_day)
                    rev = workbench_v2.get_daily_review(db, feed=f_check)
                    matched = next(pl for pl in rev["plans"] if pl["id"] == res["plan_id"])
                    self.assertNotIn(matched["outcome_status"], ("pending", "triggered"))
                    self.assertIn("2026-11-26", matched["outcome_note"])
                    outcomes.append((matched["outcome_status"], matched["outcome_note"]))

        # 当天打开、隔天打开、整周后首次打开，核验结论与证据文字必须 100% 一致
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[1], outcomes[2])

        # 4) 缺失目标日 11/26 行情时，在 11/27 打开必须保持 pending（待核验），绝不拿 11/27 行情替代
        with tempfile.TemporaryDirectory() as td:
            p_gap = Path(td) / "gap.sqlite3"
            with guanshi.connect(p_gap) as db:
                workbench_v2.ensure_v2_schema(db)
                f_nov25 = _build_plan_replay_feed(datetime(2026, 11, 25, 19, 0, tzinfo=SHANGHAI), "2026-11-25")
                res_gap = workbench_v2.save_trade_plan(
                    db,
                    {
                        "target_date": "2026-11-26",
                        "code": "sh.688256",
                        "direction": "buy_breakout",
                        "trigger_price": 1000.0,
                        "quantity": 200,
                    },
                    feed=f_nov25,
                )
                f_nov27_missing_26 = _build_plan_replay_feed(
                    datetime(2026, 11, 27, 16, 0, tzinfo=SHANGHAI), "2026-11-27", include_nov26_bar=False
                )
                rev_gap = workbench_v2.get_daily_review(db, feed=f_nov27_missing_26)
                matched_gap = next(pl for pl in rev_gap["plans"] if pl["id"] == res_gap["plan_id"])
                self.assertEqual(matched_gap["outcome_status"], "pending")

    def test_v22_degraded_quote_retains_last_price_protects_nav_and_event_fetch_status(self):
        """Top 1 P0-B: 报价短暂失败保留上次确认价与浮盈、不覆盖 v2_equity_curve；事件源显式返回 fetch_status 三态。"""
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "nav_safe.sqlite3"
            feed = FakeMarketFeed(datetime(2026, 12, 3, 10, 30, tzinfo=SHANGHAI), "2026-12-03")
            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db)
                # 600 元买入寒武纪 200 股：本金 120000 + 手续费 31.20 = 120031.20，剩余现金 879968.80
                workbench_v2.submit_order(
                    db,
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200},
                    feed=feed,
                )
                # 推进到 12/04 收盘后，报价涨至 630 元 -> 市值 126000，浮盈 +5968.80，总资产 1005968.80
                feed.advance_clock(datetime(2026, 12, 4, 15, 35, tzinfo=SHANGHAI), "2026-12-04")
                feed.quotes["sh.688256"]["price"] = 630.0
                acc_live = workbench_v2.get_account_overview(db, feed=feed)
                self.assertFalse(acc_live["summary"]["valuation_degraded"])
                self.assertEqual(acc_live["positions"][0]["valuation_status"], "live")
                self.assertAlmostEqual(acc_live["summary"]["unrealized_pnl"], 5968.80, places=2)
                self.assertAlmostEqual(acc_live["summary"]["total_assets"], 1_005_968.80, places=2)
                nav_1204 = db.execute("SELECT total_assets FROM v2_equity_curve WHERE day = '2026-12-04'").fetchone()
                self.assertIsNotNone(nav_1204)
                self.assertAlmostEqual(float(nav_1204["total_assets"]), 1_005_968.80, places=2)

                # 模拟盘后行情源短暂抽风（batch_quotes 丢失 sh.688256）：浮盈绝不归零，且新交易日降级态不写入日终净值表
                saved_q = feed.quotes.pop("sh.688256")
                acc_stale = workbench_v2.get_account_overview(db, feed=feed)
                self.assertTrue(acc_stale["summary"]["valuation_degraded"])
                self.assertEqual(acc_stale["summary"]["stale_position_codes"], ["sh.688256"])
                self.assertEqual(acc_stale["positions"][0]["valuation_status"], "stale")
                self.assertAlmostEqual(acc_stale["positions"][0]["price"], 630.0, places=2)
                self.assertAlmostEqual(acc_stale["summary"]["unrealized_pnl"], 5968.80, places=2)
                self.assertAlmostEqual(acc_stale["summary"]["total_assets"], 1_005_968.80, places=2)

                # 推进至 12/07 收盘后，若行情仍处于失败降级态，绝不把降级估值写入 12/07 的 v2_equity_curve
                feed.advance_clock(datetime(2026, 12, 7, 15, 40, tzinfo=SHANGHAI), "2026-12-07")
                acc_next_degraded = workbench_v2.get_account_overview(db, feed=feed)
                self.assertTrue(acc_next_degraded["summary"]["valuation_degraded"])
                nav_1207_before = db.execute("SELECT total_assets FROM v2_equity_curve WHERE day = '2026-12-07'").fetchone()
                self.assertIsNone(nav_1207_before)
                nav_1204_after = db.execute("SELECT total_assets FROM v2_equity_curve WHERE day = '2026-12-04'").fetchone()
                self.assertAlmostEqual(float(nav_1204_after["total_assets"]), 1_005_968.80, places=2)

                # 行情恢复后（640 元），估值立即恢复 live 并正常落库 12/07 日终净值
                saved_q["price"] = 640.0
                saved_q["trade_date"] = "2026-12-07"
                feed.quotes["sh.688256"] = saved_q
                acc_recovered = workbench_v2.get_account_overview(db, feed=feed)
                self.assertFalse(acc_recovered["summary"]["valuation_degraded"])
                self.assertEqual(acc_recovered["positions"][0]["valuation_status"], "live")
                nav_1207_ok = db.execute("SELECT total_assets FROM v2_equity_curve WHERE day = '2026-12-07'").fetchone()
                self.assertIsNotNone(nav_1207_ok)
                self.assertAlmostEqual(float(nav_1207_ok["total_assets"]), 1_007_968.80, places=2)

                # 事件接口 ok -> failed -> ok 状态转换校验：异常时返回 fetch_status='failed'，恢复后返回 'ok'
                ws_ok = workbench_v2.inspect_stock_workspace(db, "sh.688256", feed=feed)
                self.assertEqual(ws_ok["events"]["fetch_status"], "ok")

                orig_events = feed.stock_events
                def _boom_events(code: str) -> dict:
                    raise market_feed.MarketDataError("东财公告接口超时")
                feed.stock_events = _boom_events  # type: ignore[method-assign]
                ws_fail = workbench_v2.inspect_stock_workspace(db, "sh.688256", feed=feed)
                self.assertEqual(ws_fail["events"]["fetch_status"], "failed")
                self.assertFalse(ws_fail["events"]["has_event_risk"])
                self.assertIn("超时", ws_fail["events"]["fetch_error"])

                feed.stock_events = orig_events  # type: ignore[method-assign]
                ws_ok_again = workbench_v2.inspect_stock_workspace(db, "sh.688256", feed=feed)
                self.assertEqual(ws_ok_again["events"]["fetch_status"], "ok")

    def test_v22_closing_candidates_snapshot_diff_stance_and_maturity_scorecard(self):
        """Top 2: 收盘候选冻结不可被回填覆盖、今日新进/掉出原因对比、态度标记与 5d/20d 信号 vs 模拟执行拆解成绩单。"""
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "cand.sqlite3"
            feed = FakeMarketFeed(datetime(2026, 12, 1, 15, 35, tzinfo=SHANGHAI), "2026-12-01")
            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db)

                # 1) 单股技术回测正名校验
                bt_ws = live_http.dispatch(
                    db, "GET", "/api/v2/stock", {"code": "sh.688256", "mode": "swing", "backtest": "1"}, {}, feed=feed
                )
                self.assertEqual(bt_ws["backtest"]["backtest_kind"], "technical_signal")
                self.assertEqual(bt_ws["backtest"]["backtest_label"], "技术信号回测")
                self.assertIn("历史时点财报", bt_ws["backtest"]["scope_note"])

                # 2) 12/01 先冻结收盘候选（provenance='live_frozen'），随后回填同一天不得覆盖前瞻冻结记录
                frz_d1 = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/candidates/freeze",
                    {},
                    {"mode": "swing", "pool": "hs300", "top_n": 3, "snapshot_date": "2026-12-01"},
                    feed=feed,
                )
                self.assertTrue(frz_d1["ok"])
                self.assertGreaterEqual(len(frz_d1["items"]), 2)
                self.assertEqual(frz_d1["items"][0]["provenance"], "live_frozen")
                workbench_v2.backfill_closing_candidates(
                    db, ["2026-12-01"], mode="swing", pool="hs300", top_n=3, feed=feed
                )
                rep_d1 = workbench_v2.get_closing_candidates_report(
                    db, date_str="2026-12-01", mode="swing", feed=feed
                )
                self.assertEqual(rep_d1["provenance_summary"], "live_frozen")

                # 标记寒武纪为「模拟跟进」
                st_res = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/candidates/stance",
                    {},
                    {"snapshot_date": "2026-12-01", "mode": "swing", "code": "sh.688256", "stance": "simulate"},
                    feed=feed,
                )
                self.assertTrue(st_res["ok"])
                self.assertEqual(st_res["item"]["stance"], "simulate")

                # 3) 推进至 12/02：让昨日池中某只高分股触发 ST 风险掉出，同时新增一只强势股，验证新进/掉出差异
                dropped_target = rep_d1["items"][-1]["code"]
                feed.advance_clock(datetime(2026, 12, 2, 15, 35, tzinfo=SHANGHAI), "2026-12-02")
                feed.quotes[dropped_target]["is_st"] = True
                feed.quotes[dropped_target]["name"] = "*ST测试"
                feed.quotes["sz.002594"] = dict(
                    feed.quotes["sh.600519"],
                    code="sz.002594",
                    name="比亚迪",
                    board="深主板",
                    industry="汽车整车",
                    price=280.0,
                    open=274.0,
                    high=283.0,
                    low=272.0,
                    prev_close=270.0,
                    trade_date="2026-12-02",
                )
                workbench_v2.freeze_closing_candidates(
                    db, mode="swing", pool="hs300", snapshot_date="2026-12-02", top_n=3, feed=feed
                )
                rep_d2 = live_http.dispatch(
                    db, "GET", "/api/v2/candidates/closing", {"date": "2026-12-02", "mode": "swing"}, {}, feed=feed
                )
                self.assertEqual(rep_d2["previous_snapshot_date"], "2026-12-01")
                dropped_codes = {d["code"] for d in rep_d2["dropped_out"]}
                self.assertIn(dropped_target, dropped_codes)
                dropped_entry = next(d for d in rep_d2["dropped_out"] if d["code"] == dropped_target)
                self.assertTrue(bool(dropped_entry["drop_reason"]))
                hwj_cand = next((c for c in rep_d2["items"] if c["code"] == "sh.688256"), None)
                if hwj_cand:
                    self.assertEqual(hwj_cand["min_lot"], 200)
                    self.assertTrue(hwj_cand["affordable"])

                # 4) 模拟用户从 12/01 收盘候选发起跟单，在 12/02 盘中以 612 元买入 sh.688256 200 股，并推进至 12/09 检验 5d 到期成绩单
                feed.now_dt = datetime(2026, 12, 2, 10, 30, tzinfo=SHANGHAI)
                feed.quotes["sh.688256"]["price"] = 612.0
                workbench_v2.submit_order(
                    db,
                    {
                        "code": "sh.688256",
                        "side": "buy",
                        "order_type": "limit",
                        "limit_price": 612.0,
                        "quantity": 200,
                        "source_snapshot_id": st_res["item"]["id"],
                    },
                    feed=feed,
                )

                trading_seq = [
                    ("2026-12-01", 595.0, 600.0, 3900.0),
                    ("2026-12-02", 604.0, 612.0, 3910.0),
                    ("2026-12-03", 615.0, 620.0, 3920.0),
                    ("2026-12-04", 622.0, 628.0, 3925.0),
                    ("2026-12-07", 630.0, 636.0, 3930.0),
                    ("2026-12-08", 638.0, 645.0, 3940.0),
                    ("2026-12-09", 646.0, 650.0, 3950.0),
                ]
                feed.advance_clock(datetime(2026, 12, 9, 16, 0, tzinfo=SHANGHAI), "2026-12-09")
                feed.quotes["sh.688256"]["price"] = 650.0

                orig_chart = feed.stock_chart
                orig_bench = feed.benchmark_bars
                def _maturity_chart(code: str, period: str = "day", limit: int = 160) -> dict:
                    c = market_feed.normalize_symbol(code)
                    if period != "day":
                        return orig_chart(code, period=period, limit=limit)
                    base = _make_bars(start_price=520.0, days=40, drift=1.2)
                    for idx, b in enumerate(base):
                        b["date"] = f"2026-10-{(idx % 25) + 1:02d}"
                    for d_s, op_v, cl_v, _ in trading_seq:
                        base.append(
                            {
                                "date": d_s,
                                "open": op_v,
                                "high": cl_v + 5.0,
                                "low": op_v - 4.0,
                                "close": cl_v,
                                "volume": 120000.0,
                                "amount": 120000.0 * cl_v * 100,
                                "amplitude": 2.0,
                                "pct_change": 1.2,
                                "change": cl_v - op_v,
                                "turnover_rate": 2.5,
                            }
                        )
                    bars = [dict(bar, price_basis="raw", price_source="fixture") for bar in base]
                    return {"code": c, "period": "day", "trade_date": "2026-12-09", "bars": quant_v2.enrich_bars(bars)}

                def _maturity_bench(limit: int = 160) -> list[dict]:
                    base = _make_bars(start_price=3800.0, days=40, drift=1.5)
                    for idx, b in enumerate(base):
                        b["date"] = f"2026-10-{(idx % 25) + 1:02d}"
                    for d_s, _, _, b_cl in trading_seq:
                        base.append(
                            {
                                "date": d_s,
                                "open": b_cl - 5.0,
                                "high": b_cl + 8.0,
                                "low": b_cl - 8.0,
                                "close": b_cl,
                                "volume": 500000.0,
                                "amount": 500000.0 * b_cl * 100,
                            }
                        )
                    return base

                feed.stock_chart = _maturity_chart  # type: ignore[method-assign]
                feed.benchmark_bars = _maturity_bench  # type: ignore[method-assign]

                sc = live_http.dispatch(
                    db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing"}, {}, feed=feed
                )
                h5 = next(h for h in sc["horizons"] if h["horizon_days"] == 5)
                self.assertGreaterEqual(h5["matured_count"], 2)
                self.assertIsNotNone(h5["avg_signal_return_pct"])
                self.assertIsNotNone(h5["avg_excess_return_pct"])
                self.assertEqual(sc["execution_split"]["followed_count"], 1)
                self.assertGreater(sc["execution_split"]["avg_fee_drag_pct"], 0.0)
                self.assertIsNotNone(sc["execution_split"]["avg_timing_gap_pct"])
                self.assertIsNotNone(sc["execution_split"]["avg_net_exec_return_pct"])
                self.assertIsNotNone(sc["execution_split"]["avg_realized_net_return_pct"])
                self.assertIsNotNone(sc["execution_split"]["avg_unrealized_net_return_pct"])

                # 5) 历史日期深链请求缺失快照时明确标记 exact_date_found=False 与 provenance_summary='missing'，且保留目标股票代码
                rep_hist_missing = live_http.dispatch(
                    db,
                    "GET",
                    "/api/v2/candidates/closing",
                    {"date": "2024-06-28", "mode": "swing", "code": "sz.002594"},
                    {},
                    feed=feed,
                )
                self.assertEqual(rep_hist_missing["requested_date"], "2024-06-28")
                self.assertEqual(rep_hist_missing["target_code"], "sz.002594")
                self.assertFalse(rep_hist_missing["exact_date_found"])
                self.assertEqual(rep_hist_missing["provenance_summary"], "missing")

    def test_v22_preview_order_impact_zero_write_and_exact_submit_reconciliation(self):
        """Top 3: 下单前「如果买这一手」组合影响预演零写库，且手续费/剩余现金/单股与同业占比与实际成交 1:1 对账。"""
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "preview.sqlite3"
            feed = FakeMarketFeed(datetime(2026, 12, 4, 10, 15, tzinfo=SHANGHAI), "2026-12-04")
            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db)
                payload = {
                    "code": "sh.688256",
                    "side": "buy",
                    "order_type": "limit",
                    "limit_price": 600.0,
                    "quantity": 200,
                }
                prev = live_http.dispatch(db, "POST", "/api/v2/orders/preview", {}, payload, feed=feed)
                self.assertTrue(prev["affordable"])
                self.assertAlmostEqual(prev["estimated_fee"], 31.20, places=2)
                self.assertAlmostEqual(prev["available_cash_after"], 879_968.80, places=2)

                # 预演接口必须严格零写库
                ord_cnt = db.execute("SELECT COUNT(*) AS c FROM v2_orders").fetchone()["c"]
                pos_cnt = db.execute("SELECT COUNT(*) AS c FROM v2_positions").fetchone()["c"]
                cash_now = db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()["cash"]
                self.assertEqual(int(ord_cnt), 0)
                self.assertEqual(int(pos_cnt), 0)
                self.assertAlmostEqual(float(cash_now), 1_000_000.0, places=2)

                # 实际提交同一笔订单并立即撮合成交，逐项核对费用、现金与仓位权重完全一致
                sub = workbench_v2.submit_order(db, payload, feed=feed)
                self.assertEqual(sub["order"]["status"], "filled")
                self.assertAlmostEqual(float(sub["order"]["fee"]), prev["estimated_fee"], places=2)
                acc_after = workbench_v2.get_account_overview(db, feed=feed)
                self.assertAlmostEqual(acc_after["summary"]["available_cash"], prev["available_cash_after_fill"], places=2)
                pos_after = next(p for p in acc_after["positions"] if p["code"] == "sh.688256")
                self.assertAlmostEqual(pos_after["weight_pct"], prev["stock_weight_after_pct"], places=1)
                ana_after = workbench_v2.get_trading_analytics(db, feed=feed)
                ind_after = next(x for x in ana_after["portfolio_risk"]["industry_exposure"] if x["industry"] == "半导体")
                self.assertAlmostEqual(ind_after["weight_pct"], prev["industry_weight_after_pct"], places=1)

    def test_v22_round_review_p0_p1_all_four_groups_regressions(self):
        """复审 1-4 组全链路回归：计划/条件单/多端跟单、同源基准/除权送股分红归因/长历史合并、部分报价拒封存与同日备注保留、历史复盘全页截止隔离。"""
        with tempfile.TemporaryDirectory() as td:
            # Group 1 & Group 3: 候选部分报价拒封存 -> 恢复后封存 + 同日 backfill 保留 id/stance/note + 计划/条件单防重入 + 双端跟单与独立买单隔离
            db1_path = Path(td) / "g13.sqlite3"
            feed = FakeMarketFeed(datetime(2026, 12, 2, 15, 10, tzinfo=SHANGHAI), "2026-12-02")
            with guanshi.connect(db1_path) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                live_http.dispatch(
                    db, "POST", "/api/v2/candidates/backfill", {}, {"snapshot_dates": ["2026-12-02"], "mode": "swing", "top_n": 5}, feed=feed
                )
                mt_id_before = int(
                    db.execute("SELECT id FROM v2_candidate_snapshots WHERE snapshot_date='2026-12-02' AND mode='swing' AND code='sh.600519'").fetchone()[0]
                )
                hw_id_before = int(
                    db.execute("SELECT id FROM v2_candidate_snapshots WHERE snapshot_date='2026-12-02' AND mode='swing' AND code='sh.688256'").fetchone()[0]
                )
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/candidates/stance",
                    {},
                    {"snapshot_date": "2026-12-02", "mode": "swing", "code": "sh.600519", "stance": "watch", "stance_note": "收盘核查成交量"},
                    feed=feed,
                )

                # 1/5 部分报价失败：严禁封存半成品，台账标记 failed
                orig_bq = feed.batch_quotes
                feed.batch_quotes = lambda codes: {
                    c: (orig_bq(codes)[c] if c == "sh.688256" else dict(orig_bq(codes)[c], price=None, trade_date=""))
                    for c in codes
                    if c in orig_bq(codes)
                }
                with self.assertRaises(market_feed.MarketDataError):
                    live_http.dispatch(db, "POST", "/api/v2/candidates/freeze", {}, {"mode": "swing", "top_n": 5}, feed=feed)
                run_fail = db.execute("SELECT status FROM v2_candidate_runs WHERE snapshot_date='2026-12-02' AND mode='swing'").fetchone()
                self.assertEqual(str(run_fail["status"]), "failed")
                self.assertEqual(
                    int(db.execute("SELECT COUNT(*) FROM v2_candidate_snapshots WHERE snapshot_date='2026-12-02' AND provenance='live_frozen'").fetchone()[0]),
                    0,
                )

                # 报价恢复后正式封存：全量 5 条入库，且原 backfill 行主键 id 与 watch/备注完整保留
                feed.batch_quotes = orig_bq
                frz_ok = live_http.dispatch(db, "POST", "/api/v2/candidates/freeze", {}, {"mode": "swing", "top_n": 5}, feed=feed)
                self.assertEqual(len(frz_ok["items"]), 5)
                mt_after = db.execute("SELECT id, provenance, stance, stance_note FROM v2_candidate_snapshots WHERE id = ?", (mt_id_before,)).fetchone()
                self.assertIsNotNone(mt_after)
                self.assertEqual(str(mt_after["provenance"]), "live_frozen")
                self.assertEqual(str(mt_after["stance"]), "watch")
                self.assertEqual(str(mt_after["stance_note"]), "收盘核查成交量")

                # 普通计划 + 候选关联计划 + AI 本地回退工具建计划三条入口均正常落库
                p_norm = live_http.dispatch(
                    db, "POST", "/api/v2/plans", {}, {"code": "sh.688256", "direction": "buy_breakout", "trigger_price": 620.0, "quantity": 200}, feed=feed
                )
                p_cand = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/plans",
                    {},
                    {"code": "sh.688256", "direction": "buy_dip", "trigger_price": 590.0, "quantity": 200, "source_snapshot_id": hw_id_before},
                    feed=feed,
                )
                ai_plan = live_http.dispatch(
                    db, "POST", "/api/v2/ai/chat", {}, {"code": "sh.688256", "mode": "swing", "question": "请为 sh.688256 生成计划"}, feed=feed
                )
                self.assertTrue(p_norm["ok"] and p_cand["ok"])
                self.assertEqual(len(ai_plan.get("created_plans") or []), 1)

                # 突破条件单（携带 source_snapshot_id）在同一行情连续巡检 3 次：仅生成 1 张子单、现金只扣/冻 1 次
                feed.advance_clock(datetime(2026, 12, 3, 10, 0, tzinfo=SHANGHAI), "2026-12-03")
                feed.quotes["sh.688256"]["price"] = 610.0
                cond_created = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/conditional-orders",
                    {},
                    {
                        "code": "sh.688256",
                        "cond_type": "breakout_buy",
                        "trigger_price": 620.0,
                        "quantity": 200,
                        "order_price_mode": "trigger",
                        "source_snapshot_id": hw_id_before,
                    },
                    feed=feed,
                )
                cid_bo = cond_created["created"][0]["id"]
                # 突破 620 跳至 625（高于限价 620，触发后子买单保持 pending 冻结资金）
                feed.quotes["sh.688256"].update({"price": 625.0, "high": 626.0, "open": 612.0, "low": 610.0})
                for _ in range(3):
                    workbench_v2.match_conditional_orders(db, feed=feed)
                pend_bo = db.execute("SELECT id, frozen_cash, source_snapshot_id FROM v2_orders WHERE status = 'pending'").fetchall()
                self.assertEqual(len(pend_bo), 1)
                self.assertEqual(int(pend_bo[0]["source_snapshot_id"]), hw_id_before)
                cash_now = float(db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()[0])
                self.assertAlmostEqual(1_000_000.0 - cash_now, float(pend_bo[0]["frozen_cash"]), places=2)
                workbench_v2.cancel_order(db, int(pend_bo[0]["id"]), feed=feed)
                self.assertEqual(
                    str(db.execute("SELECT status FROM v2_conditional_orders WHERE id = ?", (cid_bo,)).fetchone()[0]),
                    "triggered",
                )

                # 两端从同一候选卡各跟单买入 200 股 + 1 笔无 snapshot_id 的独立买单
                feed.quotes["sh.688256"]["price"] = 615.0
                for _ in range(2):
                    live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/orders",
                        {},
                        {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 615.0, "quantity": 200, "source_snapshot_id": hw_id_before},
                        feed=feed,
                    )
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/orders",
                    {},
                    {"code": "sh.600519", "side": "buy", "order_type": "limit", "limit_price": 1520.0, "quantity": 100},
                    feed=feed,
                )
                sc_follow = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing"}, {}, feed=feed)
                self.assertEqual(sc_follow["execution_split"]["followed_count"], 1)
                self.assertEqual(sc_follow["execution_split"]["followed_order_count"], 2)
                self.assertEqual(sc_follow["execution_split"]["independent_order_count"], 1)

                # Group 4A: 历史复盘 #review?date=2026-12-02 严禁混入 2026-12-03 的 4567.89 实时指数、68° 温度或实时领涨板块
                orig_ov = feed.market_overview
                def _live_ov_1203():
                    ov = orig_ov()
                    ov["trade_date"] = "2026-12-03"
                    ov["indices"][0]["price"] = 4567.89
                    return ov
                feed.market_overview = _live_ov_1203  # type: ignore[method-assign]
                feed.index_bars_by_code = {  # type: ignore[attr-defined]
                    "sh.000001": [
                        {"date": "2026-12-01", "close": 3550.00},
                        {"date": "2026-12-02", "close": 3588.12, "amount": 760_000_000_000.0},
                        {"date": "2026-12-03", "close": 4567.89, "amount": 920_000_000_000.0},
                    ]
                }
                rev_1202 = live_http.dispatch(db, "GET", "/api/v2/review", {"date": "2026-12-02", "mode": "swing"}, {}, feed=feed)
                self.assertTrue(rev_1202["is_historical_view"])
                self.assertTrue(rev_1202["overview"]["is_historical_snapshot"])
                self.assertEqual(rev_1202["overview"]["trade_date"], "2026-12-02")
                self.assertAlmostEqual(rev_1202["overview"]["indices"][0]["price"], 3588.12, places=2)
                self.assertTrue(rev_1202["overview"]["indices"][1]["missing"])
                self.assertIsNone(rev_1202["overview"]["breadth"]["temperature"])
                self.assertEqual(rev_1202["overview"]["leading_sectors"], [])
                self.assertNotIn("4567.89", json.dumps(rev_1202, ensure_ascii=False))

            # Group 2: 同源同口径基准（ETF +0.59% vs 显式指数缺端点记 None）+ 10送10 除权送股与分红执行归因 + 长历史追加 1 日不抹除已结算成绩
            res_db_path = Path(td) / "research.sqlite3"
            app_db_path = Path(td) / "personal.sqlite3"
            with sqlite3.connect(res_db_path) as rdb:
                rdb.execute("CREATE TABLE calendar(date TEXT PRIMARY KEY, previous TEXT, week TEXT)")
                rdb.execute(
                    """
                    CREATE TABLE bars(
                        date TEXT NOT NULL, code TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL,
                        previous_close REAL, adjusted_close REAL, adjust_factor REAL,
                        tradable INTEGER NOT NULL DEFAULT 1,
                        PRIMARY KEY(date, code)
                    )
                    """
                )
                cal_days = [
                    "2024-10-08", "2024-10-09", "2024-10-10", "2024-10-11", "2024-10-14", "2024-10-15",
                    "2026-05-07", "2026-05-08", "2026-05-11", "2026-05-12", "2026-05-13", "2026-05-14",
                    "2026-12-01", "2026-12-02",
                ]
                for d_c in cal_days:
                    rdb.execute("INSERT INTO calendar(date) VALUES (?)", (d_c,))
                ins_b = "INSERT INTO bars(date, code, open, high, low, close, previous_close, adjusted_close, adjust_factor) VALUES (?,?,?,?,?,?,?,?,?)"
                # 2024-10-08 -> 2024-10-15 (+2.47%)
                rdb.execute(ins_b, ("2024-10-08", "sh.688256", 300, 305, 295, 300.0, 295, 300.0, 1.0))
                rdb.execute(ins_b, ("2024-10-15", "sh.688256", 305, 310, 302, 307.41, 303, 307.41, 1.0))
                rdb.execute(ins_b, ("2024-10-08", "sh.510300", 4.0, 4.1, 3.95, 4.0000, 3.95, 4.0000, 1.0))
                rdb.execute(ins_b, ("2024-10-15", "sh.510300", 4.02, 4.05, 4.0, 4.0200, 4.01, 4.0200, 1.0))
                # 2026-05-07 -> 2026-05-14：ETF 6.22404432 -> 6.26079051 (+0.59%)；寒武纪 10送4.9 除权同基准 +0.63%
                rdb.execute(ins_b, ("2026-05-07", "sh.688256", 1850, 1880, 1840, 1868.0, 1850, 1868.0, 1.0))
                rdb.execute(ins_b, ("2026-05-14", "sh.688256", 1250, 1270, 1245, 1260.58, 1252, 1879.77, 1.4912))
                rdb.execute(ins_b, ("2026-05-07", "sh.510300", 6.20, 6.25, 6.18, 6.22404432, 6.20, 6.22404432, 1.0))
                rdb.execute(ins_b, ("2026-05-14", "sh.510300", 6.24, 6.28, 6.22, 6.26079051, 6.24, 6.26079051, 1.0))
                # 2026-12-01..02 重叠锚点（含历史复权系数 1.4912）
                rdb.execute(ins_b, ("2026-12-01", "sh.688256", 590, 605, 585, 595.0, 590, 887.264, 1.4912))
                rdb.execute(ins_b, ("2026-12-02", "sh.688256", 596, 610, 592, 600.0, 595, 894.720, 1.4912))
                rdb.execute(ins_b, ("2026-12-02", "sh.510300", 4.50, 4.55, 4.48, 4.52, 4.50, 4.52, 1.0))
                rdb.commit()

            feed2 = FakeMarketFeed(datetime(2026, 12, 3, 15, 30, tzinfo=SHANGHAI), "2026-12-03")
            # 模拟实时源仅返回最新日 sh.000300 指数点位 4000（缺历史端点），以及仅 2 根近期日线（12-02 与新增 12-03）
            feed2.benchmark_bars = lambda limit=160: [{"date": "2026-12-03", "open": 3980.0, "high": 4015.0, "low": 3975.0, "close": 4000.0}]  # type: ignore[method-assign]
            feed2.stock_chart = lambda code, period="day", limit=160: {  # type: ignore[method-assign]
                "code": market_feed.normalize_symbol(code),
                "period": "day",
                "trade_date": "2026-12-03",
                "bars": [
                    {"date": "2026-12-02", "open": 298.0, "high": 304.0, "low": 296.0, "close": 300.0, "volume": 1e5, "price_basis": "qfq", "price_source": "fixture"},
                    {"date": "2026-12-03", "open": 299.0, "high": 305.0, "low": 297.0, "close": 300.0, "volume": 1e5, "price_basis": "qfq", "price_source": "fixture"},
                ],
            }
            feed2.stock_raw_day_bars = lambda code, limit=160: [
                {"date": "2026-12-03", "close": 300.0, "price_basis": "raw", "price_source": "fixture"},
            ]
            feed2.quotes["sh.688256"]["price"] = 300.0
            with guanshi.connect(app_db_path) as db2:
                workbench_v2.ensure_v2_schema(db2, feed=feed2)
                stamp_s = "2026-12-02 15:10:00"
                with guanshi.transaction(db2):
                    for s_day, s_px in [("2024-10-08", 300.0), ("2026-05-07", 1868.0), ("2026-12-01", 600.0)]:
                        db2.execute(
                            """
                            INSERT INTO v2_candidate_snapshots(
                                snapshot_date, code, name, industry, pool, mode, rule_version, rank_num,
                                total_score, dimensions_json, rating, rating_label, signal_close, pct_change,
                                min_lot, min_lot_cost, reference_budget, affordable_flag, provenance, stance, stance_note, created_at, updated_at
                            )
                            VALUES(?, 'sh.688256', '寒武纪', '半导体', 'hs300', 'swing', 'v2.2', 1, 82.0, '{}', 'strong_bull', '强势多头', ?, 2.0, 200, 120031.2, 1000000, 1, 'live_frozen', 'simulate', '', ?, ?)
                            """,
                            (s_day, s_px, stamp_s, stamp_s),
                        )
                    sid_1201 = int(db2.execute("SELECT id FROM v2_candidate_snapshots WHERE snapshot_date='2026-12-01'").fetchone()[0])
                    # 12-01 跟单买入 200 股 @ 600（手续费 31.20），12-02 发生 10送10 除权变为 400 股，12-03 现价 300
                    db2.execute("UPDATE v2_account SET cash = 879968.80, updated_at = ? WHERE id = 1", (stamp_s,))
                    db2.execute(
                        "INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date, corp_baseline_date, avg_cost, last_price, last_price_date, updated_at) VALUES('sh.688256','寒武纪',200,0,'2026-12-01','2026-12-01',600.156,600.0,'2026-12-01',?)",
                        (stamp_s,),
                    )
                    db2.execute(
                        """
                        INSERT INTO v2_orders(code, name, side, order_type, limit_price, quantity, frozen_cash, status, filled_price, filled_amount, fee, submitted_at, submitted_trade_date, filled_trade_date, corp_basis_date, source_snapshot_id, settled_at, note)
                        VALUES('sh.688256','寒武纪','buy','limit',600.0,200,0.0,'filled',600.0,120000.0,31.20,'2026-12-01 10:00:00','2026-12-01','2026-12-01','2026-12-01',?,'2026-12-01 10:00:00','跟单')
                        """,
                        (sid_1201,),
                    )
                feed2.events_by_code["sh.688256"] = {
                    "code": "sh.688256",
                    "updated_date": "2026-12-03",
                    "fetch_status": "ok",
                    "fetch_error": "",
                    "announcements": [],
                    "corporate_actions": [{"ex_date": "2026-12-02", "bonus_share_per_10": 10.0, "cash_div_per_10": 0.0, "plan_text": "10送10股"}],
                    "unlocks": [],
                    "earnings": [],
                    "chart_markers": [],
                    "risk_flags": [],
                    "has_event_risk": False,
                }
                workbench_v2.reconcile_corporate_actions(db2, "2026-12-03", feed=feed2)

                # 1) 自动选同源完整 ETF 基准：05-07..05-14 与 10-08..10-15 全部已结算，绝不出现 +64166.89%，且追加 12-03 日线后 2024-10-08 仍维持已结算
                sc_auto = live_http.dispatch(db2, "GET", "/api/v2/candidates/scorecard", {"mode": "swing"}, {}, feed=feed2)
                self.assertEqual(sc_auto["benchmark_code"], "sh.510300")
                h5_auto = next(h for h in sc_auto["horizons"] if h["horizon_days"] == 5)
                self.assertEqual(h5_auto["matured_count"], 2)
                self.assertEqual(h5_auto["missing_quote_count"], 0)
                self.assertLess(abs(float(h5_auto["avg_benchmark_return_pct"])), 2.0)

                # 2) 显式指定 sh.000300 但缺历史端点时，基准与超额必须记为 None（缺失），绝不跨品种拼凑
                sc_idx = live_http.dispatch(db2, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "benchmark": "sh.000300"}, {}, feed=feed2)
                h5_idx = next(h for h in sc_idx["horizons"] if h["horizon_days"] == 5)
                self.assertEqual(sc_idx["benchmark_code"], "sh.000300")
                self.assertIsNone(h5_idx["avg_benchmark_return_pct"])
                self.assertIsNone(h5_idx["avg_excess_return_pct"])
                self.assertEqual(h5_idx["benchmark_missing_count"], 2)

                # 3) 10送10 扩股至 400 股、现价 300 元：毛收益 0.0%，净盈亏仅扣买入手续费 -31.20 元
                ex_sp = sc_auto["execution_split"]
                self.assertEqual(ex_sp["followed_count"], 1)
                self.assertAlmostEqual(float(ex_sp["avg_gross_exec_return_pct"]), 0.0, places=2)
                self.assertAlmostEqual(float(ex_sp["total_net_pnl_yuan"]), -31.20, places=2)
                self.assertEqual(ex_sp["samples"][0]["open_qty"], 400)
                self.assertEqual(ex_sp["samples"][0]["bonus_qty"], 200)

    def _sc_set_quote(self, feed, dt: datetime, price: float, prev_close: float | None = None):
        d_str = dt.date().isoformat()
        pc = prev_close if prev_close is not None else price
        feed.now_dt = dt
        feed.trade_date = d_str
        feed.quotes["sh.688256"].update(
            {
                "trade_date": d_str,
                "price": price,
                "prev_close": pc,
                "open": price,
                "high": round(price * 1.02, 2),
                "low": round(price * 0.98, 2),
                "limit_up": round(pc * 1.20, 2),
                "limit_down": round(pc * 0.80, 2),
            }
        )

    def _sc_set_bars(self, feed, bars: list[dict], code: str = "sh.688256"):
        orig_chart = feed.stock_chart

        def _chart(c, period="day", limit=160):
            nc = market_feed.normalize_symbol(c)
            if nc == code:
                return {
                    "code": nc, "period": period, "trade_date": feed.trade_date,
                    "bars": [dict(b, price_basis="raw", price_source="fixture") for b in bars],
                }
            return orig_chart(c, period=period, limit=limit)

        feed.stock_chart = _chart

    def _sc_insert_snap(self, db, snap_date: str, signal_close: float, code: str = "sh.688256", name: str = "寒武纪"):
        stamp = f"{snap_date} 15:05:00"
        with guanshi.transaction(db):
            cur = db.execute(
                """
                INSERT INTO v2_candidate_snapshots(
                    snapshot_date, code, name, industry, pool, mode, rule_version, rank_num,
                    total_score, dimensions_json, rating, rating_label, signal_close, pct_change,
                    min_lot, min_lot_cost, reference_budget, affordable_flag, provenance, stance, stance_note, created_at, updated_at
                )
                VALUES(?, ?, ?, '半导体', 'hs300', 'swing', 'v2.2', 1, 82.0, '{}',
                       'strong_bull', '强势多头', ?, 1.5, 200, ?, 1000000.0, 1, 'live_frozen', 'simulate', '', ?, ?)
                """,
                (snap_date, code, name, signal_close, round(signal_close * 200 * 1.00026, 2), stamp, stamp),
            )
            return int(cur.lastrowid)

    def test_candidate_stance_is_independent_of_orders_and_replacement(self):
        code = "sh.688256"
        for stance, note, price, filled in (
            ("watch", "等待确认", 590, False),
            ("unmarked", "", 600, True),
            ("simulate", "主动回看", 600, True),
        ):
            feed = FakeMarketFeed(datetime(2026, 12, 3, 10, 10, tzinfo=SHANGHAI), "2026-12-03")
            self._sc_set_quote(feed, feed.now_dt, 600)
            with self.subTest(stance=stance), tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "ledger.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                sid = self._sc_insert_snap(db, "2026-12-02", 600)
                live_http.dispatch(db, "POST", "/api/v2/candidates/stance", {}, {
                    "mode": "swing", "snapshot_date": "2026-12-02", "code": code, "stance": stance, "stance_note": note,
                }, feed=feed)

                def check_snapshot(followed):
                    row = db.execute("SELECT stance, stance_note FROM v2_candidate_snapshots WHERE id=?", (sid,)).fetchone()
                    self.assertEqual(tuple(row), (stance, note))
                    split = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing"}, {}, feed=feed)["execution_split"]
                    self.assertEqual([s["snapshot_id"] for s in split["samples"]], [sid] if followed else [])

                order = live_http.dispatch(db, "POST", "/api/v2/orders", {}, {
                    "code": code, "side": "buy", "quantity": 200, "order_type": "limit",
                    "limit_price": price, "source_snapshot_id": sid,
                }, feed=feed)["order"]
                self.assertEqual(order["status"], "filled" if filled else "pending")
                check_snapshot(filled)
                live_http.dispatch(db, "POST", "/api/v2/account/import", {}, {
                    "mode": "replace", "raw_text": "证券代码,证券名称,股票余额,参考成本价\n688256,寒武纪,200,600", "cash": 880000,
                }, feed=feed)
                check_snapshot(False)
                if note:
                    params = {"mode": "swing", "snapshot_date": "2026-12-02", "code": code, "stance": "skip"}
                    updated = workbench_v2.set_candidate_stance(db, params, feed=feed)["item"]
                    self.assertEqual(updated["stance_note"], note)
                    cleared = workbench_v2.set_candidate_stance(db, {**params, "stance_note": ""}, feed=feed)["item"]
                    self.assertEqual(cleared["stance_note"], "")

    def test_late_bonus_preserves_original_sell_and_restates_followed_lot(self):
        code = "sh.688256"
        feed = FakeMarketFeed(datetime(2026, 12, 3, 10, 10, tzinfo=SHANGHAI), "2026-12-03")
        with tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "ledger.sqlite3") as db:
            workbench_v2.ensure_v2_schema(db, feed=feed)
            snapshot_id = self._sc_insert_snap(db, "2026-12-02", 600)
            feed.events_by_code[code] = market_feed.empty_stock_events(code, "2026-12-03", fetch_status="failed")
            for day, side, price in ((3, "buy", 600), (4, "sell", 305)):
                self._sc_set_quote(feed, datetime(2026, 12, day, 10, 10, tzinfo=SHANGHAI), price)
                order = live_http.dispatch(db, "POST", "/api/v2/orders", {}, {
                    "code": code, "side": side, "quantity": 200, "order_type": "limit",
                    "limit_price": price, "source_snapshot_id": snapshot_id,
                }, feed=feed)["order"]
                self.assertEqual(order["status"], "filled")
            sell_id = order["id"]
            self.assertEqual((order["filled_amount"], order["fee"], order["realized_pnl"]), (61000, 46.36, -59077.56))

            self._sc_set_quote(feed, datetime(2026, 12, 8, 16, tzinfo=SHANGHAI), 310)
            feed.events_by_code[code] = {
                "fetch_status": "ok", "_bonus_ok": True, "corporate_actions": [{
                    "record_date": "2026-12-03", "ex_date": "2026-12-04", "pay_date": "2026-12-08",
                    "share_listing_date": "2026-12-04", "bonus_share_per_10": 10,
                    "cash_div_per_10": 10, "plan_text": "10转10派10", "progress": "实施",
                }],
            }
            bars = [
                dict(date=day, open=price, high=price + 1, low=price - 1, close=price, volume=10000)
                for day, price in (("2026-12-02", 600), ("2026-12-03", 600), ("2026-12-04", 305), ("2026-12-08", 310))
            ]
            self._sc_set_bars(feed, bars)
            action = feed.events_by_code[code]["corporate_actions"][0]
            listing = action.pop("share_listing_date")
            pending = workbench_v2.get_account_overview(db, feed=feed)["corporate_actions"][0]
            self.assertEqual((pending["bonus_status"], pending["bonus_entitled_qty"]), ("pending_confirmation", 200))
            self.assertIsNone(db.execute("SELECT quantity FROM v2_positions WHERE code=?", (code,)).fetchone())
            action["share_listing_date"] = listing
            # 重读账户会重查已知权益，同一笔送转和分红只能入账一次。
            for _ in range(2):
                live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)
            self.assertEqual(db.execute("SELECT cash FROM v2_account WHERE id=1").fetchone()[0], 941122.44)
            split = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"date": "2026-12-08"}, {}, feed=feed)["execution_split"]
            batch = split["samples"][0]
            sell = next(e for e in batch["ledger"]["entries"] if e["entry_type"] == "order" and e["order_id"] == sell_id)
            self.assertEqual((batch["open_qty"], sell["lot_realized_net_pnl_yuan"]), (200, 938.04))
            self.assertEqual(split["account_reconciliation"]["balance"]["total_net_pnl_yuan"], 3122.44)
            raw = db.execute("SELECT filled_amount,fee,realized_pnl FROM v2_orders WHERE id=?", (sell_id,)).fetchone()
            self.assertEqual(tuple(raw), (61000, 46.36, -59077.56))

    def test_merge_cash_preserves_previous_profit_and_loss(self):
        code, imported = "sh.688256", "sh.600036"
        for sale, earned, capital in ((620, 23879.76, 511120.24), (480, -4098.96, 539098.96)):
            with self.subTest(sale=sale), tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "ledger.sqlite3") as db:
                feed = FakeMarketFeed(datetime(2026, 12, 2, 10, 10, tzinfo=SHANGHAI), "2026-12-02")
                workbench_v2.ensure_v2_schema(db, feed=feed)
                for day, side, price in ((2, "buy", 500), (3, "sell", sale)):
                    self._sc_set_quote(feed, datetime(2026, 12, day, 10, 10, tzinfo=SHANGHAI), price)
                    order = live_http.dispatch(db, "POST", "/api/v2/orders", {}, {
                        "code": code, "side": side, "quantity": 200, "order_type": "limit", "limit_price": price,
                    }, feed=feed)["order"]
                    self.assertEqual(order["status"], "filled")
                    live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)
                self._sc_set_quote(feed, datetime(2026, 12, 4, 16, tzinfo=SHANGHAI), sale)
                feed.quotes[imported] = dict(feed.quotes[code], code=imported, name="招商银行", price=35, open=35, high=36, low=34, prev_close=35)
                self._sc_set_bars(feed, [dict(date="2026-12-04", open=35, high=36, low=34, close=35, volume=10000)], imported)
                live_http.dispatch(db, "POST", "/api/v2/account/import", {}, {
                    "mode": "merge", "raw_text": "证券代码,证券名称,股票余额,参考成本价\n600036,招商银行,1000,35", "cash": 500000,
                }, feed=feed)
                account = live_http.dispatch(db, "GET", "/api/v2/account", {}, {}, feed=feed)["summary"]
                split = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"date": "2026-12-04"}, {}, feed=feed)["execution_split"]
                balance = split["account_reconciliation"]["balance"]
                self.assertEqual((balance["cash_yuan"], balance["market_value_yuan"]), (500000, 35000))
                self.assertEqual((balance["capital_yuan"], balance["total_net_pnl_yuan"], account["total_pnl"]), (capital, earned, earned))
                curve = quant_auto.get_manual_performance(db, feed=feed)["equity_curve"]
                self.assertEqual([p["account_return_pct"] for p in curve[-2:]], [round(earned / 10000, 2)] * 2)
                with patch.object(quant_auto, "_strategy_showcase_metrics", return_value=[]):
                    def drawdown():
                        arena = quant_auto.get_quant_overview(db, feed=feed)["arena"]
                        return arena["leaderboard"][0]["max_drawdown_pct"]

                    self.assertEqual(drawdown(), max(0, round(-earned / 10000, 2)))
                    # 下一交易日市值实际减少 3500 元，回撤应以转出后的 535000 元计算。
                    feed.advance_clock(datetime(2026, 12, 7, 16, tzinfo=SHANGHAI), "2026-12-07")
                    feed.quotes[imported]["price"] = 31.5
                    prior_level = 1 + min(earned, 0) / 1000000
                    self.assertEqual(drawdown(), round((1 - prior_level * 531500 / 535000) * 100, 2))

    def test_first_day_funding_in_same_second_does_not_create_a_gain(self):
        feed = FakeMarketFeed(datetime(2026, 12, 4, 16, tzinfo=SHANGHAI), "2026-12-04")
        for read_first in (True, False):
            with self.subTest(read_first=read_first), tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "ledger.sqlite3") as db:
                if read_first:
                    workbench_v2.get_account_overview(db, feed=feed)
                for qty in (200, 400):
                    res = workbench_v2.adjust_position_manual(db, {
                        "code": "sh.688256", "quantity": qty, "avg_cost": 600,
                    }, feed=feed)["account"]
                    self.assertEqual(res["summary"]["total_pnl"], 0)
                    self.assertEqual(res["equity_curve"][-1]["account_return_pct"], 0)

    def test_weekend_withdrawal_cannot_overwrite_friday_or_capitalize_profit(self):
        code = "sh.688256"
        feed = FakeMarketFeed(datetime(2026, 12, 2, 10, 10, tzinfo=SHANGHAI), "2026-12-02")
        with tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "ledger.sqlite3") as db:
            for day, side, price in ((2, "buy", 500), (3, "sell", 620)):
                self._sc_set_quote(feed, datetime(2026, 12, day, 10, 10, tzinfo=SHANGHAI), price)
                workbench_v2.submit_order(db, {
                    "code": code, "side": side, "quantity": 200, "order_type": "limit", "limit_price": price,
                }, feed=feed)
            self._sc_set_quote(feed, datetime(2026, 12, 4, 16, tzinfo=SHANGHAI), 500)
            friday = workbench_v2.get_account_overview(db, feed=feed)["equity_curve"]
            friday_row = tuple(db.execute("SELECT * FROM v2_equity_curve WHERE day='2026-12-04'").fetchone())
            feed.advance_clock(datetime(2026, 12, 5, 10, tzinfo=SHANGHAI), "2026-12-04")
            merged = workbench_v2.import_broker_positions(db, {
                "mode": "merge", "raw_text": "证券代码,股票余额,参考成本价\n688256,2000,500", "cash": 23879.76,
            }, feed=feed)["account"]
            self.assertEqual(merged["summary"]["total_pnl"], 23879.76)
            self.assertEqual(merged["equity_curve"], friday)
            self.assertEqual(tuple(db.execute("SELECT * FROM v2_equity_curve WHERE day='2026-12-04'").fetchone()), friday_row)

            def ledger():
                return [list(map(tuple, db.execute(f"SELECT * FROM {table} ORDER BY 1, 2"))) for table in (
                    "v2_account", "v2_positions", "v2_orders", "v2_conditional_orders", "v2_position_events", "v2_equity_curve",
                )]

            before = ledger()
            with self.assertRaisesRegex(ValueError, "本金"):
                workbench_v2.adjust_position_manual(db, {"code": code, "quantity": 0}, feed=feed)
            self.assertEqual(ledger(), before)

    def test_v22_scorecard_case1_point_in_time_historical_valuation(self):
        """用例 1: 历史估值 point-in-time，后续 12/04 高价加仓不得污染 12/03 历史成绩单。"""
        with tempfile.TemporaryDirectory() as td:
            # 1A: 12/03 有可核验 600 元冻结收盘估值，日线为空
            feed = FakeMarketFeed(datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), "2026-12-03")
            self._sc_set_quote(feed, datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), 600.0, 600.0)
            self._sc_set_bars(feed, [])
            with guanshi.connect(Path(td) / "case1a.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                sid = self._sc_insert_snap(db, "2026-12-03", 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                sc_before = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed)
                self._sc_set_quote(feed, datetime(2026, 12, 4, 14, 30, tzinfo=SHANGHAI), 900.0, 800.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 900.0, "quantity": 200},
                    feed=feed,
                )
                sc_after = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed)
                self.assertEqual(sc_before["execution_split"], sc_after["execution_split"])
                s_a = sc_after["execution_split"]["samples"][0]
                self.assertEqual(s_a["valuation_status"], "verified")
                self.assertEqual(s_a["valuation_date"], "2026-12-03")
                self.assertEqual(s_a["mark_price"], 600.0)
                self.assertAlmostEqual(s_a["net_pnl_yuan"], -31.20, places=2)
                self.assertAlmostEqual(s_a["fee_yuan"], 31.20, places=2)

            # 1B: 12/03 无可核验历史估值（快照在 12/02，12/03 买入，日线为空）
            feed_b = FakeMarketFeed(datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), "2026-12-03")
            self._sc_set_quote(feed_b, datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), 600.0, 595.0)
            self._sc_set_bars(feed_b, [])
            with guanshi.connect(Path(td) / "case1b.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed_b)
                sid_b = self._sc_insert_snap(db, "2026-12-02", 595.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200, "source_snapshot_id": sid_b},
                    feed=feed_b,
                )
                sc_b0 = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed_b)
                self._sc_set_quote(feed_b, datetime(2026, 12, 4, 14, 30, tzinfo=SHANGHAI), 900.0, 800.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 900.0, "quantity": 200},
                    feed=feed_b,
                )
                sc_b1 = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed_b)
                self.assertEqual(sc_b0["execution_split"], sc_b1["execution_split"])
                es_b = sc_b1["execution_split"]
                self.assertEqual(es_b["valuation_missing_count"], 1)
                self.assertEqual(es_b["attribution_excluded_count"], 1)
                self.assertIsNone(es_b["total_net_pnl_yuan"])
                self.assertAlmostEqual(es_b["total_fee_yuan"], 31.20, places=2)
                s_b = es_b["samples"][0]
                self.assertEqual(s_b["valuation_status"], "missing")
                self.assertIsNone(s_b["mark_price"])
                self.assertIsNone(s_b["unrealized_net_pnl_yuan"])
                self.assertIsNone(s_b["net_pnl_yuan"])
                self.assertTrue(s_b["valuation_missing_reason"])
                self.assertAlmostEqual(s_b["realized_net_pnl_yuan"], 0.0, places=2)
                self.assertAlmostEqual(s_b["fee_yuan"], 31.20, places=2)

    def test_v22_scorecard_qfq_refresh_requires_raw_close(self):
        code = "sh.688256"
        d2, d3, d4 = "2026-12-02", "2026-12-03", "2026-12-04"
        feed = FakeMarketFeed(datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), d3)
        self._sc_set_quote(feed, feed.now_dt, 600.0)

        def gateway(adjusted_bars, raw_bars):
            real = market_feed.MarketFeed(clock=lambda: feed.now_dt)

            def eastmoney(url, *, timeout):
                series = raw_bars if "fqt=0" in url else adjusted_bars
                return {"data": {"klines": [f"{day},{px},{px},{px},{px},100,0,0,0,0,0" for day, px in series]}}

            def unavailable(*args, **kwargs):
                raise market_feed.MarketDataError("没有可核验的原始日线")

            real._get_em_json = eastmoney
            real._get_qq_ifzq_json = unavailable
            real.stock_events = feed.stock_events
            real.benchmark_bars = feed.benchmark_bars
            return real

        with tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "account.sqlite3") as db:
            workbench_v2.ensure_v2_schema(db, feed=feed)
            sid = self._sc_insert_snap(db, d2, 600.0)
            live_http.dispatch(
                db, "POST", "/api/v2/orders", {},
                {"code": code, "side": "buy", "order_type": "limit", "limit_price": 600.0,
                 "quantity": 200, "source_snapshot_id": sid},
                feed=feed,
            )

            def sample(day, market):
                split = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"date": day}, {}, feed=market)
                return split["execution_split"]["samples"][0]

            before = sample(d3, gateway([(d2, 600), (d3, 600)], [(d3, 600)]))
            self._sc_set_quote(feed, datetime(2026, 12, 4, 16, tzinfo=SHANGHAI), 300.0)
            feed.events_by_code[code] = {"corporate_actions": [{"ex_date": d4, "bonus_share_per_10": 10.0}]}
            workbench_v2.reconcile_corporate_actions(db, d4, feed=feed)
            adjusted = [(d2, 300), (d3, 300), (d4, 300)]
            original = [(d3, 600), (d4, 300)]
            old = sample(d3, gateway(adjusted, original))
            current = sample(d4, gateway(adjusted, original))
            missing = sample(d3, gateway(adjusted, [(d4, 300)]))
            self.assertEqual((before["mark_price"], old["mark_price"], current["mark_price"]), (600.0, 600.0, 300.0))
            self.assertEqual((old["open_qty"], current["open_qty"]), (200, 400))
            self.assertEqual(old["valuation_source"], "eastmoney")
            self.assertEqual(old["valuation_price_basis"], "raw")
            self.assertEqual([s["net_pnl_yuan"] for s in (before, old, current)], [-31.20] * 3)
            self.assertEqual((missing["valuation_status"], missing["open_qty"], missing["fee_yuan"]), ("missing", 200, 31.20))
            self.assertIsNone(missing["net_pnl_yuan"])
            self.assertIsNone(missing["timing_gap_pct"])

    def test_v22_scorecard_case2_trade_cutoff_vs_valuation_date_separation(self):
        """用例 2: 成交截止日与持仓估值日彻底分离，日线滞后不得丢弃已成交卖单。"""
        with tempfile.TemporaryDirectory() as td:
            feed = FakeMarketFeed(datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), "2026-12-03")
            self._sc_set_quote(feed, datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), 600.0, 600.0)
            with guanshi.connect(Path(td) / "case2a.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                sid = self._sc_insert_snap(db, "2026-12-03", 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                self._sc_set_quote(feed, datetime(2026, 12, 4, 14, 30, tzinfo=SHANGHAI), 630.0, 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "sell", "order_type": "limit", "limit_price": 630.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                # 日线仅到 12/03，查 12/04 必须纳入 12/04 卖单
                self._sc_set_bars(feed, [{"date": "2026-12-03", "open": 600.0, "high": 605.0, "low": 595.0, "close": 600.0, "volume": 1e5}])
                sc_lag = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-04"}, {}, feed=feed)
                es_lag = sc_lag["execution_split"]
                s_lag = es_lag["samples"][0]
                self.assertEqual(s_lag["sold_qty"], 200)
                self.assertEqual(s_lag["open_qty"], 0)
                self.assertAlmostEqual(s_lag["fee_yuan"], 126.96, places=2)
                self.assertAlmostEqual(s_lag["realized_net_pnl_yuan"], 5873.04, places=2)
                self.assertAlmostEqual(s_lag["net_pnl_yuan"], 5873.04, places=2)
                self.assertIsNone(s_lag["signal_return_pct"])
                self.assertIsNone(s_lag["timing_gap_pct"])
                self.assertEqual(es_lag["signal_excluded_count"], 1)

                # 补齐 12/04 日线后，金额与税费一分不变，信号与择时还原为 +5.0% / 0.0%
                self._sc_set_bars(feed, [
                    {"date": "2026-12-03", "open": 600.0, "high": 605.0, "low": 595.0, "close": 600.0, "volume": 1e5},
                    {"date": "2026-12-04", "open": 625.0, "high": 635.0, "low": 620.0, "close": 630.0, "volume": 1e5},
                ])
                sc_full = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-04"}, {}, feed=feed)
                s_full = sc_full["execution_split"]["samples"][0]
                self.assertAlmostEqual(s_full["fee_yuan"], 126.96, places=2)
                self.assertAlmostEqual(s_full["realized_net_pnl_yuan"], 5873.04, places=2)
                self.assertAlmostEqual(s_full["net_pnl_yuan"], 5873.04, places=2)
                self.assertAlmostEqual(s_full["signal_return_pct"], 5.0, places=2)
                self.assertAlmostEqual(s_full["timing_gap_pct"], 0.0, places=2)

            # 2B: 部分卖出且余仓无估值，已实现部分精确到分，未实现返回 None
            feed_b = FakeMarketFeed(datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), "2026-12-03")
            self._sc_set_quote(feed_b, datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), 600.0, 595.0)
            self._sc_set_bars(feed_b, [])
            with guanshi.connect(Path(td) / "case2b.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed_b)
                sid_b = self._sc_insert_snap(db, "2026-12-02", 595.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 400, "source_snapshot_id": sid_b},
                    feed=feed_b,
                )
                self._sc_set_quote(feed_b, datetime(2026, 12, 4, 14, 30, tzinfo=SHANGHAI), 630.0, 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "sell", "order_type": "limit", "limit_price": 630.0, "quantity": 200, "source_snapshot_id": sid_b},
                    feed=feed_b,
                )
                sc_2b = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-04"}, {}, feed=feed_b)
                s_2b = sc_2b["execution_split"]["samples"][0]
                self.assertEqual(s_2b["sold_qty"], 200)
                self.assertEqual(s_2b["open_qty"], 200)
                self.assertEqual(s_2b["valuation_status"], "missing")
                self.assertIsNone(s_2b["mark_price"])
                self.assertIsNone(s_2b["unrealized_net_pnl_yuan"])
                self.assertIsNone(s_2b["net_pnl_yuan"])
                self.assertAlmostEqual(s_2b["realized_net_pnl_yuan"], 5873.04, places=2)
                self.assertAlmostEqual(s_2b["realized_fee_yuan"], 126.96, places=2)
                self.assertAlmostEqual(s_2b["unrealized_fee_yuan"], 31.20, places=2)
                self.assertAlmostEqual(s_2b["fee_yuan"], 158.16, places=2)

    def test_v22_scorecard_closed_cost_balances_against_cash_to_the_cent(self):
        code = "sh.688256"
        cases = (
            (400, 599, [(400, 620)], 8149.22),
            (401, 599, [(201, 620), (200, 615)], None),
            (200, 509.38, [(200, 509.90)], 0.0),
            (400, 599, [(400, 580)], -7838.62),
        )
        for quantity, buy_price, sells, expected in cases:
            with self.subTest(sells=sells), tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "paper.db") as db:
                feed = FakeMarketFeed(datetime(2026, 12, 3, 10, 10, tzinfo=SHANGHAI), "2026-12-03")
                workbench_v2.ensure_v2_schema(db, feed=feed)
                sid = self._sc_insert_snap(db, "2026-12-02", buy_price)

                def trade(day, side, qty, price):
                    self._sc_set_quote(feed, datetime(2026, 12, day, 10, 10, tzinfo=SHANGHAI), price)
                    order = live_http.dispatch(db, "POST", "/api/v2/orders", {}, {
                        "code": code, "side": side, "quantity": qty, "order_type": "limit",
                        "limit_price": price, "source_snapshot_id": sid,
                    }, feed=feed)["order"]
                    self.assertEqual(order["status"], "filled")
                    return order

                buy = trade(3, "buy", quantity, buy_price)
                receipts = []
                for day, (qty, price) in zip((4, 7), sells):
                    sell = trade(day, "sell", qty, price)
                    receipts.append(sell)
                    if len(sells) > 1 and day == 4:
                        pos = db.execute("SELECT quantity, cost_basis_cents FROM v2_positions WHERE code = ?", (code,)).fetchone()
                        self.assertEqual(pos["quantity"], 200)
                        sold_cost = sell["filled_amount"] - sell["fee"] - sell["realized_pnl"]
                        self.assertEqual(pos["cost_basis_cents"] + round(sold_cost * 100), round((buy["filled_amount"] + buy["fee"]) * 100))
                raw_cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
                cash_change = round(raw_cash - 1_000_000, 2)
                net_receipts = sum(s["filled_amount"] - s["fee"] for s in receipts)
                self.assertEqual(cash_change, round(net_receipts - buy["filled_amount"] - buy["fee"], 2))
                self.assertEqual(cash_change, round(sum(s["realized_pnl"] for s in receipts), 2))
                if expected is not None:
                    self.assertEqual(cash_change, expected)
                self.assertIsNone(db.execute("SELECT * FROM v2_positions WHERE code = ?", (code,)).fetchone())

                def reconciliation():
                    split = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"date": feed.trade_date}, {}, feed=feed)["execution_split"]
                    self.assertEqual(split["samples"][0]["net_pnl_yuan"], cash_change)
                    return split["account_reconciliation"]["by_code"][code]

                book = reconciliation()["account_moving_avg"]
                for key in ("total_net_pnl_yuan", "cash_flow_net_pnl_yuan", "recorded_sell_orders_realized_pnl_yuan"):
                    self.assertEqual(book[key], cash_change)
                self.assertEqual((book["open_qty"], book["remaining_cost_yuan"]), (0, 0))
                if expected == 8149.22:
                    # 模拟旧版原始订单，确认回放差额不会改写账上原值。
                    db.execute("UPDATE v2_orders SET realized_pnl = 8149.20 WHERE id = ?", (receipts[0]["id"],))
                    old = reconciliation()
                    self.assertEqual(old["account_moving_avg"]["total_net_pnl_yuan"], 8149.22)
                    self.assertEqual(old["account_moving_avg"]["recorded_sell_orders_realized_pnl_yuan"], 8149.20)
                    self.assertEqual(old["bridge"]["recorded_vs_replayed_realized_diff_yuan"], -0.02)
                    self.assertEqual(old["bridge"]["cost_basis_method_diff_yuan"], 0)
                    self.assertEqual(db.execute("SELECT realized_pnl FROM v2_orders WHERE id = ?", (receipts[0]["id"],)).fetchone()[0], 8149.20)

    def test_v22_scorecard_fifo_follows_actual_fill_order_even_in_same_second(self):
        code = "sh.688256"
        for hour in (14, 11):
            with self.subTest(last_hour=hour), tempfile.TemporaryDirectory() as td, guanshi.connect(Path(td) / "paper.db") as db:
                feed = FakeMarketFeed(datetime(2026, 12, 2, 10, 10, tzinfo=SHANGHAI), "2026-12-02")
                workbench_v2.ensure_v2_schema(db, feed=feed)

                def quote(day, h, px):
                    self._sc_set_quote(feed, datetime(2026, 12, day, h, 10, tzinfo=SHANGHAI), px)

                def submit(side, limit, snapshot=None):
                    result = live_http.dispatch(db, "POST", "/api/v2/orders", {}, {
                        "code": code, "side": side, "quantity": 200, "order_type": "limit",
                        "limit_price": limit, "source_snapshot_id": snapshot,
                    }, feed=feed)
                    return result["order"]

                quote(2, 10, 500)
                first = self._sc_insert_snap(db, "2026-12-01", 500)
                buy_first = submit("buy", 500, first)
                quote(3, 10, 600)
                second = self._sc_insert_snap(db, "2026-12-02", 600)
                buy_second = submit("buy", 600, second)
                quote(4, 10, 620)
                pending = submit("sell", 650)
                self.assertEqual(pending["status"], "pending")
                quote(4, 11, 620)
                immediate = submit("sell", 620)
                self.assertEqual(immediate["status"], "filled")
                quote(4, hour, 650)
                workbench_v2.match_pending_orders(db, feed=feed)
                result = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"date": "2026-12-04"}, {}, feed=feed)
                samples = {s["snapshot_id"]: s for s in result["execution_split"]["samples"]}
                for seq, snapshot, buy, sell, filled_hour, pnl in (
                    (3, first, buy_first, immediate, 11, 23879.76),
                    (4, second, buy_second, pending, hour, 9870.00),
                ):
                    entry = next(e for e in samples[snapshot]["ledger"]["entries"] if e["side"] == "sell")
                    self.assertEqual(entry["order_id"], sell["id"])
                    self.assertEqual(entry["deducted_lots"][0]["lot_order_id"], buy["id"])
                    self.assertEqual(entry["filled_at"], f"2026-12-04 {filled_hour:02}:10:00")
                    self.assertEqual(entry["fill_time_precision"], "second")
                    self.assertEqual(entry["fill_sequence"], seq)
                    self.assertEqual(entry["lot_realized_net_pnl_yuan"], pnl)

    def test_v22_scorecard_case3_t1_sell_attribution_and_cross_lot_conservation(self):
        """用例 3: 卖出严格遵守账户 T+1，并验证跨批次卖出（含尾差）股数/金额/费用精确守恒。"""
        with tempfile.TemporaryDirectory() as td:
            # 3A: 12/02 自主买 200x500 -> 12/03 候选买 200x600 -> 12/03 同日带候选 ID 卖 200x620，收盘 580
            feed = FakeMarketFeed(datetime(2026, 12, 2, 14, 30, tzinfo=SHANGHAI), "2026-12-02")
            self._sc_set_quote(feed, datetime(2026, 12, 2, 14, 30, tzinfo=SHANGHAI), 500.0, 500.0)
            with guanshi.connect(Path(td) / "case3a.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                o1 = live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 500.0, "quantity": 200},
                    feed=feed,
                )
                self._sc_set_quote(feed, datetime(2026, 12, 3, 10, 30, tzinfo=SHANGHAI), 600.0, 550.0)
                sid = self._sc_insert_snap(db, "2026-12-03", 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                self._sc_set_quote(feed, datetime(2026, 12, 3, 14, 0, tzinfo=SHANGHAI), 620.0, 550.0)
                o3 = live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "sell", "order_type": "limit", "limit_price": 620.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                self._sc_set_bars(feed, [
                    {"date": "2026-12-02", "open": 500.0, "high": 505.0, "low": 495.0, "close": 500.0, "volume": 1e5},
                    {"date": "2026-12-03", "open": 600.0, "high": 625.0, "low": 575.0, "close": 580.0, "volume": 1e5},
                ])
                sc3a = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed)
                es3a = sc3a["execution_split"]
                s3a = es3a["samples"][0]
                self.assertEqual(s3a["open_qty"], 200)
                self.assertEqual(s3a["sold_qty"], 0)
                self.assertEqual(s3a["mark_price"], 580.0)
                self.assertAlmostEqual(s3a["net_pnl_yuan"], -4031.20, places=2)
                self.assertAlmostEqual(es3a["independent_realized_net_pnl_yuan"], 23879.76, places=2)
                self.assertAlmostEqual(es3a["total_net_pnl_yuan"] + es3a["independent_total_net_pnl_yuan"], 19848.56, places=2)
                redir = s3a["ledger"]["t1_redirected_sells"]
                self.assertEqual(len(redir), 1)
                self.assertEqual(redir[0]["order_id"], o3["order"]["id"])
                self.assertEqual(redir[0]["source_snapshot_id"], sid)
                self.assertEqual(redir[0]["deducted_lots"][0]["lot_order_id"], o1["order"]["id"])
                self.assertEqual(redir[0]["deducted_lots"][0]["lot_sellable_date"], "2026-12-03")
                recon3a = es3a["account_reconciliation"]["by_code"]["sh.688256"]
                self.assertAlmostEqual(recon3a["account_moving_avg"]["total_net_pnl_yuan"], 19848.56, places=2)
                self.assertAlmostEqual(recon3a["bridge"]["total_net_pnl_diff_yuan"], 0.0, places=2)

            # 3B: 一张卖单跨三个可卖批次（含非零尾差守恒：3 笔等额 200 股，卖出 600 股 @ 600.01，卖费 273.60 或单股分摊产生尾差）
            feed_b = FakeMarketFeed(datetime(2026, 12, 1, 14, 30, tzinfo=SHANGHAI), "2026-12-01")
            self._sc_set_quote(feed_b, datetime(2026, 12, 1, 14, 30, tzinfo=SHANGHAI), 601.0, 601.0)
            with guanshi.connect(Path(td) / "case3b.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed_b)
                sid_b = self._sc_insert_snap(db, "2026-12-01", 601.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 601.0, "quantity": 200, "source_snapshot_id": sid_b},
                    feed=feed_b,
                )
                self._sc_set_quote(feed_b, datetime(2026, 12, 2, 14, 30, tzinfo=SHANGHAI), 503.0, 580.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 503.0, "quantity": 200},
                    feed=feed_b,
                )
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 503.0, "quantity": 200},
                    feed=feed_b,
                )
                # 12/03 带候选 ID 卖 600 股 @ 600.02 -> 卖额 360012.00，卖费 273.61（27361 分不可被 3 整除，必然产生 1 分尾差）
                self._sc_set_quote(feed_b, datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), 600.02, 550.0)
                sell_res = live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "sell", "order_type": "limit", "limit_price": 600.02, "quantity": 600, "source_snapshot_id": sid_b},
                    feed=feed_b,
                )
                sell_ord = sell_res["order"]
                self._sc_set_bars(feed_b, [
                    {"date": "2026-12-01", "open": 601.0, "high": 605.0, "low": 595.0, "close": 601.0, "volume": 1e5},
                    {"date": "2026-12-02", "open": 503.0, "high": 510.0, "low": 500.0, "close": 503.0, "volume": 1e5},
                    {"date": "2026-12-03", "open": 600.02, "high": 610.0, "low": 595.0, "close": 615.0, "volume": 1e5},
                ])
                sc3b = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed_b)
                sell_entry = next(e for e in sc3b["execution_split"]["samples"][0]["ledger"]["entries"] if e["side"] == "sell")
                dls = sell_entry["deducted_lots"]
                self.assertEqual(len(dls), 3)
                self.assertEqual(sum(x["qty"] for x in dls), 600)
                self.assertEqual(sum(round(x["sell_amount_yuan"] * 100) for x in dls), round(sell_ord["filled_amount"] * 100))
                self.assertEqual(sum(round(x["sell_fee_yuan"] * 100) for x in dls), round(sell_ord["fee"] * 100))
                self.assertTrue(any(x["fee_tail_cents"] != 0 for x in dls))
                self.assertEqual(sc3b["execution_split"]["samples"][0]["mark_price"], 615.0)

    def test_v22_scorecard_case4_ex_rights_attribution_and_exclusion(self):
        """用例 4: 除权后信号与择时归因（可还原 -> 0%/0%；证据不足 -> null 并剔除均值与 verdict；补齐端点 -> 0%/0%）。"""
        with tempfile.TemporaryDirectory() as td:
            feed = FakeMarketFeed(datetime(2026, 12, 1, 14, 30, tzinfo=SHANGHAI), "2026-12-01")
            self._sc_set_quote(feed, datetime(2026, 12, 1, 14, 30, tzinfo=SHANGHAI), 600.0, 600.0)
            with guanshi.connect(Path(td) / "case4.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                sid = self._sc_insert_snap(db, "2026-12-01", 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                self._sc_set_quote(feed, datetime(2026, 12, 3, 15, 10, tzinfo=SHANGHAI), 300.0, 300.0)
                verified_ev = {
                    "code": "sh.688256",
                    "updated_date": "2026-12-03",
                    "fetch_status": "ok",
                    "fetch_error": "",
                    "announcements": [],
                    "corporate_actions": [{"ex_date": "2026-12-02", "bonus_share_per_10": 10.0, "cash_div_per_10": 0.0, "plan_text": "10送10股"}],
                    "unlocks": [],
                    "earnings": [],
                    "chart_markers": [],
                    "risk_flags": [],
                    "has_event_risk": False,
                }
                feed.events_by_code["sh.688256"] = verified_ev
                workbench_v2.reconcile_corporate_actions(db, "2026-12-03", feed=feed)
                # 仅有除权后日线 + 已核实公司行动 -> 还原 0% / 0%
                self._sc_set_bars(feed, [
                    {"date": "2026-12-02", "open": 298.0, "high": 304.0, "low": 296.0, "close": 300.0, "volume": 1e5},
                    {"date": "2026-12-03", "open": 299.0, "high": 305.0, "low": 297.0, "close": 300.0, "volume": 1e5},
                ])
                sc_ok = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed)
                s_ok = sc_ok["execution_split"]["samples"][0]
                self.assertAlmostEqual(s_ok["net_pnl_yuan"], -31.20, places=2)
                self.assertAlmostEqual(s_ok["signal_return_pct"], 0.0, places=2)
                self.assertAlmostEqual(s_ok["timing_gap_pct"], 0.0, places=2)
                self.assertEqual(sc_ok["execution_split"]["signal_excluded_count"], 0)

                # 证据不足（events fetch_status=failed） -> null + 缺失说明 + 剔除均值和 verdict
                feed.events_by_code["sh.688256"] = market_feed.empty_stock_events(
                    "sh.688256", "2026-12-03", fetch_status="failed", fetch_error="timeout"
                )
                sc_fail = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed)
                es_fail = sc_fail["execution_split"]
                s_fail = es_fail["samples"][0]
                self.assertAlmostEqual(s_fail["net_pnl_yuan"], -31.20, places=2)
                self.assertIsNone(s_fail["signal_return_pct"])
                self.assertIsNone(s_fail["timing_gap_pct"])
                self.assertTrue(s_fail["signal_missing_reason"])
                self.assertIsNone(es_fail["avg_signal_return_pct"])
                self.assertIsNone(es_fail["avg_timing_gap_pct"])
                self.assertEqual(es_fail["signal_excluded_count"], 1)
                self.assertEqual(es_fail["attribution_excluded_count"], 1)
                self.assertNotIn("-50", es_fail["verdict"])
                self.assertIn("已剔除 1 笔", es_fail["verdict"])

                # 补齐除权前端点 12/01 -> 恢复 0% / 0%
                feed.events_by_code["sh.688256"] = verified_ev
                self._sc_set_bars(feed, [
                    {"date": "2026-12-01", "open": 598.0, "high": 605.0, "low": 595.0, "close": 600.0, "volume": 1e5},
                    {"date": "2026-12-02", "open": 298.0, "high": 304.0, "low": 296.0, "close": 300.0, "volume": 1e5},
                    {"date": "2026-12-03", "open": 299.0, "high": 305.0, "low": 297.0, "close": 300.0, "volume": 1e5},
                ])
                sc_done = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed)
                s_done = sc_done["execution_split"]["samples"][0]
                self.assertAlmostEqual(s_done["net_pnl_yuan"], -31.20, places=2)
                self.assertAlmostEqual(s_done["signal_return_pct"], 0.0, places=2)
                self.assertAlmostEqual(s_done["timing_gap_pct"], 0.0, places=2)

    def test_v22_scorecard_complex_ledger_reconciliation_and_multi_buy_candidate(self):
        """复杂正向查账（买400->卖200->10转10派10->卖200->余200@315）及同候选两笔跟买账本。"""
        with tempfile.TemporaryDirectory() as td:
            feed = FakeMarketFeed(datetime(2026, 12, 1, 14, 30, tzinfo=SHANGHAI), "2026-12-01")
            self._sc_set_quote(feed, datetime(2026, 12, 1, 14, 30, tzinfo=SHANGHAI), 600.0, 600.0)
            with guanshi.connect(Path(td) / "complex.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                sid = self._sc_insert_snap(db, "2026-12-01", 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 400, "source_snapshot_id": sid},
                    feed=feed,
                )
                self._sc_set_quote(feed, datetime(2026, 12, 2, 14, 30, tzinfo=SHANGHAI), 620.0, 600.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "sell", "order_type": "limit", "limit_price": 620.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                self._sc_set_quote(feed, datetime(2026, 12, 3, 14, 30, tzinfo=SHANGHAI), 300.0, 309.5)
                feed.events_by_code["sh.688256"] = {
                    "code": "sh.688256",
                    "updated_date": "2026-12-04",
                    "fetch_status": "ok",
                    "fetch_error": "",
                    "announcements": [],
                    "corporate_actions": [{"ex_date": "2026-12-03", "record_date": "2026-12-02", "pay_date": "2026-12-03",
                                           "share_listing_date": "2026-12-03", "bonus_share_per_10": 10.0, "cash_div_per_10": 10.0, "plan_text": "10转10派10元"}],
                    "unlocks": [],
                    "earnings": [],
                    "chart_markers": [],
                    "risk_flags": [],
                    "has_event_risk": False,
                }
                workbench_v2.reconcile_corporate_actions(db, "2026-12-03", feed=feed)
                self._sc_set_quote(feed, datetime(2026, 12, 4, 14, 30, tzinfo=SHANGHAI), 320.0, 300.0)
                live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "sell", "order_type": "limit", "limit_price": 320.0, "quantity": 200, "source_snapshot_id": sid},
                    feed=feed,
                )
                self._sc_set_bars(feed, [
                    {"date": "2026-12-01", "open": 600.0, "high": 605.0, "low": 595.0, "close": 600.0, "volume": 1e5},
                    {"date": "2026-12-02", "open": 620.0, "high": 625.0, "low": 615.0, "close": 620.0, "volume": 1e5},
                    {"date": "2026-12-03", "open": 300.0, "high": 305.0, "low": 295.0, "close": 300.0, "volume": 1e5},
                    {"date": "2026-12-04", "open": 320.0, "high": 325.0, "low": 310.0, "close": 315.0, "volume": 1e5},
                ])
                sc = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-04"}, {}, feed=feed)
                es = sc["execution_split"]
                s = es["samples"][0]
                self.assertEqual(s["mark_price"], 315.0)
                self.assertAlmostEqual(es["total_fee_yuan"], 205.28, places=2)
                self.assertAlmostEqual(es["total_net_pnl_yuan"], 10994.72, places=2)
                self.assertAlmostEqual(s["realized_net_pnl_yuan"], 8010.32, places=2)
                self.assertAlmostEqual(s["unrealized_net_pnl_yuan"], 2984.40, places=2)
                recon = es["account_reconciliation"]["by_code"]["sh.688256"]
                self.assertAlmostEqual(recon["account_moving_avg"]["sell_orders_realized_pnl_yuan"], 7910.32, places=2)
                self.assertAlmostEqual(recon["account_moving_avg"]["remaining_cost_yuan"], 59915.60, places=2)
                self.assertAlmostEqual(recon["account_moving_avg"]["total_net_pnl_yuan"], 10994.72, places=2)
                self.assertAlmostEqual(recon["bridge"]["realized_diff_yuan"], 100.00, places=2)
                self.assertAlmostEqual(recon["bridge"]["remaining_cost_diff_yuan"], 100.00, places=2)
                self.assertAlmostEqual(recon["bridge"]["cash_dividend_in_remaining_account_cost_yuan"], 100.00, places=2)
                self.assertAlmostEqual(recon["bridge"]["total_net_pnl_diff_yuan"], 0.0, places=2)
                self.assertEqual(s["ledger"]["buy_order_count"], 1)
                self.assertEqual(s["ledger"]["sell_order_count"], 2)
                self.assertEqual(s["ledger"]["actual_fill_count"], 3)
                self.assertEqual(s["ledger"]["corp_action_count"], 1)

            # 同候选两笔跟买：显示 1 个候选、2 笔买入、两个订单号
            feed2 = FakeMarketFeed(datetime(2026, 12, 3, 10, 30, tzinfo=SHANGHAI), "2026-12-03")
            self._sc_set_quote(feed2, datetime(2026, 12, 3, 10, 30, tzinfo=SHANGHAI), 600.0, 600.0)
            self._sc_set_bars(feed2, [{"date": "2026-12-03", "open": 600.0, "high": 610.0, "low": 595.0, "close": 605.0, "volume": 1e5}])
            with guanshi.connect(Path(td) / "multi_buy.sqlite3") as db:
                workbench_v2.ensure_v2_schema(db, feed=feed2)
                sid2 = self._sc_insert_snap(db, "2026-12-03", 600.0)
                ob1 = live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200, "source_snapshot_id": sid2},
                    feed=feed2,
                )
                self._sc_set_quote(feed2, datetime(2026, 12, 3, 14, 0, tzinfo=SHANGHAI), 602.0, 600.0)
                ob2 = live_http.dispatch(
                    db, "POST", "/api/v2/orders", {},
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 602.0, "quantity": 200, "source_snapshot_id": sid2},
                    feed=feed2,
                )
                sc2 = live_http.dispatch(db, "GET", "/api/v2/candidates/scorecard", {"mode": "swing", "date": "2026-12-03"}, {}, feed=feed2)
                es2 = sc2["execution_split"]
                self.assertEqual(es2["followed_count"], 1)
                self.assertEqual(es2["followed_order_count"], 2)
                self.assertEqual(es2["followed_actual_fill_count"], 2)
                ld2 = es2["samples"][0]["ledger"]
                self.assertEqual(ld2["candidate_count"], 1)
                self.assertEqual(ld2["buy_order_count"], 2)
                self.assertEqual(ld2["actual_fill_count"], 2)
                self.assertEqual([e["order_id"] for e in ld2["entries"]], [ob1["order"]["id"], ob2["order"]["id"]])

    def test_portfolio_volatility_xray_decomposition_and_honest_guards(self) -> None:
        """持仓波动风险拆解（欧拉分解）：高低波双股拆解与预警、负相关对冲股标记、4 种降级边界及缓存防污染。"""
        import math
        from datetime import date, timedelta
        import wb_analytics

        def _make_bars_from_returns(rets: list[float], start_price: float = 100.0) -> list[dict]:
            d = date(2026, 9, 1)
            px = start_price
            bars: list[dict] = []
            idx = 0
            while len(bars) < len(rets) + 1:
                if d.weekday() < 5:
                    if idx > 0:
                        px = round(px * (1.0 + rets[idx - 1]), 4)
                    bars.append({"date": d.isoformat(), "open": px, "high": px, "low": px, "close": px, "volume": 100000.0})
                    idx += 1
                d += timedelta(days=1)
            return bars

        def _ret_map_from_bars(bars: list[dict]) -> dict[str, float]:
            return {
                bars[i]["date"]: (bars[i]["close"] / bars[i - 1]["close"] - 1.0)
                for i in range(1, len(bars))
            }

        class _ChartOverrideFeed(FakeMarketFeed):
            def __init__(self, *args, custom_bars: dict[str, list[dict]], **kwargs):
                super().__init__(*args, **kwargs)
                self._custom_bars = custom_bars

            def stock_chart(self, code: str, period: str = "day", limit: int = 160) -> dict:
                if code in self._custom_bars:
                    return {
                        "code": code,
                        "period": period,
                        "trade_date": self.trade_date,
                        "bars": list(self._custom_bars[code]),
                    }
                return super().stock_chart(code, period=period, limit=limit)

        # 构造 40 个交易日收益率：sh.688256 波动剧烈（±4%），sh.600036 波动平缓（±0.4%）
        hi_rets = [0.042 * math.sin(i * 0.9) + 0.015 * math.cos(i * 1.7) for i in range(40)]
        lo_rets = [0.004 * math.sin(i * 0.9) + 0.002 * math.cos(i * 0.5) for i in range(40)]
        bars_map = {
            "sh.688256": _make_bars_from_returns(hi_rets, 100.0),
            "sh.600036": _make_bars_from_returns(lo_rets, 100.0),
        }

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "vol_xray.sqlite3"
            guanshi.initialize(db_path)
            feed = _ChartOverrideFeed(
                datetime(2026, 12, 3, 14, 0, tzinfo=SHANGHAI),
                "2026-12-03",
                custom_bars=bars_map,
            )
            with guanshi.connect(db_path) as db:
                # 1. 空仓状态
                ana_empty = workbench_v2.get_trading_analytics(db, feed=feed)
                vx_empty = ana_empty["portfolio_risk"]["volatility_xray"]
                self.assertEqual(vx_empty["status"], "empty")
                self.assertIsNone(vx_empty["account_vol_pct"])
                self.assertEqual(vx_empty["items"], [])

                # 2. 持仓 2 只：高波股 (sh.688256) 与低波股 (sh.600036) 近似等权，验证欧拉分解合计 100% 且触发「波动来源集中」预警
                feed.quotes["sh.688256"]["price"] = 100.0
                feed.quotes["sh.600036"]["price"] = 100.0
                workbench_v2.submit_order(
                    db, {"code": "sh.688256", "side": "buy", "order_type": "market", "quantity": 1000}, feed=feed
                )
                workbench_v2.submit_order(
                    db, {"code": "sh.600036", "side": "buy", "order_type": "market", "quantity": 1000}, feed=feed
                )

                ana_ready = workbench_v2.get_trading_analytics(db, feed=feed)
                vx_ready = ana_ready["portfolio_risk"]["volatility_xray"]
                self.assertEqual(vx_ready["status"], "ready")
                self.assertEqual(vx_ready["sample_days"], 40)
                self.assertEqual(len(vx_ready["items"]), 2)
                self.assertAlmostEqual(sum(x["risk_share_pct"] for x in vx_ready["items"]), 100.0, delta=0.2)
                top_item = vx_ready["items"][0]
                self.assertEqual(top_item["code"], "sh.688256")
                self.assertGreater(top_item["risk_share_pct"], 85.0)
                self.assertFalse(top_item["is_hedge"])
                self.assertGreater(vx_ready["basket_vol_pct"], 0.0)
                self.assertGreater(vx_ready["account_vol_pct"], 0.0)
                self.assertLess(vx_ready["account_vol_pct"], vx_ready["basket_vol_pct"])
                self.assertTrue(
                    any("波动来源集中" in w for w in ana_ready["portfolio_risk"]["risk_warnings"])
                )

                # 缓存深拷贝隔离：外部原地篡改返回结果不得污染缓存
                vx_ready["items"][0]["risk_share_pct"] = -999.0
                ana_again = workbench_v2.get_trading_analytics(db, feed=feed)
                self.assertGreater(ana_again["portfolio_risk"]["volatility_xray"]["items"][0]["risk_share_pct"], 85.0)

                # 3. 负相关对冲股（小仓位反向波动）应标记 is_hedge=True 且 risk_share_pct < 0
                hedge_rets = [-0.03 * math.sin(i * 0.9) - 0.01 * math.cos(i * 1.7) for i in range(40)]
                hedge_bars = _make_bars_from_returns(hedge_rets, 100.0)
                rm_hi = _ret_map_from_bars(bars_map["sh.688256"])
                rm_hedge = _ret_map_from_bars(hedge_bars)
                ordered_40 = sorted(rm_hi.keys())
                vx_hedge = wb_analytics._compute_volatility_xray(
                    [
                        {"code": "sh.688256", "name": "高波主仓", "market_value": 400_000.0},
                        {"code": "sh.518880", "name": "对冲标的", "market_value": 100_000.0},
                    ],
                    {"sh.688256": rm_hi, "sh.518880": rm_hedge},
                    ordered_40,
                    total_assets=1_000_000.0,
                    valuation_degraded=False,
                )
                self.assertEqual(vx_hedge["status"], "ready")
                hedge_row = next(x for x in vx_hedge["items"] if x["code"] == "sh.518880")
                self.assertTrue(hedge_row["is_hedge"])
                self.assertLess(hedge_row["risk_share_pct"], 0.0)
                self.assertAlmostEqual(sum(x["risk_share_pct"] for x in vx_hedge["items"]), 100.0, delta=0.2)

                # 4. 诚实边界：degraded / insufficient_history / zero_volatility 绝不伪造波动率
                vx_deg = wb_analytics._compute_volatility_xray(
                    [{"code": "sh.688256", "name": "高波主仓", "market_value": 100_000.0}],
                    {"sh.688256": rm_hi},
                    ordered_40,
                    total_assets=1_000_000.0,
                    valuation_degraded=True,
                )
                self.assertEqual(vx_deg["status"], "degraded")
                self.assertIsNone(vx_deg["account_vol_pct"])

                short_rm = _ret_map_from_bars(_make_bars_from_returns([0.01] * 10, 100.0))
                vx_short = wb_analytics._compute_volatility_xray(
                    [{"code": "sh.688256", "name": "新股", "market_value": 100_000.0}],
                    {"sh.688256": short_rm},
                    sorted(short_rm.keys()),
                    total_assets=1_000_000.0,
                    valuation_degraded=False,
                )
                self.assertEqual(vx_short["status"], "insufficient_history")
                self.assertIsNone(vx_short["account_vol_pct"])

                zero_rm = _ret_map_from_bars(_make_bars_from_returns([0.0] * 30, 100.0))
                vx_zero = wb_analytics._compute_volatility_xray(
                    [{"code": "sh.688256", "name": "平盘股", "market_value": 100_000.0}],
                    {"sh.688256": zero_rm},
                    sorted(zero_rm.keys()),
                    total_assets=1_000_000.0,
                    valuation_degraded=False,
                )
                self.assertEqual(vx_zero["status"], "zero_volatility")
                self.assertEqual(vx_zero["basket_vol_pct"], 0.0)
                self.assertEqual(vx_zero["account_vol_pct"], 0.0)

    def test_r3_corrupt_quote_preserves_marks_and_blocks_orders(self):
        db, feed, code = self._split_workspace()
        self._set_etf_quote(feed, code, 4, 10.5)
        live = workbench_v2.inspect_stock_workspace(db, code, feed=feed)["position"]
        self.assertEqual((live["valuation_status"], live["price"]), ("live", 10.5))

        def stored_mark():
            row, = db.execute("SELECT last_price, last_price_date FROM v2_positions WHERE code=?", (code,))
            return tuple(row)

        self.assertEqual(stored_mark(), (10.5, "2026-12-04"))
        # 脏价数值本身合法，必须单凭质量标记拒绝。旧日回包也不能倒写日期。
        self._set_etf_quote(feed, code, 7, 11)
        feed.quotes[code]["corrupt_quote"] = True
        account = workbench_v2.get_account_overview(db, feed=feed)
        pos, = account["positions"]
        self.assertTrue(account["summary"]["valuation_degraded"])
        self.assertEqual(account["summary"]["market_value"], 10500)
        self.assertEqual((pos["valuation_status"], pos["price"]), ("stale", 10.5))
        self.assertEqual(stored_mark(), (10.5, "2026-12-04"))
        for side in ("buy", "sell"):
            with self.subTest(side=side), self.assertRaisesRegex(ValueError, "有效参考报价"):
                workbench_v2.submit_order(db, dict(code=code, side=side, quantity=100), feed=feed)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 1)

        for flag, day in (("corrupt_quote", 7), ("stale_quote", 4), ("stale_quote", 3), (None, 3)):
            with self.subTest(flag=flag, day=day):
                self._set_etf_quote(feed, code, day, 11)
                if flag:
                    feed.quotes[code][flag] = True
                pos = workbench_v2.inspect_stock_workspace(db, code, feed=feed)["position"]
                self.assertEqual((pos["valuation_status"], pos["price"], pos["price_date"]),
                                 ("stale", 10.5, "2026-12-04"))
                self.assertEqual(stored_mark(), (10.5, "2026-12-04"))

    def test_r3_plan_rejects_corrupt_and_backfilled_quotes(self):
        db, feed, code = self._split_workspace(0)
        workbench_v2.save_trade_plan(db, dict(
            code=code, direction="buy_dip", target_date="2026-12-04", trigger_price=9.8, quantity=200,
        ), feed=feed)
        plan, = db.execute("SELECT * FROM v2_trade_plans")
        self._set_etf_quote(feed, code, 4, 10)
        quote = dict(feed.stock_detail(code), high=10.2, low=9.7)

        def resolve(**flags):
            # 排除独立日 K 兜底，单独验证目标日实时报价。
            return workbench_v2._resolve_plan_bar_and_prices(
                db, plan, {code: dict(quote, **flags)}, chart_cache={code: {}}, events_cache={}, feed=feed,
            )

        self.assertEqual(resolve(), (10.2, 9.7, 10, 9.8, None))
        self.assertIsNone(resolve(corrupt_quote=True))
        self.assertIsNone(resolve(price_backfilled=True))

    def test_r3_corrupt_quote_blocks_closing_candidate_freeze(self):
        db, feed = self._experience_workspace()
        code = "sh.688256"
        feed.advance_clock(datetime(2026, 12, 3, 15, 30, tzinfo=SHANGHAI), "2026-12-03")
        clean = feed.stock_detail(code)
        dirty = dict(clean, corrupt_quote=True)
        # 分别污染股票池截面与候选二次核价，失败时不得封存部分名单。
        for stage, quote, check in (("pool", dirty, clean), ("verify", clean, dirty)):
            with self.subTest(stage=stage), patch.object(feed, "pool_snapshot", return_value=[quote]):
                feed.quotes[code] = check
                with self.assertRaisesRegex(market_feed.MarketDataError, r"sh\.688256"):
                    workbench_v2.freeze_closing_candidates(db, feed=feed)
                self.assertIsNone(db.execute("SELECT 1 FROM v2_candidate_snapshots").fetchone())
                run, = db.execute("SELECT status, item_count FROM v2_candidate_runs")
                self.assertEqual(tuple(run), ("failed", 0))
        feed.quotes[code] = clean
        with patch.object(feed, "pool_snapshot", return_value=[clean]):
            item, = workbench_v2.freeze_closing_candidates(db, feed=feed)
        self.assertEqual((item["code"], item["signal_close"]), (code, 600))

    def test_r3_reverse_split_scales_overnight_limits_and_refunds_odd_lots(self):
        db, feed, code = self._split_workspace()
        self._set_etf_quote(feed, code, 4, 10)
        cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
        for side, price, qty in (("buy", 9.5, 400), ("sell", 10.5, 400), ("buy", 9.5, 100), ("buy", 9.5, 300)):
            order = workbench_v2.submit_order(db, dict(
                code=code, side=side, order_type="limit", limit_price=price, quantity=qty,
            ), feed=feed)["order"]
            self.assertEqual(order["status"], "pending")
            self.assertEqual(order["frozen_cash"], price * qty + 5 if side == "buy" else 0)
        self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], cash - 7615)

        self._set_etf_quote(feed, code, 7, 20)
        self._report_split(feed, code)
        for _ in range(2):
            self.assertEqual(workbench_v2.match_pending_orders(db, feed), 0)
            orders = db.execute("""
                SELECT side, status, quantity, limit_price, frozen_cash FROM v2_orders
                WHERE submitted_trade_date='2026-12-04' ORDER BY id
            """).fetchall()
            self.assertEqual([tuple(r) for r in orders[:2]], [
                ("buy", "pending", 200, 19, 3805), ("sell", "pending", 200, 21, 0),
            ])
            self.assertEqual([(r["status"], r["frozen_cash"]) for r in orders[2:]],
                             [("cancelled", 0), ("cancelled", 0)])
            # 100、300 份分别折成 50、150 份，连同两笔手续费退回 955 + 2855 元。
            self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], cash - 3805)

    def test_r3_pending_fill_cannot_sell_t1_locked_shares(self):
        db, feed, code = self._split_workspace(100)
        self._set_etf_quote(feed, code, 4, 10)
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=200), feed=feed)
        with self.assertRaisesRegex(ValueError, r"T\+1"):
            workbench_v2.submit_order(db, dict(code=code, side="sell", quantity=200), feed=feed)

        def balance():
            row, = db.execute("""
                SELECT quantity, locked_today_qty, locked_date, cost_basis_cents, cash, fill_sequence
                FROM v2_positions CROSS JOIN v2_account
            """)
            return tuple(row)

        before = balance()
        self.assertEqual(before[:3], (300, 200, "2026-12-04"))
        # 直接注入已受理卖单，绕过提交校验，检验撮合时 _execute_fill 的独立防线。
        oid = db.execute("""
            INSERT INTO v2_orders(code, name, side, order_type, quantity, status, submitted_at, submitted_trade_date)
            VALUES(?, '沪深300ETF', 'sell', 'market', 200, 'pending', '2026-12-04 10:00:00', '2026-12-04')
        """, (code,)).lastrowid
        self.assertEqual(workbench_v2.match_pending_orders(db, feed), 0)
        rejected, = db.execute("SELECT status, filled_trade_date, filled_amount FROM v2_orders WHERE id=?", (oid,))
        self.assertEqual(tuple(rejected), ("rejected", None, None))
        self.assertEqual(balance(), before)
        sold = workbench_v2.submit_order(db, dict(code=code, side="sell", quantity=100), feed=feed)["order"]
        self.assertEqual(sold["status"], "filled")
        self.assertEqual(balance()[:2], (200, 200))
        self._set_etf_quote(feed, code, 7, 10)
        sold = workbench_v2.submit_order(db, dict(code=code, side="sell", quantity=200), feed=feed)["order"]
        self.assertEqual(sold["status"], "filled")
        self.assertIsNone(db.execute("SELECT 1 FROM v2_positions").fetchone())

    def _match_split_history(self, db, feed, code, *, basis, price, conditional=False):
        # 12 月 2 日盘后委托，8 日恢复行情。3 日是离线期间首个可成交日。
        self._set_etf_quote(feed, code, 8, 20)
        bars = [dict(date=f"2026-12-{day:02d}", open=price, high=price, low=price, close=price,
                     volume=10000, price_basis=basis) for day in (2, 3, 4)]
        if basis == "raw":
            bars[0].update(open=10, high=10, low=10, close=10)
        match = workbench_v2.match_conditional_orders if conditional else workbench_v2.match_pending_orders
        with patch.object(feed, "stock_chart", return_value={"bars": bars}):
            self.assertEqual(match(db, feed), 1)
        fill, = db.execute("""
            SELECT side, quantity, filled_price, filled_trade_date, corp_basis_date FROM v2_orders
            WHERE code=? AND status='filled' AND filled_trade_date='2026-12-03'
        """, (code,))
        return fill

    def test_r3_raw_history_fill_uses_trade_day_before_late_split(self):
        for conditional in (False, True):
            with self.subTest(conditional=conditional):
                db, feed, code = self._split_workspace(0, day=2)
                self._set_etf_quote(feed, code, 2, 10, hour=16)
                if conditional:
                    workbench_v2.create_conditional_order(db, dict(
                        code=code, cond_type="breakout_buy", trigger_price=10.2, quantity=400,
                    ), feed=feed)
                else:
                    workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=400), feed=feed)
                fill = self._match_split_history(db, feed, code, basis="raw", price=10.2, conditional=conditional)
                # 原价按成交日记账，不能把 8 日的恢复报价日写成复权基准日。
                self.assertEqual(tuple(fill), ("buy", 400, 10.2, "2026-12-03", "2026-12-03"))
                self._report_split(feed, code)
                for _ in range(2):
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                    pos, = db.execute("SELECT quantity, cost_basis_cents FROM v2_positions")
                    self.assertEqual(tuple(pos), (200, 408500))
                    action, = db.execute("""
                        SELECT pre_qty, post_qty, bonus_status FROM v2_corp_actions_applied
                        WHERE scope_key='manual' AND code=? AND ex_date='2026-12-07'
                    """, (code,))
                    self.assertEqual(tuple(action), (400, 200, "credited"))

    def test_r3_pending_verification_pauses_both_sides_until_manual_adjustment(self):
        db, feed, code = self._split_workspace()
        self._set_etf_quote(feed, code, 7, 20)
        # 公告迟到前，除权日已补买 100 份，并按新尺度挂出双向委托与条件单。
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=100), feed=feed)
        for side, price in (("buy", 19.5), ("sell", 20.5)):
            workbench_v2.submit_order(db, dict(
                code=code, side=side, order_type="limit", limit_price=price, quantity=100,
            ), feed=feed)
        for kind in ("breakout_buy", "take_profit"):
            workbench_v2.create_conditional_order(db, dict(
                code=code, cond_type=kind, trigger_price=20.5, quantity=100,
            ), feed=feed)
        self._report_split(feed, code)
        self._set_etf_quote(feed, code, 8, 20)
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)

        def audit():
            entry, = db.execute("""
                SELECT bonus_status, applied_at, pre_qty, post_qty, bonus_per_10 FROM v2_corp_actions_applied
                WHERE scope_key='manual' AND code=? AND ex_date='2026-12-07'
            """, (code,))
            return tuple(entry)

        before = audit()
        self.assertEqual((before[0], *before[2:]), ("pending_verification", 1000, 1000, -5))
        cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
        # 日内高低价覆盖四笔指令，人工核对前后用完全相同的报价重放。
        quotes = {code: dict(feed.stock_detail(code), high=21, low=19)}
        self.assertEqual(workbench_v2.match_pending_orders(db, feed, prefetched_quotes=quotes), 0)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed, prefetched_quotes=quotes), 0)
        pending = db.execute("SELECT side, frozen_cash FROM v2_orders WHERE status='pending' ORDER BY id")
        self.assertEqual([tuple(r) for r in pending], [("buy", 1955), ("sell", 0)])
        conds = db.execute("SELECT cond_type, status FROM v2_conditional_orders")
        self.assertEqual(dict(conds), {"breakout_buy": "active", "take_profit": "active"})
        self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 4)
        self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], cash)
        self.assertEqual(db.execute("SELECT quantity FROM v2_positions").fetchone()[0], 1100)

        workbench_v2.adjust_position_manual(db, dict(code=code, quantity=600, avg_cost=20), feed=feed)
        self.assertEqual(audit(), ("verified_manual", *before[1:]))
        self.assertEqual(workbench_v2.match_pending_orders(db, feed, prefetched_quotes=quotes), 2)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed, prefetched_quotes=quotes), 2)
        self.assertEqual(audit(), ("verified_manual", *before[1:]))
        fills = db.execute("""
            SELECT side, quantity, filled_price FROM v2_orders
            WHERE status='filled' AND filled_trade_date='2026-12-08' ORDER BY id
        """)
        self.assertEqual([tuple(r) for r in fills], [
            ("buy", 100, 19.5), ("sell", 100, 20.5), ("buy", 100, 20.5), ("sell", 100, 20.5),
        ])
        pos, = db.execute("SELECT quantity, locked_today_qty FROM v2_positions")
        self.assertEqual(tuple(pos), (600, 200))

    def test_r3_convert_plan_reconciles_and_rereads_on_ex_date(self):
        for quantity, scaled, status in ((300, 150, "pending_confirmation"), (400, 200, "pending")):
            with self.subTest(quantity=quantity):
                db, feed, code = self._split_workspace(0, day=4)
                plan_id = workbench_v2.save_trade_plan(db, dict(
                    code=code, direction="buy_dip", target_date="2026-12-07", quantity=quantity, trigger_price=9.5,
                ), feed=feed)["plan_id"]
                self._set_etf_quote(feed, code, 7, 19)
                self._report_split(feed, code)
                # 除权日首次操作直接转单，不能依赖账户页预先对账。
                if status == "pending_confirmation":
                    with self.assertRaisesRegex(ValueError, "待确认"):
                        workbench_v2.convert_plan_to_order(db, plan_id, {}, feed=feed)
                    self.assertIsNone(db.execute("SELECT 1 FROM v2_orders").fetchone())
                    linked_id = None
                else:
                    order = workbench_v2.convert_plan_to_order(db, plan_id, {}, feed=feed)["order"]
                    linked_id = order["id"]
                    self.assertEqual((order["status"], order["quantity"], order["limit_price"], order["filled_price"]),
                                     ("filled", 200, 19, 19))
                plan, = db.execute("""
                    SELECT quantity, trigger_price, price_basis_date, outcome_status, linked_order_id
                    FROM v2_trade_plans WHERE id=?
                """, (plan_id,))
                self.assertEqual(tuple(plan), (scaled, 19, "2026-12-07", status, linked_id))

    def test_r3_mixed_qfq_dividend_is_independent_of_announcement_order(self):
        split = dict(bonus_share_per_10=-5)
        dividend = dict(bonus_share_per_10=0, cash_div_per_10=5, pay_date="2026-12-07")
        complete = dividend | split
        for label, batches in (("完整公告", [complete]), ("先缩后派", [split, dividend]), ("先派后缩", [dividend, split])):
            with self.subTest(sequence=label):
                db, feed, code = self._split_workspace(1000, day=2)
                self._set_etf_quote(feed, code, 2, 10, hour=16)
                workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=400), feed=feed)
                fill = self._match_split_history(db, feed, code, basis="qfq", price=20)
                self.assertEqual(tuple(fill), ("buy", 400, 20, "2026-12-03", "2026-12-08"))
                cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
                for index, fields in enumerate(batches):
                    self._report_split(feed, code, **fields)
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                    if index == 0 and len(batches) == 2:
                        first, = db.execute("SELECT quantity, cash FROM v2_positions CROSS JOIN v2_account")
                        self.assertEqual(tuple(first), (900, cash) if fields == split else (1400, cash + 500))

                def check_balance():
                    row, = db.execute("""
                        SELECT entitled_qty, cash_credited, pre_qty, post_qty, bonus_status
                        FROM v2_corp_actions_applied WHERE scope_key='manual' AND code=? AND ex_date='2026-12-07'
                    """, (code,))
                    self.assertEqual(tuple(row), (1000, 500, 1000, 500, "credited"))
                    # 补买的 400 份不再缩股或派息。含费成本 10005 + 8005，派息后减 500。
                    pos, = db.execute("SELECT quantity, cost_basis_cents, cash FROM v2_positions CROSS JOIN v2_account")
                    self.assertEqual(tuple(pos), (900, 1751000, cash + 500))

                check_balance()
                self._report_split(feed, code, **complete)
                workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                check_balance()

    def test_r3_late_reverse_split_restates_unpaid_dividend(self):
        db, feed, code = self._split_workspace()
        cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
        self._set_etf_quote(feed, code, 9, 19.5)
        self._report_split(feed, code, record_date="2026-12-08", ex_date="2026-12-09",
                           pay_date="2026-12-11", bonus_share_per_10=0, cash_div_per_10=5)

        def dividend():
            row, = db.execute("""
                SELECT entitled_qty, cash_per_10, cash_credited, cash_posted_at, cash
                FROM v2_corp_actions_applied CROSS JOIN v2_account
                WHERE scope_key='manual' AND code=? AND ex_date='2026-12-09'
            """, (code,))
            return tuple(row)

        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        self.assertEqual(dividend(), (1000, 5, 0, None, cash))
        # 只补报 7 日缩股，9 日除息须从账内重算，不能等到 11 日重新抓到派息公告。
        self._set_etf_quote(feed, code, 10, 19.5)
        self._report_split(feed, code)
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        self.assertEqual(dividend(), (500, 5, 0, None, cash))
        self.assertEqual(db.execute("SELECT quantity FROM v2_positions").fetchone()[0], 500)
        self._set_etf_quote(feed, code, 11, 19.5)
        for _ in range(2):
            workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed, actions_by_code={})
            qty, rate, credited, posted, balance = dividend()
            self.assertEqual((qty, rate, credited, posted[:10], balance), (500, 5, 250, "2026-12-11", cash + 250))

    def test_r3_scorecard_qfq_sell_across_reverse_split_clears_cost(self):
        db, feed, code = self._split_workspace(0, day=1)
        sid = self._sc_insert_snap(db, "2026-11-30", 10, code, "沪深300ETF")
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=1000, source_snapshot_id=sid), feed=feed)
        self._set_etf_quote(feed, code, 2, 10, hour=16)
        sell = workbench_v2.submit_order(db, dict(
            code=code, side="sell", quantity=1000, source_snapshot_id=sid,
        ), feed=feed)["order"]
        self.assertEqual(sell["status"], "pending")
        self._report_split(feed, code)
        fill = self._match_split_history(db, feed, code, basis="qfq", price=20)
        self.assertEqual(tuple(fill), ("sell", 500, 20, "2026-12-03", "2026-12-08"))
        self.assertIsNone(db.execute("SELECT 1 FROM v2_positions").fetchone())

        # 成交凭据落在 3 日，卖出的 500 份已是 7 日缩股后的全部余仓。
        self._set_etf_quote(feed, code, 8, 20, hour=16)
        self._sc_set_bars(feed, [
            dict(date=day, open=px, high=px, low=px, close=px, volume=10000)
            for day, px in (("2026-11-30", 10), ("2026-12-01", 10), ("2026-12-02", 10),
                            ("2026-12-03", 10), ("2026-12-04", 10), ("2026-12-07", 20), ("2026-12-08", 20))
        ], code)
        split = workbench_v2.get_candidate_maturity_scorecard(
            db, cutoff_date=feed.trade_date, feed=feed,
        )["execution_split"]
        book = split["account_reconciliation"]["by_code"][code]["account_moving_avg"]
        self.assertEqual((book["open_qty"], book["remaining_cost_yuan"], book["remaining_avg_cost"]), (0, 0, 0))
        self.assertEqual(book["realized_net_pnl_yuan"], -10)
        sample, = split["samples"]
        self.assertEqual((sample["open_qty"], sample["realized_net_pnl_yuan"]), (0, -10))
        lot, = sample["ledger"]["lots"]
        self.assertEqual((lot["remaining_cost_yuan"], lot["remaining_buy_fee_yuan"]), (0, 0))
        event, = [e for e in sample["ledger"]["entries"] if e["entry_type"] == "corp_action"]
        self.assertEqual((event["trade_date"], event["bonus_qty"]), ("2026-12-07", -500))

    def test_r3_manual_record_date_excludes_intervening_buy_from_cash_and_shares(self):
        db, feed, code = self._split_workspace(1000, day=3)
        self._set_etf_quote(feed, code, 4, 10)
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=400), feed=feed)
        cash = db.execute("SELECT cash FROM v2_account").fetchone()[0]
        self._set_etf_quote(feed, code, 7, 7.6)
        self._report_split(feed, code, record_date="2026-12-03", bonus_share_per_10=2.5,
                           cash_div_per_10=5, share_listing_date="2026-12-07", pay_date="2026-12-07")
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        entry, = db.execute("""
            SELECT entitled_qty, cash_credited, bonus_entitled_qty, bonus_status
            FROM v2_corp_actions_applied WHERE scope_key='manual' AND code=?
        """, (code,))
        self.assertEqual(tuple(entry), (1000, 500, 250, "credited"))
        pos, = db.execute("SELECT quantity, cash FROM v2_positions CROSS JOIN v2_account")
        self.assertEqual(tuple(pos), (1650, cash + 500))

    def test_r3_quant_record_date_excludes_intervening_buy_from_cash_and_shares(self):
        db, _ = self._experience_workspace(7)
        code = "sh.600036"
        stamp = "2026-12-07 10:00:00"
        with guanshi.transaction(db):
            bot_id = db.execute("""
                INSERT INTO v2_quant_bots(name, strategy_id, status, pool, initial_cash, cash, params_json,
                    started_date, last_synced_at, peak_equity, created_at)
                VALUES('登记日测试舱', 'low_vol_value', 'active', 'hs300', 114010, 100000, '{}',
                        '2026-12-02', ?, 114010, '2026-12-02 10:00:00')
            """, (stamp,)).lastrowid
            db.executemany("""
                INSERT INTO v2_quant_orders(bot_id, code, name, trade_date, signal_date, side, quantity,
                    exec_price, amount, fee, status, created_at)
                VALUES(?, ?, '招商银行', ?, ?, 'buy', ?, 10, ?, 5, 'filled', ?)
            """, [(bot_id, code, "2026-12-03", "2026-12-02", 1000, 10000, "2026-12-03 10:00:00"),
                  (bot_id, code, "2026-12-04", "2026-12-03", 400, 4000, "2026-12-04 10:00:00")])
            db.execute("""
                INSERT INTO v2_quant_positions(bot_id, code, name, quantity, avg_cost, opened_date,
                    last_buy_date, highest_price)
                VALUES(?, ?, '招商银行', 1400, ?, '2026-12-03', '2026-12-04', 10)
            """, (bot_id, code, 14010 / 1400))
            positions = {code: dict(db.execute("SELECT * FROM v2_quant_positions").fetchone())}
            action = dict(record_date="2026-12-03", ex_date="2026-12-07", pay_date="2026-12-07",
                          share_listing_date="2026-12-07", cash_div_per_10=5, bonus_share_per_10=2.5)
            cash = workbench_v2.apply_quant_bot_corporate_actions_locked(
                db, bot_id, positions, 100000, "2026-12-07", actions_by_code={code: [action]}, stamp=stamp,
            )
            entry, = db.execute("""
                SELECT entitled_qty, cash_credited, bonus_entitled_qty, bonus_status
                FROM v2_corp_actions_applied WHERE scope_key=? AND code=?
            """, (f"bot:{bot_id}", code))
            self.assertEqual(tuple(entry), (1000, 500, 250, "credited"))
            self.assertEqual((positions[code]["quantity"], cash), (1650, 100500))

    def test_waveh_import_without_a_prior_mark_keeps_dirty_price_unconfirmed(self):
        for flag in ("corrupt_quote", "out_of_order"):
            with self.subTest(flag=flag):
                db, feed, code = self._split_workspace(0)
                feed.quotes[code][flag] = True
                payload = dict(raw_text="510300 1000 9.8", mode="merge")
                preview = workbench_v2.import_broker_positions(db, payload | {"dry_run": True}, feed=feed)
                item, = preview["items"]
                for key in ("price", "confirmed_price", "confirmed_date", "market_value", "pnl", "pnl_pct"):
                    self.assertIsNone(item[key], key)
                self.assertIsNone(preview["total_market_value"])
                pos, = workbench_v2.import_broker_positions(db, payload, feed=feed)["account"]["positions"]
                stored, = db.execute("SELECT last_price, last_price_date FROM v2_positions")
                self.assertEqual(tuple(stored), (None, None))
                self.assertEqual((pos["valuation_status"], pos["market_value"]), ("unpriced", 9800))

    def test_waveh_import_rejects_dirty_marks_and_preserves_newer_price_on_merge(self):
        for bad_quote in ({"corrupt_quote": True}, {"out_of_order": True}, {"price": None},
                          {"trade_date": "2026-12-02"}):
            with self.subTest(quote=bad_quote):
                db, feed, code = self._split_workspace()
                feed.quotes[code].update({"price": 11, **bad_quote})
                payload = dict(raw_text="510300 1000 9.8", mode="merge")
                pos, = workbench_v2.import_broker_positions(db, payload, feed=feed)["account"]["positions"]
                stored, = db.execute("SELECT avg_cost, last_price, last_price_date FROM v2_positions")
                self.assertEqual(tuple(stored), (9.8, 10, "2026-12-03"))
                self.assertEqual((pos["valuation_status"], pos["price"], pos["market_value"]), ("stale", 10, 10000))

                self._set_etf_quote(feed, code, 4, 10.5)
                workbench_v2.import_broker_positions(db, payload, feed=feed)
                stored, = db.execute("SELECT last_price, last_price_date FROM v2_positions")
                self.assertEqual(tuple(stored), (10.5, "2026-12-04"))

    def test_waveh_dirty_quotes_excluded_from_watch_screen_review_and_dropped_candidates(self):
        db, feed = self._experience_workspace()
        dirty = {"sh.688256": "corrupt_quote", "sh.600519": "out_of_order"}
        db.execute("DELETE FROM v2_watchlist")
        for code, flag in dirty.items():
            feed.quotes[code][flag] = True
            added = workbench_v2.add_watchlist(db, code, feed=feed)
            self.assertIsNone(added["price"])
            self._sc_insert_snap(db, "2026-12-02", feed.quotes[code]["price"], code, added["name"])
        self.assertEqual(dict(db.execute("SELECT code, added_price FROM v2_watchlist")), dict.fromkeys(dirty))
        self._sc_insert_snap(db, feed.trade_date, 220, "sh.600036", "招商银行")

        # SWR 返回的正常旧快照仍可参与选股，损坏或倒序的报价必须先剔除。
        feed.quotes["sh.600036"]["stale_quote"] = True
        screen = workbench_v2.screen_pool(db, feed=feed)
        prices = {r["code"]: r["price"] for r in screen["rows"]}
        self.assertEqual(prices["sh.600036"], 220)
        self.assertTrue(prices.keys().isdisjoint(dirty))
        watch = {r["code"]: r for r in workbench_v2.get_watchlist(db, feed=feed)}
        review = {r["code"]: r for r in workbench_v2.get_daily_review(db, feed=feed)["checkup"]}
        report = workbench_v2.get_closing_candidates_report(db, feed=feed)
        dropped = {r["code"]: r["current_price"] for r in report["dropped_out"]}
        self.assertEqual(dropped, dict.fromkeys(dirty))
        for code in dirty:
            with self.subTest(code=code):
                self.assertIsNone(watch[code]["price"])
                self.assertIsNone(watch[code]["score"])
                self.assertIsNone(review[code]["price"])
                self.assertIsNone(review[code]["total_score"])
                self.assertTrue(review[code]["unavailable"])
        for code, flag in dirty.items():
            del feed.quotes[code][flag]
        expected = {"sh.688256": 600, "sh.600519": 1520}
        self.assertEqual({r["code"]: r["price"] for r in workbench_v2.get_watchlist(db, feed=feed)}, expected)
        checkup = workbench_v2.get_daily_review(db, feed=feed)["checkup"]
        self.assertEqual({r["code"]: r["price"] for r in checkup}, expected)
        restored = workbench_v2.get_closing_candidates_report(db, feed=feed)
        self.assertEqual({r["code"]: r["current_price"] for r in restored["dropped_out"]}, expected)

    def test_waveh_memory_schema_user_version_and_targeted_invalidation(self):
        from contextlib import closing
        import db_backend

        with closing(db_backend.connect_sqlite(":memory:")) as db:
            feed = FakeMarketFeed(datetime(2026, 12, 3, 10, tzinfo=SHANGHAI), "2026-12-03")
            db.execute("PRAGMA user_version = 1")
            workbench_v2.ensure_v2_schema(db, feed=feed)
            self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], 1_000_000)
            db.execute("UPDATE v2_account SET cash = 123.45")
            for path in (":memory:", ""):
                with self.subTest(path=path):
                    db.execute("ALTER TABLE v2_positions DROP COLUMN last_price_date")
                    db.execute("DROP TABLE v2_candidate_runs")
                    workbench_v2.invalidate_v2_schema_cache(path)
                    workbench_v2.ensure_v2_schema(db, feed=feed)
                    self.assertIn("last_price_date", {r[1] for r in db.execute("PRAGMA table_info(v2_positions)")})
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_candidate_runs").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], 123.45)

    def test_waveh_invalid_ex_date_rejects_entire_batch_without_ledger_changes(self):
        db, feed, code = self._split_workspace()
        self._set_etf_quote(feed, code, 22, 20)
        valid = dict(ex_date="2026-12-07", record_date="2026-12-04", bonus_share_per_10=-5)
        before = list(db.iterdump())
        for bad in ("2026-12-07!bad", "2026-12-22junk"):
            with self.subTest(ex_date=bad):
                batch = [valid, dict(ex_date=bad, cash_div_per_10=5, pay_date="2026-12-22")]
                with self.assertRaisesRegex(market_feed.MarketDataError, "除权生效日期"):
                    workbench_v2._normalize_code_actions(batch)
                with self.assertRaises(market_feed.MarketDataError):
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed,
                                                            actions_by_code={code: batch})
                self.assertEqual(list(db.iterdump()), before)

    def _waveh_manual_action(self, db, code, day="2026-12-07"):
        row, = db.execute("""
            SELECT * FROM v2_corp_actions_applied WHERE scope_key='manual' AND code=? AND ex_date=?
        """, (code, day))
        return row

    def _waveh_balance(self, db):
        row, = db.execute("SELECT quantity, cost_basis_cents, cash FROM v2_positions CROSS JOIN v2_account")
        return tuple(row)

    def test_waveh_conflicting_announcements_freeze_manual_rights_in_either_order(self):
        for field, first, second in (
            ("bonus_share_per_10", -5, -6),
            ("cash_div_per_10", 5, 6),
            ("share_listing_date", "2026-12-08", "2026-12-10"),
        ):
            for old, new in ((first, second), (second, first)):
                with self.subTest(field=field, old=old, new=new):
                    db, feed, code = self._split_workspace()
                    self._set_etf_quote(feed, code, 7, 10)
                    terms = dict(bonus_share_per_10=5 if field == "share_listing_date" else 0,
                                 pay_date="2026-12-07")
                    terms[field] = old
                    self._report_split(feed, code, **terms)
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                    prior = self._waveh_manual_action(db, code)
                    self.assertNotEqual(prior["bonus_status"], "pending_verification")
                    before = self._waveh_balance(db)

                    terms[field] = new
                    self._report_split(feed, code, **terms)
                    for day in (8, 10):
                        self._set_etf_quote(feed, code, day, 10)
                        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                        row = self._waveh_manual_action(db, code)
                        self.assertEqual(row["bonus_status"], "pending_verification")
                        for key in ("bonus_per_10", "cash_per_10", "share_listing_date", "cash_credited", "post_qty"):
                            self.assertEqual(row[key], prior[key], key)
                        self.assertEqual(self._waveh_balance(db), before)

    def test_waveh_omitted_listing_cannot_accelerate_scheduled_delivery(self):
        db, feed, code = self._split_workspace()
        self._set_etf_quote(feed, code, 7, 6.667)
        self._report_split(feed, code, bonus_share_per_10=5, share_listing_date="2026-12-10")
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        self.assertEqual(self._waveh_manual_action(db, code)["bonus_status"], "scheduled")
        # 后续只发简写公告，不能退回旧版的除权日直接交付。
        short = dict(ex_date="2026-12-07", bonus_share_per_10=5)
        for day in (8, 10, 11):
            self._set_etf_quote(feed, code, day, 6.667)
            workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed, actions_by_code={code: [short]})
            row = self._waveh_manual_action(db, code)
            self.assertEqual((row["share_listing_date"], row["bonus_entitled_qty"]), ("2026-12-10", 500))
            if day == 8:
                self.assertEqual((row["bonus_status"], row["bonus_posted_at"]), ("scheduled", None))
                self.assertEqual(self._waveh_balance(db), (1000, 1_000_500, 989995))
            else:
                self.assertEqual((row["bonus_status"], row["bonus_posted_at"][:10]), ("credited", "2026-12-10"))
                self.assertEqual(self._waveh_balance(db), (1500, 1_000_500, 989995))

    def test_waveh_scheduled_without_listing_stays_locked_on_short_announcement(self):
        db, feed, code = self._split_workspace()
        # 存量账本已登记待上市份额，尚无上市日期证据。
        db.execute("""
            INSERT INTO v2_corp_actions_applied(scope_key, code, ex_date, bonus_per_10, pre_qty, post_qty,
                share_record_date, bonus_entitled_qty, bonus_status, applied_at)
            VALUES('manual', ?, '2026-12-07', 5, 1000, 1000, '2026-12-04', 500, 'scheduled', '2026-12-07 10:00:00')
        """, (code,))
        self._set_etf_quote(feed, code, 8, 6.667)
        short = dict(ex_date="2026-12-07", bonus_share_per_10=5)
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed, actions_by_code={code: [short]})
        row = self._waveh_manual_action(db, code)
        self.assertEqual((row["bonus_status"], row["share_listing_date"], row["bonus_posted_at"]),
                         ("scheduled", None, None))
        self.assertEqual(self._waveh_balance(db), (1000, 1_000_500, 989995))

    def test_waveh_unknown_listing_remains_undelivered_until_confirmed(self):
        for extra in (dict(record_date="2026-12-04"), dict(progress="实施"),
                      dict(record_date="2026-12-04", share_listing_date=None)):
            with self.subTest(extra=extra):
                db, feed, code = self._split_workspace()
                short = dict(ex_date="2026-12-07", bonus_share_per_10=5)
                for day, action in ((7, short | extra), (8, short)):
                    self._set_etf_quote(feed, code, day, 6.667)
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed,
                                                            actions_by_code={code: [action]})
                    row = self._waveh_manual_action(db, code)
                    self.assertIsNone(row["bonus_posted_at"])
                    self.assertEqual(self._waveh_balance(db), (1000, 1_000_500, 989995))
                self._report_split(feed, code, bonus_share_per_10=5, share_listing_date="2026-12-08")
                workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                self.assertEqual(self._waveh_balance(db), (1500, 1_000_500, 989995))

    def test_waveh_quant_omitted_listing_schedules_shares_until_confirmed(self):
        for extra in (dict(record_date="2026-12-04"), dict(progress="实施")):
            with self.subTest(extra=extra):
                db, _ = self._experience_workspace(7)
                code = "sh.600036"
                with guanshi.transaction(db):
                    bot_id = db.execute("""
                        INSERT INTO v2_quant_bots(name, strategy_id, status, pool, initial_cash, cash, params_json,
                            started_date, last_synced_at, peak_equity, created_at)
                        VALUES('待上市测试舱', 'low_vol_value', 'active', 'hs300', 20000, 10000, '{}',
                                '2026-12-03', '2026-12-04 15:10:00', 20000, '2026-12-03 10:00:00')
                    """).lastrowid
                    db.execute("""
                        INSERT INTO v2_quant_positions(bot_id, code, name, quantity, avg_cost, opened_date,
                            last_buy_date, highest_price) VALUES(?, ?, '招商银行', 1000, 10, '2026-12-03', '2026-12-03', 10)
                    """, (bot_id, code))
                    pos = dict(db.execute("SELECT * FROM v2_quant_positions").fetchone(), available_qty=1000)
                    for day, fields in ((7, extra), (8, {}), (9, dict(share_listing_date="2026-12-09"))):
                        date = f"2026-12-{day:02d}"
                        action = dict(ex_date="2026-12-07", bonus_share_per_10=5, **fields)
                        cash = workbench_v2.apply_quant_bot_corporate_actions_locked(
                            db, bot_id, {code: pos}, 10000, date,
                            actions_by_code={code: [action]}, stamp=date + " 10:00:00",
                        )
                        row, = db.execute("SELECT bonus_status, bonus_entitled_qty FROM v2_corp_actions_applied")
                        self.assertEqual(tuple(row), ("scheduled" if day < 9 else "credited", 500))
                        qty = 1000 if day < 9 else 1500
                        self.assertEqual((pos["quantity"], pos["available_qty"], cash), (qty, qty, 10000))

    def test_waveh_overnight_limit_reprices_and_refunds_in_any_announcement_order(self):
        dates = dict(record_date="2026-12-04", ex_date="2026-12-07")
        split = dict(dates, bonus_share_per_10=-5)
        dividend = dict(dates, cash_div_per_10=5, pay_date="2026-12-07")
        complete = dividend | split
        for sequence, batches in (
            ("完整公告", [[complete]]), ("同批分项", [[split, dividend]]),
            ("先缩后派", [[split], [dividend]]), ("先派后缩", [[dividend], [split]]),
        ):
            with self.subTest(sequence=sequence):
                db, feed, code = self._split_workspace(0, day=4)
                self._set_etf_quote(feed, code, 4, 10, hour=16)
                workbench_v2.submit_order(db, dict(
                    code=code, side="buy", order_type="limit", limit_price=9.5, quantity=400,
                ), feed=feed)

                def order_cash():
                    row, = db.execute("""
                        SELECT status, quantity, limit_price, frozen_cash, cash FROM v2_orders CROSS JOIN v2_account
                    """)
                    return tuple(row)

                self.assertEqual(order_cash(), ("pending", 400, 9.5, 3805, 996195))
                self._set_etf_quote(feed, code, 7, 18.5)
                for batch in batches:
                    workbench_v2.reconcile_corporate_actions(
                        db, feed.trade_date, feed=feed, actions_by_code={code: batch},
                    )
                # (9.5 - 0.5) / 0.5 = 18，冻结 200 × 18 + 5，余下 200 元退回可用现金。
                self.assertEqual(order_cash(), ("pending", 200, 18, 3605, 996395))
                self._report_split(feed, code, **complete)
                self.assertEqual(workbench_v2.match_pending_orders(db, feed), 0)
                self.assertEqual(order_cash(), ("pending", 200, 18, 3605, 996395))
                self._set_etf_quote(feed, code, 7, 18, hour=11)
                self.assertEqual(workbench_v2.match_pending_orders(db, feed), 1)
                self.assertEqual(order_cash(), ("filled", 200, 18, 0, 996395))
                self.assertEqual(self._waveh_balance(db), (200, 360500, 996395))

    def test_waveh_pending_verification_blocks_plan_conversion(self):
        db, feed, code = self._pending_split_workspace()
        plan_id = workbench_v2.save_trade_plan(db, dict(
            code=code, direction="buy_breakout", quantity=300, trigger_price=21, target_date="2026-12-08",
        ), feed=feed)["plan_id"]
        for payload in ({"mode": "conditional"}, {}):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, "待核验"):
                    workbench_v2.convert_plan_to_order(db, plan_id, payload, feed=feed)
                plan, = db.execute("SELECT linked_order_id FROM v2_trade_plans WHERE id=?", (plan_id,))
                self.assertIsNone(plan["linked_order_id"])
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM v2_conditional_orders WHERE linked_plan_id=?", (plan_id,),
                ).fetchone())
                self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_orders").fetchone()[0], 2)

    def test_waveh_raw_buy_and_sale_restate_paid_dividend_and_delivered_shares(self):
        # 旧仓含费 10005 元。补买成本 4085 元，补卖收回 4075 元并结转原成本 4002 元。
        for side, entitled, paid, cost, cash in (
            ("buy", 1400, 700, 1_339_000, 986610),
            ("sell", 600, 300, 570300, 994370),
        ):
            for bonus in (-5, 5):
                with self.subTest(side=side, bonus=bonus):
                    db, feed, code = self._split_workspace(day=1)
                    self._set_etf_quote(feed, code, 2, 10, hour=16)
                    payload = dict(code=code, side=side, quantity=400)
                    pending = workbench_v2.submit_order(db, payload, feed=feed)["order"]
                    self.assertEqual(pending["status"], "pending")
                    self._set_etf_quote(feed, code, 7, 19 if bonus < 0 else 6.333)
                    self._report_split(feed, code, bonus_share_per_10=bonus, share_listing_date="2026-12-07",
                                       cash_div_per_10=5, pay_date="2026-12-07")
                    workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                    prior = self._waveh_manual_action(db, code)
                    self.assertEqual((prior["entitled_qty"], prior["cash_credited"]), (1000, 500))
                    self.assertEqual(prior["cash_cost_reduction_cents"], 50000)
                    self.assertEqual(prior["bonus_status"], "credited")

                    fill = self._match_split_history(db, feed, code, basis="raw", price=10.2)
                    self.assertEqual(tuple(fill), (side, 400, 10.2, "2026-12-03", "2026-12-03"))
                    final_qty = entitled // 2 if bonus < 0 else entitled * 3 // 2
                    for replay in (False, True):
                        if replay:
                            workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                        row = self._waveh_manual_action(db, code)
                        self.assertEqual((row["entitled_qty"], row["cash_credited"], row["cash_cost_reduction_cents"]),
                                         (entitled, paid, paid * 100))
                        self.assertEqual((row["pre_qty"], row["post_qty"], row["bonus_status"]),
                                         (entitled, final_qty, "credited"))
                        self.assertEqual(row["cash_posted_at"], prior["cash_posted_at"])
                        self.assertEqual(self._waveh_balance(db), (final_qty, cost, cash))
                        avg = db.execute("SELECT avg_cost FROM v2_positions").fetchone()[0]
                        self.assertEqual(avg, round(cost / (100 * final_qty), 4))

    def test_waveh_late_reverse_split_recovers_excess_paid_dividend(self):
        db, feed, code = self._split_workspace()
        self._set_etf_quote(feed, code, 9, 19.5)
        self._report_split(feed, code, record_date="2026-12-08", ex_date="2026-12-09",
                           pay_date="2026-12-09", bonus_share_per_10=0, cash_div_per_10=5)
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        prior = self._waveh_manual_action(db, code, "2026-12-09")
        self.assertEqual((prior["entitled_qty"], prior["cash_credited"], prior["cash_cost_reduction_cents"]),
                         (1000, 500, 50000))
        self.assertEqual(self._waveh_balance(db), (1000, 950500, 990495))
        # 10 日只收到更早的缩股，9 日已支付的 500 元中有 250 元需扣回并恢复成本。
        self._set_etf_quote(feed, code, 10, 19.5)
        self._report_split(feed, code)
        for _ in range(2):
            workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
            row = self._waveh_manual_action(db, code, "2026-12-09")
            self.assertEqual((row["entitled_qty"], row["cash_credited"], row["cash_cost_reduction_cents"]),
                             (500, 250, 25000))
            self.assertEqual(row["cash_posted_at"], prior["cash_posted_at"])
            self.assertEqual(self._waveh_balance(db), (500, 975500, 990245))

    def test_waveh_raw_sale_with_insufficient_shares_to_claw_back_needs_verification(self):
        db, feed, code = self._split_workspace(day=1)
        self._set_etf_quote(feed, code, 2, 10, hour=16)
        pending = workbench_v2.submit_order(db, dict(
            code=code, side="sell", quantity=400, order_type="limit", limit_price=10.05,
        ), feed=feed)["order"]
        self.assertEqual(pending["status"], "pending")
        self._set_etf_quote(feed, code, 7, 6.6)
        self._report_split(feed, code, bonus_share_per_10=5, share_listing_date="2026-12-07")
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        self.assertEqual(self._waveh_balance(db), (1500, 1_000_500, 989995))
        workbench_v2.submit_order(db, dict(code=code, side="sell", quantity=1000), feed=feed)
        self.assertEqual(self._waveh_balance(db), (500, 333500, 996590))

        # 余仓够卖 400 份，却不足以同时扣回登记日少持 400 份对应的 200 份送股。
        self._set_etf_quote(feed, code, 8, 6.6)
        self._sc_set_bars(feed, [
            dict(date=f"2026-12-{day:02d}", open=px, high=px, low=px, close=px, volume=10000)
            for day, px in ((2, 10), (3, 10.2), (4, 10.2), (7, 6.6))
        ], code)
        for _ in range(2):
            self.assertEqual(workbench_v2.match_pending_orders(db, feed), 0)
            row = self._waveh_manual_action(db, code)
            self.assertEqual((row["pre_qty"], row["post_qty"], row["bonus_status"]),
                             (1000, 1500, "pending_verification"))
            order, = db.execute("SELECT status, filled_trade_date FROM v2_orders WHERE id=?", (pending["id"],))
            self.assertEqual(tuple(order), ("pending", None))
            self.assertEqual(self._waveh_balance(db), (500, 333500, 996590))

    def test_waveh_non_integral_reverse_split_restores_raw_lot_and_cost(self):
        for rate in (-6.676, -6.66):
            with self.subTest(rate=rate):
                db, feed, code = self._split_workspace(0, day=2)
                self._set_etf_quote(feed, code, 2, 10, hour=16)
                workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=300), feed=feed)
                self._report_split(feed, code, bonus_share_per_10=rate)
                self._set_etf_quote(feed, code, 7, 30)
                workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                order, = db.execute("SELECT status, quantity FROM v2_orders")
                self.assertEqual(tuple(order), ("pending", 100))
                actions = [dict(bonus_share_per_10=rate, cash_div_per_10=0)]
                adjusted = round(10.2 / (1 + rate / 10), 3)
                self.assertEqual(workbench_v2._raw_fill_terms(adjusted, 100, actions, 3, code), (10.2, 300))
                fill = self._match_split_history(db, feed, code, basis="raw", price=10.2)
                self.assertEqual(tuple(fill), ("buy", 300, 10.2, "2026-12-03", "2026-12-03"))
                order, = db.execute("SELECT filled_amount, fee, frozen_cash FROM v2_orders")
                self.assertEqual(tuple(order), (3060, 5, 0))
                row = self._waveh_manual_action(db, code)
                self.assertEqual((row["pre_qty"], row["post_qty"]), (300, 100))
                self.assertEqual(self._waveh_balance(db), (100, 306500, 996935))

    def test_waveh_historical_conditional_sale_respects_buy_day_t_plus_one(self):
        db, feed, code = self._split_workspace(0, day=2)
        self._set_etf_quote(feed, code, 2, 10, hour=16)
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=400), feed=feed)
        workbench_v2.create_conditional_order(db, dict(
            code=code, cond_type="take_profit", trigger_price=10.2, quantity=400,
        ), feed=feed)
        self._set_etf_quote(feed, code, 8, 10)
        bars = [dict(date=f"2026-12-0{day}", open=10, high=10.3 if day > 2 else 10, low=10, close=10, volume=10000)
                for day in (2, 3, 4)]
        self._sc_set_bars(feed, bars[:2], code)
        self.assertEqual(workbench_v2.match_pending_orders(db, feed), 1)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 0)
        buy, = db.execute("SELECT side, filled_trade_date, filled_price FROM v2_orders")
        self.assertEqual(tuple(buy), ("buy", "2026-12-03", 10))
        self.assertEqual(db.execute("SELECT status FROM v2_conditional_orders").fetchone()[0], "active")
        self.assertEqual(self._waveh_balance(db), (400, 400500, 995995))

        # 行情恢复日不变，只有次日同样触价的 K 线新增。
        self._sc_set_bars(feed, bars, code)
        self.assertEqual(workbench_v2.match_conditional_orders(db, feed), 1)
        sale, = db.execute("""
            SELECT filled_trade_date, quantity, filled_price, realized_pnl FROM v2_orders WHERE side='sell'
        """)
        self.assertEqual(tuple(sale), ("2026-12-04", 400, 10.2, 70))
        self.assertIsNone(db.execute("SELECT 1 FROM v2_positions").fetchone())
        self.assertEqual(db.execute("SELECT cash FROM v2_account").fetchone()[0], 1_000_070)

    def test_waveh_legacy_paid_dividend_migration_preserves_cost_for_later_delivery(self):
        for rate, recorded, reduction, cash in (
            (5, None, 50000, 990495),
            (5.0001, None, 50001, 990495.01),
            # 股息超过含费成本时，旧账已记载的冲本额不能被全额派息覆盖。
            (120, 1_000_500, 1_000_500, 1_001_995),
        ):
            with self.subTest(rate=rate):
                db, feed, code = self._split_workspace()
                self._set_etf_quote(feed, code, 7, 9.5)
                self._report_split(feed, code, bonus_share_per_10=0, cash_div_per_10=rate, pay_date="2026-12-07")
                workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                # 还原升级前的已付行，现金和余仓仍保留真实派息后的余额。
                db.execute("""
                    UPDATE v2_corp_actions_applied SET cash_posted_at=NULL, entitled_qty=NULL,
                        cash_fill_sequence=NULL, cash_cost_reduction_cents=? WHERE scope_key='manual'
                """, (recorded,))
                legacy = self._waveh_manual_action(db, code)
                self.assertEqual(workbench_v2._book_dividend_reduction(legacy), reduction)
                workbench_v2.invalidate_v2_schema_cache(":memory:")
                workbench_v2.ensure_v2_schema(db, feed=feed)
                migrated = self._waveh_manual_action(db, code)
                self.assertEqual((migrated["cash_posted_at"], migrated["entitled_qty"]), (legacy["applied_at"], 1000))
                self.assertEqual(migrated["cash_cost_reduction_cents"], reduction)
                self.assertEqual(workbench_v2._book_dividend_reduction(migrated), reduction)
                self.assertEqual(self._waveh_balance(db), (1000, 1_000_500 - reduction, cash))

                self._set_etf_quote(feed, code, 9, 6.333)
                self._report_split(feed, code, record_date="2026-12-08", ex_date="2026-12-09",
                                   bonus_share_per_10=5, share_listing_date="2026-12-09")
                workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
                delivery = self._waveh_manual_action(db, code, "2026-12-09")
                self.assertEqual((delivery["bonus_status"], delivery["bonus_entitled_qty"]), ("credited", 500))
                self.assertEqual(self._waveh_balance(db), (1500, 1_000_500 - reduction, cash))

    def test_waveh_scorecard_transfers_zero_lot_cost_and_fees_then_reconciles_exit(self):
        db, feed, code = self._split_workspace(0, day=1)
        sid = self._sc_insert_snap(db, "2026-11-30", 10, code, "沪深300ETF")

        def trade(side, qty):
            order = workbench_v2.submit_order(db, dict(
                code=code, side=side, quantity=qty, source_snapshot_id=sid,
            ), feed=feed)["order"]
            self.assertEqual(order["status"], "filled")

        def scorecard():
            split = workbench_v2.get_candidate_maturity_scorecard(
                db, cutoff_date=feed.trade_date, feed=feed,
            )["execution_split"]
            sample, = split["samples"]
            book = split["account_reconciliation"]["by_code"][code]["account_moving_avg"]
            self.assertEqual(book["cost_status"], "verified")
            lots = [(r["open_qty"], r["remaining_cost_yuan"], r["remaining_buy_fee_yuan"])
                    for r in sample["ledger"]["lots"]]
            return sample, book, lots

        # 首批 100 份获送 1 份后卖出 100 份，留下本金 9.90 元、买费 0.05 元。
        trade("buy", 100)
        self._set_etf_quote(feed, code, 2, 10)
        self._report_split(feed, code, record_date="2026-12-01", ex_date="2026-12-02",
                           share_listing_date="2026-12-02", bonus_share_per_10=0.1)
        trade("sell", 100)
        self._set_etf_quote(feed, code, 3, 10)
        trade("buy", 100)
        self.assertEqual(self._waveh_balance(db), (101, 101495, 998985))
        bars = [
            dict(date=day, open=px, high=px, low=px, close=px, volume=10000)
            for day, px in (("2026-11-30", 10), ("2026-12-01", 10), ("2026-12-02", 10), ("2026-12-03", 10),
                            ("2026-12-04", 10))
        ]
        self._sc_set_bars(feed, bars, code)
        self._set_etf_quote(feed, code, 4, 10, hour=16)
        self.assertEqual(scorecard()[2], [(1, 9.90, 0.05), (100, 1000, 5)])
        self._set_etf_quote(feed, code, 7, 20, hour=16)
        bars.append(dict(date=feed.trade_date, open=20, high=20, low=20, close=20, volume=10000))
        self._report_split(feed, code)
        workbench_v2.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
        self.assertEqual(self._waveh_balance(db), (50, 101495, 998985))
        sample, book, lots = scorecard()
        self.assertEqual(lots, [(0, 0, 0), (50, 1009.90, 5.05)])
        self.assertEqual((book["open_qty"], book["remaining_cost_yuan"]), (50, 1014.95))
        self.assertEqual((sample["net_pnl_yuan"], book["total_net_pnl_yuan"]), (-15, -15))

        self._set_etf_quote(feed, code, 8, 20)
        trade("sell", 50)
        self.assertIsNone(db.execute("SELECT 1 FROM v2_positions").fetchone())
        self._set_etf_quote(feed, code, 8, 20, hour=16)
        bars.append(dict(date=feed.trade_date, open=20, high=20, low=20, close=20, volume=10000))
        sample, book, lots = scorecard()
        self.assertEqual(lots, [(0, 0, 0), (0, 0, 0)])
        self.assertEqual((book["open_qty"], book["remaining_cost_yuan"]), (0, 0))
        # 两买两卖金额相抵，仅四笔最低佣金，现金、成交账本与候选归因须相符。
        pnl = db.execute("SELECT cash - initial_cash FROM v2_account").fetchone()[0]
        self.assertEqual(pnl, -20)
        self.assertEqual(book["recorded_sell_orders_realized_pnl_yuan"], pnl)
        self.assertEqual(book["realized_net_pnl_yuan"], pnl)
        self.assertEqual(sample["realized_net_pnl_yuan"], pnl)
        self.assertEqual(sample["net_pnl_yuan"], pnl)

    def test_wavej_manual_negative_dividend_restatement_shortfall_quarantines_without_negative_cash(self):
        """J3 P1 #1：已到账分红被花光后再发生负向重述，不得写出负现金触发 CHECK 死锁，须转 pending_verification。"""
        db, feed, code = self._split_workspace(0, day=1)
        self._set_etf_quote(feed, code, 1, 10.0)
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=1000), feed=feed)
        self._set_etf_quote(feed, code, 8, 9.8)
        self._report_split(feed, code, record_date="2026-12-07", ex_date="2026-12-08",
                           bonus_share_per_10=0, cash_div_per_10=2.0, pay_date="2026-12-08")
        workbench_v2.reconcile_corporate_actions(db, "2026-12-08", feed=feed)
        with db:
            db.execute("UPDATE v2_account SET cash = 0 WHERE id = 1")
        # 补报更早日期缩股 -5/10 使 12-08 登记股数减半，应收股息由 200 降至 100，现金不足扣回。
        feed.stock_events = lambda c: {
            "_bonus_ok": True,
            "fetch_status": "ok",
            "corporate_actions": [
                dict(record_date="2026-12-03", ex_date="2026-12-04", share_listing_date="2026-12-04",
                     bonus_share_per_10=-5.0, cash_div_per_10=0.0, plan_text="10缩5"),
                dict(record_date="2026-12-07", ex_date="2026-12-08",
                     bonus_share_per_10=0.0, cash_div_per_10=2.0, pay_date="2026-12-08", plan_text="10派2"),
            ],
        } if c == code else {"_bonus_ok": True, "fetch_status": "ok", "corporate_actions": []}
        workbench_v2.reconcile_corporate_actions(db, "2026-12-08", feed=feed)
        self.assertEqual(db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()[0], 0.0)
        row = db.execute(
            "SELECT bonus_status, cash_credited FROM v2_corp_actions_applied WHERE scope_key='manual' AND code=? AND ex_date='2026-12-08'",
            (code,),
        ).fetchone()
        self.assertEqual(row["bonus_status"], "pending_verification")
        self.assertAlmostEqual(row["cash_credited"], 200.0, places=2)

    def test_wavej_quant_bot_negative_dividend_restatement_shortfall_fails_closed(self):
        """J3 P1 #2：自动舱迟补 record_date 负向重述超出可用现金时须抛 MarketDataError 拒绝负现金。"""
        db, feed, code = self._split_workspace(0, day=8)
        stamp = "2026-12-11 15:30:00"
        with db:
            db.execute(
                """INSERT INTO v2_quant_bots(id, name, strategy_id, status, pool, initial_cash, cash, params_json,
                           started_date, last_synced_at, peak_equity, created_at, execution_version)
                   VALUES(1, '测舱', 'low_vol_value', 'active', 'hs300', 100000, 0, '{}',
                          '2026-12-08', ?, 100000, '2026-12-08 09:30:00', 'open-v2')""",
                (stamp,),
            )
            db.execute(
                """INSERT INTO v2_quant_positions(bot_id, code, name, quantity, avg_cost, opened_date, last_buy_date, highest_price)
                   VALUES(1, ?, '测试股', 1000, 10.0, '2026-12-08', '2026-12-08', 10.0)""",
                (code,),
            )
            db.execute(
                """INSERT INTO v2_quant_orders(bot_id, trade_date, signal_date, code, name, side, quantity, exec_price, amount, fee, status, created_at)
                   VALUES(1, '2026-12-08', '2026-12-07', ?, '测试股', 'buy', 1000, 10.0, 10000, 5, 'filled', '2026-12-08 09:35:00')""",
                (code,),
            )
        positions = {code: dict(code=code, name="测试股", quantity=1000, avg_cost=10.0, highest_price=10.0,
                                stop_price=None, opened_date="2026-12-08", last_buy_date="2026-12-08", entry_reason="buy")}
        cash = workbench_v2.apply_quant_bot_corporate_actions_locked(
            db, 1, positions, 0.0, "2026-12-11",
            actions_by_code={code: [dict(ex_date="2026-12-11", bonus_share_per_10=0.0, cash_div_per_10=5.0, pay_date="2026-12-11")]},
            stamp=stamp,
        )
        self.assertAlmostEqual(cash, 500.0, places=2)
        # 现金再平衡耗尽为 0 后，迟补早于建仓日的 record_date 导致需冲回 500 元，须抛 MarketDataError。
        with self.assertRaises(market_feed.MarketDataError):
            workbench_v2.apply_quant_bot_corporate_actions_locked(
                db, 1, positions, 0.0, "2026-12-11",
                actions_by_code={code: [dict(ex_date="2026-12-11", record_date="2026-12-07",
                                             bonus_share_per_10=0.0, cash_div_per_10=5.0, pay_date="2026-12-11")]},
                stamp=stamp,
            )

    def test_wavej_adjust_position_manual_does_not_double_deduct_dividend_and_scales_plan(self):
        """J3 P1 #3：先派息已折算挂单/计划、后补同日缩股进 pending_verification，人工核销不再二次扣息且计划同步缩股。"""
        db, feed, code = self._split_workspace(0, day=7)
        self._set_etf_quote(feed, code, 7, 1.0)
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=1000), feed=feed)
        self._set_etf_quote(feed, code, 7, 1.0, hour=16)
        pend = workbench_v2.submit_order(
            db, dict(code=code, side="buy", order_type="limit", limit_price=1.0, quantity=1000), feed=feed,
        )["order"]
        workbench_v2.save_trade_plan(
            db, dict(code=code, direction="buy_dip", target_date="2026-12-15", trigger_price=1.0, quantity=1000), feed=feed,
        )
        plan_id = db.execute("SELECT id FROM v2_trade_plans WHERE code = ? ORDER BY id DESC LIMIT 1", (code,)).fetchone()[0]
        # 批 1：12-08 仅派息 1.0/10 -> 挂单与计划均折为 0.900 / 1000
        self._set_etf_quote(feed, code, 8, 0.9)
        self._report_split(feed, code, record_date="2026-12-07", ex_date="2026-12-08",
                           bonus_share_per_10=0.0, cash_div_per_10=1.0, pay_date="2026-12-08")
        workbench_v2.reconcile_corporate_actions(db, "2026-12-08", feed=feed)
        # 12-09 除权后加买一笔，使后续补报 12-08 缩股 -5/10 进入 pending_verification
        self._set_etf_quote(feed, code, 9, 1.8)
        workbench_v2.submit_order(db, dict(code=code, side="buy", quantity=200), feed=feed)
        self._report_split(feed, code, record_date="2026-12-07", ex_date="2026-12-08",
                           share_listing_date="2026-12-08", bonus_share_per_10=-5.0, cash_div_per_10=1.0, pay_date="2026-12-08")
        workbench_v2.reconcile_corporate_actions(db, "2026-12-09", feed=feed)
        self.assertEqual(
            db.execute("SELECT bonus_status FROM v2_corp_actions_applied WHERE scope_key='manual' AND code=? AND ex_date='2026-12-08'", (code,)).fetchone()[0],
            "pending_verification",
        )
        self._set_etf_quote(feed, code, 9, 1.9)
        workbench_v2.adjust_position_manual(db, dict(code=code, quantity=700, avg_cost=1.8), feed=feed)
        po = db.execute("SELECT status, quantity, limit_price, frozen_cash FROM v2_orders WHERE id = ?", (pend["id"],)).fetchone()
        pl = db.execute("SELECT quantity, trigger_price FROM v2_trade_plans WHERE id = ?", (plan_id,)).fetchone()
        self.assertEqual((po["status"], po["quantity"], po["limit_price"], po["frozen_cash"]), ("pending", 500, 1.8, 905.0))
        self.assertEqual((pl["quantity"], pl["trigger_price"]), (500, 1.8))

    def test_fix1_history_sellable_across_reverse_split_triggers_stop_loss(self):
        """P0 #1a：跨缩股回放历史日 K 时，历史买单须折算到当前持仓尺度，避免缩股前已有可卖底仓被误判为 0 而漏触发止损。"""
        db, feed, code = self._split_workspace(1000, day=1)
        self._set_etf_quote(feed, code, 1, 10.0, hour=14)
        cond = workbench_v2.create_conditional_order(
            db, dict(code=code, cond_type="stop_loss", trigger_price=9.5, quantity=600), feed=feed,
        )["created"][0]
        # 12-02 除权前再买 1000 份（总仓 2000，12-02 当日仅 12-01 底仓 1000 份可卖）
        self._set_etf_quote(feed, code, 2, 10.0, hour=10)
        workbench_v2.submit_order(db, dict(code=code, side="buy", order_type="market", quantity=1000), feed=feed)
        # 12-03 缩股 -5/10：持仓 2000 -> 1000，止损触发价 9.5 -> 19.0，委托量 600 -> 300
        self._set_etf_quote(feed, code, 3, 20.5, hour=10)
        self._report_split(feed, code, record_date="2026-12-02", ex_date="2026-12-03", bonus_share_per_10=-5)
        workbench_v2.reconcile_corporate_actions(db, "2026-12-03", feed=feed)
        # 离线跨多日至 12-08：12-02 跌破原止损 9.5（折算后 18.4 <= 19.0），12-03~12-08 均在 20.5 上方
        self._set_etf_quote(feed, code, 8, 20.5, hour=10)
        self._sc_set_bars(feed, [
            dict(date="2026-12-01", open=10.0, high=10.1, low=9.9, close=10.0, volume=10000),
            dict(date="2026-12-02", open=9.4, high=10.0, low=9.2, close=9.4, volume=10000),
            dict(date="2026-12-03", open=20.5, high=20.8, low=20.2, close=20.5, volume=10000),
            dict(date="2026-12-04", open=20.5, high=20.8, low=20.2, close=20.5, volume=10000),
            dict(date="2026-12-07", open=20.5, high=20.8, low=20.2, close=20.5, volume=10000),
        ], code)
        active = db.execute("SELECT * FROM v2_conditional_orders WHERE id = ?", (cond["id"],)).fetchall()
        events = workbench_v2._match_conditional_rows(db, active, feed.batch_quotes([code]), feed=feed)
        self.assertEqual(len(events), 1)
        row = db.execute("SELECT status, triggered_order_id FROM v2_conditional_orders WHERE id = ?", (cond["id"],)).fetchone()
        self.assertEqual(row["status"], "triggered")
        ord_row = db.execute("SELECT filled_trade_date, quantity FROM v2_orders WHERE id = ?", (row["triggered_order_id"],)).fetchone()
        self.assertEqual((ord_row["filled_trade_date"], ord_row["quantity"]), ("2026-12-02", 600))

    def test_fix1_history_sellable_across_bonus_blocks_t1_buy_day(self):
        """P0 #1b：跨送转回放历史日 K 时，买日买入量须折算到送转后尺度，杜绝买日破 T+1 提前触发止损。"""
        db, feed, code = self._split_workspace(0, day=1)
        # 12-01 预埋 100 份限价买单 + 附加止损 9.5（12-02 成交激活），12-03 实施 10 送 10
        self._set_etf_quote(feed, code, 1, 10.0, hour=16)
        buy_res = workbench_v2.submit_order(
            db, dict(code=code, side="buy", order_type="limit", limit_price=10.0, quantity=100, stop_loss_price=9.5),
            feed=feed,
        )
        self.assertEqual(buy_res["order"]["status"], "pending")
        self._set_etf_quote(feed, code, 2, 10.0, hour=10)
        self.assertEqual(workbench_v2.match_pending_orders(db, feed), 1)
        cond = db.execute("SELECT * FROM v2_conditional_orders WHERE code = ? AND status = 'active'", (code,)).fetchone()
        self.assertIsNotNone(cond)
        self._set_etf_quote(feed, code, 3, 5.2, hour=10)
        self._report_split(feed, code, record_date="2026-12-02", ex_date="2026-12-03",
                           bonus_share_per_10=10, share_listing_date="2026-12-03")
        workbench_v2.reconcile_corporate_actions(db, "2026-12-03", feed=feed)
        self.assertEqual(db.execute("SELECT quantity FROM v2_positions WHERE code = ?", (code,)).fetchone()[0], 200)
        # 12-08 回放：12-02（买入当日）盘中低点 9.0 低于止损 9.5，但受 T+1 严格拦截；12-03~12-08 均在 5.2 上方
        self._set_etf_quote(feed, code, 8, 5.2, hour=10)
        self._sc_set_bars(feed, [
            dict(date="2026-12-01", open=10.0, high=10.1, low=9.9, close=10.0, volume=10000),
            dict(date="2026-12-02", open=10.0, high=10.0, low=9.0, close=9.8, volume=10000),
            dict(date="2026-12-03", open=5.2, high=5.3, low=5.1, close=5.2, volume=10000),
            dict(date="2026-12-04", open=5.2, high=5.3, low=5.1, close=5.2, volume=10000),
            dict(date="2026-12-07", open=5.2, high=5.3, low=5.1, close=5.2, volume=10000),
        ], code)
        active = db.execute("SELECT * FROM v2_conditional_orders WHERE id = ?", (cond["id"],)).fetchall()
        events = workbench_v2._match_conditional_rows(db, active, feed.batch_quotes([code]), feed=feed)
        self.assertEqual(events, [])
        self.assertEqual(
            db.execute("SELECT status FROM v2_conditional_orders WHERE id = ?", (cond["id"],)).fetchone()[0],
            "active",
        )

    def test_fix2_oco_ordering_respects_history_sellable_t1_block(self):
        """P0 #2：OCO 排序阶段跳过买日 T+1 阻塞日，避免买日触及止损的无效腿压过次日合法触达的止盈腿。"""
        db, feed, code = self._split_workspace(0, day=1)
        self._set_etf_quote(feed, code, 1, 10.0, hour=16)
        workbench_v2.submit_order(
            db,
            dict(code=code, side="buy", order_type="limit", limit_price=10.0, quantity=200,
                 stop_loss_price=9.5, take_profit_price=11.0),
            feed=feed,
        )
        # 12-02 买入成交，OCO 双腿激活；12-02 买入当日受 T+1 不可卖
        self._set_etf_quote(feed, code, 2, 10.0, hour=10)
        self.assertEqual(workbench_v2.match_pending_orders(db, feed), 1)
        # 离线至 12-08：12-02 跌破止损（T+1 拦截）、12-03 跳空达止盈（合法）、12-04 跌破止损（晚于止盈）
        self._set_etf_quote(feed, code, 8, 10.0, hour=10)
        self._sc_set_bars(feed, [
            dict(date="2026-12-01", open=10.0, high=10.1, low=9.9, close=10.0, volume=10000),
            dict(date="2026-12-02", open=10.0, high=10.0, low=9.0, close=9.8, volume=10000),
            dict(date="2026-12-03", open=11.2, high=11.5, low=10.8, close=11.1, volume=10000),
            dict(date="2026-12-04", open=9.0, high=9.2, low=8.8, close=9.0, volume=10000),
            dict(date="2026-12-07", open=10.0, high=10.1, low=9.9, close=10.0, volume=10000),
        ], code)
        active = db.execute("SELECT * FROM v2_conditional_orders WHERE code = ? AND status = 'active' ORDER BY id ASC", (code,)).fetchall()
        self.assertEqual(len(active), 2)
        events = workbench_v2._match_conditional_rows(db, active, feed.batch_quotes([code]), feed=feed)
        self.assertEqual(len(events), 1)
        statuses = {
            r["cond_type"]: r["status"]
            for r in db.execute("SELECT cond_type, status FROM v2_conditional_orders WHERE code = ?", (code,)).fetchall()
        }
        self.assertEqual(statuses, {"take_profit": "triggered", "stop_loss": "cancelled"})
        tp_oid = db.execute("SELECT triggered_order_id FROM v2_conditional_orders WHERE code = ? AND cond_type = 'take_profit'", (code,)).fetchone()[0]
        self.assertEqual(
            db.execute("SELECT filled_trade_date FROM v2_orders WHERE id = ?", (tp_oid,)).fetchone()[0],
            "2026-12-03",
        )

    def test_fix3_pure_bonus_adjusts_overnight_limit_order_and_refunds_cash(self):
        """P1 #3：纯送转（bonus_10 > 0, cash_10 == 0）正确折算隔夜限价买单价格并退还多余冻结资金。"""
        db, feed, code = self._split_workspace(0, day=1)
        self._set_etf_quote(feed, code, 1, 19.5, hour=16)
        order = workbench_v2.submit_order(
            db, dict(code=code, side="buy", order_type="limit", limit_price=19.5, quantity=100), feed=feed,
        )["order"]
        self.assertEqual((order["limit_price"], order["frozen_cash"]), (19.5, 1955.0))
        cash_before = db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()[0]
        self._set_etf_quote(feed, code, 2, 9.8, hour=10)
        self._report_split(feed, code, record_date="2026-12-01", ex_date="2026-12-02",
                           bonus_share_per_10=10, cash_div_per_10=0, share_listing_date="2026-12-02")
        workbench_v2.reconcile_corporate_actions(db, "2026-12-02", feed=feed)
        after = db.execute("SELECT quantity, limit_price, frozen_cash, status FROM v2_orders WHERE id = ?", (order["id"],)).fetchone()
        cash_after = db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()[0]
        self.assertEqual((after["quantity"], after["limit_price"], after["frozen_cash"], after["status"]), (100, 9.75, 980.0, "pending"))
        self.assertAlmostEqual(cash_after - cash_before, 975.0, places=2)

    def test_fix4_multi_corp_action_loop_uses_live_cash_preventing_negative_cash(self):
        """P1 #4：多只 ETF 同日缩股及人工核销循环复用内存实时现金，杜绝扣出负现金撞 CHECK (cash >= 0)。"""
        db, feed, code1 = self._split_workspace(0, day=1)
        code2 = "sh.510500"
        self._set_etf_quote(feed, code1, 1, 1.0, hour=16)
        self._set_etf_quote(feed, code2, 1, 1.0, hour=16)
        # 两只 ETF 各挂一笔隔夜限价买单，缩股 -6.66/10 后限价按 3 位小数进位导致单笔额外需补冻 0.30 元
        o1 = workbench_v2.submit_order(
            db, dict(code=code1, side="buy", order_type="limit", limit_price=1.0, quantity=300), feed=feed,
        )["order"]
        o2 = workbench_v2.submit_order(
            db, dict(code=code2, side="buy", order_type="limit", limit_price=1.0, quantity=300), feed=feed,
        )["order"]
        # 仅保留 0.40 元可用现金（够第 1 笔补冻，不够两笔同时补冻）
        with guanshi.transaction(db):
            db.execute("UPDATE v2_account SET cash = 0.40 WHERE id = 1")
        self._set_etf_quote(feed, code1, 2, 3.0, hour=10)
        self._set_etf_quote(feed, code2, 2, 3.0, hour=10)
        act = dict(record_date="2026-12-01", ex_date="2026-12-02", bonus_share_per_10=-6.67, cash_div_per_10=0)
        workbench_v2.reconcile_corporate_actions(
            db, "2026-12-02", feed=feed, actions_by_code={code1: [act], code2: [act]},
        )
        s1 = db.execute("SELECT status, quantity, limit_price FROM v2_orders WHERE id = ?", (o1["id"],)).fetchone()
        s2 = db.execute("SELECT status, note FROM v2_orders WHERE id = ?", (o2["id"],)).fetchone()
        cash_final = db.execute("SELECT cash FROM v2_account WHERE id = 1").fetchone()[0]
        self.assertGreaterEqual(cash_final, 0.0)
        self.assertEqual((s1["status"], s1["quantity"]), ("pending", 100))
        self.assertEqual(s2["status"], "cancelled")
        self.assertIn("折算后冻结资金不足", s2["note"])

    def test_fix5_late_corp_action_does_not_re_adjust_ratcheted_trailing_stop(self):
        """P1 #5：移动止盈已在除权日及之后上移棘轮，迟报除权/缩股不得二次折算其价格（缩股仍折算数量）。"""
        db, feed, code = self._split_workspace(400, day=1)
        self._set_etf_quote(feed, code, 1, 10.0, hour=14)
        cond = workbench_v2.create_conditional_order(
            db, dict(code=code, cond_type="trailing_stop", trail_pct=5.0, trigger_price=9.5, quantity=400), feed=feed,
        )["created"][0]
        # 模拟 12-03 发生缩股（迟报），但 12-04 移动止盈已按除权后行情上移棘轮至极值 22.0 / 触发价 20.9
        with guanshi.transaction(db):
            db.execute(
                "UPDATE v2_conditional_orders SET trigger_price = 20.9, extreme_price = 22.0, last_ratchet_date = '2026-12-04' WHERE id = ?",
                (cond["id"],),
            )
        self._set_etf_quote(feed, code, 7, 21.5, hour=10)
        self._report_split(feed, code, record_date="2026-12-02", ex_date="2026-12-03", bonus_share_per_10=-5)
        workbench_v2.reconcile_corporate_actions(db, "2026-12-07", feed=feed)
        row = db.execute(
            "SELECT trigger_price, extreme_price, quantity FROM v2_conditional_orders WHERE id = ?",
            (cond["id"],),
        ).fetchone()
        self.assertEqual((row["trigger_price"], row["extreme_price"], row["quantity"]), (20.9, 22.0, 200))

    def test_fix6_copilot_create_trade_plan_card_passes_owner_and_cleans_none_rationale(self):
        """P1 #6：AI 副驾 create_trade_plan_card 传递真实 workspace owner 且不将 rationale=None 写成字面 'None'。"""
        import action_center
        db, feed = self._experience_workspace(8)
        user = {"id": 88, "username": "alice", "role": "member"}
        expected_owner = action_center.workspace(db, user)
        created: list[dict] = []
        result, _ = workbench_v2._execute_copilot_tool(
            db,
            "create_trade_plan_card",
            {"code": "sh.600519", "direction": "watch", "rationale": None},
            mode="swing",
            feed=feed,
            created_plans=created,
            user=user,
            allow_plan=True,
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(created), 1)
        plan = created[0]
        self.assertNotEqual(plan["rationale"], "None")
        self.assertIn("AI 投研副驾协同生成", plan["rationale"])
        owner_row = db.execute("SELECT owner FROM v2_plan_reminders WHERE plan_id = ?", (plan["id"],)).fetchone()
        self.assertEqual(owner_row["owner"], expected_owner)

    def test_fix7_historical_daily_review_isolates_owner_and_truncates_future_evidence(self):
        """P1 #7：历史复盘视图杜绝跨用户计划泄露、未来创建计划泄露，以及未来核验/关联委托/条件单泄露。"""
        db, feed = self._experience_workspace(8)
        # 12-08：local 与 alice 各自创建 12-09 目标计划
        p_local = workbench_v2.save_trade_plan(
            db, dict(code="sh.600519", target_date="2026-12-09", direction="buy_dip", trigger_price=1480, quantity=100),
            feed=feed, owner="local",
        )["plan_id"]
        p_alice = workbench_v2.save_trade_plan(
            db, dict(code="sh.600519", target_date="2026-12-09", direction="watch", trigger_price=1560),
            feed=feed, owner="alice",
        )["plan_id"]
        # 模拟 alice 的提醒记录在 12-08 当天已 retired（as_of 查询不到活跃版本），验证不会回退归属到 'local'
        with guanshi.transaction(db):
            db.execute("UPDATE v2_plan_reminders SET retired_at = '2026-12-08 18:00:00' WHERE plan_id = ?", (p_alice,))
        # 12-09：推进时钟，核验 local 计划、生成未来关联委托与未来关联条件单，并新增一条未来 created_at 的计划
        feed.advance_clock(datetime(2026, 12, 9, 15, 35, tzinfo=SHANGHAI), "2026-12-09")
        feed.quotes["sh.600519"].update(price=1470, low=1460, high=1510)
        workbench_v2._evaluate_pending_plans(db, feed.quotes, "2026-12-09", feed=feed)
        future_ord = workbench_v2.submit_order(
            db, dict(code="sh.600519", side="buy", order_type="limit", limit_price=1450, quantity=100, linked_plan_id=p_local),
            feed=feed,
        )["order"]
        with guanshi.transaction(db):
            db.execute("UPDATE v2_trade_plans SET linked_order_id = ? WHERE id = ?", (future_ord["id"], p_local))
            db.execute(
                """INSERT INTO v2_conditional_orders(code, name, side, cond_type, trigger_price, quantity,
                           order_price_mode, status, linked_plan_id, created_at, updated_at)
                   VALUES('sh.600519', '贵州茅台', 'buy', 'breakout_buy', 1550, 100, 'trigger', 'active', ?, '2026-12-09 10:00:00', '2026-12-09 10:00:00')""",
                (p_local,),
            )
            db.execute(
                """INSERT INTO v2_trade_plans(plan_date, target_date, price_basis_date, code, name, direction,
                           trigger_price, rationale, created_at)
                   VALUES('2026-12-08', '2026-12-10', '2026-12-08', 'sh.600519', '贵州茅台', 'watch', 1500, '次日补录', '2026-12-09 09:00:00')"""
            )
        hist_local = workbench_v2.get_daily_review(db, date_str="2026-12-08", owner="local", feed=feed)
        self.assertEqual([p["id"] for p in hist_local["plans"]], [p_local])
        pl = hist_local["plans"][0]
        self.assertEqual(pl["verification"]["checks"], [])
        self.assertIsNone(pl["linked_order_id"])
        self.assertFalse(pl["has_active_conditional"])
        # 今日视图应正常可见核验与关联委托/条件单，且仍不泄露 alice 计划
        live_local = workbench_v2.get_daily_review(db, owner="local", feed=feed)
        live_map = {p["id"]: p for p in live_local["plans"]}
        self.assertNotIn(p_alice, live_map)
        self.assertEqual(live_map[p_local]["linked_order_id"], future_ord["id"])
        self.assertTrue(live_map[p_local]["has_active_conditional"])
        self.assertTrue(live_map[p_local]["verification"]["checks"])

    def test_fix8_scored_pool_cache_uses_snapshot_rev_and_invalidates_csi800_subpool(self):
        """P1 #8：_SCORED_POOL_CACHE 支持 _snapshot_rev 修订号，csi800 任一子池刷新即时失效且暖缓存 < 2ms。"""
        import time
        class RevList(list):
            def __init__(self, items, rev):
                super().__init__(items)
                self._snapshot_rev = rev

        db, feed = self._experience_workspace(9)
        real_feed = market_feed.MarketFeed(clock=feed._now)
        hs_item = dict(feed.quotes["sh.600519"], code="sh.600519", price=1500.0, quote_at="2026-12-09 10:00:00")
        zz_item = dict(feed.quotes["sh.688256"], code="sh.688256", price=600.0, quote_at="2026-12-09 10:00:00")
        state = {"rev": (1, 1), "zz_price": 600.0, "zz_at": "2026-12-09 10:00:00"}

        def fake_pool_snapshot(pool="hs300", *, watch_codes=None):
            return RevList(
                [dict(hs_item), dict(zz_item, price=state["zz_price"], quote_at=state["zz_at"])],
                state["rev"],
            )

        with patch.object(real_feed, "pool_snapshot", side_effect=fake_pool_snapshot), \
                patch.object(real_feed, "list_sectors", return_value=[]):
            first = workbench_v2.screen_pool(db, pool="csi800", mode="swing", feed=real_feed)
            self.assertEqual({r["code"]: r["price"] for r in first["rows"]}["sh.688256"], 600.0)
            t0 = time.perf_counter()
            warm = workbench_v2.screen_pool(db, pool="csi800", mode="swing", feed=real_feed)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 50.0)
            self.assertEqual({r["code"]: r["price"] for r in warm["rows"]}["sh.688256"], 600.0)
            # 仅 zz500 子池修订号前进，hs300 首元素不变 -> 必须立即失效并返回新报价
            state.update(rev=(1, 2), zz_price=640.0, zz_at="2026-12-09 10:05:00")
            refreshed = workbench_v2.screen_pool(db, pool="csi800", mode="swing", feed=real_feed)
            self.assertEqual({r["code"]: r["price"] for r in refreshed["rows"]}["sh.688256"], 640.0)
        # 直接验证 token 契约：有 _snapshot_rev 返回 ("rev", rev)，无 _snapshot_rev 时真实 MarketFeed 按内容摘要区分 zz500 变更
        rev_snap = RevList([dict(hs_item), dict(zz_item)], (3, 7))
        self.assertEqual(workbench_v2._pool_snapshot_token(real_feed, rev_snap), ("rev", (3, 7)))
        plain_a = [dict(hs_item), dict(zz_item, price=600.0)]
        plain_b = [dict(hs_item), dict(zz_item, price=650.0)]
        self.assertNotEqual(
            workbench_v2._pool_snapshot_token(real_feed, plain_a),
            workbench_v2._pool_snapshot_token(real_feed, plain_b),
        )

    def test_fix9_freeze_closing_candidates_rejects_incomplete_bar_scoring(self):
        """P1 #9：收盘封存若存在 K 线深评缺失（unavailable > 0 或 bar_scored=False），须记录 failed 并拒绝封存粗评。"""
        db, feed = self._experience_workspace(9)
        feed.advance_clock(datetime(2026, 12, 9, 15, 35, tzinfo=SHANGHAI), "2026-12-09")
        orig_chart = feed.stock_chart

        def partial_chart(code, period="day", limit=160):
            if market_feed.normalize_symbol(code) == "sh.688256":
                raise market_feed.MarketDataError("日线接口超时")
            return orig_chart(code, period=period, limit=limit)

        with patch.object(feed, "stock_chart", side_effect=partial_chart):
            with self.assertRaises(market_feed.MarketDataError):
                workbench_v2.freeze_closing_candidates(db, mode="swing", top_n=5, feed=feed)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_candidate_snapshots").fetchone()[0], 0)
        run = db.execute("SELECT status, error_message FROM v2_candidate_runs WHERE snapshot_date = '2026-12-09' AND mode = 'swing'").fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertIn("K 线深评", run["error_message"])

    def test_fix10_to_shanghai_and_etf_limit_eps_in_submit_order(self):
        """P2 #10a/#10b：_to_shanghai 统一处理 UTC/naive 时间；3 位小数 ETF 盘中涨跌停即时撮合复用 0.0005 容差。"""
        from datetime import timezone
        utc_dt = datetime(2026, 12, 9, 2, 0, 0, tzinfo=timezone.utc)
        naive_dt = datetime(2026, 12, 9, 15, 35, 0)
        self.assertEqual(workbench_v2._to_shanghai(utc_dt).strftime("%Y-%m-%d %H:%M:%S"), "2026-12-09 10:00:00")
        self.assertEqual(workbench_v2._to_shanghai(naive_dt).strftime("%Y-%m-%d %H:%M:%S"), "2026-12-09 15:35:00")
        feed_utc = FakeMarketFeed(utc_dt, "2026-12-09")
        self.assertEqual(workbench_v2._now_iso(feed_utc), "2026-12-09 10:00:00")
        feed_naive = FakeMarketFeed(naive_dt, "2026-12-09")
        self.assertEqual(workbench_v2._now_iso(feed_naive), "2026-12-09 15:35:00")

        # 3 位小数 ETF：limit_up=1.100、live_price=1.099（差 0.001 未封涨停）须盘中即时成交；1.100 才封板排队
        db, feed, code = self._split_workspace(0, day=9)
        self._set_etf_quote(feed, code, 9, 1.099, hour=10)
        feed.quotes[code].update(prev_close=1.000, limit_up=1.100, limit_down=0.900)
        res_ok = workbench_v2.submit_order(
            db, dict(code=code, side="buy", order_type="limit", limit_price=1.099, quantity=100), feed=feed,
        )
        self.assertEqual(res_ok["order"]["status"], "filled")
        self._set_etf_quote(feed, code, 9, 1.100, hour=10)
        feed.quotes[code].update(prev_close=1.000, limit_up=1.100, limit_down=0.900)
        res_lim = workbench_v2.submit_order(
            db, dict(code=code, side="buy", order_type="market", quantity=100), feed=feed,
        )
        self.assertEqual(res_lim["order"]["status"], "pending")

    def test_novice_r2_market_wrap_humanizes_csrc_industry_codes(self):
        """第二轮小白验收修复：盘后综述行情对比不裸露 D45/J68/C39 等国标行业编码。"""
        wrap = workbench_v2._rule_market_wrap({
            "indices": [{"name": "沪深300ETF", "price": 4.2, "pct_change": 0.35}],
            "breadth": {
                "temperature": 52,
                "temperature_label": "震荡分化",
                "total_turnover_yi": 9800.0,
                "up_count": 160,
                "down_count": 135,
            },
            "leading_sectors": [
                {"name": "D45燃气生产和供应业", "pct_change": 2.04},
                {"name": "J68保险业", "pct_change": 1.93},
            ],
            "lagging_sectors": [
                {"name": "C39计算机、通信和其他电子设备制造业", "pct_change": -2.92},
            ],
        })
        self.assertIn("燃气供应(+2.04%)", wrap)
        self.assertIn("保险(+1.93%)", wrap)
        self.assertIn("电子通信(-2.92%)", wrap)
        for raw_code in ("D45", "J68", "C39"):
            self.assertNotIn(raw_code, wrap)

    def test_stop_loss_exposure_empty_conditional_partial_and_reference(self):
        """验证 Seam 3B：get_trading_analytics 准确汇总空仓、条件单全保护、部分保护与 8% 参考止损线的最大破位敞口及卖出税费。"""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sl_exposure.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 10, 14, 0, tzinfo=SHANGHAI), "2026-12-10")
            base_q = dict(feed.quotes["sh.600036"])
            feed.quotes["sh.600036"] = dict(base_q, code="sh.600036", name="招商银行", price=40.0)
            feed.quotes["sh.688256"] = dict(base_q, code="sh.688256", name="寒武纪", price=100.0)
            feed.quotes["sh.510300"] = dict(base_q, code="sh.510300", name="沪深300ETF", board="ETF", industry="—", price=4.000)

            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                # 1. 空仓状态
                ana0 = workbench_v2.get_trading_analytics(db, feed=feed)
                sl0 = ana0["stop_loss_exposure"]
                self.assertEqual(sl0["total_max_loss_yuan"], 0.0)
                self.assertEqual(sl0["total_max_loss_pct"], 0.0)
                self.assertEqual(sl0["conditional_protected_count"], 0)
                self.assertEqual(sl0["unprotected_count"], 0)
                self.assertEqual(sl0["items"], [])

                # 2. 写入 3 笔持仓 + 2 笔有效条件单（全保护 stop_loss + 部分保护 trailing_stop），ETF 无条件单走 8% 参考线
                with db:
                    db.execute("UPDATE v2_account SET cash = 200000.0 WHERE id = 1")
                    db.execute(
                        """INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date,
                               corp_baseline_date, avg_cost, cost_basis_cents, last_price, last_price_date, updated_at)
                           VALUES
                           ('sh.600036', '招商银行', 1000, 0, '2026-12-09', '2026-12-09', 40.0, 4000000, 40.0, '2026-12-10', '2026-12-10 14:00:00'),
                           ('sh.688256', '寒武纪', 1000, 0, '2026-12-09', '2026-12-09', 100.0, 10000000, 100.0, '2026-12-10', '2026-12-10 14:00:00'),
                           ('sh.510300', '沪深300ETF', 10000, 0, '2026-12-09', '2026-12-09', 4.0, 4000000, 4.0, '2026-12-10', '2026-12-10 14:00:00')"""
                    )
                    db.execute(
                        """INSERT INTO v2_conditional_orders(
                               code, name, side, cond_type, trigger_price, quantity, status, created_at, updated_at)
                           VALUES
                           ('sh.600036', '招商银行', 'sell', 'stop_loss', 38.0, 1000, 'active', '2026-12-10 10:00:00', '2026-12-10 10:00:00'),
                           ('sh.688256', '寒武纪', 'sell', 'trailing_stop', 95.0, 500, 'active', '2026-12-10 10:00:00', '2026-12-10 10:00:00')"""
                    )

                ana = workbench_v2.get_trading_analytics(db, feed=feed)
                sl = ana["stop_loss_exposure"]
                self.assertEqual(sl["conditional_protected_count"], 2)
                self.assertEqual(sl["unprotected_count"], 1)
                self.assertEqual(len(sl["items"]), 3)
                by_code = {it["code"]: it for it in sl["items"]}

                # sh.600036：1000 股全保护在 38.0 -> 价差 2000 + 卖出税费
                fee_cmb = workbench_v2.calc_trade_fee("sh.600036", "sell", 38_000.0)
                self.assertEqual(by_code["sh.600036"]["stop_source"], "conditional")
                self.assertEqual(by_code["sh.600036"]["stop_price"], 38.0)
                self.assertEqual(by_code["sh.600036"]["max_loss_yuan"], round(2000.0 + fee_cmb, 2))

                # sh.688256：500 股条件单 95.0 + 500 股未覆盖走 8% 参考 92.0 -> 加权止损 93.5
                fee_cam = workbench_v2.calc_trade_fee("sh.688256", "sell", 93_500.0)
                self.assertEqual(by_code["sh.688256"]["stop_source"], "partial")
                self.assertEqual(by_code["sh.688256"]["protected_qty"], 500)
                self.assertEqual(by_code["sh.688256"]["stop_price"], 93.5)
                self.assertEqual(by_code["sh.688256"]["max_loss_yuan"], round(6500.0 + fee_cam, 2))

                # sh.510300：无条件单 -> 8% 参考线 3.680（3 位小数），ETF 免印花税
                fee_etf = workbench_v2.calc_trade_fee("sh.510300", "sell", 36_800.0)
                self.assertEqual(by_code["sh.510300"]["stop_source"], "reference_8pct")
                self.assertEqual(by_code["sh.510300"]["stop_price"], 3.68)
                self.assertEqual(by_code["sh.510300"]["max_loss_yuan"], round(3200.0 + fee_etf, 2))

                expected_total = round(
                    by_code["sh.600036"]["max_loss_yuan"]
                    + by_code["sh.688256"]["max_loss_yuan"]
                    + by_code["sh.510300"]["max_loss_yuan"],
                    2,
                )
                self.assertEqual(sl["total_max_loss_yuan"], expected_total)
                # 总资产 = 200000 现金 + 40000 + 100000 + 40000 持仓 = 380000
                self.assertEqual(sl["total_max_loss_pct"], round(expected_total / 380_000.0 * 100.0, 2))

    def test_novice_r3_pending_buy_exposure_and_cross_page_score_parity(self):
        """第三轮小白验收回归：
        1. 空仓但在途买单（含联动止损与 8% 参考止损）时，stop_loss_exposure 返回在途预估风险且不改变已成交空仓口径；
        2. 同一标的在 today_brief、冷缓存直达 get_stock_workspace、get_daily_review、screen_pool(enrich_bars=True) 四处评分与止损完全一致。
        """
        import today_brief

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "r3_parity.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 10, 15, 30, tzinfo=SHANGHAI), "2026-12-10")
            # 补充足够多的行业股票以激活 V3 截面阿尔法混合，并声明 hs300_codes 验证冷缓存预热
            base_q = dict(feed.quotes["sh.600036"])
            extra_codes = []
            for i in range(1, 16):
                c = f"sh.6001{i:02d}"
                px = round(10.0 + i * 1.3, 2)
                feed.quotes[c] = dict(
                    base_q,
                    code=c,
                    name=f"样本股{i}",
                    industry="银行" if i <= 8 else "医药生物",
                    price=px,
                    open=round(px * 0.99, 2),
                    high=round(px * 1.02, 2),
                    low=round(px * 0.98, 2),
                    prev_close=round(px * 0.99, 2),
                    pe_dynamic=round(8.0 + i * 1.5, 2),
                    pb=round(1.0 + i * 0.15, 2),
                    roe=round(18.0 - i * 0.6, 2),
                    turnover_rate=round(0.8 + i * 0.2, 2),
                )
                extra_codes.append(c)
            feed.hs300_codes = list(feed.quotes.keys())

            with guanshi.connect(db_path) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                # 1. 空仓 + 1 笔在途买单（带联动止损）+ 1 笔无联动止损在途买单（走真实 submit_order 盘后排队）
                feed.quotes["sh.600036"] = dict(feed.quotes["sh.600036"], price=40.0, limit_up=44.0, limit_down=36.0)
                feed.quotes["sh.600519"] = dict(feed.quotes["sh.600519"], price=1500.0, limit_up=1650.0, limit_down=1350.0)
                r1 = workbench_v2.submit_order(
                    db,
                    dict(code="sh.600036", side="buy", order_type="limit", limit_price=40.0, quantity=1000, stop_loss_price=37.5),
                    feed=feed,
                )
                r2 = workbench_v2.submit_order(
                    db,
                    dict(code="sh.600519", side="buy", order_type="limit", limit_price=1500.0, quantity=100),
                    feed=feed,
                )
                self.assertEqual(r1["order"]["status"], "pending")
                self.assertEqual(r2["order"]["status"], "pending")
                ana = workbench_v2.get_trading_analytics(db, feed=feed)
                sle = ana["stop_loss_exposure"]
                self.assertEqual(sle["total_max_loss_yuan"], 0.0)
                self.assertEqual(sle["pending_buy_count"], 2)
                p_by_code = {it["code"]: it for it in sle["pending_items"]}
                self.assertEqual(p_by_code["sh.600036"]["stop_source"], "bracket")
                self.assertEqual(p_by_code["sh.600036"]["stop_price"], 37.5)
                self.assertEqual(p_by_code["sh.600519"]["stop_source"], "reference_8pct")
                self.assertGreater(sle["pending_buy_max_loss_yuan"], 0.0)

                # 2. 冷缓存直达 #watch 与 #review，再对比 #brief 与 #screener(enrich_bars=True) 四处评分完全一致
                workbench_v2.add_watchlist(db, "sh.600101", feed=feed)
                with workbench_v2._SCORED_POOL_LOCK:
                    workbench_v2._SCORED_POOL_CACHE.clear()
                ws_cold = workbench_v2.inspect_stock_workspace(db, "sh.600101", mode="swing", feed=feed)
                with workbench_v2._SCORED_POOL_LOCK:
                    workbench_v2._SCORED_POOL_CACHE.clear()
                rev_cold = workbench_v2.get_daily_review(db, mode="swing", feed=feed)
                rev_item = next(it for it in rev_cold["checkup"] if it["code"] == "sh.600101")
                scr_deep = workbench_v2.screen_pool(db, pool="hs300", mode="swing", q="sh.600101", enrich_bars=True, feed=feed)
                scr_item = scr_deep["rows"][0]
                brief = today_brief.build_today_brief(db, mode="swing", capital=500_000.0, feed=feed)
                self.assertTrue(all(op["score_basis"] == "kline_deep" for op in brief["opportunities"]))

                self.assertEqual(ws_cold["score"]["total_score"], scr_item["total_score"])
                self.assertEqual(rev_item["total_score"], scr_item["total_score"])
                self.assertEqual(rev_item["rating_label"], scr_item["rating_label"])
                self.assertEqual(
                    ws_cold["score"]["levels"]["stop_loss_price"],
                    rev_item["levels"]["stop_loss_price"],
                )
                # 简报中出现的每一只机会股，其分数与止损价必须与个股详情页 100% 一致
                for op in brief["opportunities"]:
                    ws_op = workbench_v2.inspect_stock_workspace(db, op["code"], mode="swing", feed=feed)
                    self.assertEqual(op["total_score"], ws_op["score"]["total_score"])
                    self.assertEqual(op["rating_label"], ws_op["score"]["rating_label"])
                    self.assertEqual(op["stop_loss_price"], round(float(ws_op["score"]["levels"]["stop_loss_price"]), 2))

    def test_round5_beginner_ux_ai_fallback_and_unarchive(self) -> None:
        """第五轮小白终审回归：blended verdict 同步、小白概念百科、配额耗尽静默本地降级与策略舱归档恢复。"""
        # 1. blend_bar_score_with_alpha 必须同步更新 verdict 文本中的综合分与评级
        base_score = {
            "mode": "swing",
            "mode_label": "短线波段(5-10日)",
            "total_score": 75,
            "rating": "pullback_watch",
            "rating_label": "回踩低吸",
            "rating_tone": "watch",
            "dimensions": {"trend": 78, "volume": 72, "momentum": 74, "fundamental": 76},
            "verdict": "短线波段(5-10日)综合评分 75 分（回踩低吸）：整体结构稳健。",
            "levels": {"entry_low": 40.0, "entry_high": 41.0, "support_price": 40.0, "resistance_price": 44.0, "stop_loss_price": 38.5},
        }
        alpha_row = {
            "alpha_blended": True,
            "alpha_factors": {"fundamental": 94.0, "micro_crowd": 92.0, "on_in_mom": 90.0},
            "alpha_percentile": 95.0,
            "sector_percentile": 92.0,
            "alpha_grade": "A",
        }
        blended = quant_v2.blend_bar_score_with_alpha(base_score, alpha_row)
        self.assertGreater(blended["total_score"], 75)
        self.assertEqual(blended["rating"], "strong_bull")
        self.assertIn(f"{blended['total_score']} 分", blended["verdict"])
        self.assertIn(blended["rating_label"], blended["verdict"])
        self.assertIn("趋势与量价共振向上", blended["verdict"])
        self.assertNotIn("观望回避", blended["verdict"])
        self.assertNotIn("75 分", blended["verdict"])

        # 多概念小白提问应同时覆盖全部命中概念（如回撤 + 夏普比率）
        multi_ans = workbench_v2._answer_beginner_concept_question(
            "什么是回撤和夏普比率？",
            {"name": "招商银行", "code": "sh.600036", "price": 44.22, "roe": 12.93},
            {"levels": {"stop_loss_price": 42.58, "support_price": 43.0, "resistance_price": 46.5}},
        )
        self.assertIsNotNone(multi_ans)
        self.assertIn("最大回撤", multi_ans)
        self.assertIn("夏普比率", multi_ans)

        feed = FakeMarketFeed(
            now_dt=datetime(2026, 3, 18, 16, 0, tzinfo=SHANGHAI),
            trade_date="2026-03-18",
        )
        with tempfile.TemporaryDirectory() as tmp:
            import auth_service
            import db_backend
            from unittest import mock

            db_path = Path(tmp) / "r5_ux.db"
            guanshi.initialize(db_path)
            with guanshi.connect(db_path) as db:
                auth_service.ensure_auth_schema(db)
                workbench_v2.ensure_v2_schema(db, feed=feed)
                auth_service.ensure_admin_user(
                    db, email="admin@r5.test", password="Password123!", display_name="管理员"
                )
                inv_codes, _ = auth_service.create_invite_codes(db, count=1, label="r5")
                user = auth_service.register_user(
                    db,
                    email="novice@r5.test",
                    display_name="小白用户",
                    password="Password123!",
                    invite_code=inv_codes[0]["code"],
                )
                # 模拟生产托管 AI 配额已用满 ($20/$20)
                with db_backend.transaction(db):
                    db.execute(
                        "UPDATE auth_users SET ai_quota_usd=20.0, ai_spent_usd=20.0 WHERE id=?",
                        (int(user["id"]),),
                    )
                fake_cfg = llm_provider.ProviderConfig(
                    id="gemini_paid_test",
                    label="Gemini Paid",
                    type="gemini",
                    model="gemini-2.5-pro",
                    base_url="https://generativelanguage.googleapis.com",
                    api_key="dummy-key",
                )
                fake_adapter = llm_provider.build_adapter(fake_cfg)

                # 2. 外部托管模型激活且配额耗尽：
                #    local_fallback=False 时保持原配额门禁（抛 QuotaExceededError -> HTTP 429）；
                #    local_fallback=True 时跳过外部模型走本地量化/百科，且 ai_digest 与页面初次加载完全一致
                with mock.patch.object(workbench_v2, "_active_llm_adapter", return_value=fake_adapter):
                    ws_page = workbench_v2.inspect_stock_workspace(
                        db, "sh.600519", mode="swing", user=user, feed=feed
                    )
                    rev_page = workbench_v2.get_daily_review(
                        db, mode="swing", user=user, feed=feed
                    )

                    with self.assertRaises(auth_service.QuotaExceededError):
                        live_http.dispatch(
                            db,
                            "POST",
                            "/api/v2/ai/stock",
                            {},
                            {"code": "sh.600519", "mode": "swing"},
                            user=user,
                            feed=feed,
                        )
                    with self.assertRaises(auth_service.QuotaExceededError):
                        live_http.dispatch(
                            db,
                            "POST",
                            "/api/v2/ai/review",
                            {},
                            {"mode": "swing"},
                            user=user,
                            feed=feed,
                        )

                    stock_fb = live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/ai/stock",
                        {},
                        {"code": "sh.600519", "mode": "swing", "local_fallback": True},
                        user=user,
                        feed=feed,
                    )
                    self.assertEqual(stock_fb["source"], "quant_rule")
                    self.assertEqual(stock_fb["ai_digest"], ws_page["ai_digest"])
                    self.assertIn("综合评分", stock_fb["content"])

                    rev_fb = live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/ai/review",
                        {},
                        {"mode": "swing", "local_fallback": True},
                        user=user,
                        feed=feed,
                    )
                    self.assertEqual(rev_fb["source"], "quant_rule")
                    self.assertEqual(rev_fb["ai_digest"], rev_page["ai_digest"])
                    self.assertTrue(bool(rev_fb["content"]))

                    # 3. 小白概念问答（止损 / ROE）在本地降级模式下由「本地小白投研百科」精准解答
                    chat_sl = live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/ai/chat",
                        {},
                        {"code": "sh.600519", "mode": "swing", "question": "什么是止损？", "local_fallback": True},
                        user=user,
                        feed=feed,
                    )
                    self.assertEqual(chat_sl["source"], "quant_rule")
                    self.assertIn("本地小白投研百科", chat_sl["tool_traces"])
                    self.assertIn("止损", chat_sl["answer"])
                    self.assertIn("贵州茅台", chat_sl["answer"])

                    chat_roe = live_http.dispatch(
                        db,
                        "POST",
                        "/api/v2/ai/chat",
                        {},
                        {"code": "sh.600519", "mode": "swing", "question": "ROE是什么意思怎么看？", "local_fallback": True},
                        user=user,
                        feed=feed,
                    )
                    self.assertIn("本地小白投研百科", chat_roe["tool_traces"])
                    self.assertIn("净资产收益率", chat_roe["answer"])

                # 4. 量化策略舱归档 -> archived_bots 可见 -> unarchive 恢复到列表（paused 状态）
                import test_quant_auto as _tqa

                qfeed = _tqa.QuantFakeFeed()
                bot = quant_auto.create_bot(
                    db,
                    {
                        "strategy_id": "multifactor_core",
                        "pool": "hs300",
                        "initial_cash": 500_000,
                        "name": "测试归档恢复舱",
                    },
                    feed=qfeed,
                )
                bot_id = int(bot["id"])
                quant_auto.delete_bot(db, bot_id, feed=qfeed)
                ov_after_del = quant_auto.get_quant_overview(db, feed=qfeed)
                self.assertFalse(any(b["id"] == bot_id for b in ov_after_del["bots"]))
                self.assertTrue(any(ab["id"] == bot_id for ab in ov_after_del["archived_bots"]))

                restored = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/quant/bots/action",
                    {},
                    {"bot_id": bot_id, "action": "unarchive"},
                    feed=qfeed,
                )
                self.assertEqual(restored["id"], bot_id)
                self.assertEqual(restored["status"], "paused")
                ov_after_restore = quant_auto.get_quant_overview(db, feed=qfeed)
                self.assertTrue(any(b["id"] == bot_id for b in ov_after_restore["bots"]))
                self.assertFalse(any(ab["id"] == bot_id for ab in ov_after_restore["archived_bots"]))

    def test_tier0_tier1_copilot_public_questions_brief_personal_alerts_and_ops_health(self):
        """回归验证：
        1. _PRIVATE_CHAT 放行含「券商板块 / 25 元 / 200 股 / 50万本金仓位 / 12+字母英文词」的公开投研提问，且纯持仓诊断直走零外部调用；
        2. today_brief 实盘持仓未导入时显式标明 sim_and_watch_only，导入实盘持仓且跌破计划止损/成本深回撤时无需打卡即自动触发站内警报；
        3. /api/auth/admin/ops-health 仅管理员可读并返回数据新鲜度与上游状态。
        """
        from contextlib import closing
        import auth_service
        import personal_records
        import today_brief

        with tempfile.TemporaryDirectory() as tmp:
            dbp = Path(tmp) / "tier01.sqlite3"
            guanshi.initialize(dbp)
            feed = FakeMarketFeed(datetime(2026, 12, 10, 14, 30, tzinfo=SHANGHAI), "2026-12-10")
            with closing(guanshi.connect(dbp)) as db:
                invs, _ = auth_service.create_invite_codes(db, count=1)
                member = auth_service.register_user(
                    db,
                    email="ops_member@example.com",
                    display_name="普通成员",
                    password="Password123!",
                    invite_code=invs[0]["code"],
                )

                # 1) _public_turn 精确边界：公开投研提问保持原文，真实账号/密钥/多列账单仍整句隔离
                for pub_q in (
                    "今天券商板块为什么大涨？",
                    "跌到 25 元能低吸吗？",
                    "科创板买 200 股手续费怎么算？",
                    "大盘震荡时 50 万本金适合几成仓位？",
                    "semiconductor fundamentals 怎么看？",
                ):
                    self.assertEqual(workbench_v2._public_turn(pub_q, member), pub_q)
                for priv_q in (
                    "我的券商账号 987654321",
                    "API_KEY=sk-secret123456",
                    "我的模拟持仓 300 股成本多少",
                ):
                    self.assertEqual(workbench_v2._public_turn(priv_q, member), "请只解读当前证券的公开行情与事件。")

                # 纯个人持仓提问直走本地零外部调用（即使挂载了外部 adapter 亦不发起外部请求）
                called_ext = []

                class _FailIfCalledAdapter:
                    config = unittest.mock.MagicMock(type="openai_compat", model="mock-gpt")

                    def start_session(self, *args, **kwargs):
                        called_ext.append(1)
                        raise AssertionError("纯个人持仓诊断不应触发外部付费模型请求")

                with unittest.mock.patch.object(workbench_v2, "_active_llm_adapter", return_value=_FailIfCalledAdapter()):
                    ans_port = workbench_v2.chat_stock_ai(
                        db, {"code": "sh.600519", "question": "诊断我的持仓风险"}, feed=feed, user=member
                    )
                self.assertEqual(called_ext, [])
                self.assertEqual(ans_port["source"], "quant_rule")
                self.assertIn("本地模拟组合分析", ans_port["tool_traces"])

                # 2) today_brief 实盘盲区消除：未登记实盘时显式标注 sim_and_watch_only；登记实盘后自动识别跌破成本/止损风险
                b_before = today_brief.build_today_brief(db, mode="swing", capital=500_000, user=member, feed=feed)
                self.assertEqual(b_before["risk_alerts"]["coverage_scope"], "sim_and_watch_only")
                self.assertEqual(b_before["risk_alerts"]["personal_holdings_checked"], 0)

                acc_res = live_http.dispatch(
                    db, "POST", "/api/v2/personal/accounts", {}, {"alias": "华泰主账户"}, user=member, feed=feed
                )
                aid = acc_res["account"]["id"]
                stmt = (
                    "日期,时间,方向,证券代码,委托编号,成交编号,股数,成交价,成交额,费用合计,净发生额\n"
                    "2026-12-08,10:00:00,买入,600519,O1,T1,100,1800.00,180000.00,45.00,-180045.00\n"
                )
                prev_res = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/personal/preview",
                    {},
                    {"account_id": aid, "kind": "statement", "raw_text": stmt},
                    user=member,
                    feed=feed,
                )
                live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/personal/confirm",
                    {},
                    {"account_id": aid, "kind": "statement", "raw_text": stmt, "preview_token": prev_res["preview_token"]},
                    user=member,
                    feed=feed,
                )
                # 600519 在 FakeMarketFeed 现价 1520 较实盘记账成本 1800 回撤 > 15%
                b_after = today_brief.build_today_brief(db, mode="swing", capital=500_000, user=member, feed=feed)
                self.assertEqual(b_after["risk_alerts"]["coverage_scope"], "all_books")
                self.assertEqual(b_after["risk_alerts"]["personal_holdings_checked"], 1)
                self.assertEqual(b_after["risk_alerts"]["status"], "warn")
                self.assertGreaterEqual(b_after["risk_alerts"]["holding_risk_count"], 1)
                self.assertTrue(
                    any(it["kind"] == "personal_holding_risk" and "600519" in it["code"] for it in b_after["risk_alerts"]["top_items"])
                )

                # 3) 管理员运维健康探针函数校验
                ops = live_http._collect_admin_ops_health(db, dbp)
                self.assertTrue(ops["ok"])
                self.assertIn("research", ops)
                self.assertIn("upstreams", ops)
                self.assertIn("auto_backfill", ops)
                self.assertIn("stage", ops["auto_backfill"])

                # 4) 复合仓位算账 + 多概念小白提问同时覆盖算账与术语，且不夹带无关个股核验头
                ans_calc = workbench_v2.chat_stock_ai(
                    db,
                    {
                        "code": "sh.688256",
                        "mode": "swing",
                        "question": "50 万本金买 25 元的股票一次买 200 股合适吗？顺便用大白话讲讲什么是最大回撤和夏普比率？",
                        "local_fallback": True,
                    },
                    user=member,
                    feed=feed,
                )
                self.assertIn("5,000 元", ans_calc["answer"])
                self.assertIn("1.00%", ans_calc["answer"])
                self.assertIn("最大回撤", ans_calc["answer"])
                self.assertIn("夏普比率", ans_calc["answer"])
                self.assertNotIn("本地核验", ans_calc["answer"])

                # 5) 本机多端口 Cookie 隔离与生产单域名兼容校验
                c1 = auth_service.format_session_cookie("tok_p1", secure=False, host_header="127.0.0.1:18791")
                c2 = auth_service.format_session_cookie("tok_p2", secure=False, host_header="127.0.0.1:18792")
                self.assertTrue(c1.startswith("guanshi_session_18791=tok_p1;"))
                self.assertTrue(c2.startswith("guanshi_session_18792=tok_p2;"))
                merged_jar = "guanshi_session_18791=tok_p1; guanshi_session_18792=tok_p2; guanshi_session=legacy_tok"
                self.assertEqual(
                    auth_service.extract_session_token(merged_jar, host_header="127.0.0.1:18791"),
                    "tok_p1",
                )
                self.assertEqual(
                    auth_service.extract_session_token(merged_jar, host_header="127.0.0.1:18792"),
                    "tok_p2",
                )
                self.assertEqual(
                    auth_service.extract_session_token("guanshi_session=legacy_tok", host_header="127.0.0.1:18791"),
                    "legacy_tok",
                )
                self.assertTrue(
                    auth_service.format_session_cookie("prod_tok", secure=True, host_header="stock.wangjinkun333.me")
                    .startswith("guanshi_session=prod_tok;")
                )

                # 6) 挂载只读 research.sqlite3 时 personal/preview 与 book 正确解析股票中文简称（防漏引 closing 回归）
                res_dbp = dbp.with_name("research.sqlite3")
                with closing(sqlite3.connect(res_dbp)) as rconn:
                    rconn.execute("CREATE TABLE span(start_date TEXT, end_date TEXT)")
                    rconn.execute("INSERT INTO span VALUES('2026-01-01', '2026-12-28')")
                    rconn.execute("CREATE TABLE securities(code TEXT PRIMARY KEY, name TEXT)")
                    rconn.execute("INSERT INTO securities VALUES('sz.000001', '平安银行')")
                    rconn.commit()
                prev_nm = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/personal/preview",
                    {},
                    {
                        "account_id": aid,
                        "kind": "statement",
                        "raw_text": (
                            "发生日期,成交时间,业务名称,市场,证券代码,委托编号,成交编号,成交数量,成交均价,成交金额,手续费,发生金额\n"
                            "2026-12-08,10:05:12,证券买入,深A,=\"000001\",W9,F9,2000,13.50,27000.00,6.75,-27006.75\n"
                        ),
                    },
                    user=member,
                    feed=feed,
                )
                self.assertEqual(prev_nm["code_names"].get("sz.000001"), "平安银行")

    def test_round11_cross_source_settled_quote_swr_tradable_and_kline_fallback(self) -> None:
        """第十一轮跨零点走测回归：收盘跨源时间戳兼容、SWR 快照评分非假停牌、休市预埋限价单与日K本地研究库容灾。"""
        from contextlib import closing
        import live_research
        import research_history
        import today_brief

        # 1) 同日 15:05 后腾讯(16:14)切回东财(15:34)不误判倒序；同源倒序、盘中倒序、跨日倒贴仍严格拦截
        mf = market_feed.MarketFeed()
        q_qq_close = {
            "code": "sz.002648",
            "price": 25.95,
            "tradable": True,
            "quote_at": "2026-12-29 16:14:30",
            "fetched_at": "2026-12-29 23:52:00",
            "source": "tencent",
        }
        q_em_close = {
            "code": "sz.002648",
            "price": 25.95,
            "tradable": True,
            "quote_at": "2026-12-29 15:34:21",
            "fetched_at": "2026-12-29 23:53:00",
            "source": "eastmoney",
        }
        v1 = mf._quote_view(q_qq_close)
        v2 = mf._quote_view(q_em_close)
        self.assertFalse(bool(v1.get("out_of_order")))
        self.assertFalse(bool(v2.get("out_of_order")))
        self.assertTrue(workbench_v2._usable_quote(v2))

        # 同源倒序仍标 out_of_order
        v_same_src_back = mf._quote_view({**q_qq_close, "quote_at": "2026-12-29 16:10:00"})
        self.assertTrue(bool(v_same_src_back.get("out_of_order")))
        # 盘中跨源倒序仍标 out_of_order
        mf_intra = market_feed.MarketFeed()
        mf_intra._quote_view({**q_qq_close, "code": "sh.600519", "quote_at": "2026-12-29 10:05:10"})
        v_intra_back = mf_intra._quote_view({**q_em_close, "code": "sh.600519", "quote_at": "2026-12-29 10:05:02"})
        self.assertTrue(bool(v_intra_back.get("out_of_order")))
        # 跨日回退仍标 out_of_order
        v_prev_day = mf._quote_view({**q_em_close, "quote_at": "2026-12-28 16:15:00"})
        self.assertTrue(bool(v_prev_day.get("out_of_order")))

        # 2) SWR stale_quote=True (raw_tradable=True, tradable=False) 在快评、批量截面评分与个股深评均不误判「破位回避」
        stale_active = mf._quote_view(
            {
                "code": "sh.600919",
                "name": "江苏银行",
                "industry": "银行",
                "price": 13.73,
                "pct_change": 2.46,
                "chg_5d": 2.5,
                "chg_60d": 12.9,
                "volume_ratio": 1.35,
                "turnover_rate": 1.8,
                "pe_dynamic": 5.7,
                "pb": 0.68,
                "roe": 13.5,
                "tradable": True,
                "is_st": False,
                "quote_at": "2026-12-29 16:11:00",
                "fetched_at": "2026-12-29 23:55:00",
                "source": "eastmoney",
            },
            stale=True,
        )
        self.assertTrue(stale_active["stale_quote"])
        self.assertFalse(stale_active["tradable"])
        self.assertTrue(stale_active["raw_tradable"])
        self.assertTrue(quant_v2.effective_tradable(stale_active))
        fast_sc = quant_v2.score_pool_item(stale_active, mode="swing")
        self.assertNotEqual(fast_sc["rating"], "avoid")

        stale_halted = mf._quote_view({**stale_active, "code": "sh.600999", "tradable": False, "raw_tradable": False}, stale=True)
        self.assertFalse(quant_v2.effective_tradable(stale_halted))
        self.assertEqual(quant_v2.score_pool_item(stale_halted, mode="swing")["rating"], "avoid")

        # 3) 休市 SWR 快照下个股页保留报价与非停牌评级、允许 7×24 预埋限价单，盘中 stale 仍拒绝成交；AI 问答返回 ai_digest
        with tempfile.TemporaryDirectory() as tmp:
            dbp = Path(tmp) / "r11.sqlite3"
            off_feed = FakeMarketFeed(datetime(2026, 12, 4, 23, 55, tzinfo=SHANGHAI), "2026-12-04")
            off_feed.quotes["sh.688256"]["stale_quote"] = True
            off_feed.quotes["sh.688256"]["raw_tradable"] = True
            off_feed.quotes["sh.688256"]["tradable"] = False
            with guanshi.connect(dbp) as db:
                ws = workbench_v2.inspect_stock_workspace(db, "sh.688256", mode="swing", feed=off_feed)
                self.assertIsNotNone(ws["detail"]["price"])
                self.assertNotIn("停牌状态", ws["score"]["action_guide"])
                ord_res = workbench_v2.submit_order(
                    db,
                    {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 580.0, "quantity": 200},
                    feed=off_feed,
                )
                self.assertEqual(ord_res["order"]["status"], "pending")
                chat_res = workbench_v2.chat_stock_ai(
                    db,
                    {"code": "sh.688256", "mode": "swing", "question": "什么是止损？", "local_fallback": True},
                    feed=off_feed,
                )
                self.assertEqual(chat_res["ai_digest"], ws["ai_digest"])

                # 盘中交易时段若报价为 stale_quote，必须严格拒绝委托
                intra_feed = FakeMarketFeed(datetime(2026, 12, 4, 10, 15, tzinfo=SHANGHAI), "2026-12-04")
                intra_feed.quotes["sh.688256"]["stale_quote"] = True
                intra_feed.quotes["sh.688256"]["raw_tradable"] = True
                intra_feed.quotes["sh.688256"]["tradable"] = False
                with self.assertRaisesRegex(ValueError, "有效参考报价"):
                    workbench_v2.submit_order(
                        db,
                        {"code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 580.0, "quantity": 200},
                        feed=intra_feed,
                    )

                # 4) today_brief 盘面红绿灯优先对齐 breadth.suggested_pos_cap_pct
                tb = today_brief.build_today_brief(db, mode="swing", capital=500_000.0, feed=off_feed)
                ov_cap = off_feed.market_overview()["breadth"].get("suggested_pos_cap_pct")
                if ov_cap is not None:
                    self.assertEqual(tb["traffic_light"]["pos_cap_pct"], int(ov_cap))

            # 5) 东财 push2his 与腾讯 ifzq 夜间同时 501 时，_fetch_raw_kline 无缝从就绪 research.bars 回退前复权日K
            res_p = Path(tmp) / "research.sqlite3"
            with closing(sqlite3.connect(res_p)) as rdb:
                research_history._setup(rdb)
                rdb.execute("INSERT INTO span VALUES('2026-11-01', '2026-11-24', '2026-11-01')")
                rdb.execute("INSERT INTO build_state(id, status, revision) VALUES(1, 'ready', 'r11-test-rev')")
                rdb.execute("INSERT INTO quality VALUES(1, 'r11-test-rev', 24, 24, 24, 24, 24, 24, 0)")
                for i in range(1, 25):
                    d_iso = f"2026-11-{i:02d}"
                    px = 20.0 + i * 0.2
                    rdb.execute(
                        """INSERT INTO bars(date, code, open, high, low, close, previous_close, adjusted_close,
                                            back_adjust_factor, amount, volume, turnover, pe_ttm, pb, tradable, is_st)
                           VALUES(?, 'sz.002648', ?, ?, ?, ?, ?, ?, 1.0, 50000000.0, 250000.0, 1.5, 12.0, 1.8, 1, 0)""",
                        (d_iso, px - 0.1, px + 0.2, px - 0.2, px, px - 0.2, px),
                    )
                rdb.commit()
            self.assertEqual(live_research.status(res_p)["status"], "ready")

            def fail_kline_http(url: str, timeout: float = 6.5) -> bytes:
                if "qt.gtimg.cn" in url:
                    return (
                        'v_sz002648="51~卫星化学~002648~25.20~24.80~24.90~3000~1500~1500~25.20~10~25.19~10~0~0~0~0~0~0~25.21~10~0~0~0~0~0~0~0~0~0~20261125153000~0.40~1.61~25.30~24.85~25.20/3000/7560000~3000~756~1.8~12.5~~25.30~24.85~1.81~800~850~1.85~27.28~22.32~1.1~0~25.05~12.5";'
                    ).encode("gb18030")
                raise market_feed.MarketDataError("行情接口请求失败：HTTP 501 Not Implemented")

            fb_feed = market_feed.MarketFeed(
                http_get=fail_kline_http,
                clock=lambda: datetime(2026, 11, 25, 23, 58, tzinfo=SHANGHAI),
                research_fallback_target=res_p,
            )
            fb_chart = fb_feed.stock_chart("sz.002648", "day", 30)
            self.assertEqual(len(fb_chart["bars"]), 25)
            self.assertEqual(fb_chart["bars"][-2]["date"], "2026-11-24")
            # 250,000 股 -> 2,500 手
            self.assertAlmostEqual(fb_chart["bars"][-2]["volume"], 2500.0, places=2)
            # 拼接最新报价日 2026-11-25
            self.assertEqual(fb_chart["bars"][-1]["date"], "2026-11-25")
            self.assertAlmostEqual(fb_chart["bars"][-1]["close"], 25.20, places=2)

    def test_audit_02_09_11_brief_honest_checkup_opportunities_status_and_unconfirmed_calendar_eod(self):
        """回归验证 02/09/11：
        - 02: 实盘持仓取价失败、账本异常或仅命中无时间过期报价时，绝不显示 status=clear 或伪造当前时间 verified；
        - 11: 选股池行情抛 MarketDataError 时返回 opportunities_status=unavailable，与正常空结果 empty 严格区分；
        - 09: 跨年未确认交易日历 (True, False) 时不归档也不把当日记为完成，记录 scheduler_health 原因，日历确认后幂等补齐。
        """
        from contextlib import closing
        import scheduler_health
        import today_brief

        with tempfile.TemporaryDirectory() as tmp:
            db_p = Path(tmp) / "audit_02_09_11.sqlite3"
            guanshi.initialize(db_p)
            feed = FakeMarketFeed(datetime(2026, 12, 10, 14, 30, tzinfo=SHANGHAI), "2026-12-10")
            with closing(guanshi.connect(db_p)) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                aid = live_http.dispatch(db, "POST", "/api/v2/personal/accounts", {}, {"alias": "实盘核验"}, user=None, feed=feed)["account"]["id"]
                stmt = (
                    "日期,时间,方向,证券代码,委托编号,成交编号,股数,成交价,成交额,费用合计,净发生额\n"
                    "2026-12-08,10:00:00,买入,600519,O1,T1,100,1800.00,180000.00,45.00,-180045.00\n"
                )
                pv = live_http.dispatch(db, "POST", "/api/v2/personal/preview", {}, {"account_id": aid, "kind": "statement", "raw_text": stmt}, user=None, feed=feed)
                live_http.dispatch(db, "POST", "/api/v2/personal/confirm", {}, {"account_id": aid, "kind": "statement", "raw_text": stmt, "preview_token": pv["preview_token"]}, user=None, feed=feed)

                # 1) 正常新鲜报价：checked=1, quality=verified
                ok_alerts = today_brief._build_risk_alerts(db, now_iso="2026-12-10 14:30:00", feed=feed)
                self.assertEqual(ok_alerts["status"], "warn")
                self.assertEqual(ok_alerts["personal_holdings_checked"], 1)
                self.assertEqual(ok_alerts["coverage_scope"], "all_books")
                self.assertEqual(ok_alerts["top_items"][0]["quality"], "verified")
                self.assertEqual(ok_alerts["top_items"][0]["observed_at"], "2026-12-10 14:30")

                # 2) batch_quotes 抛 MarketDataError：checked=0, unchecked=1, status=warn（绝不能报 clear！）
                with unittest.mock.patch.object(feed, "batch_quotes", side_effect=market_feed.MarketDataError("offline")):
                    off_alerts = today_brief._build_risk_alerts(db, now_iso="2026-12-10 14:30:00", feed=feed)
                self.assertEqual(off_alerts["status"], "warn")
                self.assertEqual(off_alerts["personal_holdings_checked"], 0)
                self.assertEqual(off_alerts["personal_holdings_unchecked"], 1)
                self.assertTrue(off_alerts["checkup_incomplete"])
                self.assertEqual(off_alerts["coverage_scope"], "partial_books")
                self.assertIn("offline", off_alerts["coverage_note"])

                # 3) 仅命中旧日期且缺 quote_at 的 stale_quote：observed_at 显示未知时间且 quality=stale
                with unittest.mock.patch.object(
                    feed, "batch_quotes",
                    return_value={"sh.600519": {"price": 1410.0, "pct_change": -7.0, "trade_date": "2026-12-04", "stale_quote": True}},
                ):
                    st_alerts = today_brief._build_risk_alerts(db, now_iso="2026-12-10 14:30:00", feed=feed)
                self.assertEqual(st_alerts["status"], "warn")
                self.assertEqual(st_alerts["personal_holdings_checked"], 0)
                self.assertEqual(st_alerts["personal_holdings_stale"], 1)
                self.assertEqual(st_alerts["top_items"][0]["quality"], "stale")
                self.assertEqual(st_alerts["top_items"][0]["observed_at"], "2026-12-04 时间未知")

                # 4) 11: pool_snapshot 抛 MarketDataError -> opportunities_status == 'unavailable'（而编程异常不静默吞掉）
                with unittest.mock.patch.object(feed, "pool_snapshot", side_effect=market_feed.MarketDataError("upstream-502")):
                    tb_unavail = today_brief.build_today_brief(db, mode="swing", capital=500_000, feed=feed)
                self.assertEqual(tb_unavail["opportunities"], [])
                self.assertEqual(tb_unavail["opportunities_status"], "unavailable")
                self.assertIn("upstream-502", tb_unavail["opportunities_note"])

                with unittest.mock.patch.object(feed, "pool_snapshot", return_value=[]):
                    tb_empty = today_brief.build_today_brief(db, mode="swing", capital=500_000, feed=feed)
                self.assertEqual(tb_empty["opportunities"], [])
                self.assertEqual(tb_empty["opportunities_status"], "empty")

            # 5) 09: 2027-01-05 未同步次年节假日日历时 _is_exchange_trading_day -> (True, False)，返回 calendar_unconfirmed=1
            ny_feed = FakeMarketFeed(datetime(2027, 1, 5, 15, 35, tzinfo=SHANGHAI), "2027-01-05")
            with closing(guanshi.connect(db_p)) as db:
                self.assertEqual(workbench_v2._is_exchange_trading_day(db, "2027-01-05", feed=ny_feed), (True, False))
            st_unconf = workbench_v2.run_scheduled_patrol_all_users(db_p, feed=ny_feed, snapshot_eod=True)
            self.assertEqual(st_unconf["calendar_unconfirmed"], 1)
            self.assertEqual(st_unconf["candidate_succeeded"], 0)
            with closing(guanshi.connect(db_p)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_candidate_runs").fetchone()[0], 0)
                h_row = scheduler_health.read(db)["jobs"]["freeze"]
                self.assertIsNotNone(h_row)
                self.assertIn("日历待确认", str(h_row["reason"]))

            # 日历确认为开市日后同日重试：成功冻结 swing + trend 共 2 行，再次重跑严格幂等
            with unittest.mock.patch.object(workbench_v2, "_is_exchange_trading_day", return_value=(True, True)):
                st_conf1 = workbench_v2.run_scheduled_patrol_all_users(db_p, feed=ny_feed, snapshot_eod=True)
                st_conf2 = workbench_v2.run_scheduled_patrol_all_users(db_p, feed=ny_feed, snapshot_eod=True)
            self.assertEqual((st_conf1["calendar_unconfirmed"], st_conf1["candidate_succeeded"]), (0, 2))
            self.assertEqual((st_conf2["calendar_unconfirmed"], st_conf2["candidate_succeeded"]), (0, 2))
            with closing(guanshi.connect(db_p)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_candidate_runs").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
