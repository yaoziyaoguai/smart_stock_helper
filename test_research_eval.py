from datetime import date, timedelta
import math
import statistics
import time
import unittest

import market_feed
import quant_auto
import research_eval


def _weekdays(start: str, count: int) -> list[str]:
    d = date.fromisoformat(start)
    out: list[str] = []
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_series(
    code: str,
    name: str,
    closes: list[float],
    *,
    is_etf: bool = False,
    industry: str | None = None,
    pe_val: float = 12.0,
    pb_val: float = 1.5,
    in_universe: list[bool] | None = None,
    opens: list[float] | None = None,
    prev_closes: list[float] | None = None,
    tradable: list[bool] | None = None,
    is_st: list[bool] | None = None,
) -> quant_auto._Series:
    n = len(closes)
    op = list(opens) if opens is not None else [closes[0]] + closes[:-1]
    pc = list(prev_closes) if prev_closes is not None else [closes[0]] + closes[:-1]
    hi = [max(o, c) * 1.015 for o, c in zip(op, closes)]
    lo = [min(o, c) * 0.985 for o, c in zip(op, closes)]
    tr = list(tradable) if tradable is not None else [True] * n
    st = list(is_st) if is_st is not None else [False] * n
    univ = list(in_universe) if in_universe is not None else [not is_etf] * n
    s = quant_auto._Series(
        code=code,
        name=name,
        is_etf=is_etf,
        open=op,
        high=hi,
        low=lo,
        close=list(closes),
        adj_close=list(closes),
        adj_open=list(op),
        adj_high=list(hi),
        adj_low=list(lo),
        prev_close=pc,
        volume=[1_000_000.0] * n,
        turnover=[1.2] * n,
        pe=[None if is_etf else pe_val] * n,
        pb=[None if is_etf else pb_val] * n,
        roe=[None if is_etf else round((pb_val / pe_val) * 100.0, 2)] * n,
        tradable=tr,
        is_st=st,
        in_universe=univ,
        open_evidence=["verified_bar"] * n,
        open_tradable=list(tr),
        amount=[1e8] * n,
        industry=[industry] * n if industry is not None else None,
    )
    quant_auto._build_series_prefixes(s)
    return s


def _make_synthetic_panel(n_days: int = 340, n_stocks: int = 12) -> quant_auto._MarketPanel:
    dates = _weekdays("2023-01-03", n_days)
    date_idx = {d: i for i, d in enumerate(dates)}

    # 构造温和震荡上行基准，让 RSRS 与均线都有足够波动。
    bench_closes: list[float] = []
    px = 4.0
    for i in range(n_days):
        ret = 0.0004 + 0.006 * math.sin(i / 13.0) + 0.003 * math.cos(i / 7.0)
        px = round(px * (1.0 + ret), 4)
        bench_closes.append(px)
    bench = _make_series(
        quant_auto.BENCHMARK_CODE,
        "沪深300ETF",
        bench_closes,
        is_etf=True,
        in_universe=[False] * n_days,
    )

    series: dict[str, quant_auto._Series] = {quant_auto.BENCHMARK_CODE: bench}
    industries = ("电子", "银行", "医药")
    for k in range(n_stocks):
        code = f"sh.60{k + 1:04d}"
        s_closes: list[float] = []
        p = 10.0 + k * 0.8
        drift = 0.0002 + (k - n_stocks / 2.0) * 0.00018
        phase = k * 0.7
        for i in range(n_days):
            cyc = 0.011 * math.sin(i / (9.0 + (k % 4) * 2.0) + phase)
            p = max(2.0, round(p * (1.0 + drift + cyc), 4))
            s_closes.append(p)
        series[code] = _make_series(
            code,
            f"样本股{k + 1}",
            s_closes,
            industry=industries[k % len(industries)],
            pe_val=9.0 + k * 1.4,
            pb_val=1.1 + (k % 5) * 0.35,
            in_universe=[True] * n_days,
        )

    rsrs_mod, ma20, ma60 = quant_auto._compute_benchmark_regime(bench, n_days)
    return quant_auto._MarketPanel(
        dates=dates,
        date_idx=date_idx,
        series=series,
        bench_code=quant_auto.BENCHMARK_CODE,
        data_source="research_sqlite",
        rsrs_mod=rsrs_mod,
        bench_ma20=ma20,
        bench_ma60=ma60,
        universe_mode="pit_weekly",
        universe_label="合成 PIT 测试面板",
        revision="synthetic-eval-v1",
        member_counts=[n_stocks] * n_days,
        expected_members=n_stocks,
    )


