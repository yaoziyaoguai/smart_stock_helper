"""观市 2.0 成熟量化策略库、零未来函数组合回测引擎与自动量化模拟舱。"""

from __future__ import annotations

from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
import itertools
import json
import math
from pathlib import Path
import sqlite3
import sys
import threading
import time
from zoneinfo import ZoneInfo

import db_backend
import live_research
import market_feed
import workbench_v2

SHANGHAI = ZoneInfo("Asia/Shanghai")
BENCHMARK_CODE = "sh.510300"
SIMULATION_INDEX = "sh.000300"
SAFE_HAVEN_ETF = "sh.511010"
MAX_BOTS_PER_USER = 12
SLIPPAGE_BPS = 5.0  # 回测单边滑点 0.05%（万5），避免理想成交价虚高

CORE_ETFS: tuple[tuple[str, str, str], ...] = (
    ("sh.510300", "沪深300ETF", "大盘核心"),
    ("sh.510500", "中证500ETF", "中盘成长"),
    ("sz.159915", "创业板ETF", "科技弹性"),
    ("sh.510880", "红利ETF", "高息防守"),
    ("sh.518880", "黄金ETF", "避险商品"),
    ("sh.511010", "国债ETF", "利率避风港"),
)
CORE_ETF_NAMES = {code: name for code, name, _ in CORE_ETFS}
CORE_ETF_ROLES = {code: role for code, _, role in CORE_ETFS}

POOL_LABELS = {
    "hs300": "沪深300",
    "zz500": "中证500",
    "cyb": "创业板",
    "etf_core": "6大跨资产ETF",
}

STRATEGY_SPECS: tuple[dict, ...] = (
    {
        "id": "rsrs_timing",
        "name": "RSRS 右偏修正择时",
        "category": "择时风控",
        "category_tone": "bull",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "光大金工经典：大盘多空斜率择时，走弱强制空仓避险，走强轮动强势龙头。",
        "rules_summary": "用沪深300近18日最高/最低价线性回归斜率做滚动标准分并乘以 R² 右偏修正；得分 > 0.7 进场按20日夏普动量选龙头，< -0.7 强制清仓空仓。",
        "default_params": {
            "max_positions": 5,
            "rebalance_days": 10,
            "single_cap_pct": 25.0,
            "stop_loss_pct": 10.0,
            "buy_threshold": 0.7,
            "sell_threshold": -0.7,
            "market_filter": True,
        },
    },
    {
        "id": "low_vol_value",
        "name": "红利低波 · 价值质量",
        "category": "防御稳健",
        "category_tone": "neutral",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "A 股实证常青树：低波动 + 低估值 + 高盈利质量，熊市回撤显著低于大盘。",
        "rules_summary": "剔除ST与亏损股，截面标准化合成 40% 低60日波动 + 30% 低PE + 20% 低PB + 10% 高ROE（历史库用 PB/PE 隐含ROE），月度低换手调仓并带排名缓冲带。",
        "default_params": {
            "max_positions": 6,
            "rebalance_days": 20,
            "single_cap_pct": 22.0,
            "stop_loss_pct": 12.0,
            "market_filter": False,
        },
    },
    {
        "id": "steady_momentum",
        "name": "稳健动量 · 回撤惩罚",
        "category": "趋势进攻",
        "category_tone": "bull",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "顺势吃主升浪：以区间涨幅扣除最大回撤打分，自动剔除暴涨暴跌题材股。",
        "rules_summary": "筛选站上20日均线标的，以 20日/60日复合收益减去最大回撤与高波惩罚排序；可选叠加沪深300大盘均线/RSRS风控过滤。",
        "default_params": {
            "max_positions": 5,
            "rebalance_days": 10,
            "single_cap_pct": 25.0,
            "stop_loss_pct": 9.0,
            "lookback_days": 20,
            "market_filter": True,
        },
    },
    {
        "id": "short_reversal",
        "name": "A 股短期超跌反转",
        "category": "震荡套利",
        "category_tone": "watch",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "利用 A 股短期过度反应特征：排雷后专挑急跌缩量超卖标的低吸反弹。",
        "rules_summary": "先用盈利(PE>0)与长期趋势过滤基本面雷区，买入近5日急跌、RSI(6)超卖且抛压缩量的标的；反弹站上MA10或持有满期止盈，配严格硬止损防接飞刀。",
        "default_params": {
            "max_positions": 5,
            "rebalance_days": 5,
            "single_cap_pct": 22.0,
            "stop_loss_pct": 7.0,
            "market_filter": False,
        },
    },
    {
        "id": "turtle_breakout",
        "name": "海龟 · 唐奇安通道突破",
        "category": "经典 CTA",
        "category_tone": "bull",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "经典趋势跟踪法则：20日新高放量突破开仓，ATR 等风险定仓，10日低点离场。",
        "rules_summary": "收盘突破前20日最高价且成交量放大即触发开仓，按 1/ATR 动态分配仓位（高波轻仓、稳健重仓）；跌破10日低点或回撤 2×ATR 移动止盈止损。",
        "default_params": {
            "max_positions": 5,
            "rebalance_days": 1,
            "single_cap_pct": 25.0,
            "stop_loss_pct": 8.0,
            "market_filter": True,
        },
    },
    {
        "id": "multifactor_core",
        "name": "多因子截面合成（机构均衡）",
        "category": "全天候多因子",
        "category_tone": "bull",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "机构主力打法：价值 + 质量 + 低波低换手 + 中期动量/短期反转去极值合成。",
        "rules_summary": "每个调仓日对四类低相关因子做 MAD 去极值与截面 Z-Score 标准化等权合成，配合 1.8× 持仓排名缓冲带显著降低换手与交易损耗。",
        "default_params": {
            "max_positions": 6,
            "rebalance_days": 15,
            "single_cap_pct": 20.0,
            "stop_loss_pct": 10.0,
            "market_filter": False,
        },
    },
    {
        "id": "etf_rotation",
        "name": "跨资产 ETF 动量轮动",
        "category": "大类资产防守",
        "category_tone": "neutral",
        "asset_class": "etf",
        "default_pool": "etf_core",
        "tagline": "宽基 + 红利 + 黄金 + 国债 ETF 跨资产轮动，弱市自动切入国债避险，免印花税。",
        "rules_summary": "在沪深300、中证500、创业板、红利、黄金5只风险ETF中按20日/60日趋势动量择强；未站上20日均线或动量为负的席位自动切入国债ETF（511010）避险。",
        "default_params": {
            "max_positions": 2,
            "rebalance_days": 10,
            "single_cap_pct": 55.0,
            "stop_loss_pct": 8.0,
            "market_filter": True,
        },
    },
)
STRATEGY_BY_ID = {s["id"]: s for s in STRATEGY_SPECS}

class _PanelFlight:
    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: object = None
        self.error: BaseException | None = None


_PANEL_LOCK = threading.Lock()
_PANEL_CACHE: dict[str, tuple[float, object]] = {}
_PANEL_INFLIGHT: dict[str, _PanelFlight] = {}
_PANEL_CACHE_MAX = 16
_SHOWCASE_LOCK = threading.Lock()
_SHOWCASE_CACHE: dict[str, tuple[float, list[dict]]] = {}
_SHOWCASE_CACHE_MAX = 16
_QUANT_EXEC = ThreadPoolExecutor(max_workers=12, thread_name_prefix="guanshi-quant")


def _cache_put(cache: dict[str, tuple[float, object]], key: str, value: object, ttl: float, max_size: int) -> None:
    now_m = time.monotonic()
    expired = [k for k, (exp, _) in cache.items() if now_m >= exp]
    for k in expired:
        cache.pop(k, None)
    while len(cache) >= max_size and key not in cache:
        oldest_key = min(cache.items(), key=lambda item: item[1][0])[0]
        cache.pop(oldest_key, None)
    cache[key] = (now_m + ttl, value)


@dataclass(slots=True)
class _Series:
    code: str
    name: str
    is_etf: bool
    open: list[float | None]
    high: list[float | None]
    low: list[float | None]
    close: list[float | None]
    adj_close: list[float | None]
    adj_open: list[float | None]
    adj_high: list[float | None]
    adj_low: list[float | None]
    prev_close: list[float | None]
    volume: list[float]
    turnover: list[float | None]
    pe: list[float | None]
    pb: list[float | None]
    roe: list[float | None]
    tradable: list[bool]
    is_st: list[bool]
    in_universe: list[bool]
    # 1-indexed O(1) 前缀和缓存数组：彻底消除多策略组合回测中的 O(W) 列表推导与重复浮点除法
    _p_ready: bool = field(default=False, init=False, repr=False)
    _p_ac_sum: list[float] = field(default_factory=list, init=False, repr=False)
    _p_ac_cnt: list[int] = field(default_factory=list, init=False, repr=False)
    _p_ret_sum: list[float] = field(default_factory=list, init=False, repr=False)
    _p_ret_sq: list[float] = field(default_factory=list, init=False, repr=False)
    _p_ret_cnt: list[int] = field(default_factory=list, init=False, repr=False)
    _p_gain_sum: list[float] = field(default_factory=list, init=False, repr=False)
    _p_loss_sum: list[float] = field(default_factory=list, init=False, repr=False)
    _p_tr_sum: list[float] = field(default_factory=list, init=False, repr=False)
    _p_tr_cnt: list[int] = field(default_factory=list, init=False, repr=False)
    _p_vol_sum: list[float] = field(default_factory=list, init=False, repr=False)
    _p_vol_cnt: list[int] = field(default_factory=list, init=False, repr=False)
    _p_turn_sum: list[float] = field(default_factory=list, init=False, repr=False)
    _p_turn_cnt: list[int] = field(default_factory=list, init=False, repr=False)
    _first_univ_t: int = field(default=-1, init=False, repr=False)


def _build_series_prefixes(s: _Series) -> None:
    """单遍 O(N) 构建标的时序前缀统计量，使 MA / 波动率 / RSI / ATR / 均量 / 换手率查询全部降为 O(1) 零分配。"""
    ac = s.adj_close
    ah = s.adj_high
    al = s.adj_low
    vols = s.volume
    turns = s.turnover
    n = len(ac)
    m = n + 1

    ac_sum = [0.0] * m
    ac_cnt = [0] * m
    ret_sum = [0.0] * m
    ret_sq = [0.0] * m
    ret_cnt = [0] * m
    gain_sum = [0.0] * m
    loss_sum = [0.0] * m
    tr_sum = [0.0] * m
    tr_cnt = [0] * m
    vol_sum = [0.0] * m
    vol_cnt = [0] * m
    turn_sum = [0.0] * m
    turn_cnt = [0] * m

    s_ac = 0.0
    c_ac = 0
    s_ret = 0.0
    sq_ret = 0.0
    c_ret = 0
    s_gain = 0.0
    s_loss = 0.0
    s_tr = 0.0
    c_tr = 0
    s_vol = 0.0
    c_vol = 0
    s_turn = 0.0
    c_turn = 0

    isfinite = math.isfinite
    prev_c: float | None = None
    for i in range(n):
        k = i + 1
        raw_c1 = ac[i]
        c1 = raw_c1 if (raw_c1 is not None and isfinite(raw_c1) and raw_c1 > 0.0) else None
        if c1 is not None:
            s_ac += c1
            c_ac += 1
        ac_sum[k] = s_ac
        ac_cnt[k] = c_ac

        if i > 0 and prev_c is not None:
            if c1 is not None:
                r = c1 / prev_c - 1.0
                if isfinite(r):
                    s_ret += r
                    sq_ret += r * r
                    c_ret += 1
                    diff = c1 - prev_c
                    if diff > 0.0:
                        s_gain += diff
                    else:
                        s_loss -= diff
            hi = ah[i]
            lo = al[i]
            if hi is not None and lo is not None and isfinite(hi) and isfinite(lo) and hi > 0.0 and lo > 0.0:
                tr = hi - lo
                d1 = hi - prev_c if hi >= prev_c else prev_c - hi
                d2 = lo - prev_c if lo >= prev_c else prev_c - lo
                if d1 > tr:
                    tr = d1
                if d2 > tr:
                    tr = d2
                if isfinite(tr):
                    s_tr += tr
                    c_tr += 1
        ret_sum[k] = s_ret
        ret_sq[k] = sq_ret
        ret_cnt[k] = c_ret
        gain_sum[k] = s_gain
        loss_sum[k] = s_loss
        tr_sum[k] = s_tr
        tr_cnt[k] = c_tr

        v = vols[i]
        if v is not None and isfinite(v) and v > 0.0:
            s_vol += v
            c_vol += 1
        vol_sum[k] = s_vol
        vol_cnt[k] = c_vol

        tn = turns[i]
        if tn is not None and isfinite(tn) and tn > 0.0:
            s_turn += tn
            c_turn += 1
        turn_sum[k] = s_turn
        turn_cnt[k] = c_turn
        prev_c = c1

    s._p_ac_sum = ac_sum
    s._p_ac_cnt = ac_cnt
    s._p_ret_sum = ret_sum
    s._p_ret_sq = ret_sq
    s._p_ret_cnt = ret_cnt
    s._p_gain_sum = gain_sum
    s._p_loss_sum = loss_sum
    s._p_tr_sum = tr_sum
    s._p_tr_cnt = tr_cnt
    first_u = 10**9
    in_u = s.in_universe
    for idx_u in range(n):
        if in_u[idx_u] and ac[idx_u] is not None and isfinite(ac[idx_u]) and ac[idx_u] > 0.0:
            first_u = idx_u
            break
    s._first_univ_t = first_u
    s._p_vol_sum = vol_sum
    s._p_vol_cnt = vol_cnt
    s._p_turn_sum = turn_sum
    s._p_turn_cnt = turn_cnt
    s._p_ready = True


def _first_active_univ_index(s: _Series) -> int:
    if s._first_univ_t >= 0:
        return s._first_univ_t
    for idx_u, ok_u in enumerate(s.in_universe):
        cl_v = s.adj_close[idx_u]
        if ok_u and cl_v is not None and math.isfinite(cl_v) and cl_v > 0.0:
            s._first_univ_t = idx_u
            return idx_u
    s._first_univ_t = 10**9
    return s._first_univ_t


_PANEL_SEQ_GEN = itertools.count(1)


@dataclass(slots=True)
class _MarketPanel:
    dates: list[str]
    date_idx: dict[str, int]
    series: dict[str, _Series]
    bench_code: str
    data_source: str
    rsrs_mod: list[float | None]
    bench_ma20: list[float | None]
    bench_ma60: list[float | None]
    universe_mode: str = "live_active_lookback"
    universe_label: str = "当前活跃股近似回看（含幸存者偏差）"
    revision: str = ""
    panel_seq: int = field(default_factory=lambda: next(_PANEL_SEQ_GEN))


def invalidate_quant_caches() -> None:
    with _PANEL_LOCK:
        _PANEL_CACHE.clear()
    with _SHOWCASE_LOCK:
        _SHOWCASE_CACHE.clear()
    with _BACKTEST_LOCK:
        _BACKTEST_CACHE.clear()


def _now_iso(feed: market_feed.MarketFeed | None = None) -> str:
    now = feed._now() if feed is not None else datetime.now(SHANGHAI)
    return now.strftime("%Y-%m-%d %H:%M:%S")


def _price_limit_pct(code: str, is_st: bool, day: str) -> float:
    return market_feed.price_limit_ratio(code, is_st=is_st, day=day)


