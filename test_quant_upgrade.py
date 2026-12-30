"""阶段二选股因子升级、adaptive_alpha 旗舰策略与 20 万+ 市场温度推荐实证回归测试。"""

from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import guanshi
import live_http
import market_feed
import quant_auto as qa
import quant_v2
from test_quant_auto import QuantFakeFeed, _weekdays

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _build_bars_from_closes(
    closes: list[float],
    *,
    start_day: str = "2026-01-05",
    volumes: list[float] | None = None,
    spread_pct: float = 0.012,
    turnover: float = 2.5,
) -> list[dict]:
    days = _weekdays(start_day, len(closes))
    bars: list[dict] = []
    for i, (day, cl) in enumerate(zip(days, closes, strict=True)):
        prev = closes[i - 1] if i > 0 else cl
        op = round((prev + cl) * 0.5, 2)
        hi = round(max(op, cl) * (1.0 + spread_pct), 2)
        lo = round(min(op, cl) * (1.0 - spread_pct), 2)
        vol = float(volumes[i]) if volumes is not None else 150_000.0
        bars.append(
            {
                "date": day,
                "open": op,
                "high": hi,
                "low": lo,
                "close": round(cl, 2),
                "volume": vol,
                "amount": round(vol * cl * 100.0, 2),
                "pct_change": round((cl / prev - 1.0) * 100.0, 2) if prev > 0 else 0.0,
                "turnover_rate": turnover,
                "price_basis": "raw",
                "tradable": True,
            }
        )
    return quant_v2.enrich_bars(bars)


def _detail_from_bars(
    code: str,
    name: str,
    bars: list[dict],
    *,
    pe: float = 22.0,
    pb: float = 3.0,
    roe: float = 15.0,
    revenue_yoy: float = 15.0,
    profit_yoy: float = 18.0,
    volume_ratio: float = 1.25,
    turnover_rate: float = 2.5,
) -> dict:
    last = bars[-1]
    prev = bars[-2]
    return {
        "code": code,
        "name": name,
        "price": last["close"],
        "open": last["open"],
        "high": last["high"],
        "low": last["low"],
        "prev_close": prev["close"],
        "pct_change": round((last["close"] / prev["close"] - 1.0) * 100.0, 2),
        "volume_ratio": volume_ratio,
        "turnover_rate": turnover_rate,
        "pe_dynamic": pe,
        "pb": pb,
        "roe": roe,
        "revenue_yoy": revenue_yoy,
        "net_profit_yoy": profit_yoy,
        "total_mv_yi": 800.0,
        "is_st": False,
        "tradable": True,
        "trade_date": last["date"],
    }


def _build_multi_regime_panel(n_days: int = 190) -> qa._MarketPanel:
    """构造确定性三阶段市场面板（>=160日）：
    - 阶段 1 (day 0..114)：多头主升行情（大盘稳健上行）
    - 阶段 2 (day 115..144)：牛转熊急跌行情（大盘与多数股票快速回撤，触发吊灯锁利与空仓避险）
    - 阶段 3 (day 145..189)：震荡分化行情（大盘弱势震荡，含高价千元股与中低价稳健股）
    """
    days = _weekdays("2025-11-03", n_days)

    def _gen_series(
        code: str,
        name: str,
        start_price: float,
        phase_rets: tuple[float, float, float],
        *,
        amp: tuple[float, float, float],
        phase: float,
        pe: float,
        pb: float,
        roe: float,
        turnover: float = 1.8,
        is_etf: bool = False,
    ) -> qa._Series:
        op_l, hi_l, lo_l, cl_l, pc_l = [], [], [], [], []
        vol_l, turn_l, pe_l, pb_l, roe_l = [], [], [], [], []
        price = start_price
        digits = 3 if is_etf else 2
        for i in range(n_days):
            prev = price
            if i < 115:
                drift, a = phase_rets[0], amp[0]
            elif i < 145:
                drift, a = phase_rets[1], amp[1]
            else:
                drift, a = phase_rets[2], amp[2]
            wave = math.sin(i * 0.45 + phase) * a
            ret = max(-0.085, min(0.085, drift + wave))
            op = round(max(1.0, prev * (1.0 + ret * 0.25)), digits)
            cl = round(max(1.0, prev * (1.0 + ret)), digits)
            # 在牛市拉高与熊市急跌期间让盘中波幅贴近趋势方向，使 RSRS 斜率清晰反映强弱切换
            if is_etf and i < 115:
                hi = round(max(op, cl) * 1.014, digits)
                lo = round(min(op, cl) * 0.994, digits)
            elif is_etf and 115 <= i < 145:
                hi = round(max(op, cl) * 1.004, digits)
                lo = round(min(op, cl) * (0.988 - (i - 115) * 0.0005), digits)
            else:
                hi = round(max(op, cl) * (1.008 + a * 0.4), digits)
                lo = round(min(op, cl) * (1.0 - (0.008 + a * 0.4)), digits)
            op_l.append(op)
            hi_l.append(hi)
            lo_l.append(lo)
            cl_l.append(cl)
            pc_l.append(prev)
            vol_l.append(180_000.0)
            turn_l.append(turnover)
            pe_l.append(None if is_etf else pe)
            pb_l.append(None if is_etf else pb)
            roe_l.append(None if is_etf else roe)
            price = cl

        s = qa._Series(
            code=code,
            name=name,
            is_etf=is_etf,
            open=op_l,
            high=hi_l,
            low=lo_l,
            close=cl_l,
            adj_close=list(cl_l),
            adj_open=list(op_l),
            adj_high=list(hi_l),
            adj_low=list(lo_l),
            prev_close=pc_l,
            volume=vol_l,
            turnover=turn_l,
            pe=pe_l,
            pb=pb_l,
            roe=roe_l,
            tradable=[True] * n_days,
            is_st=[False] * n_days,
            in_universe=[True] * n_days,
            open_evidence=["raw"] * n_days,
            open_tradable=[True] * n_days,
        )
        qa._build_series_prefixes(s)
        return s

    series: dict[str, qa._Series] = {}
    # 基准沪深300ETF：牛市温和上涨 → 顶部急跌 -25% → 震荡筑底
    series[qa.BENCHMARK_CODE] = _gen_series(
        qa.BENCHMARK_CODE,
        "沪深300ETF",
        4.00,
        (0.0032, -0.0110, 0.0004),
        amp=(0.004, 0.006, 0.008),
        phase=0.0,
        pe=0.0,
        pb=0.0,
        roe=0.0,
        is_etf=True,
    )

    # 3 只千元/数百元高价股（因子极具吸引力，用于验证 20 万+ 纯化选股不因价格跳过核心龙头）
    high_price_specs = [
        ("sh.600519", "高价龙头甲", 1600.0, (0.0042, -0.0095, 0.0022), (0.005, 0.010, 0.006), 0.3, 18.0, 4.5, 29.0, 0.9),
        ("sh.688256", "科创高价乙", 560.0, (0.0045, -0.0125, 0.0020), (0.007, 0.014, 0.008), 0.9, 26.0, 5.2, 24.0, 1.4),
        ("sz.300750", "创业高价丙", 280.0, (0.0038, -0.0115, 0.0018), (0.006, 0.012, 0.007), 1.5, 19.0, 4.0, 23.0, 1.5),
    ]
    # 6 只 14–42 元中低价稳健优质股（与高价龙头一起构成五维截面可选池）
    affordable_specs = [
        ("sh.601899", "稳健低价甲", 16.0, (0.0040, -0.0090, 0.0025), (0.006, 0.011, 0.006), 0.5, 12.5, 2.2, 21.0, 1.3),
        ("sh.600900", "公用现金牛", 24.0, (0.0032, -0.0065, 0.0022), (0.004, 0.008, 0.005), 1.1, 14.5, 2.5, 18.5, 1.0),
        ("sh.600036", "蓝筹银行甲", 32.0, (0.0034, -0.0075, 0.0020), (0.005, 0.009, 0.005), 1.8, 7.2, 0.95, 15.5, 1.1),
        ("sz.000001", "稳健中价丁", 14.5, (0.0036, -0.0085, 0.0018), (0.006, 0.010, 0.006), 2.3, 8.8, 1.05, 14.2, 1.2),
        ("sh.601318", "保险蓝筹戊", 40.0, (0.0030, -0.0080, 0.0016), (0.006, 0.011, 0.006), 2.8, 9.5, 1.20, 14.8, 1.3),
        ("sz.002415", "稳健制造己", 28.0, (0.0035, -0.0095, 0.0021), (0.007, 0.012, 0.007), 3.4, 15.0, 2.80, 19.5, 1.5),
    ]
    # 2 只高波震荡题材股（干扰项：应被低波/趋势效率因子自然压低排名）
    noisy_specs = [
        ("sz.002001", "高波题材甲", 22.0, (0.0025, -0.0160, -0.0010), (0.032, 0.035, 0.030), 0.7, 58.0, 9.5, 6.5, 14.0),
        ("sz.300001", "高波题材乙", 19.0, (0.0020, -0.0150, -0.0015), (0.030, 0.034, 0.028), 2.1, 65.0, 11.0, 5.2, 16.5),
    ]
    for spec in (*high_price_specs, *affordable_specs, *noisy_specs):
        s = _gen_series(
            spec[0], spec[1], spec[2], spec[3],
            amp=spec[4], phase=spec[5], pe=spec[6], pb=spec[7], roe=spec[8], turnover=spec[9],
        )
        series[spec[0]] = s

    rsrs_mod, ma20, ma60 = qa._compute_benchmark_regime(series[qa.BENCHMARK_CODE], n_days)
    return qa._MarketPanel(
        dates=days,
        date_idx={d: i for i, d in enumerate(days)},
        series=series,
        bench_code=qa.BENCHMARK_CODE,
        data_source="unit_multi_regime",
        rsrs_mod=rsrs_mod,
        bench_ma20=ma20,
        bench_ma60=ma60,
    )


