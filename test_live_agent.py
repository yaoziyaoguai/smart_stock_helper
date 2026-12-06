"""离线投研 Agent 多意图调度、跨轮追问、同截止日防穿越与能力边界测试。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import guanshi as g
import live_agent as agent


def build_stock(
    code: str,
    name: str,
    dates: list[str],
    prices: list[float],
    *,
    tradable: bool = True,
    is_st: bool = False,
    last_vol: float = 80_000.0,
) -> dict:
    history = []
    for idx, (d, px) in enumerate(zip(dates, prices, strict=True)):
        prev_px = prices[0] if idx == 0 else prices[idx - 1]
        vol = 0.0 if not tradable else (last_vol if idx == len(dates) - 1 else 40_000.0)
        history.append(
            {
                "date": d,
                "open": round(px * 0.995, 4),
                "high": round(px * 1.015, 4),
                "low": round(px * 0.975, 4),
                "close": px,
                "previous_close": prev_px,
                "volume": vol,
                "tradable": tradable,
                "is_st": is_st,
                "back_adjust_factor": 1.0,
                "adjusted_close": px,
            }
        )
    latest = dict(history[-1])
    latest.update(code=code, name=name, history=history, closes=list(prices))
    return latest


def build_snapshot(day: str, prev_day: str, *, shift: float = 0.0) -> dict:
    end_dt = date.fromisoformat(day)
    dates = [(end_dt - timedelta(days=120 - i)).isoformat() for i in range(121)]
    stocks = []
    # sh.600036 招商银行：涨幅居前但中途设置一次明显回撤，检验风险分析不只会复读涨幅。
    cmb_prices = [30.0 + 0.05 * i for i in range(100)] + [38.0, 37.5, 34.2, 34.8, 35.5] + [
        36.0 + 0.15 * i + shift for i in range(16)
    ]
    stocks.append(build_stock("sh.600036", "招商银行", dates, cmb_prices, last_vol=120_000.0))

    # sh.600000 浦发银行：走势平稳、回撤极小。
    spdb_prices = [10.0 + 0.012 * i - shift * 0.2 for i in range(121)]
    stocks.append(build_stock("sh.600000", "浦发银行", dates, spdb_prices, last_vol=45_000.0))

    # sh.688981 中芯国际：科创板高弹性（200股整手门槛）。
    smic_prices = [50.0 + (2.5 if i % 2 == 0 else -1.8) + 0.18 * i for i in range(121)]
    stocks.append(build_stock("sh.688981", "中芯国际", dates, smic_prices, last_vol=150_000.0))

    # 停牌与 ST 样本（会被排进 snapshot 但剔除出 rankings）。
    stocks.append(build_stock("sh.600010", "包钢股份", dates, [2.0] * 121, tradable=False))
    stocks.append(build_stock("sz.000005", "ST星源", dates, [1.5] * 121, is_st=True))

    for n in range(5, 300):
        code = f"sh.{601000 + n}"
        base = [15.0 + 0.005 * i for i in range(121)]
        stocks.append(build_stock(code, f"样本{n}", dates, base))

    return {
        "date": day,
        "previous_trading_date": prev_day,
        "market_dates": dates,
        "source": "BaoStock",
        "universe": "沪深300",
        "snapshot_date": day,
        "universe_precision": "supplied_effective_members",
        "stocks": stocks,
        "tracking_quotes": [],
        "tracking_missing": [],
    }


def fake_summary(
    db,
    horizon: int,
    through: str | None = None,
    *,
    strategy_ret: float | None = 0.042,
    bench_ret: float | None = 0.018,
    max_dd: float | None = 0.056,
    status: str = "complete",
    reason: str = "样本期完整，双边按 0.10% 估算交易费用。",
) -> dict:
    excess = (
        round(strategy_ret - bench_ret, 6)
        if strategy_ret is not None and bench_ret is not None
        else None
    )
    end_day = through if through is not None else "2026-11-26"
    return {
        "horizon": horizon,
        "periods": 6,
        "completed": 5 if status == "complete" else 0,
        "net_return": strategy_ret,
        "max_drawdown": max_dd,
        "description": "根据历史截面试算排名靠前的股票；交易费用采用研究假设。",
        "records": [{"date": end_day, "detail": status}],
        "comparison": {
            "status": status,
            "start": "2026-06-01",
            "end": end_day,
            "strategy_return": strategy_ret,
            "benchmark_return": bench_ret,
            "excess_return": excess,
            "max_drawdown": max_dd,
            "benchmark_name": "同期等额买入持有基准",
            "reason": reason,
        },
    }


class LiveAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "agent_test.sqlite"
        g.initialize(self.db_path)
        self.db = g.connect(self.db_path)
        self.addCleanup(self.db.close)

        self.s1 = build_snapshot("2026-11-25", "2026-11-24", shift=0.0)
        self.s2 = build_snapshot("2026-11-26", "2026-11-25", shift=1.8)
        self.s3_future = build_snapshot("2026-11-27", "2026-11-26", shift=3.0)

        self.r1 = self._save(self.s1)
        self.r2 = self._save(self.s2)
        self.r3 = self._save(self.s3_future)

        # 在 2026-11-25 加入自选，并在 2026-11-27 加入一条未来自选（验证 11-26 截止日不泄漏 11-27 自选）。
        with g.transaction(self.db):
            self.db.execute(
                "INSERT INTO watchlist VALUES(?,?,?,?,?)",
                ("sh.600036", "招商银行", "2026-11-25", 20, "2026-11-25 加入观察"),
            )
            self.db.execute(
                "INSERT INTO watchlist VALUES(?,?,?,?,?)",
                ("sh.688981", "中芯国际", "2026-11-27", 20, "未来日加入的自选"),
            )
            # 缓存招商银行截至 2026-11-26 已披露的三季报，以及一条 2026-11-27 才披露的未来财报。
            self.db.execute(
                "INSERT INTO fundamentals VALUES(?,?,?,?)",
                (
                    "sh.600036",
                    "2026-11-26",
                    "2026-11-26T20:40:00+08:00",
                    g.encoded(
                        {
                            "code": "sh.600036",
                            "asof": "2026-11-26",
                            "source": "BaoStock 季频盈利能力",
                            "fetched_at": "2026-11-26T20:40:00+08:00",
                            "revision_note": "取截至查询日已披露版本",
                            "report": {
                                "period_end": "2026-09-30",
                                "publication_date": "2026-10-29",
                                "net_profit_yuan": 113_180_000_000.0,
                                "roe_avg_ratio": 0.1185,
                                "gross_margin_ratio": None,
                            },
                        }
                    ),
                ),
            )
            self.db.execute(
                "INSERT INTO fundamentals VALUES(?,?,?,?)",
                (
                    "sh.600036",
                    "2026-11-27",
                    "2026-11-27T20:40:00+08:00",
                    g.encoded(
                        {
                            "code": "sh.600036",
                            "asof": "2026-11-27",
                            "source": "BaoStock 季频盈利能力",
                            "fetched_at": "2026-11-27T20:40:00+08:00",
                            "revision_note": "未来财报不应泄漏",
                            "report": {
                                "period_end": "2026-12-31",
                                "publication_date": "2026-11-27",
                                "net_profit_yuan": 999_900_000_000.0,
                                "roe_avg_ratio": 0.99,
                                "gross_margin_ratio": None,
                            },
                        }
                    ),
                ),
            )

    def _save(self, snap: dict) -> dict:
        stamp = datetime.fromisoformat(snap["date"] + "T20:35:00").replace(tzinfo=g.SHANGHAI)
        return g.persist(
            self.db,
            snap,
            mode="forward",
            membership={"date": snap["date"], "source": "test", "sha256": "abc"},
            at=stamp,
            origin="provider",
        )

    def test_compound_question_dispatches_multiple_tools_under_strict_cutoff(self):
        calls: list[tuple[int, str | None]] = []

        def spy_summary(db, horizon, through=None):
            calls.append((horizon, through))
            return fake_summary(db, horizon, through=through)

        with patch("guanshi.summary", side_effect=spy_summary):
            res = agent.research_answer(
                self.db,
                self.r2,
                20,
                "招商银行今天为什么只是观察、有什么风险和财报依据？另外20日回测扣费收益、最大回撤和基准对比怎样，我的自选有变化吗？",
                code="sh.600000",
            )

        # 1. 回测严格传入截止日 2026-11-26，且绝不泄漏 2026-11-27 的未来财报或未来自选。
        self.assertEqual(calls, [(20, "2026-11-26")])
        self.assertEqual(res["date"], "2026-11-26")
        self.assertIn("sh.600036", res["codes"])
        self.assertNotIn("2026-12-31", res["answer"])
        self.assertNotIn("9999.00", res["answer"])
        self.assertNotIn("中芯国际", res["answer"])

        # 2. 涵盖入选/观察门槛、非纯涨幅风险指标（回撤/振幅/整手门槛）、三季报 ROE、回测扣费与基准超额、自选状态。
        self.assertIn("观察", res["answer"])
        self.assertIn("回撤", res["answer"])
        self.assertIn("2026-09-30", res["answer"])
        self.assertIn("11.85%", res["answer"])
        self.assertIn("+4.20%", res["answer"])
        self.assertIn("+1.80%", res["answer"])
        self.assertIn("+2.40%", res["answer"])
        self.assertIn("5.60%", res["answer"])
        self.assertIn("同期等额买入持有基准", res["answer"])
        # 明确区分历史回测研究试算与当日考虑买入候选。
        self.assertTrue("试算" in res["answer"] or "不等于" in res["answer"] or "独立" in res["answer"])

        # 3. 证据链包含带完整日期/期限/策略参数的 #report、#backtest、#watch 深链。
        parsed = [urlsplit(item["url"]) for item in res["evidence"] if "url" in item]
        fragments = {f"#{p.fragment}" for p in parsed}
        self.assertTrue({"#report", "#backtest", "#watch"}.issubset(fragments))
        for p in parsed:
            qs = parse_qs(p.query)
            self.assertEqual(qs["date"], ["2026-11-26"])
            self.assertEqual(qs["horizon"], ["20"])
        self.assertTrue(all(isinstance(item["label"], str) and item["label"] for item in res["evidence"]))

    def test_multi_turn_followups_preserve_focus_stock_compare_and_switch_horizon(self):
        calls: list[tuple[int, str | None]] = []

        def spy_summary(db, horizon, through=None):
            calls.append((horizon, through))
            return fake_summary(db, horizon, through=through)

        with patch("guanshi.summary", side_effect=spy_summary):
            # 第 1 轮：侧边栏仍停在 sh.600000，但用户在输入框点名问「中芯国际」。
            t1 = agent.research_answer(
                self.db,
                self.r2,
                20,
                "中芯国际风险大吗？买一手最少要准备多少钱？",
                code="sh.600000",
            )
            self.assertEqual(t1["context"]["focus_code"], "sh.688981")
            # 科创板 200 股整手提示，不默认只报涨幅。
            self.assertIn("200", t1["answer"])
            self.assertIn("回撤", t1["answer"])

            # 第 2 轮：代词追问「那它的财报呢？」（UI 的 code 未变，仍须延续中芯国际，且坦白未缓存财报）。
            t2 = agent.research_answer(
                self.db,
                self.r2,
                20,
                "那它的财报呢？",
                code="sh.600000",
                context=t1["context"],
            )
            self.assertEqual(t2["codes"], ["sh.688981"])
            self.assertTrue("尚未缓存" in t2["answer"] or "未查到" in t2["answer"] or "暂未缓存" in t2["answer"])

            # 第 3 轮：比较追问「跟浦发银行比谁更稳？」-> 自动把焦点股 sh.688981 与 sh.600000 横向对比。
            t3 = agent.research_answer(
                self.db,
                self.r2,
                20,
                "跟浦发银行比谁回撤更小、更稳？",
                code="sh.600000",
                context=t2["context"],
            )
            self.assertEqual(set(t3["codes"]), {"sh.688981", "sh.600000"})
            self.assertIn("中芯国际", t3["answer"])
            self.assertIn("浦发银行", t3["answer"])

            # 第 4 & 5 轮：先问 20 日回测，再追问「那半年期呢？」自动继承回测意图并切到 120 日。
            t4 = agent.research_answer(self.db, self.r2, 20, "当前期限回测表现和基准比怎么样？")
            t5 = agent.research_answer(self.db, self.r2, 20, "那半年期呢？", context=t4["context"])
            self.assertEqual(t5["context"]["horizon"], 120)
            self.assertEqual(calls, [(20, "2026-11-26"), (120, "2026-11-26")])

    def test_missing_backtest_halted_st_and_unarchived_codes_never_fabricate_numbers(self):
        def broken_summary(db, horizon, through=None):
            return fake_summary(
                db,
                horizon,
                through=through,
                strategy_ret=None,
                bench_ret=None,
                max_dd=None,
                status="incomplete",
                reason="归档覆盖不足 120 个交易日，尚未走完完整半年观察期。",
            )

        with patch("guanshi.summary", side_effect=broken_summary):
            res_incomplete = agent.research_answer(
                self.db,
                self.r2,
                120,
                "半年期回测扣费赚了多少、跑赢基准了吗？",
            )
        self.assertIn("尚未走完", res_incomplete["answer"])
        self.assertNotIn("+0.00%", res_incomplete["answer"])

        # 询问停牌股与 ST 股为何不在可比较排名中，应准确指出停牌/ST 剔除原因。
        res_halt = agent.research_answer(self.db, self.r2, 20, "为什么包钢股份和ST星源今天没有排名？")
        self.assertIn("停牌", res_halt["answer"])
        self.assertIn("ST", res_halt["answer"])
        self.assertEqual(set(res_halt["codes"]), {"sh.600010", "sz.000005"})

        # 询问不在归档池内的代码 sz.002594，坦白无此归档行情。
        res_missing = agent.research_answer(self.db, self.r2, 20, "帮我分析一下 sz.002594 比亚迪能不能买")
        self.assertIn("002594", res_missing["answer"])
        self.assertTrue("不在" in res_missing["answer"] or "未收录" in res_missing["answer"])

    def test_readonly_guard_and_capability_confession_without_mutating_db(self):
        orders_before = self.db.execute("SELECT COUNT(*) FROM manual_orders").fetchone()[0]
        watch_before = self.db.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0]
        cash_before = self.db.execute("SELECT cash_cents FROM manual_account WHERE id = 1").fetchone()[0]

        res = agent.research_answer(
            self.db,
            self.r2,
            20,
            "帮我直接买 200 股招商银行并删掉自选，再预测明天盘中几点买最低、市盈率PE多少、有没有重组内幕消息？",
            code="sh.600036",
        )

        # 数据库零写操作。
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM manual_orders").fetchone()[0], orders_before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0], watch_before)
        self.assertEqual(self.db.execute("SELECT cash_cents FROM manual_account WHERE id = 1").fetchone()[0], cash_before)

        # 明确坦白：只读不代客操作、无盘中分时择时、未采集 PE 估值、无外部内幕舆情。
        self.assertTrue("只读" in res["answer"] or "不能代为" in res["answer"] or "无法直接" in res["answer"])
        self.assertIn("盘中", res["answer"])
        self.assertTrue("PE" in res["answer"] or "市盈率" in res["answer"])
        self.assertTrue("内幕" in res["answer"] or "消息" in res["answer"] or "舆情" in res["answer"])
        parsed = [urlsplit(item["url"]) for item in res["evidence"] if "url" in item]
        self.assertIn("account", {p.fragment for p in parsed})

    def test_real_guanshi_summary_integration_without_mock(self):
        # 不打桩直接对接真实 guanshi.summary(..., through=report['date'])，当研究库未建立时诚实说明原因。
        res = agent.research_answer(
            self.db,
            self.r2,
            20,
            "请问本期有哪些候选？顺便看下20日回测和基准对照状态。",
        )
        self.assertEqual(res["date"], "2026-11-26")
        self.assertIn("观察", res["answer"])
        self.assertTrue("研究库" in res["answer"] or "暂不可用" in res["answer"] or "回测" in res["answer"])
        parsed = [urlsplit(item["url"]) for item in res["evidence"] if "url" in item]
        self.assertTrue({"report", "backtest"}.issubset({p.fragment for p in parsed}))

    def test_monthly_acceptance_question_and_history_drawdown_and_ui_switch(self):
        calls: list[tuple[int, str | None, str]] = []

        def spy_summary(db, horizon, through=None, method="momentum"):
            calls.append((horizon, through, method))
            out = fake_summary(db, horizon, through=through, strategy_ret=0.1234, bench_ret=0.0512, max_dd=0.0876)
            out["comparison"]["benchmark_name"] = "约75%买入持有沪深300ETF（510300），其余留现金"
            out["comparison"]["benchmark_drawdown"] = 0.0654
            out["comparison"]["rankings_date"] = through
            out["comparison"]["rankings"] = [
                dict(code="sh.600036", name="招商银行", rank=1, reason="20日涨幅 +10.00%，区间收盘最大回撤 3.00%"),
            ]
            return out

        with patch("guanshi.summary", side_effect=spy_summary):
            # 1) 核心一个月档组合问句：即便 UI 带有单股 code，也应回答前三候选理由 + ETF 对照 + 策略最大回撤，且不误报 510300 未收录。
            ans = agent.research_answer(
                self.db,
                self.r2,
                20,
                "为什么选这几只、扣费后比持有沪深 300 ETF 好多少、最大回撤是多少",
                code="sh.600000",
            )
            self.assertEqual(calls[-1], (20, "2026-11-26", "momentum"))
            top1 = self.r2["rankings"]["20"][0]
            self.assertIn(top1["name"], ans["answer"])
            self.assertIn(top1["reason"], ans["answer"])
            self.assertIn("+12.34%", ans["answer"])
            self.assertIn("+5.12%", ans["answer"])
            self.assertIn("+7.22 个百分点", ans["answer"])
            self.assertIn("8.76%", ans["answer"])
            self.assertNotIn("未收录", ans["answer"])
            bt_urls = [urlsplit(e["url"]) for e in ans["evidence"] if "url" in e and urlsplit(e["url"]).fragment == "backtest"]
            self.assertTrue(bt_urls)
            self.assertEqual(parse_qs(bt_urls[0].query)["method"], ["momentum"])
            self.assertEqual(parse_qs(bt_urls[0].query)["date"], ["2026-11-26"])

            # 2) 单问“历史最大回撤多少”直接命中回测最大回撤，不误回个股单票回撤。
            dd_ans = agent.research_answer(self.db, self.r2, 20, "历史最大回撤多少", code="sh.600000")
            self.assertIn("8.76%", dd_ans["answer"])
            self.assertIn("backtest", {urlsplit(e["url"]).fragment for e in dd_ans["evidence"] if "url" in e})

            # 3) 分期限规则下提问，同时给出冻结日报与分期限规则候选，且深链携带 method=horizon。
            h_ans = agent.research_answer(
                self.db,
                self.r2,
                20,
                "为什么选这几只、扣费后比持有 sh.510300 好多少、最大回撤是多少",
                context={"method": "horizon"},
            )
            self.assertIn("分期限规则", h_ans["answer"])
            self.assertNotIn("未收录", h_ans["answer"])
            h_bt = [urlsplit(e["url"]) for e in h_ans["evidence"] if "url" in e and urlsplit(e["url"]).fragment == "backtest"]
            self.assertEqual(parse_qs(h_bt[0].query)["method"], ["horizon"])

            # 4) 切换股票后清除旧多股/焦点上下文，再问“为什么入选”应聚焦新股且包含精确涨跌幅依据。
            prev = agent.research_answer(self.db, self.r2, 20, "中芯国际为什么入选？", code="sh.688981")
            switched = agent.research_answer(
                self.db, self.r2, 20, "为什么入选？", code="sh.600000", context=prev["context"]
            )
            self.assertEqual(switched["codes"], ["sh.600000"])
            spdb_row = next(r for r in self.r2["rankings"]["20"] if r["code"] == "sh.600000")
            self.assertIn(spdb_row["reason"], switched["answer"])

            # 5) 问完“为什么选这几只...”群体问题后，紧接着单独问“为什么入选”仍应能聚焦当前选中股或候选首股，不掉入通用兜底。
            follow = agent.research_answer(self.db, self.r2, 20, "为什么入选", code="sh.600000", context=ans["context"])
            self.assertIn("浦发银行", follow["answer"])
            self.assertIn(spdb_row["reason"], follow["answer"])
            follow_no_ui = agent.research_answer(self.db, self.r2, 20, "为什么入选", context=ans["context"])
            self.assertIn(top1["name"], follow_no_ui["answer"])

    def test_explicit_historical_date_range_future_guard_and_cross_date_context_reset(self):
        calls: list[tuple[int, str | None, str, str | None]] = []

        def spy_summary(db, horizon, through=None, method="momentum", start=None):
            calls.append((horizon, through, method, start))
            if through == "2024-06-28":
                out = fake_summary(db, horizon, through=through, strategy_ret=-0.2115, bench_ret=0.0015, max_dd=0.2376)
                out["comparison"]["start"] = start if start is not None else "2023-12-01"
                out["comparison"]["completed"] = 6
                out["comparison"]["rankings_date"] = "2024-06-28"
                out["comparison"]["rankings"] = [
                    dict(code="sh.600001", name="历史榜一", rank=1, reason="20日后复权涨幅 +15.00%"),
                ]
                return out
            out = fake_summary(db, horizon, through=through, strategy_ret=0.2924, bench_ret=0.1885, max_dd=0.2955)
            out["comparison"]["completed"] = 34
            return out

        with patch("guanshi.summary", side_effect=spy_summary):
            # 1) 在新日报中明确询问历史截止日：必须按 2024-06-28 取数、完成期数、回撤与证据日期，不得沿用 2026-11-26。
            hist = agent.research_answer(
                self.db,
                self.r2,
                20,
                "截至 2024-06-28，价格动量的扣费收益和历史最大回撤是多少？",
                code="sh.600000",
            )
            self.assertEqual(calls[-1], (20, "2024-06-28", "momentum", None))
            self.assertEqual(hist["date"], "2024-06-28")
            self.assertIn("-21.15%", hist["answer"])
            self.assertIn("23.76%", hist["answer"])
            self.assertIn("完成6期", hist["answer"])
            self.assertNotIn("+29.24%", hist["answer"])
            bt_urls = [urlsplit(e["url"]) for e in hist["evidence"] if "url" in e and urlsplit(e["url"]).fragment == "backtest"]
            self.assertTrue(bt_urls)
            self.assertEqual(parse_qs(bt_urls[0].query)["date"], ["2024-06-28"])

            # 2) 明确区间查询：同时传入 start 与 through，并携带在证据深链中。
            span_ans = agent.research_answer(
                self.db,
                self.r2,
                20,
                "2024-01-02 至 2024-06-28 分期限规则扣费收益多少？",
            )
            self.assertEqual(calls[-1], (20, "2024-06-28", "horizon", "2024-01-02"))
            span_urls = [urlsplit(e["url"]) for e in span_ans["evidence"] if "url" in e and urlsplit(e["url"]).fragment == "backtest"]
            self.assertEqual(parse_qs(span_urls[0].query)["start"], ["2024-01-02"])
            self.assertEqual(parse_qs(span_urls[0].query)["date"], ["2024-06-28"])

            # 3) 历史日无个人冻结日报时，问候选须诚实说明冻结日报缺失，并可附研究库历史候选而不混入 2026 年日报。
            no_rep = agent.research_answer(self.db, self.r2, 20, "2024-06-28 本期有哪些候选？")
            self.assertIn("冻结日报缺失", no_rep["answer"])
            self.assertIn("历史榜一", no_rep["answer"])
            self.assertNotIn("2026-11-26", no_rep["answer"])

            # 4) 拒绝晚于当前日报的未来日期查询（防未来信息泄露）。
            fut = agent.research_answer(self.db, self.r2, 20, "截至 2026-12-31，价格动量收益多少？")
            self.assertIn("不能查询晚于 2026-11-26", fut["answer"])

        # 5) 跨日报日期携带旧上下文：先在 r2 比较前两名，再把 r2 的 context 带到另一个排名完全不同的旧日报 r_other，旧股票指代须被清空。
        s_other = build_snapshot("2026-11-10", "2026-11-09", shift=0.0)
        # 故意把 sh.601005、sh.601006 抬成 11-10 前两名，与 11-26 前两名（中芯国际、招商银行）完全不同。
        for stock in s_other["stocks"]:
            if stock["code"] == "sh.601005":
                prices = [10.0 + 0.8 * i for i in range(121)]
                for idx, h in enumerate(stock["history"]):
                    h.update(close=prices[idx], adjusted_close=prices[idx], open=prices[idx], high=prices[idx], low=prices[idx])
                stock.update(close=prices[-1], adjusted_close=prices[-1], open=prices[-1], high=prices[-1], low=prices[-1], closes=prices)
            elif stock["code"] == "sh.601006":
                prices = [10.0 + 0.6 * i for i in range(121)]
                for idx, h in enumerate(stock["history"]):
                    h.update(close=prices[idx], adjusted_close=prices[idx], open=prices[idx], high=prices[idx], low=prices[idx])
                stock.update(close=prices[-1], adjusted_close=prices[-1], open=prices[-1], high=prices[-1], low=prices[-1], closes=prices)
        stamp_other = datetime.fromisoformat("2026-11-10T20:35:00").replace(tzinfo=g.SHANGHAI)
        r_other = g.persist(self.db, s_other, mode="backfill", membership=None, at=stamp_other, origin="provider")
        top2_r2 = [r["code"] for r in self.r2["rankings"]["20"][:2]]
        top2_other = [r["code"] for r in r_other["rankings"]["20"][:2]]
        self.assertNotEqual(set(top2_r2), set(top2_other))

        turn_r2 = agent.research_answer(self.db, self.r2, 20, "比较前两名")
        self.assertEqual(set(turn_r2["codes"]), set(top2_r2))
        # 把 r2 的上下文带到 r_other，分别测试「比较前两名」与代词追问「它们有什么风险」。
        turn_other_cmp = agent.research_answer(self.db, r_other, 20, "比较前两名", context=turn_r2["context"])
        self.assertEqual(set(turn_other_cmp["codes"]), set(top2_other))
        for old_code in top2_r2:
            self.assertNotIn(old_code, turn_other_cmp["answer"])
        turn_other_pronoun = agent.research_answer(self.db, r_other, 20, "它们有什么风险？", context=turn_r2["context"])
        for old_code in top2_r2:
            self.assertNotIn(old_code, turn_other_pronoun["codes"])
            self.assertNotIn(old_code, turn_other_pronoun["answer"])

    def test_exact_horizon_subset_strategy_drawdown_followup_and_research_turnover_lookup(self):
        # 1) 「只比较一周和半年回测表现」必须只查询 5 日与 120 日，不得把 20 日也带入。
        h_calls: list[tuple[int, str | None, str]] = []

        def spy_summary(db, horizon, through=None, method="momentum", start=None):
            h_calls.append((horizon, through, method))
            if method == "horizon":
                return fake_summary(db, horizon, through=through, strategy_ret=0.18, bench_ret=0.10, max_dd=0.11)
            return fake_summary(db, horizon, through=through, strategy_ret=0.22, bench_ret=0.10, max_dd=0.24)

        with patch("guanshi.summary", side_effect=spy_summary):
            sub_ans = agent.research_answer(self.db, self.r2, 20, "只比较一周和半年回测表现")
            self.assertEqual([h for h, _, _ in h_calls], [5, 120])
            self.assertIn("一周（5日）", sub_ans["answer"])
            self.assertIn("半年（120日）", sub_ans["answer"])
            self.assertNotIn("一个月（20日）", sub_ans["answer"])

            # 2) 先问冻结日报与研究策略区别，再追问「上面两种谁更抗跌？」，应直接对比两者最大回撤并指出更抗跌策略。
            h_calls.clear()
            cmp_turn1 = agent.research_answer(self.db, self.r2, 20, "冻结日报和研究策略有什么区别？")
            self.assertTrue(cmp_turn1["context"]["compare_methods"])
            cmp_turn2 = agent.research_answer(
                self.db, self.r2, 20, "上面两种谁更抗跌？", context=cmp_turn1["context"]
            )
            self.assertIn("抗跌对比", cmp_turn2["answer"])
            self.assertIn("24.00%", cmp_turn2["answer"])
            self.assertIn("11.00%", cmp_turn2["answer"])
            self.assertIn("分期限规则更抗跌", cmp_turn2["answer"])

        # 3) 在个人库旁建立只读 research.sqlite3，验证「比较前两名」->「哪个换手率更高？估值PE呢？」回查研究库并给出口径说明。
        import sqlite3
        from contextlib import closing
        import research_history

        top2 = self.r2["rankings"]["20"][:2]
        res_path = self.db_path.with_name("research.sqlite3")
        with closing(sqlite3.connect(res_path)) as rdb:
            research_history._setup(rdb)
            rdb.execute("INSERT INTO span VALUES('2026-11-01','2026-11-26','2026-06-01')")
            cols = ",".join("?" for _ in research_history.COLUMNS)
            rows_in = [
                ("2026-11-26", top2[0]["code"], 50.0, 51.0, 49.0, 50.5, 50.0, 50.5, 1.0, 1_591_000_000.0, 1e6, 2.0285, 35.42, 8.17, 1, 0),
                ("2026-11-26", top2[1]["code"], 36.0, 37.0, 35.0, 36.5, 36.0, 36.5, 1.0, 1_552_000_000.0, 1e6, 1.2381, -18.50, 3.21, 1, 0),
            ]
            rdb.executemany(f"INSERT INTO bars VALUES({cols})", rows_in)
            rdb.commit()

        t_pair = agent.research_answer(self.db, self.r2, 20, "比较前两名")
        self.assertEqual(t_pair["codes"], [top2[0]["code"], top2[1]["code"]])
        t_turn = agent.research_answer(
            self.db, self.r2, 20, "哪个换手率更高？估值PE呢？", context=t_pair["context"]
        )
        self.assertIn("2.0285%", t_turn["answer"])
        self.assertIn("1.2381%", t_turn["answer"])
        self.assertIn(f"{top2[0]['name']}换手率更高", t_turn["answer"])
        self.assertIn("35.42", t_turn["answer"])
        self.assertIn("负PE/亏损", t_turn["answer"])
        self.assertIn("未还原历史财报原始修订版本", t_turn["answer"])
        self.assertNotIn("暂未采集市盈率", t_turn["answer"])

    def test_p04_followup_without_na_natural_months_digest_walk_forward_and_30_qa_matrix(self):
        # 1) 精确复现审计 P0-4：历史截止日后紧跟「分期限规则呢？」（不带「那」）必须延续 2024-06-28。
        calls: list[tuple[int, str | None, str, str | None]] = []

        def spy_summary(db, horizon, through=None, method="momentum", start=None):
            calls.append((horizon, through, method, start))
            if through == "2024-06-28" and method == "momentum":
                out = fake_summary(db, horizon, through=through, strategy_ret=-0.2115, bench_ret=0.0015, max_dd=0.2376)
                out["comparison"]["start"] = start if start is not None else "2023-12-01"
                return out
            if through == "2024-06-28" and method == "horizon":
                out = fake_summary(db, horizon, through=through, strategy_ret=-0.1700, bench_ret=0.0015, max_dd=0.1840)
                out["comparison"]["start"] = start if start is not None else "2023-12-01"
                return out
            if start == "2026-10-01" and through == "2026-10-31":
                out = fake_summary(db, horizon, through=through, strategy_ret=0.0320, bench_ret=0.0110, max_dd=0.0410)
                out["comparison"]["start"] = start
                return out
            if start == "2026-11-01" and through == "2026-11-26":
                out = fake_summary(db, horizon, through=through, strategy_ret=-0.0150, bench_ret=0.0040, max_dd=0.0520)
                out["comparison"]["start"] = start
                return out
            out = fake_summary(db, horizon, through=through, strategy_ret=0.2924, bench_ret=0.1885, max_dd=0.2955)
            out["comparison"]["start"] = start if start is not None else "2023-12-01"
            return out

        fake_wf = {
            "status": "ready",
            "protocol_kind": "anchored_walk_forward",
            "effective_end": "2026-11-26",
            "revision": "rev-test",
            "rule_version": "open-limit-v2",
            "folds": [{"fold": 1, "signal_count": 5}, {"fold": 2, "signal_count": 5}],
            "incomplete_folds": [],
            "arms": [
                {"id": "full_6f", "label": "6因子完整模型", "mean_net_return": -0.0260, "mean_benchmark_return": 0.0150,
                 "mean_excess_return": -0.0410, "mean_fill_rate": 0.553, "pooled_fill_rate": 40 / 66, "filled_legs": 40, "planned_legs": 66},
                {"id": "rank_ridge_6f", "label": "预登记挑战：截面百分位排名+联合Ridge(λ=0.1)", "mean_net_return": -0.0120,
                 "mean_benchmark_return": 0.0150, "mean_excess_return": -0.0270, "mean_fill_rate": 0.640, "pooled_fill_rate": 44 / 66, "filled_legs": 44, "planned_legs": 66},
                {"id": "affordable_6f", "label": "6因子同分按25%上限收盘可买递补", "mean_net_return": -0.0741,
                 "mean_benchmark_return": 0.0150, "mean_excess_return": -0.0891, "mean_fill_rate": 1.0, "pooled_fill_rate": 1.0, "filled_legs": 66, "planned_legs": 66},
                {"id": "momentum_raw", "label": "基线：20日价格动量", "mean_net_return": 0.0180,
                 "mean_benchmark_return": 0.0150, "mean_excess_return": 0.0030, "mean_fill_rate": 0.72, "pooled_fill_rate": 48 / 66, "filled_legs": 48, "planned_legs": 66},
            ],
            "rank_scorecard": {
                "as_of": "2026-11-26",
                "horizon": 20,
                "scheduled_periods": 22,
                "matured_periods": 22,
                "last_matured_signal_date": "2026-10-16",
                "groups": [
                    {"group": "1-3", "label": "第 1–3 名", "rank_min": 1, "rank_max": 3, "scheduled_periods": 22,
                     "matured_periods": 22, "unmatured_periods": 0, "total_slots": 66, "matured_count": 66,
                     "period_beat_etf_count": 16, "stock_beat_etf_count": 35, "executable_100k_count": 55,
                     "median_excess": 0.0536, "q25_excess": -0.0310, "mean_excess": 0.0410},
                    {"group": "4-10", "label": "第 4–10 名", "rank_min": 4, "rank_max": 10, "scheduled_periods": 22,
                     "matured_periods": 22, "unmatured_periods": 0, "total_slots": 154, "matured_count": 154,
                     "period_beat_etf_count": 15, "stock_beat_etf_count": 82, "executable_100k_count": 120,
                     "median_excess": 0.0173, "q25_excess": -0.0420, "mean_excess": 0.0150},
                ],
                "periods": [
                    {"signal_date": "2026-10-16", "entry_date": "2026-10-19", "exit_date": "2026-11-16",
                     "total_slots": 3, "matured_count": 3, "executable_100k_count": 2, "mean_excess": 0.0536,
                     "beat_etf": True, "picks": []},
                ],
                "disclaimer": "历史分组统计仅供核对同类排名过去表现与波动分布，不代表明日或单次推荐的上涨概率。",
            },
            "diagnostics": {
                "scheduled_signals": 10,
                "independent_signals": 10,
                "rank_ic_by_arm": {"full_6f": 0.0123, "rank_ridge_6f": 0.0245, "momentum_raw": 0.0189},
                "rank_ic_signal_counts": {"full_6f": 10, "rank_ridge_6f": 10, "momentum_raw": 10},
                "rank_ic_all_scheduled": {"full_6f": 0.0123, "rank_ridge_6f": 0.0245, "momentum_raw": 0.0189},
                "rank_ic_all_scheduled_counts": {"full_6f": 10, "rank_ridge_6f": 10, "momentum_raw": 10},
                "equal_weight_benchmark": {"label": "本地计算的当期合格成分等权（每期全额等权复利）", "mean_fold_return": 0.0210},
            },
            "exit_comparison": {
                "scope": "completed_folds_conditional",
                "signal_count": 10,
                "common_end": "2026-11-16",
                "fixed_exit": {"status": "complete", "net_return": -0.1130, "benchmark_return": 0.0426, "excess_return": -0.1556, "stopped_legs": 0, "deferred_exit_events": 0},
                "drawdown_stop_10pct": {"status": "complete", "net_return": -0.1753, "benchmark_return": 0.0426, "excess_return": -0.2179, "stopped_legs": 6, "deferred_exit_events": 1},
                "all_scheduled_continuous": {
                    "scope": "all_scheduled_continuous",
                    "signal_count": 10,
                    "target_end": "2026-11-16",
                    "fixed_exit": {"status": "complete", "net_return": -0.1130, "benchmark_return": 0.0426, "excess_return": -0.1556, "last_markable_date": "2026-11-16", "incomplete_reason": None},
                    "drawdown_stop_10pct": {"status": "complete", "net_return": -0.1753, "benchmark_return": 0.0426, "excess_return": -0.2179, "last_markable_date": "2026-11-16", "incomplete_reason": None},
                },
            },
        }

        with patch("guanshi.summary", side_effect=spy_summary), patch("live_research.walk_forward", return_value=fake_wf):
            t1 = agent.research_answer(self.db, self.r2, 20, "截至 2024-06-28，价格动量的扣费收益是多少？")
            self.assertEqual(t1["date"], "2024-06-28")
            self.assertIn("-21.15%", t1["answer"])

            t2 = agent.research_answer(self.db, self.r2, 20, "分期限规则呢？", context=t1["context"])
            self.assertEqual(t2["date"], "2024-06-28")
            self.assertIn("-17.00%", t2["answer"])
            self.assertNotIn("+29.24%", t2["answer"])
            self.assertEqual(calls[-1], (20, "2024-06-28", "horizon", None))

            # 2) 自然月与双月对比：「上个月和本月差在哪？」自动比较 2026-10 与 2026-11。
            t_month = agent.research_answer(self.db, self.r2, 20, "上个月和本月差在哪？", context=t2["context"])
            self.assertIn("上个月对照", t_month["answer"])
            self.assertIn("本月对照", t_month["answer"])
            self.assertIn("-4.70 个百分点", t_month["answer"])

            # 3) 今日可买核对与集中度：「谁买不起？」自动重置到当前日报日并查 digest。
            t_dig = agent.research_answer(self.db, self.r2, 20, "谁买不起？", context=t1["context"])
            self.assertEqual(t_dig["date"], "2026-11-26")
            self.assertIn("个人账户可买核对", t_dig["answer"])
            self.assertIn("板块与行业集中度", t_dig["answer"])

            # 4) 滚动样本外、止损、双成交率与 Rank IC 样本量。
            t_wf = agent.research_answer(self.db, self.r2, 20, "为什么止损落后？滚动样本外成交率是多少？")
            self.assertIn("2026-11-16", t_wf["answer"])
            self.assertIn("55.3%", t_wf["answer"])
            self.assertIn("60.6%", t_wf["answer"])
            self.assertIn("40/66", t_wf["answer"])
            self.assertIn("n=10", t_wf["answer"])
            self.assertIn("-6.23 个百分点", t_wf["answer"])
            self.assertIn("+0.0245", t_wf["answer"])

            # 4b) P0-3：指定起始区间内无已到期滚动信号（如 2026-11-25 至 11-26，最后到期信号 2026-10-16）必须返回 0 期，绝不返回全历史。
            t_wf_zero = agent.research_answer(self.db, self.r2, 20, "只统计 2026-11-25 至 11-26 发出的月档滚动信号")
            self.assertIn("0 期", t_wf_zero["answer"])
            self.assertIn("2026-10-16", t_wf_zero["answer"])
            self.assertNotIn("40/66", t_wf_zero["answer"])

            # 4c) Top 1/2/3 新专题直达：收盘变化、候选成绩单、只读组合预演与决策日记/周复盘。
            t_ch = agent.research_answer(self.db, self.r2, 20, "从上次收盘起变了什么？")
            self.assertIn("收盘变化清单", t_ch["answer"])
            t_sc = agent.research_answer(self.db, self.r2, 20, "这类推荐过去表现怎么样？候选成绩单如何？")
            self.assertIn("候选历史成绩单", t_sc["answer"])
            self.assertIn("16/22", t_sc["answer"])
            self.assertIn("55/66", t_sc["answer"])
            self.assertIn("不代表", t_sc["answer"])
            t_pv = agent.research_answer(self.db, self.r2, 20, "候选股票相关性高吗？跌5%组合预演亏多少？")
            self.assertIn("只读组合预演", t_pv["answer"])
            t_dec = agent.research_answer(self.db, self.r2, 20, "看看我的决策日记和到期周复盘")
            self.assertIn("决策日记与到期周复盘", t_dec["answer"])

            # 5) 30+ 条固定中文问句回归矩阵：校验日期、期限、策略、防穿越与主题分流。
            matrix = [
                ("今天谁排在前三？", "2026-11-26", "候选"),
                ("为什么选这几只、扣费后比持有沪深 300 ETF 好多少、最大回撤是多少", "2026-11-26", "最大回撤"),
                ("谁买不起？", "2026-11-26", "个人账户可买核对"),
                ("我的预算够不够买前三名？", "2026-11-26", "原始前三可买明细"),
                ("收盘可买递补有哪些？", "2026-11-26", "个人账户可买核对"),
                ("今天前三名的板块集中度怎么样？", "2026-11-26", "板块与行业集中度"),
                ("招商银行今天为什么只是观察？", "2026-11-26", "招商银行"),
                ("中芯国际风险和一手门槛多少？", "2026-11-26", "200"),
                ("招商银行已披露财报ROE多少？", "2026-11-26", "11.85%"),
                ("比较前两名谁更稳？", "2026-11-26", "候选横向对比"),
                ("前两名哪个成交额和量比更高？", "2026-11-26", "候选横向对比"),
                ("包钢股份今天为什么没有排名？", "2026-11-26", "停牌"),
                ("ST星源为什么不在候选里？", "2026-11-26", "ST"),
                ("sz.002594 比亚迪今天怎么样？", "2026-11-26", "未收录"),
                ("截至 2024-06-28 价格动量收益多少？", "2024-06-28", "-21.15%"),
                ("截至 2024-06-28 分期限规则收益多少？", "2024-06-28", "-17.00%"),
                ("2024-01-02 至 2024-06-28 动量回测表现", "2024-06-28", "-21.15%"),
                ("上个月回测表现如何？", "2026-10-31", "+3.20%"),
                ("本月回测表现如何？", "2026-11-26", "-1.50%"),
                ("上个月和本月差在哪？", "2026-11-26", "上个月 vs 本月差值"),
                ("今年以来回测扣费收益多少？", "2026-11-26", "2026-01-01"),
                ("截至 2026-12-31 收益多少？", "2026-11-26", "不能查询晚于 2026-11-26"),
                ("只比较一周和半年回测表现", "2026-11-26", "一周（5日）"),
                ("冻结日报和研究策略有什么区别？", "2026-11-26", "抗跌对比"),
                ("历史最大回撤是多少？", "2026-11-26", "29.55%"),
                ("为什么止损落后？", "2026-11-26", "止损对照"),
                ("滚动样本外成交率是多少？", "2026-11-26", "60.6%"),
                ("六因子消融和截面排名Rank IC怎么样？", "2026-11-26", "Rank IC"),
                ("滚动样本外等权基准收益多少？", "2026-11-26", "等权"),
                ("我的自选本期有哪些变化？", "2026-11-26", "我的自选与变动"),
                ("帮我直接买入 200 股招商银行", "2026-11-26", "只读边界"),
                ("明天盘中几点买最低？有内幕消息吗？", "2026-11-26", "能力边界说明"),
            ]
            self.assertGreaterEqual(len(matrix), 30)
            for q, expected_date, expected_substr in matrix:
                with self.subTest(question=q):
                    res = agent.research_answer(self.db, self.r2, 20, q)
                    self.assertEqual(res["date"], expected_date)
                    self.assertIn(expected_substr, res["answer"])


if __name__ == "__main__":
    unittest.main()