def _clone_panel_mutate_after(panel: quant_auto._MarketPanel, cutoff_idx: int) -> quant_auto._MarketPanel:
    """深拷贝 panel 并将 cutoff_idx 之后的所有价格极端篡改，用于严格验证零前视泄露。"""
    new_series: dict[str, quant_auto._Series] = {}
    for code, s in panel.series.items():
        closes = list(s.close)
        opens = list(s.open)
        highs = list(s.high)
        lows = list(s.low)
        prevs = list(s.prev_close)
        for i in range(cutoff_idx + 1, len(closes)):
            closes[i] = round(closes[i] * 50.0, 4)
            opens[i] = round(opens[i] * 50.0, 4)
            highs[i] = round(highs[i] * 50.0, 4)
            lows[i] = round(lows[i] * 50.0, 4)
            prevs[i] = round(prevs[i] * 50.0, 4)
        ns = quant_auto._Series(
            code=s.code,
            name=s.name,
            is_etf=s.is_etf,
            open=opens,
            high=highs,
            low=lows,
            close=closes,
            adj_close=list(closes),
            adj_open=list(opens),
            adj_high=list(highs),
            adj_low=list(lows),
            prev_close=prevs,
            volume=list(s.volume),
            turnover=list(s.turnover),
            pe=list(s.pe),
            pb=list(s.pb),
            roe=list(s.roe),
            tradable=list(s.tradable),
            is_st=list(s.is_st),
            in_universe=list(s.in_universe),
            open_evidence=list(s.open_evidence) if s.open_evidence is not None else None,
            open_tradable=list(s.open_tradable) if s.open_tradable is not None else None,
            amount=list(s.amount) if s.amount is not None else None,
            industry=list(s.industry) if s.industry is not None else None,
        )
        quant_auto._build_series_prefixes(ns)
        new_series[code] = ns
    bench = new_series[panel.bench_code]
    rsrs_mod, ma20, ma60 = quant_auto._compute_benchmark_regime(bench, len(panel.dates))
    return quant_auto._MarketPanel(
        dates=list(panel.dates),
        date_idx=dict(panel.date_idx),
        series=new_series,
        bench_code=panel.bench_code,
        data_source=panel.data_source,
        rsrs_mod=rsrs_mod,
        bench_ma20=ma20,
        bench_ma60=ma60,
        universe_mode=panel.universe_mode,
        universe_label=panel.universe_label,
        revision=panel.revision + "-mutated",
        member_counts=list(panel.member_counts) if panel.member_counts is not None else None,
        expected_members=panel.expected_members,
    )


class ResearchEvalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.panel = _make_synthetic_panel(n_days=340, n_stocks=12)

    def test_walk_forward_eval_purged_embargo_zero_lookahead_and_stitched_metrics(self):
        t0 = time.monotonic()
        res = research_eval.walk_forward_eval(
            None,
            "low_vol_value",
            pool="hs300",
            initial_cash=500_000.0,
            embargo_days=20,
            fold_days=60,
            min_train_days=80,
            slippage_bps=5.0,
            panel=self.panel,
        )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 5.0)
        folds = res["folds"]
        self.assertGreaterEqual(len(folds), 3)
        self.assertEqual(res["fold_count"], len(folds))

        # 1) 验证锚定扩展训练窗、严格 Purged Embargo 隔离带与样本外零重叠无缝拼接
        anchor_start = folds[0]["train_start"]
        for i, fold in enumerate(folds):
            self.assertEqual(fold["train_start"], anchor_start)
            tr_end_i = self.panel.date_idx[fold["train_end"]]
            te_start_i = self.panel.date_idx[fold["test_start"]]
            te_end_i = self.panel.date_idx[fold["test_end"]]
            self.assertEqual(te_start_i - tr_end_i - 1, 20)
            self.assertEqual(fold["embargo_start"], self.panel.dates[tr_end_i + 1])
            self.assertEqual(fold["embargo_end"], self.panel.dates[te_start_i - 1])
            self.assertGreater(fold["test_start"], fold["embargo_end"])
            self.assertGreater(fold["embargo_start"], fold["train_end"])
            if i > 0:
                prev_end_i = self.panel.date_idx[folds[i - 1]["test_end"]]
                self.assertEqual(te_start_i, prev_end_i + 1)
                self.assertGreater(fold["train_days"], folds[i - 1]["train_days"])
            self.assertGreaterEqual(te_end_i - te_start_i + 1, 15)

        # 2) 验证聚合指标与逐折结果精确一致
        rets = [f["total_return_pct"] for f in folds]
        mdds = [f["max_drawdown_pct"] for f in folds]
        self.assertEqual(res["median_fold_return_pct"], round(statistics.median(rets), 2))
        self.assertEqual(res["worst_fold_mdd_pct"], round(max(mdds), 2))
        self.assertEqual(
            res["positive_fold_ratio"],
            round(sum(1 for r in rets if r > 0.0) / len(rets), 4),
        )
        # 几何拼接收益应与逐折复利一致（允许两位小数回测汇总舍入误差 <= 0.05pp）
        approx_stitched = 1.0
        for r in rets:
            approx_stitched *= 1.0 + r / 100.0
        self.assertAlmostEqual(res["stitched_return_pct"], (approx_stitched - 1.0) * 100.0, delta=0.05)

        # 3) 零前视泄露验证：篡改第 1 折 test_end 之后的全部未来价格，第 1 折结果必须逐字段完全一致
        cutoff_idx = self.panel.date_idx[folds[0]["test_end"]]
        mutated_panel = _clone_panel_mutate_after(self.panel, cutoff_idx)
        res_mut = research_eval.walk_forward_eval(
            None,
            "low_vol_value",
            pool="hs300",
            initial_cash=500_000.0,
            embargo_days=20,
            fold_days=60,
            min_train_days=80,
            slippage_bps=5.0,
            panel=mutated_panel,
        )
        self.assertEqual(res_mut["folds"][0], folds[0])

        # 4) 参数校验
        with self.assertRaises(ValueError):
            research_eval.walk_forward_eval(None, "low_vol_value", embargo_days=-1, panel=self.panel)
        with self.assertRaises(ValueError):
            research_eval.walk_forward_eval(None, "low_vol_value", fold_days=10, panel=self.panel)
        with self.assertRaises(ValueError):
            research_eval.walk_forward_eval(
                None, "low_vol_value", min_train_days=300, embargo_days=20, fold_days=60, panel=self.panel
            )

    def test_phase_dispersion_eval_five_offsets_and_spread_stats(self):
        res = research_eval.phase_dispersion_eval(
            None,
            "low_vol_value",
            pool="hs300",
            initial_cash=500_000.0,
            offsets=(0, 3, 6, 9, 12),
            slippage_bps=5.0,
            include_stress=True,
            panel=self.panel,
        )
        runs = res["runs"]
        self.assertEqual(len(runs), 5)
        self.assertEqual([r["offset"] for r in runs], [0, 3, 6, 9, 12])

        base_idx = self.panel.date_idx[runs[0]["start_date"]]
        for r in runs:
            self.assertEqual(self.panel.date_idx[r["start_date"]], base_idx + r["offset"])
            self.assertEqual(r["end_date"], self.panel.dates[-1])
            self.assertIn("slippage_stress", r)
            self.assertEqual(r["slippage_stress"]["slippage_bps"], 15.0)

        rets = [r["total_return_pct"] for r in runs]
        mdds = [r["max_drawdown_pct"] for r in runs]
        sharpes = [r["sharpe_ratio"] for r in runs]
        self.assertEqual(res["return_min_pct"], round(min(rets), 2))
        self.assertEqual(res["return_median_pct"], round(statistics.median(rets), 2))
        self.assertEqual(res["return_max_pct"], round(max(rets), 2))
        self.assertEqual(res["return_spread_pp"], round(res["return_max_pct"] - res["return_min_pct"], 2))
        self.assertEqual(res["mdd_min_pct"], round(min(mdds), 2))
        self.assertEqual(res["mdd_max_pct"], round(max(mdds), 2))
        self.assertEqual(res["mdd_spread_pp"], round(res["mdd_max_pct"] - res["mdd_min_pct"], 2))
        self.assertEqual(res["sharpe_median"], round(statistics.median(sharpes), 2))

        with self.assertRaises(ValueError):
            research_eval.phase_dispersion_eval(None, "low_vol_value", offsets=(), panel=self.panel)

    def test_factor_ic_decay_eval_spearman_buyability_filters_and_zero_lookahead(self):
        # 构造 10 只股票：8 只正常股按排名 k 严格单调上涨；第 9 只 T+1 停牌；第 10 只 T+1 一字涨停（不可买）。
        n_days = 90
        dates = _weekdays("2024-01-02", n_days)
        date_idx = {d: i for i, d in enumerate(dates)}
        series: dict[str, quant_auto._Series] = {}

        normal_codes = [f"sh.60{k:04d}" for k in range(1, 9)]
        for rank_idx, code in enumerate(normal_codes):
            daily_g = 1.0005 + rank_idx * 0.0012
            closes = [round(10.0 * (daily_g ** i), 4) for i in range(n_days)]
            opens = [closes[0]] + closes[:-1]
            series[code] = _make_series(code, code, closes, opens=opens, industry="电子")

        # 停牌股与涨停股赋予极端反向因子值，若未被过滤将显著拉低 IC。
        halted_code = "sh.609001"
        limit_up_code = "sh.609002"
        halted_closes = [round(20.0 * (0.99 ** i), 4) for i in range(n_days)]
        series[halted_code] = _make_series(
            halted_code,
            "停牌测试股",
            halted_closes,
            tradable=[False] * n_days,
            industry="电子",
        )

        # 涨停股：每日开盘价精确等于前收 * 1.10（主板涨停），但收盘暴跌，若未过滤会污染 IC。
        lu_closes = [10.0] * n_days
        lu_prevs = [10.0] * n_days
        lu_opens = [market_feed.calc_price_limits(limit_up_code, 10.0, is_st=False, day=d)[1] for d in dates]
        series[limit_up_code] = _make_series(
            limit_up_code,
            "涨停测试股",
            lu_closes,
            opens=lu_opens,
            prev_closes=lu_prevs,
            industry="电子",
        )

        panel = quant_auto._MarketPanel(
            dates=dates,
            date_idx=date_idx,
            series=series,
            bench_code=normal_codes[0],
            data_source="research_sqlite",
            rsrs_mod=[None] * n_days,
            bench_ma20=[None] * n_days,
            bench_ma60=[None] * n_days,
        )

        def oracle_factor(_p, _t):
            scores = {code: float(idx + 1) for idx, code in enumerate(normal_codes)}
            # 停牌与涨停股给最高分但远期收益极差，验证 T+1 过滤逻辑有效拦截。
            scores[halted_code] = 999.0
            scores[limit_up_code] = 1000.0
            return scores

        out = research_eval.factor_ic_decay_eval(
            panel,
            oracle_factor,
            horizons=(5, 20),
            step=5,
            cost_bps=15.0,
        )
        h5 = out["horizons"][5]
        h20 = out["horizons"][20]
        self.assertGreater(h5["periods"], 10)
        self.assertAlmostEqual(h5["mean_ic"], 1.0, places=6)
        self.assertAlmostEqual(h5["hit_rate"], 1.0, places=6)
        self.assertTrue(all(pt["n_stocks"] == 8 for pt in h5["series"]))
        # step=5, h=20 时存在 4 倍重叠，non_overlap_periods 必须严格小于 periods，且同时输出 non_overlap_mean_ic
        self.assertLess(h20["non_overlap_periods"], h20["periods"])
        self.assertGreaterEqual(h20["non_overlap_periods"], 3)
        self.assertAlmostEqual(h20["non_overlap_mean_ic"], 1.0, places=6)
        self.assertAlmostEqual(h20["non_overlap_hit_rate"], 1.0, places=6)

        # 验证重叠抽样 (step=10) 与非重叠抽样 (step=20) 在时变因子下分别如实计量 mean_ic 与 non_overlap_mean_ic
        def alternating_factor(_p, t_idx):
            sign = 1.0 if ((t_idx // 10) % 2 == 0) else -1.0
            return {code: sign * float(idx + 1) for idx, code in enumerate(normal_codes)}

        alt_ov = research_eval.factor_ic_decay_eval(panel, alternating_factor, horizons=(20,), step=10)["horizons"][20]
        self.assertAlmostEqual(alt_ov["non_overlap_mean_ic"], 1.0, places=5)
        self.assertLess(alt_ov["mean_ic"], 0.25)

        # 验证 end_date 截断严格无前视：篡改 end_date 之后全部价格不影响区间内 IC
        cut_idx = 50
        cut_date = dates[cut_idx]
        res_before = research_eval.factor_ic_decay_eval(
            panel, oracle_factor, horizons=(5,), step=5, end_date=cut_date
        )
        mutated = _clone_panel_mutate_after(panel, cut_idx)
        res_after = research_eval.factor_ic_decay_eval(
            mutated, oracle_factor, horizons=(5,), step=5, end_date=cut_date
        )
        self.assertEqual(res_before["horizons"][5], res_after["horizons"][5])

    def test_factor_ic_sector_neutral_removes_sector_beta_and_recovers_intra_sector_alpha(self):
        n_days = 40
        dates = _weekdays("2024-03-01", n_days)
        date_idx = {d: i for i, d in enumerate(dates)}
        series: dict[str, quant_auto._Series] = {}

        # 板块 A 整体暴涨 (+1.5%/日)，板块 B 整体微跌 (-0.5%/日)；但各板块内部按 k=0..3 单调递增。
        intra_scores: dict[str, float] = {}
        pure_sector_scores: dict[str, float] = {}
        for sec_idx, (sec_name, sec_drift) in enumerate((("科技", 0.015), ("公用", -0.005))):
            for k in range(4):
                code = f"sh.60{sec_idx + 1}{k:03d}"
                g = 1.0 + sec_drift + k * 0.001
                closes = [round(10.0 * (g ** i), 4) for i in range(n_days)]
                opens = [closes[0]] + closes[:-1]
                series[code] = _make_series(code, code, closes, opens=opens, industry=sec_name)
                # 反向板块偏置的因子：公用板块基础分更高，但行业内部顺序与真实收益严格正相关
                intra_scores[code] = float(k) + (100.0 if sec_name == "公用" else 0.0)
                pure_sector_scores[code] = 10.0 if sec_name == "科技" else 1.0

        panel = quant_auto._MarketPanel(
            dates=dates,
            date_idx=date_idx,
            series=series,
            bench_code="sh.601000",
            data_source="research_sqlite",
            rsrs_mod=[None] * n_days,
            bench_ma20=[None] * n_days,
            bench_ma60=[None] * n_days,
        )

        # 未中性化时，反向板块偏置使全局 IC 为负；开启 sector_neutral 后恢复强正行业内选股 IC（含跨行业并列秩理论值 sqrt(40/42)≈0.9759）
        raw_res = research_eval.factor_ic_decay_eval(
            panel, lambda _p, _t: intra_scores, horizons=(5,), step=5, sector_neutral=False
        )
        neu_res = research_eval.factor_ic_decay_eval(
            panel, lambda _p, _t: intra_scores, horizons=(5,), step=5, sector_neutral=True
        )
        self.assertLess(raw_res["horizons"][5]["mean_ic"], 0.0)
        self.assertAlmostEqual(neu_res["horizons"][5]["mean_ic"], math.sqrt(40.0 / 42.0), places=4)

        # 纯行业哑变量因子：未中性化时有虚高正 IC，行业中性化后行业内方差归零 -> periods == 0
        raw_sec = research_eval.factor_ic_decay_eval(
            panel, lambda _p, _t: pure_sector_scores, horizons=(5,), step=5, sector_neutral=False
        )
        neu_sec = research_eval.factor_ic_decay_eval(
            panel, lambda _p, _t: pure_sector_scores, horizons=(5,), step=5, sector_neutral=True
        )
        self.assertGreater(raw_sec["horizons"][5]["mean_ic"], 0.8)
        self.assertEqual(neu_sec["horizons"][5]["periods"], 0)

    def test_spearman_ties_and_newey_west_tstat_accuracy(self):
        # 1) 含并列排名的 Spearman 精确手算校验
        xs = [1.0, 2.0, 2.0, 4.0, 5.0]
        ys = [10.0, 20.0, 30.0, 40.0, 50.0]
        # rx = [1, 2.5, 2.5, 4, 5], ry = [1, 2, 3, 4, 5] -> sxx=9.5, syy=10, sxy=9.5 -> r = sqrt(9.5/10)
        self.assertAlmostEqual(research_eval._spearman_corr(xs, ys), math.sqrt(0.95), places=10)

        # 2) L=0 时 Newey-West t 精确等于经典样本 t 统计量（n=5 时 auto_lags=floor(4*0.05^(2/9))=2, 故用 n=2 验证零自相关退化，并直接手算 Bartlett 核）
        vals = [0.08, 0.02, 0.10, 0.04, 0.06]
        # 手算 L=2 的 Bartlett HAC t 统计量
        n = len(vals)
        mu = sum(vals) / n
        e = [v - mu for v in vals]
        g0 = sum(x * x for x in e) / n
        g1 = sum(e[i] * e[i - 1] for i in range(1, n)) / n
        g2 = sum(e[i] * e[i - 2] for i in range(2, n)) / n
        lrv = (g0 + 2.0 * (1.0 - 1.0 / 3.0) * g1 + 2.0 * (1.0 - 2.0 / 3.0) * g2) * (n / (n - 1.0))
        expected_t = mu / math.sqrt(lrv / n)
        self.assertAlmostEqual(research_eval._newey_west_tstat(vals, min_lags=0), expected_t, places=10)

        # 3) 正自相关（重叠窗口）序列的 Newey-West t 统计量必须严格小于天真独立假设 t 统计量
        # 构造强正自相关平滑序列
        base = [0.05 + 0.06 * math.sin(i / 4.0) for i in range(40)]
        naive_mean = sum(base) / len(base)
        naive_std = math.sqrt(sum((x - naive_mean) ** 2 for x in base) / (len(base) - 1))
        naive_t = naive_mean / (naive_std / math.sqrt(len(base)))
        nw_t = research_eval._newey_west_tstat(base, min_lags=4)
        self.assertIsNotNone(nw_t)
        self.assertGreater(nw_t, 0.0)
        self.assertLess(nw_t, naive_t)


if __name__ == "__main__":
    unittest.main()