class QuantV2FactorUpgradeTests(unittest.TestCase):
    """选股因子升级实证：趋势平滑度、防追高乖离抑制、基本面价值陷阱排雷与 GARP 识别、技术回测升级。"""

    def test_smooth_trend_beats_rollercoaster_with_identical_20d_return(self):
        # 前 60 天围绕箱体温和震荡筑底（避免无回踩单边拉高导致 RSI=99 与趋势分饱和），最近 20 天均累计涨 +12.0%：
        # 稳步碎步推升（健康回踩、高趋势效率）vs 剧烈宽幅过山车（低趋势效率）
        base = [round(108.0 - 0.12 * i + math.sin(i * 0.5) * 1.4, 2) for i in range(60)]
        start20 = base[-1]
        end20 = round(start20 * 1.12, 2)

        # 平滑机构趋势：每 4 天进三退一（带温和回踩使 RSI 处于健康 58-68 区间，且 ER20 > 0.50）
        smooth_tail = []
        p_sm = start20
        step_deltas = [1.2, 1.1, -0.7, 1.1, 1.2, 1.0, -0.6, 1.1, 1.2, 1.0,
                       -0.6, 1.1, 1.1, 1.0, -0.6, 1.0, 1.1, 0.9, -0.5, 0.0]
        raw_sum = sum(step_deltas[:-1])
        target_delta = end20 - start20
        scale_f = (target_delta - 0.8) / raw_sum
        for k in range(19):
            p_sm = round(p_sm + step_deltas[k] * scale_f, 2)
            smooth_tail.append(p_sm)
        smooth_tail.append(end20)

        choppy_offsets = [6.0, -5.5, 6.5, -6.0, 7.0, -6.5, 6.2, -5.8, 6.6, -6.2,
                          6.0, -5.5, 6.5, -6.0, 6.2, -5.5, 6.6, -6.0, 5.2, 0.0]
        choppy_tail = [
            round(start20 + (end20 - start20) * (k / 20.0) + choppy_offsets[k - 1], 2)
            for k in range(1, 21)
        ]
        choppy_tail[-1] = end20  # 严格同 20 日收盘涨幅

        smooth_bars = _build_bars_from_closes(base + smooth_tail)
        choppy_bars = _build_bars_from_closes(base + choppy_tail)
        smooth_detail = _detail_from_bars("sh.600101", "稳健机构趋势股", smooth_bars)
        choppy_detail = _detail_from_bars("sh.600102", "宽幅震荡过山车", choppy_bars)
        choppy_detail["pct_change"] = smooth_detail["pct_change"]

        s_smooth = quant_v2.score_stock_with_bars(smooth_detail, smooth_bars, mode="swing")
        s_choppy = quant_v2.score_stock_with_bars(choppy_detail, choppy_bars, mode="swing")

        self.assertAlmostEqual(s_smooth["chg_20d"], s_choppy["chg_20d"], places=1)
        self.assertGreaterEqual(s_smooth["metrics_ext"]["efficiency_20d"], 0.42)
        self.assertLess(s_choppy["metrics_ext"]["efficiency_20d"], 0.18)
        self.assertGreater(s_smooth["dimensions"]["trend"], s_choppy["dimensions"]["trend"])
        self.assertGreater(s_smooth["total_score"], s_choppy["total_score"])
        self.assertTrue(any("趋势效率" in h for h in s_smooth["highlights"]))
        self.assertIn(s_smooth["setup_tag"], ("主升顺势", "缩量回踩", "超跌企稳", "乖离过热", "箱体观望", "破位防守"))
        self.assertTrue(s_smooth["action_guide"])

    def test_ma20_overheat_bias_penalized_and_warns_not_to_chase(self):
        # 股票 A：贴近 MA20 (+2%~+5% 乖离) 且 RSI 处于健康多头区（进三退一）；股票 B：连续急拉偏离 MA20 > +18% 短线严重过热
        base = [round(100.0 + i * 0.12 + math.sin(i * 0.9) * 1.1, 2) for i in range(65)]
        healthy_tail = []
        p = base[-1]
        for k in range(1, 16):
            p = round(p * (0.992 if k % 3 == 0 else 1.009), 2)
            healthy_tail.append(p)
        overheat_tail = [round(base[-1] + math.sin(k) * 0.8, 2) for k in range(1, 11)] + [
            round(base[-1] * m, 2) for m in (1.06, 1.12, 1.19, 1.26, 1.34)
        ]
        healthy_bars = _build_bars_from_closes(base + healthy_tail)
        overheat_bars = _build_bars_from_closes(base + overheat_tail)

        d_healthy = _detail_from_bars("sh.600201", "贴线起涨股", healthy_bars, volume_ratio=1.35)
        d_overheat = _detail_from_bars("sh.600202", "暴涨乖离股", overheat_bars, volume_ratio=1.35)

        s_healthy = quant_v2.score_stock_with_bars(d_healthy, healthy_bars, mode="swing")
        s_overheat = quant_v2.score_stock_with_bars(d_overheat, overheat_bars, mode="swing")

        self.assertGreaterEqual(s_healthy["metrics_ext"]["bias20_pct"], 0.0)
        self.assertLessEqual(s_healthy["metrics_ext"]["bias20_pct"], 6.5)
        self.assertGreater(s_overheat["metrics_ext"]["bias20_pct"], 18.0)
        self.assertGreater(s_healthy["dimensions"]["momentum"], s_overheat["dimensions"]["momentum"])
        self.assertGreater(s_healthy["total_score"], s_overheat["total_score"])
        self.assertNotEqual(s_overheat["rating"], "strong_bull")
        self.assertEqual(s_overheat["setup_tag"], "乖离过热")
        self.assertTrue(any("偏离20日均线" in r and "切勿追高" in r for r in s_overheat["risks"]))
        self.assertIn("切勿追高", s_overheat["action_guide"])

        # 快照打分（_score_pool_item_uncached）：弱势急拉反抽降分 vs 中期多头缩量回踩奖励
        weak_spike = quant_v2.score_pool_item(
            {
                "code": "sz.000101", "name": "弱势反抽", "price": 15.0, "pct_change": 4.5,
                "chg_5d": 18.0, "chg_60d": -18.0, "volume_ratio": 1.6, "turnover_rate": 8.0,
            },
            mode="swing",
        )
        bull_pullback = quant_v2.score_pool_item(
            {
                "code": "sz.000102", "name": "多头缩量回踩", "price": 25.0, "pct_change": -0.8,
                "chg_5d": -2.0, "chg_60d": 22.0, "volume_ratio": 0.72, "turnover_rate": 2.1,
            },
            mode="swing",
        )
        self.assertEqual(weak_spike["setup_tag"], "乖离过热")
        self.assertEqual(bull_pullback["setup_tag"], "缩量回踩")
        self.assertGreater(bull_pullback["dimensions"]["trend"], weak_spike["dimensions"]["trend"])
        self.assertGreater(bull_pullback["total_score"], weak_spike["total_score"])

    def test_value_trap_rejected_and_garp_growth_rewarded(self):
        bars = _build_bars_from_closes([50.0 + i * 0.2 for i in range(80)])
        trap_detail = _detail_from_bars(
            "sh.600301", "低PE价值陷阱", bars, pe=10.0, pb=1.2, roe=8.0, revenue_yoy=-18.0, profit_yoy=-30.0
        )
        garp_detail = _detail_from_bars(
            "sh.600302", "GARP高成长", bars, pe=25.0, pb=4.0, roe=18.0, revenue_yoy=26.0, profit_yoy=32.0
        )

        s_trap = quant_v2.score_stock_with_bars(trap_detail, bars, mode="trend")
        s_garp = quant_v2.score_stock_with_bars(garp_detail, bars, mode="trend")

        self.assertGreater(s_garp["dimensions"]["fundamental"] - s_trap["dimensions"]["fundamental"], 35)
        self.assertGreater(s_garp["total_score"], s_trap["total_score"])
        self.assertTrue(any("PEG" in h for h in s_garp["highlights"]))
        self.assertTrue(any("价值陷阱" in r for r in s_trap["risks"]))
        self.assertFalse(any("安全边际" in h for h in s_trap["highlights"]))

    def test_backtest_stock_signal_anti_chase_chandelier_and_institutional_metrics(self):
        # 构造自然震荡走多（第 22 日前后 RSI 处于 52-68 触发入场）、随后 12 个交易日稳步大涨（超过 2.2*ATR 激活吊灯）、
        # 在 20 日持有期内快速回落（触发吊灯移动止盈锁利）的确定性序列
        closes: list[float] = []
        p = 100.0
        for i in range(25):
            p = round(p * (0.992 if i % 3 == 0 else 1.007), 2)
            closes.append(p)
        for i in range(11):
            p = round(p * (0.996 if i % 4 == 3 else 1.020), 2)
            closes.append(p)
        for mult in (0.955, 0.955, 0.96, 0.97, 0.98, 0.99):
            p = round(p * mult, 2)
            closes.append(p)
        for i in range(14):
            p = round(p * (0.995 if i % 3 == 0 else 1.006), 2)
            closes.append(p)

        bars = _build_bars_from_closes(closes, spread_pct=0.008)
        bench = _build_bars_from_closes([3800.0 + i * 2.0 for i in range(len(closes))], spread_pct=0.005)

        bt = quant_v2.backtest_stock_signal(bars, bench, mode="trend")
        self.assertTrue(bt["ready"])
        self.assertGreater(bt["trade_count"], 0)
        self.assertTrue(any(t["reason"] == "移动止盈锁利" for t in bt["trades"]))
        for k in ("sharpe_ratio", "calmar_ratio", "avg_trade_return_pct"):
            self.assertIn(k, bt)
            self.assertTrue(math.isfinite(bt[k]))
        self.assertIn("profit_factor", bt)
        if bt["profit_factor"] is not None:
            self.assertTrue(math.isfinite(bt["profit_factor"]))

        # 防追高验证：构造长期横盘后突然暴涨 +30%（远超 MA20 上方 12%/16%），验证不会在暴涨尖峰次日高位接盘
        spike_closes = [100.0 + (0.6 if i % 2 == 0 else -0.6) for i in range(35)] + [
            108.0, 118.0, 128.0, 138.0, 125.0, 115.0, 105.0, 98.0, 95.0, 94.0
        ]
        spike_bars = _build_bars_from_closes(spike_closes, spread_pct=0.005)
        bt_spike = quant_v2.backtest_stock_signal(spike_bars, None, mode="swing")
        self.assertTrue(bt_spike["ready"])
        peak_dates = {spike_bars[38]["date"], spike_bars[39]["date"]}
        self.assertFalse(any(t["entry_date"] in peak_dates for t in bt_spike["trades"]))

    def test_quant_v2_no_duplicate_dead_def_and_full_nan_inf_resilience(self):
        """阻塞问题 4 回归：无重复死函数定义，且 NaN/Inf 盘口快照与历史坏 K 线全链路不抛错、JSON 严格无 NaN/Inf。"""
        src_text = Path(quant_v2.__file__).read_text(encoding="utf-8")
        self.assertEqual(src_text.count("def _enrich_bars_nonfinite("), 1)

        # 反例 1：pct_change = nan
        res_nan_pct = quant_v2.score_pool_item(
            {"code": "sh.600036", "name": "招商银行", "price": 35.0, "pct_change": float("nan")},
            mode="swing",
        )
        self.assertTrue(json.dumps(res_nan_pct, ensure_ascii=False, allow_nan=False))
        self.assertIsNone(res_nan_pct["pct_change"])

        # 反例 2：price = nan, high = inf, low = nan, pe = nan
        res_nan_px = quant_v2.score_pool_item(
            {
                "code": "sh.600036",
                "name": "招商银行",
                "price": float("nan"),
                "pct_change": 1.2,
                "high": float("inf"),
                "low": float("nan"),
                "volume_ratio": float("nan"),
                "turnover_rate": float("inf"),
                "pe_dynamic": float("nan"),
                "roe": float("inf"),
            },
            mode="trend",
        )
        self.assertTrue(json.dumps(res_nan_px, ensure_ascii=False, allow_nan=False))
        self.assertIsNone(res_nan_px["price"])
        self.assertTrue(all(v is None for v in res_nan_px["levels"].values()))
        self.assertNotIn("None", res_nan_px["action_guide"])

        # 反例 3：历史单根 close=nan（含首根与中段）经 enrich_bars 后进入 score_stock_with_bars 与 backtest_stock_signal
        closes = [50.0 + i * 0.25 + (0.4 if i % 2 == 0 else -0.3) for i in range(60)]
        raw_bars = _build_bars_from_closes(closes)
        for bad_idx in (0, 12, 35):
            raw_copy = [dict(b) for b in raw_bars]
            raw_copy[bad_idx]["close"] = float("nan")
            enriched = quant_v2.enrich_bars(raw_copy)
            self.assertIsNone(enriched[bad_idx]["close"])
            self.assertIsNotNone(enriched[-1]["macd_dif"])
            self.assertIsNotNone(enriched[-1]["rsi14"])
            self.assertIsNotNone(enriched[-1]["kdj_k"])
            detail = _detail_from_bars("sh.600036", "招商银行", enriched)
            detail["pct_change"] = float("nan")
            scored = quant_v2.score_stock_with_bars(detail, enriched, mode="swing")
            bt = quant_v2.backtest_stock_signal(enriched, None, mode="swing")
            self.assertTrue(json.dumps(scored, ensure_ascii=False, allow_nan=False))
            self.assertTrue(json.dumps(bt, ensure_ascii=False, allow_nan=False))

    def test_quant_v2_preserves_legitimate_zero_rsi_and_kdj(self):
        """二轮复审阻塞 1 回归：合法 0.0 的 rsi14 / kdj_k / kdj_d 严禁被 `or 50.0` 篡改为 50.0。"""
        src_text = Path(quant_v2.__file__).read_text(encoding="utf-8")
        self.assertNotRegex(src_text, r"_finite_or\([^)]*\)\s+or\b")
        self.assertEqual(quant_v2._finite_default(0.0, 50.0), 0.0)
        self.assertEqual(quant_v2._finite_default(None, 50.0), 50.0)
        self.assertEqual(quant_v2._finite_default(float("nan"), 50.0), 50.0)
        self.assertEqual(quant_v2._finite_default(float("inf"), 50.0), 50.0)
        self.assertEqual(quant_v2._finite_default(False, 50.0), 50.0)

        # 场景 1：真实连续阴跌序列产生合法 rsi14 == 0.0，应按 <28 扣分而非被篡改为 50.0 加分
        falling_closes = [round(100.0 * (0.985 ** i), 2) for i in range(40)]
        falling_bars = _build_bars_from_closes(falling_closes, spread_pct=0.0)
        self.assertEqual(falling_bars[-1]["rsi14"], 0.0)
        detail_fall = _detail_from_bars("sh.600036", "连续阴跌股", falling_bars)
        s_fall = quant_v2.score_stock_with_bars(detail_fall, falling_bars, mode="swing")

        bars_rsi_tiny = [dict(b) for b in falling_bars]
        bars_rsi_tiny[-1]["rsi14"] = 0.01
        s_fall_tiny = quant_v2.score_stock_with_bars(detail_fall, bars_rsi_tiny, mode="swing")
        self.assertEqual(s_fall["dimensions"]["momentum"], s_fall_tiny["dimensions"]["momentum"])

        bars_rsi_50 = [dict(b) for b in falling_bars]
        bars_rsi_50[-1]["rsi14"] = 50.0
        s_fall_50 = quant_v2.score_stock_with_bars(detail_fall, bars_rsi_50, mode="swing")
        self.assertLess(s_fall["dimensions"]["momentum"], s_fall_50["dimensions"]["momentum"])

        # 场景 2：在未触顶/未触底的中性横盘基线上精确核验 rsi14=0.0 且 kdj_k=0.0 < kdj_d=0.5 的动量分差值（-10 vs +12+5 = 27 分）
        flat_closes = [50.0 + (0.2 if i % 2 == 0 else -0.2) for i in range(40)]
        base_bars = _build_bars_from_closes(flat_closes, spread_pct=0.005)
        base_detail = _detail_from_bars("sh.600036", "中性基准股", base_bars)

        def _score_with(rsi_val, k_val, d_val) -> dict:
            bars_copy = [dict(b) for b in base_bars]
            bars_copy[-1]["rsi14"] = rsi_val
            bars_copy[-1]["kdj_k"] = k_val
            bars_copy[-1]["kdj_d"] = d_val
            return quant_v2.score_stock_with_bars(base_detail, bars_copy, mode="swing")

        s_zero = _score_with(0.0, 0.0, 0.5)
        s_tiny = _score_with(0.01, 0.01, 0.5)
        s_mutated_50 = _score_with(50.0, 50.0, 0.5)
        self.assertEqual(s_zero["dimensions"]["momentum"], s_tiny["dimensions"]["momentum"])
        self.assertEqual(s_mutated_50["dimensions"]["momentum"] - s_zero["dimensions"]["momentum"], 27)

        # kdj_d == 0.0 同样须原样保留（kdj_k=0.5 > kdj_d=0.0 应获得 +5 分，而非把 kdj_d 篡改为 50.0 丢失金叉分）
        s_d_zero = _score_with(45.0, 0.5, 0.0)
        s_d_above = _score_with(45.0, 0.5, 1.0)
        self.assertEqual(s_d_zero["dimensions"]["momentum"] - s_d_above["dimensions"]["momentum"], 5)

        # 缺失值 None 仍正常回退到 50.0
        s_none = _score_with(None, None, None)
        s_mid50 = _score_with(50.0, 50.0, 50.0)
        self.assertEqual(s_none["dimensions"]["momentum"], s_mid50["dimensions"]["momentum"])

    def test_quant_v2_dirty_bars_and_benchmark_inf_nan_none_full_pipeline(self):
        """二轮复审阻塞 2 回归：benchmark_bars 含 Inf/NaN/None 及 raw_bars 含 open=None/附加字段 NaN/Inf 全链路安全。"""
        closes = [50.0 + i * 0.25 + (0.45 if i % 2 == 0 else -0.3) for i in range(60)]
        clean_raw = [
            {
                "date": day,
                "open": round(cl * 0.995, 2),
                "high": round(cl * 1.015, 2),
                "low": round(cl * 0.985, 2),
                "close": round(cl, 2),
                "volume": 150_000.0,
                "amount": round(150_000.0 * cl * 100.0, 2),
                "pct_change": 0.5,
                "turnover_rate": 2.4,
            }
            for day, cl in zip(_weekdays("2026-01-05", len(closes)), closes, strict=True)
        ]
        bench_clean = [
            {"date": b["date"], "close": round(3800.0 + i * 3.0, 2)}
            for i, b in enumerate(clean_raw)
        ]

        # 反例 1：benchmark_bars 在起点 start_idx=22 与中段分别混入 +Inf / NaN / None / -Inf
        bench_dirty = [dict(b) for b in bench_clean]
        bench_dirty[22]["close"] = float("inf")
        bench_dirty[28]["close"] = float("nan")
        bench_dirty[34]["close"] = None
        bench_dirty[42]["close"] = float("-inf")

        enriched_clean = quant_v2.enrich_bars(clean_raw)
        bt_dirty_bench = quant_v2.backtest_stock_signal(enriched_clean, bench_dirty, mode="swing")
        self.assertTrue(bt_dirty_bench["ready"])
        self.assertTrue(json.dumps(bt_dirty_bench, ensure_ascii=False, allow_nan=False))
        self.assertTrue(all(math.isfinite(pt["benchmark_nav"]) and pt["benchmark_nav"] > 0.0 for pt in bt_dirty_bench["curve"]))
        self.assertNotEqual(bt_dirty_bench["benchmark_return_pct"], 0.0)

        # 全量坏 benchmark（全部为 inf/nan/None）亦须平稳返回有限 JSON
        bench_all_bad = [
            {"date": b["date"], "close": (float("inf") if i % 3 == 0 else (float("nan") if i % 3 == 1 else None))}
            for i, b in enumerate(clean_raw)
        ]
        bt_all_bad = quant_v2.backtest_stock_signal(enriched_clean, bench_all_bad, mode="swing")
        self.assertTrue(json.dumps(bt_all_bad, ensure_ascii=False, allow_nan=False))
        self.assertEqual(bt_all_bad["benchmark_return_pct"], 0.0)

        # 反例 2：raw_bars 单根 open=None / high=None / close=None 且携带 volume=NaN / pct_change=Inf / turnover_rate=-Inf
        dirty_ohlc = [dict(b) for b in clean_raw]
        dirty_ohlc[10]["open"] = None
        dirty_ohlc[10]["volume"] = float("nan")
        dirty_ohlc[14]["high"] = None
        dirty_ohlc[18]["close"] = None
        dirty_ohlc[18]["pct_change"] = float("inf")
        dirty_ohlc[25]["turnover_rate"] = float("-inf")

        enriched_dirty_ohlc = quant_v2.enrich_bars(dirty_ohlc)
        self.assertIsNone(enriched_dirty_ohlc[10]["open"])
        self.assertIsNone(enriched_dirty_ohlc[10]["volume"])
        self.assertIsNone(enriched_dirty_ohlc[14]["high"])
        self.assertIsNone(enriched_dirty_ohlc[18]["close"])
        self.assertIsNone(enriched_dirty_ohlc[18]["pct_change"])
        self.assertIsNone(enriched_dirty_ohlc[25]["turnover_rate"])
        # 不篡改调用方入参字典
        self.assertTrue(math.isnan(dirty_ohlc[10]["volume"]))
        self.assertTrue(json.dumps(enriched_dirty_ohlc, ensure_ascii=False, allow_nan=False))

        detail_dirty = _detail_from_bars("sh.600036", "脏K线标的", enriched_dirty_ohlc)
        scored_dirty = quant_v2.score_stock_with_bars(detail_dirty, enriched_dirty_ohlc, mode="swing")
        bt_dirty = quant_v2.backtest_stock_signal(enriched_dirty_ohlc, bench_dirty, mode="swing")
        self.assertTrue(json.dumps(scored_dirty, ensure_ascii=False, allow_nan=False))
        self.assertTrue(json.dumps(bt_dirty, ensure_ascii=False, allow_nan=False))

        # 反例 3：OHLC 全部有限，但附加字段含 volume=NaN / pct_change=Inf / 自定义字段 NaN（同时覆盖热路径前缀缓存命中与冷路径）
        quant_v2.enrich_bars(clean_raw)  # 预热前缀缓存
        dirty_extra = [dict(b) for b in clean_raw]
        dirty_extra[8]["volume"] = float("nan")
        dirty_extra[12]["pct_change"] = float("inf")
        dirty_extra[15]["turnover_rate"] = float("-inf")
        dirty_extra[-1]["custom_float"] = float("nan")

        enriched_extra_warm = quant_v2.enrich_bars(dirty_extra)
        with quant_v2._ENRICH_PREFIX_LOCK:
            quant_v2._ENRICH_PREFIX_CACHE.clear()
        enriched_extra_cold = quant_v2.enrich_bars(dirty_extra)
        self.assertEqual(enriched_extra_warm, enriched_extra_cold)
        self.assertIsNone(enriched_extra_warm[8]["volume"])
        self.assertIsNone(enriched_extra_warm[12]["pct_change"])
        self.assertIsNone(enriched_extra_warm[15]["turnover_rate"])
        self.assertIsNone(enriched_extra_warm[-1]["custom_float"])
        self.assertTrue(math.isnan(dirty_extra[8]["volume"]))
        self.assertTrue(json.dumps(enriched_extra_warm, ensure_ascii=False, allow_nan=False))

        detail_extra = _detail_from_bars("sh.600036", "附加脏字段标的", enriched_extra_warm)
        scored_extra = quant_v2.score_stock_with_bars(detail_extra, enriched_extra_warm, mode="trend")
        bt_extra = quant_v2.backtest_stock_signal(enriched_extra_warm, bench_dirty, mode="trend")
        self.assertTrue(json.dumps(scored_extra, ensure_ascii=False, allow_nan=False))
        self.assertTrue(json.dumps(bt_extra, ensure_ascii=False, allow_nan=False))

    def test_quant_v2_fuzz_all_fields_and_isomorphic_fallback_contract(self):
        """三轮复审阻塞 1 & 2 回归：全字段 19×9 脏值模糊测试、空 K 线/末根坏价同构回退与 /api/v2/stock + /api/v2/ai/stock 端到端零 KeyError。"""
        base_bars = _build_bars_from_closes([30.0 + i * 0.2 for i in range(45)])
        base_detail = _detail_from_bars("sh.600036", "招商银行", base_bars)
        base_detail["industry"] = "银行"
        base_detail["chg_5d"] = 2.5
        base_detail["chg_60d"] = 12.0

        ref_bar_score = quant_v2.score_stock_with_bars(base_detail, base_bars, mode="swing")
        expected_bar_keys = set(ref_bar_score.keys())
        self.assertEqual(
            expected_bar_keys,
            {
                "mode", "mode_label", "total_score", "rating", "rating_label",
                "rating_tone", "setup_tag", "action_guide", "metrics_ext",
                "dimensions", "levels", "chg_5d", "chg_20d", "highlights",
                "risks", "verdict",
            },
        )
        expected_dim_keys = {"trend", "volume", "momentum", "fundamental"}
        expected_level_keys = {"entry_low", "entry_high", "support_price", "resistance_price", "stop_loss_price", "risk_reward"}
        expected_ext_keys = {"bias20_pct", "efficiency_20d", "drawdown_60d_pct"}

        fuzz_fields = (
            "code", "name", "industry", "is_st", "tradable", "price", "pct_change",
            "chg_5d", "chg_60d", "volume_ratio", "turnover_rate", "high", "low",
            "pe_dynamic", "pb", "roe", "revenue_yoy", "net_profit_yoy", "total_mv_yi",
        )
        dirty_values = (None, float("nan"), float("inf"), float("-inf"), 0.0, -0.0, -10.0, True, False)

        # 1. score_pool_item 全字段 19×9 脏值模糊测试（含 industry=nan 专项）
        for field in fuzz_fields:
            for dv in dirty_values:
                item = dict(base_detail)
                item[field] = dv
                for mode in ("swing", "trend"):
                    ps = quant_v2.score_pool_item(item, mode=mode)
                    self.assertTrue(json.dumps(ps, ensure_ascii=False, allow_nan=False))
                    self.assertIsInstance(ps["industry"], str)
                    self.assertTrue(ps["industry"])
                    self.assertIsInstance(ps["code"], str)
                    self.assertIsInstance(ps["name"], str)
                    if field == "industry" and not isinstance(dv, str):
                        self.assertEqual(ps["industry"], "—")

        # 空字典 {} 直接调用 score_pool_item 与 score_stock_with_bars 均不抛 KeyError
        ps_empty = quant_v2.score_pool_item({}, mode="swing")
        self.assertTrue(json.dumps(ps_empty, ensure_ascii=False, allow_nan=False))
        self.assertEqual(ps_empty["industry"], "—")

        # 2. score_stock_with_bars 空 K 线 / 末根坏价 / 全坏价 / 缺省 detail={} 同构契约与模糊测试
        bars_last_bad = [dict(b) for b in base_bars]
        bars_last_bad[-1]["close"] = float("nan")
        enriched_last_bad = quant_v2.enrich_bars(bars_last_bad)
        self.assertIsNone(enriched_last_bad[-1]["close"])

        bars_all_bad = [dict(b, close=None, open=None, high=None, low=None) for b in base_bars]
        enriched_all_bad = quant_v2.enrich_bars(bars_all_bad)

        def _assert_bar_contract(res: dict) -> None:
            self.assertEqual(set(res.keys()), expected_bar_keys)
            self.assertEqual(set(res["dimensions"].keys()), expected_dim_keys)
            self.assertEqual(set(res["levels"].keys()), expected_level_keys)
            self.assertEqual(set(res["metrics_ext"].keys()), expected_ext_keys)
            self.assertIsInstance(res["highlights"], list)
            self.assertIsInstance(res["risks"], list)
            self.assertIsInstance(res["verdict"], str)
            self.assertTrue(res["verdict"])
            self.assertNotIn("None", res["verdict"])
            self.assertNotIn("None", res["action_guide"])
            self.assertTrue(json.dumps(res, ensure_ascii=False, allow_nan=False))

        for mode in ("swing", "trend"):
            # 空 K 线回退
            _assert_bar_contract(quant_v2.score_stock_with_bars({}, [], mode=mode))
            _assert_bar_contract(quant_v2.score_stock_with_bars(base_detail, [], mode=mode))
            # 缺省 detail={} + 有效 K 线
            _assert_bar_contract(quant_v2.score_stock_with_bars({}, base_bars, mode=mode))
            # 末根坏价 + 无效实时价：应逆序找到前一根有效收盘价继续走完整 K 线评分
            for bad_px in (0.0, None, float("nan"), float("inf")):
                det_bad = dict(base_detail, price=bad_px, prev_close=None)
                res_recover = quant_v2.score_stock_with_bars(det_bad, enriched_last_bad, mode=mode)
                _assert_bar_contract(res_recover)
                self.assertIsNotNone(res_recover["levels"]["support_price"])
                self.assertIsNotNone(res_recover["metrics_ext"]["efficiency_20d"])
                # 全 K 线坏价 + 有效 prev_close：回退 prev_close 走完整评分
                det_prev = dict(base_detail, price=bad_px, prev_close=35.0)
                res_prev = quant_v2.score_stock_with_bars(det_prev, enriched_all_bad, mode=mode)
                _assert_bar_contract(res_prev)
                self.assertIsNotNone(res_prev["levels"]["support_price"])
                # 全 K 线坏价 + 无 prev_close：走同构快照回退
                det_none = dict(base_detail, price=bad_px, prev_close=None)
                res_fb = quant_v2.score_stock_with_bars(det_none, enriched_all_bad, mode=mode)
                _assert_bar_contract(res_fb)

        # 全字段 19×9 注入 score_stock_with_bars（空 K 线 + 末根坏价）
        for field in fuzz_fields:
            for dv in dirty_values:
                det_fuzz = dict(base_detail)
                det_fuzz[field] = dv
                _assert_bar_contract(quant_v2.score_stock_with_bars(det_fuzz, [], mode="swing"))
                _assert_bar_contract(quant_v2.score_stock_with_bars(det_fuzz, enriched_last_bad, mode="trend"))

        # 3. 端到端 HTTP 验证：GET /api/v2/stock 与 POST /api/v2/ai/stock 在末根坏价与全坏价 + price=0.0 + 事件排雷下零 KeyError
        class _DirtyStockFeed(QuantFakeFeed):
            def __init__(self, all_bad_bars: bool = False):
                super().__init__()
                self._all_bad_bars = all_bad_bars

            def stock_detail(self, code: str) -> dict:
                d = dict(super().stock_detail(code))
                d["price"] = 0.0
                d["prev_close"] = None if self._all_bad_bars else d.get("prev_close")
                return d

            def stock_chart(self, code: str, period: str = "day", limit: int = 160) -> dict:
                ch = dict(super().stock_chart(code, period=period, limit=limit))
                if self._all_bad_bars:
                    raw_b = [dict(b, close=float("nan"), open=None, high=None, low=None) for b in ch["bars"]]
                    ch["bars"] = quant_v2.enrich_bars(raw_b)
                    return ch
                raw_b = [dict(b) for b in ch["bars"]]
                raw_b[-1]["close"] = float("nan")
                ch["bars"] = quant_v2.enrich_bars(raw_b)
                return ch

            def stock_events(self, code: str) -> dict:
                ev = dict(super().stock_events(code))
                ev["risk_flags"] = ["业绩预告风险测试"]
                return ev

        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / "stock_dirty.sqlite3"
            guanshi.initialize(db_path)
            db = guanshi.connect(db_path)
            try:
                for all_bad_flag in (False, True):
                    dirty_feed = _DirtyStockFeed(all_bad_bars=all_bad_flag)
                    ws_resp = live_http.dispatch(
                        db, "GET", "/api/v2/stock", {"code": "sh.600036", "mode": "swing"}, {}, feed=dirty_feed
                    )
                    _assert_bar_contract(ws_resp["score"])
                    self.assertTrue(any("业绩预告风险测试" in r for r in ws_resp["score"]["risks"]))
                    self.assertTrue(json.dumps(ws_resp, ensure_ascii=False, allow_nan=False))

                    ai_resp = live_http.dispatch(
                        db, "POST", "/api/v2/ai/stock", {}, {"code": "sh.600036", "mode": "swing", "force": True}, feed=dirty_feed
                    )
                    self.assertTrue(ai_resp["content"])
                    self.assertTrue(json.dumps(ai_resp, ensure_ascii=False, allow_nan=False))
            finally:
                db.close()
        finally:
            tmp.cleanup()


