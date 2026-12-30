"""零未来函数研究评估模块：Purged Walk-Forward、多相位起始偏移离散度与截面因子 IC 衰减检验。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
import math
import statistics

import market_feed
import quant_auto

MIN_BACKTEST_DAYS = 15


def _resolve_eval_panel(
    db,
    strategy_id: str,
    pool: str,
    panel: quant_auto._MarketPanel | None,
) -> tuple[quant_auto._MarketPanel, str]:
    if strategy_id not in quant_auto.STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略标识：{strategy_id}")
    spec = quant_auto.STRATEGY_BY_ID[strategy_id]
    eff_pool = "etf_core" if spec["asset_class"] == "etf" else (pool or spec["default_pool"])
    if eff_pool not in quant_auto.POOL_LABELS:
        raise ValueError(f"不支持的标的池：{eff_pool}")
    if panel is not None:
        return panel, eff_pool
    if db is None:
        raise ValueError("未传入研究库连接且未提供 panel")
    load_pool = "hs300" if eff_pool == "etf_core" else eff_pool
    loaded = quant_auto._load_research_panel(db, pool=load_pool)
    if loaded is None:
        raise ValueError(f"无法加载 {eff_pool} 历史研究面板")
    return loaded, eff_pool


def _panel_backtest_bounds(
    panel: quant_auto._MarketPanel,
    strategy_id: str,
    eff_pool: str,
) -> tuple[int, int]:
    spec = quant_auto.STRATEGY_BY_ID[strategy_id]
    is_etf_strat = spec["asset_class"] == "etf" or eff_pool == "etf_core"
    research = panel.data_source in ("research_sqlite", "research_pg")
    if is_etf_strat and research:
        span = quant_auto._research_etf_range(panel)
        if span is None:
            raise ValueError("核心 ETF 共同有效交易日不足")
        return span
    require_members = panel.universe_mode == "pit_weekly" and panel.member_counts is not None
    start_t = quant_auto._backtest_start_index(panel, len(panel.dates), require_members=require_members)
    return start_t, len(panel.dates)


def _validate_int(name: str, value: object, *, min_val: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_val:
        raise ValueError(f"{name} 须为不小于 {min_val} 的整数")
    return value


def walk_forward_eval(
    db,
    strategy_id: str,
    *,
    pool: str = "hs300",
    initial_cash: float = 500_000.0,
    params: dict | None = None,
    embargo_days: int = 20,
    fold_days: int = 120,
    min_train_days: int = 120,
    slippage_bps: float = 5.0,
    panel: quant_auto._MarketPanel | None = None,
) -> dict:
    """锚定扩展窗口 + Purged Embargo 隔离期的样本外 Walk-Forward 评估。"""
    embargo_days = _validate_int("embargo_days", embargo_days, min_val=0)
    fold_days = _validate_int("fold_days", fold_days, min_val=MIN_BACKTEST_DAYS)
    min_train_days = _validate_int("min_train_days", min_train_days, min_val=1)
    resolved_panel, eff_pool = _resolve_eval_panel(db, strategy_id, pool, panel)
    base_start_t, total_end_t = _panel_backtest_bounds(resolved_panel, strategy_id, eff_pool)

    # 锚定起点为 base_start_t；每折在训练截止日与样本外起点间严格留出 embargo_days 个交易日隔离带。
    train_start_idx = base_start_t
    train_end_idx = train_start_idx + min_train_days - 1
    test_start_idx = train_end_idx + embargo_days + 1

    folds: list[dict] = []
    stitched_mult = 1.0
    fold_idx = 0
    while test_start_idx + MIN_BACKTEST_DAYS <= total_end_t:
        test_end_idx = min(test_start_idx + fold_days - 1, total_end_t - 1)
        bt = quant_auto.run_portfolio_backtest(
            db,
            strategy_id,
            pool=eff_pool,
            params=params,
            initial_cash=initial_cash,
            start_date=resolved_panel.dates[test_start_idx],
            end_date=resolved_panel.dates[test_end_idx],
            slippage_bps=slippage_bps,
            _panel=resolved_panel,
        )
        fold_idx += 1
        stitched_mult *= float(bt["final_equity"]) / float(bt["initial_cash"])
        folds.append({
            "fold_index": fold_idx,
            "train_start": resolved_panel.dates[train_start_idx],
            "train_end": resolved_panel.dates[train_end_idx],
            "train_days": train_end_idx - train_start_idx + 1,
            "embargo_days": embargo_days,
            "embargo_start": resolved_panel.dates[train_end_idx + 1] if embargo_days > 0 else None,
            "embargo_end": resolved_panel.dates[test_start_idx - 1] if embargo_days > 0 else None,
            "test_start": bt["period_start"],
            "test_end": bt["period_end"],
            "test_days": bt["trading_days"],
            "total_return_pct": bt["total_return_pct"],
            "annual_return_pct": bt["annual_return_pct"],
            "benchmark_return_pct": bt["benchmark_return_pct"],
            "excess_return_pct": bt["excess_return_pct"],
            "max_drawdown_pct": bt["max_drawdown_pct"],
            "sharpe_ratio": bt["sharpe_ratio"],
            "trade_count": bt["trade_count"],
            "incomplete_open_evidence": bt["incomplete_open_evidence"],
        })
        next_test_start = test_end_idx + 1
        train_end_idx = next_test_start - embargo_days - 1
        test_start_idx = next_test_start

    if not folds:
        raise ValueError("历史有效交易日不足以构建带隔离期的 Walk-Forward 样本外折")

    fold_returns = [float(f["total_return_pct"]) for f in folds]
    fold_mdds = [float(f["max_drawdown_pct"]) for f in folds]
    return {
        "strategy_id": strategy_id,
        "pool": eff_pool,
        "slippage_bps": float(slippage_bps),
        "embargo_days": embargo_days,
        "fold_days": fold_days,
        "min_train_days": min_train_days,
        "fold_count": len(folds),
        "folds": folds,
        "stitched_return_pct": round((stitched_mult - 1.0) * 100.0, 2),
        "positive_fold_ratio": round(sum(1 for r in fold_returns if r > 0.0) / len(fold_returns), 4),
        "median_fold_return_pct": round(statistics.median(fold_returns), 2),
        "worst_fold_mdd_pct": round(max(fold_mdds), 2),
    }


def phase_dispersion_eval(
    db,
    strategy_id: str,
    *,
    pool: str = "hs300",
    initial_cash: float = 500_000.0,
    params: dict | None = None,
    offsets: Sequence[int] = (0, 3, 6, 9, 12),
    slippage_bps: float = 5.0,
    include_stress: bool = False,
    panel: quant_auto._MarketPanel | None = None,
) -> dict:
    """在同一缓存面板上平移起始交易日锚点，量化调仓相位运气离散度。"""
    clean_offsets = [_validate_int("offset", o, min_val=0) for o in offsets]
    if not clean_offsets:
        raise ValueError("offsets 不能为空")
    resolved_panel, eff_pool = _resolve_eval_panel(db, strategy_id, pool, panel)
    base_start_t, total_end_t = _panel_backtest_bounds(resolved_panel, strategy_id, eff_pool)
    end_date = resolved_panel.dates[total_end_t - 1]

    runs: list[dict] = []
    for offset in clean_offsets:
        run_start_idx = base_start_t + offset
        if total_end_t - run_start_idx < MIN_BACKTEST_DAYS:
            raise ValueError(f"起始偏移 {offset} 后剩余交易日不足 {MIN_BACKTEST_DAYS} 天")
        bt = quant_auto.run_portfolio_backtest(
            db,
            strategy_id,
            pool=eff_pool,
            params=params,
            initial_cash=initial_cash,
            start_date=resolved_panel.dates[run_start_idx],
            end_date=end_date,
            slippage_bps=slippage_bps,
            include_stress=include_stress,
            _panel=resolved_panel,
        )
        entry = {
            "offset": offset,
            "start_date": bt["period_start"],
            "end_date": bt["period_end"],
            "trading_days": bt["trading_days"],
            "total_return_pct": bt["total_return_pct"],
            "annual_return_pct": bt["annual_return_pct"],
            "benchmark_return_pct": bt["benchmark_return_pct"],
            "excess_return_pct": bt["excess_return_pct"],
            "max_drawdown_pct": bt["max_drawdown_pct"],
            "sharpe_ratio": bt["sharpe_ratio"],
            "trade_count": bt["trade_count"],
            "incomplete_open_evidence": bt["incomplete_open_evidence"],
        }
        if include_stress and "slippage_stress" in bt:
            entry["slippage_stress"] = bt["slippage_stress"]
        runs.append(entry)

    rets = [float(r["total_return_pct"]) for r in runs]
    mdds = [float(r["max_drawdown_pct"]) for r in runs]
    sharpes = [float(r["sharpe_ratio"]) for r in runs]
    ret_min = round(min(rets), 2)
    ret_max = round(max(rets), 2)
    mdd_min = round(min(mdds), 2)
    mdd_max = round(max(mdds), 2)
    return {
        "strategy_id": strategy_id,
        "pool": eff_pool,
        "slippage_bps": float(slippage_bps),
        "offsets": clean_offsets,
        "runs": runs,
        "return_min_pct": ret_min,
        "return_median_pct": round(statistics.median(rets), 2),
        "return_max_pct": ret_max,
        "return_spread_pp": round(ret_max - ret_min, 2),
        "mdd_min_pct": mdd_min,
        "mdd_max_pct": mdd_max,
        "mdd_spread_pp": round(mdd_max - mdd_min, 2),
        "sharpe_median": round(statistics.median(sharpes), 2),
    }


def _average_ranks(values: Sequence[float]) -> list[float]:
    n = len(values)
    order = sorted(range(n), key=values.__getitem__)
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        v = values[order[i]]
        while j < n and values[order[j]] == v:
            j += 1
        avg_r = 0.5 * (i + j - 1) + 1.0
        for k in range(i, j):
            ranks[order[k]] = avg_r
        i = j
    return ranks


def _spearman_corr(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 3 or n != len(ys):
        return None
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    mx = math.fsum(rx) / n
    my = math.fsum(ry) / n
    sxx = 0.0
    syy = 0.0
    sxy = 0.0
    for i in range(n):
        dx = rx[i] - mx
        dy = ry[i] - my
        sxx += dx * dx
        syy += dy * dy
        sxy += dx * dy
    if sxx <= 1e-18 or syy <= 1e-18:
        return None
    corr = sxy / math.sqrt(sxx * syy)
    return max(-1.0, min(1.0, corr))


def _newey_west_tstat(values: Sequence[float], *, min_lags: int = 0) -> float | None:
    """Bartlett 核 Newey-West HAC 均值 t 统计量（L=0 时精确退化为经典样本 t 统计量）。"""
    n = len(values)
    if n < 2:
        return None
    mean_v = math.fsum(values) / n
    resid = [v - mean_v for v in values]
    gamma0 = math.fsum(e * e for e in resid) / n
    auto_lags = int(math.floor(4.0 * ((n / 100.0) ** (2.0 / 9.0))))
    max_lag = min(n - 1, max(0, min_lags, auto_lags))
    long_run_var = gamma0
    for lag in range(1, max_lag + 1):
        weight = 1.0 - lag / (max_lag + 1.0)
        cov = math.fsum(resid[i] * resid[i - lag] for i in range(lag, n)) / n
        long_run_var += 2.0 * weight * cov
    # 小样本自由度校正 n/(n-1) 保证零自相关时与标准 t 检验严格对齐。
    long_run_var *= n / (n - 1.0)
    if long_run_var <= 1e-18 or not math.isfinite(long_run_var):
        return None
    se = math.sqrt(long_run_var / n)
    if se <= 1e-18:
        return None
    return mean_v / se


def _sample_icir(values: Sequence[float]) -> float | None:
    n = len(values)
    if n < 2:
        return None
    mean_v = math.fsum(values) / n
    var = math.fsum((v - mean_v) ** 2 for v in values) / (n - 1)
    if var <= 1e-18:
        return None
    return mean_v / math.sqrt(var)


def _sector_demean_pairs(
    triples: Sequence[tuple[float, float, str | None]],
) -> tuple[list[float], list[float]]:
    """按当日行业截面分别对因子值与远期收益做行业内去均值（剔除行业缺失或单股孤岛）。"""
    groups: dict[str, list[tuple[float, float]]] = {}
    for x, y, ind in triples:
        if not ind:
            continue
        groups.setdefault(ind, []).append((x, y))
    xs: list[float] = []
    ys: list[float] = []
    for items in groups.values():
        m = len(items)
        if m < 2:
            continue
        mx = math.fsum(p[0] for p in items) / m
        my = math.fsum(p[1] for p in items) / m
        for x, y in items:
            xs.append(x - mx)
            ys.append(y - my)
    return xs, ys


def _is_entry_buyable(s: quant_auto._Series, entry_t: int, entry_day: str) -> float | None:
    """核验 T+1 开盘可交易且未触及涨停，返回可用于撮合的后复权开盘价。"""
    open_tradable = s.open_tradable[entry_t] if s.open_tradable is not None else s.tradable[entry_t]
    if open_tradable is not True:
        return None
    raw_open = s.open[entry_t]
    adj_open = s.adj_open[entry_t]
    if (
        raw_open is None
        or adj_open is None
        or isinstance(raw_open, bool)
        or isinstance(adj_open, bool)
        or not math.isfinite(raw_open)
        or not math.isfinite(adj_open)
        or raw_open <= 0.0
        or adj_open <= 0.0
    ):
        return None
    prev_c = s.prev_close[entry_t]
    if prev_c is None and entry_t > 0:
        prev_c = s.close[entry_t - 1]
    if prev_c is not None and not isinstance(prev_c, bool) and math.isfinite(prev_c) and prev_c > 0.0:
        _lim_dn, lim_up = market_feed.calc_price_limits(
            s.code,
            float(prev_c),
            is_st=bool(s.is_st[entry_t]),
            day=entry_day,
        )
        if lim_up is not None and raw_open >= lim_up - 1e-9:
            return None
    return float(adj_open)


def factor_ic_decay_eval(
    panel: quant_auto._MarketPanel,
    factor_fn: Callable[[quant_auto._MarketPanel, int], dict[str, float]],
    *,
    horizons: Sequence[int] = (5, 20),
    step: int = 10,
    sector_neutral: bool = False,
    cost_bps: float = 15.0,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """严格因果截面因子 IC 衰减检验：T 日信号 -> T+1 开盘（剔除停牌与一字涨停）-> T+h 收盘扣成本。"""
    clean_horizons = sorted({_validate_int("horizon", h, min_val=1) for h in horizons})
    if not clean_horizons:
        raise ValueError("horizons 不能为空")
    step = _validate_int("step", step, min_val=1)
    if isinstance(cost_bps, bool) or not isinstance(cost_bps, (int, float)) or not math.isfinite(float(cost_bps)) or float(cost_bps) < 0.0:
        raise ValueError("cost_bps 须为非负有限数值")

    n_dates = len(panel.dates)
    lo_idx = bisect_left(panel.dates, start_date) if start_date else 0
    hi_idx = bisect_right(panel.dates, end_date) if end_date else n_dates
    cost_frac = float(cost_bps) / 10_000.0
    series_by_h: dict[int, list[tuple[int, str, float, int]]] = {h: [] for h in clean_horizons}

    for t in range(lo_idx, hi_idx, step):
        entry_t = t + 1
        if entry_t >= hi_idx:
            break
        raw_scores = factor_fn(panel, t)
        if not raw_scores:
            continue
        entry_day = panel.dates[entry_t]
        buyable: list[tuple[quant_auto._Series, float, float, str | None]] = []
        for code, val in raw_scores.items():
            if val is None or isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                continue
            s = panel.series.get(code)
            if s is None:
                continue
            adj_open = _is_entry_buyable(s, entry_t, entry_day)
            if adj_open is None:
                continue
            ind = s.industry[t] if s.industry is not None else None
            buyable.append((s, float(val), adj_open, ind))
        if len(buyable) < 3:
            continue

        day_str = panel.dates[t]
        for h in clean_horizons:
            exit_t = t + h
            if exit_t >= hi_idx:
                continue
            triples: list[tuple[float, float, str | None]] = []
            for s, score, adj_open, ind in buyable:
                adj_exit = s.adj_close[exit_t]
                if adj_exit is None or isinstance(adj_exit, bool) or not math.isfinite(adj_exit) or adj_exit <= 0.0:
                    continue
                fwd_ret = (float(adj_exit) / adj_open - 1.0) - cost_frac
                triples.append((score, fwd_ret, ind))
            if sector_neutral:
                xs, ys = _sector_demean_pairs(triples)
            else:
                xs = [item[0] for item in triples]
                ys = [item[1] for item in triples]
            ic = _spearman_corr(xs, ys)
            if ic is not None:
                series_by_h[h].append((t, day_str, ic, len(xs)))

    horizons_out: dict[int, dict] = {}
    for h in clean_horizons:
        records = series_by_h[h]
        ics = [r[2] for r in records]
        non_overlap_ics: list[float] = []
        last_t = -10**9
        for rec_t, _day, rec_ic, _cnt in records:
            if rec_t >= last_t + h:
                non_overlap_ics.append(rec_ic)
                last_t = rec_t
        overlap_lags = max(0, math.ceil(h / step) - 1)
        mean_ic = (math.fsum(ics) / len(ics)) if ics else None
        non_overlap_mean_ic = (math.fsum(non_overlap_ics) / len(non_overlap_ics)) if non_overlap_ics else None
        icir = _sample_icir(ics)
        non_overlap_icir = _sample_icir(non_overlap_ics)
        nw_t = _newey_west_tstat(ics, min_lags=overlap_lags)
        hit_rate = (sum(1 for x in ics if x > 0.0) / len(ics)) if ics else None
        non_overlap_hit_rate = (
            (sum(1 for x in non_overlap_ics if x > 0.0) / len(non_overlap_ics))
            if non_overlap_ics
            else None
        )
        horizons_out[h] = {
            "horizon": h,
            "mean_ic": round(mean_ic, 6) if mean_ic is not None else None,
            "non_overlap_mean_ic": round(non_overlap_mean_ic, 6) if non_overlap_mean_ic is not None else None,
            "icir": round(icir, 4) if icir is not None else None,
            "non_overlap_icir": round(non_overlap_icir, 4) if non_overlap_icir is not None else None,
            "newey_west_t": round(nw_t, 4) if nw_t is not None else None,
            "hit_rate": round(hit_rate, 4) if hit_rate is not None else None,
            "non_overlap_hit_rate": round(non_overlap_hit_rate, 4) if non_overlap_hit_rate is not None else None,
            "periods": len(ics),
            "non_overlap_periods": len(non_overlap_ics),
            "series": [
                {"date": day_str, "ic": round(ic_val, 6), "n_stocks": cnt}
                for _t, day_str, ic_val, cnt in records
            ],
        }

    return {
        "horizons": horizons_out,
        "step": step,
        "sector_neutral": bool(sector_neutral),
        "cost_bps": float(cost_bps),
        "start_date": panel.dates[lo_idx] if lo_idx < hi_idx else None,
        "end_date": panel.dates[hi_idx - 1] if lo_idx < hi_idx else None,
    }