def _round_buy_qty(code: str, budget_yuan: float, price: float) -> int:
    if budget_yuan <= 0.0 or price <= 0.0:
        return 0
    raw = int(budget_yuan // price)
    if code.startswith(("sh.688", "sh.689")):
        return raw if raw >= 200 else 0
    if code.startswith("bj."):
        return raw if raw >= 100 else 0
    return (raw // 100) * 100


def _ols_slope_r2(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    n = len(xs)
    if n < 5 or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = 0.0
    syy = 0.0
    sxy = 0.0
    for i in range(n):
        dx = xs[i] - mx
        dy = ys[i] - my
        sxx += dx * dx
        syy += dy * dy
        sxy += dx * dy
    if sxx <= 1e-12 or syy <= 1e-12:
        return None
    slope = sxy / sxx
    r2 = (sxy * sxy) / (sxx * syy)
    return slope, (0.0 if r2 < 0.0 else (1.0 if r2 > 1.0 else r2))


def _compute_benchmark_regime(bench: _Series | None, n_days: int) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """预计算沪深300基准的右偏修正 RSRS 序列、MA20 与 MA60（严格仅用截至当日数据）。

    18 日 High/Low OLS 与 600 日斜率标准分均采用窗口内两遍中心化计算（fsum 补偿求和），
    彻底消除跨年二阶矩前缀和的灾难性浮点抵消与平盘零方差伪信号。
    """
    rsrs_mod: list[float | None] = [None] * n_days
    ma20: list[float | None] = [None] * n_days
    ma60: list[float | None] = [None] * n_days
    if bench is None or n_days <= 0:
        return rsrs_mod, ma20, ma60
    if not bench._p_ready:
        _build_series_prefixes(bench)

    ac_sum = bench._p_ac_sum
    ac_cnt = bench._p_ac_cnt
    b_low = bench.adj_low
    b_high = bench.adj_high
    isfinite = math.isfinite
    sqrt_fn = math.sqrt
    slopes: list[float | None] = [None] * n_days

    size = n_days + 1
    p_sl_cnt = [0] * size
    p_sl_sum = [0.0] * size
    p_sl_sq = [0.0] * size
    acc_cnt = 0
    acc_sum = 0.0
    acc_sq = 0.0

    for t in range(n_days):
        k = t + 1
        if t >= 19:
            cnt20 = ac_cnt[k] - ac_cnt[t - 19]
            if cnt20 >= 16:
                ma20[t] = (ac_sum[k] - ac_sum[t - 19]) / cnt20
        if t >= 59:
            cnt60 = ac_cnt[k] - ac_cnt[t - 59]
            if cnt60 >= 48:
                ma60[t] = (ac_sum[k] - ac_sum[t - 59]) / cnt60

        sl: float | None = None
        r2 = 0.0
        if t >= 17:
            xs: list[float] = []
            ys: list[float] = []
            for j in range(t - 17, k):
                lo = b_low[j]
                hi = b_high[j]
                if lo is not None and hi is not None and isfinite(lo) and isfinite(hi) and lo > 0.0 and hi > 0.0:
                    xs.append(lo)
                    ys.append(hi)
            m = len(xs)
            if m >= 5 and max(xs) != min(xs) and max(ys) != min(ys):
                mx = sum(xs) / m
                my = sum(ys) / m
                sxx = 0.0
                syy = 0.0
                sxy = 0.0
                for idx in range(m):
                    dx = xs[idx] - mx
                    dy = ys[idx] - my
                    sxx += dx * dx
                    syy += dy * dy
                    sxy += dx * dy
                if sxx > 1e-12 and syy > 1e-12:
                    sl = sxy / sxx
                    r2 = (sxy * sxy) / (sxx * syy)
                    if r2 < 0.0:
                        r2 = 0.0
                    elif r2 > 1.0:
                        r2 = 1.0
                    slopes[t] = sl
                    d_sl = sl - 1.0
                    acc_cnt += 1
                    acc_sum += d_sl
                    acc_sq += d_sl * d_sl

        p_sl_cnt[k] = acc_cnt
        p_sl_sum[k] = acc_sum
        p_sl_sq[k] = acc_sq

        if sl is not None:
            start = 0 if t < 599 else t - 599
            w_cnt = acc_cnt - p_sl_cnt[start]
            if w_cnt >= 35:
                mean_d = (acc_sum - p_sl_sum[start]) / w_cnt
                var_b = (acc_sq - p_sl_sq[start]) / w_cnt - mean_d * mean_d
                mean_s = 1.0 + mean_d
                if var_b < 1e-10:
                    win = [s_val for s_val in slopes[start:k] if s_val is not None]
                    if len(win) < 35 or max(win) == min(win):
                        var_b = 0.0
                    else:
                        mean_s = math.fsum(win) / len(win)
                        var_b = math.fsum((x - mean_s) * (x - mean_s) for x in win) / len(win)
                if var_b > 1e-18:
                    std_b = sqrt_fn(var_b)
                    if std_b > 1e-9:
                        rsrs_mod[t] = ((sl - mean_s) / std_b) * r2

    return rsrs_mod, ma20, ma60


def _zscore_map(raw: dict[str, float]) -> dict[str, float]:
    """截面 MAD 去极值 + Z-Score 标准化（单次排序直取中位数，消除中间 clipped 字典与二次排序分配）。"""
    n = len(raw)
    if n < 3:
        return {k: 0.0 for k in raw}
    vals = sorted(raw.values())
    mid = n >> 1
    med = vals[mid] if (n & 1) else 0.5 * (vals[mid - 1] + vals[mid])
    devs = sorted(abs(v - med) for v in vals)
    mad = devs[mid] if (n & 1) else 0.5 * (devs[mid - 1] + devs[mid])
    scale = 1.4826 * mad
    if scale > 1e-12:
        lo = med - 3.5 * scale
        hi = med + 3.5 * scale
        s_val = 0.0
        for v in vals:
            s_val += lo if v < lo else (hi if v > hi else v)
        mean_v = s_val / n
        s_var = 0.0
        for v in vals:
            cv = lo if v < lo else (hi if v > hi else v)
            dv = cv - mean_v
            s_var += dv * dv
        std_v = math.sqrt(s_var / n)
        if std_v <= 1e-12:
            return {k: 0.0 for k in raw}
        inv_std = 1.0 / std_v
        return {k: ((lo if v < lo else (hi if v > hi else v)) - mean_v) * inv_std for k, v in raw.items()}

    mean_v = sum(vals) / n
    s_var = 0.0
    for v in vals:
        dv = v - mean_v
        s_var += dv * dv
    std_v = math.sqrt(s_var / n)
    if std_v <= 1e-12:
        return {k: 0.0 for k in raw}
    inv_std = 1.0 / std_v
    return {k: (v - mean_v) * inv_std for k, v in raw.items()}


def _series_return(s: _Series, t: int, lookback: int) -> float | None:
    if t < lookback:
        return None
    c1 = s.adj_close[t]
    c0 = s.adj_close[t - lookback]
    if c1 is None or c0 is None or not math.isfinite(c1) or not math.isfinite(c0) or c1 <= 0.0 or c0 <= 0.0:
        return None
    return c1 / c0 - 1.0


def _series_vol(s: _Series, t: int, window: int) -> float | None:
    if t < window:
        return None
    if not s._p_ready:
        _build_series_prefixes(s)
    l_idx = t - window + 1
    r_idx = t + 1
    cnt = s._p_ret_cnt[r_idx] - s._p_ret_cnt[l_idx]
    min_cnt = max(5, int(window * 0.7))
    if cnt < min_cnt:
        return None
    s_r = s._p_ret_sum[r_idx] - s._p_ret_sum[l_idx]
    sq_r = s._p_ret_sq[r_idx] - s._p_ret_sq[l_idx]
    m = s_r / cnt
    var = sq_r / cnt - m * m
    if not math.isfinite(var):
        return None
    if var < 1e-10:
        ac = s.adj_close
        isfinite = math.isfinite
        rets: list[float] = []
        for j in range(max(1, l_idx), r_idx):
            c_prev = ac[j - 1]
            c_cur = ac[j]
            if (
                c_prev is not None
                and c_cur is not None
                and isfinite(c_prev)
                and isfinite(c_cur)
                and c_prev > 0.0
                and c_cur > 0.0
            ):
                r = c_cur / c_prev - 1.0
                if isfinite(r):
                    rets.append(r)
        if len(rets) < min_cnt:
            return None
        if max(rets) == min(rets):
            return 0.0
        m_loc = math.fsum(rets) / len(rets)
        var = math.fsum((r - m_loc) * (r - m_loc) for r in rets) / len(rets)
    return math.sqrt(var) if var > 0.0 else 0.0


def _series_max_dd(s: _Series, t: int, window: int) -> float | None:
    if t < window:
        return None
    ac = s.adj_close
    peak = 0.0
    worst = 0.0
    count = 0
    for i in range(t - window, t + 1):
        c = ac[i]
        if c is None or c <= 0.0:
            continue
        count += 1
        if c > peak:
            peak = c
        elif peak > 0.0:
            dd = 1.0 - c / peak
            if dd > worst:
                worst = dd
    if count < max(5, int(window * 0.7)):
        return None
    return worst


def _series_ma(s: _Series, t: int, window: int) -> float | None:
    if t < window - 1:
        return None
    if not s._p_ready:
        _build_series_prefixes(s)
    l_idx = t - window + 1
    r_idx = t + 1
    cnt = s._p_ac_cnt[r_idx] - s._p_ac_cnt[l_idx]
    if cnt < max(4, int(window * 0.75)):
        return None
    return (s._p_ac_sum[r_idx] - s._p_ac_sum[l_idx]) / cnt


def _series_rsi(s: _Series, t: int, window: int = 6) -> float | None:
    if t < window:
        return None
    if not s._p_ready:
        _build_series_prefixes(s)
    l_idx = t - window + 1
    r_idx = t + 1
    cnt = s._p_ret_cnt[r_idx] - s._p_ret_cnt[l_idx]
    if cnt < window - 1:
        return None
    losses = s._p_loss_sum[r_idx] - s._p_loss_sum[l_idx]
    if losses <= 1e-12:
        return 100.0
    gains = s._p_gain_sum[r_idx] - s._p_gain_sum[l_idx]
    return 100.0 - 100.0 / (1.0 + gains / losses)


def _series_atr(s: _Series, t: int, window: int = 14) -> float | None:
    if t < window:
        return None
    if not s._p_ready:
        _build_series_prefixes(s)
    l_idx = t - window + 1
    r_idx = t + 1
    cnt = s._p_tr_cnt[r_idx] - s._p_tr_cnt[l_idx]
    if cnt < max(5, window // 2):
        return None
    return (s._p_tr_sum[r_idx] - s._p_tr_sum[l_idx]) / cnt


def _series_avg_volume(s: _Series, t: int, window: int = 20) -> float | None:
    if t < window:
        return None
    if not s._p_ready:
        _build_series_prefixes(s)
    cnt = s._p_vol_cnt[t] - s._p_vol_cnt[t - window]
    if cnt < max(5, window // 2):
        return None
    return (s._p_vol_sum[t] - s._p_vol_sum[t - window]) / cnt


def _series_avg_turnover(s: _Series, t: int, window: int = 20) -> float | None:
    if t < window:
        return None
    if not s._p_ready:
        _build_series_prefixes(s)
    l_idx = t - window + 1
    r_idx = t + 1
    cnt = s._p_turn_cnt[r_idx] - s._p_turn_cnt[l_idx]
    if cnt < max(5, window // 2):
        return None
    return (s._p_turn_sum[r_idx] - s._p_turn_sum[l_idx]) / cnt


def _probe_research_store(db) -> tuple[bool, str, str, Path | None] | None:
    """轻量探测 PostgreSQL 或同目录只读 SQLite 历史研究库是否就绪，并返回 (is_pg, cache_key, revision, sqlite_path)。"""
    if db_backend.is_postgres_conn(db):
        tbls = {
            str(r[0])
            for r in db.execute(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = 'research' AND table_name IN ('bars', 'build_state')
                """
            ).fetchall()
        }
        if "bars" not in tbls:
            return None
        rev = ""
        if "build_state" in tbls:
            bs = db.execute("SELECT status, revision FROM research.build_state WHERE id = 1").fetchone()
            if bs is not None:
                st_val = str(bs[0] or "").strip().lower()
                if st_val in ("building", "failed"):
                    return None
                rev = str(bs[1] or "")
        if not rev:
            max_d = db.execute("SELECT COALESCE(MAX(date), '') FROM research.bars").fetchone()
            rev = str(max_d[0]) if max_d is not None else ""
        return True, f"pg_research:{db.dsn}:{rev}", rev, None

    try:
        r_target = live_research.research_path(db)
    except (*db_backend.OperationalError, ValueError, TypeError):
        return None
    if r_target is None:
        return None
    r_path = Path(r_target).expanduser()
    if not r_path.is_file():
        return None
    resolved = r_path.resolve()
    try:
        stat_st = resolved.stat()
    except OSError:
        return None
    home_gs = (Path.home() / ".guanshi").resolve()
    is_priv = resolved == home_gs or home_gs in resolved.parents
    ro_uri = resolved.as_uri() + ("?mode=ro&immutable=1" if (is_priv or not Path(str(resolved) + "-wal").exists()) else "?mode=ro")
    try:
        with closing(sqlite3.connect(ro_uri, uri=True, timeout=10)) as rdb:
            tbls = {str(r[0]) for r in rdb.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "bars" not in tbls:
                return None
            rev = ""
            if "build_state" in tbls:
                bs = rdb.execute("SELECT status, revision FROM build_state WHERE id = 1").fetchone()
                if bs is not None:
                    st_val = str(bs[0] or "").strip().lower()
                    if st_val in ("building", "failed"):
                        return None
                    rev = str(bs[1] or "")
            if not rev:
                max_d = rdb.execute("SELECT COALESCE(MAX(date), '') FROM bars").fetchone()
                rev = str(max_d[0]) if max_d is not None else ""
    except sqlite3.Error:
        return None
    cache_key = f"sqlite_research:{resolved}:{rev}:{stat_st.st_mtime_ns}:{stat_st.st_size}"
    return False, cache_key, rev, resolved


def _stream_research_panel_from_cursor(
    exec_raw,
    *,
    table_prefix: str,
    has_securities: bool,
    has_member_tables: bool,
    data_source: str,
    revision: str,
) -> _MarketPanel | None:
    """以只读元组游标流式构建历史研究面板：零 fetchall 全表驻留、零 ORDER BY 临时排序缓冲。"""
    date_cur = exec_raw(f"SELECT DISTINCT date FROM {table_prefix}bars ORDER BY date ASC")
    try:
        dates = [str(r[0]) for r in date_cur if r[0]]
    finally:
        date_cur.close()
    if len(dates) < 60:
        return None
    date_idx = {d: i for i, d in enumerate(dates)}
    n_days = len(dates)

    names: dict[str, str] = {}
    if has_securities:
        sec_cur = exec_raw(f"SELECT code, name FROM {table_prefix}securities")
        try:
            for r in sec_cur:
                if r[0] and r[1]:
                    names[str(r[0])] = str(r[1])
        finally:
            sec_cur.close()
    if has_member_tables:
        mem_name_cur = exec_raw(f"SELECT code, MAX(name) FROM {table_prefix}members GROUP BY code")
        try:
            for r in mem_name_cur:
                if r[0] and r[1]:
                    names.setdefault(str(r[0]), str(r[1]))
        finally:
            mem_name_cur.close()
    names.setdefault(BENCHMARK_CODE, "沪深300ETF")

    has_pit_members = False
    if has_member_tables:
        probe_cur = exec_raw(
            f"""
            SELECT 1
            FROM {table_prefix}calendar d
            JOIN {table_prefix}weeks w ON w.week = d.week
            JOIN {table_prefix}members m ON m.stamp = w.stamp
            LIMIT 1
            """
        )
        try:
            has_pit_members = probe_cur.fetchone() is not None
        finally:
            probe_cur.close()

    series_map: dict[str, _Series] = {}
    bar_cur = exec_raw(
        f"""
        SELECT code, date, open, high, low, close, previous_close, adjusted_close,
               volume, turnover, pe_ttm, pb, tradable, is_st
        FROM {table_prefix}bars
        """
    )
    try:
        for r in bar_cur:
            code = str(r[0])
            idx = date_idx.get(str(r[1]))
            if idx is None:
                continue
            s = series_map.get(code)
            if s is None:
                is_etf = market_feed.is_etf_code(code)
                s = _Series(
                    code=code,
                    name=names.get(code, code),
                    is_etf=is_etf,
                    open=[None] * n_days,
                    high=[None] * n_days,
                    low=[None] * n_days,
                    close=[None] * n_days,
                    adj_close=[None] * n_days,
                    adj_open=[None] * n_days,
                    adj_high=[None] * n_days,
                    adj_low=[None] * n_days,
                    prev_close=[None] * n_days,
                    volume=[0.0] * n_days,
                    turnover=[None] * n_days,
                    pe=[None] * n_days,
                    pb=[None] * n_days,
                    roe=[None] * n_days,
                    tradable=[False] * n_days,
                    is_st=[False] * n_days,
                    in_universe=[True] * n_days if (is_etf or not has_pit_members) else [False] * n_days,
                )
                series_map[code] = s
            op = float(r[2]) if r[2] is not None else None
            hi = float(r[3]) if r[3] is not None else None
            lo = float(r[4]) if r[4] is not None else None
            cl = float(r[5]) if r[5] is not None else None
            pc = float(r[6]) if r[6] is not None else None
            ac = float(r[7]) if r[7] is not None else cl
            vol = float(r[8]) if r[8] is not None else 0.0
            turn = float(r[9]) if r[9] is not None else None
            pe = float(r[10]) if r[10] is not None else None
            pb = float(r[11]) if r[11] is not None else None
            trad = bool(int(r[12])) if r[12] is not None else False
            st = bool(int(r[13])) if r[13] is not None else False

            s.open[idx] = op
            s.high[idx] = hi
            s.low[idx] = lo
            s.close[idx] = cl
            s.prev_close[idx] = pc
            s.adj_close[idx] = ac
            if cl is not None and cl > 0.0 and ac is not None and ac > 0.0:
                ratio = ac / cl
                s.adj_open[idx] = op * ratio if op is not None else None
                s.adj_high[idx] = hi * ratio if hi is not None else None
                s.adj_low[idx] = lo * ratio if lo is not None else None
            else:
                s.adj_open[idx] = op
                s.adj_high[idx] = hi
                s.adj_low[idx] = lo
            s.volume[idx] = vol
            s.turnover[idx] = turn
            s.pe[idx] = pe
            s.pb[idx] = pb
            if pe is not None and pe > 0.0 and pb is not None and pb > 0.0:
                s.roe[idx] = (pb / pe) * 100.0
            s.tradable[idx] = trad
            s.is_st[idx] = st
    finally:
        bar_cur.close()

    if has_pit_members:
        mem_cur = exec_raw(
            f"""
            SELECT d.date, m.code
            FROM {table_prefix}calendar d
            JOIN {table_prefix}weeks w ON w.week = d.week
            JOIN {table_prefix}members m ON m.stamp = w.stamp
            """
        )
        try:
            for m_row in mem_cur:
                idx = date_idx.get(str(m_row[0]))
                s = series_map.get(str(m_row[1]))
                if idx is not None and s is not None:
                    s.in_universe[idx] = True
        finally:
            mem_cur.close()

    for s_item in series_map.values():
        _build_series_prefixes(s_item)

    bench = series_map.get(BENCHMARK_CODE)
    rsrs_mod, ma20, ma60 = _compute_benchmark_regime(bench, n_days)
    u_mode = "pit_weekly" if has_pit_members else "research_static"
    u_label = "沪深300历史周成分（无前视偏差）" if has_pit_members else "历史研究库静态样本池"
    return _MarketPanel(
        dates=dates,
        date_idx=date_idx,
        series=series_map,
        bench_code=BENCHMARK_CODE,
        data_source=data_source,
        rsrs_mod=rsrs_mod,
        bench_ma20=ma20,
        bench_ma60=ma60,
        universe_mode=u_mode,
        universe_label=u_label,
        revision=revision,
    )


def _load_research_panel(db) -> _MarketPanel | None:
    """从 PostgreSQL research.* 或同目录只读 SQLite research.sqlite3 流式载入沪深300历史周成分无前视面板（带 Singleflight 防并发风暴）。"""
    probed = _probe_research_store(db)
    if probed is None:
        return None
    is_pg, cache_key, rev, sq_path = probed

    now_m = time.monotonic()
    is_leader = False
    with _PANEL_LOCK:
        hit = _PANEL_CACHE.get(cache_key)
        if hit is not None and now_m < hit[0]:
            return hit[1]  # type: ignore[return-value]
        flight = _PANEL_INFLIGHT.get(cache_key)
        if flight is None:
            flight = _PanelFlight()
            _PANEL_INFLIGHT[cache_key] = flight
            is_leader = True

    if not is_leader:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        return flight.value  # type: ignore[return-value]

    try:
        if is_pg:
            raw_conn = getattr(db, "_conn", None)
            if raw_conn is not None:
                def _pg_exec(sql: str):
                    cur = raw_conn.cursor()
                    cur.execute(sql)
                    return cur
                exec_fn = _pg_exec
            else:
                exec_fn = lambda sql: db.execute(sql)
            meta_tbls = {
                str(r[0])
                for r in db.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = 'research' AND table_name IN ('securities', 'calendar', 'weeks', 'members')
                    """
                ).fetchall()
            }
            panel = _stream_research_panel_from_cursor(
                exec_fn,
                table_prefix="research.",
                has_securities="securities" in meta_tbls,
                has_member_tables={"calendar", "weeks", "members"}.issubset(meta_tbls),
                data_source="research_pg",
                revision=rev,
            )
        else:
            assert sq_path is not None
            home_gs = (Path.home() / ".guanshi").resolve()
            is_priv = sq_path == home_gs or home_gs in sq_path.parents
            ro_uri = sq_path.as_uri() + ("?mode=ro&immutable=1" if (is_priv or not Path(str(sq_path) + "-wal").exists()) else "?mode=ro")
            with closing(sqlite3.connect(ro_uri, uri=True, timeout=15)) as rdb:
                meta_tbls = {str(r[0]) for r in rdb.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                panel = _stream_research_panel_from_cursor(
                    lambda sql: rdb.execute(sql),
                    table_prefix="",
                    has_securities="securities" in meta_tbls,
                    has_member_tables={"calendar", "weeks", "members"}.issubset(meta_tbls),
                    data_source="research_sqlite",
                    revision=rev,
                )
    except BaseException as exc:
        with _PANEL_LOCK:
            flight.error = exc
            _PANEL_INFLIGHT.pop(cache_key, None)
            flight.event.set()
        raise

    with _PANEL_LOCK:
        if panel is not None:
            _cache_put(_PANEL_CACHE, cache_key, panel, 900.0, _PANEL_CACHE_MAX)
        flight.value = panel
        _PANEL_INFLIGHT.pop(cache_key, None)
        flight.event.set()
    return panel


def _load_research_pg_panel(db) -> _MarketPanel | None:
    """兼容旧函数名：统一委托至支持 PostgreSQL 与只读 SQLite 的 _load_research_panel。"""
    return _load_research_panel(db)


def _build_panel_from_charts(
    charts_by_code: dict[str, tuple[str, list[dict], dict]],
    *,
    bench_code: str,
    data_source: str,
) -> _MarketPanel:
    all_dates_set: set[str] = set()
    for _, bars, _ in charts_by_code.values():
        for b in bars:
            if b.get("date"):
                all_dates_set.add(str(b["date"]))
    dates = sorted(all_dates_set)
    date_idx = {d: i for i, d in enumerate(dates)}
    n_days = len(dates)

    series_map: dict[str, _Series] = {}
    for code, (name, bars, meta) in charts_by_code.items():
        s = _Series(
            code=code,
            name=name,
            is_etf=market_feed.is_etf_code(code),
            open=[None] * n_days,
            high=[None] * n_days,
            low=[None] * n_days,
            close=[None] * n_days,
            adj_close=[None] * n_days,
            adj_open=[None] * n_days,
            adj_high=[None] * n_days,
            adj_low=[None] * n_days,
            prev_close=[None] * n_days,
            volume=[0.0] * n_days,
            turnover=[None] * n_days,
            pe=[None] * n_days,
            pb=[None] * n_days,
            roe=[None] * n_days,
            tradable=[False] * n_days,
            is_st=[False] * n_days,
            in_universe=[True] * n_days,
        )
        # 静态快照估值/ST 仅对最新交易日有效，严禁向历史日期回填造成未来基本面泄露。
        snap_pe = float(meta["pe_dynamic"]) if meta.get("pe_dynamic") is not None else None
        snap_pb = float(meta["pb"]) if meta.get("pb") is not None else None
        snap_roe = float(meta["roe"]) if meta.get("roe") is not None else None
        if snap_roe is None and snap_pe is not None and snap_pe > 0.0 and snap_pb is not None and snap_pb > 0.0:
            snap_roe = (snap_pb / snap_pe) * 100.0
        snap_turn = float(meta["turnover_rate"]) if meta.get("turnover_rate") is not None else None
        snap_st = bool(meta.get("is_st", False))

        prev_c: float | None = None
        for b in bars:
            idx = date_idx.get(str(b["date"]))
            if idx is None:
                continue
            is_latest = idx == n_days - 1
            op = float(b["open"]) if b.get("open") is not None else None
            hi = float(b["high"]) if b.get("high") is not None else None
            lo = float(b["low"]) if b.get("low") is not None else None
            cl = float(b["close"]) if b.get("close") is not None else None
            vol = float(b["volume"]) if b.get("volume") is not None else 0.0
            turn = (
                float(b["turnover_rate"])
                if b.get("turnover_rate") is not None
                else (snap_turn if is_latest else None)
            )
            bar_pe = b.get("pe_ttm") if b.get("pe_ttm") is not None else b.get("pe")
            bar_pb = b.get("pb")
            bar_roe = b.get("roe")
            pe_v = float(bar_pe) if bar_pe is not None else (snap_pe if is_latest else None)
            pb_v = float(bar_pb) if bar_pb is not None else (snap_pb if is_latest else None)
            roe_v = float(bar_roe) if bar_roe is not None else (
                (pb_v / pe_v) * 100.0 if (pe_v is not None and pe_v > 0.0 and pb_v is not None and pb_v > 0.0) else (snap_roe if is_latest else None)
            )
            s.open[idx] = op
            s.high[idx] = hi
            s.low[idx] = lo
            s.close[idx] = cl
            s.adj_close[idx] = cl
            s.adj_open[idx] = op
            s.adj_high[idx] = hi
            s.adj_low[idx] = lo
            s.prev_close[idx] = prev_c if prev_c is not None else op
            s.volume[idx] = vol
            s.turnover[idx] = turn
            s.pe[idx] = pe_v
            s.pb[idx] = pb_v
            s.roe[idx] = roe_v
            s.is_st[idx] = bool(b["is_st"]) if "is_st" in b else (snap_st if is_latest else False)
            s.tradable[idx] = cl is not None and cl > 0.0 and vol > 0.0
            if cl is not None and cl > 0.0:
                prev_c = cl
        _build_series_prefixes(s)
        series_map[code] = s

    bench = series_map.get(bench_code)
    rsrs_mod, ma20, ma60 = _compute_benchmark_regime(bench, n_days)
    if data_source == "live_etf":
        u_mode = "etf_fixed"
        u_label = "6大跨资产核心ETF固定池"
    else:
        u_mode = "live_active_lookback"
        u_label = "当前活跃股近似回看（含幸存者偏差）"
    return _MarketPanel(
        dates=dates,
        date_idx=date_idx,
        series=series_map,
        bench_code=bench_code,
        data_source=data_source,
        rsrs_mod=rsrs_mod,
        bench_ma20=ma20,
        bench_ma60=ma60,
        universe_mode=u_mode,
        universe_label=u_label,
    )


def _load_etf_panel(feed: market_feed.MarketFeed, *, limit: int = 640) -> _MarketPanel:
    cache_key = f"etf_panel:{id(feed)}:{limit}"
    now_m = time.monotonic()
    with _PANEL_LOCK:
        hit = _PANEL_CACHE.get(cache_key)
        if hit is not None and now_m < hit[0]:
            return hit[1]

    codes = [c for c, _, _ in CORE_ETFS]
    quotes = feed.batch_quotes(codes)

    def _fetch_one(code: str) -> tuple[str, tuple[str, list[dict], dict]]:
        ch = feed.stock_chart(code, period="day", limit=limit)
        q = quotes.get(code, {})
        name = str(q.get("name") or CORE_ETF_NAMES[code])
        return code, (name, ch["bars"], {"is_st": False})

    charts: dict[str, tuple[str, list[dict], dict]] = {}
    futs = [_QUANT_EXEC.submit(_fetch_one, c) for c in codes]
    for fut in futs:
        code, item = fut.result()
        charts[code] = item

    panel = _build_panel_from_charts(charts, bench_code=BENCHMARK_CODE, data_source="live_etf")
    with _PANEL_LOCK:
        _cache_put(_PANEL_CACHE, cache_key, panel, 300.0, _PANEL_CACHE_MAX)
    return panel


def _load_live_stock_panel(
    feed: market_feed.MarketFeed,
    pool: str,
    *,
    extra_codes: list[str] | None = None,
    max_stocks: int = 36,
    limit: int = 160,
) -> _MarketPanel:
    """当未挂载 research.bars 或用户选择了中证500/创业板时，按流动性和持仓并行拉取实时池日线面板。"""
    extra_sorted = tuple(sorted(set(extra_codes or ())))
    cache_key = f"live_pool:{id(feed)}:{pool}:{max_stocks}:{limit}:{extra_sorted}"
    now_m = time.monotonic()
    with _PANEL_LOCK:
        hit = _PANEL_CACHE.get(cache_key)
        if hit is not None and now_m < hit[0]:
            return hit[1]

    pool_items = feed.pool_snapshot(pool)
    clean_items = [
        it for it in pool_items
        if it.get("code") and it.get("price") and not it.get("is_st") and float(it.get("price") or 0) > 0
    ]
    clean_items.sort(key=lambda x: float(x.get("amount_yuan") or 0.0), reverse=True)
    selected: dict[str, dict] = {}
    for it in clean_items[:max_stocks]:
        selected[str(it["code"])] = it
    for code in extra_sorted:
        if code not in selected:
            found = next((x for x in pool_items if x.get("code") == code), None)
            if found is not None:
                selected[code] = found
            else:
                q = feed.batch_quotes([code]).get(code)
                if q is not None:
                    selected[code] = q

    codes_to_fetch = list(selected.keys())
    if BENCHMARK_CODE not in selected:
        codes_to_fetch.append(BENCHMARK_CODE)

    def _fetch_chart(code: str) -> tuple[str, list[dict] | None]:
        try:
            ch = feed.stock_chart(code, period="day", limit=limit)
            return code, ch["bars"]
        except market_feed.MarketDataError:
            return code, None

    charts: dict[str, tuple[str, list[dict], dict]] = {}
    futs = [_QUANT_EXEC.submit(_fetch_chart, c) for c in codes_to_fetch]
    for fut in futs:
        code, bars = fut.result()
        if not bars:
            continue
        meta = selected.get(code, {})
        name = str(meta.get("name") or CORE_ETF_NAMES.get(code, code))
        charts[code] = (name, bars, meta)

    panel = _build_panel_from_charts(charts, bench_code=BENCHMARK_CODE, data_source=f"live_pool:{pool}")
    with _PANEL_LOCK:
        _cache_put(_PANEL_CACHE, cache_key, panel, 300.0, _PANEL_CACHE_MAX)
    return panel


def _resolve_panel(db, strategy_id: str, pool: str, *, feed: market_feed.MarketFeed, extra_codes: list[str] | None = None) -> _MarketPanel:
    spec = STRATEGY_BY_ID[strategy_id]
    if spec["asset_class"] == "etf" or pool == "etf_core":
        return _load_etf_panel(feed)
    if pool == "hs300" and not extra_codes:
        res_panel = _load_research_panel(db)
        if res_panel is not None:
            return res_panel
    return _load_live_stock_panel(feed, pool, extra_codes=extra_codes)


def normalize_strategy_params(strategy_id: str, raw_params: dict | None = None) -> dict:
    if strategy_id not in STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略标识：{strategy_id}")
    spec = STRATEGY_BY_ID[strategy_id]
    defaults = dict(spec["default_params"])
    src = raw_params if isinstance(raw_params, dict) else {}

    def _int_param(key: str, lo: int, hi: int) -> int:
        val = src.get(key, defaults.get(key))
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"参数 {key} 须为整数")
        iv = int(round(val))
        if not (lo <= iv <= hi):
            raise ValueError(f"参数 {key} 须在 {lo}–{hi} 之间")
        return iv

    def _float_param(key: str, lo: float, hi: float) -> float:
        val = src.get(key, defaults.get(key))
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"参数 {key} 须为有限数字")
        fv = round(float(val), 2)
        if not (lo <= fv <= hi):
            raise ValueError(f"参数 {key} 须在 {lo}–{hi} 之间")
        return fv

    max_pos_hi = 5 if spec["asset_class"] == "etf" else 15
    clean = {
        "max_positions": _int_param("max_positions", 1, max_pos_hi),
        "rebalance_days": _int_param("rebalance_days", 1, 60),
        "single_cap_pct": _float_param("single_cap_pct", 10.0, 100.0),
        "stop_loss_pct": _float_param("stop_loss_pct", 3.0, 35.0),
        "market_filter": bool(src.get("market_filter", defaults.get("market_filter", False))),
    }
    if strategy_id == "rsrs_timing":
        clean["buy_threshold"] = _float_param("buy_threshold", 0.2, 1.5)
        clean["sell_threshold"] = _float_param("sell_threshold", -1.5, -0.2)
    if strategy_id == "steady_momentum":
        clean["lookback_days"] = _int_param("lookback_days", 10, 120)
    return clean


def _evaluate_regime_at(
    panel: _MarketPanel,
    t: int,
    strategy_id: str,
    params: dict,
    *,
    prev_regime: str = "risk_on",
) -> tuple[str, str]:
    """O(1) 评估第 t 个交易日收盘时的大盘择时状态（用于非调仓日零开销风控检查）。"""
    bench = panel.series.get(panel.bench_code)
    rsrs_val = panel.rsrs_mod[t]
    b_close = bench.adj_close[t] if bench is not None else None
    b_ma60 = panel.bench_ma60[t]
    b_ma20 = panel.bench_ma20[t]

    regime = prev_regime
    regime_note = "多头常态运行"
    if strategy_id == "rsrs_timing":
        buy_th = float(params.get("buy_threshold", 0.7))
        sell_th = float(params.get("sell_threshold", -0.7))
        if rsrs_val is not None:
            if rsrs_val > buy_th:
                regime = "risk_on"
                regime_note = f"RSRS={rsrs_val:+.2f} > {buy_th:.2f}（多头进攻）"
            elif rsrs_val < sell_th:
                regime = "risk_off"
                regime_note = f"RSRS={rsrs_val:+.2f} < {sell_th:.2f}（空仓避险）"
            else:
                regime_note = f"RSRS={rsrs_val:+.2f} 观望带（延续{'多头' if regime == 'risk_on' else '空仓'}）"
        elif b_close is not None and b_ma20 is not None:
            regime = "risk_on" if b_close >= b_ma20 else "risk_off"
            regime_note = "RSRS预热期：以沪深300 MA20 代理择时"
        return regime, regime_note
    if params.get("market_filter") and strategy_id != "etf_rotation":
        rsrs_bad = rsrs_val is not None and rsrs_val < -0.65
        ma_bad = b_close is not None and b_ma60 is not None and b_close < b_ma60 * 0.985
        if rsrs_bad and ma_bad:
            return "risk_off", f"大盘风控触发（RSRS={rsrs_val:+.2f} 且跌破MA60，暂转空仓）"
        if rsrs_bad:
            return "risk_off", f"大盘 RSRS={rsrs_val:+.2f} 转弱，触发仓位避险"
        if b_close is not None and b_ma60 is not None and b_close >= b_ma60:
            return "risk_on", "沪深300位于MA60之上（风控放行）"
        return "risk_on", "震荡环境（风控允许低仓位精选）"
    return regime, regime_note


def _score_universe_at(
    panel: _MarketPanel,
    t: int,
    strategy_id: str,
    params: dict,
    *,
    prev_regime: str = "risk_on",
) -> tuple[str, str, list[dict]]:
    """严格基于截至第 t 个交易日收盘的已知数据，计算当日择时状态与候选目标排序。"""
    regime, regime_note = _evaluate_regime_at(panel, t, strategy_id, params, prev_regime=prev_regime)
    if regime == "risk_off" and strategy_id != "etf_rotation":
        return regime, regime_note, []

    # 2. 跨资产 ETF 动量轮动（独立资产池）
    if strategy_id == "etf_rotation":
        risk_candidates: list[dict] = []
        for code, default_name, role in CORE_ETFS:
            if code == SAFE_HAVEN_ETF:
                continue
            s = panel.series.get(code)
            if s is None or not s.tradable[t] or s.adj_close[t] is None:
                continue
            r20 = _series_return(s, t, 20)
            r60 = _series_return(s, t, 60)
            ma20 = _series_ma(s, t, 20)
            if r20 is None:
                continue
            mom = 0.55 * r20 + 0.45 * (r60 if r60 is not None else r20)
            above_ma = ma20 is None or float(s.adj_close[t]) >= ma20
            if mom > 0.0 and above_ma:
                risk_candidates.append(
                    {
                        "code": code,
                        "name": s.name or default_name,
                        "score": mom * 100.0,
                        "weight_hint": 1.0,
                        "reason": f"{role}强势动量（20日{r20*100:+.1f}%，站上MA20）",
                    }
                )
        risk_candidates.sort(key=lambda x: x["score"], reverse=True)
        k = int(params["max_positions"])
        picks = risk_candidates[:k]
        # 风险资产不达标的空余席位全部自动切入国债 ETF 避险。
        safe_slots = k - len(picks)
        safe_s = panel.series.get(SAFE_HAVEN_ETF)
        if safe_slots > 0 and safe_s is not None and safe_s.tradable[t]:
            picks.append(
                {
                    "code": SAFE_HAVEN_ETF,
                    "name": safe_s.name or CORE_ETF_NAMES[SAFE_HAVEN_ETF],
                    "score": 0.0,
                    "weight_hint": float(safe_slots),
                    "reason": f"风险资产趋势偏弱，{safe_slots}/{k} 席位切入国债ETF避险",
                }
            )
            regime_note = f"风险资产占 {len(picks) - 1}/{k} 席，余仓切换国债ETF避险"
        else:
            regime_note = "跨资产多头动量轮动（满仓风险强势ETF）"
        return "risk_on", regime_note, picks

    # 3. 股票策略通用候选池过滤（剔除基准ETF、非当时成分股、停牌、ST、无量）
    tradable_stocks: list[_Series] = []
    for code, s in panel.series.items():
        if s.is_etf or not s.in_universe[t] or not s.tradable[t] or s.is_st[t] or s.adj_close[t] is None or s.volume[t] <= 0.0:
            continue
        tradable_stocks.append(s)

    if not tradable_stocks:
        return regime, regime_note, []

    if strategy_id == "rsrs_timing":
        scored = []
        for s in tradable_stocks:
            r20 = _series_return(s, t, 20)
            v20 = _series_vol(s, t, 20)
            ma20 = _series_ma(s, t, 20)
            if r20 is None or v20 is None or ma20 is None:
                continue
            if float(s.adj_close[t]) < ma20:
                continue
            sharpe_mom = r20 / max(v20, 0.015)
            scored.append(
                {
                    "code": s.code,
                    "name": s.name,
                    "score": sharpe_mom,
                    "weight_hint": 1.0,
                    "reason": f"RSRS多头共振 · 20日涨{r20*100:+.1f}%/波动{v20*100:.1f}%",
                }
            )
        scored.sort(key=lambda x: x["score"], reverse=True)
        return regime, regime_note, scored

    if strategy_id == "low_vol_value":
        has_pit_val = any(s.pe[t] is not None and s.pb[t] is not None for s in tradable_stocks)
        if has_pit_val:
            f_vol: dict[str, float] = {}
            f_pe: dict[str, float] = {}
            f_pb: dict[str, float] = {}
            f_roe: dict[str, float] = {}
            raw_meta: dict[str, tuple[_Series, float, float, float, float]] = {}
            for s in tradable_stocks:
                vol60 = _series_vol(s, t, 60)
                if vol60 is None:
                    vol60 = _series_vol(s, t, 20)
                pe = s.pe[t]
                pb = s.pb[t]
                if vol60 is None or pe is None or pb is None:
                    continue
                if not (0.0 < pe < 60.0 and 0.0 < pb < 15.0):
                    continue
                roe = s.roe[t] if s.roe[t] is not None else (pb / pe) * 100.0
                f_vol[s.code] = -vol60
                f_pe[s.code] = -math.log(pe)
                f_pb[s.code] = -math.log(pb)
                f_roe[s.code] = roe
                raw_meta[s.code] = (s, vol60, pe, pb, roe)
            z_vol = _zscore_map(f_vol)
            z_pe = _zscore_map(f_pe)
            z_pb = _zscore_map(f_pb)
            z_roe = _zscore_map(f_roe)
            scored = []
            for code, (s, vol60, pe, pb, roe) in raw_meta.items():
                comp = 0.40 * z_vol[code] + 0.30 * z_pe[code] + 0.20 * z_pb[code] + 0.10 * z_roe[code]
                scored.append(
                    {
                        "code": code,
                        "name": s.name,
                        "score": comp,
                        "weight_hint": 1.0,
                        "reason": f"低波价值（日波{vol60*100:.1f}% · PE {pe:.1f} · PB {pb:.2f} · ROE {roe:.1f}%）",
                    }
                )
        else:
            # 实时池历史日线无逐日财务估值快照时，严格仅使用截至当日的低波/回撤/换手因子，杜绝未来基本面泄露。
            f_vol = {}
            f_dd: dict[str, float] = {}
            f_turn: dict[str, float] = {}
            def_meta: dict[str, tuple[_Series, float, float]] = {}
            for s in tradable_stocks:
                vol60 = _series_vol(s, t, 60)
                if vol60 is None:
                    vol60 = _series_vol(s, t, 20)
                dd60 = _series_max_dd(s, t, 60)
                if dd60 is None:
                    dd60 = _series_max_dd(s, t, 20)
                if vol60 is None or dd60 is None:
                    continue
                turn20 = _series_avg_turnover(s, t, 20)
                f_vol[s.code] = -vol60
                f_dd[s.code] = -dd60
                f_turn[s.code] = -math.log(max(turn20 if turn20 is not None else 1.5, 0.05))
                def_meta[s.code] = (s, vol60, dd60)
            z_vol = _zscore_map(f_vol)
            z_dd = _zscore_map(f_dd)
            z_turn = _zscore_map(f_turn)
            scored = []
            for code, (s, vol60, dd60) in def_meta.items():
                comp = 0.50 * z_vol[code] + 0.30 * z_dd[code] + 0.20 * z_turn[code]
                scored.append(
                    {
                        "code": code,
                        "name": s.name,
                        "score": comp,
                        "weight_hint": 1.0,
                        "reason": f"低波防守（日波{vol60*100:.1f}% · 回撤{dd60*100:.1f}% · 历史期纯价量）",
                    }
                )
        scored.sort(key=lambda x: x["score"], reverse=True)
        return regime, regime_note, scored

    if strategy_id == "steady_momentum":
        lb = int(params.get("lookback_days", 20))
        scored = []
        for s in tradable_stocks:
            ret = _series_return(s, t, lb)
            dd = _series_max_dd(s, t, lb)
            v20 = _series_vol(s, t, 20)
            ma20 = _series_ma(s, t, 20)
            if ret is None or dd is None or v20 is None or ma20 is None:
                continue
            if float(s.adj_close[t]) < ma20 or v20 > 0.055:
                continue
            score = ret - 0.85 * dd - 0.5 * v20
            scored.append(
                {
                    "code": s.code,
                    "name": s.name,
                    "score": score,
                    "weight_hint": 1.0,
                    "reason": f"稳健动量（{lb}日{ret*100:+.1f}% · 回撤{dd*100:.1f}%）",
                }
            )
        scored.sort(key=lambda x: x["score"], reverse=True)
        return regime, regime_note, scored

    if strategy_id == "short_reversal":
        scored = []
        for s in tradable_stocks:
            # 先做 O(1) 廉价前置门控（PE>0 与 5日跌幅 < -3.5%），90%+ 非超跌股无需计算 RSI/均线/均量。
            pe = s.pe[t]
            if pe is not None and pe <= 0.0:
                continue
            r5 = _series_return(s, t, 5)
            if r5 is None or r5 >= -0.035:
                continue
            rsi6 = _series_rsi(s, t, 6)
            if rsi6 is None or rsi6 >= 34.0:
                continue
            avg_v = _series_avg_volume(s, t, 20)
            if avg_v is None:
                continue
            vol_ratio = s.volume[t] / avg_v if avg_v > 0.0 else 1.0
            if vol_ratio > 1.45:
                continue
            ma60 = _series_ma(s, t, 60)
            if ma60 is not None and float(s.adj_close[t]) < ma60 * 0.82:
                continue
            score = -r5 * 100.0 + (35.0 - rsi6) * 0.4 - max(0.0, vol_ratio - 1.0) * 5.0
            scored.append(
                {
                    "code": s.code,
                    "name": s.name,
                    "score": score,
                    "weight_hint": 1.0,
                    "reason": f"短期超跌低吸（5日{r5*100:+.1f}% · RSI6={rsi6:.0f} · 量比{vol_ratio:.2f}）",
                }
            )
        scored.sort(key=lambda x: x["score"], reverse=True)
        return regime, regime_note, scored

    if strategy_id == "turtle_breakout":
        scored = []
        for s in tradable_stocks:
            if t < 21:
                continue
            cl = float(s.adj_close[t])
            # 先快速校验收盘高于昨日最高价，直接过滤 90%+ 未创新高标的。
            prev_hi = s.adj_high[t - 1]
            if prev_hi is not None and cl <= prev_hi:
                continue
            highs20 = [s.adj_high[i] for i in range(t - 20, t) if s.adj_high[i] is not None]
            if len(highs20) < 16:
                continue
            donchian_hi = max(highs20)
            if cl <= donchian_hi:
                continue
            avg_v = _series_avg_volume(s, t, 20)
            if avg_v is None or avg_v <= 0.0:
                continue
            vol_ratio = s.volume[t] / avg_v
            if vol_ratio < 1.10:
                continue
            atr = _series_atr(s, t, 14)
            if atr is None or atr <= 0.0:
                continue
            breakout_pct = (cl / donchian_hi - 1.0) * 100.0
            atr_pct = (atr / cl) * 100.0
            # ATR 倒数等风险定权：波动越小配置权重越高。
            inv_risk = 1.0 / max(atr_pct, 1.2)
            scored.append(
                {
                    "code": s.code,
                    "name": s.name,
                    "score": breakout_pct + min(vol_ratio, 3.0) * 1.5 - atr_pct * 0.4,
                    "weight_hint": inv_risk,
                    "atr": atr,
                    "reason": f"突破20日新高 +{breakout_pct:.1f}%（量比{vol_ratio:.2f} · ATR等风险配权）",
                }
            )
        scored.sort(key=lambda x: x["score"], reverse=True)
        return regime, regime_note, scored

    # 6. multifactor_core：价值 + 质量 + 低波低换手 + 中期动量/短期反转四维截面合成
    has_pit_val = any(s.pe[t] is not None and s.pb[t] is not None for s in tradable_stocks)
    f_val: dict[str, float] = {}
    f_qual: dict[str, float] = {}
    f_lowvol: dict[str, float] = {}
    f_momrev: dict[str, float] = {}
    mf_meta: dict[str, tuple[_Series, float | None, float | None, float]] = {}
    for s in tradable_stocks:
        vol60 = _series_vol(s, t, 60)
        if vol60 is None:
            vol60 = _series_vol(s, t, 20)
        r60 = _series_return(s, t, 60)
        if r60 is None:
            r60 = _series_return(s, t, 20)
        r5 = _series_return(s, t, 5)
        if vol60 is None or r60 is None or r5 is None:
            continue
        turn20 = _series_avg_turnover(s, t, 20)
        turn_eff = turn20 if turn20 is not None else 1.5
        if has_pit_val:
            pe = s.pe[t]
            pb = s.pb[t]
            if pe is None or pb is None:
                continue
            if not (0.0 < pe < 120.0 and 0.0 < pb < 30.0):
                continue
            roe = s.roe[t] if s.roe[t] is not None else (pb / pe) * 100.0
            f_val[s.code] = -(0.6 * math.log(pe) + 0.4 * math.log(pb))
            f_qual[s.code] = roe
            f_lowvol[s.code] = -(0.65 * vol60 + 0.35 * math.log(max(turn_eff, 0.05)))
            f_momrev[s.code] = 0.65 * (r60 - r5) - 0.35 * r5
            mf_meta[s.code] = (s, pe, roe, vol60)
        else:
            f_lowvol[s.code] = -(0.65 * vol60 + 0.35 * math.log(max(turn_eff, 0.05)))
            f_momrev[s.code] = 0.65 * (r60 - r5) - 0.35 * r5
            mf_meta[s.code] = (s, None, None, vol60)
    zv = _zscore_map(f_val) if has_pit_val else {}
    zq = _zscore_map(f_qual) if has_pit_val else {}
    zl = _zscore_map(f_lowvol)
    zm = _zscore_map(f_momrev)
    scored = []
    for code, (s, pe, roe, vol60) in mf_meta.items():
        if has_pit_val and pe is not None and roe is not None:
            comp = 0.25 * zv[code] + 0.25 * zq[code] + 0.25 * zl[code] + 0.25 * zm[code]
            reason = f"四维多因子均衡（PE {pe:.1f} · ROE {roe:.1f}% · 日波{vol60*100:.1f}%）"
        else:
            comp = 0.50 * zl[code] + 0.50 * zm[code]
            reason = f"多因子价量合成（低波换手+动量反转 · 日波{vol60*100:.1f}%）"
        scored.append(
            {
                "code": code,
                "name": s.name,
                "score": comp,
                "weight_hint": 1.0,
                "reason": reason,
            }
        )
    scored.sort(key=lambda x: x["score"], reverse=True)
    return regime, regime_note, scored


def _can_fill_at_open(s: _Series, t: int, day: str, side: str) -> tuple[bool, str]:
    """核验 T+1 开盘是否满足 A 股可成交约束（非停牌、有量、未封一字涨跌停）。"""
    if not s.tradable[t] or s.volume[t] <= 0.0 or s.open[t] is None or s.adj_open[t] is None:
        return False, "停牌或无成交量顺延"
    raw_open = float(s.open[t])
    pc = s.prev_close[t]
    if pc is not None and pc > 0.0:
        limit_down, limit_up = market_feed.calc_price_limits(s.code, pc, is_st=s.is_st[t], day=day)
        if side == "buy" and limit_up is not None and raw_open >= limit_up - 1e-4:
            return False, "开盘触及涨停无法买入"
        if side == "sell" and limit_down is not None and raw_open <= limit_down + 1e-4:
            return False, "开盘触及跌停无法卖出"
    return True, ""


def _downsample_curve(points: list[dict], max_points: int = 240) -> list[dict]:
    if len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    out = [points[int(round(i * step))] for i in range(max_points - 1)]
    out.append(points[-1])
    return out


_BACKTEST_LOCK = threading.Lock()
_BACKTEST_CACHE: dict[tuple, dict] = {}


def _clone_backtest_result(bt: dict) -> dict:
    return {
        **bt,
        "params": dict(bt["params"]),
        "equity_curve": [dict(x) for x in bt["equity_curve"]],
        "recent_trades": [dict(x) for x in bt["recent_trades"]],
        "current_signals": [dict(x) for x in bt["current_signals"]],
    }


def run_portfolio_backtest(
    db,
    strategy_id: str,
    *,
    pool: str | None = None,
    params: dict | None = None,
    initial_cash: float = 1_000_000.0,
    lookback_days: int | None = None,
    end_date: str | None = None,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """运行严格零未来函数（T日收盘信号 -> T+1日开盘撮合、支持时点截止日 end_date 严格截断）的 A 股组合历史回测。"""
    if strategy_id not in STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略标识：{strategy_id}")
    spec = STRATEGY_BY_ID[strategy_id]
    eff_pool = "etf_core" if spec["asset_class"] == "etf" else (pool or spec["default_pool"])
    if eff_pool not in POOL_LABELS:
        raise ValueError(f"不支持的标的池：{eff_pool}")
    clean_params = normalize_strategy_params(strategy_id, params)
    if isinstance(initial_cash, bool) or not isinstance(initial_cash, (int, float)) or not math.isfinite(float(initial_cash)):
        raise ValueError("回测初始资金须为有限数字")
    init_cash = round(float(initial_cash), 2)
    if not (10_000.0 <= init_cash <= 100_000_000.0):
        raise ValueError("回测初始资金须在 1万–1亿元之间")

    clean_end_date: str | None = None
    if end_date is not None and str(end_date).strip():
        ed_txt = str(end_date).strip()[:10]
        try:
            if len(ed_txt) != 10 or date.fromisoformat(ed_txt).isoformat() != ed_txt:
                raise ValueError
        except ValueError as exc:
            raise ValueError("回测截止日期格式须为 YYYY-MM-DD") from exc
        clean_end_date = ed_txt

    feed = feed or market_feed.default_feed()
    panel = _resolve_panel(db, strategy_id, eff_pool, feed=feed)
    eff_n_days = bisect_right(panel.dates, clean_end_date) if clean_end_date is not None else len(panel.dates)
    warmup = 62 if eff_n_days >= 120 else max(22, eff_n_days // 4)
    if lookback_days is not None and type(lookback_days) is int and lookback_days >= 40:
        start_t = max(warmup, eff_n_days - lookback_days)
    else:
        start_t = warmup
    if eff_n_days - start_t < 15:
        raise ValueError("历史交易日不足，无法完成组合回测")

    end_day_key = panel.dates[eff_n_days - 1] if eff_n_days > 0 else ""
    bt_cache_key = (
        panel.panel_seq,
        end_day_key,
        strategy_id,
        eff_pool,
        tuple(sorted(clean_params.items())),
        init_cash,
        start_t,
        eff_n_days,
    )
    with _BACKTEST_LOCK:
        bt_hit = _BACKTEST_CACHE.get(bt_cache_key)
    if bt_hit is not None:
        return _clone_backtest_result(bt_hit)

    cash = init_cash
    positions: dict[str, dict] = {}
    # pending_sells: code -> reason; pending_trims: code -> (target_keep_val, reason); pending_buys: list[(code, target_val, reason, atr_opt)]
    pending_sells: dict[str, str] = {}
    pending_trims: dict[str, tuple[float, str]] = {}
    pending_buys: list[tuple[str, float, str, float | None]] = []

    regime = "risk_on"
    regime_note = "策略启动"
    last_rebal_t = -999
    max_pos = int(clean_params["max_positions"])
    rebal_days = int(clean_params["rebalance_days"])
    single_cap = float(clean_params["single_cap_pct"]) / 100.0
    stop_loss_ratio = float(clean_params["stop_loss_pct"]) / 100.0
    rank_buffer = int(round(max_pos * 1.8)) if strategy_id in ("low_vol_value", "multifactor_core") else max_pos

    bench_s = panel.series.get(panel.bench_code)
    bench_base = None
    for probe_t in range(start_t, eff_n_days):
        if bench_s is not None and bench_s.adj_close[probe_t] is not None and bench_s.adj_close[probe_t] > 0.0:
            bench_base = float(bench_s.adj_close[probe_t])
            break

    curve: list[dict] = []
    daily_rets: list[float] = []
    trades: list[dict] = []
    latest_ranked: list[dict] = []
    peak_eq = init_cash
    max_dd = 0.0
    prev_eq = init_cash
    total_traded_notional = 0.0
    win_closed = 0
    total_closed = 0
    gross_profit = 0.0
    gross_loss = 0.0
    slip = SLIPPAGE_BPS / 10_000.0

    for t in range(start_t, eff_n_days):
        day = panel.dates[t]
        signal_day = panel.dates[t - 1] if t > 0 else day

        # Step 1：第 t 日开盘按真实规则撮合 T-1 日排队委托（先卖后买）
        if pending_sells:
            still_sells: dict[str, str] = {}
            for code, reason in list(pending_sells.items()):
                pos = positions.get(code)
                if pos is None:
                    continue
                if pos["acquired_t"] >= t:
                    still_sells[code] = reason
                    continue
                s = panel.series.get(code)
                if s is None:
                    continue
                ok, _ = _can_fill_at_open(s, t, day, "sell")
                if not ok:
                    still_sells[code] = reason
                    continue
                adj_sell_p = float(s.adj_open[t]) * (1.0 - slip)
                raw_sell_p = float(s.open[t]) * (1.0 - slip)
                if adj_sell_p <= 0.0 or raw_sell_p <= 0.0:
                    still_sells[code] = reason
                    continue
                amount = round(pos["adj_units"] * adj_sell_p, 2)
                fee = workbench_v2.calc_trade_fee(code, "sell", amount)
                cash += amount - fee
                pnl = amount - fee - pos["cost_basis"]
                display_qty = max(1, int(round(amount / raw_sell_p)))
                total_traded_notional += amount
                total_closed += 1
                if pnl > 0.0:
                    win_closed += 1
                    gross_profit += pnl
                else:
                    gross_loss += abs(pnl)
                trades.append(
                    {
                        "trade_date": day,
                        "signal_date": signal_day,
                        "code": code,
                        "name": s.name,
                        "side": "sell",
                        "quantity": display_qty,
                        "price": round(raw_sell_p, 3 if s.is_etf else 2),
                        "fee": fee,
                        "pnl": round(pnl, 2),
                        "reason": reason,
                    }
                )
                del positions[code]
            pending_sells = still_sells

        if pending_trims:
            for code, (keep_val, reason) in list(pending_trims.items()):
                pos = positions.get(code)
                if pos is None or pos["acquired_t"] >= t:
                    continue
                s = panel.series.get(code)
                if s is None:
                    continue
                ok, _ = _can_fill_at_open(s, t, day, "sell")
                if not ok:
                    continue
                adj_sell_p = float(s.adj_open[t]) * (1.0 - slip)
                raw_sell_p = float(s.open[t]) * (1.0 - slip)
                if adj_sell_p <= 0.0 or raw_sell_p <= 0.0:
                    continue
                cur_val = pos["adj_units"] * adj_sell_p
                excess_val = cur_val - keep_val
                if excess_val <= raw_sell_p * 100.0:
                    continue
                sell_qty = _round_buy_qty(code, excess_val, raw_sell_p)
                if sell_qty <= 0:
                    continue
                sell_amount = round(min(cur_val, sell_qty * raw_sell_p), 2)
                frac = min(1.0, sell_amount / cur_val) if cur_val > 0.0 else 0.0
                if frac <= 0.0 or frac >= 0.999:
                    continue
                fee = workbench_v2.calc_trade_fee(code, "sell", sell_amount)
                cost_part = pos["cost_basis"] * frac
                pnl = sell_amount - fee - cost_part
                cash += sell_amount - fee
                pos["adj_units"] *= 1.0 - frac
                pos["cost_basis"] -= cost_part
                pos["qty"] = max(1, int(round((pos["adj_units"] * adj_sell_p) / raw_sell_p)))
                total_traded_notional += sell_amount
                total_closed += 1
                if pnl > 0.0:
                    win_closed += 1
                    gross_profit += pnl
                else:
                    gross_loss += abs(pnl)
                trades.append(
                    {
                        "trade_date": day,
                        "signal_date": signal_day,
                        "code": code,
                        "name": s.name,
                        "side": "sell",
                        "quantity": sell_qty,
                        "price": round(raw_sell_p, 3 if s.is_etf else 2),
                        "fee": fee,
                        "pnl": round(pnl, 2),
                        "reason": reason,
                    }
                )
            pending_trims = {}

        if pending_buys:
            for code, target_val, reason, atr_opt in pending_buys:
                if code not in positions and len(positions) >= max_pos:
                    continue
                if code in positions and strategy_id != "etf_rotation":
                    continue
                s = panel.series.get(code)
                if s is None:
                    continue
                ok, _ = _can_fill_at_open(s, t, day, "buy")
                if not ok:
                    continue
                # 用当日真实未复权开盘价做 A 股整手定仓（防止高复权因子老牌蓝筹被误判买不起 1 手），
                # 再换算为后复权份额 adj_units 连续盯市与结算，兼顾真实可买性与除权分红总收益。
                raw_exec_p = float(s.open[t]) * (1.0 + slip)
                adj_exec_p = float(s.adj_open[t]) * (1.0 + slip)
                if raw_exec_p <= 0.0 or adj_exec_p <= 0.0:
                    continue
                cur_eq_est = cash + sum(
                    p["adj_units"] * float(panel.series[c].adj_open[t] or panel.series[c].adj_close[t] or p["last_mark"])
                    for c, p in positions.items()
                    if c in panel.series
                )
                existing_val = positions[code]["adj_units"] * adj_exec_p if code in positions else 0.0
                cap_ratio = 1.0 if (strategy_id == "etf_rotation" and code == SAFE_HAVEN_ETF) else single_cap
                cap_budget = max(0.0, cur_eq_est * cap_ratio - existing_val)
                budget = min(target_val, cap_budget, cash * 0.996)
                qty = _round_buy_qty(code, budget, raw_exec_p)
                if qty <= 0:
                    continue
                amount = raw_exec_p * qty
                fee = workbench_v2.calc_trade_fee(code, "buy", amount)
                if amount + fee > cash:
                    qty = _round_buy_qty(code, max(0.0, cash - fee - 10.0), raw_exec_p)
                    if qty <= 0:
                        continue
                    amount = raw_exec_p * qty
                    fee = workbench_v2.calc_trade_fee(code, "buy", amount)
                if amount + fee > cash:
                    continue
                cash -= amount + fee
                adj_units = amount / adj_exec_p
                total_traded_notional += amount
                if code in positions:
                    old = positions[code]
                    prev_units = old["adj_units"]
                    new_units = prev_units + adj_units
                    old["avg_adj_cost"] = (old["avg_adj_cost"] * prev_units + adj_exec_p * adj_units) / new_units
                    old["adj_units"] = new_units
                    old["qty"] += qty
                    old["cost_basis"] += amount + fee
                    old["acquired_t"] = t
                else:
                    stop_p = adj_exec_p * (1.0 - stop_loss_ratio)
                    if atr_opt is not None and atr_opt > 0.0:
                        stop_p = max(stop_p, adj_exec_p - 2.0 * atr_opt)
                    positions[code] = {
                        "qty": qty,
                        "adj_units": adj_units,
                        "avg_adj_cost": adj_exec_p,
                        "cost_basis": amount + fee,
                        "acquired_t": t,
                        "opened_t": t,
                        "highest": adj_exec_p,
                        "last_mark": adj_exec_p,
                        "stop_price": stop_p,
                        "atr": atr_opt,
                    }
                trades.append(
                    {
                        "trade_date": day,
                        "signal_date": signal_day,
                        "code": code,
                        "name": s.name,
                        "side": "buy",
                        "quantity": qty,
                        "price": round(raw_exec_p, 3 if s.is_etf else 2),
                        "fee": fee,
                        "pnl": None,
                        "reason": reason,
                    }
                )
            pending_buys = []

        # Step 2：按第 t 日收盘价估值并更新净值曲线与最高价
        mv = 0.0
        for code, pos in positions.items():
            s = panel.series[code]
            mark_p = s.adj_close[t]
            if mark_p is not None and mark_p > 0.0:
                p_val = float(mark_p)
                pos["last_mark"] = p_val
                if p_val > pos["highest"]:
                    pos["highest"] = p_val
            else:
                p_val = float(pos["last_mark"])
            mv += pos["adj_units"] * p_val

        equity = cash + mv
        if equity > peak_eq:
            peak_eq = equity
        elif peak_eq > 0.0:
            dd = (peak_eq - equity) / peak_eq
            if dd > max_dd:
                max_dd = dd
        if t > start_t and prev_eq > 0.0:
            daily_rets.append(equity / prev_eq - 1.0)
        prev_eq = equity

        b_ret = 0.0
        if bench_s is not None and bench_base is not None:
            bc = bench_s.adj_close[t]
            if bc is not None and bc > 0.0:
                b_ret = (float(bc) / bench_base - 1.0) * 100.0
        curve.append(
            {
                "date": day,
                "strategy_return_pct": round((equity / init_cash - 1.0) * 100.0, 2),
                "benchmark_return_pct": round(b_ret, 2),
                "position_ratio_pct": round((mv / equity * 100.0) if equity > 0.0 else 0.0, 1),
            }
        )

        # 末日只计算最新一期信号预览，不再排队 T+1 成交。
        is_last_day = t == eff_n_days - 1
        if is_last_day:
            regime, regime_note, latest_ranked = _score_universe_at(panel, t, strategy_id, clean_params, prev_regime=regime)
            break

        # Step 3a：O(1) 评估大盘择时状态（非调仓日避免重复扫描全市场 381 只股票）
        prev_regime = regime
        next_regime, next_note = _evaluate_regime_at(panel, t, strategy_id, clean_params, prev_regime=regime)
        regime = next_regime
        regime_note = next_note
        regime_reentry = strategy_id == "rsrs_timing" and prev_regime == "risk_off" and regime == "risk_on"
        if regime == "risk_off" and strategy_id != "etf_rotation":
            for code in list(positions.keys()):
                if code not in pending_sells:
                    pending_sells[code] = regime_note
            continue

        # 3b. 持仓个股每日风控退出检查
        for code, pos in list(positions.items()):
            if code in pending_sells:
                continue
            s = panel.series[code]
            cl = s.adj_close[t]
            if cl is None or cl <= 0.0:
                continue
            cl_f = float(cl)
            held_days = t - pos["opened_t"]
            if code != SAFE_HAVEN_ETF and cl_f <= pos["avg_adj_cost"] * (1.0 - stop_loss_ratio):
                pending_sells[code] = f"触及 {clean_params['stop_loss_pct']:.0f}% 硬止损离场"
                continue
            if strategy_id == "turtle_breakout":
                lows10 = [s.adj_low[i] for i in range(max(0, t - 10), t) if s.adj_low[i] is not None]
                atr_val = pos.get("atr")
                if atr_val is None:
                    atr_val = _series_atr(s, t, 14)
                if atr_val is None:
                    atr_val = cl_f * 0.025
                if lows10 and cl_f < min(lows10):
                    pending_sells[code] = "跌破10日唐奇安低点止盈/离场"
                elif cl_f < pos["highest"] - 2.0 * atr_val:
                    pending_sells[code] = "回撤触及 2×ATR 移动止损"
            elif strategy_id == "short_reversal":
                ma10 = _series_ma(s, t, 10)
                if cl_f >= pos["avg_adj_cost"] * 1.06:
                    pending_sells[code] = "超跌反弹止盈 (+6%)"
                elif held_days >= 2 and ma10 is not None and cl_f >= ma10:
                    pending_sells[code] = "均值回归站上MA10止盈"
                elif held_days >= rebal_days:
                    pending_sells[code] = f"持满 {rebal_days} 个交易日轮换退出"

        # 3c. 仅在调仓日（或 RSRS 翻多立即回补 / 反转突破存在空余仓位时）执行全市场截面打分
        is_daily_entry = strategy_id in ("turtle_breakout", "short_reversal")
        active_count = len([c for c in positions if c not in pending_sells])
        if is_daily_entry:
            if active_count >= max_pos:
                continue
        elif not regime_reentry and (t - last_rebal_t) < rebal_days:
            continue
        if regime_reentry or (t - last_rebal_t) >= rebal_days:
            last_rebal_t = t

        regime, regime_note, ranked = _score_universe_at(panel, t, strategy_id, clean_params, prev_regime=regime)
        rank_pos = {item["code"]: idx + 1 for idx, item in enumerate(ranked)}
        if strategy_id == "etf_rotation":
            target_codes = {item["code"] for item in ranked}
            for code in list(positions.keys()):
                if code not in target_codes and code not in pending_sells:
                    pending_sells[code] = "ETF 动量轮动切出"
            total_w = sum(float(it.get("weight_hint", 1.0)) for it in ranked) or 1.0
            for item in ranked:
                code = item["code"]
                target_val = equity * (float(item.get("weight_hint", 1.0)) / total_w)
                if code in positions:
                    if code == SAFE_HAVEN_ETF and code not in pending_sells:
                        s_cur = panel.series[code]
                        cur_mark = float(s_cur.adj_close[t] or positions[code]["last_mark"])
                        cur_val = positions[code]["adj_units"] * cur_mark
                        if target_val - cur_val > equity * 0.08:
                            pending_buys.append((code, target_val - cur_val, item["reason"], None))
                        elif cur_val - target_val > equity * 0.08:
                            pending_trims[code] = (target_val, "国债ETF避险减仓释放风险仓位")
                    continue
                pending_buys.append((code, target_val, item["reason"], None))
        elif strategy_id in ("turtle_breakout", "short_reversal"):
            active_count = len([c for c in positions if c not in pending_sells])
            open_slots = max(0, max_pos - active_count)
            if open_slots > 0:
                picks = [it for it in ranked if it["code"] not in positions][:open_slots]
                w_sum = sum(float(it.get("weight_hint", 1.0)) for it in picks) or 1.0
                avail_for_slots = equity * (open_slots / max_pos)
                for item in picks:
                    target_val = avail_for_slots * (float(item.get("weight_hint", 1.0)) / w_sum)
                    pending_buys.append((item["code"], target_val, item["reason"], item.get("atr")))
        else:
            # 截面排名轮动 + 持仓缓冲带（降低无谓换手）
            for code in list(positions.keys()):
                if code in pending_sells:
                    continue
                rk = rank_pos.get(code)
                if rk is None or rk > rank_buffer:
                    pending_sells[code] = f"排名跌出前 {rank_buffer} 名轮出"
            kept_codes = [c for c in positions if c not in pending_sells]
            open_slots = max(0, max_pos - len(kept_codes))
            if open_slots > 0:
                picks = [it for it in ranked if it["code"] not in positions][:open_slots]
                slot_val = equity / max_pos
                for idx, item in enumerate(picks, start=1):
                    pending_buys.append((item["code"], slot_val, f"排名第 {rank_pos[item['code']]} · {item['reason']}", None))

    # 计算综合绩效指标
    trading_days = len(curve)
    total_ret = equity / init_cash - 1.0
    years = max(len(daily_rets), 1) / 242.0
    annual_ret = ((1.0 + total_ret) ** (1.0 / years) - 1.0) if total_ret > -0.99 else -0.99
    bench_ret_pct = curve[-1]["benchmark_return_pct"] if curve else 0.0
    excess_pct = round(total_ret * 100.0 - bench_ret_pct, 2)

    if len(daily_rets) >= 5:
        mean_r = sum(daily_rets) / len(daily_rets)
        std_r = math.sqrt(sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1))
        rf_daily = 0.02 / 242.0
        sharpe = ((mean_r - rf_daily) / std_r * math.sqrt(242.0)) if std_r > 1e-9 else 0.0
    else:
        sharpe = 0.0
    calmar = (annual_ret / max_dd) if max_dd > 1e-4 else 0.0
    win_rate = (win_closed / total_closed * 100.0) if total_closed > 0 else 0.0
    if total_closed > win_closed and gross_loss > 0.0:
        pl_ratio: float | None = (gross_profit / max(win_closed, 1)) / (gross_loss / (total_closed - win_closed))
    elif total_closed > 0 and gross_profit > 0.0 and gross_loss == 0.0:
        pl_ratio = None
    else:
        pl_ratio = 0.0
    avg_eq = (init_cash + equity) / 2.0
    annual_turnover = ((total_traded_notional / 2.0) / max(avg_eq, 1.0) / years * 100.0)

    # 格式化最新一期候选信号（便于前端一键跟单或预览）
    top_n = int(clean_params["max_positions"])
    latest_picks = latest_ranked[:top_n]
    w_sum = sum(float(it.get("weight_hint", 1.0)) for it in latest_picks) or 1.0
    last_idx = eff_n_days - 1
    current_signals = []
    for it in latest_picks:
        s = panel.series.get(it["code"])
        px = float(s.close[last_idx]) if (s is not None and 0 <= last_idx < len(s.close) and s.close[last_idx] is not None) else 0.0
        cap_pct = 100.0 if (strategy_id == "etf_rotation" and it["code"] == SAFE_HAVEN_ETF) else float(clean_params["single_cap_pct"])
        target_w = min(cap_pct, (float(it.get("weight_hint", 1.0)) / w_sum) * 100.0)
        current_signals.append(
            {
                "code": it["code"],
                "name": it["name"],
                "price": round(px, 3 if market_feed.is_etf_code(it["code"]) else 2),
                "target_weight_pct": round(target_w, 1),
                "reason": it["reason"],
            }
        )

    is_etf_strat = spec["asset_class"] == "etf" or eff_pool == "etf_core"
    covered_symbol_count = sum(
        1
        for s_obj in panel.series.values()
        if (s_obj.is_etf if is_etf_strat else not s_obj.is_etf)
        and _first_active_univ_index(s_obj) < eff_n_days
    )
    has_surv_bias = panel.universe_mode == "live_active_lookback"

    bt_result = {
        "strategy_id": strategy_id,
        "strategy_name": spec["name"],
        "pool": eff_pool,
        "pool_label": POOL_LABELS[eff_pool],
        "params": clean_params,
        "data_source": panel.data_source,
        "universe_mode": panel.universe_mode,
        "universe_label": panel.universe_label,
        "has_survivorship_bias": has_surv_bias,
        "universe_as_of": curve[-1]["date"],
        "covered_symbol_count": covered_symbol_count,
        "period_start": curve[0]["date"],
        "period_end": curve[-1]["date"],
        "trading_days": trading_days,
        "initial_cash": init_cash,
        "final_equity": round(equity, 2),
        "total_return_pct": round(total_ret * 100.0, 2),
        "annual_return_pct": round(annual_ret * 100.0, 2),
        "benchmark_return_pct": bench_ret_pct,
        "excess_return_pct": excess_pct,
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "sharpe_ratio": round(sharpe, 2),
        "calmar_ratio": round(calmar, 2),
        "win_rate_pct": round(win_rate, 1),
        "profit_loss_ratio": round(pl_ratio, 2) if pl_ratio is not None else None,
        "trade_count": len(trades),
        "closed_trades": total_closed,
        "annual_turnover_pct": round(annual_turnover, 1),
        "regime": regime,
        "regime_note": regime_note,
        "equity_curve": _downsample_curve(curve),
        "recent_trades": list(reversed(trades[-40:])),
        "current_signals": current_signals,
    }
    with _BACKTEST_LOCK:
        if len(_BACKTEST_CACHE) >= 128 and bt_cache_key not in _BACKTEST_CACHE:
            _BACKTEST_CACHE.clear()
        _BACKTEST_CACHE[bt_cache_key] = _clone_backtest_result(bt_result)
    return bt_result


def _strategy_showcase_metrics(db, *, feed: market_feed.MarketFeed) -> list[dict]:
    """返回 7 套内置策略的标准历史体检成绩单（30分钟进程内缓存，自动感知研究库挂载与版本变更）。"""
    probed = _probe_research_store(db)
    if probed is not None:
        scope = f"res:{probed[1]}:{id(feed)}"
    elif db_backend.is_postgres_conn(db):
        scope = f"pg_live:{db.dsn}:{id(feed)}"
    else:
        scope = f"mem_live:{id(feed)}"
    now_m = time.monotonic()
    with _SHOWCASE_LOCK:
        hit = _SHOWCASE_CACHE.get(scope)
        if hit is not None and now_m < hit[0]:
            return hit[1]

    # 预热公共研究面板与 ETF 面板后顺序回算，确保单线程内存友好且 < 1s 完成全部 7 套回测。
    cards: list[dict] = []
    for spec in STRATEGY_SPECS:
        bt = run_portfolio_backtest(db, spec["id"], pool=spec["default_pool"], feed=feed)
        cards.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "category": spec["category"],
                "category_tone": spec["category_tone"],
                "asset_class": spec["asset_class"],
                "default_pool": spec["default_pool"],
                "default_pool_label": POOL_LABELS[spec["default_pool"]],
                "tagline": spec["tagline"],
                "rules_summary": spec["rules_summary"],
                "default_params": dict(spec["default_params"]),
                "metrics": {
                    "period_start": bt["period_start"],
                    "period_end": bt["period_end"],
                    "trading_days": bt["trading_days"],
                    "data_source": bt["data_source"],
                    "universe_mode": bt["universe_mode"],
                    "universe_label": bt["universe_label"],
                    "has_survivorship_bias": bt["has_survivorship_bias"],
                    "covered_symbol_count": bt["covered_symbol_count"],
                    "total_return_pct": bt["total_return_pct"],
                    "annual_return_pct": bt["annual_return_pct"],
                    "benchmark_return_pct": bt["benchmark_return_pct"],
                    "excess_return_pct": bt["excess_return_pct"],
                    "max_drawdown_pct": bt["max_drawdown_pct"],
                    "sharpe_ratio": bt["sharpe_ratio"],
                    "win_rate_pct": bt["win_rate_pct"],
                    "trade_count": bt["trade_count"],
                    "regime": bt["regime"],
                    "regime_note": bt["regime_note"],
                },
                "current_signals": bt["current_signals"],
            }
        )
    with _SHOWCASE_LOCK:
        _cache_put(_SHOWCASE_CACHE, scope, cards, 1800.0, _SHOWCASE_CACHE_MAX)
    return cards


def _trading_sessions_between(dates: list[str], start_day: str, end_day: str) -> int:
    """基于行情面板交易日历精确统计 (start_day, end_day] 之间经过的交易日个数。"""
    if not start_day or not end_day or end_day <= start_day:
        return 0
    if dates and start_day >= dates[0]:
        return max(0, bisect_right(dates, end_day) - bisect_right(dates, start_day))
    if dates:
        pre_cal = max(0, (date.fromisoformat(dates[0]) - date.fromisoformat(start_day)).days)
        return max(0, int(round(pre_cal * 5.0 / 7.0)) + bisect_right(dates, end_day))
    cal_days = max(0, (date.fromisoformat(end_day) - date.fromisoformat(start_day)).days)
    return max(0, int(round(cal_days * 5.0 / 7.0)))


def _live_signals_for_bot(
    db,
    strategy_id: str,
    pool: str,
    params: dict,
    held_codes: list[str],
    *,
    prev_regime: str,
    feed: market_feed.MarketFeed,
) -> tuple[str, str, str, list[dict], dict[str, dict], float | None, _MarketPanel]:
    """结合实时行情与多日历史面板，计算指定自动策略舱在最新交易日的目标信号与现价映射。"""
    spec = STRATEGY_BY_ID[strategy_id]
    if spec["asset_class"] == "etf" or pool == "etf_core":
        panel = _load_etf_panel(feed, limit=250)
    else:
        panel = _load_live_stock_panel(feed, pool, extra_codes=held_codes, max_stocks=36, limit=250)

    t = len(panel.dates) - 1
    latest_date = panel.dates[t]
    regime, regime_note, ranked = _score_universe_at(panel, t, strategy_id, params, prev_regime=prev_regime)

    # 补充持仓与候选目标的实时最新盘口价
    need_quotes = list(
        dict.fromkeys([BENCHMARK_CODE, *held_codes, *(it["code"] for it in ranked[: max(12, int(params["max_positions"]) * 2)])])
    )
    quotes = feed.batch_quotes(need_quotes)
    bench_q = quotes.get(BENCHMARK_CODE)
    bench_close = float(bench_q["price"]) if (bench_q and bench_q.get("price")) else (
        float(panel.series[BENCHMARK_CODE].close[-1]) if BENCHMARK_CODE in panel.series and panel.series[BENCHMARK_CODE].close[-1] else None
    )
    return latest_date, regime, regime_note, ranked, quotes, bench_close, panel


def _bot_quote_price(code: str, quotes: dict[str, dict], fallback: float) -> tuple[float, bool, str, bool]:
    """返回 (现价, 是否可交易, 名称, 是否触及涨/跌停不可成交占位)。"""
    q = quotes.get(code)
    if q is not None and q.get("price") is not None and float(q["price"]) > 0.0:
        px = float(q["price"])
        trad = bool(q.get("tradable", True))
        name = str(q.get("name") or CORE_ETF_NAMES.get(code, code))
        return px, trad, name, bool(q.get("is_st", False))
    return fallback, False, CORE_ETF_NAMES.get(code, code), False


def _record_bot_order(
    db,
    bot_id: int,
    *,
    trade_date: str,
    signal_date: str,
    code: str,
    name: str,
    side: str,
    quantity: int,
    exec_price: float,
    amount: float,
    fee: float,
    status: str,
    realized_pnl: float | None,
    reason: str,
    stamp: str,
) -> None:
    db.execute(
        """
        INSERT INTO v2_quant_orders(
            bot_id, trade_date, signal_date, code, name, side, quantity,
            exec_price, amount, fee, status, realized_pnl, reason, created_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            bot_id,
            trade_date,
            signal_date,
            code,
            name,
            side,
            quantity,
            round(exec_price, 3 if market_feed.is_etf_code(code) else 2),
            round(amount, 2),
            round(fee, 2),
            status,
            round(realized_pnl, 2) if realized_pnl is not None else None,
            reason[:180],
            stamp,
        ),
    )


def _upsert_bot_nav(
    db,
    bot_id: int,
    *,
    day: str,
    equity: float,
    cash: float,
    market_value: float,
    initial_cash: float,
    bench_close: float | None,
    pos_count: int,
    regime_note: str,
) -> None:
    cash_r = round(cash, 2)
    mv_r = round(market_value, 2)
    eq_r = round(cash_r + mv_r, 2)
    first_nav = db.execute(
        "SELECT benchmark_close FROM v2_quant_nav WHERE bot_id = ? AND benchmark_close IS NOT NULL ORDER BY day ASC LIMIT 1",
        (bot_id,),
    ).fetchone()
    bench_base = float(first_nav["benchmark_close"]) if first_nav is not None else bench_close
    bench_ret = ((bench_close / bench_base - 1.0) * 100.0) if (bench_close and bench_base and bench_base > 0.0) else 0.0
    ret_pct = (eq_r / initial_cash - 1.0) * 100.0 if initial_cash > 0.0 else 0.0
    db.execute(
        """
        INSERT INTO v2_quant_nav(
            bot_id, day, equity, cash, market_value, return_pct,
            benchmark_close, benchmark_return_pct, position_count, regime_note
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(bot_id, day) DO UPDATE SET
            equity = excluded.equity,
            cash = excluded.cash,
            market_value = excluded.market_value,
            return_pct = excluded.return_pct,
            benchmark_close = excluded.benchmark_close,
            benchmark_return_pct = excluded.benchmark_return_pct,
            position_count = excluded.position_count,
            regime_note = excluded.regime_note
        """,
        (
            bot_id,
            day,
            eq_r,
            cash_r,
            mv_r,
            round(ret_pct, 2),
            round(bench_close, 4) if bench_close is not None else None,
            round(bench_ret, 2),
            pos_count,
            regime_note[:160],
        ),
    )


def create_bot(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """创建一个独立账本的自动量化模拟策略舱，并按当日真实行情完成初始建仓与建档。"""
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    if not isinstance(payload, dict):
        raise ValueError("创建参数须为 JSON 对象")
    strategy_id = str(payload.get("strategy_id", "")).strip()
    if strategy_id not in STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略：{strategy_id}")
    spec = STRATEGY_BY_ID[strategy_id]

    existing_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots").fetchone()[0])
    if existing_cnt >= MAX_BOTS_PER_USER:
        raise ValueError(f"每个账户最多同时维护 {MAX_BOTS_PER_USER} 个自动策略舱，请先删除不需要的策略")

    eff_pool = "etf_core" if spec["asset_class"] == "etf" else str(payload.get("pool") or spec["default_pool"]).strip()
    if eff_pool not in POOL_LABELS:
        raise ValueError(f"不支持的标的池：{eff_pool}")
    clean_params = normalize_strategy_params(strategy_id, payload.get("params"))

    raw_cash = payload.get("initial_cash", workbench_v2.DEFAULT_INITIAL_CASH)
    if isinstance(raw_cash, bool) or not isinstance(raw_cash, (int, float)) or not math.isfinite(float(raw_cash)):
        raise ValueError("初始资金须为有效数字")
    initial_cash = round(float(raw_cash), 2)
    if not (workbench_v2.MIN_INITIAL_CASH <= initial_cash <= workbench_v2.MAX_INITIAL_CASH):
        raise ValueError("初始资金须在 1 万元至 1 亿元之间")

    raw_name = str(payload.get("name") or "").strip()
    bot_name = raw_name[:32] if raw_name else f"{spec['name']} · #{existing_cnt + 1}"

    latest_date, regime, regime_note, ranked, quotes, bench_close, _panel = _live_signals_for_bot(
        db, strategy_id, eff_pool, clean_params, [], prev_regime="risk_on", feed=feed
    )
    stamp = _now_iso(feed)
    is_pg = db_backend.is_postgres_conn(db)

    cash = initial_cash
    max_pos = int(clean_params["max_positions"])
    single_cap = float(clean_params["single_cap_pct"]) / 100.0
    stop_ratio = float(clean_params["stop_loss_pct"]) / 100.0

    with db_backend.transaction(db):
        if is_pg:
            bot_id = int(
                db.execute(
                    """
                    INSERT INTO v2_quant_bots(
                        name, strategy_id, status, pool, initial_cash, cash, params_json,
                        started_date, last_run_date, last_rebalance_date, last_synced_at,
                        regime_state, regime_note, realized_pnl, peak_equity, max_drawdown_pct,
                        total_trades, win_trades, closed_trades, created_at
                    )
                    VALUES(?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, 0.0, 0, 0, 0, ?)
                    RETURNING id
                    """,
                    (
                        bot_name, strategy_id, eff_pool, initial_cash, cash,
                        json.dumps(clean_params, ensure_ascii=False),
                        latest_date, latest_date, latest_date, stamp,
                        regime, regime_note, initial_cash, stamp,
                    ),
                ).fetchone()[0]
            )
        else:
            cur = db.execute(
                """
                INSERT INTO v2_quant_bots(
                    name, strategy_id, status, pool, initial_cash, cash, params_json,
                    started_date, last_run_date, last_rebalance_date, last_synced_at,
                    regime_state, regime_note, realized_pnl, peak_equity, max_drawdown_pct,
                    total_trades, win_trades, closed_trades, created_at
                )
                VALUES(?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, 0.0, 0, 0, 0, ?)
                """,
                (
                    bot_name, strategy_id, eff_pool, initial_cash, cash,
                    json.dumps(clean_params, ensure_ascii=False),
                    latest_date, latest_date, latest_date, stamp,
                    regime, regime_note, initial_cash, stamp,
                ),
            )
            bot_id = int(cur.lastrowid)

        filled_count = 0
        mv = 0.0
        pos_count = 0
        if regime != "risk_off" and ranked:
            picks = ranked[:max_pos]
            w_sum = sum(float(it.get("weight_hint", 1.0)) for it in picks) or 1.0
            for idx, item in enumerate(picks, start=1):
                code = item["code"]
                px, trad, name, _ = _bot_quote_price(code, quotes, 0.0)
                if px <= 0.0 or not trad:
                    continue
                q = quotes.get(code, {})
                limit_up = q.get("limit_up")
                if limit_up is not None and px >= float(limit_up) - 1e-4:
                    _record_bot_order(
                        db, bot_id, trade_date=latest_date, signal_date=latest_date,
                        code=code, name=name, side="buy", quantity=0, exec_price=px,
                        amount=0.0, fee=0.0, status="skipped", realized_pnl=None,
                        reason=f"初始建仓触及涨停跳过（{item['reason']}）", stamp=stamp,
                    )
                    continue
                cap_ratio = 1.0 if (strategy_id == "etf_rotation" and code == SAFE_HAVEN_ETF) else single_cap
                target_val = min(initial_cash * (float(item.get("weight_hint", 1.0)) / w_sum), initial_cash * cap_ratio, cash * 0.996)
                qty = _round_buy_qty(code, target_val, px)
                if qty <= 0:
                    continue
                amount = px * qty
                fee = workbench_v2.calc_trade_fee(code, "buy", amount)
                if amount + fee > cash:
                    qty = _round_buy_qty(code, max(0.0, cash - fee - 10.0), px)
                    if qty <= 0:
                        continue
                    amount = px * qty
                    fee = workbench_v2.calc_trade_fee(code, "buy", amount)
                if amount + fee > cash:
                    continue
                cash -= amount + fee
                mv += amount
                pos_count += 1
                filled_count += 1
                # 买入手续费计入持仓均价成本，使已实现盈亏与现金账本完全闭环。
                q_day = str(q.get("trade_date") or "")
                buy_day = q_day if (len(q_day) == 10 and q_day > latest_date) else latest_date
                avg_cost_incl_fee = (amount + fee) / qty
                stop_p = round(px * (1.0 - stop_ratio), 3 if market_feed.is_etf_code(code) else 2)
                reason = f"初始建仓（第 {idx} 名）· {item['reason']}"
                db.execute(
                    """
                    INSERT INTO v2_quant_positions(
                        bot_id, code, name, quantity, avg_cost, opened_date, last_buy_date,
                        highest_price, stop_price, entry_reason
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (bot_id, code, name, qty, avg_cost_incl_fee, buy_day, buy_day, px, stop_p, reason[:180]),
                )
                _record_bot_order(
                    db, bot_id, trade_date=buy_day, signal_date=latest_date,
                    code=code, name=name, side="buy", quantity=qty, exec_price=px,
                    amount=amount, fee=fee, status="filled", realized_pnl=None,
                    reason=reason, stamp=stamp,
                )

        cash_r = round(cash, 2)
        mv_r = round(mv, 2)
        equity = round(cash_r + mv_r, 2)
        peak_eq = max(initial_cash, equity)
        max_dd = round(max(0.0, (peak_eq - equity) / peak_eq * 100.0), 2)
        db.execute(
            """
            UPDATE v2_quant_bots
            SET cash = ?, peak_equity = ?, max_drawdown_pct = ?, total_trades = ?
            WHERE id = ?
            """,
            (cash_r, round(peak_eq, 2), max_dd, filled_count, bot_id),
        )
        _upsert_bot_nav(
            db, bot_id, day=latest_date, equity=equity, cash=cash_r, market_value=mv_r,
            initial_cash=initial_cash, bench_close=bench_close, pos_count=pos_count, regime_note=regime_note,
        )

    return get_bot_detail(db, bot_id, feed=feed)


def sync_bot(db, bot_id: int, *, force_rebalance: bool = False, feed: market_feed.MarketFeed | None = None) -> dict:
    """将指定自动策略舱推进至最新交易日：自动核验风控止损、择时避险、T+1 卖出与目标调仓买入。"""
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    meta_row = db.execute("SELECT * FROM v2_quant_bots WHERE id = ?", (int(bot_id),)).fetchone()
    if meta_row is None:
        raise KeyError(f"未找到自动策略舱 #{bot_id}")

    strategy_id = str(meta_row["strategy_id"])
    pool = str(meta_row["pool"])
    params = normalize_strategy_params(strategy_id, json.loads(str(meta_row["params_json"])))
    prev_regime = str(meta_row["regime_state"] or "risk_on")
    held_codes = [
        str(r["code"])
        for r in db.execute("SELECT code FROM v2_quant_positions WHERE bot_id = ?", (int(bot_id),)).fetchall()
    ]

    # 网络行情、截面打分与分红除权事件预取均在事务锁外完成，避免持锁阻塞数据库连接池。
    latest_date, regime, regime_note, ranked, quotes, bench_close, panel = _live_signals_for_bot(
        db, strategy_id, pool, params, held_codes, prev_regime=prev_regime, feed=feed
    )
    corp_actions_map = workbench_v2.prefetch_corporate_actions(held_codes, feed=feed)
    stamp = _now_iso(feed)
    t_latest = len(panel.dates) - 1
    is_pg = db_backend.is_postgres_conn(db)

    stop_ratio = float(params["stop_loss_pct"]) / 100.0
    max_pos = int(params["max_positions"])
    rebal_days = int(params["rebalance_days"])
    single_cap = float(params["single_cap_pct"]) / 100.0
    rank_buffer = int(round(max_pos * 1.8)) if strategy_id in ("low_vol_value", "multifactor_core") else max_pos
    bot_name_for_notify = ""
    new_trade_lines: list[str] = []

    with db_backend.transaction(db):
        # 写事务内对策略舱行加 FOR UPDATE 锁并重读最新持仓与现金，杜绝并发双击/定时任务叠加重复下单。
        lock_sql = "SELECT * FROM v2_quant_bots WHERE id = ? FOR UPDATE" if is_pg else "SELECT * FROM v2_quant_bots WHERE id = ?"
        row = db.execute(lock_sql, (int(bot_id),)).fetchone()
        if row is None:
            raise KeyError(f"未找到自动策略舱 #{bot_id}")

        bot_name_for_notify = str(row["name"])
        status = str(row["status"])
        initial_cash = float(row["initial_cash"])
        cash = float(row["cash"])
        last_run_date = str(row["last_run_date"] or "")
        last_rebal_date = str(row["last_rebalance_date"] or row["started_date"])
        locked_prev_regime = str(row["regime_state"] or "risk_on")
        realized_pnl_total = float(row["realized_pnl"])
        peak_eq = float(row["peak_equity"])
        max_dd = float(row["max_drawdown_pct"])
        total_trades = int(row["total_trades"])
        win_trades = int(row["win_trades"])
        closed_trades = int(row["closed_trades"])

        pos_rows = db.execute("SELECT * FROM v2_quant_positions WHERE bot_id = ?", (int(bot_id),)).fetchall()
        positions = {
            str(r["code"]): {
                "code": str(r["code"]),
                "name": str(r["name"]),
                "quantity": int(r["quantity"]),
                "avg_cost": float(r["avg_cost"]),
                "opened_date": str(r["opened_date"]),
                "last_buy_date": str(r["last_buy_date"]),
                "highest_price": float(r["highest_price"]),
                "stop_price": float(r["stop_price"]) if r["stop_price"] is not None else None,
                "entry_reason": str(r["entry_reason"]),
            }
            for r in pos_rows
        }
        if corp_actions_map and positions:
            cash = workbench_v2.apply_quant_bot_corporate_actions_locked(
                db,
                int(bot_id),
                positions,
                cash,
                latest_date,
                actions_by_code=corp_actions_map,
                stamp=stamp,
                quotes=quotes,
            )

        # 同交易日幂等：若当日已完成过自动同步且非手动强制调仓，仅刷新盯市净值，不重复发单。
        already_ran_today = last_run_date == latest_date
        sessions_since_rebal = _trading_sessions_between(panel.dates, last_rebal_date, latest_date)
        regime_reentry = strategy_id == "rsrs_timing" and locked_prev_regime == "risk_off" and regime == "risk_on"
        rebal_due = (
            force_rebalance
            or regime_reentry
            or sessions_since_rebal >= rebal_days
            or strategy_id in ("turtle_breakout", "short_reversal")
        )
        new_rebal_date = last_rebal_date

        if status == "active" and (not already_ran_today or force_rebalance):
            sells_to_run: dict[str, str] = {}
            rank_pos = {it["code"]: idx + 1 for idx, it in enumerate(ranked)}
            target_etf_map = {it["code"]: it for it in ranked} if strategy_id == "etf_rotation" else {}

            for code, pos in list(positions.items()):
                px, trad, _, _ = _bot_quote_price(code, quotes, pos["avg_cost"])
                if px > pos["highest_price"]:
                    pos["highest_price"] = px
                s_hist = panel.series.get(code)
                if regime == "risk_off" and strategy_id != "etf_rotation":
                    sells_to_run[code] = regime_note
                elif code != SAFE_HAVEN_ETF and px <= pos["avg_cost"] * (1.0 - stop_ratio):
                    sells_to_run[code] = f"触及 {params['stop_loss_pct']:.0f}% 硬止损离场"
                elif strategy_id == "short_reversal":
                    held_sessions = _trading_sessions_between(panel.dates, pos["opened_date"], latest_date)
                    ma10 = _series_ma(s_hist, t_latest, 10) if s_hist is not None else None
                    if px >= pos["avg_cost"] * 1.06:
                        sells_to_run[code] = "超跌反弹止盈 (+6%)"
                    elif held_sessions >= 2 and ma10 is not None and px >= ma10:
                        sells_to_run[code] = "均值回归站上MA10止盈"
                    elif held_sessions >= rebal_days:
                        sells_to_run[code] = f"持满 {rebal_days} 个交易日短线轮换退出"
                elif strategy_id == "turtle_breakout":
                    lows10 = (
                        [s_hist.adj_low[i] for i in range(max(0, t_latest - 10), t_latest) if s_hist.adj_low[i] is not None]
                        if s_hist is not None
                        else []
                    )
                    atr14 = _series_atr(s_hist, t_latest, 14) if s_hist is not None else None
                    if lows10 and px < min(lows10):
                        sells_to_run[code] = "跌破10日唐奇安低点止盈/离场"
                    elif atr14 is not None and px < pos["highest_price"] - 2.0 * atr14:
                        sells_to_run[code] = "回撤触及 2×ATR 海龟移动止损"
                    elif atr14 is None and px <= pos["highest_price"] * (1.0 - min(0.12, stop_ratio)):
                        sells_to_run[code] = "高点回撤触及海龟移动止盈/止损"
                elif rebal_due:
                    if strategy_id == "etf_rotation":
                        if code not in target_etf_map:
                            sells_to_run[code] = "ETF 动量轮动切出"
                    else:
                        rk = rank_pos.get(code)
                        if rk is None or rk > rank_buffer:
                            sells_to_run[code] = f"定期调仓：综合排名跌出前 {rank_buffer} 名"

            # 先执行可卖标的（严格遵守 T+1 与跌停拦截）
            for code, reason in sells_to_run.items():
                pos = positions[code]
                px, trad, name, _is_st = _bot_quote_price(code, quotes, pos["avg_cost"])
                if pos["last_buy_date"] >= latest_date:
                    _record_bot_order(
                        db, int(bot_id), trade_date=latest_date, signal_date=latest_date,
                        code=code, name=name, side="sell", quantity=pos["quantity"],
                        exec_price=px, amount=px * pos["quantity"], fee=0.0, status="skipped",
                        realized_pnl=None, reason=f"T+1 锁仓顺延至次日卖出（原计划：{reason}）", stamp=stamp,
                    )
                    continue
                if not trad or px <= 0.0:
                    _record_bot_order(
                        db, int(bot_id), trade_date=latest_date, signal_date=latest_date,
                        code=code, name=name, side="sell", quantity=pos["quantity"],
                        exec_price=px, amount=0.0, fee=0.0, status="skipped",
                        realized_pnl=None, reason=f"停牌或无有效报价顺延（{reason}）", stamp=stamp,
                    )
                    continue
                q = quotes.get(code, {})
                limit_dn = q.get("limit_down")
                if limit_dn is not None and px <= float(limit_dn) + 1e-4:
                    _record_bot_order(
                        db, int(bot_id), trade_date=latest_date, signal_date=latest_date,
                        code=code, name=name, side="sell", quantity=pos["quantity"],
                        exec_price=px, amount=0.0, fee=0.0, status="skipped",
                        realized_pnl=None, reason=f"触及跌停无法卖出顺延（{reason}）", stamp=stamp,
                    )
                    continue

                qty = pos["quantity"]
                amount = round(px * qty, 2)
                fee = workbench_v2.calc_trade_fee(code, "sell", amount)
                cash += amount - fee
                pnl = (px - pos["avg_cost"]) * qty - fee
                realized_pnl_total += pnl
                total_trades += 1
                closed_trades += 1
                if pnl > 0.0:
                    win_trades += 1
                db.execute("DELETE FROM v2_quant_positions WHERE bot_id = ? AND code = ?", (int(bot_id), code))
                del positions[code]
                _record_bot_order(
                    db, int(bot_id), trade_date=latest_date, signal_date=latest_date,
                    code=code, name=name, side="sell", quantity=qty, exec_price=px,
                    amount=amount, fee=fee, status="filled", realized_pnl=pnl,
                    reason=reason, stamp=stamp,
                )
                px_d = 3 if market_feed.is_etf_code(code) else 2
                new_trade_lines.append(
                    f"卖出 {name}({code}) {qty}股 @ {px:.{px_d}f}（盈亏 {pnl:+.2f}元 · {reason}）"
                )

            # ETF 轮动：若国债ETF当前持仓权重高于目标权重（例如风险ETF转强需释放仓位），先减仓至目标权重。
            if strategy_id == "etf_rotation" and rebal_due and SAFE_HAVEN_ETF in positions and SAFE_HAVEN_ETF in target_etf_map:
                sh_pos = positions[SAFE_HAVEN_ETF]
                sh_px, sh_trad, sh_name, _ = _bot_quote_price(SAFE_HAVEN_ETF, quotes, sh_pos["avg_cost"])
                cur_mv_pre = sum(
                    p["quantity"] * _bot_quote_price(c, quotes, p["avg_cost"])[0]
                    for c, p in positions.items()
                )
                cur_eq_pre = cash + cur_mv_pre
                total_w_etf = sum(float(it.get("weight_hint", 1.0)) for it in ranked) or 1.0
                target_sh_val = cur_eq_pre * (float(target_etf_map[SAFE_HAVEN_ETF].get("weight_hint", 1.0)) / total_w_etf)
                cur_sh_val = sh_pos["quantity"] * sh_px
                if sh_trad and sh_px > 0.0 and sh_pos["last_buy_date"] < latest_date and (cur_sh_val - target_sh_val) > cur_eq_pre * 0.08:
                    trim_qty = _round_buy_qty(SAFE_HAVEN_ETF, cur_sh_val - target_sh_val, sh_px)
                    if 0 < trim_qty < sh_pos["quantity"]:
                        trim_amt = round(sh_px * trim_qty, 2)
                        trim_fee = workbench_v2.calc_trade_fee(SAFE_HAVEN_ETF, "sell", trim_amt)
                        cash += trim_amt - trim_fee
                        trim_pnl = (sh_px - sh_pos["avg_cost"]) * trim_qty - trim_fee
                        realized_pnl_total += trim_pnl
                        total_trades += 1
                        closed_trades += 1
                        if trim_pnl > 0.0:
                            win_trades += 1
                        sh_pos["quantity"] -= trim_qty
                        db.execute(
                            "UPDATE v2_quant_positions SET quantity = ? WHERE bot_id = ? AND code = ?",
                            (sh_pos["quantity"], int(bot_id), SAFE_HAVEN_ETF),
                        )
                        _record_bot_order(
                            db, int(bot_id), trade_date=latest_date, signal_date=latest_date,
                            code=SAFE_HAVEN_ETF, name=sh_name, side="sell", quantity=trim_qty, exec_price=sh_px,
                            amount=trim_amt, fee=trim_fee, status="filled", realized_pnl=trim_pnl,
                            reason="国债ETF避险减仓释放风险仓位", stamp=stamp,
                        )
                        new_trade_lines.append(
                            f"减仓 {sh_name}({SAFE_HAVEN_ETF}) {trim_qty}股 @ {sh_px:.3f}（释放风险仓位）"
                        )

            # 再执行目标买入
            if (regime != "risk_off" or strategy_id == "etf_rotation") and rebal_due and ranked:
                new_rebal_date = latest_date
                cur_mv = sum(
                    p["quantity"] * _bot_quote_price(c, quotes, p["avg_cost"])[0]
                    for c, p in positions.items()
                )
                cur_eq = cash + cur_mv

                buy_candidates: list[tuple[dict, float]] = []
                if strategy_id == "etf_rotation":
                    total_w_etf = sum(float(it.get("weight_hint", 1.0)) for it in ranked) or 1.0
                    for item in ranked:
                        code = item["code"]
                        target_val = cur_eq * (float(item.get("weight_hint", 1.0)) / total_w_etf)
                        if code in positions:
                            if code == SAFE_HAVEN_ETF:
                                sh_px, _, _, _ = _bot_quote_price(code, quotes, positions[code]["avg_cost"])
                                cur_sh_val = positions[code]["quantity"] * sh_px
                                if target_val - cur_sh_val > cur_eq * 0.08:
                                    buy_candidates.append((item, target_val - cur_sh_val))
                            continue
                        if len(positions) + len([c for c, _ in buy_candidates if c["code"] not in positions]) >= max_pos:
                            continue
                        buy_candidates.append((item, target_val))
                else:
                    open_slots = max(0, max_pos - len(positions))
                    if open_slots > 0:
                        picks = [it for it in ranked if it["code"] not in positions][:open_slots]
                        w_sum = sum(float(it.get("weight_hint", 1.0)) for it in picks) or 1.0
                        for item in picks:
                            t_val = (cur_eq * (open_slots / max_pos)) * (float(item.get("weight_hint", 1.0)) / w_sum)
                            buy_candidates.append((item, t_val))

                for item, raw_target_val in buy_candidates:
                    code = item["code"]
                    px, trad, name, _ = _bot_quote_price(code, quotes, 0.0)
                    if not trad or px <= 0.0:
                        continue
                    q = quotes.get(code, {})
                    limit_up = q.get("limit_up")
                    if limit_up is not None and px >= float(limit_up) - 1e-4:
                        _record_bot_order(
                            db, int(bot_id), trade_date=latest_date, signal_date=latest_date,
                            code=code, name=name, side="buy", quantity=0, exec_price=px,
                            amount=0.0, fee=0.0, status="skipped", realized_pnl=None,
                            reason=f"触及涨停跳过买入（{item['reason']}）", stamp=stamp,
                        )
                        continue
                    cap_ratio = 1.0 if (strategy_id == "etf_rotation" and code == SAFE_HAVEN_ETF) else single_cap
                    existing_val = positions[code]["quantity"] * px if code in positions else 0.0
                    target_val = min(raw_target_val, max(0.0, cur_eq * cap_ratio - existing_val), cash * 0.996)
                    qty = _round_buy_qty(code, target_val, px)
                    if qty <= 0:
                        continue
                    amount = px * qty
                    fee = workbench_v2.calc_trade_fee(code, "buy", amount)
                    if amount + fee > cash:
                        qty = _round_buy_qty(code, max(0.0, cash - fee - 10.0), px)
                        if qty <= 0:
                            continue
                        amount = px * qty
                        fee = workbench_v2.calc_trade_fee(code, "buy", amount)
                    if amount + fee > cash:
                        continue
                    cash -= amount + fee
                    total_trades += 1
                    q_day = str(q.get("trade_date") or "")
                    buy_day = q_day if (len(q_day) == 10 and q_day > latest_date) else latest_date
                    stop_p = round(px * (1.0 - stop_ratio), 3 if market_feed.is_etf_code(code) else 2)
                    reason = f"自动调仓买入 · {item['reason']}"
                    if code in positions:
                        old = positions[code]
                        new_qty = old["quantity"] + qty
                        new_avg = (old["avg_cost"] * old["quantity"] + amount + fee) / new_qty
                        old["quantity"] = new_qty
                        old["avg_cost"] = new_avg
                        old["last_buy_date"] = max(str(old["last_buy_date"]), buy_day)
                        old["highest_price"] = max(old["highest_price"], px)
                        db.execute(
                            """
                            UPDATE v2_quant_positions
                            SET quantity = ?, avg_cost = ?, last_buy_date = ?, highest_price = ?
                            WHERE bot_id = ? AND code = ?
                            """,
                            (new_qty, new_avg, old["last_buy_date"], old["highest_price"], int(bot_id), code),
                        )
                    else:
                        avg_cost_incl_fee = (amount + fee) / qty
                        positions[code] = {
                            "code": code,
                            "name": name,
                            "quantity": qty,
                            "avg_cost": avg_cost_incl_fee,
                            "opened_date": buy_day,
                            "last_buy_date": buy_day,
                            "highest_price": px,
                            "stop_price": stop_p,
                            "entry_reason": reason[:180],
                        }
                        db.execute(
                            """
                            INSERT INTO v2_quant_positions(
                                bot_id, code, name, quantity, avg_cost, opened_date, last_buy_date,
                                highest_price, stop_price, entry_reason
                            )
                            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (int(bot_id), code, name, qty, avg_cost_incl_fee, buy_day, buy_day, px, stop_p, reason[:180]),
                        )
                    _record_bot_order(
                        db, int(bot_id), trade_date=buy_day, signal_date=latest_date,
                        code=code, name=name, side="buy", quantity=qty, exec_price=px,
                        amount=amount, fee=fee, status="filled", realized_pnl=None,
                        reason=reason, stamp=stamp,
                    )
                    px_d = 3 if market_feed.is_etf_code(code) else 2
                    new_trade_lines.append(
                        f"买入 {name}({code}) {qty}股 @ {px:.{px_d}f}（{item['reason']}）"
                    )

        # 更新持仓最高价并写入当日最新净值
        mv = 0.0
        for code, pos in positions.items():
            px, _, _, _ = _bot_quote_price(code, quotes, pos["avg_cost"])
            if px > pos["highest_price"]:
                pos["highest_price"] = px
                db.execute(
                    "UPDATE v2_quant_positions SET highest_price = ? WHERE bot_id = ? AND code = ?",
                    (px, int(bot_id), code),
                )
            mv += pos["quantity"] * px

        cash_r = round(cash, 2)
        mv_r = round(mv, 2)
        equity = round(cash_r + mv_r, 2)
        if equity > peak_eq:
            peak_eq = equity
        if peak_eq > 0.0:
            max_dd = max(max_dd, round((peak_eq - equity) / peak_eq * 100.0, 2))

        db.execute(
            """
            UPDATE v2_quant_bots
            SET cash = ?, last_run_date = ?, last_rebalance_date = ?, last_synced_at = ?,
                regime_state = ?, regime_note = ?, realized_pnl = ?, peak_equity = ?,
                max_drawdown_pct = ?, total_trades = ?, win_trades = ?, closed_trades = ?
            WHERE id = ?
            """,
            (
                cash_r, latest_date, new_rebal_date, stamp,
                regime, regime_note, round(realized_pnl_total, 2), round(peak_eq, 2),
                round(max_dd, 2), total_trades, win_trades, closed_trades, int(bot_id),
            ),
        )
        _upsert_bot_nav(
            db, int(bot_id), day=latest_date, equity=equity, cash=cash_r, market_value=mv_r,
            initial_cash=initial_cash, bench_close=bench_close, pos_count=len(positions), regime_note=regime_note,
        )

    if new_trade_lines:
        workbench_v2.notify_quant_bot_trades(
            db, int(bot_id), bot_name_for_notify, latest_date, new_trade_lines, feed=feed
        )
    return get_bot_detail(db, int(bot_id), feed=feed)


def update_bot_status(db, bot_id: int, status: str, *, feed: market_feed.MarketFeed | None = None) -> dict:
    if status not in ("active", "paused"):
        raise ValueError("策略舱状态仅支持 active 或 paused")
    workbench_v2.ensure_v2_schema(db, feed=feed)
    with db_backend.transaction(db):
        row = db.execute("SELECT id FROM v2_quant_bots WHERE id = ?", (int(bot_id),)).fetchone()
        if row is None:
            raise KeyError(f"未找到自动策略舱 #{bot_id}")
        db.execute("UPDATE v2_quant_bots SET status = ? WHERE id = ?", (status, int(bot_id)))
    return get_bot_detail(db, int(bot_id), feed=feed)


def delete_bot(db, bot_id: int, *, feed: market_feed.MarketFeed | None = None) -> dict:
    workbench_v2.ensure_v2_schema(db, feed=feed)
    with db_backend.transaction(db):
        row = db.execute("SELECT id FROM v2_quant_bots WHERE id = ?", (int(bot_id),)).fetchone()
        if row is None:
            raise KeyError(f"未找到自动策略舱 #{bot_id}")
        db.execute("DELETE FROM v2_quant_positions WHERE bot_id = ?", (int(bot_id),))
        db.execute("DELETE FROM v2_quant_orders WHERE bot_id = ?", (int(bot_id),))
        db.execute("DELETE FROM v2_quant_nav WHERE bot_id = ?", (int(bot_id),))
        db.execute("DELETE FROM v2_corp_actions_applied WHERE scope_key = ?", (f"bot:{int(bot_id)}",))
        db.execute("DELETE FROM v2_quant_bots WHERE id = ?", (int(bot_id),))
    return {"ok": True, "deleted_id": int(bot_id)}


def _index_closes(feed: market_feed.MarketFeed) -> dict[str, float]:
    """模拟收益只用指数日线。策略信号和历史净值表内的 ETF 报价仍按原口径保存。"""
    try:
        bars = feed.benchmark_bars(limit=1000)
    except market_feed.MarketDataError:
        return {}
    return {
        bar["date"]: bar["close"] for bar in bars
        if bar["close"] is not None and math.isfinite(bar["close"]) and bar["close"] > 0
    }


def _index_returns(days: list[str], closes: dict[str, float]) -> list[float | None]:
    if not days or days[0] not in closes:
        return [None] * len(days)
    base = closes[days[0]]
    return [round((closes[d] / base - 1) * 100, 2) if d in closes else None for d in days]


def get_manual_performance(db, *, feed: market_feed.MarketFeed) -> dict:
    account = workbench_v2.get_account_overview(db, feed=feed)
    curve = account["equity_curve"]
    returns = _index_returns([p["date"] for p in curve], _index_closes(feed))
    for p, value in zip(curve, returns, strict=True):
        p["benchmark_return_pct"] = value
    account["benchmark_code"] = SIMULATION_INDEX
    return account


def _format_bot_row(
    db,
    row,
    quotes: dict[str, dict],
    *,
    index_closes: dict[str, float],
    include_orders: bool = False,
    pos_rows: list | None = None,
    nav_rows: list | None = None,
    order_rows: list | None = None,
) -> dict:
    bot_id = int(row["id"])
    strategy_id = str(row["strategy_id"])
    spec = STRATEGY_BY_ID.get(strategy_id, {"name": strategy_id, "category": "量化", "category_tone": "neutral"})
    initial_cash = float(row["initial_cash"])
    cash = float(row["cash"])
    if pos_rows is None:
        pos_rows = db.execute(
            "SELECT * FROM v2_quant_positions WHERE bot_id = ? ORDER BY opened_date DESC, code ASC",
            (bot_id,),
        ).fetchall()

    positions: list[dict] = []
    mv = 0.0
    for pr in pos_rows:
        code = str(pr["code"])
        is_etf = market_feed.is_etf_code(code)
        digits = 3 if is_etf else 2
        qty = int(pr["quantity"])
        avg_cost = float(pr["avg_cost"])
        px, _, _, _ = _bot_quote_price(code, quotes, avg_cost)
        val = px * qty
        mv += val
        pnl = (px - avg_cost) * qty
        pnl_pct = (px / avg_cost - 1.0) * 100.0 if avg_cost > 0.0 else 0.0
        positions.append(
            {
                "code": code,
                "name": str(pr["name"]),
                "quantity": qty,
                "avg_cost": round(avg_cost, digits),
                "price": round(px, digits),
                "market_value": round(val, 2),
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl_pct, 2),
                "opened_date": str(pr["opened_date"]),
                "stop_price": round(float(pr["stop_price"]), digits) if pr["stop_price"] is not None else None,
                "entry_reason": str(pr["entry_reason"]),
            }
        )

    cash_r = round(cash, 2)
    mv_r = round(mv, 2)
    equity = round(cash_r + mv_r, 2)
    for p in positions:
        p["weight_pct"] = round(p["market_value"] / equity * 100.0, 1) if equity > 0.0 else 0.0

    if nav_rows is None:
        nav_rows = db.execute(
            "SELECT day, equity, return_pct FROM v2_quant_nav WHERE bot_id = ? ORDER BY day ASC",
            (bot_id,),
        ).fetchall()
    index_returns = _index_returns([str(nr["day"]) for nr in nav_rows], index_closes)
    nav_curve = [
        {
            "date": str(nr["day"]),
            "equity": round(float(nr["equity"]), 2),
            "return_pct": round(float(nr["return_pct"]), 2),
            "benchmark_return_pct": idx_return,
        }
        for nr, idx_return in zip(nav_rows, index_returns, strict=True)
    ]

    total_ret = (equity / initial_cash - 1.0) * 100.0 if initial_cash > 0.0 else 0.0
    bench_ret = index_returns[-1] if index_returns else None
    closed = int(row["closed_trades"])
    wins = int(row["win_trades"])

    out = {
        "id": bot_id,
        "name": str(row["name"]),
        "strategy_id": strategy_id,
        "strategy_name": spec["name"],
        "category": spec["category"],
        "category_tone": spec["category_tone"],
        "status": str(row["status"]),
        "pool": str(row["pool"]),
        "pool_label": POOL_LABELS.get(str(row["pool"]), str(row["pool"])),
        "params": json.loads(str(row["params_json"])),
        "initial_cash": round(initial_cash, 2),
        "cash": cash_r,
        "market_value": mv_r,
        "equity": equity,
        "total_pnl": round(equity - initial_cash, 2),
        "total_return_pct": round(total_ret, 2),
        "benchmark_code": SIMULATION_INDEX,
        "benchmark_return_pct": bench_ret,
        "excess_return_pct": round(nav_curve[-1]["return_pct"] - bench_ret, 2) if bench_ret is not None else None,
        "position_ratio_pct": round(mv_r / equity * 100.0, 1) if equity > 0.0 else 0.0,
        "position_count": len(positions),
        "max_drawdown_pct": round(float(row["max_drawdown_pct"]), 2),
        "total_trades": int(row["total_trades"]),
        "win_rate_pct": round(wins / closed * 100.0, 1) if closed > 0 else None,
        "started_date": str(row["started_date"]),
        "last_run_date": str(row["last_run_date"]) if row["last_run_date"] is not None else None,
        "last_synced_at": str(row["last_synced_at"]),
        "regime_state": str(row["regime_state"]),
        "regime_note": str(row["regime_note"]),
        "positions": positions,
        "nav_curve": nav_curve,
    }
    if include_orders:
        if order_rows is None:
            order_rows = db.execute(
                "SELECT * FROM v2_quant_orders WHERE bot_id = ? ORDER BY id DESC LIMIT 60",
                (bot_id,),
            ).fetchall()
        out["orders"] = [
            {
                "id": int(o["id"]),
                "trade_date": str(o["trade_date"]),
                "signal_date": str(o["signal_date"]),
                "code": str(o["code"]),
                "name": str(o["name"]),
                "side": str(o["side"]),
                "side_label": "买入" if str(o["side"]) == "buy" else "卖出",
                "quantity": int(o["quantity"]),
                "exec_price": round(float(o["exec_price"]), 3 if market_feed.is_etf_code(str(o["code"])) else 2),
                "amount": round(float(o["amount"]), 2),
                "fee": round(float(o["fee"]), 2),
                "status": str(o["status"]),
                "status_label": "已成交" if str(o["status"]) == "filled" else "已顺延",
                "realized_pnl": round(float(o["realized_pnl"]), 2) if o["realized_pnl"] is not None else None,
                "reason": str(o["reason"]),
                "created_at": str(o["created_at"]),
            }
            for o in order_rows
        ]
    return out


def get_bot_detail(db, bot_id: int, *, feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    bid = int(bot_id)
    row = db.execute("SELECT * FROM v2_quant_bots WHERE id = ?", (bid,)).fetchone()
    if row is None:
        raise KeyError(f"未找到自动策略舱 #{bot_id}")
    pos_rows = db.execute(
        "SELECT * FROM v2_quant_positions WHERE bot_id = ? ORDER BY opened_date DESC, code ASC",
        (bid,),
    ).fetchall()
    pos_codes = [str(r["code"]) for r in pos_rows]
    quotes = feed.batch_quotes(pos_codes) if pos_codes else {}
    return _format_bot_row(db, row, quotes, index_closes=_index_closes(feed), include_orders=True, pos_rows=pos_rows)


def get_quant_overview(db, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """返回量化自动模拟总览：7 套成熟策略体检卡、用户所有策略舱实盘态与手动账户同场 PK 榜。

    性能优化：将原先 1 + 3B 次 N+1 策略舱逐表查询合并为 4 次常数级批量读取（窗口函数分区限流 Top 60 日志）。
    """
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)

    strategies = _strategy_showcase_metrics(db, feed=feed)
    index_closes = _index_closes(feed)
    bot_rows = db.execute("SELECT * FROM v2_quant_bots ORDER BY id DESC").fetchall()
    if bot_rows:
        all_pos_rows = db.execute(
            "SELECT * FROM v2_quant_positions ORDER BY bot_id ASC, opened_date DESC, code ASC"
        ).fetchall()
        pos_by_bot: dict[int, list] = {}
        seen_codes: dict[str, None] = {}
        for pr in all_pos_rows:
            pos_by_bot.setdefault(int(pr["bot_id"]), []).append(pr)
            seen_codes[str(pr["code"])] = None

        all_nav_rows = db.execute(
            "SELECT bot_id, day, equity, return_pct FROM v2_quant_nav ORDER BY bot_id ASC, day ASC"
        ).fetchall()
        nav_by_bot: dict[int, list] = {}
        for nr in all_nav_rows:
            nav_by_bot.setdefault(int(nr["bot_id"]), []).append(nr)

        all_order_rows = db.execute(
            """
            SELECT id, bot_id, trade_date, signal_date, code, name, side, quantity,
                   exec_price, amount, fee, status, realized_pnl, reason, created_at
            FROM (
                SELECT id, bot_id, trade_date, signal_date, code, name, side, quantity,
                       exec_price, amount, fee, status, realized_pnl, reason, created_at,
                       ROW_NUMBER() OVER (PARTITION BY bot_id ORDER BY id DESC) AS _rn
                FROM v2_quant_orders
            ) _q
            WHERE _rn <= 60
            ORDER BY bot_id ASC, id DESC
            """
        ).fetchall()
        orders_by_bot: dict[int, list] = {}
        for orow in all_order_rows:
            orders_by_bot.setdefault(int(orow["bot_id"]), []).append(orow)

        quotes = feed.batch_quotes(list(seen_codes)) if seen_codes else {}
        bots = [
            _format_bot_row(
                db,
                r,
                quotes,
                index_closes=index_closes,
                include_orders=True,
                pos_rows=pos_by_bot.get(int(r["id"]), []),
                nav_rows=nav_by_bot.get(int(r["id"]), []),
                order_rows=orders_by_bot.get(int(r["id"]), []),
            )
            for r in bot_rows
        ]
    else:
        bots = []

    manual = workbench_v2.get_account_overview(db, feed=feed)
    ms = manual["summary"]
    manual_curve = manual["equity_curve"]

    # 与收益曲线共用扣除外部资金变动的净值，避免把转出当作投资损失。
    m_peak = 1.0
    manual_max_dd = 0.0
    for pt in manual_curve:
        level = pt["performance_nav"]
        m_peak = max(m_peak, level)
        manual_max_dd = max(manual_max_dd, (1 - level / m_peak) * 100)

    # 统一竞技榜（手动账户 + 全部自动策略舱 + 沪深300基准）
    arena_rows = [
        {
            "key": "manual",
            "name": "我的手动模拟账户",
            "kind": "manual",
            "category": "人工操盘",
            "status": "active",
            "equity": ms["total_assets"],
            "total_return_pct": ms["total_return_pct"],
            "max_drawdown_pct": round(manual_max_dd, 2),
            "position_ratio_pct": ms["position_ratio_pct"],
            "position_count": ms["position_count"],
        }
    ]
    for b in bots:
        arena_rows.append(
            {
                "key": f"bot:{b['id']}",
                "bot_id": b["id"],
                "name": b["name"],
                "kind": "bot",
                "category": b["category"],
                "status": b["status"],
                "equity": b["equity"],
                "total_return_pct": b["total_return_pct"],
                "max_drawdown_pct": b["max_drawdown_pct"],
                "position_ratio_pct": b["position_ratio_pct"],
                "position_count": b["position_count"],
            }
        )
    # 只在共同有净值的首尾日期之间比较。中间保留断点，首日建仓费仍体现在账户累计收益中。
    curves = [{p["date"]: p["performance_nav"] for p in manual_curve}]
    curves.extend({p["date"]: p["equity"] for p in bot["nav_curve"]} for bot in bots)
    dated = [set(levels) for levels in curves if levels]
    common = set.intersection(*dated) if dated else set()
    all_days = []
    if common:
        start, end = min(common), max(common)
        all_days = sorted(day for day in set.union(*dated) if start <= day <= end)
    index_returns = _index_returns(all_days, index_closes)
    benchmark = index_returns[-1] if index_returns else None
    series_list = []
    palette = ("#3b82f6", "#ef4444", "#10b981", "#f59e0b", "#8b5cf6", "#06b6d4", "#ec4899")
    for i, (row, levels) in enumerate(zip(arena_rows, curves, strict=True)):
        if all_days and levels and levels[all_days[0]] > 0:
            base = levels[all_days[0]]
            values = [round((levels[d] / base - 1) * 100, 2) if d in levels else None for d in all_days]
        else:
            values = [None] * len(all_days)
        period_ret = values[-1] if len(values) >= 2 else None
        row["period_return_pct"] = period_ret
        row["benchmark_return_pct"] = benchmark
        row["excess_return_pct"] = (
            round(period_ret - benchmark, 2) if period_ret is not None and benchmark is not None else None
        )
        if i < len(palette):
            series_list.append({"key": row["key"], "label": row["name"], "color": palette[i], "values": values})
    arena_rows.sort(key=lambda row: (row["period_return_pct"] is not None, row["period_return_pct"]), reverse=True)
    series_list.append({"key": "benchmark", "label": "沪深300指数（000300）", "color": "#8b98b0",
                        "dashed": True, "values": index_returns})

    return {
        "session": manual["session"],
        "pools": [{"id": k, "label": v} for k, v in POOL_LABELS.items() if k != "etf_core"],
        "strategies": strategies,
        "bots": bots,
        "arena": {
            "benchmark_code": SIMULATION_INDEX,
            "leaderboard": arena_rows,
            "dates": all_days,
            "series": series_list,
        },
    }


def copy_signal_to_manual(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """将量化策略或自动策略舱的推荐标的/持仓一键抄单至用户的手动模拟账户。"""
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(str(payload.get("code", "")))
    side = str(payload.get("side") or "buy").strip().lower()
    if side not in ("buy", "sell"):
        raise ValueError("抄单方向须为 buy 或 sell")
    strategy_name = str(payload.get("strategy_name") or "量化策略").strip()[:40]

    raw_qty = payload.get("quantity")
    if raw_qty is not None and raw_qty != "":
        if isinstance(raw_qty, bool):
            raise ValueError("委托数量须为正整数")
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError) as exc:
            raise ValueError("委托数量须为正整数") from exc
        if qty <= 0:
            raise ValueError("委托数量须大于 0")
    else:
        acc = workbench_v2.get_account_overview(db, feed=feed)
        detail = feed.stock_detail(canon)
        px = float(detail["price"] or 0.0)
        if px <= 0.0:
            raise ValueError(f"{detail['name']} 当前暂无有效报价")
        if side == "buy":
            raw_w = payload.get("weight_pct")
            if raw_w is None or raw_w == "":
                weight_pct = 18.0
            else:
                if isinstance(raw_w, bool):
                    raise ValueError("目标仓位权重须为有效数字")
                try:
                    weight_pct = float(raw_w)
                except (TypeError, ValueError) as exc:
                    raise ValueError("目标仓位权重须为有效数字") from exc
                if not math.isfinite(weight_pct):
                    raise ValueError("目标仓位权重须为有限数字")
            weight = max(0.05, min(0.5, weight_pct / 100.0))
            budget = min(acc["summary"]["available_cash"] * 0.95, acc["summary"]["total_assets"] * weight)
            qty = _round_buy_qty(canon, budget, px)
            if qty <= 0:
                min_lot = 200 if canon.startswith(("sh.688", "sh.689")) else 100
                raise ValueError(f"手动模拟账户可用现金不足买入 1 手（{min_lot} 股）{detail['name']}")
        else:
            pos = next((p for p in acc["positions"] if p["code"] == canon), None)
            if pos is None or pos["sellable_qty"] <= 0:
                raise ValueError(f"手动模拟账户当前无可卖持仓 {detail['name']}")
            qty = int(pos["sellable_qty"])

    return workbench_v2.submit_order(
        db,
        {
            "code": canon,
            "side": side,
            "order_type": "market",
            "quantity": qty,
            "note": f"一键跟单 · {strategy_name}",
        },
        feed=feed,
    )


def sync_all_active_bots_for_db(db, *, feed: market_feed.MarketFeed | None = None) -> int:
    """推进当前连接可见 Schema 下的全部运行中自动策略舱，返回同步数量。"""
    feed = feed or market_feed.default_feed()
    if not db_backend.has_table(db, "v2_quant_bots", current_schema_only=True):
        return 0
    rows = db.execute("SELECT id FROM v2_quant_bots WHERE status = 'active' ORDER BY id ASC").fetchall()
    count = 0
    for r in rows:
        sync_bot(db, int(r["id"]), force_rebalance=False, feed=feed)
        count += 1
    return count


def run_scheduled_sync_all_users(db_target, *, feed: market_feed.MarketFeed | None = None) -> dict[str, int]:
    """盘后后台定时任务：遍历全部用户独立 Schema，隔离单舱/单用户异常，自动推进所有运行中的量化策略舱。"""
    feed = feed or market_feed.default_feed()
    synced = 0
    failed = 0

    def _sync_schema_isolated(conn, label: str) -> None:
        nonlocal synced, failed
        if not db_backend.has_table(conn, "v2_quant_bots", current_schema_only=True):
            return
        rows = conn.execute("SELECT id FROM v2_quant_bots WHERE status = 'active' ORDER BY id ASC").fetchall()
        for r in rows:
            bid = int(r["id"])
            try:
                sync_bot(conn, bid, force_rebalance=False, feed=feed)
                synced += 1
            except (
                market_feed.MarketDataError,
                *db_backend.OperationalError,
                *db_backend.IntegrityError,
                KeyError,
                ValueError,
                RuntimeError,
            ) as exc:
                failed += 1
                try:
                    conn.rollback()
                except (*db_backend.OperationalError,):
                    pass
                print(f"[quant_bg] 同步失败 schema={label} bot_id={bid}: {exc}", file=sys.stderr, flush=True)

    with closing(db_backend.connect(db_target)) as db:
        if db_backend.is_postgres_conn(db):
            schemas = ["public"]
            if db_backend.has_table(db, "auth_users"):
                for r in db.execute("SELECT schema_name FROM public.auth_users WHERE schema_name IS NOT NULL ORDER BY id ASC").fetchall():
                    schemas.append(str(r[0]))
            for sch in schemas:
                try:
                    db.set_search_path(sch, "public")
                    _sync_schema_isolated(db, sch)
                except (*db_backend.OperationalError, RuntimeError, ValueError) as exc:
                    failed += 1
                    try:
                        db.rollback()
                    except (*db_backend.OperationalError,):
                        pass
                    print(f"[quant_bg] 切换用户 Schema 失败 schema={sch}: {exc}", file=sys.stderr, flush=True)
        else:
            _sync_schema_isolated(db, "sqlite")
    return {"synced": synced, "failed": failed}