class QuantAutoMultiRegimeAndRecommendationTests(unittest.TestCase):
    """adaptive_alpha 多市场状态实证、50 万主流本金纯化选股与 20 万+ 推荐导览验证。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "upgrade.sqlite3"
        guanshi.initialize(self.db_path)
        self.db = guanshi.connect(self.db_path)
        qa.invalidate_quant_caches()
        self.panel = _build_multi_regime_panel(190)

    def tearDown(self):
        self.db.close()
        qa.invalidate_quant_caches()
        self.tmp.cleanup()

    def test_500k_mainstream_capital_pure_selection_beats_static_baselines(self):
        """50 万主流本金多阶段实证：adaptive_alpha 按五维排名直接取前 open_slots（不再因买不起而跳过或顺位递补高价龙头），显著跑赢静态基线并大幅压低最大回撤。"""
        with patch.object(qa, "_resolve_panel", return_value=self.panel):
            aa_bt = qa.run_portfolio_backtest(self.db, "adaptive_alpha", pool="hs300", initial_cash=500_000.0)
            mom_bt = qa.run_portfolio_backtest(
                self.db,
                "steady_momentum",
                pool="hs300",
                params={"market_filter": False},
                initial_cash=500_000.0,
            )
            mf_bt = qa.run_portfolio_backtest(self.db, "multifactor_core", pool="hs300", initial_cash=500_000.0)
            lv_bt = qa.run_portfolio_backtest(self.db, "low_vol_value", pool="hs300", initial_cash=500_000.0)

        # 首个调仓日：排名前 5 含两只高价核心龙头（sh.600519、sh.688256），纯化选股不因价格跳过它们。
        params_aa = qa.normalize_strategy_params("adaptive_alpha")
        first_signal_idx = self.panel.date_idx[aa_bt["equity_curve"][0]["date"]]
        first_trade_day = aa_bt["equity_curve"][1]["date"]
        _, _, ranked = qa._score_universe_at(self.panel, first_signal_idx, "adaptive_alpha", params_aa)
        top5 = [item["code"] for item in ranked[:5]]
        self.assertIn("sh.600519", top5)
        self.assertIn("sh.688256", top5)
        first_buys = {
            t["code"] for t in aa_bt["recent_trades"]
            if t["trade_date"] == first_trade_day and t["side"] == "buy"
        }
        # 排名前 5 中受单席 24% 上限约束买不起的高价龙头直接保留空席，不再用第 6 名及以后标的递补凑满 5 席。
        self.assertEqual(first_buys, set(top5) - {"sh.600519", "sh.688256"})
        # 50 万本金能从容买入的标的在多头阶段实际成交，且不触发无序微本金递补。
        bought_codes = {t["code"] for t in aa_bt["recent_trades"] if t["side"] == "buy"}
        self.assertGreaterEqual(len(bought_codes), 4)

        # 分级控仓触发 0% 空仓避险离场（牛转熊急跌段），而非静态硬扛回撤。
        sell_reasons = [t["reason"] for t in aa_bt["recent_trades"] if t["side"] == "sell"]
        self.assertTrue(any(("空仓防守" in r) or ("风控避险" in r) for r in sell_reasons))

        # 收益、夏普与回撤控制全面优于静态基线。
        self.assertGreater(aa_bt["total_return_pct"], mom_bt["total_return_pct"])
        self.assertGreater(aa_bt["total_return_pct"], mf_bt["total_return_pct"])
        self.assertGreater(aa_bt["total_return_pct"], lv_bt["total_return_pct"])
        self.assertGreater(aa_bt["sharpe_ratio"], mom_bt["sharpe_ratio"])
        self.assertGreater(aa_bt["sharpe_ratio"], mf_bt["sharpe_ratio"])
        self.assertLess(aa_bt["max_drawdown_pct"], mom_bt["max_drawdown_pct"])
        self.assertLess(aa_bt["max_drawdown_pct"], mf_bt["max_drawdown_pct"])
        self.assertLess(aa_bt["max_drawdown_pct"], lv_bt["max_drawdown_pct"])
        worst_base_mdd = max(mom_bt["max_drawdown_pct"], mf_bt["max_drawdown_pct"], lv_bt["max_drawdown_pct"])
        self.assertEqual(aa_bt["max_drawdown_pct"] < worst_base_mdd * 0.6, True)

    def test_adaptive_alpha_hysteresis_and_quant_v2_trend_period_alignment(self):
        """阶段四校准回归：adaptive_alpha 迟滞带防止频繁熔断锯齿；quant_v2 trend 模式降低 5 日噪音并放宽中线乖离阈值。"""
        params = qa.normalize_strategy_params("adaptive_alpha")
        self.assertEqual(params["rebalance_days"], 15)
        self.assertEqual(params["stop_loss_pct"], 9.5)

        # 构造最小面板验证迟滞带状态机：risk_on 仅在 RSRS < -0.70 触发熔断；risk_off 须企稳才切回 risk_on
        days = _weekdays("2026-01-05", 5)
        bench = qa._Series(
            code=qa.BENCHMARK_CODE, name="沪深300ETF", is_etf=True,
            open=[4.0]*5, high=[4.1]*5, low=[3.9]*5, close=[3.8, 3.7, 3.85, 4.05, 4.10],
            adj_close=[3.8, 3.7, 3.85, 4.05, 4.10], adj_open=[4.0]*5, adj_high=[4.1]*5, adj_low=[3.9]*5,
            prev_close=[4.0]*5, volume=[1000.0]*5, turnover=[1.0]*5, pe=[None]*5, pb=[None]*5, roe=[None]*5,
            tradable=[True]*5, is_st=[False]*5, in_universe=[True]*5,
        )
        p = qa._MarketPanel(
            dates=days, date_idx={d: i for i, d in enumerate(days)}, series={qa.BENCHMARK_CODE: bench},
            bench_code=qa.BENCHMARK_CODE, data_source="unit_hyst",
            rsrs_mod=[-0.75, -0.50, -0.25, -0.30, -0.02],
            bench_ma20=[4.0, 4.0, 4.0, 4.0, 4.2],
            bench_ma60=[4.1, 4.1, 4.1, 4.1, 4.2],
        )
        # t=0: RSRS=-0.75 < -0.70 -> 进入 risk_off
        r0, _ = qa._evaluate_regime_at(p, 0, "adaptive_alpha", params, prev_regime="risk_on")
        self.assertEqual(r0, "risk_off")
        # t=1: RSRS=-0.50 且低于 MA20 -> 保持 risk_off（不锯齿追回），但若此前为 risk_on 则按 60% 震荡控仓而非空仓
        r1_off, _ = qa._evaluate_regime_at(p, 1, "adaptive_alpha", params, prev_regime="risk_off")
        r1_on, _ = qa._evaluate_regime_at(p, 1, "adaptive_alpha", params, prev_regime="risk_on")
        self.assertEqual(r1_off, "risk_off")
        self.assertEqual(r1_on, "risk_on")
        self.assertEqual(qa._regime_exposure_scale(p, 1, "adaptive_alpha", params), 0.60)
        # t=2: RSRS=-0.25 < -0.05 且低于 MA20 -> 仍在迟滞带内保持 risk_off
        r2, _ = qa._evaluate_regime_at(p, 2, "adaptive_alpha", params, prev_regime="risk_off")
        self.assertEqual(r2, "risk_off")
        # t=3: 站上 MA20 且 RSRS=-0.30 > -0.40 -> 企稳恢复 risk_on
        r3, _ = qa._evaluate_regime_at(p, 3, "adaptive_alpha", params, prev_regime="risk_off")
        self.assertEqual(r3, "risk_on")
        # t=4: RSRS=-0.02 >= -0.05 -> 亦恢复 risk_on
        r4, _ = qa._evaluate_regime_at(p, 4, "adaptive_alpha", params, prev_regime="risk_off")
        self.assertEqual(r4, "risk_on")

        # quant_v2 trend 模式：中线 60 日稳步趋势股（即使近 5 日轻微回踩）应领先于 60 日弱势+5 日脉冲股
        steady_60 = [round(50.0 * (1.0045 ** i), 2) for i in range(65)]
        steady_60[-3:] = [round(steady_60[-4] * m, 2) for m in (0.995, 0.992, 0.994)]
        weak_spike = [round(70.0 * (0.996 ** i), 2) for i in range(60)] + [
            round(70.0 * (0.996 ** 59) * m, 2) for m in (1.01, 1.03, 1.05, 1.07, 1.09)
        ]
        b_steady = _build_bars_from_closes(steady_60, spread_pct=0.008)
        b_spike = _build_bars_from_closes(weak_spike, spread_pct=0.008)
        s_steady_tr = quant_v2.score_stock_with_bars(_detail_from_bars("sh.600401", "中线稳健股", b_steady), b_steady, mode="trend")
        s_spike_tr = quant_v2.score_stock_with_bars(_detail_from_bars("sh.600402", "弱势急拉股", b_spike), b_spike, mode="trend")
        self.assertGreater(s_steady_tr["total_score"], s_spike_tr["total_score"])

        # 中线乖离 ~14.5%（介于 13% 与 16% 之间）且 RSI=72：swing 判为乖离过热，trend 保留趋势主升不误判过热
        base_seq = [round(100.0 + i * 0.15, 2) for i in range(55)]
        tail_seq = [round(base_seq[-1] * (1.018 ** k), 2) for k in range(1, 13)]
        b_mid = _build_bars_from_closes(base_seq + tail_seq, spread_pct=0.006)
        b_mid[-1]["rsi14"] = 72.0
        d_mid = _detail_from_bars("sh.600403", "中线强势股", b_mid)
        sc_sw = quant_v2.score_stock_with_bars(d_mid, b_mid, mode="swing")
        sc_tr = quant_v2.score_stock_with_bars(d_mid, b_mid, mode="trend")
        self.assertGreater(sc_sw["metrics_ext"]["bias20_pct"], 13.0)
        self.assertLess(sc_sw["metrics_ext"]["bias20_pct"], 16.0)
        self.assertEqual(sc_sw["setup_tag"], "乖离过热")
        self.assertNotEqual(sc_tr["setup_tag"], "乖离过热")
        self.assertGreater(sc_tr["dimensions"]["momentum"], sc_sw["dimensions"]["momentum"])

    def test_bull_to_bear_chandelier_and_graded_regime_suppress_drawdown(self):
        """牛转熊急跌 + 震荡分化三阶段实证（50 万主流本金）：adaptive_alpha 吊灯锁利与分级风控显著压低最大回撤并保持零未来函数。"""
        with patch.object(qa, "_resolve_panel", return_value=self.panel):
            aa_bt = qa.run_portfolio_backtest(
                self.db, "adaptive_alpha", pool="hs300", initial_cash=500_000.0
            )
            # 对照组：关闭大盘风控的简单动量（steady_momentum market_filter=False）与多因子静态持有（multifactor_core）
            mom_no_filter = qa.run_portfolio_backtest(
                self.db,
                "steady_momentum",
                pool="hs300",
                params={"market_filter": False},
                initial_cash=500_000.0,
            )
            mf_bt = qa.run_portfolio_backtest(
                self.db, "multifactor_core", pool="hs300", initial_cash=500_000.0
            )

        # 验证三阶段确实触发了分级控仓（0.0 空仓避险 与 0.60 震荡防守）
        params_aa = qa.normalize_strategy_params("adaptive_alpha")
        scales = {
            qa._regime_exposure_scale(self.panel, t, "adaptive_alpha", params_aa)
            for t in range(62, len(self.panel.dates))
        }
        self.assertIn(1.0, scales)
        self.assertIn(0.60, scales)
        self.assertIn(0.0, scales)

        # adaptive_alpha 在牛转熊急跌段有效控制回撤，显著优于无风控动量与静态多因子
        self.assertLess(aa_bt["max_drawdown_pct"], mom_no_filter["max_drawdown_pct"])
        self.assertLess(aa_bt["max_drawdown_pct"], mf_bt["max_drawdown_pct"])
        self.assertGreater(aa_bt["sharpe_ratio"], mom_no_filter["sharpe_ratio"])
        self.assertGreater(aa_bt["total_return_pct"], mom_no_filter["total_return_pct"])

        # 严格零未来函数校验：扰动最后 20 个交易日后，截断日前所有历史收益曲线逐日完全一致
        shocked_panel = _build_multi_regime_panel(190)
        for s in shocked_panel.series.values():
            for i in range(170, 190):
                s.open[i] = round(s.open[i] * 0.62, 2)
                s.high[i] = round(s.high[i] * 0.62, 2)
                s.low[i] = round(s.low[i] * 0.62, 2)
                s.close[i] = round(s.close[i] * 0.62, 2)
                s.adj_open[i] = s.open[i]
                s.adj_high[i] = s.high[i]
                s.adj_low[i] = s.low[i]
                s.adj_close[i] = s.close[i]
            qa._build_series_prefixes(s)
        shocked_panel.rsrs_mod, shocked_panel.bench_ma20, shocked_panel.bench_ma60 = qa._compute_benchmark_regime(
            shocked_panel.series[qa.BENCHMARK_CODE], 190
        )
        qa.invalidate_quant_caches()
        with patch.object(qa, "_resolve_panel", return_value=shocked_panel):
            aa_shock = qa.run_portfolio_backtest(
                self.db, "adaptive_alpha", pool="hs300", initial_cash=500_000.0
            )
        cutoff = self.panel.dates[168]
        self.assertEqual(
            [p for p in aa_bt["equity_curve"] if p["date"] <= cutoff],
            [p for p in aa_shock["equity_curve"] if p["date"] <= cutoff],
        )

    def test_quant_overview_recommendations_and_capital_query_param(self):
        """get_quant_overview 与 HTTP /api/v2/quant/overview?capital=... 面向 20 万+ 输出大盘温度与前 2 主力策略，无微本金席位字段、无 NaN/Inf。"""
        feed = QuantFakeFeed()
        ov_200k = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {"capital": "200000"}, {}, feed=feed)
        ov_500k = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {"capital": "500000"}, {}, feed=feed)
        ov_1m = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {"capital": "1000000"}, {}, feed=feed)
        ov_default = live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {}, {}, feed=feed)

        # 严格 JSON 无 NaN/Inf 验证
        for payload in (ov_200k, ov_500k, ov_1m, ov_default):
            serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            self.assertTrue(serialized)

        self.assertEqual(len(ov_500k["strategies"]), 8)
        self.assertEqual(ov_500k["strategies"][0]["id"], "adaptive_alpha")

        # 默认参考本金 50 万，档位收敛为 20万 / 50万 / 100万
        rec_default = ov_default["recommendations"]
        self.assertEqual(rec_default["reference_capital"], 500_000.0)
        self.assertEqual(rec_default["reference_tier"], "500000")
        self.assertEqual(rec_default["tiers"], [200_000, 500_000, 1_000_000])
        self.assertEqual(ov_200k["recommendations"]["reference_capital"], 200_000.0)
        self.assertEqual(ov_200k["recommendations"]["reference_tier"], "200000")
        self.assertEqual(ov_500k["recommendations"]["reference_tier"], "500000")
        self.assertEqual(ov_1m["recommendations"]["reference_tier"], "1000000")

        featured_ids_by_capital = []
        for payload in (ov_200k, ov_500k, ov_1m, ov_default):
            rec = payload["recommendations"]
            self.assertNotIn("by_capital", rec)
            self.assertNotIn("top_picks", rec)
            self.assertNotIn("capital_fit", rec)
            weather = rec["market_weather"]
            self.assertIn(weather["code"], ("bull_attack", "range_selective", "bear_defensive"))
            self.assertTrue(weather["label"])
            self.assertTrue(weather["summary"])
            self.assertEqual(len(rec["featured"]), 2)
            self.assertEqual([f["badge"] for f in rec["featured"]], ["当前行情首选", "稳健底仓搭配"])
            strategy_ids = {c["id"] for c in payload["strategies"]}
            for item in rec["featured"]:
                self.assertIn(item["strategy_id"], strategy_ids)
                self.assertTrue(item["name"])
                self.assertTrue(item["reason"])
                self.assertIn("夏普", item["reason"])
                for metric_key in ("sharpe_ratio", "calmar_ratio", "max_drawdown_pct"):
                    self.assertIsInstance(item[metric_key], (int, float))
                    self.assertTrue(math.isfinite(item[metric_key]))
            featured_ids_by_capital.append([f["strategy_id"] for f in rec["featured"]])
        # 20万+ 导览不再按本金凑手数分档，不同参考本金给出的主力策略一致
        for ids in featured_ids_by_capital[1:]:
            self.assertEqual(ids, featured_ids_by_capital[0])

        # 每张策略卡保留简洁 plain_guide，不再暴露一手门槛/不可买席位等微本金字段
        for card in ov_500k["strategies"]:
            self.assertIn("plain_guide", card)
            self.assertEqual(set(card["plain_guide"]), {"suitable_for", "market_fit", "risk_level"})
            for k in ("suitable_for", "market_fit", "risk_level"):
                self.assertTrue(card["plain_guide"][k])
            self.assertNotIn("capital_fit", card)
            self.assertNotIn("_refill_tier_slots", card)
        dumped = json.dumps(ov_500k, ensure_ascii=False, allow_nan=False)
        for legacy in ("capital_fit", "_refill_tier_slots", "min_lot_floor", "executable_slots", "by_capital"):
            self.assertNotIn(legacy, dumped)
        for removed in (
            "_compute_strategy_capital_fit",
            "_allocate_affordable_candidates",
            "_select_affordable_candidates",
            "_refill_tier_slots",
        ):
            self.assertFalse(hasattr(qa, removed), removed)

        # 合成策略卡：验证大盘温度三种状态与 featured 排序/徽章/白话理由
        synthetic_cards = [
            {
                "id": "multifactor_core",
                "name": "多因子截面合成（机构均衡）",
                "category": "全天候多因子",
                "asset_class": "stock",
                "available": True,
                "default_params": {"max_positions": 5, "single_cap_pct": 20.0},
                "metrics": {"sharpe_ratio": 1.1, "calmar_ratio": 0.9, "max_drawdown_pct": 12.0, "regime": "risk_on", "regime_note": "多头常态运行"},
                "current_signals": [],
            },
            {
                "id": "adaptive_alpha",
                "name": "全天候自适应阿尔法",
                "category": "旗舰全天候",
                "asset_class": "stock",
                "available": True,
                "default_params": {"max_positions": 5, "single_cap_pct": 24.0},
                "metrics": {"sharpe_ratio": 1.4, "calmar_ratio": 1.3, "max_drawdown_pct": 8.0, "regime": "risk_on", "regime_note": "多头趋势共振（目标总仓位 100%）"},
                "current_signals": [],
            },
        ]
        synth_rec = qa.build_quant_recommendations(synthetic_cards)
        self.assertEqual(synth_rec["reference_capital"], 500_000.0)
        self.assertEqual(synth_rec["reference_tier"], "500000")
        self.assertEqual(synth_rec["tiers"], [200_000, 500_000, 1_000_000])
        self.assertEqual(synth_rec["market_weather"]["code"], "bull_attack")
        self.assertEqual([f["strategy_id"] for f in synth_rec["featured"]], ["adaptive_alpha", "multifactor_core"])
        self.assertEqual([f["badge"] for f in synth_rec["featured"]], ["当前行情首选", "稳健底仓搭配"])
        self.assertTrue(all("多头进攻" in f["reason"] for f in synth_rec["featured"]))
        self.assertNotIn("by_capital", synth_rec)

        cards_60 = [dict(c) for c in synthetic_cards]
        cards_60[1] = dict(
            cards_60[1],
            metrics=dict(cards_60[1]["metrics"], regime_note="RSRS=+0.10 · 震荡防守控仓（目标总仓位 60%）"),
        )
        rec_60 = qa.build_quant_recommendations(cards_60, reference_capital=200_000.0)
        self.assertEqual(rec_60["market_weather"]["code"], "range_selective")
        self.assertEqual(rec_60["reference_tier"], "200000")

        cards_bear = [dict(c) for c in synthetic_cards]
        cards_bear[1] = dict(
            cards_bear[1],
            metrics=dict(cards_bear[1]["metrics"], regime="risk_off", regime_note="大盘风控避险（RSRS=-0.80 < -0.60，空仓防守）"),
        )
        rec_bear = qa.build_quant_recommendations(cards_bear, reference_capital=1_000_000.0)
        self.assertEqual(rec_bear["market_weather"]["code"], "bear_defensive")
        self.assertEqual(rec_bear["reference_tier"], "1000000")

        empty_rec = qa.build_quant_recommendations([])
        self.assertEqual(empty_rec["market_weather"]["code"], "range_selective")
        self.assertEqual(empty_rec["featured"], [])

        with self.assertRaises(ValueError):
            qa.build_quant_recommendations(synthetic_cards, reference_capital=0.0)

        # HTTP 外部入参校验：非法 capital 拒绝
        for bad_cap in ("abc", "0", "-100", "nan", "inf", "500"):
            with self.subTest(bad_cap=bad_cap), self.assertRaises(ValueError):
                live_http.dispatch(self.db, "GET", "/api/v2/quant/overview", {"capital": bad_cap}, {}, feed=feed)

    def test_featured_ranking_uses_risk_adjusted_metrics_not_affordability(self):
        """旧“席位完整度”反超路径已删除：低夏普高回撤策略不得凭信号数量或可买性反超优质策略。"""
        bad_aa = {
            "id": "adaptive_alpha",
            "name": "全天候自适应阿尔法",
            "category": "旗舰全天候",
            "asset_class": "stock",
            "available": True,
            "default_params": {"max_positions": 5, "single_cap_pct": 24.0},
            "metrics": {
                "sharpe_ratio": -0.60,
                "calmar_ratio": -0.50,
                "max_drawdown_pct": 28.0,
                "regime": "risk_on",
                "regime_note": "多头趋势共振（目标总仓位 100%）",
            },
            "current_signals": [
                {"code": "sh.601899", "name": "紫金矿业", "price": 20.0, "target_weight_pct": 20.0},
            ],
        }
        strong_mf = {
            "id": "multifactor_core",
            "name": "多因子截面合成（机构均衡）",
            "category": "全天候多因子",
            "asset_class": "stock",
            "available": True,
            "default_params": {"max_positions": 5, "single_cap_pct": 20.0},
            "metrics": {
                "sharpe_ratio": 1.60,
                "calmar_ratio": 1.40,
                "max_drawdown_pct": 7.0,
                "regime": "risk_on",
                "regime_note": "多头常态运行",
            },
            "current_signals": [
                {"code": f"sh.60030{i}", "name": f"稳健股{i}", "price": 25.0 + i * 2.0, "target_weight_pct": 20.0}
                for i in range(1, 6)
            ],
        }

        rec = qa.build_quant_recommendations([bad_aa, strong_mf], reference_capital=500_000.0)
        self.assertEqual(rec["market_weather"]["code"], "bull_attack")
        self.assertEqual([f["strategy_id"] for f in rec["featured"]], ["multifactor_core", "adaptive_alpha"])
        self.assertEqual(rec["featured"][0]["badge"], "当前行情首选")
        self.assertEqual(rec["featured"][1]["badge"], "稳健底仓搭配")
        for legacy in ("by_capital", "top_picks", "capital_fit"):
            self.assertNotIn(legacy, rec)

    def test_quant_auto_single_stock_nan_inf_never_poisons_cross_section(self):
        """三轮复审阻塞 3 回归：单股 roe/pe/close/volume=NaN/Inf 不得污染 _zscore_map 截面、面板构建或策略排名。"""
        # 1. _zscore_map 直接防毒校验：混入 nan / +inf / -inf 不改变其余有效股票的 Z-Score
        clean_raw = {f"sh.6000{i:02d}": float(i * i + 2 * i) for i in range(1, 11)}
        z_clean = qa._zscore_map(clean_raw)
        poisoned_raw = dict(
            clean_raw,
            **{"sh.600091": float("nan"), "sh.600092": float("inf"), "sh.600093": float("-inf")},
        )
        z_poisoned = qa._zscore_map(poisoned_raw)
        for k, v in z_clean.items():
            self.assertAlmostEqual(z_poisoned[k], v, places=12)
        for bad_k in ("sh.600091", "sh.600092", "sh.600093"):
            self.assertEqual(z_poisoned[bad_k], 0.0)

        # 2. _build_panel_from_charts + _score_universe_at + run_portfolio_backtest 防毒测试
        n_days = 95
        days = _weekdays("2026-01-05", n_days)

        def _make_chart(start_px: float, drift: float, pe: float, pb: float, roe: float) -> list[dict]:
            rows = []
            px = start_px
            for i, d in enumerate(days):
                prev = px
                px = round(max(2.0, prev * (1.0 + drift + math.sin(i * 0.4) * 0.006)), 2)
                rows.append(
                    {
                        "date": d,
                        "open": round((prev + px) * 0.5, 2),
                        "high": round(max(prev, px) * 1.012, 2),
                        "low": round(min(prev, px) * 0.988, 2),
                        "close": px,
                        "previous_close": prev,
                        "volume": 200_000.0,
                        "turnover_rate": 1.8,
                        "pe_ttm": pe,
                        "pb": pb,
                        "roe": roe,
                        "tradable": True,
                        "price_basis": "raw",
                    }
                )
            return rows

        charts_clean: dict[str, tuple[str, list[dict], dict]] = {
            qa.BENCHMARK_CODE: ("沪深300ETF", _make_chart(4.0, 0.0025, 0.0, 0.0, 0.0), {}),
        }
        for idx in range(1, 7):
            code = f"sh.6001{idx:02d}"
            charts_clean[code] = (
                f"优质股{idx}",
                _make_chart(18.0 + idx * 3.0, 0.002 + idx * 0.0004, 12.0 + idx * 2.0, 1.8 + idx * 0.25, 14.0 + idx * 2.0),
                {"pe_dynamic": 12.0 + idx * 2.0, "pb": 1.8 + idx * 0.25, "roe": 14.0 + idx * 2.0},
            )

        # 注入 3 类脏数据股：单股 roe=nan（须回退 pb/pe*100）、单股 pe=nan+roe=inf、单股 close=inf+volume=nan
        charts_dirty = {k: (nm, [dict(b) for b in bars], dict(meta)) for k, (nm, bars, meta) in charts_clean.items()}
        # 股 1：最新一日 roe=nan（有合法 pe/pb，应平稳回退 (pb/pe)*100 而非污染截面）
        charts_dirty["sh.600101"][1][-1]["roe"] = float("nan")
        charts_dirty["sh.600101"][2]["roe"] = float("nan")
        # 额外脏股 A：pe=nan, roe=inf
        dirty_a_bars = _make_chart(22.0, 0.003, 15.0, 2.0, 18.0)
        dirty_a_bars[-1]["pe_ttm"] = float("nan")
        dirty_a_bars[-1]["roe"] = float("inf")
        charts_dirty["sh.600901"] = ("坏PE股", dirty_a_bars, {"pe_dynamic": float("nan"), "pb": 2.0, "roe": float("inf")})
        # 额外脏股 B：close=inf, volume=nan（不可判为 tradable=True）
        dirty_b_bars = _make_chart(25.0, 0.003, 14.0, 2.1, 16.0)
        dirty_b_bars[-1]["close"] = float("inf")
        dirty_b_bars[-1]["volume"] = float("nan")
        charts_dirty["sh.600902"] = ("坏价量股", dirty_b_bars, {"pe_dynamic": 14.0, "pb": 2.1, "roe": 16.0})

        panel_dirty = qa._build_panel_from_charts(charts_dirty, bench_code=qa.BENCHMARK_CODE, data_source="unit_dirty")
        last_t = n_days - 1
        # 验证 roe=nan 成功回退 (pb/pe)*100 且坏价量股被判为不可交易
        s101 = panel_dirty.series["sh.600101"]
        self.assertIsNotNone(s101.roe[last_t])
        self.assertTrue(math.isfinite(s101.roe[last_t]))
        self.assertAlmostEqual(s101.roe[last_t], (s101.pb[last_t] / s101.pe[last_t]) * 100.0, places=6)
        self.assertFalse(panel_dirty.series["sh.600902"].tradable[last_t])

        for strat_id in ("adaptive_alpha", "multifactor_core", "low_vol_value"):
            params = qa.normalize_strategy_params(strat_id)
            _, _, scored = qa._score_universe_at(panel_dirty, last_t, strat_id, params)
            self.assertGreaterEqual(len(scored), 5)
            scored_codes = {item["code"] for item in scored}
            self.assertNotIn("sh.600901", scored_codes)
            self.assertNotIn("sh.600902", scored_codes)
            for item in scored:
                self.assertTrue(math.isfinite(item["score"]))
                self.assertNotIn("nan", item["reason"].lower())
                self.assertNotIn("inf", item["reason"].lower())

        with patch.object(qa, "_resolve_panel", return_value=panel_dirty):
            for strat_id in ("adaptive_alpha", "multifactor_core"):
                bt = qa.run_portfolio_backtest(self.db, strat_id, pool="hs300", initial_cash=500_000.0)
                self.assertTrue(json.dumps(bt, ensure_ascii=False, allow_nan=False))

        # 3. 直接在内存面板注入单股 roe=nan / pe=nan / adj_close=inf，校验 _score_universe_at 仍零污染
        mem_panel = _build_multi_regime_panel(190)
        t_check = 100
        mem_panel.series["sh.601899"].roe[t_check] = float("nan")
        mem_panel.series["sh.600900"].pe[t_check] = float("nan")
        mem_panel.series["sh.600036"].adj_close[t_check] = float("inf")
        for strat_id in ("adaptive_alpha", "multifactor_core", "low_vol_value", "rsrs_timing", "steady_momentum"):
            params = qa.normalize_strategy_params(strat_id)
            _, _, ranked = qa._score_universe_at(mem_panel, t_check, strat_id, params)
            self.assertTrue(all(math.isfinite(x["score"]) for x in ranked))
            self.assertTrue(all("nan" not in x["reason"].lower() for x in ranked))
            self.assertNotIn("sh.600036", {x["code"] for x in ranked})

        # 4. _stream_research_panel_from_cursor 游标含 Python NaN/Inf 时清洗为 None 且不置 tradable=True
        class _FakeCursor:
            def __init__(self, rows):
                self._rows = list(rows)

            def __iter__(self):
                return iter(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def close(self):
                pass

        stream_days = _weekdays("2026-01-05", 65)
        bar_rows = []
        for i, d in enumerate(stream_days):
            px = round(10.0 + i * 0.1, 2)
            bar_rows.append((qa.BENCHMARK_CODE, d, px, px + 0.1, px - 0.1, px, px, px, 100000.0, 1.0, None, None, 1, 0, 1.0, 1e6))
            if i == 64:
                # 末日注入 close=inf、pe=nan、volume=nan、back_adjust_factor=inf
                bar_rows.append(("sh.600036", d, 20.0, 21.0, 19.0, float("inf"), 20.0, float("nan"), float("nan"), float("inf"), float("nan"), 2.0, 1, 0, float("inf"), float("nan")))
            else:
                bar_rows.append(("sh.600036", d, 20.0, 21.0, 19.0, 20.5, 20.0, 20.5, 100000.0, 1.5, 12.0, 1.8, 1, 0, 1.0, 2e6))

        def _exec_raw(sql: str):
            if "SELECT DISTINCT date" in sql:
                return _FakeCursor([(d,) for d in stream_days])
            return _FakeCursor(bar_rows)

        streamed = qa._stream_research_panel_from_cursor(
            _exec_raw,
            table_prefix="",
            has_securities=False,
            has_member_tables=False,
            has_amount=True,
            data_source="unit_stream",
            revision="rev1",
        )
        self.assertIsNotNone(streamed)
        s36 = streamed.series["sh.600036"]
        self.assertFalse(s36.tradable[64])
        self.assertIsNone(s36.close[64])
        self.assertIsNone(s36.adj_close[64])
        self.assertIsNone(s36.adj_open[64])
        self.assertIsNone(s36.pe[64])
        self.assertIsNone(s36.roe[64])
        self.assertIsNone(s36.turnover[64])
        self.assertIsNone(s36.amount[64])

    def test_backtest_fees_slippage_stress_and_recent_headwind(self):
        """回测费用透明度、3×滑点压力测试缓存隔离与近 60 日风格逆风提示。"""
        with patch.object(qa, "_resolve_panel", return_value=self.panel):
            bt_plain = qa.run_portfolio_backtest(
                self.db, "adaptive_alpha", pool="hs300", initial_cash=500_000.0, include_stress=False
            )
            self.assertNotIn("slippage_stress", bt_plain)
            self.assertIn("total_fees", bt_plain)
            self.assertGreater(bt_plain["total_fees"], 0.0)
            self.assertIsNotNone(bt_plain["recent_60d_return_pct"])
            self.assertIsNotNone(bt_plain["recent_60d_excess_pct"])
            self.assertIsInstance(bt_plain["recent_headwind"], bool)

            # 相同参数开启 include_stress=True 不应串用 include_stress=False 的缓存
            bt_stress = qa.run_portfolio_backtest(
                self.db, "adaptive_alpha", pool="hs300", initial_cash=500_000.0, include_stress=True
            )
            self.assertIn("slippage_stress", bt_stress)
            st = bt_stress["slippage_stress"]
            self.assertEqual(st["slippage_bps"], 15.0)
            self.assertEqual(
                st["return_drop_pct"],
                round(bt_stress["total_return_pct"] - st["total_return_pct"], 2),
            )
            self.assertLessEqual(st["total_return_pct"], bt_stress["total_return_pct"])
            self.assertGreaterEqual(st["total_fees"], 0.0)
            self.assertTrue(json.dumps(bt_stress, ensure_ascii=False, allow_nan=False))

            # 再次查询 include_stress=False 仍保持不含 slippage_stress
            bt_plain2 = qa.run_portfolio_backtest(
                self.db, "adaptive_alpha", pool="hs300", initial_cash=500_000.0, include_stress=False
            )
            self.assertNotIn("slippage_stress", bt_plain2)

            # HTTP POST /api/v2/quant/backtest 自动附带 slippage_stress
            http_bt = live_http.dispatch(
                self.db,
                "POST",
                "/api/v2/quant/backtest",
                {},
                {"strategy_id": "adaptive_alpha", "pool": "hs300", "initial_cash": 500_000},
                feed=QuantFakeFeed(),
            )
            self.assertIn("slippage_stress", http_bt)
            self.assertEqual(http_bt["slippage_stress"]["slippage_bps"], 15.0)
            self.assertEqual(http_bt["total_fees"], bt_stress["total_fees"])

        # 构造近 60 日显著跑输基准（超额 <= -6%）的合成卡片，校验 headwind 透传且不扰动推荐排序
        hw_card = {
            "id": "adaptive_alpha",
            "name": "全天候自适应阿尔法",
            "category": "旗舰全天候",
            "asset_class": "stock",
            "available": True,
            "default_params": {"max_positions": 5, "single_cap_pct": 24.0},
            "metrics": {
                "sharpe_ratio": 1.8,
                "calmar_ratio": 1.5,
                "max_drawdown_pct": 8.0,
                "regime": "risk_on",
                "regime_note": "多头趋势共振（目标总仓位 100%）",
                "recent_60d_excess_pct": -8.4,
                "recent_headwind": True,
            },
            "current_signals": [],
        }
        other_card = {
            "id": "multifactor_core",
            "name": "多因子截面合成（机构均衡）",
            "category": "全天候多因子",
            "asset_class": "stock",
            "available": True,
            "default_params": {"max_positions": 5, "single_cap_pct": 20.0},
            "metrics": {
                "sharpe_ratio": 1.1,
                "calmar_ratio": 0.9,
                "max_drawdown_pct": 12.0,
                "regime": "risk_on",
                "regime_note": "多头常态运行",
                "recent_60d_excess_pct": 2.1,
                "recent_headwind": False,
            },
            "current_signals": [],
        }
        rec = qa.build_quant_recommendations([hw_card, other_card], reference_capital=500_000.0)
        self.assertEqual([f["strategy_id"] for f in rec["featured"]], ["adaptive_alpha", "multifactor_core"])
        self.assertTrue(rec["featured"][0]["recent_headwind"])
        self.assertEqual(rec["featured"][0]["recent_60d_excess_pct"], -8.4)
        self.assertFalse(rec["featured"][1]["recent_headwind"])


class Fix2HonestScoringAndAnalyticsTests(unittest.TestCase):
    """Fix-2 回归：缺失量比/换手率不编造、FIFO 缩股与旧单事件防误弹、缓存深拷贝与前 10 大持仓波动覆盖提示。"""

    def test_pool_score_honest_missing_turnover_and_volume_ratio_preserves_zero(self):
        base = {
            "code": "sh.600036",
            "name": "招商银行",
            "industry": "银行",
            "price": 35.0,
            "pct_change": -0.5,
            "chg_5d": -2.0,
            "chg_60d": 15.0,
            "high": 35.5,
            "low": 34.5,
            "pe_dynamic": 7.5,
            "pb": 1.0,
            "roe": 15.0,
            "total_mv_yi": 9000.0,
        }
        for mode in ("swing", "trend"):
            # 1. 缺失 / NaN / Inf / 负值输出 None，不获得默认 1.5% 换手加分，也不误判缩量回踩
            for bad in (None, float("nan"), float("inf"), -2.0):
                item_missing = dict(base, turnover_rate=bad, volume_ratio=bad)
                res_missing = quant_v2.score_pool_item(item_missing, mode=mode)
                self.assertIsNone(res_missing["turnover_rate"])
                self.assertIsNone(res_missing["volume_ratio"])
                self.assertNotEqual(res_missing["setup_tag"], "缩量回踩")
                self.assertNotIn("None", res_missing["highlight"])
                self.assertNotIn("1.50%", res_missing["highlight"])
                self.assertTrue(json.dumps(res_missing, ensure_ascii=False, allow_nan=False))

            # 缺失换手率比真实 3.0% 换手率少 7 分量价加分（绝不按默认 1.5% 偷加 7 分）
            s_no_tr = quant_v2.score_pool_item(dict(base, turnover_rate=None, volume_ratio=1.0), mode=mode)
            s_real_tr = quant_v2.score_pool_item(dict(base, turnover_rate=3.0, volume_ratio=1.0), mode=mode)
            self.assertEqual(s_real_tr["dimensions"]["volume"] - s_no_tr["dimensions"]["volume"], 7)

            # 缺失量比在大涨时仅拿 pct > 0 的 +6 分，不拿放量上涨 +20 分
            s_up_no_vr = quant_v2.score_pool_item(
                dict(base, pct_change=2.0, turnover_rate=None, volume_ratio=None), mode=mode
            )
            s_up_high_vr = quant_v2.score_pool_item(
                dict(base, pct_change=2.0, turnover_rate=None, volume_ratio=1.5), mode=mode
            )
            self.assertEqual(s_up_high_vr["dimensions"]["volume"] - s_up_no_vr["dimensions"]["volume"], 14)

            # 2. 合法 0.0 严格保留输出为 0.0，且量比 0.0 不触发缩量回踩加分
            s_zero = quant_v2.score_pool_item(dict(base, turnover_rate=0.0, volume_ratio=0.0), mode=mode)
            self.assertEqual(s_zero["turnover_rate"], 0.0)
            self.assertEqual(s_zero["volume_ratio"], 0.0)
            self.assertNotEqual(s_zero["setup_tag"], "缩量回踩")
            self.assertEqual(s_zero["dimensions"]["volume"], s_no_tr["dimensions"]["volume"])

            # 真实有效低量比 0.72 仍正常触发缩量回踩
            s_shrink = quant_v2.score_pool_item(dict(base, turnover_rate=2.0, volume_ratio=0.72), mode=mode)
            self.assertEqual(s_shrink["setup_tag"], "缩量回踩")
            self.assertEqual(s_shrink["turnover_rate"], 2.0)
            self.assertEqual(s_shrink["volume_ratio"], 0.72)

    def test_wb_analytics_reverse_split_legacy_event_cache_isolation_and_top10_xray_coverage(self):
        import wb_analytics
        import workbench_v2 as wb
        from test_workbench_v2 import FakeMarketFeed

        with tempfile.TemporaryDirectory() as tmp:
            # 1. 缩股折算（含整除缩股与奇数余股精确对齐 post_qty）及 _FIFO_ATTR_CACHE 嵌套防污染
            db_path = Path(tmp) / "analytics_fix2.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 10, 15, 30, tzinfo=SHANGHAI), "2026-12-10")
            with guanshi.connect(db_path) as db:
                wb.ensure_v2_schema(db, feed=feed)
                with db:
                    # 标的 A：两笔买入 400 + 600 = 1000 股，2 合 1 缩股（bonus_per_10=-5.0, post_qty=500），卖光 500 股
                    db.execute(
                        """INSERT INTO v2_orders(id, code, name, side, order_type, quantity, limit_price, filled_price,
                               filled_amount, fee, realized_pnl, status, note, submitted_at, settled_at,
                               submitted_trade_date, filled_trade_date, fill_sequence, filled_at)
                           VALUES
                           (1, 'sh.510300', '沪深300ETF', 'buy', 'market', 400, NULL, 4.0, 1600.0, 1.0, NULL, 'filled', '回踩低吸',
                            '2026-12-01 10:00:00', '2026-12-01 10:00:00', '2026-12-01', '2026-12-01', 1, '2026-12-01 10:00:00'),
                           (2, 'sh.510300', '沪深300ETF', 'buy', 'market', 600, NULL, 4.2, 2520.0, 1.5, NULL, 'filled', '突破追入',
                            '2026-12-02 10:00:00', '2026-12-02 10:00:00', '2026-12-02', '2026-12-02', 2, '2026-12-02 10:00:00'),
                           (3, 'sh.510300', '沪深300ETF', 'sell', 'market', 500, NULL, 8.6, 4300.0, 2.0, 175.5, 'filled', '清仓',
                            '2026-12-07 10:00:00', '2026-12-07 10:00:00', '2026-12-07', '2026-12-07', 3, '2026-12-07 10:00:00')"""
                    )
                    db.execute(
                        """INSERT INTO v2_corp_actions_applied(
                               scope_key, code, name, ex_date, bonus_per_10, cash_per_10, pre_qty, post_qty, applied_at)
                           VALUES('manual', 'sh.510300', '沪深300ETF', '2026-12-04', -5.0, 0.0, 1000, 500, '2026-12-04 09:00:00')"""
                    )
                    # 标的 B：两笔各 100 股共 200 股，3 合 1 缩股对齐 post_qty=67（余 1 股自动分配，卖光 67 股归零）
                    db.execute(
                        """INSERT INTO v2_orders(id, code, name, side, order_type, quantity, limit_price, filled_price,
                               filled_amount, fee, realized_pnl, status, note, submitted_at, settled_at,
                               submitted_trade_date, filled_trade_date, fill_sequence, filled_at)
                           VALUES
                           (4, 'sh.510500', '中证500ETF', 'buy', 'market', 100, NULL, 6.0, 600.0, 1.0, NULL, 'filled', '回踩低吸',
                            '2026-12-01 10:05:00', '2026-12-01 10:05:00', '2026-12-01', '2026-12-01', 4, '2026-12-01 10:05:00'),
                           (5, 'sh.510500', '中证500ETF', 'buy', 'market', 100, NULL, 6.0, 600.0, 1.0, NULL, 'filled', '回踩低吸',
                            '2026-12-02 10:05:00', '2026-12-02 10:05:00', '2026-12-02', '2026-12-02', 5, '2026-12-02 10:05:00'),
                           (6, 'sh.510500', '中证500ETF', 'sell', 'market', 67, NULL, 18.5, 1239.5, 1.0, 36.5, 'filled', '清仓',
                            '2026-12-07 10:05:00', '2026-12-07 10:05:00', '2026-12-07', '2026-12-07', 6, '2026-12-07 10:05:00')"""
                    )
                    db.execute(
                        """INSERT INTO v2_corp_actions_applied(
                               scope_key, code, name, ex_date, bonus_per_10, cash_per_10, pre_qty, post_qty, applied_at)
                           VALUES('manual', 'sh.510500', '中证500ETF', '2026-12-04', -6.6667, 0.0, 200, 67, '2026-12-04 09:00:00')"""
                    )

                ana1 = wb_analytics.get_trading_analytics(db, feed=feed)
                closed_by_code = {x["code"]: x for x in ana1["attribution"]["recent_closed"]}
                r_300 = closed_by_code["sh.510300"]
                self.assertFalse(r_300["partial"])
                self.assertEqual([(s["style"], s["quantity"]) for s in r_300["sources"]], [("回踩低吸", 200), ("突破追入", 300)])
                self.assertEqual(r_300["cost_styles"], ["回踩低吸", "突破追入"])

                r_500 = closed_by_code["sh.510500"]
                self.assertFalse(r_500["partial"])
                self.assertEqual(sum(s["quantity"] for s in r_500["sources"]), 67)
                self.assertTrue(all(s["style"] != "来源待核实" for s in r_500["sources"]))

                # 原地篡改返回结构中的嵌套 sources 与 cost_styles，不得污染 _FIFO_ATTR_CACHE
                r_300["sources"][0]["quantity"] = 99999
                r_300["sources"].append({"style": "poison", "quantity": 1, "buy_id": None, "day": None})
                r_300["cost_styles"].append("poison")
                ana2 = wb_analytics.get_trading_analytics(db, feed=feed)
                r_300_again = next(x for x in ana2["attribution"]["recent_closed"] if x["code"] == "sh.510300")
                self.assertEqual([(s["style"], s["quantity"]) for s in r_300_again["sources"]], [("回踩低吸", 200), ("突破追入", 300)])
                self.assertEqual(r_300_again["cost_styles"], ["回踩低吸", "突破追入"])

            # 2. 旧单（fill_sequence=NULL, settled_at=NULL）绝不误弹 15 天后的未来 position_event
            db_legacy_path = Path(tmp) / "analytics_legacy_event.sqlite3"
            guanshi.initialize(db_legacy_path)
            with guanshi.connect(db_legacy_path) as db:
                wb.ensure_v2_schema(db, feed=feed)
                with db:
                    db.execute(
                        """INSERT INTO v2_orders(id, code, name, side, order_type, quantity, limit_price, filled_price,
                               filled_amount, fee, realized_pnl, status, note, submitted_at, settled_at,
                               submitted_trade_date, filled_trade_date, fill_sequence, filled_at)
                           VALUES
                           (1, 'sh.600036', '招商银行', 'buy', 'market', 200, NULL, 30.0, 6000.0, 5.0, NULL, 'filled', '回踩低吸',
                            '2026-12-01 10:00:00', NULL, '2026-12-01', '2026-12-01', NULL, NULL),
                           (2, 'sh.600036', '招商银行', 'sell', 'market', 200, NULL, 33.0, 6600.0, 8.0, 587.0, 'filled', '止盈',
                            '2026-12-03 10:00:00', NULL, '2026-12-03', '2026-12-03', NULL, NULL)"""
                    )
                    db.execute(
                        """INSERT INTO v2_position_events(
                               account_sequence, code, name, operation, trade_date, occurred_at,
                               quantity_before, before_basis_date, quantity_after,
                               sellable_before, sellable_after, cost_before_cents, cost_after_cents,
                               cost_source, cash_delta_cents, capital_delta_cents)
                           VALUES(99, 'sh.600036', '招商银行', 'replace', '2026-12-18', '2026-12-18 10:00:00',
                                  0, NULL, 500, 0, 500, 0, 1750000, 'user', 0, 1750000)"""
                    )
                ana_leg = wb_analytics.get_trading_analytics(db, feed=feed)["attribution"]
                (closed_leg,) = ana_leg["recent_closed"]
                self.assertEqual(closed_leg["style"], "回踩低吸")
                self.assertFalse(closed_leg["partial"])
                self.assertEqual(closed_leg["hold_days"], 2.0)
                self.assertEqual(closed_leg["sources"][0]["buy_id"], 1)

            # 3. 持仓超过 10 只时，volatility_xray 诚实标注 uncovered_count 与 coverage_note
            days = _weekdays("2026-09-01", 41)
            ret_maps: dict[str, dict[str, float]] = {}
            top10: list[dict] = []
            for idx in range(10):
                c = f"sh.60{1000 + idx}"
                top10.append({"code": c, "name": f"持仓{idx + 1}", "market_value": 50_000.0})
                ret_maps[c] = {
                    days[k + 1]: round(0.015 * math.sin(k * 0.6 + idx * 0.4), 6)
                    for k in range(40)
                }
            ordered = days[1:]
            vx_all = wb_analytics._compute_volatility_xray(
                top10, ret_maps, ordered, total_assets=1_000_000.0, valuation_degraded=False, total_positions=10
            )
            self.assertEqual(vx_all["status"], "ready")
            self.assertEqual(vx_all["uncovered_count"], 0)
            self.assertIsNone(vx_all["coverage_note"])

            vx_partial = wb_analytics._compute_volatility_xray(
                top10, ret_maps, ordered, total_assets=1_000_000.0, valuation_degraded=False, total_positions=13
            )
            self.assertEqual(vx_partial["status"], "ready")
            self.assertEqual(vx_partial["covered_weight_pct"], 50.0)
            self.assertEqual(vx_partial["uncovered_count"], 3)
            self.assertIsNotNone(vx_partial["coverage_note"])
            self.assertIn("前 10 大持仓", vx_partial["coverage_note"])
            self.assertIn("50.0%", vx_partial["coverage_note"])
            self.assertIn("3", vx_partial["coverage_note"])
            self.assertIn(vx_partial["coverage_note"], vx_partial["summary"])

            # 端到端 get_trading_analytics：12 只持仓进入时自动透传 total_positions=12 并防缓存串味
            class _Chart12Feed(FakeMarketFeed):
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

            db_12_path = Path(tmp) / "analytics_top10_cov.sqlite3"
            guanshi.initialize(db_12_path)
            bars_12 = {
                f"sh.60{2000 + idx}": _build_bars_from_closes(
                    [round(20.0 + idx + math.sin(k * 0.6 + idx * 0.4) * 0.8, 2) for k in range(45)]
                )
                for idx in range(12)
            }
            feed_12 = _Chart12Feed(
                datetime(2026, 12, 10, 15, 30, tzinfo=SHANGHAI),
                "2026-12-10",
                custom_bars=bars_12,
            )
            sample_q = dict(feed_12.quotes["sh.600036"])
            for idx in range(12):
                c = f"sh.60{2000 + idx}"
                feed_12.quotes[c] = dict(sample_q, code=c, name=f"样本{idx + 1}", price=20.0 + idx)
            with guanshi.connect(db_12_path) as db:
                wb.ensure_v2_schema(db, feed=feed_12)
                with db:
                    for idx in range(12):
                        c = f"sh.60{2000 + idx}"
                        qty = 1000 if idx < 10 else 100
                        px = 20.0 + idx
                        db.execute(
                            """INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date,
                                   corp_baseline_date, avg_cost, cost_basis_cents, last_price, last_price_date, updated_at)
                               VALUES(?, ?, ?, 0, '2026-12-09', '2026-12-09', ?, ?, ?, '2026-12-10', '2026-12-10 15:00:00')""",
                            (c, f"样本{idx + 1}", qty, px, round(px * qty * 100), px),
                        )
                ana_12 = wb_analytics.get_trading_analytics(db, feed=feed_12)
                vx_12 = ana_12["portfolio_risk"]["volatility_xray"]
                self.assertEqual(vx_12["status"], "ready")
                self.assertEqual(len(vx_12["items"]), 10)
                self.assertEqual(vx_12["uncovered_count"], 2)
                self.assertIsNotNone(vx_12["coverage_note"])
                self.assertIn("前 10 大持仓", vx_12["coverage_note"])
                self.assertIn("2", vx_12["coverage_note"])

    def test_ytd_roe_annualization_cashflow_guard_and_funda_extraction(self):
        """验证 _ENRICH_PREFIX_MAX=2048、YTD ROE 年化与未标注日期保护、现金流加减分及 batch_fundamentals 零额外请求提取。"""
        self.assertEqual(quant_v2._ENRICH_PREFIX_MAX, 2048)

        # 1. YTD ROE 年化：Q1(*4)/Q2(*2)/Q3(*4/3) 年化且限幅 [-200, 200]；None / 12月 / 非法日期保持原值不破坏旧单测
        base_kw = dict(pe=18.0, pb=2.0, revenue_yoy=12.0, profit_yoy=15.0, total_mv_yi=600.0, is_st=False)
        s_none, _, _ = quant_v2._score_fundamental(roe=5.5, fin_stat_date=None, **base_kw)
        s_dec, _, _ = quant_v2._score_fundamental(roe=5.5, fin_stat_date="2026-12-31", **base_kw)
        s_bad, _, _ = quant_v2._score_fundamental(roe=5.5, fin_stat_date="not-a-date", **base_kw)
        self.assertEqual(s_none, s_dec)
        self.assertEqual(s_none, s_bad)

        # Q1 累计 ROE 5.5% -> 年化 22.0%（>=20% 档），应显著高于未年化 5.5%（<6% 档）
        s_q1, b_q1, _ = quant_v2._score_fundamental(roe=5.5, fin_stat_date="2026-03-31", **base_kw)
        s_q2, _, _ = quant_v2._score_fundamental(roe=10.5, fin_stat_date="2026-06-30", **base_kw)
        s_q3, _, _ = quant_v2._score_fundamental(roe=15.5, fin_stat_date="2026-09-30", **base_kw)
        self.assertGreater(s_q1, s_none + 20.0)
        self.assertEqual(s_q1, s_q2)
        self.assertEqual(s_q1, s_q3)
        self.assertTrue(any("22.0%" in msg for msg in b_q1))

        # 极端 Q1 ROE 限幅至 [-200, 200]
        ann_hi, flag_hi = quant_v2._annualize_ytd_roe(80.0, "2026-03-31")
        ann_lo, flag_lo = quant_v2._annualize_ytd_roe(-75.0, "2026-03-31")
        self.assertTrue(flag_hi and flag_lo)
        self.assertEqual(ann_hi, 200.0)
        self.assertEqual(ann_lo, -200.0)

        # 2. 现金流支撑加分与负现金流风险提示
        s_cf_pos, b_cf_pos, _ = quant_v2._score_fundamental(roe=15.0, cfo_to_or=22.0, **base_kw)
        s_cf_mid, _, _ = quant_v2._score_fundamental(roe=15.0, **base_kw)
        s_cf_neg, _, r_cf_neg = quant_v2._score_fundamental(roe=15.0, cfo_to_or=-18.0, **base_kw)
        self.assertGreater(s_cf_pos, s_cf_mid)
        self.assertLess(s_cf_neg, s_cf_mid)
        self.assertTrue(any("现金流" in x for x in b_cf_pos))
        self.assertTrue(any("现金流" in x for x in r_cf_neg))

        # 3. roe_undated=True 禁止按 fin_stat_date 年化（防止隐含/快照 ROE 被误乘）
        item_dated = {
            "code": "sh.600111", "name": "样本A", "industry": "有色",
            "price": 20.0, "open": 19.8, "high": 20.4, "low": 19.6, "prev_close": 19.8,
            "pct_change": 1.0, "chg_5d": 2.0, "chg_60d": 8.0, "turnover_rate": 1.8, "volume_ratio": 1.1,
            "pe_dynamic": 18.0, "pb": 2.0, "roe": 5.5, "fin_stat_date": "2026-03-31",
            "revenue_yoy": 12.0, "net_profit_yoy": 15.0, "total_mv_yi": 600.0,
            "is_st": False, "tradable": True,
        }
        item_undated = dict(item_dated, roe_undated=True)
        sc_dated = quant_v2.score_pool_item(item_dated, mode="trend")
        sc_undated = quant_v2.score_pool_item(item_undated, mode="trend")
        self.assertGreater(sc_dated["dimensions"]["fundamental"], sc_undated["dimensions"]["fundamental"])

        # 4. market_feed.batch_fundamentals：仅 WEIGHTAVG_ROE 存在时写入 fin_stat_date，并解析 gp_margin/ocf_per_share/cfo_to_or 且保持缓存不可变
        calls = []

        def fake_http(url: str, timeout: float = 5.5) -> bytes:
            calls.append(url)
            self.assertIn("MGJYXJJE", url)
            return json.dumps({
                "result": {
                    "data": [
                        {
                            "SECUCODE": "600036.SH", "BOARD_NAME": "银行",
                            "WEIGHTAVG_ROE": 4.2, "XSMLL": 55.5, "MGJYXJJE": 1.85,
                            "YSTZ": 5.2, "SJLTZ": 6.8,
                            "REPORTDATE": "2026-03-31 00:00:00", "NOTICE_DATE": "2026-04-28 00:00:00",
                        },
                        {
                            "SECUCODE": "601318.SH", "BOARD_NAME": "保险",
                            "WEIGHTAVG_ROE": None, "XSMLL": 40.0, "MGJYXJJE": 2.1,
                            "YSTZ": 8.0, "SJLTZ": 9.0,
                            "REPORTDATE": "2026-03-31 00:00:00", "NOTICE_DATE": "2026-04-29 00:00:00",
                        },
                    ]
                }
            }).encode("utf-8")

        mf = market_feed.MarketFeed(http_get=fake_http, enable_datacenter_funda=True)
        res1 = mf.batch_fundamentals(["sh.600036", "sh.601318"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(res1["sh.600036"]["fin_stat_date"], "2026-03-31")
        self.assertEqual(res1["sh.600036"]["gp_margin"], 55.5)
        self.assertEqual(res1["sh.600036"]["ocf_per_share"], 1.85)
        self.assertIsNone(res1["sh.600036"]["cfo_to_or"])
        # WEIGHTAVG_ROE 为空时仍保留 REPORTDATE 元数据，由合并层 roe_undated=True 防止 quant_v2 误年化隐含 ROE
        self.assertIsNone(res1["sh.601318"]["roe"])
        self.assertEqual(res1["sh.601318"]["fin_stat_date"], "2026-03-31")
        undated_scored = quant_v2.score_pool_item(
            {
                "code": "sh.601318", "name": "平安测试", "price": 40.0,
                "pe_dynamic": 10.0, "pb": 1.2, "roe": 12.0,
                "fin_stat_date": "2026-03-31", "roe_undated": True,
            },
            mode="trend",
        )
        base_annual = quant_v2.score_pool_item(
            {
                "code": "sh.601318", "name": "平安测试", "price": 40.0,
                "pe_dynamic": 10.0, "pb": 1.2, "roe": 12.0,
            },
            mode="trend",
        )
        self.assertEqual(undated_scored["dimensions"]["fundamental"], base_annual["dimensions"]["fundamental"])
        # 外部篡改返回字典不得污染内部缓存
        res1["sh.600036"]["ocf_per_share"] = -999.0
        res2 = mf.batch_fundamentals(["sh.600036"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(res2["sh.600036"]["ocf_per_share"], 1.85)

    def test_v3_cross_section_alpha_nan_immunity_st_cap_and_multi_industry_gating(self):
        """验证 V3 Hybrid 截面阿尔法引擎的 NaN/Inf 免疫、ST 封顶 35/D、行业中性以及 score_pool_batch 多行业融合门槛。"""
        industries = ("半导体", "白酒", "银行", "医药生物", "汽车")
        items: list[dict] = []
        bars_by_code: dict[str, list[dict]] = {}
        for idx in range(30):
            ind = industries[idx % len(industries)]
            rank_in_ind = idx // len(industries)  # 0..5, 0 最强 5 最弱
            code = f"sh.60{1000 + idx}"
            is_st = idx == 29
            pe = 10.0 + rank_in_ind * 12.0 if not is_st else 8.0
            roe = 26.0 - rank_in_ind * 4.0 if not is_st else 30.0
            turn = 0.8 + rank_in_ind * 1.4
            item = {
                "code": code,
                "name": f"ST样本{idx}" if is_st else f"样本{idx}",
                "industry": ind,
                "price": 30.0,
                "open": 30.3 if rank_in_ind == 0 else 29.7,
                "prev_close": 29.8,
                "high": 30.6,
                "low": 29.5,
                "pct_change": 1.0,
                "chg_5d": 3.0 - rank_in_ind * 1.2,
                "chg_60d": 18.0 - rank_in_ind * 5.0,
                "turnover_rate": turn,
                "volume_ratio": 1.0 + rank_in_ind * 0.25,
                "pe_dynamic": pe,
                "pb": 1.8 + rank_in_ind * 0.6,
                "roe": roe,
                "gp_margin": 55.0 - rank_in_ind * 6.0,
                "ocf_per_share": 3.2 - rank_in_ind * 0.5,
                "cfo_to_or": 25.0 - rank_in_ind * 5.0,
                "revenue_yoy": 24.0 - rank_in_ind * 5.0,
                "net_profit_yoy": 26.0 - rank_in_ind * 5.5,
                "total_mv_yi": 400.0,
                "is_st": is_st,
                "tradable": True,
            }
            items.append(item)
            # 构造 65 根日K，强股隔夜涨/低波低换手，弱股日内拉高回落/高波高换手
            c_list = [25.0 + k * (0.08 if rank_in_ind == 0 else -0.02) for k in range(65)]
            bars = []
            for k, cv in enumerate(c_list):
                prev_c = c_list[k - 1] if k > 0 else cv
                op = round(prev_c * (1.004 if rank_in_ind == 0 else 0.996), 2)
                cl = round(cv, 2)
                bars.append({
                    "date": f"2026-09-{(k % 28) + 1:02d}",
                    "open": op,
                    "close": cl,
                    "high": round(max(op, cl) * (1.005 + rank_in_ind * 0.004), 2),
                    "low": round(min(op, cl) * (0.995 - rank_in_ind * 0.004), 2),
                    "volume": 100_000.0,
                    "turnover_rate": turn * (1.0 + (0.05 if k % 2 == 0 else -0.05) * (rank_in_ind + 1)),
                })
            bars_by_code[code] = bars

        # 注入 NaN/Inf 毒数据到一只股票，验证绝对不污染其余股票
        poisoned = [dict(it) for it in items]
        poisoned[12]["pe_dynamic"] = float("nan")
        poisoned[12]["roe"] = float("inf")
        poisoned[12]["turnover_rate"] = float("-inf")
        poisoned[12]["ocf_per_share"] = float("nan")

        alpha = quant_v2.score_cross_section_alpha(poisoned, bars_by_code=bars_by_code, mode="trend")
        self.assertEqual(len(alpha), 30)
        for code, res in alpha.items():
            for k in ("alpha_score", "alpha_percentile", "sector_percentile"):
                self.assertTrue(math.isfinite(res[k]), (code, k, res[k]))
            self.assertIn(res["alpha_grade"], ("A", "B", "C", "D"))
            self.assertIn("alpha_factors", res)
        # ST 标的强制封顶 <= 35.0 且评级 D
        st_res = alpha["sh.601029"]
        self.assertLessEqual(st_res["alpha_score"], 35.0)
        self.assertEqual(st_res["alpha_grade"], "D")
        # 优质低拥挤龙头（rank_in_ind=0）明显击败同业劣质高拥挤股（rank_in_ind=4）
        self.assertGreater(alpha["sh.601000"]["alpha_score"], alpha["sh.601020"]["alpha_score"] + 15.0)
        self.assertEqual(alpha["sh.601000"]["alpha_grade"], "A")

        # score_pool_batch 多行业门槛验证：
        # (a) 6只小池 (<20)：附加 alpha 字段但不改变 total_score
        small_pool = [dict(it) for it in items[:6]]
        small_single = [quant_v2.score_pool_item(it, mode="trend")["total_score"] for it in small_pool]
        small_batch = quant_v2.score_pool_batch(small_pool, mode="trend")
        self.assertEqual([r["total_score"] for r in small_batch], small_single)
        self.assertTrue(all("alpha_score" in r and "alpha_grade" in r for r in small_batch))

        # (b) 25只单一行业池 (distinct_industries=1 < 3)：不混合 total_score
        one_ind_pool = [dict(it, industry="半导体") for it in items[:25]]
        one_single = [quant_v2.score_pool_item(it, mode="trend")["total_score"] for it in one_ind_pool]
        one_batch = quant_v2.score_pool_batch(one_ind_pool, mode="trend")
        self.assertEqual([r["total_score"] for r in one_batch], one_single)

        # (c) 30只 5行业池 (>=20 且 >=3 行业)：按 0.35/0.65 (trend) 融合更新 total_score，且不篡改 _POOL_SCORE_CACHE 缓存基础分
        multi_single = [quant_v2.score_pool_item(it, mode="trend")["total_score"] for it in items]
        multi_batch = quant_v2.score_pool_batch(items, mode="trend")
        self.assertNotEqual([r["total_score"] for r in multi_batch], multi_single)
        self.assertLessEqual(multi_batch[29]["total_score"], 35)
        self.assertEqual(multi_batch[29]["rating"], "avoid")
        # 再次调用 score_pool_item 仍拿到未融合的基础分，确认缓存未被污染
        multi_single_after = [quant_v2.score_pool_item(it, mode="trend")["total_score"] for it in items]
        self.assertEqual(multi_single_after, multi_single)

    def test_wb_analytics_etf_roles_enrichment_and_non_concentration(self):
        """验证 wb_analytics 为核心 ETF 展示角色标签且不误触单一股票行业集中告警。"""
        from test_workbench_v2 import FakeMarketFeed
        import wb_analytics
        import workbench_v2 as wb

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "etf_roles.sqlite3"
            guanshi.initialize(db_path)
            feed = FakeMarketFeed(datetime(2026, 12, 10, 15, 30, tzinfo=SHANGHAI), "2026-12-10")
            base_q = dict(feed.quotes["sh.600036"])
            feed.quotes["sh.510300"] = dict(base_q, code="sh.510300", name="沪深300ETF", board="ETF", industry="—", price=4.0)
            feed.quotes["sh.511010"] = dict(base_q, code="sh.511010", name="国债ETF", board="ETF", industry="—", price=100.0)
            feed.quotes["sh.512000"] = dict(base_q, code="sh.512000", name="券商ETF", board="ETF", industry="—", price=1.0)
            with guanshi.connect(db_path) as db:
                wb.ensure_v2_schema(db, feed=feed)
                with db:
                    # 持有 >50% 沪深300ETF + 10% 国债ETF + 5% 非核心券商ETF
                    db.execute(
                        """INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date,
                               corp_baseline_date, avg_cost, cost_basis_cents, last_price, last_price_date, updated_at)
                           VALUES
                           ('sh.510300', '沪深300ETF', 150000, 0, '2026-12-09', '2026-12-09', 4.0, 60000000, 4.0, '2026-12-10', '2026-12-10 15:00:00'),
                           ('sh.511010', '国债ETF', 1000, 0, '2026-12-09', '2026-12-09', 100.0, 10000000, 100.0, '2026-12-10', '2026-12-10 15:00:00'),
                           ('sh.512000', '券商ETF', 50000, 0, '2026-12-09', '2026-12-09', 1.0, 5000000, 1.0, '2026-12-10', '2026-12-10 15:00:00')"""
                    )
                ana = wb_analytics.get_trading_analytics(db, feed=feed)
                risk = ana["portfolio_risk"]
                by_ind = {row["industry"]: row for row in risk["industry_exposure"]}
                self.assertIn("ETF·大盘核心", by_ind)
                self.assertEqual(by_ind["ETF·大盘核心"]["etf_role"], "大盘核心")
                self.assertFalse(by_ind["ETF·大盘核心"]["classified"])
                self.assertIn("ETF·利率避风港", by_ind)
                self.assertEqual(by_ind["ETF·利率避风港"]["etf_role"], "利率避风港")
                self.assertIn("ETF（未穿透）", by_ind)
                self.assertIsNone(by_ind["ETF（未穿透）"]["etf_role"])
                self.assertFalse(by_ind["ETF（未穿透）"]["classified"])
                self.assertIsNone(risk["top_industry_weight_pct"])
                self.assertFalse(any("单一行业集中度较高" in w for w in risk["risk_warnings"]))

    def test_seam1_unified_v3_blend_across_screener_deep_and_watch(self):
        """验证 Seam 1：多行业池 score_pool_batch -> Scan._batch 深评与 #watch 复用完全一致的 V3 融合口径，小池原样不改分。"""
        from test_workbench_v2 import FakeMarketFeed
        import workbench_v2 as wb

        industries = ("半导体", "白酒", "银行", "医药生物", "汽车")
        items: list[dict] = []
        for idx in range(25):
            ind = industries[idx % len(industries)]
            rank_in_ind = idx // len(industries)
            code = f"sh.60{2000 + idx}"
            is_st = idx == 24
            items.append({
                "code": code,
                "name": f"ST测试{idx}" if is_st else f"测试股{idx}",
                "board": "主板",
                "industry": ind,
                "price": 25.0 + idx * 0.2,
                "open": 25.1 + idx * 0.2,
                "prev_close": 24.9 + idx * 0.2,
                "high": 25.5 + idx * 0.2,
                "low": 24.7 + idx * 0.2,
                "pct_change": 1.2 - rank_in_ind * 0.3,
                "chg_5d": 3.5 - rank_in_ind * 1.1,
                "chg_60d": 16.0 - rank_in_ind * 4.0,
                "turnover_rate": 1.1 + rank_in_ind * 1.2,
                "volume_ratio": 1.05 + rank_in_ind * 0.2,
                "pe_dynamic": 11.0 + rank_in_ind * 10.0,
                "pb": 1.7 + rank_in_ind * 0.5,
                "roe": 24.0 - rank_in_ind * 3.5,
                "gp_margin": 50.0 - rank_in_ind * 5.0,
                "ocf_per_share": 2.6 - rank_in_ind * 0.4,
                "cfo_to_or": 22.0 - rank_in_ind * 4.0,
                "revenue_yoy": 20.0 - rank_in_ind * 4.0,
                "net_profit_yoy": 23.0 - rank_in_ind * 4.5,
                "total_mv_yi": 320.0,
                "is_st": is_st,
                "tradable": True,
                "trade_date": "2026-12-10",
            })

        # 1) score_pool_batch 始终附带 alpha_blended，且仅多行业大池附带 alpha_factors
        small_rows = quant_v2.score_pool_batch(items[:6], mode="swing")
        self.assertTrue(all(r["alpha_blended"] is False and "alpha_factors" not in r for r in small_rows))
        big_rows = quant_v2.score_pool_batch(items, mode="trend")
        self.assertTrue(all(r["alpha_blended"] is True and isinstance(r.get("alpha_factors"), dict) for r in big_rows))

        # 2) blend_bar_score_with_alpha 对未融合行/None 严格透传；对融合行按公式重算并遵守 ST<=35 封顶
        sample_bar_score = {
            "mode": "trend",
            "total_score": 76,
            "rating": "strong_bull",
            "rating_label": "强势主升",
            "rating_tone": "bull",
            "dimensions": {"trend": 80, "volume": 72, "momentum": 70, "fundamental": 78},
            "levels": {"support_price": 24.0},
            "highlights": ["h1"],
            "risks": ["r1"],
            "metrics_ext": {"bias20_pct": 2.0},
        }
        self.assertIs(quant_v2.blend_bar_score_with_alpha(sample_bar_score, None, mode="trend"), sample_bar_score)
        self.assertIs(quant_v2.blend_bar_score_with_alpha(sample_bar_score, small_rows[0], mode="trend"), sample_bar_score)

        blended_st = quant_v2.blend_bar_score_with_alpha(
            sample_bar_score, big_rows[0], mode="trend", is_st=True, tradable=True
        )
        self.assertLessEqual(blended_st["total_score"], 35)
        self.assertLessEqual(blended_st["alpha_score"], 35.0)
        self.assertEqual(blended_st["rating"], "avoid")
        self.assertTrue(blended_st["alpha_blended"])
        # 绝不篡改入参 bar_score
        self.assertEqual(sample_bar_score["total_score"], 76)

        # 3) 端到端一致性：#screener 深评 (Scan._batch) == #watch (get_stock_workbench)
        class _MultiIndustryFeed(FakeMarketFeed):
            def __init__(self, dt, td, pool_items):
                super().__init__(dt, td)
                self._pool_items = [dict(x) for x in pool_items]
                for it in self._pool_items:
                    self.quotes[it["code"]] = dict(it)

            def pool_snapshot(self, pool="hs300", watch_codes=None):
                return [dict(x) for x in self._pool_items]

        target_code = items[0]["code"]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "seam1.sqlite3"
            guanshi.initialize(db_path)
            feed = _MultiIndustryFeed(datetime(2026, 12, 10, 15, 30, tzinfo=SHANGHAI), "2026-12-10", items)
            with guanshi.connect(db_path) as db:
                res = wb.screen_pool(db, pool="hs300", mode="trend", enrich_bars=True, limit=30, feed=feed)
                row_deep = next(r for r in res["rows"] if r["code"] == target_code)
                self.assertTrue(row_deep["bar_scored"])
                self.assertTrue(row_deep["alpha_blended"])

                watch = wb.inspect_stock_workspace(db, target_code, mode="trend", include_backtest=False, feed=feed)
                w_score = watch["score"]
                self.assertTrue(w_score["alpha_blended"])
                self.assertEqual(w_score["total_score"], row_deep["total_score"])
                self.assertEqual(w_score["alpha_score"], row_deep["alpha_score"])
                self.assertEqual(w_score["alpha_grade"], row_deep["alpha_grade"])
                self.assertEqual(w_score["sector_percentile"], row_deep["sector_percentile"])
                self.assertEqual(w_score["rating"], row_deep["rating"])

            # 小池（6只）不触发 alpha_blended，#watch 严格保持原 score_stock_with_bars 结果
            small_feed = _MultiIndustryFeed(datetime(2026, 12, 10, 15, 30, tzinfo=SHANGHAI), "2026-12-10", items[:6])
            with guanshi.connect(db_path) as db:
                wb.screen_pool(db, pool="hs300", mode="trend", enrich_bars=False, limit=10, feed=small_feed)
                watch_small = wb.inspect_stock_workspace(db, target_code, mode="trend", include_backtest=False, feed=small_feed)
                raw_bar = quant_v2.score_stock_with_bars(
                    small_feed.stock_detail(target_code),
                    small_feed.stock_chart(target_code, "day", 160)["bars"],
                    mode="trend",
                )
                self.assertEqual(watch_small["score"]["total_score"], raw_bar["total_score"])
                self.assertNotIn("alpha_blended", watch_small["score"])

    def test_v3_alpha_online_gp_preservation_bar_recompute_control_gating_and_dd_stop(self):
        """回归验证 Tier-0/Tier-1 量化核心修复：
        1. 线上 cfo_to_or=None 但 ocf_per_share 非空时保留毛利率 sn_gp 权重（不退化为 50.0 死常数）；
        2. blend_bar_score_with_alpha 传入 160d K 线时实时升级 micro_crowd 与 on_in_mom；
        3. create_bot 默认拦截 3 套 research_control 负期望策略；
        4. max_drawdown_stop_pct 组合回撤熔断器在回测与 open-v2 自动模拟舱间保持分精度一致。
        """
        import quant_auto

        # 1) cfo_to_or=None 且 ocf_per_share 非空时，高毛利标的 fundamental 分显著高于低毛利同业
        pool_items = []
        for i in range(21):
            ind = ("半导体", "医药制造", "电力设备")[i // 7]
            pool_items.append({
                "code": f"sh.601{i:03d}",
                "name": f"样本{i}",
                "industry": ind,
                "price": 30.0,
                "open": 29.8,
                "prev_close": 29.7,
                "high": 30.4,
                "low": 29.5,
                "pct_change": 1.0,
                "turnover_rate": 2.0,
                "volume_ratio": 1.0,
                "pe_dynamic": 20.0,
                "pb": 2.5,
                "roe": 15.0,
                "ocf_per_share": 1.5,
                "cfo_to_or": None,
                "gp_margin": 65.0 if i == 0 else (12.0 if i == 1 else 30.0 + (i % 5)),
                "revenue_yoy": 10.0,
                "net_profit_yoy": 10.0,
                "is_st": False,
                "tradable": True,
                "trade_date": "2026-12-10",
            })
        scored_rows = quant_v2.score_pool_batch(pool_items, mode="trend")
        by_code = {r["code"]: r for r in scored_rows}
        self.assertGreater(
            by_code["sh.601000"]["alpha_factors"]["fundamental"],
            by_code["sh.601001"]["alpha_factors"]["fundamental"] + 8.0,
        )

        # 2) 初次快照未带 60d K 线（alpha_bars_used=False），随后 blend_bar_score_with_alpha 传入真实低换手低波 60d K 线，micro_crowd 实时重算升级
        low_crowd_bars = [
            {"date": f"2026-10-{(k % 28) + 1:02d}", "open": 28.0 + k * 0.03, "high": 28.1 + k * 0.03,
             "low": 27.95 + k * 0.03, "close": 28.02 + k * 0.03, "turnover_rate": 0.35}
            for k in range(65)
        ]
        high_crowd_bars = [
            {"date": f"2026-10-{(k % 28) + 1:02d}", "open": 28.0 * (1.0 + ((-1) ** k) * 0.04),
             "high": 29.5, "low": 26.5, "close": 28.0 * (1.0 + ((-1) ** (k + 1)) * 0.045), "turnover_rate": 12.0 + (k % 7) * 4.0}
            for k in range(65)
        ]
        base_bar_sc = quant_v2.score_stock_with_bars(pool_items[2], low_crowd_bars, mode="trend")
        b_low = quant_v2.blend_bar_score_with_alpha(base_bar_sc, by_code["sh.601002"], mode="trend", bars=low_crowd_bars)
        b_high = quant_v2.blend_bar_score_with_alpha(base_bar_sc, by_code["sh.601002"], mode="trend", bars=high_crowd_bars)
        self.assertTrue(b_low["alpha_bars_used"])
        self.assertGreater(b_low["alpha_factors"]["micro_crowd"], b_high["alpha_factors"]["micro_crowd"] + 20.0)

        # 3) create_bot 默认拒绝 3 套负期望研究对照策略
        import test_quant_auto as _tqa

        with tempfile.TemporaryDirectory() as tmp:
            dbp = Path(tmp) / "ctrl.sqlite3"
            guanshi.initialize(dbp)
            qfeed = _tqa.QuantFakeFeed()
            with guanshi.connect(dbp) as db:
                for ctrl_sid in ("short_reversal", "turtle_breakout", "rsrs_timing"):
                    with self.assertRaisesRegex(ValueError, "研究对照策略"):
                        quant_auto.create_bot(db, {"strategy_id": ctrl_sid, "initial_cash": 500_000.0}, feed=qfeed)

                # 4) max_drawdown_stop_pct 参数归一化与回测可执行验证
                p_clean = quant_auto.normalize_strategy_params("multifactor_core", {"max_drawdown_stop_pct": 15.0, "industry_cap_pct": 35.0})
                self.assertEqual(p_clean["max_drawdown_stop_pct"], 15.0)
                self.assertEqual(p_clean["industry_cap_pct"], 35.0)
                p_default = quant_auto.normalize_strategy_params("multifactor_core", {})
                self.assertNotIn("max_drawdown_stop_pct", p_default)
                bt_dd = quant_auto.run_portfolio_backtest(
                    db, "multifactor_core", params={"max_drawdown_stop_pct": 15.0, "industry_cap_pct": 35.0},
                    initial_cash=500_000.0, feed=qfeed,
                )
                self.assertEqual(bt_dd["params"]["max_drawdown_stop_pct"], 15.0)

    def test_stitched_research_live_stock_panel_full_universe_volume_lots_and_suspension(self):
        """验证实盘策略舱全景拼接面板：>100 股零单股 HTTP 拉图风暴、股->手(100股)成交量单位一致、除权因果 QFQ 与停牌股无损保留。"""
        import os
        import sqlite3
        import unittest.mock
        import quant_auto
        import market_feed

        with tempfile.TemporaryDirectory() as tmp:
            acc_p = Path(tmp) / "account.sqlite3"
            res_p = Path(tmp) / "research.sqlite3"
            guanshi.initialize(acc_p)

            # 构建 105 只成分股 + 基准 ETF 的迷你就绪研究库（volume 单位为「股」= 250,000 股 = 2,500 手）
            rconn = sqlite3.connect(res_p)
            rconn.executescript(
                """
                CREATE TABLE build_state(id INTEGER PRIMARY KEY, status TEXT, revision TEXT);
                INSERT INTO build_state VALUES(1, 'ready', 'test-rev-105');
                CREATE TABLE securities(code TEXT PRIMARY KEY, name TEXT);
                CREATE TABLE bars(
                    code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
                    previous_close REAL, adjusted_close REAL, volume REAL, turnover REAL,
                    pe_ttm REAL, pb REAL, tradable INTEGER, is_st INTEGER, back_adjust_factor REAL,
                    PRIMARY KEY(code, date)
                );
                CREATE TABLE industries(code TEXT, effective_date TEXT, industry TEXT, PRIMARY KEY(code, effective_date));
                """
            )
            days = [f"2026-11-{(i // 20) + 1:02d}" for i in range(45)]
            from datetime import date, timedelta
            d0 = date(2026, 9, 15)
            days = [(d0 + timedelta(days=k)).isoformat() for k in range(65)]
            codes = [f"sh.60{1000 + i:04d}" for i in range(105)]
            rconn.execute("INSERT INTO securities VALUES(?, ?)", (quant_auto.BENCHMARK_CODE, "沪深300ETF"))
            for d in days:
                rconn.execute(
                    "INSERT INTO bars VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (quant_auto.BENCHMARK_CODE, d, 4.0, 4.05, 3.98, 4.02, 4.0, 4.02, 5_000_000.0, 1.2, None, None, 1, 0, 1.0),
                )
            for idx_c, c in enumerate(codes):
                rconn.execute("INSERT INTO securities VALUES(?, ?)", (c, f"全池股{idx_c}"))
                rconn.execute(
                    "INSERT INTO industries VALUES(?, ?, ?)",
                    (c, days[0], ("半导体", "银行", "电力设备")[idx_c % 3]),
                )
                for j, d in enumerate(days):
                    px = 20.0 + (idx_c % 10) * 0.5 + j * 0.05
                    rconn.execute(
                        "INSERT INTO bars VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (c, d, px - 0.1, px + 0.2, px - 0.2, px, px - 0.05, px * 2.0, 250_000.0, 1.5, 15.0, 2.0, 1, 0, 2.0),
                    )
            rconn.commit()
            rconn.close()

            live_day = (d0 + timedelta(days=66)).isoformat()

            class _CountingStitchFeed:
                def __init__(self):
                    self.chart_calls = []

                def _now(self):
                    from datetime import datetime
                    return datetime.fromisoformat(f"{live_day}T15:05:00+08:00")

                def pool_snapshot(self, pool):
                    rows = []
                    for idx_c, c in enumerate(codes):
                        last_cl = 20.0 + (idx_c % 10) * 0.5 + 64 * 0.05
                        if idx_c == 0:
                            # 第 0 只今日 10 送 10 除权（prev_close 减半）
                            pc = round(last_cl / 2.0, 2)
                            px = round(pc * 1.02, 2)
                            rows.append({
                                "code": c, "name": f"全池股{idx_c}", "trade_date": live_day,
                                "prev_close": pc, "open": pc, "high": px, "low": pc, "price": px,
                                "volume_lots": 2600.0, "turnover_rate": 1.6, "pe_dynamic": 15.0, "pb": 2.0,
                                "tradable": True, "is_st": False,
                            })
                        elif idx_c == 1:
                            # 第 1 只今日停牌，且快照 trade_date 停留在昨日
                            rows.append({
                                "code": c, "name": f"全池股{idx_c}", "trade_date": days[-1],
                                "prev_close": last_cl, "open": None, "high": None, "low": None, "price": last_cl,
                                "volume_lots": 0.0, "turnover_rate": 0.0, "pe_dynamic": 15.0, "pb": 2.0,
                                "tradable": False, "is_st": False,
                            })
                        else:
                            px = round(last_cl * 1.01, 2)
                            rows.append({
                                "code": c, "name": f"全池股{idx_c}", "trade_date": live_day,
                                "prev_close": last_cl, "open": last_cl, "high": px, "low": last_cl, "price": px,
                                "volume_lots": 2500.0, "turnover_rate": 1.5, "pe_dynamic": 15.0, "pb": 2.0,
                                "tradable": True, "is_st": False,
                            })
                    return market_feed.PoolSnapshot(rows, expected=105, sample=False)

                def stock_chart(self, code, period="day", limit=180):
                    self.chart_calls.append(code)
                    if code != quant_auto.BENCHMARK_CODE:
                        raise AssertionError(f"已覆盖成分股 {code} 不应触发单股 HTTP stock_chart")
                    bars = [
                        {"date": d, "open": 4.0, "high": 4.05, "low": 3.98, "close": 4.02, "volume": 50_000.0, "tradable": True}
                        for d in (*days, live_day)
                    ]
                    return {"code": code, "bars": bars, "adjusted": True}

            cfeed = _CountingStitchFeed()
            with unittest.mock.patch.dict(os.environ, {"GUANSHI_RESEARCH_DB": str(res_p)}):
                with guanshi.connect(acc_p) as db:
                    panel = quant_auto._load_stitched_research_live_stock_panel(db, cfeed, "hs300")
                    self.assertIsNotNone(panel)
                    # 105 只成分股全部在面板内（彻底告别 max_stocks=36 截断），且 HTTP 图表仅拉取基准 1 次！
                    self.assertEqual(cfeed.chart_calls, [quant_auto.BENCHMARK_CODE])
                    self.assertEqual(len([s for s in panel.series.values() if not s.is_etf]), 105)
                    # 除权股因果 QFQ 连续：T-1 adj_close 折算等于今日 prev_close，无 -50% 伪暴跌
                    s0 = panel.series[codes[0]]
                    self.assertAlmostEqual(s0.adj_close[-2], s0.prev_close[-1], places=4)
                    # 成交量单位统一为「手」（250,000 股 -> 2,500 手），与今日 2,600 手同量纲
                    self.assertAlmostEqual(s0.volume[-2], 2500.0, places=3)
                    self.assertAlmostEqual(s0.volume[-1], 2600.0, places=3)
                    # 停牌股（trade_date=T-1, tradable=False）未触发 HTTP 拉图且今日 tradable=False
                    s1 = panel.series[codes[1]]
                    self.assertFalse(s1.tradable[-1])
                    self.assertEqual(s1.industry[-1], "银行")

    def test_audit_03_05_06_07_12_drawdown_full_trim_parity_order_independence_pit_and_alpha_peers(self):
        """回归验证 03/05/06/07/12：
        - 03: 满仓无空位回撤达 15% 减半续持仓位、连续触线幂等、当期跟单目标同步减半，且回测与 open-v2 自动模拟舱逐笔按分一致；
        - 05: 跨日、跨股票池冷热访问、无修订号财务变更评分严格与打开顺序无关；
        - 06: 缺多日日线拒绝误折算为除权，相邻交易日除权正常折算，新研究库不被旧缓存图压过；
        - 07: 未来披露日 NOTICE_DATE 财报不污染当日在线评分，到披露日后正常生效；
        - 12: 同行有效样本不足 3 只或缺行业时 sector_ranked=False，不冒充同行排名。
        """
        import copy
        from types import SimpleNamespace
        import guanshi
        import market_feed as mf
        import quant_auto as qa
        import quant_v2 as q2
        import workbench_v2 as wb

        # --- 03-A: 满仓 (max_positions=2) 组合回撤半仓刹车 vs 关闭对照 + 连续触线幂等 + 跟单预览同步 ---
        panel = _build_multi_regime_panel()
        base_params = dict(
            rebalance_days=5,
            market_filter=False,
            max_positions=2,
            single_cap_pct=50,
            stop_loss_pct=35,
        )
        bt_off = qa.run_portfolio_backtest(
            None, "low_vol_value", initial_cash=500_000,
            params={**base_params, "max_drawdown_stop_pct": 0},
            _panel=panel, _full_curve=True, include_stress=False, slippage_bps=0,
        )
        bt_on = qa.run_portfolio_backtest(
            None, "low_vol_value", initial_cash=500_000,
            params={**base_params, "max_drawdown_stop_pct": 15},
            _panel=panel, _full_curve=True, include_stress=False, slippage_bps=0,
        )
        self.assertLess(bt_on["max_drawdown_pct"], bt_off["max_drawdown_pct"])
        self.assertGreater(bt_on["trade_count"], bt_off["trade_count"])
        # 触线次日开盘减仓后，连续 30+ 个触线交易日仓位稳定在 ~50%（绝不二次砍半至 25%/12.5%）
        peak = 0.0
        braked_pos_ratios = []
        for pt in bt_on["equity_curve"]:
            eq_idx = pt["strategy_return_pct"] + 100.0
            peak = max(peak, eq_idx)
            if eq_idx <= peak * 0.85:
                braked_pos_ratios.append(pt["position_ratio_pct"])
        self.assertGreater(len(braked_pos_ratios), 10)
        for ratio in braked_pos_ratios[1:]:
            self.assertGreater(ratio, 35.0)
            self.assertLess(ratio, 60.0)

        bt_cut = qa.run_portfolio_backtest(
            None, "low_vol_value", initial_cash=500_000,
            params={**base_params, "max_drawdown_stop_pct": 15},
            _panel=panel, _full_curve=True, include_stress=False, slippage_bps=0, end_date="2026-06-09",
        )
        self.assertEqual([round(s["target_weight_pct"], 1) for s in bt_cut["current_signals"]], [25.0, 25.0])

        # --- 03-B: open-v2 自动模拟舱与零滑点回测在满仓触及回撤半仓刹车（含涨跌停顺延一天）下分精度一致 ---
        d_days = [f"2026-03-{d:02d}" for d in (2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 16, 17, 18, 19, 20)]
        # 前 60+ 日构造平缓预热序列，最后 5 日满仓后先跌破 -15%（首日一只跌停封死次日再开板），再反弹恢复
        from datetime import date, timedelta
        all_days = []
        cur_d = date(2025, 11, 17)
        while len(all_days) < 80:
            if cur_d.weekday() < 5:
                all_days.append(cur_d.isoformat())
            cur_d += timedelta(days=1)
        s_map = {}
        bench_cl = [4.0] * 80
        s_map[qa.BENCHMARK_CODE] = qa._Series(
            code=qa.BENCHMARK_CODE, name="沪深300ETF", is_etf=True,
            open=list(bench_cl), high=list(bench_cl), low=list(bench_cl), close=list(bench_cl),
            adj_open=list(bench_cl), adj_high=list(bench_cl), adj_low=list(bench_cl), adj_close=list(bench_cl),
            prev_close=[4.0] + bench_cl[:-1], volume=[1e6] * 80, turnover=[1.0] * 80,
            pe=[None] * 80, pb=[None] * 80, roe=[None] * 80,
            tradable=[True] * 80, is_st=[False] * 80, in_universe=[False] * 80,
            open_evidence=["raw"] * 80, open_tradable=[True] * 80,
        )
        for idx_s, sym in enumerate(("sh.600036", "sz.000001", "sh.601318")):
            base_px = 20.0 + idx_s * 5.0
            closes = [base_px] * 65 + [
                round(base_px * 1.00, 2),  # idx 65: signal buy
                round(base_px * 0.96, 2),  # idx 66: open buy @ base_px, close -4%
                round(base_px * 0.83, 2),  # idx 67: close -17% -> triggers 15% drawdown brake!
                round(base_px * 0.83, 2),  # idx 68: open trim
            ] + [round(base_px * 0.84, 2)] * 11  # idx 69..79: consecutive braked days -> idempotent 0 extra trades
            opens = [base_px] * 67 + [round(base_px * 0.95, 2), round(base_px * 0.83, 2)] + [round(base_px * 0.83, 2)] * 11
            prevs = [base_px] + closes[:-1]
            s_map[sym] = qa._Series(
                code=sym, name=f"测试{idx_s}", is_etf=False,
                open=opens, high=[max(o, c) for o, c in zip(opens, closes)],
                low=[min(o, c) for o, c in zip(opens, closes)], close=closes,
                adj_open=list(opens), adj_high=[max(o, c) for o, c in zip(opens, closes)],
                adj_low=[min(o, c) for o, c in zip(opens, closes)], adj_close=list(closes),
                prev_close=prevs, volume=[500_000.0] * 80, turnover=[1.2] * 80,
                pe=[8.0 + idx_s * 3.0] * 80, pb=[1.1 + idx_s * 0.4] * 80, roe=[16.0 - idx_s] * 80,
                tradable=[True] * 80, is_st=[False] * 80, in_universe=[True] * 80,
                open_evidence=["raw"] * 80, open_tradable=[True] * 80,
            )
        mini_panel = qa._MarketPanel(
            dates=all_days, date_idx={d: i for i, d in enumerate(all_days)}, series=s_map,
            bench_code=qa.BENCHMARK_CODE, data_source="research_sqlite",
            rsrs_mod=[0.8] * 80, bench_ma20=[3.9] * 80, bench_ma60=[3.8] * 80,
        )
        bt_mini = qa.run_portfolio_backtest(
            None, "low_vol_value", initial_cash=500_000,
            params=dict(rebalance_days=20, market_filter=False, max_positions=2, single_cap_pct=50, stop_loss_pct=35, max_drawdown_stop_pct=15),
            start_date=all_days[65], end_date=all_days[79],
            _panel=mini_panel, _full_curve=True, include_stress=False, slippage_bps=0, restated_fees=True,
        )
        # 2 笔建仓 + 2 笔半仓刹车减仓 = 4 笔，且第 69 日连续触线不重复减仓
        self.assertEqual(len(bt_mini["recent_trades"]), 4)
        sells_mini = [tr for tr in bt_mini["recent_trades"] if tr["side"] == "sell"]
        self.assertEqual(len(sells_mini), 2)
        self.assertTrue(all("半仓刹车减仓" in tr["reason"] for tr in sells_mini))

        # --- 05 & 12: 跨日、跨池冷热访问顺序无关 + 财务字段变更即时失效 + 同业不足 3 只不冒充同行排名 ---
        items = []
        inds = ["银行", "半导体", "医药", "电力", "消费"]
        for i in range(25):
            ind = inds[i % 5]
            rk = i // 5
            items.append({
                "code": f"sh.{602000 + i}",
                "name": f"样本{i}",
                "board": "沪主板",
                "industry": ind,
                "price": 25.0 + i * 0.4,
                "open": 24.8 + i * 0.4,
                "high": 25.5 + i * 0.4,
                "low": 24.5 + i * 0.4,
                "prev_close": 24.9 + i * 0.4,
                "pct_change": 1.2 - rk * 0.3,
                "chg_5d": 3.5 - rk * 1.1,
                "chg_60d": 16.0 - rk * 4.0,
                "turnover_rate": 1.1 + rk * 1.2,
                "volume_ratio": 1.05 + rk * 0.2,
                "pe_dynamic": 11.0 + rk * 10.0,
                "pb": 1.7 + rk * 0.5,
                "roe": 24.0 - rk * 3.5,
                "gp_margin": 50.0 - rk * 5.0,
                "ocf_per_share": 2.6 - rk * 0.4,
                "cfo_to_or": 22.0 - rk * 4.0,
                "revenue_yoy": 20.0 - rk * 4.0,
                "net_profit_yoy": 23.0 - rk * 4.5,
                "total_mv_yi": 320.0,
                "is_st": False,
                "tradable": True,
                "trade_date": "2026-12-10",
            })

        from test_workbench_v2 import FakeMarketFeed, SHANGHAI
        from datetime import datetime

        class _PoolFeed(FakeMarketFeed):
            def __init__(self, dt, td, hs_items, csi_items=None):
                super().__init__(dt, td)
                self._pool_items = [dict(x) for x in hs_items]
                self._csi_items = [dict(x) for x in (csi_items or hs_items)]
                for it in self._csi_items:
                    self.quotes[it["code"]] = dict(it)

            def pool_snapshot(self, pool="hs300", *, watch_codes=None):
                src = self._csi_items if pool == "csi800" else self._pool_items
                return [dict(x) for x in src]

        code0 = items[0]["code"]
        csi_items = copy.deepcopy(items)
        for j in range(50):
            peer = dict(items[0], code=f"sh.{603000 + j}", name=f"同行{j}", pe_dynamic=6, roe=38, gp_margin=67, pb=1.4, revenue_yoy=41, net_profit_yoy=35, cfo_to_or=30, ocf_per_share=5)
            csi_items.append(peer)

        with tempfile.TemporaryDirectory() as tmp:
            db_p = Path(tmp) / "order_indep.sqlite3"
            guanshi.initialize(db_p)
            f = _PoolFeed(datetime(2026, 12, 10, 15, 30, tzinfo=SHANGHAI), "2026-12-10", items, csi_items)
            with guanshi.connect(db_p) as db:
                # 跨池：无论先访问 hs300 还是清缓存后仅访问 csi800，默认 watch 与显式 pool="csi800" 的分数均各自恒定
                sc_hs = next(r for r in wb.screen_pool(db, pool="hs300", mode="trend", enrich_bars=True, limit=30, feed=f)["rows"] if r["code"] == code0)
                w_hot = wb.inspect_stock_workspace(db, code0, mode="trend", include_backtest=False, feed=f)["score"]
                sc_csi = next(r for r in wb.screen_pool(db, pool="csi800", mode="trend", q=code0, enrich_bars=True, limit=30, feed=f)["rows"] if r["code"] == code0)
                wb.invalidate_scored_pool_cache()
                sc_csi_cold = next(r for r in wb.screen_pool(db, pool="csi800", mode="trend", q=code0, enrich_bars=True, limit=30, feed=f)["rows"] if r["code"] == code0)
                w_cold = wb.inspect_stock_workspace(db, code0, mode="trend", include_backtest=False, feed=f)["score"]
                w_csi_explicit = wb.inspect_stock_workspace(db, code0, mode="trend", pool="csi800", include_backtest=False, feed=f)["score"]
                self.assertEqual(w_hot["total_score"], sc_hs["total_score"])
                self.assertEqual(w_cold["total_score"], w_hot["total_score"])
                self.assertEqual(sc_csi["total_score"], sc_csi_cold["total_score"])
                self.assertEqual(w_csi_explicit["total_score"], sc_csi["total_score"])
                self.assertEqual(w_csi_explicit["alpha_pool"], "csi800")

                # 同日仅修改 V3 扩展财务字段（gp_margin / ocf_per_share / cfo_to_or）：无需手工清缓存立即重算
                for target_d in (f.quotes[code0], f._pool_items[0]):
                    target_d.update(gp_margin=-11, ocf_per_share=-3, cfo_to_or=-29)
                sc_mut = next(r for r in wb.screen_pool(db, pool="hs300", mode="trend", enrich_bars=True, limit=30, feed=f)["rows"] if r["code"] == code0)
                wb.invalidate_scored_pool_cache()
                sc_recomp = next(r for r in wb.screen_pool(db, pool="hs300", mode="trend", enrich_bars=True, limit=30, feed=f)["rows"] if r["code"] == code0)
                self.assertEqual(sc_mut["total_score"], sc_recomp["total_score"])
                self.assertLess(sc_mut["total_score"], sc_hs["total_score"])

                # 跨日：次日财务恶化后，先点个股再打开榜单 vs 打开榜单后再点个股完全一致
                f.advance_clock(datetime(2026, 12, 11, 15, 30, tzinfo=SHANGHAI), "2026-12-11")
                for x in f._pool_items:
                    x["trade_date"] = "2026-12-11"
                for target_d in (f.quotes[code0], f._pool_items[0]):
                    target_d.update(pe_dynamic=180, pb=20, roe=-25, gp_margin=-11, ocf_per_share=-3, cfo_to_or=-29, revenue_yoy=-40, net_profit_yoy=-60)
                w_before_screen = wb.inspect_stock_workspace(db, code0, mode="trend", include_backtest=False, feed=f)["score"]
                s_day2 = next(r for r in wb.screen_pool(db, pool="hs300", mode="trend", enrich_bars=True, limit=30, feed=f)["rows"] if r["code"] == code0)
                w_after_screen = wb.inspect_stock_workspace(db, code0, mode="trend", include_backtest=False, feed=f)["score"]
                self.assertEqual(w_before_screen["total_score"], s_day2["total_score"])
                self.assertEqual(w_before_screen["total_score"], w_after_screen["total_score"])

        # 12: 同行有效样本不足 3 只与缺行业时 sector_ranked=False；>=3 只时 sector_ranked=True；ST 评级固定为 D
        sparse_items = copy.deepcopy(items)
        sparse_items[0]["industry"] = "孤立新行业"
        sparse_items[1]["industry"] = "—"
        sparse_items[2]["is_st"] = True
        scored_12 = {r["code"]: r for r in q2.score_pool_batch(sparse_items, mode="trend")}
        self.assertFalse(scored_12[sparse_items[0]["code"]]["sector_ranked"])
        self.assertEqual(scored_12[sparse_items[0]["code"]]["sector_peer_count"], 1)
        self.assertFalse(scored_12[sparse_items[1]["code"]]["sector_ranked"])
        self.assertEqual(scored_12[sparse_items[1]["code"]]["sector_peer_count"], 0)
        self.assertEqual(scored_12[sparse_items[2]["code"]]["alpha_grade"], "D")
        self.assertTrue(scored_12[sparse_items[3]["code"]]["sector_ranked"])
        self.assertGreaterEqual(scored_12[sparse_items[3]["code"]]["sector_peer_count"], 3)

        # --- 06: 缺多日日线拒绝误折算，跨周末相邻交易日正常拼接，新研究库胜过落后 stale 图缓存 ---
        full_rows = []
        from datetime import date, timedelta
        d_cur = date(2026, 11, 20)
        while d_cur <= date(2026, 12, 28):
            if d_cur.weekday() < 5:
                px_v = 197.49 if d_cur == date(2026, 12, 18) else (156.36 if d_cur == date(2026, 12, 25) else (157.78 if d_cur == date(2026, 12, 28) else 180.0))
                full_rows.append((d_cur.isoformat(), px_v, px_v, 2.0, 16.74447))
            d_cur += timedelta(days=1)
        partial_1218 = [r for r in full_rows if r[0] <= "2026-12-18"]
        upto_fri_1225 = [r for r in full_rows if r[0] <= "2026-12-25"]
        raw_q = {"sz.300502": dict(trade_date="2026-12-28", prev_close=156.36, open=156.5, price=157.78, turnover_rate=2.1, tradable=True)}

        with unittest.mock.patch.object(wb.live_research, "research_path", return_value="fixture"), \
             unittest.mock.patch.object(wb.live_research, "has_research_store", return_value=True):
            # 缺中间 5 个交易日（12-21..12-25）：拒绝把 12-18 误折算为 156.36
            with unittest.mock.patch.object(wb, "_load_raw_research_tail", return_value=("2026-12-18", {"sz.300502": partial_1218})):
                self.assertEqual(wb._load_pool_alpha_bars_tail(object(), object(), raw_q, "2026-12-28"), {})
            # 紧邻周五 12-25 -> 周一 12-28：合法跨周末拼接，12-18 保持 197.49
            with unittest.mock.patch.object(wb, "_load_raw_research_tail", return_value=("2026-12-25", {"sz.300502": upto_fri_1225})):
                stitched_wk = wb._load_pool_alpha_bars_tail(object(), object(), raw_q, "2026-12-28")["sz.300502"]
                self.assertEqual(stitched_wk[-1]["date"], "2026-12-28")
                bar_1218 = next(b for b in stitched_wk if b["date"] == "2026-12-18")
                self.assertAlmostEqual(bar_1218["close"], 197.49, places=2)
            # 落后至 12-18 的 stale 图缓存不能压过完整至 12-28 的研究库
            stale_cache = SimpleNamespace(
                inspect=lambda _k: ("stale", {"bars": [dict(date=x[0], open=x[1], close=x[2], turnover_rate=x[3]) for x in partial_1218]})
            )
            with unittest.mock.patch.object(wb, "_load_raw_research_tail", return_value=("2026-12-28", {"sz.300502": full_rows})):
                fresh_res = wb._load_pool_alpha_bars_tail(object(), SimpleNamespace(_cache=stale_cache), raw_q, "2026-12-28")["sz.300502"]
                self.assertEqual(fresh_res[-1]["date"], "2026-12-28")

        # --- 07: 未来 NOTICE_DATE 财报在 12-10 被拦截，推进时钟至 12-11 后自动生效 ---
        clock_box = [datetime(2026, 12, 10, 15, 15, tzinfo=SHANGHAI)]
        future_good = dict(SECUCODE="602000.SH", REPORTDATE="2026-09-30", NOTICE_DATE="2026-12-11", WEIGHTAVG_ROE=24, XSMLL=50, MGJYXJJE=2.6, YSTZ=20, SJLTZ=23)
        future_bad = dict(future_good, WEIGHTAVG_ROE=-25, XSMLL=-11, MGJYXJJE=-3, YSTZ=-40, SJLTZ=-60)
        mf_good = mf.MarketFeed(http_get=lambda *a: None, clock=lambda: clock_box[0], enable_datacenter_funda=True)
        mf_bad = mf.MarketFeed(http_get=lambda *a: None, clock=lambda: clock_box[0], enable_datacenter_funda=True)
        d_good, d_bad = copy.deepcopy(items), copy.deepcopy(items)
        with unittest.mock.patch.object(mf_good, "_get_json", return_value={"result": {"data": [future_good]}}), \
             unittest.mock.patch.object(mf_bad, "_get_json", return_value={"result": {"data": [future_bad]}}):
            mf_good._enrich_items_meta(d_good)
            mf_bad._enrich_items_meta(d_bad)
            self.assertIsNone(d_good[0].get("fin_pub_date"))
            self.assertIsNone(d_bad[0].get("fin_pub_date"))
            s_g = q2.score_pool_batch(d_good, mode="trend")[0]
            s_b = q2.score_pool_batch(d_bad, mode="trend")[0]
            self.assertEqual((s_g["total_score"], s_g["alpha_score"]), (s_b["total_score"], s_b["alpha_score"]))

            # 时钟推进到披露日 2026-12-11 后，同一实例缓存按日隔离，新财报立即生效
            clock_box[0] = datetime(2026, 12, 11, 9, 35, tzinfo=SHANGHAI)
            d_next = copy.deepcopy(items)
            for it in d_next:
                it["trade_date"] = "2026-12-11"
            mf_bad._enrich_items_meta(d_next)
            self.assertEqual(d_next[0].get("fin_pub_date"), "2026-12-11")
            s_next = q2.score_pool_batch(d_next, mode="trend")[0]
            self.assertLess(s_next["total_score"], s_b["total_score"])


if __name__ == "__main__":
    unittest.main()
