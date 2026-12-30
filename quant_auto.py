"""观市 2.0 成熟量化策略库、零未来函数组合回测引擎与自动量化模拟舱。"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import copy
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import itertools
import json
import math
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
import time
from weakref import WeakKeyDictionary, finalize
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
# 统一实时股票面板在组合回测与自动模拟舱之间的历史 K 线窗口，避免 RSRS 滚动窗口起点漂移
LIVE_STOCK_CHART_LIMIT = 320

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
    "csi800": "中证800",
    "cyb": "创业板",
    "etf_core": "6大跨资产ETF",
}

STRATEGY_SPECS: tuple[dict, ...] = (
    {
        "id": "adaptive_alpha",
        "name": "全天候自适应阿尔法",
        "category": "旗舰全天候",
        "category_tone": "bull",
        "shelf_tier": "core",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "顺势动量 + 低波价值攻守切换，浮盈超 12% 启动回撤锁利，大盘走弱自动降仓避险。",
        "rules_summary": "过滤极端暴涨暴跌股后，按大盘冷暖自动切换进攻/防守权重，综合趋势、低波动、估值与盈利选股并控制换手；大盘急跌走弱时自动空仓避险并防反复折返，个股浮盈超 12% 启动回撤移动锁利。",
        "default_params": {
            "max_positions": 5,
            "rebalance_days": 15,
            "single_cap_pct": 24.0,
            "stop_loss_pct": 9.5,
            "market_filter": True,
        },
    },
    {
        "id": "rsrs_timing",
        "name": "RSRS 右偏修正择时",
        "category": "择时风控",
        "category_tone": "bull",
        "shelf_tier": "research_control",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "顺势大盘择时：行情走弱强制空仓避险，走强时轮动强势龙头。",
        "rules_summary": "用沪深300近18日高低价趋势强弱衡量大盘支撑与阻力：强于阈值进场按20日稳健涨幅选龙头，显著走弱时强制清仓避险。",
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
        "name": "低波价值 · 估值与波动",
        "category": "防御稳健",
        "category_tone": "neutral",
        "shelf_tier": "core",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "比较低波动和低估值，历史盈利能力用 PB/PE 近似，未使用派息数据。",
        "rules_summary": "剔除ST与亏损股，综合 40% 低60日波动 + 30% 低PE + 20% 低PB + 10% 高ROE（历史库用 PB/PE 隐含ROE）打分，月度低换手调仓并保留持仓缓冲。",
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
        "shelf_tier": "core",
        "risk_warning": "历史收益高度依赖少数高弹性龙头，回撤偏大，建议控仓搭配",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "顺势吃主升浪：以区间涨幅扣除最大回撤打分，自动剔除暴涨暴跌题材股。",
        "rules_summary": "筛选站上20日均线标的，以 选定周期收益减去最大回撤与高波惩罚排序；可选叠加沪深300大盘均线/RSRS风控过滤。",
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
        "shelf_tier": "research_control",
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
        "shelf_tier": "research_control",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "经典趋势突破法则：创 20 日新高放量进场，按波动大小控仓，跌破 10 日低点离场。",
        "rules_summary": "收盘突破前20日最高价且成交量放大即触发开仓，按波动大小动态分配仓位（高波轻仓、稳健重仓）；跌破10日低点或从高点明显回撤时移动止盈止损。",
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
        "shelf_tier": "core",
        "asset_class": "stock",
        "default_pool": "hs300",
        "tagline": "均衡综合估值、盈利质量、低波动与动量四维打分，持仓缓冲减少频繁调仓磨损。",
        "rules_summary": "每个调仓日自动剔除极端异常值后，将价值、盈利质量、低波动与动量四类指标均衡打分选股，并保留持仓缓冲以显著降低换手与交易损耗。",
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
        "shelf_tier": "core",
        "asset_class": "etf",
        "default_pool": "etf_core",
        "tagline": "宽基、红利、黄金与国债 ETF 强弱轮动，浮盈回撤自动锁利，空余仓位转国债避险（免印花税）。",
        "rules_summary": "在沪深300、中证500、创业板、红利、黄金5只风险ETF中按20/60/120日稳健涨幅择强，要求站上60日均线且60日收益为正；按波动大小控仓，浮盈达+12%启用回撤移动锁利并在离场当日同步重配余仓，空余仓位自动切入国债ETF（511010）避险。",
        "default_params": {
            "max_positions": 2,
            "rebalance_days": 20,
            "single_cap_pct": 55.0,
            "stop_loss_pct": 12.0,
            "market_filter": True,
        },
    },
)
STRATEGY_BY_ID = {s["id"]: s for s in STRATEGY_SPECS}

CORE_SATELLITE_PRESETS: tuple[dict, ...] = (
    {
        "id": "balanced_50_50",
        "name": "核心卫星 50/50 均衡组合",
        "short_name": "核心卫星均衡",
        "tagline": "50% 跨资产 ETF 轮动底仓 + 50% 全天候自适应阿尔法卫星，攻守兼备并显著降低回撤。",
        "core_strategy_id": "etf_rotation",
        "satellite_strategy_id": "adaptive_alpha",
        "core_weight": 0.5,
        "satellite_weight": 0.5,
        "default_pool": "hs300",
        "small_capital_threshold": 250_000.0,
        "small_capital_satellite_params": {"max_positions": 4, "single_cap_pct": 28.0},
    },
    {
        "id": "defensive_50_50",
        "name": "核心卫星 50/50 稳健防守组合",
        "short_name": "核心卫星防守",
        "tagline": "50% 跨资产 ETF 轮动底仓 + 50% 低波价值蓝筹卫星，严格控回撤、低换手穿越震荡。",
        "core_strategy_id": "etf_rotation",
        "satellite_strategy_id": "low_vol_value",
        "core_weight": 0.5,
        "satellite_weight": 0.5,
        "default_pool": "hs300",
        "small_capital_threshold": None,
        "small_capital_satellite_params": None,
    },
)
CORE_SATELLITE_BY_ID = {p["id"]: p for p in CORE_SATELLITE_PRESETS}

STRATEGY_PLAIN_GUIDES: dict[str, dict[str, str]] = {
    "adaptive_alpha": {
        "suitable_for": "希望省心穿越牛熊、资金 20 万元以上并认可分散配置的上班族与稳健投资者",
        "market_fit": "全天候（常态与多头满仓进攻、深度弱势震荡控仓60%、大盘急跌防反复折返自动空仓防守）",
        "risk_level": "中低风险（大盘走弱防折返熔断 + 浮盈回撤移动锁利）",
    },
    "etf_rotation": {
        "suitable_for": "新手及不想研究个股踩雷风险、偏好低门槛分散配置的稳健投资者",
        "market_fit": "全天候跨资产强弱轮动，高波或弱市自动将余仓切入国债ETF控波避险且免印花税",
        "risk_level": "低至中低风险（强弱轮动 + 目标波动控仓 + 国债避险，无个股黑天鹅）",
    },
    "low_vol_value": {
        "suitable_for": "偏爱低波动、少盯盘、月度低换手调仓的稳健型投资者",
        "market_fit": "震荡市、慢牛与弱市末期的防御抗跌阶段",
        "risk_level": "中低风险（低波低估值筛选 + 持仓缓冲降换手）",
    },
    "multifactor_core": {
        "suitable_for": "20 万元以上、认可机构均衡分散配置的中长期投资者",
        "market_fit": "常态轮动与结构性行情，四维分散平滑单一风格波动",
        "risk_level": "中等风险（四维多因子均衡，不设大盘空仓开关）",
    },
    "rsrs_timing": {
        "suitable_for": "看重大盘右侧择时、愿意在弱市果断空仓观望的趋势投资者",
        "market_fit": "单边牛市与明显熊市（趋势分明时择时优势显著）",
        "risk_level": "中等风险（大盘走弱强制空仓，强势期轮动弹性龙头）",
    },
    "steady_momentum": {
        "suitable_for": "希望顺势参与主升浪、同时排斥暴涨暴跌题材股的进阶投资者",
        "market_fit": "中期多头趋势与主线清晰的行情（配大盘风控过滤）",
        "risk_level": "中高风险（偏右侧趋势进攻，急跌切换期需承受一定回撤）",
    },
    "short_reversal": {
        "suitable_for": "能接受较高换手、擅长在震荡行情中做急跌反弹的交易者",
        "market_fit": "箱体震荡与短期超卖修复行情（单边下跌浪依赖硬止损）",
        "risk_level": "中高风险（短线低吸高频轮换，靠 7% 硬止损防接飞刀）",
    },
    "turtle_breakout": {
        "suitable_for": "偏好经典趋势突破法则、追求高盈亏比波段的纪律型投资者",
        "market_fit": "大级别单边趋势行情（窄幅震荡期易出现小幅试错磨损）",
        "risk_level": "中高风险（按波动大小动态控仓 + 回撤移动止损）",
    },
}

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
_CACHE_EPOCH = 0
_SHOWCASE_LOCK = threading.Lock()
# 策略卡寿命可能超过原面板。只保留末日收盘摘要，不延长整张面板的生命周期。
_CloseSummary = tuple[str, dict[str, tuple[float | None, bool, bool]]]
_SHOWCASE_CACHE: dict[str, dict[str, tuple[float, dict, _CloseSummary | None]]] = {}
_SHOWCASE_CURVES: dict[str, dict[str, tuple[float, tuple[tuple[str, float], ...]]]] = {}
_SHOWCASE_INFLIGHT: dict[tuple[str, int], _PanelFlight] = {}
_SHOWCASE_CACHE_MAX = 16
_QUANT_EXEC = ThreadPoolExecutor(max_workers=12, thread_name_prefix="guanshi-quant")

COPY_PREVIEW_TTL_SECONDS = 60.0
COPY_REPLAY_RETENTION_SECONDS = 900.0
_COPY_PREVIEW_LOCK = threading.Lock()
_COPY_PREVIEW_MAX = 512
_COPY_PREVIEW_STORE: dict[tuple[str, str], dict] = {}


class CopyOrderStaleError(ValueError):
    """跟单试算确认已过期，或确认期间报价、资金、估值发生变动需重新复核。"""

    def __init__(self, message: str, *, reason_code: str = "changed") -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _cache_put(cache: dict[str, tuple[float, object]], key: str, value: object, ttl: float, max_size: int) -> None:
    now_m = time.monotonic()
    expired = [k for k, (exp, _) in cache.items() if now_m >= exp]
    for k in expired:
        cache.pop(k, None)
    while len(cache) >= max_size and key not in cache:
        oldest_key = min(cache.items(), key=lambda item: item[1][0])[0]
        cache.pop(oldest_key, None)
    cache[key] = (now_m + ttl, value)


_FIN_FIELDS = ("profit_yoy", "revenue_yoy", "cfo_to_or", "debt_ratio", "roe")


@dataclass(frozen=True, slots=True)
class _Report:
    stat: str
    pub: str
    values: tuple
    published: tuple

    def merge(self, other: _Report | None) -> _Report:
        if other is None or self.stat > other.stat:
            return self
        if other.stat > self.stat:
            return other
        # 更正只覆盖这次确实披露的字段，不能抬高同季其他字段的披露日期。
        sources = [other if (b or "") > (a or "") else self
                   for a, b in zip(self.published, other.published, strict=True)]
        return _Report(self.stat, max(self.pub, other.pub),
                       tuple(src.values[i] for i, src in enumerate(sources)),
                       tuple(src.published[i] for i, src in enumerate(sources)))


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
    # 研究库有未复权 OHLC 和交易状态；普通图表不一定有同等级证据。
    open_evidence: list[str] | None = None
    open_tradable: list[bool | None] | None = None
    amount: list[float | None] | None = None
    industry: list[str | None] | None = None
    profit_yoy: list[float | None] | None = None
    revenue_yoy: list[float | None] | None = None
    cfo_to_or: list[float | None] | None = None
    debt_ratio: list[float | None] | None = None
    fin_stat_date: list[str | None] | None = None
    fin_pub_date: list[str | None] | None = None
    reports: list[_Report | None] | None = None
    ind_eff_date: list[str | None] | None = None
    snapshot: dict | None = None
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
    member_counts: list[int] | None = None
    expected_members: int = 300
    available_pools: tuple[str, ...] = ("hs300",)
    panel_seq: int = field(default_factory=lambda: next(_PANEL_SEQ_GEN))
    close_actions: dict[tuple[str, str], dict] = field(default_factory=dict)
    confirmed_suspensions: frozenset[str] = frozenset()
    raw_financials: dict[str, list[tuple[str, str, dict]]] | None = None


@dataclass(slots=True)
class _ResearchPanelBundle:
    """同一研究库 revision 共享只读行情/前缀/行业/财务数组，按池派生独立只读视图与独立 panel_seq。"""
    panels: dict[str, _MarketPanel]

    def get(self, pool: str) -> _MarketPanel | None:
        return self.panels.get(pool)


def _clone_series_with_universe(src: _Series, in_universe: list[bool]) -> _Series:
    """浅拷贝标的时序对象：共享所有只读行情/前缀/行业/财务数组，仅替换独立的 in_universe 与首有效日索引。"""
    cloned = _Series(
        code=src.code,
        name=src.name,
        is_etf=src.is_etf,
        open=src.open,
        high=src.high,
        low=src.low,
        close=src.close,
        adj_close=src.adj_close,
        adj_open=src.adj_open,
        adj_high=src.adj_high,
        adj_low=src.adj_low,
        prev_close=src.prev_close,
        volume=src.volume,
        turnover=src.turnover,
        pe=src.pe,
        pb=src.pb,
        roe=src.roe,
        tradable=src.tradable,
        is_st=src.is_st,
        in_universe=in_universe,
        open_evidence=src.open_evidence,
        open_tradable=src.open_tradable,
        amount=src.amount,
        industry=src.industry,
        profit_yoy=src.profit_yoy,
        revenue_yoy=src.revenue_yoy,
        cfo_to_or=src.cfo_to_or,
        debt_ratio=src.debt_ratio,
        fin_stat_date=src.fin_stat_date,
        fin_pub_date=src.fin_pub_date,
        reports=src.reports,
        ind_eff_date=src.ind_eff_date,
        snapshot=src.snapshot,
    )
    cloned._p_ready = src._p_ready
    cloned._p_ac_sum = src._p_ac_sum
    cloned._p_ac_cnt = src._p_ac_cnt
    cloned._p_ret_sum = src._p_ret_sum
    cloned._p_ret_sq = src._p_ret_sq
    cloned._p_ret_cnt = src._p_ret_cnt
    cloned._p_gain_sum = src._p_gain_sum
    cloned._p_loss_sum = src._p_loss_sum
    cloned._p_tr_sum = src._p_tr_sum
    cloned._p_tr_cnt = src._p_tr_cnt
    cloned._p_vol_sum = src._p_vol_sum
    cloned._p_vol_cnt = src._p_vol_cnt
    cloned._p_turn_sum = src._p_turn_sum
    cloned._p_turn_cnt = src._p_turn_cnt
    ac = src.adj_close
    isfinite = math.isfinite
    first_u = 10**9
    for idx_u, ok_u in enumerate(in_universe):
        if ok_u:
            cl_v = ac[idx_u]
            if cl_v is not None and isfinite(cl_v) and cl_v > 0.0:
                first_u = idx_u
                break
    cloned._first_univ_t = first_u
    return cloned


def invalidate_quant_caches() -> None:
    global _CACHE_EPOCH
    with _PANEL_LOCK, _SHOWCASE_LOCK:
        _CACHE_EPOCH += 1
        _PANEL_CACHE.clear()
        _SHOWCASE_CACHE.clear()
        _SHOWCASE_CURVES.clear()
    with _BACKTEST_LOCK:
        _BACKTEST_CACHE.clear()
        _BACKTEST_DAILY_CURVES.clear()


def _now_iso(feed: market_feed.MarketFeed | None = None) -> str:
    now = feed._now() if feed is not None else datetime.now(SHANGHAI)
    if now.tzinfo is not None:
        now = now.astimezone(market_feed.SHANGHAI)
    return now.strftime("%Y-%m-%d %H:%M:%S")


def _price_limit_pct(code: str, is_st: bool, day: str) -> float:
    return market_feed.price_limit_ratio(code, is_st=is_st, day=day)


def _safe_haven_rebal_dir(equity: float, weight: float, current_mv: float) -> int:
    """与开盘撮合一致，目标金额截到分，偏离恰好 8% 时不调仓。"""
    eq_fen = round(float(equity) * 100)
    target_fen = int(Decimal(eq_fen) * Decimal(str(weight)))
    cur_fen = round(float(current_mv) * 100)
    diff_fen = target_fen - cur_fen
    if diff_fen * 100 > eq_fen * 8:
        return 1
    if -diff_fen * 100 > eq_fen * 8:
        return -1
    return 0


def _round_buy_qty(code: str, budget_yuan: float, price: float) -> int:
    if budget_yuan <= 0.0 or price <= 0.0:
        return 0
    # 999 // 9.99 在二进制浮点中会得到 99，不能少算一手。
    raw = int(Decimal(str(budget_yuan)) // Decimal(str(price)))
    if code.startswith(("sh.688", "sh.689")):
        return raw if raw >= 200 else 0
    if code.startswith("bj."):
        return raw if raw >= 100 else 0
    return (raw // 100) * 100


def _funded_buy(code, price_mills, cap_fen, cash_fen, day, *, restated=False):
    """在毛额上限与实付现金内取最大合法数量，金额、费用均返回整数分。"""
    upper = _round_buy_qty(code, min(cap_fen, cash_fen) * 10, price_mills)
    if not upper:
        return 0, 0, 0
    price = Decimal(str(price_mills))

    def cost(quantity):
        gross = int((price * quantity / 10).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        fee = (workbench_v2.calc_trade_fee(code, "buy", gross / 100) if restated else
               workbench_v2.ledger_fee(code, "buy", gross / 100, day))
        return gross, round(fee * 100)

    gross, fee = cost(upper)
    if gross + fee <= cash_fen:
        return upper, gross, fee
    # 佣金含最低收费，不能按百分比猜测。科创板和北交所起购后可逐股调整。
    minimum = 200 if code.startswith(("sh.688", "sh.689")) else 100
    step = 1 if minimum == 200 or code.startswith("bj.") else 100
    low, high = minimum // step, upper // step - 1
    best = (0, 0, 0)
    while low <= high:
        mid = (low + high) // 2
        gross, fee = cost(mid * step)
        if gross + fee <= cash_fen:
            best = mid * step, gross, fee
            low = mid + 1
        else:
            high = mid - 1
    return best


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


def _clean_finite(value: object) -> float | None:
    """将上游标量安全清洗为有限浮点；拒绝 bool、None、NaN、Inf 与非法文本。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _zscore_map(raw: dict[str, float]) -> dict[str, float]:
    """截面 MAD 去极值 + Z-Score 标准化（过滤非有限值，防止单股脏数据污染全截面）。"""
    isfinite = math.isfinite
    finite_items = [
        (k, float(v))
        for k, v in raw.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v)
    ]
    n = len(finite_items)
    if n < 3:
        return {k: 0.0 for k in raw}
    vals = sorted(v for _, v in finite_items)
    mid = n >> 1
    med = vals[mid] if (n & 1) else 0.5 * (vals[mid - 1] + vals[mid])
    devs = sorted(abs(v - med) for v in vals)
    mad = devs[mid] if (n & 1) else 0.5 * (devs[mid - 1] + devs[mid])
    scale = 1.4826 * mad
    out = {k: 0.0 for k in raw} if n < len(raw) else {}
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
        if std_v <= 1e-12 or not isfinite(std_v):
            return {k: 0.0 for k in raw}
        inv_std = 1.0 / std_v
        for k, v in finite_items:
            cv = lo if v < lo else (hi if v > hi else v)
            out[k] = (cv - mean_v) * inv_std
        return out

    mean_v = sum(vals) / n
    s_var = 0.0
    for v in vals:
        dv = v - mean_v
        s_var += dv * dv
    std_v = math.sqrt(s_var / n)
    if std_v <= 1e-12 or not isfinite(std_v):
        return {k: 0.0 for k in raw}
    inv_std = 1.0 / std_v
    for k, v in finite_items:
        out[k] = (v - mean_v) * inv_std
    return out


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
        if c is None or not math.isfinite(c) or c <= 0.0:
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


def _series_efficiency(s: _Series, t: int, window: int = 20) -> float | None:
    """严格因果计算截至第 t 日的 Kaufman 趋势效率系数（净位移 / 路径总波动）。"""
    if t < window:
        return None
    ac = s.adj_close
    closes: list[float] = []
    for i in range(t - window, t + 1):
        c = ac[i]
        if c is not None and math.isfinite(c) and c > 0.0:
            closes.append(c)
    if len(closes) < max(6, int(window * 0.7)):
        return None
    path = 0.0
    for i in range(1, len(closes)):
        path += abs(closes[i] - closes[i - 1])
    if path <= 1e-12:
        return 0.5
    return min(1.0, abs(closes[-1] - closes[0]) / path)


def _regime_exposure_scale(panel: _MarketPanel, t: int, strategy_id: str, params: dict) -> float:
    """按大盘 RSRS 与均线位置返回目标风险敞口系数（adaptive_alpha 专属分级控仓：0.0 / 0.60 / 1.00）。"""
    if strategy_id != "adaptive_alpha" or not params.get("market_filter"):
        return 1.0
    bench = panel.series.get(panel.bench_code)
    rsrs_val = panel.rsrs_mod[t]
    b_close = bench.adj_close[t] if bench is not None else None
    b_ma60 = panel.bench_ma60[t]
    b_ma20 = panel.bench_ma20[t]
    if rsrs_val is not None and rsrs_val < -0.70:
        return 0.0
    if (
        b_close is not None
        and b_ma60 is not None
        and b_ma20 is not None
        and b_close < b_ma60 * 0.95
        and b_close < b_ma20
        and rsrs_val is not None
        and rsrs_val < -0.35
    ):
        return 0.60
    return 1.0


def _adaptive_chandelier_exit_reason(
    price: float,
    avg_cost: float,
    highest: float,
    atr14: float | None,
) -> str | None:
    """自适应策略与风险 ETF 共用的吊灯保护，浮盈达 +12% 激活。"""
    if avg_cost <= 0.0 or highest < avg_cost * 1.12:
        return None
    if type(atr14) not in (float, int) or not math.isfinite(atr14) or atr14 <= 0.0:
        return "移动锁利：高点回撤触及 8.5% 吊灯保护线" if price < highest * 0.915 else None
    if price < highest - 2.8 * atr14:
        return "移动锁利：高点回撤触及 2.8×ATR 吊灯止盈"
    return None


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
        if "build_state" in tbls:
            bs = db.execute("SELECT status, revision FROM research.build_state WHERE id = 1").fetchone()
            rev = str(bs[1] or "").strip() if bs is not None else ""
            if not rev or bs[0] != "ready":
                return None
        else:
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
            if "build_state" in tbls:
                bs = rdb.execute("SELECT status, revision FROM build_state WHERE id = 1").fetchone()
                rev = str(bs[1] or "").strip() if bs is not None else ""
                if not rev or bs[0] != "ready":
                    return None
            else:
                max_d = rdb.execute("SELECT COALESCE(MAX(date), '') FROM bars").fetchone()
                rev = str(max_d[0]) if max_d is not None else ""
    except sqlite3.Error:
        return None
    cache_key = f"sqlite_research:{resolved}:{rev}:{stat_st.st_mtime_ns}:{stat_st.st_size}"
    return False, cache_key, rev, resolved


def _valid_stamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _stream_research_bundle_from_cursor(
    exec_raw,
    *,
    table_prefix: str,
    has_securities: bool,
    has_member_tables: bool,
    has_zz500_tables: bool = False,
    has_amount: bool = True,
    has_industries: bool = False,
    has_financials: bool = False,
    has_financial_ext_cols: bool = False,
    data_source: str,
    revision: str,
) -> _ResearchPanelBundle | None:
    """以只读元组游标流式构建多池历史研究面板包：单次读库共享行情/前缀/行业/财务数组，按池派生只读视图。"""
    date_cur = exec_raw(f"SELECT DISTINCT date FROM {table_prefix}bars ORDER BY date ASC")
    try:
        dates = [str(r[0]) for r in date_cur if r[0]]
    finally:
        date_cur.close()
    if dates and (has_member_tables or has_zz500_tables):
        # 全市场同时缺 K 时，仍按库内交易日历保留缺口。不外推行情首尾。
        calendar = exec_raw(f"SELECT date FROM {table_prefix}calendar")
        try:
            lo, hi = dates[0], dates[-1]
            dates = sorted(set(dates).union(str(r[0]) for r in calendar if lo <= str(r[0]) <= hi))
        finally:
            calendar.close()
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
    if has_zz500_tables:
        z_name_cur = exec_raw(f"SELECT code, MAX(name) FROM {table_prefix}zz500_members GROUP BY code")
        try:
            for r in z_name_cur:
                if r[0] and r[1]:
                    names.setdefault(str(r[0]), str(r[1]))
        finally:
            z_name_cur.close()
    for etf_code, etf_name in CORE_ETF_NAMES.items():
        names.setdefault(etf_code, etf_name)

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

    has_zz500_members = False
    if has_zz500_tables:
        z_probe_cur = exec_raw(
            f"""
            SELECT 1
            FROM {table_prefix}calendar d
            JOIN {table_prefix}zz500_weeks w ON w.week = d.week
            JOIN {table_prefix}zz500_members m ON m.stamp = w.stamp
            LIMIT 1
            """
        )
        try:
            has_zz500_members = z_probe_cur.fetchone() is not None
        finally:
            z_probe_cur.close()

    series_map: dict[str, _Series] = {}
    amount_col = ", amount" if has_amount else ""
    bar_cur = exec_raw(
        f"""
        SELECT code, date, open, high, low, close, previous_close, adjusted_close,
               volume, turnover, pe_ttm, pb, tradable, is_st, back_adjust_factor{amount_col}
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
                    open_evidence=["raw"] * n_days,
                    open_tradable=[None] * n_days,
                    amount=[None] * n_days,
                )
                series_map[code] = s
            op = _clean_finite(r[2])
            hi = _clean_finite(r[3])
            lo = _clean_finite(r[4])
            cl = _clean_finite(r[5])
            pc = _clean_finite(r[6])
            ac = _clean_finite(r[7])
            vol_raw = _clean_finite(r[8])
            vol = vol_raw if (vol_raw is not None and vol_raw > 0.0) else 0.0
            vol_finite_ok = (r[8] is None) or (vol_raw is not None)
            turn = _clean_finite(r[9])
            pe = _clean_finite(r[10])
            pb = _clean_finite(r[11])
            trad = (
                r[12] == 1
                and r[13] in (0, 1)
                and cl is not None
                and cl > 0.0
                and vol_finite_ok
            )
            # 场内 ETF 不存在 ST 风险警示制度，强制置 False 防止历史脏行误杀 ETF。
            st = False if (market_feed.is_etf_code(code) or code in CORE_ETF_NAMES) else (r[13] == 1)
            amt = _clean_finite(r[15]) if (has_amount and len(r) > 15) else None

            s.open[idx] = op
            s.high[idx] = hi
            s.low[idx] = lo
            s.close[idx] = cl
            s.prev_close[idx] = pc
            s.adj_close[idx] = ac
            # 用生效日因子换算持仓份额，禁止用当日收盘反推开盘时的复权因子。
            ratio = _clean_finite(r[14])
            if ratio is not None and ratio > 0.0:
                ao = op * ratio if op is not None else None
                ah = hi * ratio if hi is not None else None
                al = lo * ratio if lo is not None else None
                s.adj_open[idx] = ao if (ao is not None and math.isfinite(ao)) else None
                s.adj_high[idx] = ah if (ah is not None and math.isfinite(ah)) else None
                s.adj_low[idx] = al if (al is not None and math.isfinite(al)) else None
            s.volume[idx] = vol
            s.turnover[idx] = turn
            s.pe[idx] = pe
            s.pb[idx] = pb
            if pe is not None and pe > 0.0 and pb is not None and pb > 0.0:
                roe_calc = (pb / pe) * 100.0
                if math.isfinite(roe_calc):
                    s.roe[idx] = roe_calc
            s.tradable[idx] = trad
            if r[12] in (0, 1) and r[13] in (0, 1):
                s.open_tradable[idx] = r[12] == 1
            s.is_st[idx] = st
            if s.amount is not None:
                s.amount[idx] = amt
    finally:
        bar_cur.close()

    member_counts = [0] * n_days if has_pit_members else None
    hs300_seen_by_day: list[set[str]] | None = (
        [set() for _ in range(n_days)] if (has_pit_members and has_zz500_members) else None
    )
    if has_pit_members:
        assert member_counts is not None
        mem_cur = exec_raw(
            f"""
            SELECT d.date, m.code, w.stamp, w.anchor
            FROM {table_prefix}calendar d
            JOIN {table_prefix}weeks w ON w.week = d.week
            JOIN {table_prefix}members m ON m.stamp = w.stamp
            """
        )
        try:
            for m_row in mem_cur:
                day, code_m, stamp, anchor = str(m_row[0]), str(m_row[1]), str(m_row[2]), str(m_row[3])
                if not _valid_stamp(anchor) or not _valid_stamp(day):
                    raise ValueError("历史周名单锚点或日期无效")
                if day < anchor:
                    continue  # 首周早于研究起点的预热数据只用于指标。
                idx = date_idx.get(day)
                if idx is None:
                    continue
                if member_counts[idx] == 0 and (stamp > anchor or not _valid_stamp(stamp)):
                    raise ValueError(f"{day} 周名单日期无效或晚于信号日")
                member_counts[idx] += 1
                if hs300_seen_by_day is not None:
                    hs300_seen_by_day[idx].add(code_m)
                s = series_map.get(code_m)
                if s is not None:
                    s.in_universe[idx] = True
        finally:
            mem_cur.close()

    zz500_member_counts: list[int] | None = [0] * n_days if has_zz500_members else None
    zz500_univ_by_code: dict[str, list[bool]] = {}
    zz500_seen_by_day: list[set[str]] | None = [set() for _ in range(n_days)] if has_zz500_members else None
    if has_zz500_members:
        assert zz500_member_counts is not None and zz500_seen_by_day is not None
        z_cur = exec_raw(
            f"""
            SELECT d.date, m.code, w.stamp, w.anchor
            FROM {table_prefix}calendar d
            JOIN {table_prefix}zz500_weeks w ON w.week = d.week
            JOIN {table_prefix}zz500_members m ON m.stamp = w.stamp
            """
        )
        try:
            for m_row in z_cur:
                day, code_m, stamp, anchor = str(m_row[0]), str(m_row[1]), str(m_row[2]), str(m_row[3])
                if not _valid_stamp(anchor) or not _valid_stamp(day):
                    raise ValueError("中证500历史周名单锚点或日期无效")
                if day < anchor:
                    continue  # 首周早于研究起点的预热数据只用于指标。
                idx = date_idx.get(day)
                if idx is None:
                    continue
                if zz500_member_counts[idx] == 0 and (stamp > anchor or not _valid_stamp(stamp)):
                    raise ValueError(f"{day} 中证500周名单日期无效或晚于信号日")
                zz500_member_counts[idx] += 1
                zz500_seen_by_day[idx].add(code_m)
                if code_m in series_map:
                    arr_z = zz500_univ_by_code.get(code_m)
                    if arr_z is None:
                        arr_z = [False] * n_days
                        zz500_univ_by_code[code_m] = arr_z
                    arr_z[idx] = True
        finally:
            z_cur.close()

    if has_industries:
        ind_cur = exec_raw(
            f"SELECT code, effective_date, industry FROM {table_prefix}industries ORDER BY code ASC, effective_date ASC"
        )
        try:
            ind_rows_by_code: dict[str, list[tuple[str, str]]] = {}
            for ir in ind_cur:
                c_key = str(ir[0])
                if c_key in series_map and _valid_stamp(str(ir[1])) and ir[2]:
                    ind_rows_by_code.setdefault(c_key, []).append((str(ir[1]), str(ir[2])))
        finally:
            ind_cur.close()
        for c_key, timeline in ind_rows_by_code.items():
            s_obj = series_map[c_key]
            arr: list[str | None] = [None] * n_days
            pos = 0
            cur_ind: str | None = None
            effective = [None] * n_days
            for idx_d, d_str in enumerate(dates):
                while pos < len(timeline) and timeline[pos][0] <= d_str:
                    cur_ind = _clean_classified_industry(timeline[pos][1])
                    pos += 1
                arr[idx_d] = cur_ind
                if cur_ind is not None:
                    effective[idx_d] = timeline[pos - 1][0]
            if any(x is not None for x in arr):
                s_obj.industry = arr
                s_obj.ind_eff_date = effective

    raw_financials = {} if has_financials else None
    if has_financials:
        fin_sql = (
            f"""
            SELECT code, stat_date, pub_date, roe_ytd_pct, revenue_yoy_pct, net_profit_yoy_pct,
                   parent_profit_yoy_pct, cfo_to_or_pct, debt_ratio_pct
            FROM {table_prefix}financials
            ORDER BY code ASC, pub_date ASC, stat_date ASC
            """
            if has_financial_ext_cols
            else f"""
            SELECT code, stat_date, pub_date, roe_ytd_pct, revenue_yoy_pct, net_profit_yoy_pct, parent_profit_yoy_pct
            FROM {table_prefix}financials
            ORDER BY code ASC, pub_date ASC, stat_date ASC
            """
        )
        fin_cur = exec_raw(fin_sql)
        try:
            for fr in fin_cur:
                c_key = str(fr[0])
                stat_d, pub_d = str(fr[1]), str(fr[2])
                if c_key in series_map and _valid_stamp(stat_d) and _valid_stamp(pub_d) and stat_d <= pub_d:
                    raw_financials.setdefault(c_key, []).append((pub_d, stat_d, dict(
                        profit_yoy=_clean_finite(fr[6]) if fr[6] is not None else _clean_finite(fr[5]),
                        revenue_yoy=_clean_finite(fr[4]),
                        cfo_to_or=_clean_finite(fr[7]) if has_financial_ext_cols else None,
                        debt_ratio=_clean_finite(fr[8]) if has_financial_ext_cols else None,
                        roe=_clean_finite(fr[3]),
                    )))
        finally:
            fin_cur.close()
        day_ordinals = [date.fromisoformat(d).toordinal() for d in dates] if raw_financials else []
        for c_key, ftimeline in raw_financials.items():
            s_obj = series_map[c_key]
            py_arr: list[float | None] = [None] * n_days
            ry_arr: list[float | None] = [None] * n_days
            cfo_arr: list[float | None] = [None] * n_days
            debt_arr: list[float | None] = [None] * n_days
            pos = 0
            report = None
            valid_through = 0
            s_obj.fin_stat_date = [None] * n_days
            s_obj.fin_pub_date = [None] * n_days
            s_obj.reports = [None] * n_days
            for idx_d, d_str in enumerate(dates):
                while pos < len(ftimeline) and ftimeline[pos][0] <= d_str:
                    report = _research_report(*ftimeline[pos]).merge(report)
                    valid_through = date.fromisoformat(report.stat).toordinal() + _FIN_REPORT_MAX_AGE_DAYS
                    pos += 1
                if report is not None and day_ordinals[idx_d] <= valid_through:
                    s_obj.fin_stat_date[idx_d] = report.stat
                    s_obj.fin_pub_date[idx_d] = report.pub
                    # 历史评分仍沿用 PE/PB 推算口径，报告 ROE 单独留给实时截面合并。
                    s_obj.reports[idx_d] = report
                    py_arr[idx_d], ry_arr[idx_d], cfo_arr[idx_d], debt_arr[idx_d], _ = report.values
            s_obj.profit_yoy = py_arr
            s_obj.revenue_yoy = ry_arr
            s_obj.cfo_to_or = cfo_arr
            s_obj.debt_ratio = debt_arr

    for s_item in series_map.values():
        _build_series_prefixes(s_item)

    bench = series_map.get(BENCHMARK_CODE)
    rsrs_mod, ma20, ma60 = _compute_benchmark_regime(bench, n_days)

    has_hs300_active = bool(
        has_pit_members
        and member_counts is not None
        and any(c > 0 for c in member_counts)
    )
    has_zz500_active = bool(
        has_zz500_members
        and zz500_member_counts is not None
        and any(c > 0 for c in zz500_member_counts)
    )
    csi800_member_counts: list[int] | None = None
    has_csi800_active = False
    if (
        has_zz500_active
        and has_hs300_active
        and member_counts is not None
        and zz500_member_counts is not None
        and hs300_seen_by_day is not None
        and zz500_seen_by_day is not None
    ):
        csi800_member_counts = [
            len(hs300_seen_by_day[i] | zz500_seen_by_day[i])
            if (member_counts[i] > 0 and zz500_member_counts[i] > 0)
            else 0
            for i in range(n_days)
        ]
        has_csi800_active = any(c > 0 for c in csi800_member_counts)

    avail_list: list[str] = []
    if has_hs300_active:
        avail_list.append("hs300")
    if has_zz500_active:
        avail_list.append("zz500")
        if has_csi800_active:
            avail_list.append("csi800")
    available_pools = tuple(avail_list)

    u_mode = "pit_weekly" if has_pit_members else "research_static"
    u_label = "沪深300历史周名单" if has_pit_members else "历史研究库静态样本池"
    hs300_panel = _MarketPanel(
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
        member_counts=member_counts,
        expected_members=300,
        raw_financials=raw_financials,
        available_pools=available_pools,
    )
    panels: dict[str, _MarketPanel] = {"hs300": hs300_panel}

    if has_zz500_active and zz500_member_counts is not None:
        zz500_series: dict[str, _Series] = {}
        for code_s, s_obj in series_map.items():
            if s_obj.is_etf:
                z_univ = [True] * n_days
            else:
                existing_z = zz500_univ_by_code.get(code_s)
                z_univ = existing_z if existing_z is not None else [False] * n_days
            zz500_series[code_s] = _clone_series_with_universe(s_obj, z_univ)
        panels["zz500"] = _MarketPanel(
            dates=dates,
            date_idx=date_idx,
            series=zz500_series,
            bench_code=BENCHMARK_CODE,
            data_source=data_source,
            rsrs_mod=rsrs_mod,
            bench_ma20=ma20,
            bench_ma60=ma60,
            universe_mode="pit_weekly",
            universe_label="中证500历史周名单",
            revision=revision,
            member_counts=zz500_member_counts,
            expected_members=500,
            raw_financials=raw_financials,
            available_pools=available_pools,
        )

    if has_csi800_active and csi800_member_counts is not None:
        csi800_series: dict[str, _Series] = {}
        for code_s, s_obj in series_map.items():
            if s_obj.is_etf:
                c_univ = [True] * n_days
            else:
                h_arr = s_obj.in_universe
                z_arr = zz500_univ_by_code.get(code_s)
                if z_arr is None:
                    c_univ = [h_arr[i] and csi800_member_counts[i] > 0 for i in range(n_days)]
                else:
                    c_univ = [(h_arr[i] or z_arr[i]) and csi800_member_counts[i] > 0 for i in range(n_days)]
            csi800_series[code_s] = _clone_series_with_universe(s_obj, c_univ)
        panels["csi800"] = _MarketPanel(
            dates=dates,
            date_idx=date_idx,
            series=csi800_series,
            bench_code=BENCHMARK_CODE,
            data_source=data_source,
            rsrs_mod=rsrs_mod,
            bench_ma20=ma20,
            bench_ma60=ma60,
            universe_mode="pit_weekly",
            universe_label="中证800历史周名单",
            revision=revision,
            member_counts=csi800_member_counts,
            expected_members=800,
            raw_financials=raw_financials,
            available_pools=available_pools,
        )

    return _ResearchPanelBundle(panels=panels)


def _stream_research_panel_from_cursor(
    exec_raw,
    *,
    table_prefix: str,
    has_securities: bool,
    has_member_tables: bool,
    has_zz500_tables: bool = False,
    has_amount: bool = True,
    has_industries: bool = False,
    has_financials: bool = False,
    data_source: str,
    revision: str,
) -> _MarketPanel | None:
    """以只读元组游标流式构建历史研究面板（兼容单池调用，默认返回沪深300视图）。"""
    bundle = _stream_research_bundle_from_cursor(
        exec_raw,
        table_prefix=table_prefix,
        has_securities=has_securities,
        has_member_tables=has_member_tables,
        has_zz500_tables=has_zz500_tables,
        has_amount=has_amount,
        has_industries=has_industries,
        has_financials=has_financials,
        data_source=data_source,
        revision=revision,
    )
    return bundle.get("hs300") if bundle is not None else None


def _load_research_panel(db, pool: str = "hs300") -> _MarketPanel | None:
    """从 PostgreSQL research.* 或同目录只读 SQLite research.sqlite3 流式载入多池历史周成分无前视面板（带 Singleflight 防并发风暴）。"""
    if pool not in ("hs300", "zz500", "csi800"):
        return None
    probed = _probe_research_store(db)
    if probed is None:
        return None
    is_pg, cache_key, rev, sq_path = probed

    now_m = time.monotonic()
    is_leader = False
    with _PANEL_LOCK:
        hit = _PANEL_CACHE.get(cache_key)
        if hit is not None and now_m < hit[0]:
            cached_obj = hit[1]
            if isinstance(cached_obj, _ResearchPanelBundle):
                return cached_obj.get(pool)
            return cached_obj if pool == "hs300" else None  # type: ignore[return-value]
        epoch = _CACHE_EPOCH
        flight_key = f"{epoch}:{cache_key}"
        flight = _PANEL_INFLIGHT.get(flight_key)
        if flight is None:
            flight = _PanelFlight()
            _PANEL_INFLIGHT[flight_key] = flight
            is_leader = True

    if not is_leader:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        res_obj = flight.value
        if isinstance(res_obj, _ResearchPanelBundle):
            return res_obj.get(pool)
        return res_obj if pool == "hs300" else None  # type: ignore[return-value]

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
                    WHERE table_schema = 'research'
                      AND table_name IN ('securities', 'calendar', 'weeks', 'members', 'zz500_weeks', 'zz500_members', 'industries', 'financials')
                    """
                ).fetchall()
            }
            has_amount = (
                db.execute(
                    """
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'research' AND table_name = 'bars' AND column_name = 'amount'
                    LIMIT 1
                    """
                ).fetchone()
                is not None
            )
            has_financials = "financials" in meta_tbls
            has_financial_ext_cols = bool(
                has_financials
                and int(
                    db.execute(
                        """
                        SELECT COUNT(*) FROM information_schema.columns
                        WHERE table_schema = 'research'
                          AND table_name = 'financials'
                          AND column_name IN ('cfo_to_or_pct', 'debt_ratio_pct')
                        """
                    ).fetchone()[0]
                )
                == 2
            )
            bundle = _stream_research_bundle_from_cursor(
                exec_fn,
                table_prefix="research.",
                has_securities="securities" in meta_tbls,
                has_member_tables={"calendar", "weeks", "members"}.issubset(meta_tbls),
                has_zz500_tables={"calendar", "zz500_weeks", "zz500_members"}.issubset(meta_tbls),
                has_amount=has_amount,
                has_industries="industries" in meta_tbls,
                has_financials=has_financials,
                has_financial_ext_cols=has_financial_ext_cols,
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
                has_amount = any(
                    str(r[1]) == "amount"
                    for r in rdb.execute("PRAGMA table_info(bars)").fetchall()
                )
                has_financials = "financials" in meta_tbls
                has_financial_ext_cols = bool(
                    has_financials
                    and {"cfo_to_or_pct", "debt_ratio_pct"}.issubset(
                        {str(r[1]) for r in rdb.execute("PRAGMA table_info(financials)").fetchall()}
                    )
                )
                bundle = _stream_research_bundle_from_cursor(
                    lambda sql: rdb.execute(sql),
                    table_prefix="",
                    has_securities="securities" in meta_tbls,
                    has_member_tables={"calendar", "weeks", "members"}.issubset(meta_tbls),
                    has_zz500_tables={"calendar", "zz500_weeks", "zz500_members"}.issubset(meta_tbls),
                    has_amount=has_amount,
                    has_industries="industries" in meta_tbls,
                    has_financials=has_financials,
                    has_financial_ext_cols=has_financial_ext_cols,
                    data_source="research_sqlite",
                    revision=rev,
                )
    except BaseException as exc:
        with _PANEL_LOCK:
            flight.error = exc
            _PANEL_INFLIGHT.pop(flight_key, None)
            flight.event.set()
        raise

    with _PANEL_LOCK:
        if bundle is not None and epoch == _CACHE_EPOCH:
            _cache_put(_PANEL_CACHE, cache_key, bundle, 900.0, _PANEL_CACHE_MAX)
        flight.value = bundle
        _PANEL_INFLIGHT.pop(flight_key, None)
        flight.event.set()
    return bundle.get(pool) if bundle is not None else None


def _load_research_pg_panel(db, pool: str = "hs300") -> _MarketPanel | None:
    """兼容旧函数名：统一委托至支持 PostgreSQL 与只读 SQLite 的 _load_research_panel。"""
    return _load_research_panel(db, pool=pool)


_UNCLASSIFIED_INDUSTRIES = frozenset(
    ("", "—", "-", "未知", "行业未知", "未分类", "未分类行业", "ETF", "ETF（未穿透）", "场内ETF")
)


def _clean_classified_industry(raw: object) -> str | None:
    """规范化有效已知行业名称；空值、占位符与 ETF 返回 None，绝不把未分类标的误合并为同一行业。"""
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt or txt in _UNCLASSIFIED_INDUSTRIES:
        return None
    return txt


def _series_industry_at(s: _Series | None, t: int) -> str | None:
    if s is None or s.industry is None or not (0 <= t < len(s.industry)):
        return None
    return s.industry[t]


def _apply_industry_exposure_cap(
    items: list[tuple[str, float]],
    *,
    industry_cap: float,
    kept_weights_by_industry: dict[str, float],
    industry_of,
) -> list[tuple[str, float, bool]]:
    """按单行业仓位上限等比缩减同赛道新开仓权重（参考 GroupExposure）；超出额度留作现金，绝不强塞次优股。"""
    if not items or industry_cap >= 0.9999:
        return [(code, w, False) for code, w in items]
    weights = [w for _, w in items]
    clipped = [False] * len(items)
    groups: dict[str, list[int]] = {}
    for idx, (code, w) in enumerate(items):
        if w <= 0.0:
            continue
        ind = industry_of(code)
        if ind is None:
            continue
        groups.setdefault(ind, []).append(idx)
    for ind, idxs in groups.items():
        kept_w = max(0.0, float(kept_weights_by_industry.get(ind, 0.0)))
        room = max(0.0, industry_cap - kept_w)
        new_sum = math.fsum(weights[i] for i in idxs)
        if new_sum > room + 1e-12:
            scale = room / new_sum if new_sum > 0.0 else 0.0
            for i in idxs:
                weights[i] = weights[i] * scale
                clipped[i] = True
    return [(items[i][0], weights[i], clipped[i]) for i in range(len(items))]


def _compute_drawdown_basket_targets(
    *,
    panel,
    t: int,
    strategy_id: str,
    kept_codes: list[str],
    picks: list[dict],
    ranked_hints: dict[str, float] | None,
    max_pos: int,
    single_cap: float,
    industry_cap: float,
    exposure_scale: float,
    industry_of,
) -> tuple[dict[str, tuple[float, bool]], dict[str, tuple[float, bool]]]:
    """计算组合回撤半仓刹车时续持仓位与新入场仓位的统一目标权重（按满席配额×exposure_scale，连续触发严格幂等）。"""
    basket_codes = [*kept_codes, *(it["code"] for it in picks)]
    if not basket_codes or max_pos <= 0:
        return {}, {}

    def _hint(code: str) -> float:
        if ranked_hints and code in ranked_hints:
            return float(ranked_hints[code])
        if strategy_id == "adaptive_alpha":
            s_obj = panel.series.get(code)
            vol20 = _series_vol(s_obj, t, 20) if s_obj is not None else None
            return 1.0 / max(float(vol20) if vol20 is not None else 0.02, 0.012)
        return 1.0

    h_sum = math.fsum(_hint(c) for c in basket_codes) or 1.0
    basket_budget = (len(basket_codes) / max_pos) * exposure_scale
    pre_pairs = [
        (c, min(single_cap, (_hint(c) / h_sum) * basket_budget))
        for c in basket_codes
    ]
    capped = _apply_industry_exposure_cap(
        pre_pairs,
        industry_cap=industry_cap,
        kept_weights_by_industry={},
        industry_of=industry_of,
    )
    kept_set = set(kept_codes)
    kept_targets: dict[str, tuple[float, bool]] = {}
    pick_targets: dict[str, tuple[float, bool]] = {}
    for code, w, clipped in capped:
        if code in kept_set:
            kept_targets[code] = (w, clipped)
        else:
            pick_targets[code] = (w, clipped)
    return kept_targets, pick_targets


_FIN_PUB_KEYS = ("fin_pub_date", "financial_pub_date", "pub_date", "report_pub_date")
_FIN_STAT_KEYS = ("fin_stat_date", "financial_stat_date", "stat_date", "report_date")
_FIN_REPORT_MAX_AGE_DAYS = 240


def _extract_fin_dates(row: dict) -> tuple[bool, str | None, str | None]:
    """返回是否声明披露日、披露日与报告期。别名冲突不允许退回无日期兼容路径。"""
    dates = []
    for keys in (_FIN_PUB_KEYS, _FIN_STAT_KEYS):
        value = None
        for key in keys:
            candidate = row.get(key)
            if candidate is None or candidate == "":
                continue
            if not isinstance(candidate, str) or (value is not None and candidate != value):
                return True, None, None
            value = candidate
        dates.append(value)
    return any(key in row for key in _FIN_PUB_KEYS), dates[0], dates[1]


def _report_valid(stat, pub, day) -> bool:
    return (_valid_stamp(stat) and _valid_stamp(pub) and _valid_stamp(day) and stat <= pub <= day
            and (date.fromisoformat(day) - date.fromisoformat(stat)).days <= _FIN_REPORT_MAX_AGE_DAYS)


def _chart_financials_at(row: dict, day: str, *, snapshot: bool = False) -> _Report | None:
    _, pub, stat = _extract_fin_dates(row)
    if not _report_valid(stat, pub, day):
        return None
    py_key, alt_py = ("net_profit_yoy", "profit_yoy") if snapshot else ("profit_yoy", "net_profit_yoy")
    values = (
        _clean_finite(row.get(py_key) if row.get(py_key) is not None else row.get(alt_py)),
        _clean_finite(row.get("revenue_yoy")),
        _clean_finite(row.get("cfo_to_or") if row.get("cfo_to_or") is not None else row.get("cfo_to_or_pct")),
        _clean_finite(row.get("debt_ratio") if row.get("debt_ratio") is not None else row.get("debt_ratio_pct")),
        None if row.get("roe_undated") else _clean_finite(row.get("roe")),
    )
    if all(v is None for v in values):
        return None
    return _Report(stat, pub, values, tuple(pub if v is not None else None for v in values))


def _industry_at(row, day, *, snapshot=False):
    industry = _clean_classified_industry(row.get("industry"))
    effective = row.get("industry_effective_date") or row.get("effective_date")
    if effective is None:
        if snapshot:
            fetched = row.get("fetched_at")
            effective = (row.get("_fetched_day") or (fetched[:10] if isinstance(fetched, str) else None)
                         or row.get("trade_date") or day)
            if _valid_stamp(row.get("trade_date")) and row["trade_date"] > day:
                return None, None
        else:
            effective = day
    if industry is None or not _valid_stamp(effective) or effective > day:
        return None, None
    return industry, effective


def _research_report(pub, stat, facts):
    values = tuple(facts.get(key) for key in _FIN_FIELDS)
    return _Report(stat, pub, values, tuple(pub if v is not None else None for v in values))


def _report_fields(report: _Report, pe, pb) -> dict:
    fields = dict(zip(_FIN_FIELDS, report.values, strict=True))
    if fields["roe"] is None and pe and pe > 0 and pb and pb > 0:
        fields["roe"] = _clean_finite(pb / pe * 100)
    return dict(fields, fin_stat_date=report.stat, fin_pub_date=report.pub, reports=report)


def _chart_facts(day, bar, snapshots, pe, pb) -> dict:
    report = _chart_financials_at(bar, day)
    industry, effective = _industry_at(bar, day)
    for meta in snapshots:
        other = _chart_financials_at(meta, day, snapshot=True)
        report = report.merge(other) if report is not None else other
        ind, eff = _industry_at(meta, day, snapshot=True)
        if eff and (not effective or eff > effective):
            industry, effective = ind, eff
    fields = {"industry": industry, "ind_eff_date": effective}
    if report is not None:
        fields.update(_report_fields(report, pe, pb))
    elif pe and pe > 0 and pb and pb > 0:
        fields["roe"] = _clean_finite(pb / pe * 100)
    else:
        fields["roe"] = None
    return fields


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
            open_evidence=["unknown"] * n_days,
            open_tradable=[None] * n_days,
            industry=[None] * n_days,
            profit_yoy=[None] * n_days,
            revenue_yoy=[None] * n_days,
            cfo_to_or=[None] * n_days,
            debt_ratio=[None] * n_days,
            fin_stat_date=[None] * n_days,
            fin_pub_date=[None] * n_days,
            reports=[None] * n_days,
            ind_eff_date=[None] * n_days,
            snapshot=dict(meta),
        )
        # 截面行情仅能补同日估值，损坏或乱序快照一律禁止污染面板末日估值与财报。
        usable_meta = not meta.get("corrupt_quote") and not meta.get("out_of_order")
        meta_day = meta.get("trade_date") or meta.get("_fetched_day")
        dated = usable_meta and (not meta_day or (_valid_stamp(meta_day) and dates and meta_day == dates[-1]))
        snap_pe = _clean_finite(meta.get("pe_dynamic")) if dated else None
        snap_pb = _clean_finite(meta.get("pb")) if dated else None
        snap_turn = _clean_finite(meta.get("turnover_rate")) if dated else None
        is_etf_sym = market_feed.is_etf_code(code) or code in CORE_ETF_NAMES
        snap_st = False if is_etf_sym else bool(dated and meta.get("is_st", False))

        prev_c: float | None = None
        for b in bars:
            idx = date_idx.get(str(b["date"]))
            if idx is None:
                continue
            is_latest = idx == n_days - 1
            op = _clean_finite(b.get("open"))
            hi = _clean_finite(b.get("high"))
            lo = _clean_finite(b.get("low"))
            cl = _clean_finite(b.get("close"))
            vol_raw = _clean_finite(b.get("volume"))
            vol = vol_raw if (vol_raw is not None and vol_raw > 0.0) else 0.0
            turn_bar = _clean_finite(b.get("turnover_rate"))
            turn = turn_bar if turn_bar is not None else (snap_turn if is_latest else None)
            bar_pe = _clean_finite(b.get("pe_ttm"))
            if bar_pe is None:
                bar_pe = _clean_finite(b.get("pe"))
            bar_pb = _clean_finite(b.get("pb"))
            pe_v = bar_pe if bar_pe is not None else (snap_pe if is_latest else None)
            pb_v = bar_pb if bar_pb is not None else (snap_pb if is_latest else None)
            s.open[idx] = op
            s.high[idx] = hi
            s.low[idx] = lo
            s.close[idx] = cl
            s.adj_close[idx] = cl
            s.adj_open[idx] = op
            s.adj_high[idx] = hi
            s.adj_low[idx] = lo
            prev_raw = _clean_finite(b.get("previous_close"))
            s.prev_close[idx] = prev_raw if prev_raw is not None else prev_c
            s.volume[idx] = vol
            s.turnover[idx] = turn
            s.pe[idx] = pe_v
            s.pb[idx] = pb_v
            s.is_st[idx] = False if is_etf_sym else (bool(b["is_st"]) if "is_st" in b else (snap_st if is_latest else False))
            facts = _chart_facts(dates[idx], b, (meta,) if (is_latest and usable_meta) else (), pe_v, pb_v)
            for key, value in facts.items():
                getattr(s, key)[idx] = value
            # 收盘筛选仍要求有成交量；开盘只读独立状态和开盘印记。普通日线仅能作图表回测。
            s.tradable[idx] = cl is not None and cl > 0.0 and vol > 0.0 and ("tradable" not in b or b["tradable"] in (True, 1))
            if "open_tradable" in b or "tradable" in b:
                state = b["open_tradable"] if "open_tradable" in b else b["tradable"]
                s.open_tradable[idx] = bool(state) if state in (0, 1) else None
            elif "suspended" in b:
                s.open_tradable[idx] = not bool(b["suspended"])
            else:
                s.open_tradable[idx] = True if op is not None and op > 0 else None
            if b.get("price_basis") == "qfq" or b.get("adjusted") is True or meta.get("adjusted") is True:
                s.open_evidence[idx] = "adjusted_chart"
            elif b.get("price_basis") == "raw":
                s.open_evidence[idx] = "raw"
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


def _live_panel(cache_key, build):
    """相同面板的请求共享进行中的任务。失效后发起的请求不能继承旧任务的结果。"""
    with _PANEL_LOCK:
        cached = _PANEL_CACHE.get(cache_key)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        key = f"{_CACHE_EPOCH}:{cache_key}"
        epoch = _CACHE_EPOCH
        flight = _PANEL_INFLIGHT.get(key)
        leader = flight is None
        if leader:
            flight = _PanelFlight()
            _PANEL_INFLIGHT[key] = flight

    if not leader:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        return flight.value

    futures = []
    try:
        panel = build(futures)
        with _PANEL_LOCK:
            if epoch == _CACHE_EPOCH:
                _cache_put(_PANEL_CACHE, cache_key, panel, 300.0, _PANEL_CACHE_MAX)
            flight.value = panel
        return panel
    except BaseException as exc:
        flight.error = exc
        for task in futures:
            task.cancel()
        raise
    finally:
        with _PANEL_LOCK:
            _PANEL_INFLIGHT.pop(key, None)
            flight.event.set()


_FEED_UID_SEQ = itertools.count(1)
_FEED_UID_LOCK = threading.Lock()
_FEED_WEAK_UIDS: WeakKeyDictionary = WeakKeyDictionary()
_FEED_SLOT_UIDS: dict[int, int] = {}


def _feed_cache_token(feed: object) -> str:
    """缓存按行情源实例、自然日、交易时段和行情日期隔离。"""
    with _FEED_UID_LOCK:
        attrs = getattr(feed, "__dict__", None)
        if attrs is not None:
            pair = attrs.get("_quant_cache_pair")
            if pair is None or pair[0] != id(feed):
                pair = attrs["_quant_cache_pair"] = (id(feed), next(_FEED_UID_SEQ))
            uid = pair[1]
        elif type(feed).__hash__ is None or type(feed).__eq__ is not object.__eq__:
            # 弱键字典也遵循对象的哈希与相等规则，这类对象需要按身份单独绑定。
            uid = _FEED_SLOT_UIDS.get(id(feed))
            if uid is None:
                try:
                    finalize(feed, _FEED_SLOT_UIDS.pop, id(feed), None)
                except TypeError:
                    return f"ephemeral:{next(_FEED_UID_SEQ)}"
                uid = _FEED_SLOT_UIDS[id(feed)] = next(_FEED_UID_SEQ)
        else:
            try:
                uid = _FEED_WEAK_UIDS.get(feed)
                if uid is None:
                    uid = next(_FEED_UID_SEQ)
                    _FEED_WEAK_UIDS[feed] = uid
            except TypeError:
                return f"ephemeral:{next(_FEED_UID_SEQ)}"
    now = _now_iso(feed if hasattr(feed, "_now") else None)
    phase = "pre" if now[11:] < "09:30:00" else "intra" if now[11:] < "15:00:00" else "closed"
    return f"{uid}:{now[:10]}:{phase}:{getattr(feed, 'trade_date', None)}"


def _load_etf_panel(feed: market_feed.MarketFeed, *, limit: int = 640) -> _MarketPanel:
    cache_key = f"etf_panel:{_feed_cache_token(feed)}:{limit}"

    def build(futs):
        codes = [c for c, _, _ in CORE_ETFS]
        try:
            quotes = feed.batch_quotes(codes)
        except market_feed.MarketDataError:
            quotes = {}

        def _fetch_one(code: str) -> tuple[str, tuple[str, list[dict], dict] | None, str | None]:
            try:
                ch = feed.stock_chart(code, period="day", limit=limit)
            except market_feed.MarketDataError as exc:
                return code, None, str(exc) or "日K行情暂不可用"
            bars = ch.get("bars") if isinstance(ch, dict) else None
            if not isinstance(bars, list) or not bars:
                return code, None, "缺少有效历史日K"
            q = quotes.get(code, {}) if isinstance(quotes, dict) else {}
            name = str(q.get("name") or CORE_ETF_NAMES[code])
            return code, (name, bars, {"is_st": False, "adjusted": ch.get("adjusted")}), None

        charts: dict[str, tuple[str, list[dict], dict]] = {}
        missing: list[str] = []
        errors: list[str] = []
        futs.extend(_QUANT_EXEC.submit(_fetch_one, c) for c in codes)
        for fut in futs:
            code, item, err = fut.result()
            if item is None:
                missing.append(code)
                if err:
                    errors.append(f"{code}: {err}")
            else:
                charts[code] = item

        # 严禁缩减核心 ETF 池或缓存残缺面板，任意 1 只缺日K即整体拒绝。
        if missing or len(charts) != len(CORE_ETFS):
            detail = errors[0] if errors else "历史日K缺失"
            raise market_feed.MarketDataError(f"核心 ETF 历史日K未齐备（缺失 {', '.join(missing)}）：{detail}")

        return _build_panel_from_charts(charts, bench_code=BENCHMARK_CODE, data_source="live_etf")

    return _live_panel(cache_key, build)


def _load_live_stock_panel(
    feed: market_feed.MarketFeed,
    pool: str,
    *,
    extra_codes: list[str] | None = None,
    max_stocks: int = 36,
    limit: int = LIVE_STOCK_CHART_LIMIT,
) -> _MarketPanel:
    """当未挂载 research.bars 或用户选择了中证500/创业板时，按流动性和持仓并行拉取实时池日线面板。"""
    extra_sorted = tuple(sorted(set(extra_codes or ())))
    cache_key = f"live_pool:{_feed_cache_token(feed)}:{pool}:{max_stocks}:{limit}:{extra_sorted}"

    def build(futs):
        pool_items = feed.pool_snapshot(pool)
        expected = getattr(pool_items, "expected", None)
        is_sample = bool(getattr(pool_items, "sample", False))
        if expected is not None and not is_sample and len(pool_items) != expected:
            raise market_feed.MarketDataError(f"股票池 {pool} 报价仅有 {len(pool_items)}/{expected} 只，暂停排名")
        if is_sample and expected is not None and len(pool_items) < max(1, int(expected * 0.8)):
            raise market_feed.MarketDataError(f"股票池 {pool} 抽样报价仅有 {len(pool_items)}/{expected} 只，暂停排名")
        clean_items = [
            it for it in pool_items
            if it.get("code") and not it.get("is_st") and workbench_v2._usable_quote(it, allow_stale=True)
        ]
        clean_items.sort(key=lambda x: float(x.get("amount_yuan") or 0.0), reverse=True)
        selected: dict[str, dict] = {}
        for it in clean_items[:max_stocks]:
            selected[str(it["code"])] = it
        for code in extra_sorted:
            if code not in selected:
                found = next((x for x in pool_items if x.get("code") == code), None)
                raw_meta = found if found is not None else feed.batch_quotes([code]).get(code)
                if raw_meta is not None:
                    if workbench_v2._usable_quote(raw_meta, allow_stale=True):
                        selected[code] = raw_meta
                    else:
                        # 持仓股即使当日快照损坏仍需拉取历史日K，但剥离损坏估值字段。
                        selected[code] = {"code": code, "name": raw_meta.get("name") or code, "corrupt_quote": True}

        codes_to_fetch = list(selected.keys())
        if BENCHMARK_CODE not in selected:
            codes_to_fetch.append(BENCHMARK_CODE)

        def _fetch_chart(code: str) -> tuple[str, list[dict] | None]:
            try:
                ch = feed.stock_chart(code, period="day", limit=limit)
                bars = ch.get("bars") if isinstance(ch, dict) else None
                if isinstance(bars, list) and ch.get("adjusted") is True:
                    bars = [dict(bar, adjusted=True) for bar in bars]
                return code, bars if isinstance(bars, list) and bars else None
            except market_feed.MarketDataError:
                return code, None

        charts: dict[str, tuple[str, list[dict], dict]] = {}
        futs.extend(_QUANT_EXEC.submit(_fetch_chart, c) for c in codes_to_fetch)
        for fut in futs:
            code, bars = fut.result()
            if not bars:
                continue
            meta = selected.get(code, {})
            name = str(meta.get("name") or CORE_ETF_NAMES.get(code, code))
            charts[code] = (name, bars, {**meta, "_fetched_day": _now_iso(feed)[:10]})

        # 缺历史不能当作持仓跌出排名，也不能在缩小后的股票池上继续计算信号。
        missing = set(codes_to_fetch).union(extra_sorted).difference(charts)
        if missing or not any(c != BENCHMARK_CODE for c in charts):
            raise market_feed.MarketDataError(f"股票池 {pool} 历史日K未齐备，暂停排名和回测")

        return _build_panel_from_charts(charts, bench_code=BENCHMARK_CODE, data_source=f"live_pool:{pool}")

    return _live_panel(cache_key, build)


def _load_stitched_research_live_stock_panel(
    db,
    feed: market_feed.MarketFeed,
    pool: str,
    *,
    extra_codes: list[str] | None = None,
    limit: int = LIVE_STOCK_CHART_LIMIT,
) -> _MarketPanel | None:
    """优先使用本地/PG research.bars (<=T-1) + 单次实时 pool_snapshot (T) 零风暴拼接全成分股面板，消除实盘舱 max_stocks=36 截断；
    若无就绪研究库、为合成小样本夹具或研究库滞后超过 12 自然日，返回 None 回退原有实时图表路径。"""
    if pool not in ("hs300", "zz500", "csi800"):
        return None
    res_panel = _load_research_panel(db, pool)
    if res_panel is None or not res_panel.dates:
        return None
    t_res_end = len(res_panel.dates) - 1
    res_end_day = res_panel.dates[t_res_end]
    active_res_cnt = sum(
        1 for s in res_panel.series.values() if not s.is_etf and s.in_universe[t_res_end]
    )
    if active_res_cnt < 100:
        return None
    today_str = _now_iso(feed)[:10]
    gap_days = (date.fromisoformat(today_str) - date.fromisoformat(res_end_day)).days
    if not (-1 <= gap_days <= 12):
        return None

    extra_sorted = tuple(sorted(set(extra_codes or ())))
    cache_key = f"live_pool:{_feed_cache_token(feed)}:{pool}:res_full:{res_panel.revision}:{limit}:{extra_sorted}"

    def build(futs):
        pool_items = feed.pool_snapshot(pool)
        expected = getattr(pool_items, "expected", None)
        is_sample = bool(getattr(pool_items, "sample", False))
        if expected is not None and not is_sample and len(pool_items) != expected:
            raise market_feed.MarketDataError(f"股票池 {pool} 报价仅有 {len(pool_items)}/{expected} 只，暂停排名")
        if is_sample and expected is not None and len(pool_items) < max(1, int(expected * 0.8)):
            raise market_feed.MarketDataError(f"股票池 {pool} 抽样报价仅有 {len(pool_items)}/{expected} 只，暂停排名")

        selected: dict[str, dict] = {}
        for it in pool_items:
            if it.get("code") and not it.get("is_st") and workbench_v2._usable_quote(it, allow_stale=True):
                selected[str(it["code"])] = it
        for code in extra_sorted:
            if code not in selected:
                found = next((x for x in pool_items if x.get("code") == code), None)
                raw_meta = found if found is not None else feed.batch_quotes([code]).get(code)
                if raw_meta is not None:
                    if workbench_v2._usable_quote(raw_meta, allow_stale=True):
                        selected[code] = raw_meta
                    else:
                        selected[code] = {"code": code, "name": raw_meta.get("name") or code, "corrupt_quote": True}

        def _fetch_chart(code: str) -> tuple[str, list[dict] | None]:
            try:
                ch = feed.stock_chart(code, period="day", limit=limit)
                bars = ch.get("bars") if isinstance(ch, dict) else None
                if isinstance(bars, list) and ch.get("adjusted") is True:
                    bars = [dict(bar, adjusted=True) for bar in bars]
                return code, bars if isinstance(bars, list) and bars else None
            except market_feed.MarketDataError:
                return code, None

        _, live_bench_bars = _fetch_chart(BENCHMARK_CODE)
        bench_bars = live_bench_bars
        bench_from_live_chart = bool(live_bench_bars and len(live_bench_bars) >= 2)
        if not bench_bars:
            s_bench = res_panel.series.get(BENCHMARK_CODE)
            if s_bench is not None:
                bench_meta = selected.get(BENCHMARK_CODE)
                if bench_meta is None:
                    try:
                        bench_meta = feed.batch_quotes([BENCHMARK_CODE]).get(BENCHMARK_CODE)
                    except market_feed.MarketDataError:
                        bench_meta = None
                b_w_start = max(0, len(res_panel.dates) - limit)
                b_last_i = t_res_end
                while b_last_i >= b_w_start and (
                    not s_bench.close[b_last_i]
                    or not s_bench.adj_close[b_last_i]
                    or s_bench.close[b_last_i] <= 0
                    or s_bench.adj_close[b_last_i] <= 0
                ):
                    b_last_i -= 1
                if b_last_i >= b_w_start and (b_last_i - b_w_start) >= 30:
                    b_raw_end = float(s_bench.close[b_last_i])
                    b_adj_end = float(s_bench.adj_close[b_last_i])
                    b_q_day = (
                        str(bench_meta.get("trade_date") or "")
                        if (isinstance(bench_meta, dict) and workbench_v2._usable_quote(bench_meta, allow_stale=True))
                        else ""
                    )
                    b_append = bool(b_q_day and b_q_day > res_panel.dates[b_last_i])
                    if b_append and not workbench_v2._are_adjacent_trading_days(db, res_panel.dates[b_last_i], b_q_day):
                        b_append = False
                        b_q_day = ""
                    b_pc = _clean_finite(bench_meta.get("prev_close")) if (b_append and isinstance(bench_meta, dict)) else None
                    b_k = (b_pc / b_adj_end) if (b_append and b_pc is not None and b_pc > 0.0) else (b_raw_end / b_adj_end)
                    stitched_bench: list[dict] = []
                    for idx_b in range(b_w_start, b_last_i + 1):
                        ac_b = s_bench.adj_close[idx_b]
                        ao_b = s_bench.adj_open[idx_b]
                        ah_b = s_bench.adj_high[idx_b]
                        al_b = s_bench.adj_low[idx_b]
                        if ac_b is None or ao_b is None or ah_b is None or al_b is None or ac_b <= 0:
                            continue
                        stitched_bench.append(
                            {
                                "date": res_panel.dates[idx_b],
                                "open": float(ao_b) * b_k,
                                "high": float(ah_b) * b_k,
                                "low": float(al_b) * b_k,
                                "close": float(ac_b) * b_k,
                                "volume": float(s_bench.volume[idx_b] or 0.0) / 100.0,
                                "tradable": bool(s_bench.tradable[idx_b]),
                                "adjusted": True,
                            }
                        )
                    if b_append and isinstance(bench_meta, dict):
                        px_b = float(bench_meta["price"])
                        op_b = _clean_finite(bench_meta.get("open")) or px_b
                        hi_b = _clean_finite(bench_meta.get("high")) or max(op_b, px_b)
                        lo_b = _clean_finite(bench_meta.get("low")) or min(op_b, px_b)
                        vol_b = _clean_finite(bench_meta.get("volume_lots")) or 0.0
                        stitched_bench.append(
                            {
                                "date": b_q_day,
                                "open": op_b,
                                "high": max(hi_b, op_b, px_b),
                                "low": min(lo_b, op_b, px_b),
                                "close": px_b,
                                "previous_close": b_pc,
                                "volume": vol_b,
                                "tradable": vol_b > 0.0,
                                "price_basis": "raw",
                            }
                        )
                        selected.setdefault(BENCHMARK_CODE, bench_meta)
                    bench_bars = stitched_bench or None
        if not bench_bars:
            raise market_feed.MarketDataError(f"基准 {BENCHMARK_CODE} 历史日K未齐备，暂停排名和回测")
        live_end_day = str(bench_bars[-1]["date"])
        bench_prev_day = (
            str(bench_bars[-2]["date"])
            if (
                bench_from_live_chart
                and 0 < (date.fromisoformat(live_end_day) - date.fromisoformat(str(bench_bars[-2]["date"]))).days <= 15
            )
            else None
        )
        fetched_day = _now_iso(feed)[:10]

        charts: dict[str, tuple[str, list[dict], dict]] = {
            BENCHMARK_CODE: (
                str(selected.get(BENCHMARK_CODE, {}).get("name") or CORE_ETF_NAMES.get(BENCHMARK_CODE, BENCHMARK_CODE)),
                bench_bars,
                {**selected.get(BENCHMARK_CODE, {}), "_fetched_day": fetched_day},
            )
        }
        need_http_codes: list[str] = []
        w_start = max(0, len(res_panel.dates) - limit)

        for code, meta in selected.items():
            if code == BENCHMARK_CODE:
                continue
            s_res = res_panel.series.get(code)
            if s_res is None:
                need_http_codes.append(code)
                continue
            last_i = t_res_end
            while last_i >= w_start and (
                res_panel.dates[last_i] > live_end_day
                or not s_res.close[last_i]
                or not s_res.adj_close[last_i]
                or s_res.close[last_i] <= 0
                or s_res.adj_close[last_i] <= 0
            ):
                last_i -= 1
            if last_i < w_start or (last_i - w_start) < 30:
                need_http_codes.append(code)
                continue

            need_append_live = live_end_day > res_panel.dates[last_i]
            if need_append_live and not (
                (bench_prev_day is not None and res_panel.dates[last_i] == bench_prev_day)
                or workbench_v2._are_adjacent_trading_days(db, res_panel.dates[last_i], live_end_day)
            ):
                need_http_codes.append(code)
                continue
            vol_meta = _clean_finite(meta.get("volume_lots"))
            is_suspended_live = (
                meta.get("tradable") is False
                or (vol_meta is not None and vol_meta == 0.0 and not meta.get("volume_unknown"))
            )
            if need_append_live and (
                meta.get("corrupt_quote")
                or (str(meta.get("trade_date") or "") != live_end_day and not is_suspended_live)
            ):
                need_http_codes.append(code)
                continue

            raw_end_cl = float(s_res.close[last_i])
            adj_end_cl = float(s_res.adj_close[last_i])
            pc_live = _clean_finite(meta.get("prev_close")) if need_append_live else None
            if need_append_live and pc_live is not None and pc_live > 0.0 and not is_suspended_live:
                k_qfq = pc_live / adj_end_cl
            else:
                k_qfq = raw_end_cl / adj_end_cl

            res_ind = s_res.industry
            res_ind_eff = s_res.ind_eff_date
            res_f_pub = s_res.fin_pub_date
            res_f_stat = s_res.fin_stat_date
            res_pyoy = s_res.profit_yoy
            res_ryoy = s_res.revenue_yoy
            res_cfo = s_res.cfo_to_or
            res_debt = s_res.debt_ratio

            stitched_bars: list[dict] = []
            for idx_b in range(w_start, last_i + 1):
                ac = s_res.adj_close[idx_b]
                ao = s_res.adj_open[idx_b]
                ah = s_res.adj_high[idx_b]
                al = s_res.adj_low[idx_b]
                if ac is None or ao is None or ah is None or al is None or ac <= 0:
                    continue
                bar_row: dict = {
                    "date": res_panel.dates[idx_b],
                    "open": float(ao) * k_qfq,
                    "high": float(ah) * k_qfq,
                    "low": float(al) * k_qfq,
                    "close": float(ac) * k_qfq,
                    # research.bars.volume 单位为「股」，实时快照 volume_lots / K线接口 / _close_updates 单位均为「手(100股)」。
                    "volume": float(s_res.volume[idx_b] or 0.0) / 100.0,
                    "turnover_rate": s_res.turnover[idx_b],
                    "pe_ttm": s_res.pe[idx_b],
                    "pb": s_res.pb[idx_b],
                    "is_st": bool(s_res.is_st[idx_b]),
                    "tradable": bool(s_res.tradable[idx_b]),
                    "adjusted": True,
                }
                if res_ind is not None and res_ind[idx_b]:
                    bar_row["industry"] = res_ind[idx_b]
                    if res_ind_eff is not None and res_ind_eff[idx_b]:
                        bar_row["industry_effective_date"] = res_ind_eff[idx_b]
                if res_f_pub is not None and res_f_pub[idx_b] and res_f_stat is not None and res_f_stat[idx_b]:
                    bar_row["financial_pub_date"] = res_f_pub[idx_b]
                    bar_row["fin_stat_date"] = res_f_stat[idx_b]
                    bar_row["profit_yoy"] = res_pyoy[idx_b] if res_pyoy is not None else None
                    bar_row["revenue_yoy"] = res_ryoy[idx_b] if res_ryoy is not None else None
                    bar_row["cfo_to_or"] = res_cfo[idx_b] if res_cfo is not None else None
                    bar_row["debt_ratio"] = res_debt[idx_b] if res_debt is not None else None
                    bar_row["roe"] = s_res.roe[idx_b]
                stitched_bars.append(bar_row)

            if need_append_live:
                op_l = _clean_finite(meta.get("open"))
                hi_l = _clean_finite(meta.get("high"))
                lo_l = _clean_finite(meta.get("low"))
                px_l = _clean_finite(meta.get("price"))
                vol_l = vol_meta
                turn_l = _clean_finite(meta.get("turnover_rate"))
                trad_l = (not is_suspended_live) and bool(meta.get("tradable", True)) and (vol_l is not None and vol_l > 0.0)
                carry_pit: dict = {}
                if res_ind is not None and res_ind[last_i]:
                    carry_pit["industry"] = res_ind[last_i]
                    if res_ind_eff is not None and res_ind_eff[last_i]:
                        carry_pit["industry_effective_date"] = res_ind_eff[last_i]
                if res_f_pub is not None and res_f_pub[last_i] and res_f_stat is not None and res_f_stat[last_i]:
                    carry_pit["financial_pub_date"] = res_f_pub[last_i]
                    carry_pit["fin_stat_date"] = res_f_stat[last_i]
                    carry_pit["profit_yoy"] = res_pyoy[last_i] if res_pyoy is not None else None
                    carry_pit["revenue_yoy"] = res_ryoy[last_i] if res_ryoy is not None else None
                    carry_pit["cfo_to_or"] = res_cfo[last_i] if res_cfo is not None else None
                    carry_pit["debt_ratio"] = res_debt[last_i] if res_debt is not None else None
                    carry_pit["roe"] = s_res.roe[last_i]
                if trad_l and op_l and hi_l and lo_l and px_l and min(op_l, hi_l, lo_l, px_l) > 0:
                    stitched_bars.append({
                        **carry_pit,
                        "date": live_end_day,
                        "open": op_l,
                        "high": max(hi_l, op_l, px_l),
                        "low": min(lo_l, op_l, px_l),
                        "close": px_l,
                        "previous_close": pc_live,
                        "volume": vol_l,
                        "turnover_rate": turn_l,
                        "pe_ttm": _clean_finite(meta.get("pe_dynamic")),
                        "pb": _clean_finite(meta.get("pb")),
                        "tradable": True,
                        "price_basis": "raw",
                    })
                else:
                    ref_px = px_l if (px_l and px_l > 0 and not is_suspended_live) else (
                        pc_live if (pc_live and pc_live > 0) else raw_end_cl
                    )
                    stitched_bars.append({
                        **carry_pit,
                        "date": live_end_day,
                        "open": ref_px,
                        "high": ref_px,
                        "low": ref_px,
                        "close": ref_px,
                        "previous_close": pc_live or raw_end_cl,
                        "volume": 0.0,
                        "turnover_rate": 0.0,
                        "pe_ttm": _clean_finite(meta.get("pe_dynamic")),
                        "pb": _clean_finite(meta.get("pb")),
                        "tradable": False,
                        "price_basis": "raw",
                    })

            name = str(meta.get("name") or s_res.name or code)
            charts[code] = (name, stitched_bars, {**meta, "_fetched_day": fetched_day})

        if need_http_codes:
            # 防护阈：若新调入缺档股异常超过 24 只，放弃拼接回退有界实时面板，绝不在云机房 IP 触发百股并发拉图风暴。
            if len(need_http_codes) > 24:
                raise market_feed.MarketDataError("研究库与当前指数成分差异过大，回退实时活跃面板")
            futs.extend(_QUANT_EXEC.submit(_fetch_chart, c) for c in need_http_codes)
            for fut in futs:
                code, bars = fut.result()
                if not bars:
                    continue
                meta = selected.get(code, {})
                name = str(meta.get("name") or CORE_ETF_NAMES.get(code, code))
                charts[code] = (name, bars, {**meta, "_fetched_day": fetched_day})

        missing = set(selected).union(extra_sorted).difference(charts)
        if missing or not any(c != BENCHMARK_CODE for c in charts):
            raise market_feed.MarketDataError(f"股票池 {pool} 历史日K未齐备（缺失 {len(missing)} 只），暂停排名")

        return _build_panel_from_charts(charts, bench_code=BENCHMARK_CODE, data_source=f"live_pool:{pool}")

    try:
        return _live_panel(cache_key, build)
    except market_feed.MarketDataError:
        return None


def _core_prices_complete(panel: _MarketPanel, t: int) -> bool:
    for code in CORE_ETF_NAMES:
        s = panel.series.get(code)
        if s is None or not all(px and px > 0 and math.isfinite(px) for px in (s.close[t], s.adj_close[t])):
            return False
    return True


def _core_warmup_ready(panel: _MarketPanel, t: int) -> bool:
    if not _core_prices_complete(panel, t):
        return False
    return all(bool(panel.series[code].tradable[t]) for code in CORE_ETF_NAMES)


def _research_etf_range(panel: _MarketPanel, *, req_start=None, req_end=None) -> tuple[int, int] | None:
    """按 6 只核心 ETF 共同有效交易日独立起算预热，不借用无关股票历史，且可执行区间不得跨行情空洞。"""
    if not CORE_ETF_NAMES.keys() <= panel.series.keys():
        return None
    ready = [t for t in range(len(panel.dates)) if _core_warmup_ready(panel, t)]
    if not ready:
        return None
    segments: list[list[int]] = [[ready[0]]]
    for idx in ready[1:]:
        if idx - segments[-1][-1] - 1 > 5:
            segments.append([idx])
        else:
            segments[-1].append(idx)
    # 栈顶总是较新的一段。预热期允许短缺口，只计共同可交易日。
    while segments:
        seg = segments.pop()
        warmup = _backtest_start_index(panel, len(seg), require_members=False)
        if len(seg) < max(60, warmup + 15):
            continue
        start_t = seg[warmup]
        segment_end = seg[-1] + 1
        end = req_end if req_end is not None else segment_end
        if req_start is not None and start_t <= req_start <= segment_end + 5:
            # 显式区间只要求价格完整，不能因末日有已核实的历史停牌而拒绝。
            if end - req_start >= 15 and all(_core_prices_complete(panel, t) for t in range(req_start, end)):
                return req_start, end
            continue
        if not seg[0] < end <= segment_end:
            continue
        gap = next((t for t in range(segment_end - 1, start_t - 1, -1) if not _core_prices_complete(panel, t)), None)
        if gap is not None:
            cut = bisect_left(seg, gap)
            segments.extend((seg[:cut], seg[cut:]))
            continue
        if req_start is None and end - start_t >= 15:
            return start_t, end
    return None


def _has_core_etf_history(panel: _MarketPanel | None) -> bool:
    return panel is not None and _research_etf_range(panel) is not None


def _resolve_panel(
    db, strategy_id: str, pool: str, *, feed: market_feed.MarketFeed,
    extra_codes: list[str] | None = None, explicit_etf_range: bool = False,
) -> _MarketPanel:
    spec = STRATEGY_BY_ID[strategy_id]
    if spec["asset_class"] == "etf" or pool == "etf_core":
        res_panel = _load_research_panel(db)
        if explicit_etf_range and res_panel is not None and CORE_ETF_NAMES.keys() <= res_panel.series.keys():
            return res_panel
        if _has_core_etf_history(res_panel):
            return res_panel
        return _load_etf_panel(feed)
    if pool in ("hs300", "zz500", "csi800") and not extra_codes:
        res_panel = _load_research_panel(db, pool=pool)
        if res_panel is not None:
            return res_panel
    return _load_live_stock_panel(feed, pool, extra_codes=extra_codes)


def normalize_strategy_params(strategy_id: str, raw_params: dict | None = None) -> dict:
    if strategy_id not in STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略标识：{strategy_id}")
    spec = STRATEGY_BY_ID[strategy_id]
    defaults = dict(spec["default_params"])
    src = raw_params if isinstance(raw_params, dict) else {}
    if "financial_filter" in src and type(src["financial_filter"]) is not bool:
        raise ValueError("参数 financial_filter 须为布尔值")

    def _int_param(key: str, lo: int, hi: int) -> int:
        val = src.get(key, defaults.get(key))
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"参数 {key} 须为整数")
        iv = int(round(val))
        if not (lo <= iv <= hi):
            raise ValueError(f"参数 {key} 须在 {lo}–{hi} 之间")
        return iv

    def _float_param(key: str, lo: float, hi: float, *, fallback: float | None = None) -> float:
        val = src.get(key, defaults.get(key, fallback))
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
        "industry_cap_pct": 100.0 if spec["asset_class"] == "etf" else _float_param("industry_cap_pct", 15.0, 100.0, fallback=100.0),
        "financial_filter": False if spec["asset_class"] == "etf" else src.get("financial_filter", defaults.get("financial_filter", False)),
    }
    if spec["asset_class"] != "etf" and "max_drawdown_stop_pct" in src and src["max_drawdown_stop_pct"] not in (None, 0, 0.0):
        dd_stop = _float_param("max_drawdown_stop_pct", 5.0, 40.0)
        clean["max_drawdown_stop_pct"] = dd_stop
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
    if strategy_id == "adaptive_alpha":
        if not params.get("market_filter"):
            return "risk_on", "全天候常态运行（目标总仓位 100%）"
        if prev_regime == "risk_off":
            recovered = (rsrs_val is not None and rsrs_val >= -0.05) or (
                b_close is not None
                and b_ma20 is not None
                and b_close >= b_ma20
                and (rsrs_val is None or rsrs_val > -0.40)
            )
            if not recovered:
                rsrs_txt = f"RSRS={rsrs_val:+.2f} · " if rsrs_val is not None else ""
                return "risk_off", f"{rsrs_txt}大盘迟滞带未企稳，延续空仓防守"
        elif rsrs_val is not None and rsrs_val < -0.70:
            return "risk_off", f"大盘尾部风控避险（RSRS={rsrs_val:+.2f} < -0.70，空仓防守）"
        scale = _regime_exposure_scale(panel, t, strategy_id, params)
        rsrs_txt = f"RSRS={rsrs_val:+.2f} · " if rsrs_val is not None else ""
        if scale < 0.99:
            return "risk_on", f"{rsrs_txt}深度弱势震荡控仓（新开仓位系数 60%）"
        return "risk_on", f"{rsrs_txt}多头与常态趋势共振（目标总仓位 100%）"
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


def _is_active36_eligible(s: _Series, t: int) -> bool:
    ac = s.adj_close[t]
    return (
        not s.is_etf
        and s.in_universe[t]
        and s.tradable[t]
        and not s.is_st[t]
        and ac is not None
        and ac > 0.0
        and s.volume[t] > 0.0
    )


def _history_day_error(panel, stocks, t, require_amount):
    day = panel.dates[t]
    count = panel.member_counts[t]
    expected = panel.expected_members
    if expected == 300 and count != 300:
        return f"{day} 沪深300历史周名单不完整，无法比较"
    if abs(count - expected) > 5:
        return f"{day} {panel.universe_label}不完整（{count}/{expected}），无法比较"
    benchmark = panel.series.get(panel.bench_code)
    price = benchmark.adj_close[t] if benchmark is not None else None
    if price is None or not math.isfinite(price) or price <= 0:
        return f"{day} 缺少基准收盘价，无法比较"
    observed = 0
    for stock in stocks:
        if not stock.in_universe[t]:
            continue
        raw, adj = stock.close[t], stock.adj_close[t]
        if raw and adj and raw > 0 and adj > 0 and math.isfinite(raw) and math.isfinite(adj):
            observed += 1
        if require_amount and _is_active36_eligible(stock, t):
            amt = stock.amount[t] if stock.amount is not None else None
            if amt is None or not math.isfinite(amt) or amt <= 0:
                return f"{day} {stock.code} 缺少有效原始成交额，无法比较"
    if observed * 10 < count * 9:
        return f"{day} 有效行情不足九成，无法比较"
    return None


def _check_history_range(panel: _MarketPanel, start: int, end: int, require_amount: bool) -> None:
    """与选股实验室共用完整周名单和最低九成行情覆盖要求，避免把缺失误当空仓。"""
    stocks = [s for s in panel.series.values() if not s.is_etf]
    for t in range(start, end):
        error = _history_day_error(panel, stocks, t, require_amount)
        if error:
            raise ValueError(error)


def _research_stock_span(panel: _MarketPanel) -> dict[str, str] | None:
    if panel.universe_mode != "pit_weekly" or panel.member_counts is None:
        return None
    n = len(panel.dates)
    warmup = _backtest_start_index(panel, n, require_members=True)
    stocks = [s for s in panel.series.values() if not s.is_etf]
    start = warmup
    span = None
    # 两种模式共用该区间，与 _check_history_range 共用同一完整周名单与成交额准入门槛。
    for t in range(warmup, n):
        if _history_day_error(panel, stocks, t, True):
            start = t + 1
        elif t - start + 1 >= 15:
            span = {"start": panel.dates[start], "end": panel.dates[t]}
    return span


def _active36_codes_at(
    panel: _MarketPanel,
    t: int,
    held_codes: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    """按第 t 日当时历史周名单内真实原始成交额取前 36 只，并保留当日已持仓。"""
    ranked_amt: list[tuple[float, str]] = []
    for code, s in panel.series.items():
        if not _is_active36_eligible(s, t):
            continue
        amt = s.amount[t] if s.amount is not None else None
        if amt is None or not math.isfinite(amt) or amt <= 0.0:
            raise ValueError(f"{panel.dates[t]} {code} 缺少有效原始成交额，无法运行 active36 回测")
        ranked_amt.append((amt, code))
    ranked_amt.sort(key=lambda pair: (-pair[0], pair[1]))
    allowed = {code for _, code in ranked_amt[:36]}
    if held_codes:
        allowed.update(held_codes)
    return allowed


_FINANCIAL_SECTOR_KEYWORDS = ("银行", "保险", "证券", "金融", "资本市场")


def _pit_financial_verdict(s: _Series, t: int) -> bool | None:
    """True 表示触发排雷，False 表示有可判定规则但未触发，None 表示两条规则都缺依据。"""
    py = s.profit_yoy[t] if (s.profit_yoy is not None and 0 <= t < len(s.profit_yoy)) else None
    ry = s.revenue_yoy[t] if (s.revenue_yoy is not None and 0 <= t < len(s.revenue_yoy)) else None
    earnings_known = py is not None and ry is not None
    if earnings_known and py < -20.0 and ry < -10.0:
        return True
    debt = s.debt_ratio[t] if (s.debt_ratio is not None and 0 <= t < len(s.debt_ratio)) else None
    cfo = s.cfo_to_or[t] if (s.cfo_to_or is not None and 0 <= t < len(s.cfo_to_or)) else None
    if debt is not None and cfo is not None:
        ind = _series_industry_at(s, t)
        if ind is not None and not any(kw in ind for kw in _FINANCIAL_SECTOR_KEYWORDS):
            return debt > 75.0 and cfo < 0.0
    return False if earnings_known else None


def _fails_pit_financial_guard(s: _Series, t: int) -> bool:
    return _pit_financial_verdict(s, t) is True


def _score_universe_at(
    panel: _MarketPanel,
    t: int,
    strategy_id: str,
    params: dict,
    *,
    prev_regime: str = "risk_on",
    allowed_codes: set[str] | None = None,
    excluded_codes: set[str] | frozenset[str] = frozenset(),
    excluded_counter: list[int] | None = None,
    fin_eval_stats: list[int] | None = None,
) -> tuple[str, str, list[dict]]:
    """严格基于截至第 t 个交易日收盘的已知数据，计算当日择时状态与候选目标排序。"""
    if t == len(panel.dates) - 1:
        error = _decision_bar_error(panel, strategy_id, panel.dates[t])
        if error:
            raise market_feed.MarketDataError(error)
    regime, regime_note = _evaluate_regime_at(panel, t, strategy_id, params, prev_regime=prev_regime)
    if regime == "risk_off" and strategy_id != "etf_rotation":
        return regime, regime_note, []

    # 2. 跨资产 ETF 风险调整动量轮动（独立资产池 + 目标波动率控仓 + 国债余仓避险）
    if strategy_id == "etf_rotation":
        risk_candidates: list[dict] = []
        target_vol = 0.15
        single_cap = float(params.get("single_cap_pct", 55.0)) / 100.0
        for code, default_name, role in CORE_ETFS:
            if code == SAFE_HAVEN_ETF or code in excluded_codes:
                continue
            s = panel.series.get(code)
            if s is None or not s.tradable[t]:
                continue
            adj_c = _clean_finite(s.adj_close[t])
            if adj_c is None or adj_c <= 0.0:
                continue
            r20 = _series_return(s, t, 20)
            if r20 is None:
                continue
            r60 = _series_return(s, t, 60)
            r120 = _series_return(s, t, 120)
            if r60 is not None and r120 is not None:
                raw_mom = 0.25 * r20 + 0.45 * r60 + 0.30 * r120
            elif r60 is not None:
                raw_mom = 0.40 * r20 + 0.60 * r60
            else:
                raw_mom = r20
            ma_ref = _series_ma(s, t, 60)
            ma_label = "MA60"
            if ma_ref is None:
                ma_ref = _series_ma(s, t, 20)
                ma_label = "MA20"
            v20 = _series_vol(s, t, 20)
            v60 = _series_vol(s, t, 60)
            if v20 is not None and v60 is not None:
                ann_v = (0.5 * v20 + 0.5 * v60) * math.sqrt(242.0)
            elif v20 is not None:
                ann_v = v20 * math.sqrt(242.0)
            else:
                ann_v = 0.15
            eff_v = max(ann_v, 0.08)
            score = (raw_mom / eff_v) * 100.0
            if not math.isfinite(score):
                continue
            above_ma = ma_ref is None or adj_c >= ma_ref
            r60_ok = r60 is None or r60 > 0.0
            if raw_mom > 0.0 and r60_ok and above_ma:
                risk_candidates.append(
                    {
                        "code": code,
                        "name": s.name or default_name,
                        "score": score,
                        "ann_vol": eff_v,
                        "weight_hint": 1.0 / eff_v,
                        "reason": f"{role}风险调整动量强势（20日{r20*100:+.1f}%，年化波{eff_v*100:.0f}%，站上{ma_label}）",
                    }
                )
        risk_candidates.sort(key=lambda x: x["score"], reverse=True)
        k = int(params["max_positions"])
        picks = risk_candidates[:k]
        total_risk_w = 0.0
        if picks:
            inv_sum = sum(float(p["weight_hint"]) for p in picks) or 1.0
            base_budget = len(picks) / k
            for p in picks:
                w = base_budget * (float(p["weight_hint"]) / inv_sum)
                w = min(w, (target_vol / float(p["ann_vol"])) / k, single_cap)
                p["weight_hint"] = w
                total_risk_w += w
        # 风险资产空余席位与波动率限额余仓统一自动切入国债 ETF 避险。
        safe_w = max(0.0, 1.0 - total_risk_w)
        safe_s = panel.series.get(SAFE_HAVEN_ETF)
        if safe_w > 0.08 and safe_s is not None and safe_s.tradable[t]:
            risk_pct = round(total_risk_w * 100.0)
            safe_pct = round(safe_w * 100.0)
            picks.append(
                {
                    "code": SAFE_HAVEN_ETF,
                    "name": safe_s.name or CORE_ETF_NAMES[SAFE_HAVEN_ETF],
                    "score": 0.0,
                    "weight_hint": safe_w,
                    "reason": f"风险控波余仓 {safe_pct}% 切入国债ETF避险",
                }
            )
            regime_note = f"风险资产占 {risk_pct}%（{len(picks) - 1}/{k} 席），余仓 {safe_pct}% 切换国债ETF避险"
        elif picks and total_risk_w > 0.0:
            norm_risk = 0.0
            for p in picks:
                w = min(single_cap, float(p["weight_hint"]) / total_risk_w)
                p["weight_hint"] = w
                norm_risk += w
            regime_note = f"跨资产风险调整多头轮动（风险仓位 {round(norm_risk * 100.0)}%，{len(picks)}/{k} 席）"
        else:
            regime_note = "风险资产均未达标，空仓防守"
        return "risk_on", regime_note, picks

    # 3. 股票策略通用候选池过滤（剔除基准ETF、非当时成分股、停牌、ST、无量与非有限价量）
    tradable_stocks: list[_Series] = []
    for code, s in panel.series.items():
        if s.is_etf or not s.tradable[t] or s.is_st[t]:
            continue
        adj_c = _clean_finite(s.adj_close[t])
        vol_t = _clean_finite(s.volume[t])
        if adj_c is None or adj_c <= 0.0 or vol_t is None or vol_t <= 0.0:
            continue
        if allowed_codes is None:
            if not s.in_universe[t]:
                continue
        elif code not in allowed_codes:
            continue
        tradable_stocks.append(s)

    if params.get("financial_filter") and tradable_stocks:
        kept_stocks: list[_Series] = []
        fin_excl = 0
        for s in tradable_stocks:
            verdict = _pit_financial_verdict(s, t)
            if fin_eval_stats is not None:
                fin_eval_stats[0] += 1
                fin_eval_stats[1] += int(verdict is not None)
            if verdict is True:
                fin_excl += 1
                continue
            kept_stocks.append(s)
        if excluded_counter is not None:
            excluded_counter[0] += fin_excl
        tradable_stocks = kept_stocks

    if not tradable_stocks:
        return regime, regime_note, []

    if strategy_id == "adaptive_alpha":
        bench = panel.series.get(panel.bench_code)
        rsrs_val = panel.rsrs_mod[t]
        b_close = bench.adj_close[t] if bench is not None else None
        b_ma60 = panel.bench_ma60[t]
        is_defensive = (
            (b_close is not None and b_ma60 is not None and b_close < b_ma60)
            or (rsrs_val is not None and rsrs_val < -0.15)
        )
        has_pit_val = any(
            (pe_c := _clean_finite(s.pe[t])) is not None
            and (pb_c := _clean_finite(s.pb[t])) is not None
            and 0.0 < pe_c < 80.0
            and 0.0 < pb_c < 20.0
            for s in tradable_stocks
        )
        f_mom: dict[str, float] = {}
        f_lowvol: dict[str, float] = {}
        f_crowd: dict[str, float] = {}
        f_val: dict[str, float] = {}
        f_qual: dict[str, float] = {}
        aa_meta: dict[str, tuple[_Series, float, float, float, float, float | None, float | None, float | None]] = {}
        for s in tradable_stocks:
            cl = float(s.adj_close[t])
            vol20 = _series_vol(s, t, 20)
            vol60 = _series_vol(s, t, 60)
            if vol60 is None:
                vol60 = vol20
            if vol20 is None:
                vol20 = vol60
            # 仅过滤极端妖股高波（>5.2% 日波），保留连续截面供 1.8× 排名缓冲带稳定降换手
            if vol20 is None or vol60 is None or vol20 > 0.052:
                continue
            r20 = _series_return(s, t, 20)
            dd20 = _series_max_dd(s, t, 20)
            ma20 = _series_ma(s, t, 20)
            er20 = _series_efficiency(s, t, 20)
            if r20 is None or dd20 is None or ma20 is None or ma20 <= 0.0 or er20 is None:
                continue
            turn20 = _series_avg_turnover(s, t, 20)
            turn5 = _series_avg_turnover(s, t, 5)
            turn_eff = turn20 if (turn20 is not None and math.isfinite(turn20)) else 1.5
            if (
                turn5 is not None
                and turn20 is not None
                and math.isfinite(turn5)
                and math.isfinite(turn20)
                and turn5 > 0.0
                and turn20 > 0.0
            ):
                crowd_raw = -(
                    0.6 * max(0.0, math.log(max(turn5, 0.05) / max(turn20, 0.10)))
                    + 0.4 * math.log(max(turn20, 0.10))
                )
                if not math.isfinite(crowd_raw):
                    crowd_raw = 0.0
            else:
                crowd_raw = 0.0
            above_bonus = 0.03 if cl >= ma20 else -0.06
            bias_pen = max(0.0, cl / ma20 - 1.13) * 0.8
            mom_raw = (r20 - 0.85 * dd20 - 0.45 * vol20 + above_bonus - bias_pen) * (0.6 + 0.4 * er20)
            lv_raw = -(0.70 * vol60 + 0.30 * math.log(max(turn_eff, 0.10)))
            if not (math.isfinite(mom_raw) and math.isfinite(lv_raw)):
                continue
            atr14 = _series_atr(s, t, 14)

            if has_pit_val:
                pe = _clean_finite(s.pe[t])
                pb = _clean_finite(s.pb[t])
                if pe is None or pb is None or not (0.0 < pe < 80.0 and 0.0 < pb < 20.0):
                    continue
                roe_raw = _clean_finite(s.roe[t])
                roe = roe_raw if roe_raw is not None else (pb / pe) * 100.0
                val_raw = -(0.60 * math.log(pe) + 0.40 * math.log(pb))
                qual_raw = roe
                if not (math.isfinite(roe) and math.isfinite(val_raw) and math.isfinite(qual_raw)):
                    continue
                f_val[s.code] = val_raw
                f_qual[s.code] = qual_raw
                f_mom[s.code] = mom_raw
                f_lowvol[s.code] = lv_raw
                f_crowd[s.code] = crowd_raw
                aa_meta[s.code] = (s, vol20, r20, er20, dd20, atr14, pe, roe)
            else:
                f_mom[s.code] = mom_raw
                f_lowvol[s.code] = lv_raw
                f_crowd[s.code] = crowd_raw
                aa_meta[s.code] = (s, vol20, r20, er20, dd20, atr14, None, None)

        zm = _zscore_map(f_mom)
        zl = _zscore_map(f_lowvol)
        zc = _zscore_map(f_crowd)
        zv = _zscore_map(f_val) if has_pit_val else {}
        zq = _zscore_map(f_qual) if has_pit_val else {}
        scored = []
        for code, (s, vol20, r20, er20, dd20, atr14, pe, roe) in aa_meta.items():
            # 严格保持 +0.03 轻量拥挤度惩罚（lv_raw 已含 -0.30*log(turn20)，过高权重会破坏动量收益）。
            crowd_adj = 0.03 * zc.get(code, 0.0)
            if has_pit_val and pe is not None and roe is not None:
                if is_defensive:
                    comp = 0.30 * zm[code] + 0.30 * zl[code] + 0.25 * zv[code] + 0.15 * zq[code] + crowd_adj
                else:
                    comp = 0.55 * zm[code] + 0.18 * zv[code] + 0.15 * zq[code] + 0.12 * zl[code] + crowd_adj
                reason = f"自适应四维（20日{r20*100:+.1f}% · 效率{er20:.2f} · PE {pe:.1f} · ROE {roe:.1f}% · 日波{vol20*100:.1f}%）"
            else:
                if is_defensive:
                    comp = 0.45 * zm[code] + 0.55 * zl[code] + crowd_adj
                else:
                    comp = 0.70 * zm[code] + 0.30 * zl[code] + crowd_adj
                reason = f"自适应价量（20日{r20*100:+.1f}% · 效率{er20:.2f} · 回撤{dd20*100:.1f}% · 日波{vol20*100:.1f}%）"
            scored.append(
                {
                    "code": code,
                    "name": s.name,
                    "score": comp,
                    "weight_hint": 1.0 / max(vol20, 0.012),
                    "atr": atr14,
                    "reason": reason,
                }
            )
        scored.sort(key=lambda x: (-x["score"], x["code"]))
        return regime, regime_note, scored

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
        scored.sort(key=lambda x: (-x["score"], x["code"]))
        return regime, regime_note, scored

    if strategy_id == "low_vol_value":
        has_pit_val = any(
            _clean_finite(s.pe[t]) is not None and _clean_finite(s.pb[t]) is not None
            for s in tradable_stocks
        )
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
                pe = _clean_finite(s.pe[t])
                pb = _clean_finite(s.pb[t])
                if vol60 is None or pe is None or pb is None:
                    continue
                if not (0.0 < pe < 60.0 and 0.0 < pb < 15.0):
                    continue
                roe_raw = _clean_finite(s.roe[t])
                roe = roe_raw if roe_raw is not None else (pb / pe) * 100.0
                if not (math.isfinite(vol60) and math.isfinite(roe)):
                    continue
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
        scored.sort(key=lambda x: (-x["score"], x["code"]))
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
        scored.sort(key=lambda x: (-x["score"], x["code"]))
        return regime, regime_note, scored

    if strategy_id == "short_reversal":
        scored = []
        for s in tradable_stocks:
            # 先做 O(1) 廉价前置门控（PE>0 与 5日跌幅 < -3.5%），90%+ 非超跌股无需计算 RSI/均线/均量。
            pe = _clean_finite(s.pe[t])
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
        scored.sort(key=lambda x: (-x["score"], x["code"]))
        return regime, regime_note, scored

    if strategy_id == "turtle_breakout":
        scored = []
        for s in tradable_stocks:
            if t < 21:
                continue
            cl = float(s.adj_close[t])
            # 先快速校验收盘高于昨日最高价，直接过滤 90%+ 未创新高标的。
            prev_hi = _clean_finite(s.adj_high[t - 1])
            if prev_hi is not None and cl <= prev_hi:
                continue
            highs20 = [h for i in range(t - 20, t) if (h := _clean_finite(s.adj_high[i])) is not None and h > 0.0]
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
        scored.sort(key=lambda x: (-x["score"], x["code"]))
        return regime, regime_note, scored

    # 6. multifactor_core：价值 + 质量 + 低波低换手 + 中期动量/短期反转四维截面合成
    has_pit_val = any(
        _clean_finite(s.pe[t]) is not None and _clean_finite(s.pb[t]) is not None
        for s in tradable_stocks
    )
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
        turn_eff = turn20 if (turn20 is not None and math.isfinite(turn20)) else 1.5
        lowvol_raw = -(0.65 * vol60 + 0.35 * math.log(max(turn_eff, 0.05)))
        momrev_raw = 0.65 * (r60 - r5) - 0.35 * r5
        if not (math.isfinite(lowvol_raw) and math.isfinite(momrev_raw)):
            continue
        if has_pit_val:
            pe = _clean_finite(s.pe[t])
            pb = _clean_finite(s.pb[t])
            if pe is None or pb is None:
                continue
            if not (0.0 < pe < 120.0 and 0.0 < pb < 30.0):
                continue
            roe_raw = _clean_finite(s.roe[t])
            roe = roe_raw if roe_raw is not None else (pb / pe) * 100.0
            val_raw = -(0.6 * math.log(pe) + 0.4 * math.log(pb))
            if not (math.isfinite(roe) and math.isfinite(val_raw)):
                continue
            f_val[s.code] = val_raw
            f_qual[s.code] = roe
            f_lowvol[s.code] = lowvol_raw
            f_momrev[s.code] = momrev_raw
            mf_meta[s.code] = (s, pe, roe, vol60)
        else:
            f_lowvol[s.code] = lowvol_raw
            f_momrev[s.code] = momrev_raw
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
    # 数据库无序扫描和追加日线都不能改变同分时的席位。
    scored.sort(key=lambda x: (-x["score"], x["code"]))
    return regime, regime_note, scored


def _valid_open_price(code, raw_open, prev_close, lim_dn, lim_up, day) -> bool:
    """只检验开盘印记及其双边界。触板仍由订单方向决定能否成交。"""
    if (type(raw_open) not in (int, float) or not 0 < raw_open <= 1e6
            or round(raw_open, workbench_v2._price_decimals(code)) != raw_open):
        return False
    dn, up = market_feed.calc_price_limits(code, _clean_finite(prev_close), day=day)
    if not dn or not up:
        dn, up = _clean_finite(lim_dn), _clean_finite(lim_up)
    if dn is None or up is None or not 0 < dn <= up:
        return True
    return dn - 1e-6 <= raw_open <= up + 1e-6


def _series_open_limits(s: _Series, t: int, day: str):
    return market_feed.calc_price_limits(s.code, _clean_finite(s.prev_close[t]), is_st=s.is_st[t], day=day)


def _classify_open_fill(s: _Series, t: int, day: str, side: str) -> tuple[str, str]:
    """只使用开盘时有效的交易状态、当日开盘价及涨跌停依据。"""
    raw_open = s.open[t]
    limit_down, limit_up = _series_open_limits(s, t, day)
    if not _valid_open_price(s.code, raw_open, None, limit_down, limit_up, day):
        return "unknown", "缺少开盘或份额换算依据"
    open_state = s.open_tradable[t] if s.open_tradable is not None else s.tradable[t]
    if type(open_state) is not bool:
        return "unknown", "缺少开盘交易状态"
    if not open_state:
        return "rejected", "停牌或不可交易"
    if limit_up is None or limit_down is None or limit_up <= 0 or limit_down <= 0:
        return "unknown", "缺少涨跌停价依据"
    if side == "buy" and raw_open >= limit_up:
        return "rejected", "开盘触及涨停无法买入"
    if side == "sell" and raw_open <= limit_down:
        return "rejected", "开盘触及跌停无法卖出"
    adj_open = s.adj_open[t]
    if adj_open is None or not math.isfinite(adj_open) or adj_open <= 0:
        return "unknown", "缺少开盘或份额换算依据"
    return "fillable", ""


def _can_fill_at_open(s: _Series, t: int, day: str, side: str) -> tuple[bool, str]:
    state, reason = _classify_open_fill(s, t, day, side)
    return state == "fillable", reason


def _downsample_curve(points: list[dict], max_points: int = 240) -> list[dict]:
    if len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    out = [points[int(round(i * step))] for i in range(max_points - 1)]
    out.append(points[-1])
    return out


_BACKTEST_LOCK = threading.Lock()
_BACKTEST_CACHE: dict[tuple, dict] = {}
_BACKTEST_DAILY_CURVES: dict[tuple, tuple[tuple[str, float], ...]] = {}


def _clone_backtest_result(bt: dict) -> dict:
    cloned = {
        **bt,
        "params": dict(bt["params"]),
        "equity_curve": [dict(x) for x in bt["equity_curve"]],
        "recent_trades": [dict(x) for x in bt["recent_trades"]],
        "current_signals": [dict(x) for x in bt["current_signals"]],
    }
    if isinstance(bt.get("slippage_stress"), dict):
        cloned["slippage_stress"] = dict(bt["slippage_stress"])
    return cloned


def _backtest_start_index(panel: _MarketPanel, n_days: int, *, require_members: bool) -> int:
    warmup = 62 if n_days >= 120 else max(22, n_days // 4)
    if not require_members:
        return warmup
    first = next((i for i, count in enumerate(panel.member_counts or ()) if count > 0), n_days)
    return max(warmup, first)


def _bot_close_actions(db, bot_id, panel, actions_by_code, day):
    # 行情源可能只返回最近一页，开盘已经入账的事件不能在收盘评分时消失。
    events = {code: list(acts) for code, acts in actions_by_code.items()}
    for row in db.execute(
        """SELECT code, ex_date, bonus_per_10, cash_per_10 FROM v2_corp_actions_applied
           WHERE scope_key=? AND ex_date BETWEEN ? AND ?""",
        (f"bot:{bot_id}", panel.dates[0], day),
    ):
        events.setdefault(row["code"], []).append(dict(
            ex_date=row["ex_date"], bonus_share_per_10=row["bonus_per_10"], cash_div_per_10=row["cash_per_10"],
        ))
    return {code: workbench_v2._normalize_code_actions(acts) for code, acts in events.items()}


def _with_close_actions(panel, actions_by_code, day):
    actions = {(c, day): a for c, acts in actions_by_code.items() for a in acts if a["ex_date"] == day}
    return replace(panel, close_actions=actions) if actions else panel


def _with_verified_etf_history(
    panel: _MarketPanel, actions_by_code: dict[str, list[dict]], *, db=None, bot_id=None,
) -> _MarketPanel:
    """仅为明确未复权的 ETF 图表补连续指标。从除权日起累乘因子，保留此前信号与成交原价。"""
    if panel.data_source in ("research_sqlite", "research_pg"):
        return panel
    if db is not None and bot_id is not None:
        actions_by_code = _bot_close_actions(db, bot_id, panel, actions_by_code, panel.dates[-1])
    overlay = {}
    for code, actions in actions_by_code.items():
        s = panel.series.get(code)
        if not actions or s is None or not s.is_etf or s.open_evidence is None:
            continue
        factors = {}
        for act in actions:
            idx = panel.date_idx.get(act["ex_date"])
            if not idx or s.open_evidence[idx - 1] != "raw" or s.open_evidence[idx] != "raw":
                continue
            prior = s.close[idx - 1]
            if prior is None or prior <= 0 or prior != s.adj_close[idx - 1] or s.close[idx] != s.adj_close[idx]:
                continue
            ref = workbench_v2._ex_right_price(prior, act["bonus_share_per_10"], act["cash_div_per_10"], 3)
            if ref != prior:
                factors[idx] = prior / ref
        if not factors:
            continue
        clone = _clone_series_with_universe(s, s.in_universe)
        clone.prev_close = list(s.prev_close)
        for idx, scale in factors.items():
            if s.prev_close[idx] in (None, s.close[idx - 1]):
                clone.prev_close[idx] = round(s.close[idx - 1] / scale, 3)
        factor = 1.0
        scales = []
        for i in range(len(panel.dates)):
            factor *= factors.get(i, 1.0)
            scales.append(factor)
        for key in ("adj_open", "adj_close", "adj_high", "adj_low"):
            setattr(clone, key, [px * scale if px is not None else None
                                 for px, scale in zip(getattr(s, key), scales, strict=True)])
        _build_series_prefixes(clone)
        overlay[code] = clone
    return _with_series_overrides(panel, overlay)


def _raw_ledger_supported(panel, s, start, end, actions, *, through=None) -> bool:
    """按时间顺序证明原价与份额账本一致。已发生的权益不允许被未来行情撤销。"""
    if s.open_evidence is None:
        return False
    by_day = {a["ex_date"]: a for a in actions}
    for ex in by_day:
        if panel.dates[start] <= ex <= panel.dates[end - 1] and ex not in panel.date_idx:
            raise market_feed.MarketDataError(f"{s.code} {ex} 缺少除权日行情，无法核实权益")
    last_valid = None
    if start > 0 and s.open_evidence[start - 1] == "raw" and (s.close[start - 1] or 0) > 0:
        last_valid = start - 1
    applied = False
    for k in range(start, end):
        day = panel.dates[k]
        cur = s.close[k]
        act = by_day.get(day)
        reason = None
        if s.open_evidence[k] != "raw" and (cur is not None or s.open[k] is not None or applied):
            reason = "行情不再是原始价格"
        elif through is not None and through < day:
            reason = "权益覆盖已截止"
        elif last_valid is not None and cur and cur > 0:
            prior, prev = s.close[last_valid], s.prev_close[k]
            a0, a1 = s.adj_close[last_valid], s.adj_close[k]
            ref = prior
            if act:
                ref = workbench_v2._ex_right_price(
                    prior, act["bonus_share_per_10"], act["cash_div_per_10"], workbench_v2._price_decimals(s.code),
                )
            # 普通 raw 图表的复权价只是原价副本，不能把它当作独立复权证据。
            copied = panel.data_source not in ("research_sqlite", "research_pg") and a0 == prior and a1 == cur
            dn, up = market_feed.calc_price_limits(s.code, ref, is_st=s.is_st[k], day=day)
            tolerance = 0.002 if s.is_etf else 0.02
            if prev and not (copied and prev == prior) and abs(_price_delta(prev, ref)) > tolerance:
                reason = "昨收与权益折算不符"
            elif a0 and a1 and not copied and abs(_price_delta(a0 * cur / a1, ref)) > tolerance:
                reason = "价格因子跳变缺少对应权益"
            elif dn and up and not dn - 1e-6 <= cur <= up + 1e-6:
                reason = "价格跳变与权益折算不符"
            if reason and (act or copied):
                raise market_feed.MarketDataError(f"{s.code} {day} {reason}，无法核实权益")
        if reason:
            if applied:
                raise market_feed.MarketDataError(f"{s.code} {day} {reason}，无法连续回放已核实的份额账本")
            return False
        if act:
            if last_valid is None or not cur or cur <= 0:
                raise market_feed.MarketDataError(f"{s.code} {day} 缺少权益折算当日或此前价格依据")
            applied = True
        if cur and cur > 0:
            last_valid = k
    return True


def _check_raw_etf_fallback(panel, s, start, end):
    """无明细时只能依赖真实连续序列，隔夜除权折算跳变不得靠复制原价掩盖。"""
    if not s.open_evidence:
        return
    last_valid = None
    for k in range(end):
        cur = s.close[k]
        if not cur or cur <= 0:
            continue
        if (k >= start and last_valid is not None and s.open_evidence[k] == "raw"
                and s.open_evidence[last_valid] == "raw" and cur == s.adj_close[k]
                and s.close[last_valid] == s.adj_close[last_valid]):
            day = panel.dates[k]
            prior = s.close[last_valid]
            prev = s.prev_close[k]
            op = s.open[k]
            dn, up = market_feed.calc_price_limits(s.code, prior, day=day)
            prev_gap = bool(prev and dn and up and not dn - 1e-6 <= prev <= up + 1e-6)
            open_gap = bool(op and dn and up and not dn - 1e-6 <= op <= up + 1e-6)
            close_only_gap = bool(not prev and not op and dn and up and not dn - 1e-6 <= cur <= up + 1e-6)
            if prev_gap or open_gap or close_only_gap:
                raise market_feed.MarketDataError(f"{s.code} {day} 原价跳变缺少可核实权益或独立复权行情")
        # 单根盘中冲击不否定开盘印记，但异常收盘不能成为次日核验基准。
        if s.open_evidence[k] == "raw" and cur == s.adj_close[k]:
            base = s.prev_close[k] or s.open[k]
            if base and base > 0:
                dn, up = market_feed.calc_price_limits(s.code, base, day=panel.dates[k])
                if dn and up and not dn - 1e-6 <= cur <= up + 1e-6:
                    continue
        last_valid = k


class _EventsThrough:
    """在预取器合并同日公告之前截断，截止日之后的冲突不能改变历史结果。"""

    def __init__(self, feed, day):
        self.feed = feed
        self.day = day

    def stock_events(self, code):
        result = self.feed.stock_events(code)
        if not isinstance(result, dict) or not isinstance(result.get("corporate_actions"), list):
            return result
        acts = [a for a in result["corporate_actions"]
                if not isinstance(a, dict) or not _valid_stamp(a.get("ex_date")) or a["ex_date"] <= self.day]
        return dict(result, corporate_actions=acts)


def run_portfolio_backtest(
    db,
    strategy_id: str,
    *,
    pool: str | None = None,
    params: dict | None = None,
    initial_cash: float = 1_000_000.0,
    lookback_days: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    slippage_bps: float = SLIPPAGE_BPS,
    feed: market_feed.MarketFeed | None = None,
    restated_fees: bool = False,
    universe_mode: str | None = None,
    include_stress: bool = False,
    _study=None,
    _verified_actions=None,
    _panel: _MarketPanel | None = None,
    _pit_panel: _MarketPanel | None = None,
    _close_summaries: dict[str, _CloseSummary] | None = None,
    _full_curve: bool = False,
    _daily_curves_out: dict[str, tuple[tuple[str, float], ...]] | None = None,
) -> dict:
    """T 日收盘冻结权重、次日开盘撮合。保留默认万五滑点，零滑点用于与自动模拟同口径核对。"""
    if type(slippage_bps) not in (float, int) or not 0 <= slippage_bps < 10_000:
        raise ValueError("回测滑点须为 0 至不足 10000 基点的数值")
    if strategy_id not in STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略标识：{strategy_id}")
    spec = STRATEGY_BY_ID[strategy_id]
    eff_pool = "etf_core" if spec["asset_class"] == "etf" else (pool or spec["default_pool"])
    if eff_pool not in POOL_LABELS:
        raise ValueError(f"不支持的标的池：{eff_pool}")
    if universe_mode is not None:
        if type(universe_mode) is not str or universe_mode not in ("weekly", "active36"):
            raise ValueError("不支持的样本范围口径，仅支持默认、weekly 或 active36")
        if _study is not None:
            raise ValueError(f"研究分支不支持叠加 {universe_mode} 口径")
        if spec["asset_class"] == "etf" or eff_pool not in ("hs300", "zz500", "csi800"):
            raise ValueError(f"{universe_mode} 口径仅支持沪深300/中证500/中证800股票策略")
    explicit_pit_mode = universe_mode in ("weekly", "active36")
    active36_mode = universe_mode == "active36"
    clean_params = normalize_strategy_params(strategy_id, params)
    if isinstance(initial_cash, bool) or not isinstance(initial_cash, (int, float)) or not math.isfinite(float(initial_cash)):
        raise ValueError("回测初始资金须为有限数字")
    init_cash = round(float(initial_cash), 2)
    if not (10_000.0 <= init_cash <= 100_000_000.0):
        raise ValueError("回测初始资金须在 1万–1亿元之间")

    clean_start_date: str | None = None
    if start_date is not None and start_date != "":
        if not isinstance(start_date, str) or not _valid_stamp(start_date.strip()):
            raise ValueError("回测起始日期格式须为 YYYY-MM-DD")
        clean_start_date = start_date.strip()

    clean_end_date: str | None = None
    if end_date is not None and str(end_date).strip():
        ed_txt = str(end_date).strip()[:10]
        try:
            if len(ed_txt) != 10 or date.fromisoformat(ed_txt).isoformat() != ed_txt:
                raise ValueError
        except ValueError as exc:
            raise ValueError("回测截止日期格式须为 YYYY-MM-DD") from exc
        clean_end_date = ed_txt

    if clean_start_date is not None and clean_end_date is not None and clean_start_date > clean_end_date:
        raise ValueError("回测起始日期不能晚于截止日期")

    is_etf_strat = spec["asset_class"] == "etf" or eff_pool == "etf_core"
    # 权益接口仅核验固定 ETF 池。研究面板可能还包含数百只无关股票。
    if _verified_actions is not None:
        verified_bt_actions = _verified_actions
        coverage_by_code = dict.fromkeys(verified_bt_actions, (None, None))
    elif feed is not None and not _study and is_etf_strat:
        verified_bt_actions, coverage_by_code = workbench_v2.prefetch_corporate_actions_with_coverage(
            list(CORE_ETF_NAMES), feed=_EventsThrough(feed, clean_end_date) if clean_end_date else feed,
        )
    else:
        verified_bt_actions, coverage_by_code = {}, {}
    cache_epoch = _CACHE_EPOCH
    if _panel is not None:
        panel = _panel
    elif explicit_pit_mode:
        panel = _load_research_panel(db, pool=eff_pool)
    elif _study:
        panel = _study.panel
    else:
        live_feed = feed if feed is not None else market_feed.default_feed()
        panel = _resolve_panel(
            db, strategy_id, eff_pool, feed=live_feed,
            explicit_etf_range=is_etf_strat and bool(clean_start_date or clean_end_date),
        )
        if panel.data_source not in ("research_sqlite", "research_pg"):
            panel = _aligned_backtest_panel(
                live_feed, panel, db=db, strategy_id=strategy_id, pool=eff_pool, actions=verified_bt_actions,
            )
    if explicit_pit_mode and (panel is None or panel.universe_mode != "pit_weekly" or panel.member_counts is None):
        raise ValueError(f"{universe_mode} 回测需要本地完整{POOL_LABELS[eff_pool]}历史周名单研究面板，不支持联网回退")
    base_panel = panel
    rank = _study.rank if _study else _score_universe_at
    eff_n_days = bisect_right(panel.dates, clean_end_date) if clean_end_date is not None else len(panel.dates)

    research = panel.data_source in ("research_sqlite", "research_pg")
    # 预热期取自同一面板，延长截止日不能把已经成交的日期变成预热期。
    if is_etf_strat and research:
        span = _research_etf_range(
            panel, req_start=bisect_left(panel.dates, clean_start_date) if clean_start_date else None,
            req_end=eff_n_days if clean_start_date or clean_end_date else None,
        )
        if span is None:
            raise _ShortHistory("核心 ETF 共同有效交易日不足，无法完成组合回测")
        start_t, eff_n_days = span
    else:
        start_t = _backtest_start_index(panel, len(panel.dates), require_members=explicit_pit_mode)
    if clean_start_date is not None:
        start_t = max(start_t, bisect_left(panel.dates, clean_start_date))
    if type(lookback_days) is int and lookback_days >= 40:
        start_t = max(start_t, eff_n_days - lookback_days)
    if eff_n_days - start_t < 15:
        if explicit_pit_mode:
            raise ValueError(f"历史有效周名单交易日不足，无法完成 {universe_mode} 组合回测")
        raise _ShortHistory("历史交易日不足，无法完成组合回测")

    end_day_key = panel.dates[eff_n_days - 1] if eff_n_days > 0 else ""
    if _close_summaries is not None and not research:
        idx = eff_n_days - 1
        _close_summaries[strategy_id] = (end_day_key, {
            c: (s.close[idx], bool(s.tradable[idx]) and (_clean_finite(s.volume[idx]) or 0) > 0,
                c in panel.confirmed_suspensions) for c, s in panel.series.items()
        })

    actions_at: dict[int, list[tuple[str, dict]]] = {}
    exact_actions: dict[str, list[dict]] = {}
    registrations_at: dict[int, list[tuple[str, str]]] = {}
    action_key = []
    for code in sorted(verified_bt_actions):
        series = panel.series.get(code)
        if (series is None or series.is_etf != is_etf_strat or code not in coverage_by_code
                or (is_etf_strat and code not in CORE_ETF_NAMES)):
            continue
        first, last = coverage_by_code[code]
        if first is not None and first > panel.dates[start_t]:
            continue
        acts = workbench_v2._normalize_code_actions(
            [a for a in verified_bt_actions[code] if a["ex_date"] <= end_day_key]
        )
        if not _raw_ledger_supported(panel, series, start_t, eff_n_days, acts, through=last):
            continue
        # 已核实的空区间同样有资格，不能由未来第一条事件决定建仓口径。
        exact_actions[code] = acts
        action_key.append((code, tuple(
            (a["ex_date"], a["bonus_share_per_10"], a["cash_div_per_10"], a.get("record_date"),
             "record_date" in a, "pay_date" in a, a.get("pay_date"), "share_listing_date" in a, a.get("share_listing_date"),
             "progress" in a, a.get("progress"))
            for a in acts
        )))
        for act in acts:
            if act["ex_date"] > panel.dates[start_t]:
                actions_at.setdefault(bisect_left(panel.dates, act["ex_date"]), []).append((code, act))
                record = act.get("record_date")
                if record and record < act["ex_date"]:
                    reg_t = bisect_right(panel.dates, record) - 1
                    registrations_at.setdefault(reg_t, []).append((code, act["ex_date"]))
    pit_panel = _pit_panel
    if (_panel is None and not (_study or research or is_etf_strat)
            and (clean_params["financial_filter"] or clean_params["industry_cap_pct"] < 99.99)):
        pit_panel = _load_research_panel(db)
    bt_cache_key = (
        panel.panel_seq,
        tuple(sorted(panel.confirmed_suspensions)),
        end_day_key,
        strategy_id,
        eff_pool,
        universe_mode,
        tuple(sorted(clean_params.items())),
        init_cash,
        slippage_bps,
        restated_fees,
        bool(include_stress),
        start_t,
        eff_n_days,
        pit_panel.panel_seq if pit_panel is not None else None,
        tuple(action_key),
        bool(_full_curve),
    )
    with _BACKTEST_LOCK:
        bt_hit = None if _study else _BACKTEST_CACHE.get(bt_cache_key)
        bt_hit_curve = None if (_study or bt_hit is None) else _BACKTEST_DAILY_CURVES.get(bt_cache_key)
    if bt_hit is not None:
        if _daily_curves_out is not None:
            if bt_hit_curve is not None:
                _daily_curves_out[strategy_id] = bt_hit_curve
            else:
                _daily_curves_out[strategy_id] = tuple(
                    (str(pt["date"]), float(init_cash) * (1.0 + float(pt["strategy_return_pct"]) / 100.0))
                    for pt in (bt_hit.get("equity_curve") or [])
                    if pt.get("date") and _clean_finite(pt.get("strategy_return_pct")) is not None
                )
        return _clone_backtest_result(bt_hit)

    if explicit_pit_mode:
        _check_history_range(panel, start_t, eff_n_days, active36_mode)
    if is_etf_strat and not research:
        for code in sorted(CORE_ETF_NAMES.keys() - exact_actions.keys()):
            _check_raw_etf_fallback(panel, panel.series[code], start_t, eff_n_days)
        if exact_actions:
            panel = _with_verified_etf_history(panel, exact_actions)

    cash = init_cash
    positions: dict[str, dict] = {}
    receivable_fen: dict[str | None, int] = {}
    unlisted: list[tuple[str | None, str, dict]] = []
    registered_qty: dict[tuple[str, str], int] = {}
    has_postings = False
    # 收盘只留权重，目标金额必须按次日开盘组合权益重算。
    pending_sells: dict[str, str] = {}
    pending_trims: dict[str, tuple[float, str]] = {}
    pending_buys: list[tuple[str, float, str, float | None]] = []

    regime = "risk_on"
    regime_note = "策略启动"
    last_rebal_t = -999
    max_pos = int(clean_params["max_positions"])
    rebal_days = int(clean_params["rebalance_days"])
    single_cap = float(clean_params["single_cap_pct"]) / 100.0
    industry_cap = float(clean_params["industry_cap_pct"]) / 100.0
    stop_loss_ratio = float(clean_params["stop_loss_pct"]) / 100.0
    ind_cap_hits = 0
    fin_guard_hits_box = [0]
    fin_eval_stats = [0, 0]
    rank_buffer = (
        int(round(max_pos * 1.8))
        if strategy_id in ("low_vol_value", "multifactor_core", "adaptive_alpha")
        else max_pos
    )

    bench_s = panel.series.get(panel.bench_code)
    bench_base = None
    for probe_t in range(start_t, eff_n_days):
        if bench_s is not None and bench_s.adj_close[probe_t] is not None and bench_s.adj_close[probe_t] > 0.0:
            bench_base = float(bench_s.adj_close[probe_t])
            break

    curve: list[dict] = []
    daily_equity_pts: list[tuple[str, float]] = []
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
    slip = slippage_bps / 10_000.0

    def simulation_fee(code, side, amount, day):
        if restated_fees:
            return workbench_v2.calc_trade_fee(code, side, amount)
        return workbench_v2.ledger_fee(code, side, amount, day)

    def post_dividend(act, day, dividend):
        nonlocal cash
        pay_day = act.get("pay_date") or None
        unknown = pay_day is None and ("pay_date" in act or "record_date" in act or "progress" in act)
        if dividend > 0 and (unknown or (pay_day and pay_day > day)):
            receivable_fen[pay_day] = receivable_fen.get(pay_day, 0) + round(dividend * 100)
        else:
            cash = round(cash + dividend, 2)

    def settle_actions(t: int, day: str) -> None:
        nonlocal cash, has_postings
        # 登记后独立于持仓存续，卖空原仓也不丢失待发股息。
        for pay_day in [d for d in receivable_fen if d is not None and d <= day]:
            cash = (round(cash * 100) + receivable_fen.pop(pay_day)) / 100
        for listing, code, lot in unlisted[:]:
            if listing is None or listing > day:
                continue
            unlisted.remove((listing, code, lot))
            pos = positions.get(code)
            if pos is None:
                positions[code] = lot
            else:
                pos["qty"] += lot["qty"]
                pos["cost_basis"] += lot["cost_basis"]
                pos["avg_raw_cost"] = pos["cost_basis"] / pos["qty"]
                pos["highest_raw"] = max(pos["highest_raw"], lot["highest_raw"])
        for code, act in actions_at.get(t, ()):
            pos = positions.get(code)
            record = act.get("record_date")
            if record and record < act["ex_date"]:
                base = registered_qty.get((code, day), 0)
            else:
                base = pos["qty"] if pos and pos["opened_t"] < t else 0
            if not base:
                continue
            listing = act.get("share_listing_date")
            legacy_direct = "record_date" not in act and "share_listing_date" not in act and "progress" not in act
            pending = listing > day if listing else not legacy_direct
            if pos is None:
                # 原仓成本已随卖出结清，登记份额仍独立享有派息和送股。
                bonus, cash_div = act["bonus_share_per_10"], act["cash_div_per_10"]
                delta = workbench_v2._quant_adjusted_qty(code, day, base, bonus) - base
                if delta < 0:
                    raise market_feed.MarketDataError(f"{code} {day} 登记后库存不足以完成折算")
                if delta:
                    sale = next((tr for tr in trades if tr["code"] == code and tr["side"] == "sell"
                                 and tr["trade_date"] > record), None)
                    if sale is None:
                        raise market_feed.MarketDataError(f"{code} {day} 缺少登记后卖出依据")
                    high = workbench_v2._ex_right_price(sale["price"], bonus, cash_div, workbench_v2._price_decimals(code))
                    lot = dict(exact_ledger=True, qty=delta, cost_basis=0.0, avg_raw_cost=0.0, highest_raw=high,
                               opened_t=t, acquired_t=panel.date_idx[sale["trade_date"]], last_mark=high, stop_price=None)
                    if pending:
                        unlisted.append((listing, code, lot))
                    else:
                        positions[code] = lot
                post_dividend(act, day, round(base * cash_div / 10, 2))
                has_postings = True
                continue
            terms = workbench_v2._quant_ex_right_terms(
                code, act, base, pos["avg_raw_cost"], pos["highest_raw"], pos["stop_price"],
            )
            if terms is None:
                continue
            has_postings = True
            qty, avg, high, stop, dividend = terms
            delta = qty - base
            qty = pos["qty"] + delta
            if qty <= 0:
                raise market_feed.MarketDataError(f"{code} {day} 登记后库存不足以完成折算")
            if base != pos["qty"]:
                avg = max(0.0001, (pos["cost_basis"] - dividend) / qty)
            locked = delta if delta > 0 and pending else 0
            qty -= locked
            pos.update(qty=qty, cost_basis=avg * qty, avg_raw_cost=avg, highest_raw=high, stop_price=stop)
            pos["last_mark"] = workbench_v2._ex_right_price(
                pos["last_mark"], act["bonus_share_per_10"], act["cash_div_per_10"],
                workbench_v2._price_decimals(code),
            )
            if locked:
                # 独立保存待上市批次，即使可卖仓位先清空，也不丢失成本或份额。
                unlisted.append((listing, code, dict(pos, qty=locked, cost_basis=avg * locked)))
            post_dividend(act, day, dividend)

    def position_units(pos: dict) -> float:
        return pos["qty"] if pos["exact_ledger"] else pos["adj_units"]

    def opening_value_fen(s: _Series, pos: dict, t: int) -> int | None:
        raw_open = s.open[t]
        open_state = s.open_tradable[t] if s.open_tradable is not None else s.tradable[t]
        day = panel.dates[t]
        dn, up = _series_open_limits(s, t, day)
        if type(open_state) is not bool or not _valid_open_price(s.code, raw_open, None, dn, up, day):
            return None
        mark = raw_open if pos["exact_ledger"] else s.adj_open[t]
        if mark is None or not math.isfinite(mark) or mark <= 0:
            return None
        return round(position_units(pos) * mark * 100)

    def opening_equity_fen(t: int) -> int | None:
        # 缺少任一持仓的开盘依据，不得借用当日收盘、前一日市值或申报成本。
        equity_fen = round(cash * 100)
        for code, pos in positions.items():
            value = opening_value_fen(panel.series[code], pos, t)
            if value is None:
                return None
            equity_fen += value
        return equity_fen

    incomplete_open_evidence = False
    last_day_blocked = False

    def order_equity_fen(s: _Series, t: int, side: str) -> int | None:
        # 缺证据的前序单保留现金和席位优先权，明确拒绝的订单不阻塞后序单。
        nonlocal day_blocked, incomplete_open_evidence
        if day_blocked:
            return None
        state, _ = _classify_open_fill(s, t, panel.dates[t], side)
        if state == "rejected":
            return None
        equity_fen = opening_equity_fen(t) if state == "fillable" else None
        if equity_fen is None:
            day_blocked = True
            incomplete_open_evidence = True
        return equity_fen

    def opening_evidence(s: _Series, t: int) -> str:
        return "unknown" if s.open_evidence is None else s.open_evidence[t]

    def queue_buy(code, weight, reason, atr):
        if code != SAFE_HAVEN_ETF:
            weight = min(weight, single_cap)
        close = panel.series[code].close[t]
        # 冻结时若连一手都不够，不到次晨用降价后的名额递补。
        if close is not None and _round_buy_qty(code, equity * weight, close):
            pending_buys.append((code, weight, reason, atr))

    def score_at(
        day_t: int,
        *,
        excluded_codes: set[str] | frozenset[str] = frozenset(),
        count_fin: bool = False,
    ) -> tuple[str, str, list[dict]]:
        counter = fin_guard_hits_box if count_fin else None
        if active36_mode:
            return _score_universe_at(
                panel,
                day_t,
                strategy_id,
                clean_params,
                prev_regime=regime,
                allowed_codes=_active36_codes_at(panel, day_t, set(positions.keys())),
                excluded_codes=excluded_codes,
                excluded_counter=counter,
                fin_eval_stats=fin_eval_stats if count_fin else None,
            )
        if _study:
            return rank(panel, day_t, strategy_id, clean_params, prev_regime=regime)
        return _score_universe_at(
            panel,
            day_t,
            strategy_id,
            clean_params,
            prev_regime=regime,
            excluded_codes=excluded_codes,
            excluded_counter=counter,
            fin_eval_stats=fin_eval_stats if count_fin else None,
        )

    for t in range(start_t, eff_n_days):
        day = panel.dates[t]
        signal_day = panel.dates[t - 1] if t > 0 else day

        # Step 1：第 t 日开盘按真实规则撮合 T-1 日排队委托（先卖后买）
        day_blocked = False
        if t in actions_at or receivable_fen or unlisted:
            settle_actions(t, day)
        if pending_sells:
            for code, reason in pending_sells.items():
                pos = positions[code]
                s = panel.series[code]
                if pos["acquired_t"] >= t or order_equity_fen(s, t, "sell") is None:
                    continue
                raw_sell_p = float(s.open[t]) * (1.0 - slip)
                if pos["exact_ledger"]:
                    display_qty = pos["qty"]
                    amount = round(raw_sell_p * display_qty * 100) / 100
                else:
                    adj_sell_p = float(s.adj_open[t]) * (1.0 - slip)
                    amount = round(pos["adj_units"] * adj_sell_p, 2)
                    display_qty = max(1, int(round(amount / raw_sell_p)))
                fee = simulation_fee(code, "sell", amount, day)
                if pos["exact_ledger"]:
                    net_fen = round(amount * 100) - round(fee * 100)
                    cash = (round(cash * 100) + net_fen) / 100
                    pnl = (net_fen - round(pos["cost_basis"] * 100)) / 100
                else:
                    cash += amount - fee
                    pnl = amount - fee - pos["cost_basis"]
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
                        "amount": amount,
                        "open_price": s.open[t],
                        "open_evidence": opening_evidence(s, t),
                        "budget_fen": opening_value_fen(s, pos, t),
                        "cash_after_fen": round(cash * 100),
                        "fee": fee,
                        "pnl": round(pnl, 2),
                        "reason": reason,
                    }
                )
                del positions[code]
            # 开盘未成交不追单；如收盘后仍需卖出，按当日可见输入重新产生信号。
            pending_sells = {}

        if pending_trims:
            for code, (weight, reason) in pending_trims.items():
                pos = positions.get(code)
                if pos is None or pos["acquired_t"] >= t:
                    continue
                s = panel.series[code]
                eq_fen = order_equity_fen(s, t, "sell")
                if eq_fen is None:
                    continue
                adj_sell_p = float(s.adj_open[t]) * (1.0 - slip)
                raw_sell_p = float(s.open[t]) * (1.0 - slip)
                value_fen = opening_value_fen(s, pos, t)
                trim_fen = value_fen - int(eq_fen * Decimal(str(weight)))
                if trim_fen * 100 <= eq_fen * 8:
                    continue
                sell_qty = _round_buy_qty(code, trim_fen * 10, round(s.open[t] * 1000))
                available = pos["qty"] if pos["exact_ledger"] else round(pos["adj_units"] * adj_sell_p / raw_sell_p)
                if not 0 < sell_qty <= available:
                    continue
                sell_amount = (round(raw_sell_p * sell_qty * 100) / 100 if pos["exact_ledger"]
                               else round(sell_qty * raw_sell_p, 2))
                fee = simulation_fee(code, "sell", sell_amount, day)
                cost_part = workbench_v2._prorate_cents(round(pos["cost_basis"] * 100), sell_qty, available) / 100
                pnl = sell_amount - fee - cost_part
                cash += sell_amount - fee
                if sell_qty >= available:
                    if pos["exact_ledger"]:
                        cash = round(cash, 2)
                        pnl = round(pnl, 2)
                    del positions[code]
                elif pos["exact_ledger"]:
                    cash = round(cash, 2)
                    pnl = round(pnl, 2)
                    pos["cost_basis"] = round(pos["cost_basis"] - cost_part, 2)
                    pos["qty"] -= sell_qty
                    pos["avg_raw_cost"] = pos["cost_basis"] / pos["qty"]
                else:
                    pos["cost_basis"] -= cost_part
                    pos["adj_units"] *= 1.0 - sell_qty / available
                    pos["avg_adj_cost"] = pos["cost_basis"] / pos["adj_units"]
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
                        "amount": sell_amount,
                        "open_price": s.open[t],
                        "open_evidence": opening_evidence(s, t),
                        "budget_fen": trim_fen,
                        "cash_after_fen": round(cash * 100),
                        "fee": fee,
                        "pnl": round(pnl, 2),
                        "reason": reason,
                    }
                )
            pending_trims = {}

        if pending_buys:
            for code, weight, reason, atr_opt in pending_buys:
                s = panel.series[code]
                eq_fen = order_equity_fen(s, t, "buy")
                if eq_fen is None:
                    continue
                is_safe_etf = strategy_id == "etf_rotation" and code == SAFE_HAVEN_ETF
                occupied = (
                    sum(1 for c in positions if c != SAFE_HAVEN_ETF)
                    if strategy_id == "etf_rotation"
                    else len(positions)
                )
                if code not in positions and not is_safe_etf and occupied >= max_pos:
                    continue
                if code in positions and strategy_id != "etf_rotation":
                    continue
                # 实际仓位按开盘计，手续费逐单扣除后再算下一个目标的可用预算。
                raw_exec_p = s.open[t] * (1.0 + slip)
                adj_exec_p = s.adj_open[t] * (1.0 + slip)
                existing = opening_value_fen(s, positions[code], t) if code in positions else 0
                gap = int(eq_fen * Decimal(str(weight))) - existing
                if code in positions and gap * 100 <= eq_fen * 8:
                    continue
                cash_fen = round(cash * 100)
                price_mills = round(s.open[t] * 1000) * (1 + slip)
                if restated_fees or day >= workbench_v2.FEE_V2_START:
                    budget_fen = min(gap, cash_fen)
                    qty, gross_fen, fee_fen = _funded_buy(code, price_mills, gap, cash_fen, day,
                                                          restated=restated_fees)
                    if not qty:
                        continue
                    amount, fee = gross_fen / 100, fee_fen / 100
                else:
                    # 旧版按原预留算法重放，不改变已归档的数量及现金。
                    budget_fen = min(gap, cash_fen * 996 // 1000)
                    qty = _round_buy_qty(code, budget_fen * 10, price_mills)
                    if qty <= 0:
                        continue
                    amount = round(raw_exec_p * qty, 2)
                    fee = simulation_fee(code, "buy", amount, day)
                    if round((amount + fee) * 100) > cash_fen:
                        budget_fen = max(0, cash_fen - round(fee * 100) - 1000)
                        qty = _round_buy_qty(code, budget_fen * 10, price_mills)
                        if qty <= 0:
                            continue
                        amount = round(raw_exec_p * qty, 2)
                        fee = simulation_fee(code, "buy", amount, day)
                    if round((amount + fee) * 100) > cash_fen:
                        continue
                cash = round(cash - amount - fee, 2)
                total_traded_notional += amount
                if code in exact_actions:
                    cost_fen = round(amount * 100) + round(fee * 100)
                    if code in positions:
                        old = positions[code]
                        cost_fen += round(old["cost_basis"] * 100)
                        old["qty"] += qty
                        old.update(cost_basis=cost_fen / 100, avg_raw_cost=cost_fen / 100 / old["qty"],
                                   highest_raw=max(old["highest_raw"], raw_exec_p), acquired_t=t)
                    else:
                        positions[code] = {
                            "exact_ledger": True, "qty": qty, "cost_basis": cost_fen / 100,
                            "avg_raw_cost": cost_fen / 100 / qty, "highest_raw": raw_exec_p,
                            "opened_t": t, "acquired_t": t, "last_mark": raw_exec_p,
                            "stop_price": round(raw_exec_p * (1 - stop_loss_ratio), workbench_v2._price_decimals(code)),
                        }
                elif code in positions:
                    old = positions[code]
                    new_units = old["adj_units"] + raw_exec_p * qty / adj_exec_p
                    old["adj_units"] = new_units
                    old["qty"] += qty
                    old["cost_basis"] += amount + fee
                    # 与 open-v2 quant_open.py 保持一致：持仓单位成本包含买入手续费
                    old["avg_adj_cost"] = old["cost_basis"] / new_units
                    old["acquired_t"] = t
                else:
                    adj_units = raw_exec_p * qty / adj_exec_p
                    cost_basis = amount + fee
                    unit_adj_cost = cost_basis / adj_units
                    stop_p = unit_adj_cost * (1.0 - stop_loss_ratio)
                    if atr_opt is not None and atr_opt > 0.0:
                        stop_p = max(stop_p, adj_exec_p - 2.0 * atr_opt)
                    positions[code] = {
                        "exact_ledger": False,
                        "qty": qty,
                        "adj_units": adj_units,
                        "avg_adj_cost": unit_adj_cost,
                        "cost_basis": cost_basis,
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
                        "amount": amount,
                        "open_price": s.open[t],
                        "open_evidence": opening_evidence(s, t),
                        "budget_fen": budget_fen,
                        "cash_after_fen": round(cash * 100),
                        "fee": fee,
                        "pnl": None,
                        "reason": reason,
                    }
                )
            pending_buys = []

        # 登记日交易结束后的库存决定权益，期间增仓不能增加应收或送转份额。
        for code, ex_date in registrations_at.get(t, ()):
            if code in positions:
                registered_qty[code, ex_date] = positions[code]["qty"]

        # 已成交部分及权益流水继续有效，阻塞日不产生正式估值或下一期信号。
        is_last_day = t == eff_n_days - 1
        if day_blocked:
            if is_last_day:
                last_day_blocked = True
                latest_ranked = []
                regime_note = f"{day} 存在待核验开盘证据，暂停生成新信号"
                break
            continue
        bar_err = _decision_bar_error(panel, strategy_id, day, end_t=eff_n_days - 1)
        if bar_err:
            raise market_feed.MarketDataError(bar_err)

        # Step 2：按第 t 日收盘价估值并更新净值曲线与最高价
        mv = 0.0
        for code, pos in positions.items():
            s = panel.series[code]
            mark_p = s.close[t] if pos["exact_ledger"] else s.adj_close[t]
            if mark_p is not None and mark_p > 0.0:
                p_val = float(mark_p)
                pos["last_mark"] = p_val
                high_key = "highest_raw" if pos["exact_ledger"] else "highest"
                if p_val > pos[high_key]:
                    pos[high_key] = p_val
            else:
                p_val = float(pos["last_mark"])
            mv += position_units(pos) * p_val

        for _, code, lot in unlisted:
            mark = panel.series[code].close[t]
            if mark is not None and mark > 0:
                lot["last_mark"] = mark
                lot["highest_raw"] = max(lot["highest_raw"], mark)
            mv += lot["qty"] * lot["last_mark"]
        if has_postings:
            mv = round(mv, 2)
            equity = round(cash + mv + sum(receivable_fen.values()) / 100, 2)
        else:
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
        if math.isfinite(equity):
            daily_equity_pts.append((day, float(equity)))

        if _study:
            curve[-1]["equity_fen"] = round(equity * 100)

        # Step 3a：O(1) 评估大盘择时状态（非调仓日避免重复扫描全市场 381 只股票）
        prev_regime = regime
        next_regime, next_note = _evaluate_regime_at(panel, t, strategy_id, clean_params, prev_regime=regime)
        regime = next_regime
        regime_note = next_note
        if is_last_day and strategy_id != "etf_rotation":
            if pit_panel is not None:
                # 截止日可能早于实时面板末日，叠加只影响本次预览的截面。
                panel = _with_pit_financials(panel, pit_panel, t=t)
            regime, regime_note, latest_ranked = score_at(t)
            break
        ordered_positions = sorted(positions.items(), key=lambda kv: (kv[1]["opened_t"], kv[0]))
        regime_reentry = strategy_id in ("rsrs_timing", "adaptive_alpha") and prev_regime == "risk_off" and regime == "risk_on"
        if regime == "risk_off" and strategy_id != "etf_rotation":
            for code, _ in ordered_positions:
                if code not in pending_sells:
                    pending_sells[code] = regime_note
            continue

        # 3b. 持仓个股每日风控退出检查
        etf_protective_exit = False
        for code, pos in ordered_positions:
            if code in pending_sells:
                continue
            s = panel.series[code]
            exact = pos["exact_ledger"]
            cl = s.close[t] if exact else s.adj_close[t]
            if cl is None or cl <= 0.0:
                continue
            cl_f = float(cl)
            avg_cost = pos["avg_raw_cost"] if exact else pos["avg_adj_cost"]
            highest = pos["highest_raw"] if exact else pos["highest"]
            # ATR 与均线沿用连续复权序列，比较时换算到当日原始报价尺度。
            scale = cl_f / s.adj_close[t] if exact and s.adj_close[t] and s.adj_close[t] > 0 else 1.0
            held_days = t - pos["opened_t"]
            if code != SAFE_HAVEN_ETF and cl_f <= avg_cost * (1.0 - stop_loss_ratio):
                pending_sells[code] = f"触及 {clean_params['stop_loss_pct']:g}% 硬止损离场"
                if strategy_id == "etf_rotation":
                    etf_protective_exit = True
                continue
            if strategy_id in ("adaptive_alpha", "etf_rotation") and code != SAFE_HAVEN_ETF:
                atr = _series_atr(s, t, 14)
                trail_why = _adaptive_chandelier_exit_reason(cl_f, avg_cost, highest, atr * scale if atr is not None else None)
                if trail_why is not None:
                    pending_sells[code] = trail_why
                    if strategy_id == "etf_rotation":
                        etf_protective_exit = True
            elif strategy_id == "turtle_breakout":
                lows10 = [s.adj_low[i] for i in range(max(0, t - 10), t) if s.adj_low[i] is not None]
                atr_val = pos.get("atr")
                if atr_val is None:
                    atr_val = _series_atr(s, t, 14)
                if atr_val is None:
                    atr_val = cl_f * 0.025
                else:
                    atr_val *= scale
                if lows10 and cl_f < min(lows10) * scale:
                    pending_sells[code] = "跌破10日唐奇安低点止盈/离场"
                elif cl_f < highest - 2.0 * atr_val:
                    pending_sells[code] = "回撤触及 2×ATR 移动止损"
            elif strategy_id == "short_reversal":
                ma10 = _series_ma(s, t, 10)
                if cl_f >= avg_cost * 1.06:
                    pending_sells[code] = "超跌反弹止盈 (+6%)"
                elif held_days >= 2 and ma10 is not None and cl_f >= ma10 * scale:
                    pending_sells[code] = "均值回归站上MA10止盈"
                elif held_days >= rebal_days:
                    pending_sells[code] = f"持满 {rebal_days} 个交易日轮换退出"

        # ETF 末日预览沿用当日保护退出名单，不再撮合次日订单。
        if is_last_day:
            last_day_excl = set(pending_sells)
            regime, regime_note, latest_ranked = score_at(t, excluded_codes=last_day_excl)
            break

        # 3c. 组合回撤保护观察与调仓调度（回撤超阈值时即使非定期调仓日或已满仓，也会按统一半仓目标削减续持仓位，连续触发严格幂等）
        dd_stop_pct = float(clean_params.get("max_drawdown_stop_pct", 0.0) or 0.0)
        cur_dd_pct = (
            ((peak_eq - equity) / peak_eq * 100.0)
            if (strategy_id != "etf_rotation" and dd_stop_pct > 0.0 and peak_eq > 0.0 and equity < peak_eq)
            else 0.0
        )
        dd_braked = dd_stop_pct > 0.0 and cur_dd_pct >= dd_stop_pct

        is_daily_entry = strategy_id in ("turtle_breakout", "short_reversal")
        etf_exit_rebal = strategy_id == "etf_rotation" and etf_protective_exit
        active_count = len([c for c in positions if c not in pending_sells])
        if is_daily_entry:
            do_rebal = active_count < max_pos
        else:
            do_rebal = bool(regime_reentry or etf_exit_rebal or (t - last_rebal_t) >= rebal_days)

        if not do_rebal and not dd_braked:
            continue
        if do_rebal and not is_daily_entry:
            last_rebal_t = t

        def _queue_kept_drawdown_trims(
            kept_list: list[str],
            kept_targets: dict[str, tuple[float, bool]],
        ) -> None:
            nonlocal ind_cap_hits
            if not dd_braked or equity <= 0.0:
                return
            eq_fen_close = round(equity * 100)
            for kc in kept_list:
                if kc in pending_sells or kc not in kept_targets:
                    continue
                pos_k = positions[kc]
                s_k = panel.series[kc]
                ref_raw = s_k.close[t]
                if ref_raw is None or ref_raw <= 0.0:
                    continue
                cur_val_fen = round(position_units(pos_k) * pos_k["last_mark"] * 100)
                tgt_w, clipped_k = kept_targets[kc]
                trim_gap_fen = cur_val_fen - int(eq_fen_close * Decimal(str(tgt_w)))
                if trim_gap_fen * 100 <= eq_fen_close * 8:
                    continue
                if _round_buy_qty(kc, trim_gap_fen * 10, round(float(ref_raw) * 1000)) <= 0:
                    continue
                if clipped_k:
                    ind_cap_hits += 1
                trim_reason = f"组合回撤达 {cur_dd_pct:.1f}% 半仓刹车减仓"
                if clipped_k:
                    trim_reason += " · 行业限额控仓"
                pending_trims[kc] = (tgt_w, trim_reason)

        if not do_rebal:
            if regime != "risk_off":
                kept_only = [c for c, _ in ordered_positions if c not in pending_sells]
                if kept_only:
                    base_scale = (
                        _regime_exposure_scale(panel, t, strategy_id, clean_params)
                        if strategy_id == "adaptive_alpha"
                        else 1.0
                    )
                    kept_targets, _ = _compute_drawdown_basket_targets(
                        panel=panel,
                        t=t,
                        strategy_id=strategy_id,
                        kept_codes=kept_only,
                        picks=[],
                        ranked_hints=None,
                        max_pos=max_pos,
                        single_cap=single_cap,
                        industry_cap=industry_cap,
                        exposure_scale=base_scale * 0.5,
                        industry_of=lambda c: _series_industry_at(panel.series.get(c), t),
                    )
                    _queue_kept_drawdown_trims(kept_only, kept_targets)
            continue

        etf_excl = set(pending_sells.keys()) if (strategy_id == "etf_rotation" and pending_sells) else frozenset()
        regime, regime_note, ranked = score_at(t, excluded_codes=etf_excl, count_fin=True)
        rank_pos = {item["code"]: idx + 1 for idx, item in enumerate(ranked)}
        if strategy_id == "etf_rotation":
            target_codes = {item["code"] for item in ranked}
            for code, _ in ordered_positions:
                if code not in target_codes and code not in pending_sells:
                    pending_sells[code] = "ETF 动量轮动切出"
            total_w = sum(float(it.get("weight_hint", 1.0)) for it in ranked) or 1.0
            for item in ranked:
                code = item["code"]
                weight = item["weight_hint"] / total_w
                if code in positions:
                    if code == SAFE_HAVEN_ETF and code not in pending_sells:
                        current = position_units(positions[code]) * positions[code]["last_mark"]
                        direction = _safe_haven_rebal_dir(equity, weight, current)
                        if direction > 0:
                            queue_buy(code, weight, item["reason"], None)
                        elif direction < 0:
                            pending_trims[code] = (weight, "国债ETF避险减仓释放风险仓位")
                    continue
                queue_buy(code, weight, item["reason"], None)
        elif strategy_id in ("turtle_breakout", "short_reversal"):
            kept_codes = [c for c, _ in ordered_positions if c not in pending_sells]
            open_slots = max(0, max_pos - len(kept_codes))
            picks = [it for it in ranked if it["code"] not in positions][:open_slots] if open_slots > 0 else []
            if dd_braked:
                hint_map = {it["code"]: float(it.get("weight_hint", 1.0)) for it in ranked}
                kept_targets, pick_targets = _compute_drawdown_basket_targets(
                    panel=panel,
                    t=t,
                    strategy_id=strategy_id,
                    kept_codes=kept_codes,
                    picks=picks,
                    ranked_hints=hint_map,
                    max_pos=max_pos,
                    single_cap=single_cap,
                    industry_cap=industry_cap,
                    exposure_scale=0.5,
                    industry_of=lambda c: _series_industry_at(panel.series.get(c), t),
                )
                _queue_kept_drawdown_trims(kept_codes, kept_targets)
                for item in picks:
                    weight, was_clipped = pick_targets.get(item["code"], (0.0, False))
                    if was_clipped:
                        ind_cap_hits += 1
                    if weight <= 1e-9:
                        continue
                    why = f"{item['reason']} · 组合回撤半仓刹车"
                    if was_clipped:
                        why += " · 行业限额控仓"
                    queue_buy(item["code"], weight, why, item.get("atr"))
            elif open_slots > 0:
                w_sum = sum(float(it.get("weight_hint", 1.0)) for it in picks) or 1.0
                kept_ind_w: dict[str, float] = {}
                if industry_cap < 0.9999 and equity > 0.0:
                    for kc in kept_codes:
                        ind_k = _series_industry_at(panel.series.get(kc), t)
                        if ind_k is not None:
                            pos_k = positions[kc]
                            kept_ind_w[ind_k] = kept_ind_w.get(ind_k, 0.0) + (position_units(pos_k) * pos_k["last_mark"]) / equity
                pre_capped = [
                    (item["code"], min(item["weight_hint"] / w_sum * (open_slots / max_pos), single_cap))
                    for item in picks
                ]
                capped = _apply_industry_exposure_cap(
                    pre_capped,
                    industry_cap=industry_cap,
                    kept_weights_by_industry=kept_ind_w,
                    industry_of=lambda c: _series_industry_at(panel.series.get(c), t),
                )
                for item, (_, weight, was_clipped) in zip(picks, capped):
                    if was_clipped:
                        ind_cap_hits += 1
                    if weight <= 1e-9:
                        continue
                    why = f"{item['reason']} · 行业限额控仓" if was_clipped else item["reason"]
                    queue_buy(item["code"], weight, why, item.get("atr"))
        else:
            # 截面排名轮动 + 持仓缓冲带（降低无谓换手）
            for code, _ in ordered_positions:
                if code in pending_sells:
                    continue
                rk = rank_pos.get(code)
                if rk is None or rk > rank_buffer:
                    pending_sells[code] = f"排名跌出前 {rank_buffer} 名轮出"
            kept_codes = [c for c, _ in ordered_positions if c not in pending_sells]
            open_slots = max(0, max_pos - len(kept_codes))
            if dd_braked and regime != "risk_off":
                available = [it for it in ranked if it["code"] not in positions] if open_slots > 0 else []
                if _study and available:
                    available = _study.entries(available, t, equity, max_pos, single_cap)
                picks = available[:open_slots]
                base_scale = (
                    _regime_exposure_scale(panel, t, strategy_id, clean_params)
                    if strategy_id == "adaptive_alpha"
                    else 1.0
                )
                hint_map = {it["code"]: float(it.get("weight_hint", 1.0)) for it in ranked}
                kept_targets, pick_targets = _compute_drawdown_basket_targets(
                    panel=panel,
                    t=t,
                    strategy_id=strategy_id,
                    kept_codes=kept_codes,
                    picks=picks,
                    ranked_hints=hint_map,
                    max_pos=max_pos,
                    single_cap=single_cap,
                    industry_cap=industry_cap,
                    exposure_scale=base_scale * 0.5,
                    industry_of=lambda c: _series_industry_at(panel.series.get(c), t),
                )
                _queue_kept_drawdown_trims(kept_codes, kept_targets)
                for item in picks:
                    weight, was_clipped = pick_targets.get(item["code"], (0.0, False))
                    if was_clipped:
                        ind_cap_hits += 1
                    if weight <= 1e-9:
                        continue
                    why_base = f"排名第 {rank_pos[item['code']]} · {item['reason']} · 组合回撤半仓刹车"
                    queue_buy(item["code"], weight, f"{why_base} · 行业限额控仓" if was_clipped else why_base, item.get("atr"))
            elif open_slots > 0:
                # 先按原名次处理续持和退出，递补只允许影响收盘后的新仓队列。
                available = [it for it in ranked if it["code"] not in positions]
                if _study:
                    available = _study.entries(available, t, equity, max_pos, single_cap)
                picks = available[:open_slots]
                weight_sum = sum(it["weight_hint"] for it in picks) or 1.0
                exposure_scale = (
                    _regime_exposure_scale(panel, t, strategy_id, clean_params)
                    if strategy_id == "adaptive_alpha"
                    else 1.0
                )
                kept_ind_w = {}
                if industry_cap < 0.9999 and equity > 0.0:
                    for kc in kept_codes:
                        ind_k = _series_industry_at(panel.series.get(kc), t)
                        if ind_k is not None:
                            pos_k = positions[kc]
                            kept_ind_w[ind_k] = kept_ind_w.get(ind_k, 0.0) + (position_units(pos_k) * pos_k["last_mark"]) / equity
                pre_capped = [
                    (item["code"], min(item["weight_hint"] / weight_sum * (open_slots / max_pos) * exposure_scale, single_cap))
                    for item in picks
                ]
                capped = _apply_industry_exposure_cap(
                    pre_capped,
                    industry_cap=industry_cap,
                    kept_weights_by_industry=kept_ind_w,
                    industry_of=lambda c: _series_industry_at(panel.series.get(c), t),
                )
                for item, (_, weight, was_clipped) in zip(picks, capped):
                    if was_clipped:
                        ind_cap_hits += 1
                    if weight <= 1e-9:
                        continue
                    why_base = f"排名第 {rank_pos[item['code']]} · {item['reason']}"
                    queue_buy(item["code"], weight, f"{why_base} · 行业限额控仓" if was_clipped else why_base, item.get("atr"))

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

    # 格式化最新一期候选信号（便于前端一键跟单或预览，与回测/自动舱同步叠加组合回撤半仓刹车）
    top_n = int(clean_params["max_positions"])
    last_idx = eff_n_days - 1
    current_signals = []
    latest_picks = latest_ranked if strategy_id == "etf_rotation" else latest_ranked[:top_n]
    w_sum = sum(float(it.get("weight_hint", 1.0)) for it in latest_picks) or 1.0
    last_scale = (
        _regime_exposure_scale(panel, last_idx, strategy_id, clean_params)
        if strategy_id == "adaptive_alpha"
        else 1.0
    )
    dd_stop_end = float(clean_params.get("max_drawdown_stop_pct", 0.0) or 0.0)
    last_dd_pct = (
        ((peak_eq - equity) / peak_eq * 100.0)
        if (strategy_id != "etf_rotation" and dd_stop_end > 0.0 and peak_eq > 0.0 and equity < peak_eq)
        else 0.0
    )
    last_dd_braked = dd_stop_end > 0.0 and last_dd_pct >= dd_stop_end
    if last_dd_braked:
        last_scale *= 0.5
        if not last_day_blocked and "半仓刹车" not in regime_note:
            regime_note = f"{regime_note} · 组合回撤 {last_dd_pct:.1f}% 半仓刹车"
    sig_slot_scale = (
        1.0
        if strategy_id == "etf_rotation"
        else ((len(latest_picks) / max(top_n, 1)) if last_dd_braked else 1.0)
    )
    pre_sig_weights = []
    for it in latest_picks:
        cap_f = 1.0 if (strategy_id == "etf_rotation" and it["code"] == SAFE_HAVEN_ETF) else single_cap
        pre_sig_weights.append(
            (it["code"], min(cap_f, (float(it.get("weight_hint", 1.0)) / w_sum) * sig_slot_scale * last_scale))
        )
    capped_sigs = _apply_industry_exposure_cap(
        pre_sig_weights,
        industry_cap=industry_cap if strategy_id != "etf_rotation" else 1.0,
        kept_weights_by_industry={},
        industry_of=lambda c: _series_industry_at(panel.series.get(c), last_idx),
    )
    for it, (_, final_w, was_clipped) in zip(latest_picks, capped_sigs):
        s = panel.series.get(it["code"])
        px = float(s.close[last_idx]) if (s is not None and 0 <= last_idx < len(s.close) and s.close[last_idx] is not None) else 0.0
        sig_reason = it["reason"]
        if last_dd_braked:
            sig_reason += " · 组合回撤半仓刹车"
        if was_clipped:
            sig_reason += " · 行业限额控仓"
        current_signals.append(
            {
                "code": it["code"],
                "name": it["name"],
                "price": round(px, 3 if market_feed.is_etf_code(it["code"]) else 2),
                "target_weight_pct": round(final_w * 100.0, 1),
                "reason": sig_reason,
            }
        )

    total_fees_val = round(math.fsum(float(tr["fee"]) for tr in trades), 2)
    recent_60d_return_pct: float | None = None
    recent_60d_excess_pct: float | None = None
    if len(curve) > 60:
        c_end = curve[-1]
        c_base = curve[-61]
        s_base = 1.0 + float(c_base["strategy_return_pct"]) / 100.0
        s_end = 1.0 + float(c_end["strategy_return_pct"]) / 100.0
        b_base = 1.0 + float(c_base["benchmark_return_pct"]) / 100.0
        b_end = 1.0 + float(c_end["benchmark_return_pct"]) / 100.0
        if s_base > 1e-6 and b_base > 1e-6:
            recent_60d_return_pct = round((s_end / s_base - 1.0) * 100.0, 2)
            r60_b = round((b_end / b_base - 1.0) * 100.0, 2)
            recent_60d_excess_pct = round(recent_60d_return_pct - r60_b, 2)
    recent_headwind = bool(recent_60d_excess_pct is not None and recent_60d_excess_pct <= -6.0)

    pool_codes = set(CORE_ETF_NAMES) if is_etf_strat else {
        s.code for s in panel.series.values() if not s.is_etf and _first_active_univ_index(s) < eff_n_days
    }
    covered_symbol_count = len(pool_codes)
    has_hist_industry = (not is_etf_strat) and any(
        s_obj.industry is not None
        and any(s_obj.industry[idx] is not None for idx in range(start_t, max(start_t, eff_n_days - 1)))
        for s_obj in panel.series.values()
        if not s_obj.is_etf
    )
    has_hist_financials = fin_eval_stats[1] > 0
    has_surv_bias = False if is_etf_strat else (panel.universe_mode in ("live_active_lookback", "research_static"))

    if is_etf_strat:
        out_universe_mode = "etf_fixed"
        out_universe_label = "6大跨资产核心ETF固定池"
    elif active36_mode:
        out_universe_mode = "pit_active36"
        out_universe_label = "历史周名单成交额前36+持仓（仅模拟范围近似，非线上复刻）"
    else:
        out_universe_mode = panel.universe_mode
        out_universe_label = panel.universe_label
    ledger_codes = {trade["code"] for trade in trades} | positions.keys()
    all_exact_ledger = bool(exact_actions) and (ledger_codes or pool_codes) <= exact_actions.keys()
    bt_result = {
        "strategy_id": strategy_id,
        "strategy_name": spec["name"],
        "pool": eff_pool,
        "pool_label": POOL_LABELS[eff_pool],
        "params": clean_params,
        "data_source": panel.data_source,
        "benchmark_code": panel.bench_code,
        "slippage_bps": slippage_bps,
        "fee_version": workbench_v2.FEE_VERSION if restated_fees else "ledger-by-trade-date",
        "accounting_basis": "cash_and_share_ledger" if all_exact_ledger else "total_return_reinvested",
        "universe_mode": out_universe_mode,
        "universe_label": out_universe_label,
        "has_survivorship_bias": has_surv_bias,
        "universe_as_of": curve[-1]["date"] if curve else panel.dates[eff_n_days - 1],
        "covered_symbol_count": covered_symbol_count,
        "period_start": panel.dates[start_t],
        "period_end": panel.dates[eff_n_days - 1],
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
        "total_fees": total_fees_val,
        "annual_turnover_pct": round(annual_turnover, 1),
        "recent_60d_return_pct": recent_60d_return_pct,
        "recent_60d_excess_pct": recent_60d_excess_pct,
        "recent_headwind": recent_headwind,
        "industry_cap_applied_count": ind_cap_hits,
        "industry_cap_historical_covered": has_hist_industry,
        "financial_filter_excluded_count": fin_guard_hits_box[0],
        "financial_filter_evaluated_count": fin_eval_stats[0],
        "financial_filter_covered_count": fin_eval_stats[1],
        "financial_filter_historical_covered": has_hist_financials,
        "incomplete_open_evidence": incomplete_open_evidence,
        "signals_blocked": last_day_blocked,
        "regime": regime,
        "regime_note": regime_note,
        "equity_curve": curve if (_study or _full_curve) else _downsample_curve(curve),
        "recent_trades": list(reversed(trades[-40:])),
        "current_signals": current_signals,
    }
    if explicit_pit_mode:
        bt_result["research_revision"] = panel.revision
    if _study:
        bt_result["diagnostics"] = _study.diagnostics(trades, positions, curve, init_cash, equity)
        return bt_result  # 研究窗口单独汇总，不能挤占已有的普通回测缓存。
    if include_stress:
        stress_bps = round(max(15.0, float(slippage_bps) * 3.0), 2) if slippage_bps > 0 else 15.0
        stress_bt = run_portfolio_backtest(
            db,
            strategy_id,
            pool=eff_pool,
            params=clean_params,
            initial_cash=init_cash,
            lookback_days=lookback_days,
            start_date=clean_start_date,
            end_date=clean_end_date,
            slippage_bps=stress_bps,
            feed=feed,
            restated_fees=restated_fees,
            universe_mode=universe_mode,
            include_stress=False,
            _verified_actions=exact_actions,
            _panel=base_panel,
            _pit_panel=pit_panel,
        )
        bt_result["slippage_stress"] = {
            "incomplete_open_evidence": stress_bt["incomplete_open_evidence"],
            "signals_blocked": stress_bt["signals_blocked"],
            "slippage_bps": stress_bps,
            "final_equity": stress_bt["final_equity"],
            "total_return_pct": stress_bt["total_return_pct"],
            "annual_return_pct": stress_bt["annual_return_pct"],
            "max_drawdown_pct": stress_bt["max_drawdown_pct"],
            "sharpe_ratio": stress_bt["sharpe_ratio"],
            "total_fees": stress_bt["total_fees"],
            "return_drop_pct": round(bt_result["total_return_pct"] - stress_bt["total_return_pct"], 2),
        }
    daily_eq_tuple = tuple(daily_equity_pts)
    if _daily_curves_out is not None:
        _daily_curves_out[strategy_id] = daily_eq_tuple
    with _BACKTEST_LOCK:
        if cache_epoch != _CACHE_EPOCH or _panel is not None:
            return bt_result
        if len(_BACKTEST_CACHE) >= 128 and bt_cache_key not in _BACKTEST_CACHE:
            _BACKTEST_CACHE.clear()
            _BACKTEST_DAILY_CURVES.clear()
        _BACKTEST_CACHE[bt_cache_key] = _clone_backtest_result(bt_result)
        _BACKTEST_DAILY_CURVES[bt_cache_key] = daily_eq_tuple
    return bt_result


def _plain_guide_for(strategy_id: str) -> dict[str, str]:
    guide = STRATEGY_PLAIN_GUIDES.get(strategy_id)
    if guide is not None:
        return dict(guide)
    return {
        "suitable_for": "偏好规则化纪律执行的投资者",
        "market_fit": "常态市场环境",
        "risk_level": "中等风险",
    }


def _finite_metric(val: object, default: float = 0.0) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return float(val)
    return default


def build_quant_recommendations(strategies: list[dict], *, reference_capital: float = 500_000.0) -> dict:
    """面向 20 万+ 主流资金：提炼当前大盘温度，并按行情适配与风险收益比直推前 2 套主力策略。"""
    ref_cap = float(reference_capital)
    if not math.isfinite(ref_cap) or ref_cap <= 0.0:
        raise ValueError("参考本金须为正的有限数字")

    ready_cards = [
        c for c in strategies if isinstance(c, dict) and c.get("available") and isinstance(c.get("metrics"), dict)
        and not c.get("incomplete_open_evidence") and not c["metrics"].get("incomplete_open_evidence")
    ]
    by_id = {str(c["id"]): c for c in ready_cards}

    # 1. 提炼当前市场温度
    timing_ids = ("adaptive_alpha", "rsrs_timing", "steady_momentum")
    timing_cards = [by_id[sid] for sid in timing_ids if sid in by_id]
    off_count = sum(1 for c in timing_cards if c["metrics"].get("regime") == "risk_off")
    aa_card = by_id.get("adaptive_alpha")
    aa_note = str(aa_card["metrics"].get("regime_note") or "") if aa_card is not None else ""
    aa_defensive_60 = aa_card is not None and aa_card["metrics"].get("regime") == "risk_on" and (
        "60%" in aa_note or "震荡防守" in aa_note
    )
    etf_card = by_id.get("etf_rotation")
    etf_in_bonds = bool(
        etf_card is not None
        and isinstance(etf_card.get("current_signals"), list)
        and any(s.get("code") == SAFE_HAVEN_ETF for s in etf_card["current_signals"])
    )

    if not ready_cards:
        weather_code = "range_selective"
        weather_label = "数据待刷新"
        weather_summary = "历史回测行情暂未就绪，请先刷新后再查看当前行情主力策略。"
    elif (aa_card is not None and aa_card["metrics"].get("regime") == "risk_off") or (
        timing_cards and off_count >= (len(timing_cards) + 1) // 2
    ):
        weather_code = "bear_defensive"
        weather_label = "弱市防守"
        weather_summary = "大盘择时信号偏弱，优先配置带空仓风控或跨资产国债/黄金避险的防守型策略，严控回撤。"
    elif aa_defensive_60 or etf_in_bonds or off_count > 0:
        weather_code = "range_selective"
        weather_label = "震荡精选"
        weather_summary = "大盘处于震荡整固区间，建议控仓精选全天候自适应、低波价值或跨资产 ETF 轮动策略，切忌追高。"
    else:
        weather_code = "bull_attack"
        weather_label = "多头进攻"
        weather_summary = "大盘趋势共振向好，可顺势配置全天候自适应阿尔法、机构多因子或动量趋势策略把握主升行情。"

    weather_bonus_map: dict[str, dict[str, float]] = {
        "bear_defensive": {
            "etf_rotation": 2.3,
            "adaptive_alpha": 2.1,
            "low_vol_value": 1.3,
            "rsrs_timing": 0.9,
            "multifactor_core": 0.4,
            "steady_momentum": -0.5,
            "short_reversal": -0.8,
            "turtle_breakout": -0.2,
        },
        "range_selective": {
            "adaptive_alpha": 2.3,
            "etf_rotation": 1.7,
            "low_vol_value": 1.6,
            "multifactor_core": 1.3,
            "short_reversal": 0.7,
            "rsrs_timing": 0.4,
            "steady_momentum": 0.2,
            "turtle_breakout": -0.3,
        },
        "bull_attack": {
            "adaptive_alpha": 2.3,
            "multifactor_core": 1.6,
            "steady_momentum": 1.4,
            "rsrs_timing": 1.2,
            "etf_rotation": 1.0,
            "low_vol_value": 0.8,
            "turtle_breakout": 0.7,
            "short_reversal": 0.2,
        },
    }
    spec_order = {spec["id"]: idx for idx, spec in enumerate(STRATEGY_SPECS)}

    # 2. 按当前大盘温度 + 风险收益比（夏普/卡玛/回撤控制）直推前 2 套主力策略
    # 当存在主力上架策略（非 research_control）时，将研究对照组排除在主推精选之外
    core_ready_cards = [c for c in ready_cards if c.get("shelf_tier", "core") != "research_control"]
    recommend_pool = core_ready_cards if core_ready_cards else ready_cards
    scored: list[tuple[float, int, dict, float, float, float]] = []
    for card in recommend_pool:
        sid = str(card["id"])
        w_score = weather_bonus_map[weather_code].get(sid, 0.0)
        m = card["metrics"]
        sharpe = _finite_metric(m.get("sharpe_ratio"), 0.0)
        calmar = _finite_metric(m.get("calmar_ratio"), 0.0)
        mdd = max(0.0, _finite_metric(m.get("max_drawdown_pct"), 0.0))
        perf_score = (
            max(-2.0, min(3.0, sharpe)) * 0.8
            + max(-1.5, min(2.5, calmar)) * 0.5
            - min(40.0, mdd) * 0.04
        )
        scored.append((w_score + perf_score, -spec_order.get(sid, 99), card, sharpe, calmar, mdd))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

    badges = ("当前行情首选", "稳健底仓搭配")
    featured: list[dict] = []
    for idx, (_, _, card, sharpe, calmar, mdd) in enumerate(scored[:2]):
        sid = str(card["id"])
        guide = _plain_guide_for(sid)
        featured.append(
            {
                "strategy_id": sid,
                "name": str(card["name"]),
                "badge": badges[idx],
                "reason": f"{weather_label}阶段风险收益比居前（夏普 {sharpe:.2f} / 回撤 {mdd:.1f}%），{guide['market_fit']}。",
                "sharpe_ratio": round(sharpe, 2),
                "calmar_ratio": round(calmar, 2),
                "max_drawdown_pct": round(mdd, 2),
                "recent_headwind": bool(card["metrics"].get("recent_headwind")),
                "recent_60d_excess_pct": card["metrics"].get("recent_60d_excess_pct"),
            }
        )

    tiers = [200_000, 500_000, 1_000_000]
    if ref_cap <= 200_000.0:
        ref_tier = "200000"
    elif ref_cap <= 500_000.0:
        ref_tier = "500000"
    else:
        ref_tier = "1000000"

    return {
        "reference_capital": round(ref_cap, 2),
        "reference_tier": ref_tier,
        "tiers": tiers,
        "market_weather": {
            "code": weather_code,
            "label": weather_label,
            "summary": weather_summary,
        },
        "featured": featured,
    }


def _showcase_card_ready(spec: dict, bt: dict) -> dict:
    card = {
        "id": spec["id"],
        "name": spec["name"],
        "category": spec["category"],
        "category_tone": spec["category_tone"],
        "shelf_tier": spec.get("shelf_tier", "core"),
        "asset_class": spec["asset_class"],
        "default_pool": spec["default_pool"],
        "default_pool_label": POOL_LABELS[spec["default_pool"]],
        "tagline": spec["tagline"],
        "rules_summary": spec["rules_summary"],
        "default_params": dict(spec["default_params"]),
        "plain_guide": _plain_guide_for(spec["id"]),
        "status": "ready",
        "available": True,
        "incomplete_open_evidence": bool(bt.get("incomplete_open_evidence")),
        "signals_blocked": bool(bt.get("signals_blocked")),
        "unavailable_reason": None,
        "metrics": {
            "incomplete_open_evidence": bool(bt.get("incomplete_open_evidence")),
            "signals_blocked": bool(bt.get("signals_blocked")),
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
            "calmar_ratio": bt["calmar_ratio"],
            "win_rate_pct": bt["win_rate_pct"],
            "trade_count": bt["trade_count"],
            "total_fees": bt.get("total_fees"),
            "recent_60d_return_pct": bt.get("recent_60d_return_pct"),
            "recent_60d_excess_pct": bt.get("recent_60d_excess_pct"),
            "recent_headwind": bool(bt.get("recent_headwind")),
            "regime": bt["regime"],
            "regime_note": bt["regime_note"],
        },
        "current_signals": bt["current_signals"],
    }
    if spec.get("risk_warning"):
        card["risk_warning"] = spec["risk_warning"]
    return card


def _showcase_card_unavailable(spec: dict, reason: str) -> dict:
    card = {
        "id": spec["id"],
        "name": spec["name"],
        "category": spec["category"],
        "category_tone": spec["category_tone"],
        "shelf_tier": spec.get("shelf_tier", "core"),
        "asset_class": spec["asset_class"],
        "default_pool": spec["default_pool"],
        "default_pool_label": POOL_LABELS[spec["default_pool"]],
        "tagline": spec["tagline"],
        "rules_summary": spec["rules_summary"],
        "default_params": dict(spec["default_params"]),
        "plain_guide": _plain_guide_for(spec["id"]),
        "status": "unavailable",
        "available": False,
        "unavailable_reason": reason or "历史行情暂不可用",
        "metrics": None,
        "current_signals": None,
    }
    if spec.get("risk_warning"):
        card["risk_warning"] = spec["risk_warning"]
    return card


def _clone_showcase_card(card: dict) -> dict:
    cloned = {
        **card,
        "shelf_tier": card.get("shelf_tier", STRATEGY_BY_ID.get(str(card["id"]), {}).get("shelf_tier", "core")),
        "default_params": dict(card["default_params"]),
        "plain_guide": dict(card["plain_guide"]) if isinstance(card.get("plain_guide"), dict) else _plain_guide_for(str(card["id"])),
        "metrics": dict(card["metrics"]) if isinstance(card.get("metrics"), dict) else None,
        "current_signals": (
            [dict(s) for s in card["current_signals"]]
            if isinstance(card.get("current_signals"), list)
            else None
        ),
    }
    if "risk_warning" not in cloned:
        spec_rw = STRATEGY_BY_ID.get(str(card["id"]), {}).get("risk_warning")
        if spec_rw:
            cloned["risk_warning"] = spec_rw
    return cloned


def build_core_satellite_overview(
    db,
    *,
    reference_capital: float = 500_000.0,
    strategies: list[dict] | None = None,
    feed: market_feed.MarketFeed | None = None,
) -> list[dict]:
    """计算核心卫星 50/50 双仓组合在共同交易日交集上的精确合表日频绩效指标。"""
    ref_cap = float(reference_capital)
    if not math.isfinite(ref_cap) or ref_cap <= 0.0:
        raise ValueError("参考本金须为正的有限数字")
    feed = feed or market_feed.default_feed()
    core_cash = round(ref_cap / 2.0, 2)
    sat_cash = round(ref_cap - core_cash, 2)
    strat_by_id = {str(c["id"]): c for c in (strategies or []) if isinstance(c, dict) and c.get("id")}
    scope = _showcase_scope(db, feed)
    now_m = time.monotonic()
    with _SHOWCASE_LOCK:
        cached_curves = {
            sid: pts
            for sid, (exp, pts) in _SHOWCASE_CURVES.get(scope, {}).items()
            if exp > now_m and pts
        }
    sleeve_curves: dict[tuple, dict[str, float]] = {}
    out: list[dict] = []

    def _unavail_entry(preset: dict, sat_params: dict | None, reason: str) -> dict:
        core_id = preset["core_strategy_id"]
        sat_id = preset["satellite_strategy_id"]
        return {
            "preset_id": preset["id"],
            "name": preset["name"],
            "tagline": preset["tagline"],
            "core_strategy_id": core_id,
            "core_strategy_name": STRATEGY_BY_ID[core_id]["name"],
            "satellite_strategy_id": sat_id,
            "satellite_strategy_name": STRATEGY_BY_ID[sat_id]["name"],
            "core_weight_pct": round(float(preset["core_weight"]) * 100.0, 1),
            "satellite_weight_pct": round(float(preset["satellite_weight"]) * 100.0, 1),
            "default_pool": preset["default_pool"],
            "satellite_params_override": dict(sat_params) if sat_params else None,
            "reference_capital": round(ref_cap, 2),
            "core_cash": core_cash,
            "satellite_cash": sat_cash,
            "available": False,
            "reason": reason or "组合回测暂不可用",
            "period_start": None,
            "period_end": None,
            "trading_days": None,
            "total_return_pct": None,
            "annual_return_pct": None,
            "max_drawdown_pct": None,
            "sharpe_ratio": None,
            "calmar_ratio": None,
        }

    for preset in CORE_SATELLITE_PRESETS:
        core_id = preset["core_strategy_id"]
        sat_id = preset["satellite_strategy_id"]
        sat_pool = preset["default_pool"]
        sat_params: dict | None = None
        thresh = preset.get("small_capital_threshold")
        if thresh is not None and ref_cap < float(thresh) and preset.get("small_capital_satellite_params"):
            sat_params = dict(preset["small_capital_satellite_params"])

        core_card = strat_by_id.get(core_id)
        sat_card = strat_by_id.get(sat_id)
        if core_card is not None and not core_card.get("available"):
            out.append(_unavail_entry(preset, sat_params, str(core_card.get("unavailable_reason") or "底仓策略历史行情暂不可用")))
            continue
        if sat_card is not None and not sat_card.get("available"):
            out.append(_unavail_entry(preset, sat_params, str(sat_card.get("unavailable_reason") or "卫星策略历史行情暂不可用")))
            continue

        core_key = (core_id, "etf_core", (), core_cash)
        sat_key = (sat_id, sat_pool, tuple(sorted((sat_params or {}).items())), sat_cash)
        try:
            core_map = sleeve_curves.get(core_key)
            if core_map is None:
                if core_id in cached_curves:
                    core_map = {d: eq for d, eq in cached_curves[core_id]}
                else:
                    tmp_core: dict[str, tuple[tuple[str, float], ...]] = {}
                    core_bt = run_portfolio_backtest(
                        db, core_id, pool="etf_core", initial_cash=core_cash, feed=feed,
                        _full_curve=True, _daily_curves_out=tmp_core,
                    )
                    if core_id in tmp_core and tmp_core[core_id]:
                        core_map = {d: eq for d, eq in tmp_core[core_id]}
                    else:
                        core_map = {
                            str(pt["date"]): core_cash * (1.0 + float(pt["strategy_return_pct"]) / 100.0)
                            for pt in (core_bt.get("equity_curve") or [])
                            if pt.get("date") and _clean_finite(pt.get("strategy_return_pct")) is not None
                        }
                sleeve_curves[core_key] = core_map
            sat_map = sleeve_curves.get(sat_key)
            if sat_map is None:
                if sat_params is None and sat_id in cached_curves:
                    sat_map = {d: eq for d, eq in cached_curves[sat_id]}
                else:
                    tmp_sat: dict[str, tuple[tuple[str, float], ...]] = {}
                    sat_bt = run_portfolio_backtest(
                        db, sat_id, pool=sat_pool, params=sat_params, initial_cash=sat_cash, feed=feed,
                        _full_curve=True, _daily_curves_out=tmp_sat,
                    )
                    if sat_id in tmp_sat and tmp_sat[sat_id]:
                        sat_map = {d: eq for d, eq in tmp_sat[sat_id]}
                    else:
                        sat_map = {
                            str(pt["date"]): sat_cash * (1.0 + float(pt["strategy_return_pct"]) / 100.0)
                            for pt in (sat_bt.get("equity_curve") or [])
                            if pt.get("date") and _clean_finite(pt.get("strategy_return_pct")) is not None
                        }
                sleeve_curves[sat_key] = sat_map
        except (market_feed.MarketDataError, _ShortHistory, ValueError) as exc:
            out.append(_unavail_entry(preset, sat_params, str(exc)))
            continue

        common_dates = sorted(core_map.keys() & sat_map.keys())
        if len(common_dates) < 2:
            out.append(_unavail_entry(preset, sat_params, "双仓共同历史交易日不足"))
            continue
        d0 = common_dates[0]
        c0 = core_map[d0]
        s0 = sat_map[d0]
        if c0 <= 0.0 or s0 <= 0.0:
            out.append(_unavail_entry(preset, sat_params, "双仓起始净值异常"))
            continue

        blended_eq = [core_cash * (core_map[d] / c0) + sat_cash * (sat_map[d] / s0) for d in common_dates]
        base_eq = core_cash + sat_cash
        peak = base_eq
        max_dd = 0.0
        daily_rets: list[float] = []
        prev_eq = blended_eq[0]
        for idx_e, eq_v in enumerate(blended_eq):
            if eq_v > peak:
                peak = eq_v
            if peak > 0.0:
                dd = (peak - eq_v) / peak
                if dd > max_dd:
                    max_dd = dd
            if idx_e > 0 and prev_eq > 0.0:
                daily_rets.append(eq_v / prev_eq - 1.0)
            prev_eq = eq_v

        total_ret = blended_eq[-1] / base_eq - 1.0
        years = max(len(daily_rets), 1) / 242.0
        annual_ret = ((1.0 + total_ret) ** (1.0 / years) - 1.0) if total_ret > -0.99 else -0.99
        if len(daily_rets) >= 5:
            mean_r = sum(daily_rets) / len(daily_rets)
            std_r = math.sqrt(sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1))
            rf_daily = 0.02 / 242.0
            sharpe = ((mean_r - rf_daily) / std_r * math.sqrt(242.0)) if std_r > 1e-9 else 0.0
        else:
            sharpe = 0.0
        calmar = (annual_ret / max_dd) if max_dd > 1e-4 else 0.0

        out.append(
            {
                "preset_id": preset["id"],
                "name": preset["name"],
                "tagline": preset["tagline"],
                "core_strategy_id": core_id,
                "core_strategy_name": STRATEGY_BY_ID[core_id]["name"],
                "satellite_strategy_id": sat_id,
                "satellite_strategy_name": STRATEGY_BY_ID[sat_id]["name"],
                "core_weight_pct": round(float(preset["core_weight"]) * 100.0, 1),
                "satellite_weight_pct": round(float(preset["satellite_weight"]) * 100.0, 1),
                "default_pool": sat_pool,
                "satellite_params_override": dict(sat_params) if sat_params else None,
                "reference_capital": round(ref_cap, 2),
                "core_cash": core_cash,
                "satellite_cash": sat_cash,
                "available": True,
                "reason": None,
                "period_start": common_dates[0],
                "period_end": common_dates[-1],
                "trading_days": len(common_dates),
                "total_return_pct": round(total_ret * 100.0, 2),
                "annual_return_pct": round(annual_ret * 100.0, 2),
                "max_drawdown_pct": round(max_dd * 100.0, 2),
                "sharpe_ratio": round(sharpe, 2),
                "calmar_ratio": round(calmar, 2),
            }
        )
    return out


def _showcase_cache_store_locked(
    scope: str,
    cards: dict[str, dict],
    ttl: float = 1800.0,
    *,
    summaries=None,
    curves: dict[str, tuple[tuple[str, float], ...]] | None = None,
) -> None:
    if not cards:
        return
    now_m = time.monotonic()
    for sc in list(_SHOWCASE_CACHE):
        bucket = _SHOWCASE_CACHE[sc]
        for sid in [k for k, (exp, _, _) in bucket.items() if now_m >= exp]:
            bucket.pop(sid, None)
            if sc in _SHOWCASE_CURVES:
                _SHOWCASE_CURVES[sc].pop(sid, None)
        if not bucket:
            _SHOWCASE_CACHE.pop(sc, None)
            _SHOWCASE_CURVES.pop(sc, None)
    while len(_SHOWCASE_CACHE) >= _SHOWCASE_CACHE_MAX and scope not in _SHOWCASE_CACHE:
        oldest_sc = min(
            _SHOWCASE_CACHE.items(),
            key=lambda item: max((exp for exp, _, _ in item[1].values()), default=0.0),
        )[0]
        _SHOWCASE_CACHE.pop(oldest_sc, None)
        _SHOWCASE_CURVES.pop(oldest_sc, None)
    bucket = _SHOWCASE_CACHE.setdefault(scope, {})
    curve_bucket = _SHOWCASE_CURVES.setdefault(scope, {})
    exp = now_m + ttl
    for sid, card in cards.items():
        bucket[sid] = (exp, _clone_showcase_card(card), summaries.get(sid) if summaries else None)
        if curves and sid in curves:
            curve_bucket[sid] = (exp, curves[sid])


def _showcase_scope(db, feed: market_feed.MarketFeed) -> str:
    ftok = _feed_cache_token(feed)
    probed = _probe_research_store(db)
    if probed is not None:
        return f"res:{probed[1]}:{ftok}"
    if db_backend.is_postgres_conn(db):
        return f"pg_live:{db.dsn}:{ftok}"
    return f"mem_live:{ftok}"


class _ShortHistory(ValueError):
    """可单独展示在策略卡上的数据不足。"""


def _strategy_showcase_metrics(db, *, feed: market_feed.MarketFeed) -> list[dict]:
    """相同面板的并发总览共用一次计算，只缓存成功卡，手动重试仅补缺失项。"""
    scope = _showcase_scope(db, feed)
    stamp = _now_iso(feed)
    with _SHOWCASE_LOCK:
        summaries = [summary for expiry, _, summary in _SHOWCASE_CACHE.get(scope, {}).values()
                     if expiry > time.monotonic() and summary and stamp >= summary[0] + " 15:00:00"]
    if summaries:
        token = _feed_cache_token(feed)
        with _PANEL_LOCK:
            panels = [p for k, (_, p) in _PANEL_CACHE.items()
                      if k.startswith((f"etf_panel:{token}:", f"live_pool:{token}:"))
                      and p.dates and stamp >= p.dates[-1] + " 15:00:00"]
        codes = dict.fromkeys(c for _, closes in summaries for c in closes)
        codes.update(dict.fromkeys(c for p in panels for c in p.series))
        try:
            quotes = feed.batch_quotes(list(codes))
        except market_feed.MarketDataError:
            # 不能用上次的核验结论发布推荐，让各来源重新独立取证。
            with _SHOWCASE_LOCK:
                _SHOWCASE_CACHE.pop(scope, None)
                _SHOWCASE_CURVES.pop(scope, None)
        else:
            if not panels or not _evict_stale_closes(feed, panels[0], quotes, LIVE_STOCK_CHART_LIMIT):
                stale = _changed_summary_codes(summaries, quotes, stamp)
                if stale:
                    _invalidate_live_closes(feed, stale, LIVE_STOCK_CHART_LIMIT)
    with _SHOWCASE_LOCK:
        key = (scope, _CACHE_EPOCH)
        now = time.monotonic()
        ready = {sid: card for sid, (expiry, card, _) in _SHOWCASE_CACHE.get(scope, {}).items() if expiry > now}
        if len(ready) == len(STRATEGY_SPECS):
            return [_clone_showcase_card(ready[spec["id"]]) for spec in STRATEGY_SPECS]
        flight = _SHOWCASE_INFLIGHT.get(key)
        leader = flight is None
        if leader:
            flight = _PanelFlight()
            _SHOWCASE_INFLIGHT[key] = flight

    if not leader:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        return [_clone_showcase_card(card) for card in flight.value]

    cards = []
    computed = {}
    failures = {}
    computed_summaries = {}
    computed_curves: dict[str, tuple[tuple[str, float], ...]] = {}
    try:
        for spec in STRATEGY_SPECS:
            sid = spec["id"]
            source = spec["asset_class"], spec["default_pool"]
            if sid in ready:
                card = ready[sid]
            elif source in failures:
                card = _showcase_card_unavailable(spec, failures[source])
            else:
                try:
                    result = run_portfolio_backtest(
                        db,
                        sid,
                        pool=spec["default_pool"],
                        feed=feed,
                        _close_summaries=computed_summaries,
                        _daily_curves_out=computed_curves,
                    )
                except market_feed.MarketDataError as exc:
                    failures[source] = str(exc) or "上游历史行情暂不可用"
                    card = _showcase_card_unavailable(spec, failures[source])
                except _ShortHistory as exc:
                    card = _showcase_card_unavailable(spec, str(exc))
                else:
                    card = computed[sid] = _showcase_card_ready(spec, result)
            cards.append(card)
        with _SHOWCASE_LOCK:
            if key[1] == _CACHE_EPOCH:
                _showcase_cache_store_locked(
                    scope, computed, summaries=computed_summaries, curves=computed_curves
                )
            flight.value = cards
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _SHOWCASE_LOCK:
            _SHOWCASE_INFLIGHT.pop(key, None)
            flight.event.set()
    return [_clone_showcase_card(card) for card in cards]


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


def _with_pit_financials(panel: _MarketPanel, res_p: _MarketPanel | None, *, t: int | None = None) -> _MarketPanel:
    if res_p is None:
        return panel
    if t is None:
        t = len(panel.dates) - 1
    latest_date = panel.dates[t]
    idx_r = bisect_right(res_p.dates, latest_date) - 1
    if idx_r < 0:
        return panel

    overlay = {}
    for code, s in panel.series.items():
        rs = res_p.series.get(code)
        if rs is None or s.is_etf:
            continue
        updates = {}
        research = rs.reports[idx_r] if rs.reports is not None else None
        if latest_date > res_p.dates[-1] and res_p.raw_financials:
            # 行情落后于公告库时，接续最后一根日线之后、截至决策日已披露的更正。
            for pub, stat, facts in res_p.raw_financials.get(code, ()):
                if pub > latest_date:
                    break
                if pub > res_p.dates[-1]:
                    research = _research_report(pub, stat, facts).merge(research)
        live = s.reports[t] if s.reports is not None else None
        if research and _report_valid(research.stat, research.pub, latest_date):
            merged = live.merge(research) if live else research
            if merged != live:
                updates.update(_report_fields(merged, s.pe[t], s.pb[t]))
        ind = _series_industry_at(rs, idx_r)
        eff = rs.ind_eff_date[idx_r] if rs.ind_eff_date is not None else None
        current = s.ind_eff_date[t] if s.ind_eff_date is not None else None
        if ind and _valid_stamp(eff) and eff <= latest_date and (not current or current < eff):
            updates.update(industry=ind, ind_eff_date=eff)
        if updates:
            overlay[code] = _updated_series(s, t, updates)
    return _with_series_overrides(panel, overlay)


def _updated_series(s: _Series, t: int, updates: dict) -> _Series:
    clone = _clone_series_with_universe(s, s.in_universe)
    for key, value in updates.items():
        source = getattr(s, key)
        copied = list(source) if source is not None else [None] * len(s.close)
        copied[t] = value
        setattr(clone, key, copied)
    return clone


def _price_delta(left: float, right: float) -> float:
    # 按十进制行情原值作差，避免 10.002 - 10 被判为超过 0.002。
    return float(Decimal(str(left)) - Decimal(str(right)))


def _close_disagrees(panel: _MarketPanel, code: str, day: str, price: float) -> bool:
    series = panel.series.get(code)
    if series is None or not panel.dates or panel.dates[-1] != day or series.close[-1] is None:
        return False
    tolerance = 0.0005 if market_feed.is_etf_code(code) else 0.005
    return abs(_price_delta(series.close[-1], price)) > tolerance


def _quote_bounds(code, q, day, panel=None):
    """先用独立昨收定位价格区间，避免用待核验的成交价反推极值。"""
    s = panel.series.get(code) if panel else None
    idx = panel.date_idx.get(day, len(panel.dates)) if panel else 0
    same_day = s is not None and idx < len(s.close)
    anchors = (q.get("prev_close"), s.prev_close[idx] if same_day else None,
               s.close[idx - 1] if s is not None and idx else None)
    prev = next((p for raw in anchors if (p := _clean_finite(raw)) is not None and 0 < p <= 1e6), None)
    is_st = bool(q.get("is_st", same_day and s.is_st[idx]))
    dn, up = market_feed.calc_price_limits(code, prev, is_st=is_st, day=day)
    if not dn or not up:
        dn = _clean_finite(q.get("limit_down"))
        up = _clean_finite(q.get("limit_up"))
    if dn and up and 0 < dn <= up:
        return dn - 1e-6, up + 1e-6
    if prev is None and same_day:
        prev = _clean_finite(s.close[idx])
    return (prev * 0.5, prev * 1.5) if prev and prev > 0 else (0, 1e6)


def _bounded_price(raw, bounds):
    value = _clean_finite(raw)
    if value is not None and 0 < value <= 1e6 and bounds[0] <= value <= bounds[1]:
        return value
    return None


def _valid_quote_price(code, q, day, panel=None):
    price = q.get("price")
    if (q.get("out_of_order") or q.get("corrupt_quote") or q.get("price_backfilled") or q.get("stale_quote")
            or type(price) not in (int, float) or not 0 < price <= 1e6
            or round(price, workbench_v2._price_decimals(code)) != price):
        return None
    bounds = _quote_bounds(code, q, day, panel)
    low = _bounded_price(q.get("low"), bounds)
    high = _bounded_price(q.get("high"), bounds)
    # 旧 fixture 会只替换正式收盘价，留下旧高低点和涨停价；所有真实行情源一律执行完整边界与高低价自检。
    if q.get("source") != "fixture" and (
        not bounds[0] <= price <= bounds[1]
        or (low is not None and price < low)
        or (high is not None and price > high)
    ):
        return None
    return float(price)


def _prior_bar(feed, panel, code, day):
    """只取报价日之前的日线，不能让当日行情自证昨收。返回收盘价及是否已前复权。"""
    s = panel.series.get(code) if panel is not None else None
    if s is not None:
        k = bisect_left(panel.dates, day) - 1
        if k < 0:
            return None
        price = _clean_finite(s.close[k])
        adjusted = bool(s.open_evidence and s.open_evidence[k] == "adjusted_chart")
    else:
        get_chart = getattr(feed, "stock_chart", None)
        if get_chart is None:
            return None
        try:
            chart = get_chart(code, period="day", limit=5)
        except (market_feed.MarketDataError, ValueError, OSError, KeyError):
            return None
        bars = chart.get("bars") if isinstance(chart, dict) else None
        if not isinstance(bars, list):
            return None
        prior = max((b for b in bars if isinstance(b, dict) and _valid_stamp(b.get("date")) and b["date"] < day),
                    key=lambda b: b["date"], default=None)
        if prior is None:
            return None
        price = _clean_finite(prior.get("close"))
        adjusted = prior.get("price_basis") == "qfq" or prior.get("adjusted") is True or chart.get("adjusted") is True
    return (price, adjusted) if price and 0 < price <= 1e6 else None


def _prior_close(code, prior, act):
    if prior is None:
        return None
    price, adjusted = prior
    if act and not adjusted:
        return workbench_v2._ex_right_price(
            price, act["bonus_share_per_10"], act["cash_div_per_10"], workbench_v2._price_decimals(code),
        )
    return price


def _matches_prev_close(code, prev, anchor):
    return (anchor is not None and prev is not None and 0 < prev <= 1e6
            and abs(_price_delta(prev, anchor)) <= (0.002 if market_feed.is_etf_code(code) else 0.02))


def _historical_prev(panel, code, day):
    """只从原日线及已核实的同日权益取得昨收。前复权历史已经在当日尺度。"""
    s = panel.series.get(code) if panel else None
    if s is None:
        return None
    prior = _prior_bar(None, panel, code, day)
    if prior is not None:
        return _prior_close(code, prior, panel.close_actions.get((code, day)))
    t = panel.date_idx.get(day)
    if t is not None:
        prev = _clean_finite(s.prev_close[t])
        if prev and 0 < prev <= 1e6:
            return prev
    return None


def _verified_close_quote(
    code: str, q: object, panel: _MarketPanel, day: str, stamp_now: str
) -> float | None:
    """盘中时间戳须有同日收盘 K 印证，实时源盘前取得的报价不能自证收盘。"""
    if not isinstance(q, dict) or q.get("trade_date") != day or not _valid_stamp(day):
        return None
    volume = _clean_finite(q.get("volume_lots"))
    if q.get("volume_unknown") or ("volume_lots" in q and (volume is None or volume < 0)):
        return None
    price = _valid_quote_price(code, q, day, panel)
    if price is None:
        return None
    if q.get("source") != "fixture":
        prev = _clean_finite(q.get("prev_close"))
        anchor = _historical_prev(panel, code, day)
        if anchor is None:
            return None
        if prev is None:
            is_index = code in {SIMULATION_INDEX, "sh.000001", "sz.399001", "sz.399006", "sh.000688", "sh.000905"} or (
                code == panel.bench_code and not market_feed.is_etf_code(code)
            )
            if not (is_index and 0.8 * anchor <= price <= 1.2 * anchor):
                return None
        elif not _matches_prev_close(code, prev, anchor):
            return None
    quoted = q.get("quote_at")
    fetched = q.get("fetched_at", stamp_now)
    for stamp in (quoted, fetched, stamp_now):
        if not isinstance(stamp, str) or len(stamp) != 19:
            return None
        try:
            if datetime.fromisoformat(stamp).isoformat(" ") != stamp:
                return None
        except ValueError:
            return None
    if quoted[:10] != day or not day + " 09:30:00" <= quoted <= fetched <= stamp_now:
        return None
    if (panel.data_source not in ("research_sqlite", "research_pg") and q.get("source") != "fixture"
            and fetched < day + " 15:00:00"):
        return None
    s = panel.series.get(code) if panel.dates and panel.dates[-1] == day else None
    if q.get("tradable") is False and s is not None and s.tradable[-1]:
        return None
    if quoted < day + " 15:00:00":
        if s is None or s.close[-1] is None or _close_disagrees(panel, code, day, price):
            return None
    return price


def _close_day(panel, quotes, stamp):
    days = [panel.dates[-1]]
    for code, q in quotes.items():
        if code not in panel.series or not isinstance(q, dict):
            continue
        day = q.get("trade_date")
        if _valid_stamp(day) and day + " 15:00:00" <= stamp:
            days.append(day)
    return max(days)


def _close_updates(panel, code, q, day, stamp):
    """驱逐和写时复制共用同一套差异判定。返回空字典表示无可采信的变动。"""
    s = panel.series.get(code)
    if s is None:
        return {}
    price = _verified_close_quote(code, q, panel, day, stamp)
    if price is None or q["quote_at"] < day + " 15:00:00":
        return {}
    t = len(panel.dates) - 1 + int(day > panel.dates[-1])
    append = t == len(panel.dates)
    bounds = _quote_bounds(code, q, day, panel)
    hi = _bounded_price(q.get("high"), bounds)
    lo = _bounded_price(q.get("low"), bounds)
    volume = _clean_finite(q.get("volume_lots"))
    meta = s.snapshot or {}
    snap = meta if meta.get("trade_date", meta.get("_fetched_day")) == day else {}
    pe = _clean_finite(q.get("pe_dynamic"))
    pb = _clean_finite(q.get("pb"))
    if pe is None:
        pe = _clean_finite(snap.get("pe_dynamic"))
    if pb is None:
        pb = _clean_finite(snap.get("pb"))
    if not append:
        if pe is None:
            pe = s.pe[t]
        if pb is None:
            pb = s.pb[t]
    facts = _chart_facts(day, {}, (meta, dict(q, _fetched_day=stamp[:10])), pe, pb)
    if not append:
        if pe is not None:
            facts["pe"] = pe
        if pb is not None:
            facts["pb"] = pb
        existing = s.reports[t] if s.reports else None
        if existing:
            facts.update(_report_fields(existing.merge(facts.get("reports")), pe, pb))
        if s.ind_eff_date and (s.ind_eff_date[t] or "") > (facts["ind_eff_date"] or ""):
            facts.update(industry=s.industry[t], ind_eff_date=s.ind_eff_date[t])
    if append or s.close[t] is None or (not s.tradable[t] and q.get("tradable") is True):
        op = _bounded_price(q.get("open"), bounds)
        prev = _clean_finite(q.get("prev_close"))
        if (q.get("tradable") is not True or volume is None or volume <= 0
                or hi is None or lo is None or op is None or not lo <= op <= hi or not lo <= price <= hi
                or round(op, workbench_v2._price_decimals(code)) != op or not prev or not 0 < prev <= 1e6):
            return {} if append or s.close[t] is None else {"close": None, "adj_close": None}
        state = q.get("open_tradable", True)
        return dict(facts, open=op, adj_open=op, close=price, adj_close=price,
                    high=hi, adj_high=hi, low=lo, adj_low=lo, prev_close=prev, volume=volume,
                    turnover=_clean_finite(q.get("turnover_rate")), pe=pe, pb=pb,
                    is_st=bool(q.get("is_st", snap.get("is_st", False))), tradable=True,
                    open_tradable=state if type(state) is bool else None, open_evidence="raw")

    # 单侧极值异常只舍弃该侧，原 K 的极值也必须经过同样的尺度校验。
    op = _bounded_price(s.open[t], bounds)
    if hi is None or hi < price or (op is not None and hi < op):
        hi = _bounded_price(s.high[t], bounds)
    if lo is None or lo > price or (op is not None and lo > op):
        lo = _bounded_price(s.low[t], bounds)
    high = max(v for v in (price, op, hi) if v is not None)
    low = min(v for v in (price, op, lo) if v is not None)
    updates = {key: value for key, value in facts.items()
               if value != (getattr(s, key)[t] if getattr(s, key) is not None else None)}
    if _close_disagrees(panel, code, day, price):
        updates.update(close=price, adj_close=price)
    if s.high[t] != high:
        updates.update(high=high, adj_high=high)
    if s.low[t] != low:
        updates.update(low=low, adj_low=low)
    if volume is not None and volume > 0 and volume != s.volume[t]:
        updates["volume"] = volume
    return updates


def _changed_summary_codes(summaries, quotes, stamp):
    stale = set()
    for day, closes in summaries:
        for code, (close, traded, suspended) in closes.items():
            q = quotes.get(code)
            if not traded or suspended:
                confirmed = _confirmed_suspension(None, code, q, day, stamp, cached_close=close)
                if confirmed != suspended or (isinstance(q, dict) and (q.get("volume_unknown") or q.get("stale_quote"))):
                    stale.add(code)
                    continue
            if not isinstance(q, dict):
                continue
            if (q.get("trade_date") == day and traded
                    and (q.get("volume_unknown") or q.get("stale_quote") or q.get("volume_lots") == 0)):
                stale.add(code)
                continue
            quoted = q.get("quote_at")
            q_day = q.get("trade_date")
            if (not _valid_stamp(q_day) or q_day < day or not isinstance(quoted, str)
                    or not q_day + " 15:00:00" <= quoted <= stamp):
                continue
            price = _valid_quote_price(code, q, q_day)
            if price is not None and (q_day > day or price != close):
                stale.add(code)
    return stale


def _evict_stale_closes(feed, panel: _MarketPanel, quotes: dict[str, dict], limit: int) -> bool:
    stamp_now = _now_iso(feed)
    if panel.data_source in ("research_sqlite", "research_pg") or not panel.dates:
        return False
    day = _close_day(panel, quotes, stamp_now)
    if stamp_now < day + " 15:00:00":
        return False
    uid = _feed_cache_token(feed).split(":", 1)[0]
    panel_prefixes = (f"etf_panel:{uid}:", f"live_pool:{uid}:")
    with _PANEL_LOCK:
        windows = [cached for key, (_, cached) in _PANEL_CACHE.items()
                   if key.startswith(panel_prefixes) and cached is not panel]
    windows.append(panel)
    stale = set()
    cache = getattr(feed, "_cache", None)
    for code, q in quotes.items():
        if not isinstance(q, dict):
            continue
        fetched = q.get("fetched_at")
        if isinstance(fetched, str) and fetched < day + " 15:00:00":
            if cache is not None and hasattr(cache, "delete"):
                cache.delete(f"q:{code}")
            stale.add(code)
        elif any(win.dates and win.dates[-1] <= day and _close_updates(win, code, q, day, stamp_now)
                 for win in windows):
            stale.add(code)
    if not stale:
        return False
    _invalidate_live_closes(feed, stale, limit, panel)
    return True


def _invalidate_live_closes(feed, stale, limit, panel=None):
    global _CACHE_EPOCH
    uid = _feed_cache_token(feed).split(":", 1)[0]
    panel_prefixes = (f"etf_panel:{uid}:", f"live_pool:{uid}:")
    cache = getattr(feed, "_cache", None)
    if cache is not None:
        prefixes = tuple(f"{kind}:{code}:day:" for code in stale for kind in ("chart", "kline"))
        if isinstance(cache, market_feed._TTLCache):
            cache.delete_prefixes(prefixes)
        else:
            store = getattr(cache, "_store", {})
            keys = tuple(store)
            expired = {key for key in keys if isinstance(key, str) and key.startswith(prefixes)}
            for code in stale:
                for size in {limit, 5, 160, 250, 640, LIVE_STOCK_CHART_LIMIT}:
                    expired.add(f"chart:{code}:day:{size}")
                    expired.add(f"kline:{code}:day:{size}:qfq")
            for key in expired:
                if hasattr(cache, "delete"):
                    cache.delete(key)
                else:
                    store.pop(key, None)
    # 自动舱、回测、策略卡可能来自不同窗口。按行情源一起失效，并阻止刷新前的任务写回旧结果。
    stale_seqs = {panel.panel_seq} if panel is not None else set()
    with _PANEL_LOCK, _SHOWCASE_LOCK:
        _CACHE_EPOCH += 1
        for key, (_, cached) in list(_PANEL_CACHE.items()):
            if cached is panel or key.startswith(panel_prefixes):
                stale_seqs.add(cached.panel_seq)
                del _PANEL_CACHE[key]
        for scope in list(_SHOWCASE_CACHE):
            # scope 前段可能含 DSN，末尾固定为 UID、自然日、交易阶段和行情日期。
            parts = scope.rsplit(":", 4)
            if len(parts) == 5 and parts[1] == uid:
                del _SHOWCASE_CACHE[scope]
                _SHOWCASE_CURVES.pop(scope, None)
    with _BACKTEST_LOCK:
        for key in list(_BACKTEST_CACHE):
            if key[0] in stale_seqs:
                del _BACKTEST_CACHE[key]
                _BACKTEST_DAILY_CURVES.pop(key, None)


def _confirmed_suspension(panel, code, q, day, stamp, *, cached_close=None):
    if (not isinstance(q, dict) or q.get("tradable") is not False or q.get("raw_tradable")
            or q.get("volume_unknown") or _clean_finite(q.get("volume_lots")) != 0):
        return False
    if panel is None:
        # 面板已淘汰时，摘要只用于判断旧证明能否继续沿用，不能批准新停牌。
        quoted = q.get("quote_at")
        fetched = q.get("fetched_at", stamp)
        return (cached_close is not None and q.get("trade_date") == day and isinstance(quoted, str)
                and isinstance(fetched, str) and day + " 15:00:00" <= quoted <= fetched <= stamp
                and _valid_quote_price(code, q, day) == cached_close)
    price = _verified_close_quote(code, q, panel, day, stamp)
    return (price is not None and q["quote_at"] >= day + " 15:00:00"
            and not _close_disagrees(panel, code, day, price))


def _decision_bar_error(panel, strategy_id, day, *, quotes=None, stamp=None, end_t=None):
    """逐日核实基准和固定池价格，实时面板另核实决策截止日的停牌证据。"""
    required = {panel.bench_code}
    if strategy_id == "etf_rotation":
        required.update(CORE_ETF_NAMES)
    t = panel.date_idx.get(day)
    for code in sorted(required):
        s = panel.series.get(code)
        if (t is None or s is None or not (close := _clean_finite(s.close[t])) or not 0 < close <= 1e6
                or not (adj := _clean_finite(s.adj_close[t])) or adj <= 0):
            return f"{code} 缺少完整同日日K，暂不结算"
        if t != (len(panel.dates) - 1 if end_t is None else end_t) or panel.data_source in ("research_sqlite", "research_pg"):
            continue
        if s.tradable[t] and (_clean_finite(s.volume[t]) or 0) > 0:
            continue
        if quotes is not None:
            confirmed = _confirmed_suspension(panel, code, quotes.get(code), day, stamp)
        else:
            confirmed = t == len(panel.dates) - 1 and code in panel.confirmed_suspensions
        if not confirmed:
            return f"{code} 缺少同日收盘估值，零量或停牌状态未核实，暂不结算"
    return None


def _reconcile_post_close_quotes(
    score_panel: _MarketPanel, quotes: dict[str, dict], stamp_now: str
) -> _MarketPanel:
    """全截面缺末日时只允许整列恢复，已有交易日则逐标的写时复制。"""
    if score_panel.data_source in ("research_sqlite", "research_pg") or not score_panel.dates:
        return score_panel
    day = _close_day(score_panel, quotes, stamp_now)
    if stamp_now < day + " 15:00:00":
        return score_panel
    append = day > score_panel.dates[-1]
    if append and score_panel.bench_code not in score_panel.series:
        return score_panel
    overlay = {}
    for code, s in score_panel.series.items():
        updates = _close_updates(score_panel, code, quotes.get(code), day, stamp_now)
        if append:
            if not updates:
                return score_panel
            updates["in_universe"] = s.in_universe[-1]
            # 同步扩展所有日序列，派生前缀与基准指标随后整体重建。
            clone = replace(s)
            for f in fields(s):
                source = getattr(s, f.name)
                if f.init and isinstance(source, list):
                    setattr(clone, f.name, [*source, updates.get(f.name)])
        elif updates:
            clone = _updated_series(s, len(score_panel.dates) - 1, updates)
        else:
            continue
        _build_series_prefixes(clone)
        overlay[code] = clone
    if append:
        score_panel = replace(score_panel, dates=[*score_panel.dates, day],
                              date_idx=score_panel.date_idx | {day: len(score_panel.dates)})
    aligned = _with_series_overrides(score_panel, overlay)
    suspended = frozenset(
        c for c in {aligned.bench_code, *CORE_ETF_NAMES}
        if c in aligned.series and not aligned.series[c].tradable[-1]
        and _confirmed_suspension(aligned, c, quotes.get(c), day, stamp_now)
    )
    if suspended or suspended != aligned.confirmed_suspensions:
        return replace(aligned, confirmed_suspensions=suspended, panel_seq=next(_PANEL_SEQ_GEN))
    return aligned


def _aligned_backtest_panel(feed, panel, *, db, strategy_id, pool, actions):
    stamp = _now_iso(feed)
    if not panel.dates or stamp < panel.dates[-1] + " 15:00:00":
        return panel
    quotes = feed.batch_quotes(list(panel.series))
    limit = 640 if panel.data_source == "live_etf" else LIVE_STOCK_CHART_LIMIT
    panel = _with_close_actions(panel, actions, _close_day(panel, quotes, stamp))
    if _evict_stale_closes(feed, panel, quotes, limit):
        # 先明确重询，避免重载 ETF 面板时用于补名称的可选询价吞掉本次失败。
        codes = list(panel.series)
        quotes = feed.batch_quotes(codes)
        panel = _resolve_panel(db, strategy_id, pool, feed=feed)
        if panel.data_source in ("research_sqlite", "research_pg"):
            return panel
        if panel.series.keys() != set(codes):
            quotes = feed.batch_quotes(list(panel.series))
        stamp = _now_iso(feed)
        panel = _with_close_actions(panel, actions, _close_day(panel, quotes, stamp))
    return _reconcile_post_close_quotes(panel, quotes, stamp)


def _with_series_overrides(score_panel: _MarketPanel, overlay: dict[str, _Series]) -> _MarketPanel:
    if not overlay:
        return score_panel
    new_series = score_panel.series | overlay
    if score_panel.bench_code in overlay:
        rsrs_mod, ma20, ma60 = _compute_benchmark_regime(
            new_series.get(score_panel.bench_code), len(score_panel.dates)
        )
    else:
        rsrs_mod, ma20, ma60 = score_panel.rsrs_mod, score_panel.bench_ma20, score_panel.bench_ma60
    return replace(
        score_panel,
        series=new_series,
        rsrs_mod=rsrs_mod,
        bench_ma20=ma20,
        bench_ma60=ma60,
        panel_seq=next(_PANEL_SEQ_GEN),
    )


def _live_signals_for_bot(
    db,
    strategy_id: str,
    pool: str,
    params: dict,
    held_codes: list[str],
    *,
    prev_regime: str,
    feed: market_feed.MarketFeed,
    verified_actions: dict[str, list[dict]] | None = None,
    bot_id: int | None = None,
    history_since: str | None = None,
) -> tuple[str, str, str, list[dict], dict[str, dict], float | None, _MarketPanel]:
    """结合实时行情与多日历史面板，计算指定自动策略舱在最新交易日的目标信号与现价映射。"""
    spec = STRATEGY_BY_ID[strategy_id]
    etf = spec["asset_class"] == "etf" or pool == "etf_core"
    limit = 250 if etf else LIVE_STOCK_CHART_LIMIT
    quote_limit = max(12, int(params["max_positions"]) * 2)
    needs_pit = params.get("financial_filter") or params.get("industry_cap_pct", 100) < 99.99
    pit_panel = _load_research_panel(db) if not etf and needs_pit else None
    for attempt in range(2):
        if etf:
            panel = _load_etf_panel(feed, limit=limit)
            if history_since and panel.dates and history_since < panel.dates[0] and limit < 640:
                limit = 640
                panel = _load_etf_panel(feed, limit=limit)
        else:
            stitched = _load_stitched_research_live_stock_panel(
                db, feed, pool, extra_codes=held_codes, limit=limit
            )
            if stitched is not None:
                panel = stitched
                if pit_panel is None:
                    pit_panel = _load_research_panel(db, pool)
            else:
                panel = _load_live_stock_panel(feed, pool, extra_codes=held_codes, max_stocks=36, limit=limit)
        # 盘后先核验全截面再评分，避免丢掉新补回的交易日和晚到行情。
        if etf or _now_iso(feed) >= panel.dates[-1] + " 15:00:00":
            need_quotes = list(dict.fromkeys([panel.bench_code, *held_codes, *panel.series, *(verified_actions or {})]))
        else:
            preview = _with_pit_financials(panel, pit_panel)
            _, _, picks = _score_universe_at(
                preview, len(preview.dates) - 1, strategy_id, params, prev_regime=prev_regime,
            )
            need_quotes = list(dict.fromkeys([panel.bench_code, *held_codes, *(it["code"] for it in picks[:quote_limit])]))
        quotes = feed.batch_quotes(need_quotes)
        if not _evict_stale_closes(feed, panel, quotes, limit) or attempt:
            break
    stamp_now = _now_iso(feed)
    actions = verified_actions or {}
    close_day = _close_day(panel, quotes, stamp_now)
    if bot_id is not None:
        actions = _bot_close_actions(db, bot_id, panel, actions, close_day)
    panel = _with_close_actions(panel, actions, close_day)
    score_panel = _reconcile_post_close_quotes(panel, quotes, stamp_now)
    if etf and actions:
        score_panel = _with_verified_etf_history(score_panel, actions)
    score_panel = _with_pit_financials(score_panel, pit_panel)
    t = len(score_panel.dates) - 1
    latest_date = score_panel.dates[t]
    error = _decision_bar_error(score_panel, strategy_id, latest_date)
    if error:
        # 保持原择时状态，正式结算在事务内复核并明确报错。
        regime, regime_note, ranked = prev_regime, error, []
    else:
        regime, regime_note, ranked = _score_universe_at(score_panel, t, strategy_id, params, prev_regime=prev_regime)
    missing_q = [it["code"] for it in ranked[:quote_limit] if it["code"] not in quotes]
    if missing_q:
        quotes = dict(quotes)
        quotes.update(feed.batch_quotes(missing_q))
    bench_q = quotes.get(score_panel.bench_code)
    bench_close = _verified_close_quote(score_panel.bench_code, bench_q, score_panel, latest_date, stamp_now)
    if bench_close is None and score_panel.dates and score_panel.dates[-1] == latest_date:
        bench = score_panel.series.get(score_panel.bench_code)
        close = _clean_finite(bench.close[-1]) if bench is not None else None
        if close is not None and 0 < close <= 1e7:
            bench_close = close
    return latest_date, regime, regime_note, ranked, quotes, bench_close, score_panel


def _bot_quote_price(code: str, quotes: dict[str, dict], fallback: float) -> tuple[float, bool, str, bool]:
    """返回 (现价, 是否可交易, 名称, 是否触及涨/跌停不可成交占位)。"""
    q = quotes.get(code)
    if q is not None and q.get("price") is not None and float(q["price"]) > 0.0:
        px = float(q["price"])
        trad = bool(q.get("tradable", True))
        name = str(q.get("name") or CORE_ETF_NAMES.get(code, code))
        return px, trad, name, bool(q.get("is_st", False))
    return fallback, False, CORE_ETF_NAMES.get(code, code), False


def _etf_adjusted_price(price, since, rows):
    for row in rows:
        if row["ex_date"] > since:
            price = workbench_v2._ex_right_price(price, row["bonus_per_10"], row["cash_per_10"], 3)
    return price


def _proportional_factor(panel, s, since, rows):
    # 从最近的除权日倒推各次除权前收，不能把今天的复权尺度当作当年的原始前收。
    factor = 1.0
    for row in reversed(rows):
        if row["ex_date"] <= since:
            break
        k = bisect_left(panel.dates, row["ex_date"]) - 1
        if k < 0 or not s.close[k] or s.close[k] <= 0:
            return None
        ref = s.close[k] / factor
        prior = ref * (1 + row["bonus_per_10"] / 10) + row["cash_per_10"] / 10
        factor *= ref / prior
    return factor


def _verify_etf_buy_price(db, bot_id, panel, s, day, applied_rows, *, opened="") -> bool:
    buys = db.execute(
        """SELECT trade_date, exec_price FROM v2_quant_orders
           WHERE bot_id=? AND code=? AND side='buy' AND status='filled' AND trade_date>=? AND trade_date<?
           ORDER BY trade_date, id""",
        (bot_id, s.code, opened, day),
    ).fetchall()
    checked = False
    for buy in (buys[:1] + buys[-1:] if len(buys) > 1 else buys):
        b_day = str(buy["trade_date"])
        idx = panel.date_idx.get(b_day)
        if idx is None or not s.open[idx] or s.open[idx] <= 0:
            continue
        raw = float(buy["exec_price"])
        if s.open_evidence and s.open_evidence[idx] == "raw":
            expected = [raw]
        else:
            expected = [_etf_adjusted_price(raw, b_day, applied_rows)]
            factor = _proportional_factor(panel, s, b_day, applied_rows)
            if factor is not None:
                expected.append(raw * factor)
        if min(abs(_price_delta(px, s.open[idx])) for px in expected) > 0.002:
            raise market_feed.MarketDataError(
                f"{s.code} 买入成交价与历史日线存在未核实的折算断层（{b_day}），暂不结算"
            )
        checked = True
    return checked


def _verify_previous_etf_nav(db, bot_id, positions, panel, quotes, day, t_prev, ledger, *, independent=frozenset()):
    nav = db.execute(
        """SELECT day, market_value, position_count FROM v2_quant_nav
           WHERE bot_id=? AND day<? AND regime_note<>'目标日开盘模拟' ORDER BY day DESC LIMIT 1""",
        (bot_id, day),
    ).fetchone()
    if nav is None or not nav["position_count"]:
        return set()
    nav_day = nav["day"]
    nav_idx = panel.date_idx.get(nav_day)
    use_quote_prev = nav_idx is None and (t_prev < 0 or nav_day > panel.dates[t_prev])
    if nav_idx is None and not use_quote_prev:
        return set()
    # 按最近正式净值日反推库存，撤回此后每笔成交和每笔已经交付的份额变化。
    qty = {code: int(p["quantity"]) for code, p in positions.items()}
    for row in db.execute(
        """SELECT code, side, quantity FROM v2_quant_orders
           WHERE bot_id=? AND trade_date>? AND trade_date<=? AND status='filled'""",
        (bot_id, nav_day, day),
    ):
        code = row["code"]
        qty[code] = qty.get(code, 0) + (-1 if row["side"] == "buy" else 1) * row["quantity"]
    for code, rows in ledger.items():
        for row in rows:
            delta = row["post_qty"] - row["pre_qty"]
            delivered = row["ex_date"]
            if delta > 0:
                delivered = (row["bonus_posted_at"] or row["share_listing_date"] or delivered)[:10]
            if delivered > nav_day:
                qty[code] = qty.get(code, 0) - delta
    for code, locked in workbench_v2.quant_bot_unlisted_shares(db, bot_id, nav_day).items():
        qty[code] = qty.get(code, 0) + locked
    qty = {code: n for code, n in qty.items() if n}
    if len(qty) != nav["position_count"] or any(n <= 0 for n in qty.values()):
        return set()
    # 总市值至多补证一只标的，否则两个未知的折算差额可能恰好相互抵销。
    # 但若已知总市值与复算结果已经矛盾，仍须立即报出市值断层。
    unresolved = qty.keys() - independent
    rounding = 0.0
    mv = proportional_mv = 0.0
    for code, n in qty.items():
        s = panel.series.get(code)
        price = s.close[nav_idx] if s is not None and nav_idx is not None else None
        if use_quote_prev or (not price and nav_idx == t_prev):
            q = quotes.get(code) or {}
            if q.get("trade_date", day) != day or q.get("stale_quote") or q.get("out_of_order"):
                return set()
            price = _clean_finite(q.get("prev_close"))
            adjusted = True
        else:
            adjusted = s is None or not s.open_evidence or s.open_evidence[nav_idx] != "raw"
        if not price or price <= 0:
            return set()
        restored = proportional = price
        if adjusted:
            rows = ledger.get(code, ())
            for row in reversed(rows):
                if row["ex_date"] > nav_day:
                    restored = restored * (1 + row["bonus_per_10"] / 10) + row["cash_per_10"] / 10
                    rounding += n * 0.0005 * (1 + row["bonus_per_10"] / 10)
            factor = _proportional_factor(panel, s, nav_day, rows) if s else None
            proportional = price / factor if factor else restored
        mv += n * restored
        proportional_mv += n * proportional
    tolerance = max(0.05, min(qty.values()) * 0.002, rounding)
    if min(abs(_price_delta(nav["market_value"], round(v, 2))) for v in (mv, proportional_mv)) > tolerance:
        raise market_feed.MarketDataError(f"{'、'.join(qty)} 历史持仓市值与日线存在未核实的折算断层，暂不结算")
    if len(unresolved) > 1:
        return set()
    return unresolved


def _bonus_cycle_start(db, bot_id, code, lot, rows):
    """旧批次从登记库存倒推至最近一次归零，不能借用更早已清仓周期的高点。"""
    if lot["bonus_opened_date"]:
        return lot["bonus_opened_date"]
    event_day = lot["ex_date"]
    cutoff = lot["record_date"] or event_day
    trades = db.execute(
        """SELECT trade_date, side, quantity FROM v2_quant_orders
           WHERE bot_id=? AND code=? AND status='filled' AND trade_date<=? AND trade_date<?
           ORDER BY trade_date DESC, id DESC""",
        (bot_id, code, cutoff, event_day),
    )
    changes = []
    for row in rows:
        if row["ex_date"] >= event_day:
            break
        delta = row["post_qty"] - row["pre_qty"]
        posted = (row["bonus_posted_at"] or row["ex_date"])[:10] if delta > 0 else row["ex_date"]
        if delta and posted <= cutoff and posted < event_day:
            changes.append((posted, delta))
    changes.sort()
    qty = lot["pre_qty"]
    for trade in trades:
        while changes and changes[-1][0] > trade["trade_date"]:
            qty -= changes.pop()[1]
        qty -= trade["quantity"] if trade["side"] == "buy" else -trade["quantity"]
        if qty == 0:
            return trade["trade_date"]
        if qty < 0:
            break
    raise market_feed.MarketDataError(f"{code} 缺少送转原仓建仓依据，暂不结算")


def _verify_raw_etf_history(panel, s, opened, end, rows, *, fixture):
    if not s.open_evidence:
        return
    last_valid = None
    for k in range(bisect_left(panel.dates, opened), end):
        day, close = panel.dates[k], s.close[k]
        raw = s.open_evidence[k] == "raw"
        if last_valid is not None and (raw or (not fixture and s.open_evidence[last_valid] != "raw")):
            prior = s.close[last_valid]
            since = panel.dates[last_valid]
            prior_is_raw = s.open_evidence[last_valid] == "raw"
            ref = prior
            if prior_is_raw:
                for row in rows:
                    if since < row["ex_date"] <= day:
                        # 与 _quant_ex_right_terms 的最高价折算使用同一公式及报价精度。
                        ref = workbench_v2._ex_right_price(ref, row["bonus_per_10"], row["cash_per_10"], 3)
            prev = s.prev_close[k]
            dn, up = market_feed.calc_price_limits(s.code, ref, day=day)
            # raw 图表缺独立昨收时，构造面板会沿用上一根收盘。仍须检查实际价格跨度。
            inferred = prior_is_raw and prev == prior and ref != prior
            synthetic = fixture and prev and close and ref == prior and 0.5 * ref <= close <= 1.5 * ref
            prices = (s.open[k],) if synthetic else (s.open[k], close)
            if ((raw and prev and not inferred and abs(_price_delta(ref, prev)) > 0.002)
                    or (dn and up and any(px and not dn - 1e-6 <= px <= up + 1e-6 for px in prices))):
                raise market_feed.MarketDataError(
                    f"{s.code} 检测到未核实的除权除息/折算价格断层（{day}），暂不结算"
                )
        if close and close > 0:
            last_valid = k


def _verify_etf_high(panel, s, pos, start, end, rows, q, day, at_open):
    if not panel.dates or start < panel.dates[0]:
        return
    highs = []
    for i in range(bisect_left(panel.dates, start), end):
        prices = [px for px in (s.open[i], s.high[i], s.close[i]) if px and px > 0]
        if not prices:
            continue
        price, since = max(prices), panel.dates[i]
        if s.open_evidence and s.open_evidence[i] == "raw":
            highs.append(_etf_adjusted_price(price, since, rows))
        else:
            highs.append(price)
            factor = _proportional_factor(panel, s, since, rows)
            if factor:
                # 比例前复权先还原原价，再按账本逐次扣息、折股。
                highs.append(_etf_adjusted_price(price / factor, since, rows))
    if not at_open and pos.get("last_buy_date") == day:
        highs.extend(v for key in ("open", "price") if (v := _clean_finite(q.get(key))) is not None)
    if highs and _price_delta(pos["highest_price"], max(highs)) > 0.002:
        raise market_feed.MarketDataError(f"{s.code} 持仓高点与历史日线存在未核实的折算断层，暂不结算")


def _verify_held_etf_basis_continuity(
    db, bot, positions, panel, quotes, day, *, verified_codes: set[str] | frozenset[str] = frozenset(),
    at_open: bool = False,
) -> None:
    """空事件列表不解释价格跳变。开盘核验的历史窗口不包含当日盘后数据。"""
    bot_id = bot["id"]
    held = {c: p for c, p in positions.items() if market_feed.is_etf_code(c)
            and (p["opened_date"] < day or p.get("entry_reason") == "送转份额上市")}
    unlisted = workbench_v2.quant_bot_unlisted_shares(db, bot_id, day)
    if not held and not any(market_feed.is_etf_code(c) for c in unlisted):
        return
    ledger = {}
    for row in db.execute(
        """SELECT code, ex_date, bonus_per_10, cash_per_10, pre_qty, post_qty, share_listing_date,
                  record_date, bonus_opened_date, bonus_posted_at, bonus_entitled_qty, bonus_highest_price
           FROM v2_corp_actions_applied WHERE scope_key=? AND ex_date<=? ORDER BY ex_date""",
        (f"bot:{bot_id}", day),
    ):
        ledger.setdefault(row["code"], []).append(row)
    for code in unlisted:
        if code in held or not market_feed.is_etf_code(code):
            continue
        lots = [row for row in ledger.get(code, ()) if (row["bonus_entitled_qty"] or 0) > 0
                and (not row["bonus_posted_at"] or row["bonus_posted_at"][:10] > day)]
        if not lots or any(row["bonus_highest_price"] is None for row in lots):
            raise market_feed.MarketDataError(f"{code} 缺少待上市批次依据")
        held[code] = dict(opened_date=lots[0]["bonus_opened_date"] or _bonus_cycle_start(db, bot_id, code, lots[0], ledger.get(code, ())),
                          highest_price=max(row["bonus_highest_price"] for row in lots))
    t_prev = bisect_left(panel.dates, day) - 1
    end = t_prev + 1 if at_open else bisect_right(panel.dates, day)
    last_nav_row = db.execute(
        "SELECT MAX(day) AS d FROM v2_quant_nav WHERE bot_id=? AND day<? AND regime_note<>'目标日开盘模拟'",
        (bot_id, day),
    ).fetchone()
    prev_known_days = [
        d for d in (
            bot.get("last_run_date"),
            last_nav_row["d"] if last_nav_row is not None else None,
            *(p.get("opened_date") for p in held.values()),
            *(p.get("last_buy_date") for p in held.values()),
        )
        if isinstance(d, str) and d < day
    ]
    missing_prev_bar = bool(prev_known_days and (t_prev < 0 or panel.dates[t_prev] < max(prev_known_days)))
    need_anchor = set()
    missing_both = set()
    independent = set()
    for code, pos in held.items():
        rows = ledger.get(code, ())
        opened = pos["opened_date"]
        if pos.get("entry_reason") == "送转份额上市":
            lot = next((row for row in reversed(rows) if (row["bonus_entitled_qty"] or 0) > 0
                        and (row["share_listing_date"] == opened or (row["bonus_posted_at"] or "")[:10] == opened)), None)
            if lot is None:
                raise market_feed.MarketDataError(f"{code} 缺少送转原仓依据，暂不结算")
            opened = _bonus_cycle_start(db, bot_id, code, lot, rows)
        s = panel.series.get(code)
        q = quotes.get(code) or {}
        if q.get("stale_quote") or q.get("out_of_order") or q.get("corrupt_quote") or q.get("trade_date", day) != day:
            q = {}
        q_prev = _clean_finite(q.get("prev_close"))
        if q_prev is not None and not 0 < q_prev <= 1e6:
            q_prev = None
        op = _clean_finite(q.get("open"))
        if (at_open and any(row["ex_date"] == day for row in rows) and not q_prev
                and not _valid_open_price(code, q.get("open"), None, q.get("limit_down"), q.get("limit_up"), day)):
            raise market_feed.MarketDataError(f"{code} 当日权益缺少同日昨收或开盘依据，暂不成交")
        previous = None if missing_prev_bar else (s.close[t_prev] if s is not None and t_prev >= 0 else None)
        if previous and s.open_evidence and s.open_evidence[t_prev] == "raw":
            previous = _etf_adjusted_price(previous, panel.dates[t_prev], rows)
        if previous and q_prev and abs(_price_delta(previous, q_prev)) > 0.002:
            raise market_feed.MarketDataError(f"{code} 昨收报价与历史日线存在未核实的折算断层（{day}），暂不结算")

        checked_buy = False
        if s is not None:
            _verify_raw_etf_history(panel, s, opened, end, rows, fixture=q.get("source") == "fixture")
            checked_buy = _verify_etf_buy_price(db, bot_id, panel, s, day, rows, opened=opened)
            # 复买后交付的旧批次会把原仓高点并回新仓。
            high_start = min([opened] + [
                row["bonus_opened_date"] or _bonus_cycle_start(db, bot_id, code, row, rows) for row in rows
                if (row["bonus_entitled_qty"] or 0) > 0 and row["bonus_posted_at"]
                and pos["opened_date"] <= row["bonus_posted_at"][:10] <= day
            ])
            _verify_etf_high(panel, s, pos, high_start, end, rows, q, day, at_open)
        if (q.get("source") == "fixture" and not checked_buy and missing_prev_bar and q_prev and last_nav_row is not None
                and isinstance(last_nav_row["d"], str) and last_nav_row["d"] < day):
            nav_day_d = last_nav_row["d"]
            nav_buy = db.execute(
                """SELECT exec_price FROM v2_quant_orders
                   WHERE bot_id=? AND code=? AND side='buy' AND status='filled' AND trade_date=?
                   ORDER BY id DESC LIMIT 1""",
                (bot_id, code, nav_day_d),
            ).fetchone()
            if nav_buy is not None and nav_buy["exec_price"]:
                buy_ref = _etf_adjusted_price(float(nav_buy["exec_price"]), nav_day_d, rows)
                dn_b, up_b = market_feed.calc_price_limits(code, buy_ref, day=nav_day_d)
                if dn_b and up_b and dn_b - 1e-6 <= q_prev <= up_b + 1e-6:
                    checked_buy = True

        if not previous or not q_prev:
            # 缺一侧昨收时，不能仅凭较早的买价放行当日翻倍。缺日按实际跨过的交易日放宽跨度。
            prior_idx = t_prev
            while s is not None and prior_idx >= 0 and not s.close[prior_idx]:
                prior_idx -= 1
            if s is not None and prior_idx >= 0:
                ref = s.close[prior_idx]
                if s.open_evidence and s.open_evidence[prior_idx] == "raw":
                    ref = _etf_adjusted_price(ref, panel.dates[prior_idx], rows)
                ratio = _price_limit_pct(code, False, day)
                gap = (t_prev - prior_idx) + (1 if missing_prev_bar else 0)
                close = None if at_open else _clean_finite(q.get("price"))
                for value, count in ((q_prev, gap), (op, gap + 1), (close, gap + 1)):
                    if value and not ref * (1 - ratio) ** count - 0.002 <= value <= ref * (1 + ratio) ** count + 0.002:
                        raise market_feed.MarketDataError(f"{code} 缺少连续昨收且存在未核实的折算断层，暂不结算")
        if not previous and not q_prev:
            missing_both.add(code)
        # 建仓早于完整图表窗口的长期持仓：昨日已有正式净值、双侧昨收一致且窗口内连续历史已核验，
        # 可由昨日正式净值与连续日K锚定；异常截短图表或窗口内缺买价依据仍严格拦截。
        long_held_anchored = (
            bool(panel.dates)
            and opened < panel.dates[0]
            and len(panel.dates) >= 250
            and not missing_prev_bar
            and t_prev >= 0
            and bool(previous)
            and bool(q_prev)
            and last_nav_row is not None
            and last_nav_row["d"] == panel.dates[t_prev]
        )
        # 买价只能证明成交，不能给缺少前日 K 的多只 ETF 分别补证昨收。
        if ((not previous and (q.get("source") != "fixture" or not checked_buy or not q_prev))
                or (not checked_buy and (not q_prev or (opened < panel.dates[0] and not long_held_anchored)))):
            need_anchor.add(code)
        else:
            independent.add(code)

    confirmed = _verify_previous_etf_nav(
        db, bot_id, positions, panel, quotes, day, t_prev, ledger, independent=independent,
    )
    # 早于上一交易日的组合净值不能替代个券刚缺失的昨收。
    if missing_both or need_anchor - confirmed:
        code = min(missing_both or need_anchor - confirmed)
        raise market_feed.MarketDataError(f"{code} 缺少历史成交或市值依据，无法排除未核实的折算断层")


def _record_close(db, bot, positions, cycle, stamp: str, *, verified_codes=frozenset()) -> float:
    """只用同日收盘证据计算净值和回撤。开盘成交与预算均不写入曲线。"""
    day, _, regime_note, _, quotes, _, panel = cycle
    bot_id = bot["id"]
    error = _decision_bar_error(panel, bot["strategy_id"], day, quotes=quotes, stamp=stamp)
    if error or not panel.dates or panel.dates[-1] != day:
        raise market_feed.MarketDataError(error or f"{day} 缺少完整同日日K，暂不结算")
    bench_close = panel.series[panel.bench_code].close[-1]
    quantities = {c: p["quantity"] for c, p in positions.items()}
    unlisted = workbench_v2.quant_bot_unlisted_shares(db, bot_id, day)
    for code, locked in unlisted.items():
        quantities[code] = quantities.get(code, 0) + locked
    price_by_code = {}
    values = []
    for code, quantity in quantities.items():
        q = quotes.get(code)
        price = _verified_close_quote(code, q, panel, day, stamp)
        if price is None:
            raise market_feed.MarketDataError(f'{code} 缺少同日收盘估值，暂不结算')
        s = panel.series.get(code)
        if (not panel.dates or panel.dates[-1] != day or s is None or s.close[-1] is None
                or (q.get("tradable") is True and not s.tradable[-1])):
            raise market_feed.MarketDataError(f'{code} 缺少完整同日日K，暂不结算')
        if _close_disagrees(panel, code, day, price):
            raise market_feed.MarketDataError(f'{code} 收盘报价与同日日K收盘价不一致，暂不结算')
        price_by_code[code] = price
        values.append(quantity * price)
    _verify_held_etf_basis_continuity(db, bot, positions, panel, quotes, day, verified_codes=verified_codes)
    if unlisted:
        workbench_v2.update_quant_bot_unlisted_highs_locked(
            db, bot_id, day, {c: price_by_code[c] for c in unlisted},
        )
    initial_cash = bot['initial_cash']
    cash_r = round(bot['cash'], 2)
    mv_r = round(sum(values), 2)
    rec_div_r = workbench_v2.quant_bot_receivable_dividend(db, bot_id, day)
    eq_r = round(cash_r + mv_r + rec_div_r, 2)
    if not all(math.isfinite(v) and 0 <= v < 1e15 for v in (mv_r, eq_r)):
        raise market_feed.MarketDataError("持仓市值或权益超出有效范围，暂不结算")
    first_nav = db.execute(
        "SELECT benchmark_close FROM v2_quant_nav WHERE bot_id = ? AND benchmark_close IS NOT NULL ORDER BY day ASC LIMIT 1",
        (bot_id,),
    ).fetchone()
    bench_base = float(first_nav["benchmark_close"]) if first_nav is not None else bench_close
    bench_ret = ((bench_close / bench_base - 1.0) * 100.0) if (bench_close and bench_base and bench_base > 0.0) else 0.0
    ret_pct = (eq_r / initial_cash - 1.0) * 100.0 if initial_cash > 0.0 else 0.0
    # 升级当天若有旧开盘临时点，峰值和回撤也曾受它影响，只按此前正式收盘重新起算。
    peak, drawdown = bot['peak_equity'], bot['max_drawdown_pct']
    provisional = db.execute("""SELECT 1 FROM v2_quant_nav WHERE bot_id=? AND day=?
                                AND regime_note='目标日开盘模拟'""", (bot_id, day)).fetchone()
    if provisional:
        peak, drawdown = initial_cash, 0
        for prior in db.execute("""SELECT equity FROM v2_quant_nav WHERE bot_id=? AND day<?
                                   AND regime_note<>'目标日开盘模拟' ORDER BY day""", (bot_id, day)):
            peak = max(peak, prior['equity'])
            drawdown = max(drawdown, round((peak - prior['equity']) / peak * 100, 2))
    inserted = db.execute(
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
        WHERE v2_quant_nav.regime_note = '目标日开盘模拟'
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
            len(quantities),
            regime_note[:160],
        ),
    )
    if inserted.rowcount != 1:
        raise RuntimeError('已有收盘净值，拒绝覆盖策略历史')
    peak = max(peak, eq_r)
    drawdown = max(drawdown, round((peak - eq_r) / peak * 100, 2))
    db.execute('UPDATE v2_quant_bots SET peak_equity=?, max_drawdown_pct=? WHERE id=?',
               (peak, drawdown, bot_id))
    return eq_r


def create_bot(
    db,
    payload: dict,
    *,
    feed: market_feed.MarketFeed | None = None,
    predecessor_id: int | None = None,
    _initial_last_rebalance_date: str | None = None,
) -> dict:
    """创建独立策略舱，收盘信号不产生当日成交。"""
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    if not isinstance(payload, dict):
        raise ValueError("创建参数须为 JSON 对象")
    strategy_id = str(payload.get("strategy_id", "")).strip()
    if strategy_id not in STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略：{strategy_id}")
    spec = STRATEGY_BY_ID[strategy_id]
    if spec.get("shelf_tier") == "research_control" and payload.get("allow_research_control") is not True:
        raise ValueError(f"「{spec['name']}」在历史实证中属于高磨损负期望研究对照策略，仅供历史回测对比，已拦截创建自动模拟舱")

    existing_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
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

    is_etf_bot = spec["asset_class"] == "etf" or eff_pool == "etf_core"
    etf_actions = _bot_actions(list(CORE_ETF_NAMES), feed, _now_iso(feed)[:10]) if is_etf_bot else None
    signal_input = _live_signals_for_bot(
        db, strategy_id, eff_pool, clean_params, [],
        prev_regime='risk_on', feed=feed, verified_actions=etf_actions,
    )
    stamp = _now_iso(feed)
    latest_date = signal_input[0]
    if latest_date > stamp[:10]:
        raise ValueError('策略数据日期晚于当前日期')
    params_json = json.dumps(clean_params, ensure_ascii=False)
    with db_backend.transaction(db):
        if db_backend.is_postgres_conn(db):
            db.execute("SELECT id FROM v2_account WHERE id = 1 FOR UPDATE").fetchone()
        active_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        if active_cnt >= MAX_BOTS_PER_USER:
            raise ValueError(f"每个账户最多同时维护 {MAX_BOTS_PER_USER} 个自动策略舱，请先删除不需要的策略")
        if not raw_name:
            bot_name = f"{spec['name']} · #{active_cnt + 1}"
        returning = ' RETURNING id' if db_backend.is_postgres_conn(db) else ''
        cur = db.execute("""INSERT INTO v2_quant_bots(
            name, strategy_id, status, pool, initial_cash, cash, params_json, started_date,
            last_rebalance_date, last_synced_at, peak_equity, created_at, execution_version, predecessor_id)
            VALUES(?,?,'active',?,?,?,?,?,?,?,?,?,'open-v2',?)""" + returning,
            (bot_name, strategy_id, eff_pool, initial_cash, initial_cash, params_json, stamp[:10],
             _initial_last_rebalance_date, stamp, initial_cash, stamp, predecessor_id))
        bot_id = int(cur.fetchone()[0] if returning else cur.lastrowid)
        bot = dict(db.execute('SELECT * FROM v2_quant_bots WHERE id=?', (bot_id,)).fetchone())
        _settle_close(db, bot, {}, signal_input, stamp)
    return get_bot_detail(db, bot_id, feed=feed)


def launch_staggered_bots(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """原子创建 3 个错峰调仓股票子舱（仅限 >=50 万元、调仓周期 >=9 日的定期调仓股票策略），任一子舱失败全量回滚。"""
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    if not isinstance(payload, dict):
        raise ValueError("错峰分批启动参数须为 JSON 对象")
    strategy_id = str(payload.get("strategy_id") or "").strip()
    if strategy_id not in STRATEGY_BY_ID:
        raise ValueError(f"未知的量化策略：{strategy_id}")
    spec = STRATEGY_BY_ID[strategy_id]
    if spec["asset_class"] != "stock":
        raise ValueError("错峰 3 子舱仅支持股票定期调仓策略，不支持 ETF 策略")
    if spec.get("shelf_tier") == "research_control" or strategy_id in ("turtle_breakout", "short_reversal"):
        raise ValueError("错峰 3 子舱仅支持正期望定期调仓主力策略，不支持研究对照或逐日信号策略")

    clean_params = normalize_strategy_params(strategy_id, payload.get("params"))
    rebal_days = int(clean_params["rebalance_days"])
    if rebal_days < 9:
        raise ValueError("错峰 3 子舱要求调仓周期至少 9 个交易日，避免子舱间距过密")

    eff_pool = str(payload.get("pool") or spec["default_pool"]).strip()
    if eff_pool not in ("hs300", "zz500", "csi800"):
        raise ValueError(f"错峰 3 子舱仅支持 hs300 / zz500 / csi800 标的池：{eff_pool}")

    raw_cash = payload.get("initial_cash")
    if isinstance(raw_cash, bool) or not isinstance(raw_cash, (int, float)) or not math.isfinite(float(raw_cash)):
        raise ValueError("错峰 3 子舱总本金须为有效数字")
    total_cash = round(float(raw_cash), 2)
    if total_cash < 500_000.0:
        raise ValueError("错峰 3 子舱启动需总本金不少于 50 万元，避免拆舱后高价龙头不足 1 手")
    if total_cash > 100_000_000.0:
        raise ValueError("错峰 3 子舱总本金须在 50 万元至 1 亿元之间")

    existing_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
    if existing_cnt + 3 > MAX_BOTS_PER_USER:
        raise ValueError(
            f"错峰 3 子舱需同时创建 3 个自动策略舱，当前已有 {existing_cnt}/{MAX_BOTS_PER_USER} 个，请先删除不需要的策略"
        )

    dates = _live_signals_for_bot(
        db, strategy_id, eff_pool, clean_params, [], prev_regime='risk_on', feed=feed
    )[6].dates
    if not dates:
        raise ValueError("缺少可用交易日历，暂无法创建错峰子舱")

    step = max(3, rebal_days // 3)
    anchor_1 = None
    anchor_2 = dates[max(0, len(dates) - 1 - (rebal_days - step))]
    anchor_3 = dates[max(0, len(dates) - 1 - max(1, rebal_days - 2 * step))]

    c1 = round(total_cash / 3.0, 2)
    c2 = round(total_cash / 3.0, 2)
    c3 = round(total_cash - c1 - c2, 2)

    raw_prefix = str(payload.get("name") or "").strip()
    prefix = raw_prefix[:26] if raw_prefix else spec["name"][:26]
    sleeve_specs = (
        (f"{prefix}·错峰①", c1, anchor_1),
        (f"{prefix}·错峰②", c2, anchor_2),
        (f"{prefix}·错峰③", c3, anchor_3),
    )

    with db_backend.transaction(db):
        if db_backend.is_postgres_conn(db):
            db.execute("SELECT id FROM v2_account WHERE id = 1 FOR UPDATE").fetchone()
        active_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        if active_cnt + 3 > MAX_BOTS_PER_USER:
            raise ValueError(
                f"错峰 3 子舱需同时创建 3 个自动策略舱，当前已有 {active_cnt}/{MAX_BOTS_PER_USER} 个，请先删除不需要的策略"
            )
        bots = [
            create_bot(
                db,
                {
                    "strategy_id": strategy_id,
                    "pool": eff_pool,
                    "initial_cash": sleeve_cash,
                    "params": clean_params,
                    "name": sleeve_name,
                },
                feed=feed,
                _initial_last_rebalance_date=anchor,
            )
            for sleeve_name, sleeve_cash, anchor in sleeve_specs
        ]

    return {
        "strategy_id": strategy_id,
        "name": spec["name"],
        "pool": eff_pool,
        "total_cash": total_cash,
        "step_days": step,
        "sleeves": 3,
        "bots": bots,
    }


def launch_core_satellite_bots(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """原子创建核心卫星 50/50 双仓独立 open-v2 策略舱；任一腿失败全量回滚，绝不遗留半套策略舱。"""
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    if not isinstance(payload, dict):
        raise ValueError("组合启动参数须为 JSON 对象")
    preset_id = str(payload.get("preset_id") or "").strip()
    if preset_id not in CORE_SATELLITE_BY_ID:
        raise ValueError(f"未知的核心卫星组合：{preset_id}")
    preset = CORE_SATELLITE_BY_ID[preset_id]

    raw_cash = payload.get("initial_cash")
    if isinstance(raw_cash, bool) or not isinstance(raw_cash, (int, float)) or not math.isfinite(float(raw_cash)):
        raise ValueError("组合总资金须为有效数字")
    total_cash = round(float(raw_cash), 2)
    if not (100_000.0 <= total_cash <= 100_000_000.0):
        raise ValueError("核心卫星组合总资金须在 10 万元至 1 亿元之间")

    pool = str(payload.get("pool") or preset["default_pool"]).strip()
    if pool not in ("hs300", "zz500", "csi800"):
        raise ValueError(f"核心卫星组合仅支持 hs300 / zz500 / csi800 标的池：{pool}")

    existing_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
    if existing_cnt + 2 > MAX_BOTS_PER_USER:
        raise ValueError(
            f"核心卫星组合需同时创建 2 个自动策略舱，当前已有 {existing_cnt}/{MAX_BOTS_PER_USER} 个，请先删除不需要的策略"
        )

    core_cash = round(total_cash / 2.0, 2)
    sat_cash = round(total_cash - core_cash, 2)
    core_id = preset["core_strategy_id"]
    sat_id = preset["satellite_strategy_id"]

    sat_params: dict | None = None
    thresh = preset.get("small_capital_threshold")
    if thresh is not None and total_cash < float(thresh) and preset.get("small_capital_satellite_params"):
        sat_params = dict(preset["small_capital_satellite_params"])
    if isinstance(payload.get("satellite_params"), dict):
        sat_params = {**(sat_params or {}), **payload["satellite_params"]}

    raw_prefix = str(payload.get("name") or "").strip()
    prefix = raw_prefix[:20] if raw_prefix else preset["short_name"]
    core_payload = {
        "strategy_id": core_id,
        "pool": "etf_core",
        "initial_cash": core_cash,
        "name": f"{prefix}·底仓ETF",
    }
    sat_payload = {
        "strategy_id": sat_id,
        "pool": pool,
        "initial_cash": sat_cash,
        "name": f"{prefix}·卫星股票",
    }
    if sat_params is not None:
        sat_payload["params"] = sat_params

    with db_backend.transaction(db):
        if db_backend.is_postgres_conn(db):
            db.execute("SELECT id FROM v2_account WHERE id = 1 FOR UPDATE").fetchone()
        active_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
        if active_cnt + 2 > MAX_BOTS_PER_USER:
            raise ValueError(
                f"核心卫星组合需同时创建 2 个自动策略舱，当前已有 {active_cnt}/{MAX_BOTS_PER_USER} 个，请先删除不需要的策略"
            )
        core_bot = create_bot(db, core_payload, feed=feed)
        sat_bot = create_bot(db, sat_payload, feed=feed)

    return {
        "preset_id": preset_id,
        "name": preset["name"],
        "total_cash": total_cash,
        "core_cash": core_cash,
        "satellite_cash": sat_cash,
        "bots": [core_bot, sat_bot],
    }


def _lock_bot(db, bot_id: int) -> dict:
    suffix = ' FOR UPDATE' if db_backend.is_postgres_conn(db) else ''
    row = db.execute('SELECT * FROM v2_quant_bots WHERE id=?' + suffix, (bot_id,)).fetchone()
    if row is None:
        raise KeyError(f'未找到自动策略舱 #{bot_id}')
    return dict(row)


def _unresolved_open(db, bot_id: int, day: str) -> bool:
    return db.execute("""SELECT 1 FROM v2_quant_signals WHERE bot_id=? AND status='pending'
                         AND (target_date<=? OR (target_date IS NULL AND signal_date<?)) LIMIT 1""",
                      (bot_id, day, day)).fetchone() is not None


def _settle_close(db, bot, positions, cycle, stamp: str, *, verified_codes=frozenset()) -> None:
    """在同一写事务归档收盘、冻结下一期并推进完成日期，含无候选日。"""
    day, regime, *_ = cycle
    if day > stamp[:10] or (day == stamp[:10] and stamp[11:] < '15:00:00'):
        return
    if bot['last_run_date'] is not None and day <= bot['last_run_date']:
        return
    if _unresolved_open(db, bot['id'], day):
        return
    if workbench_v2._is_exchange_trading_day(db, day) != (True, True):
        return
    target, confirmed = workbench_v2.resolve_trade_date_offset(db, day)
    if not confirmed:
        target = None
    if target is not None and stamp >= target + ' 09:30:00':
        return
    equity = _record_close(db, bot, positions, cycle, stamp, verified_codes=verified_codes)
    rebalanced, note = _freeze_next_signals(db, bot, positions, cycle, stamp, target, equity)
    db.execute('''UPDATE v2_quant_bots SET last_run_date=?, last_rebalance_date=?, last_synced_at=?,
                  regime_state=?, regime_note=?, force_rebalance_date=NULL WHERE id=?''',
               (day, day if rebalanced else bot['last_rebalance_date'], stamp, regime, note, bot['id']))


def _freeze_next_signals(db, bot, positions, cycle, stamp: str, target: str | None, equity: float) -> tuple[bool, str]:
    day, regime, note, ranked, quotes, _, panel = cycle
    params = json.loads(bot['params_json'])
    strategy_id = bot['strategy_id']
    max_pos = int(params['max_positions'])
    rebal_days = int(params['rebalance_days'])
    rank_buffer = (
        int(round(max_pos * 1.8))
        if strategy_id in ('low_vol_value', 'multifactor_core', 'adaptive_alpha')
        else max_pos
    )
    stop_ratio = params['stop_loss_pct'] / 100
    t_latest = len(panel.dates) - 1
    rebal_due = (bot['force_rebalance_date'] == day or bot['last_rebalance_date'] is None
                 or strategy_id in ('turtle_breakout', 'short_reversal')
                 or strategy_id in ('rsrs_timing', 'adaptive_alpha') and bot['regime_state'] == 'risk_off' and regime == 'risk_on'
                 or _trading_sessions_between(panel.dates, bot['last_rebalance_date'], day) >= rebal_days)
    rank_pos = {it['code']: i for i, it in enumerate(ranked, start=1)}
    sells = {}
    etf_protective_exit = False
    for code, pos in positions.items():
        px = quotes[code]['price']
        if px > pos['highest_price']:
            pos['highest_price'] = px
            db.execute('UPDATE v2_quant_positions SET highest_price=? WHERE bot_id=? AND code=?', (px, bot['id'], code))
        s_hist = panel.series.get(code)
        if regime == 'risk_off' and strategy_id != 'etf_rotation':
            sells[code] = note
        elif code != SAFE_HAVEN_ETF and px <= pos['avg_cost'] * (1 - stop_ratio):
            sells[code] = f"触及 {params['stop_loss_pct']:g}% 硬止损离场"
            if strategy_id == 'etf_rotation':
                etf_protective_exit = True
        elif strategy_id == 'short_reversal':
            sessions = _trading_sessions_between(panel.dates, pos['opened_date'], day)
            ma10 = _series_ma(s_hist, t_latest, 10) if s_hist is not None else None
            if px >= pos['avg_cost'] * 1.06:
                sells[code] = '超跌反弹止盈 (+6%)'
            elif sessions >= 2 and ma10 is not None and px >= ma10:
                sells[code] = '均值回归站上MA10止盈'
            elif sessions >= rebal_days:
                sells[code] = '持满短线轮换期退出'
        elif strategy_id == 'turtle_breakout':
            lows = [v for v in s_hist.adj_low[max(0, t_latest - 10):t_latest] if v is not None] if s_hist is not None else []
            atr = _series_atr(s_hist, t_latest, 14) if s_hist is not None else None
            if lows and px < min(lows):
                sells[code] = '跌破10日唐奇安低点'
            elif atr is not None and px < pos['highest_price'] - 2 * atr:
                sells[code] = '触及 2×ATR 移动止损'
            elif atr is None and px <= pos['highest_price'] * (1 - min(0.12, stop_ratio)):
                sells[code] = '高点回撤触及移动止损'
        else:
            atr = _series_atr(s_hist, t_latest, 14) if s_hist is not None else None
            if (atr is not None and s_hist.is_etf and s_hist.adj_close[t_latest]
                    and s_hist.close[t_latest] is not None):
                atr *= s_hist.close[t_latest] / s_hist.adj_close[t_latest]
            trail_why = (
                _adaptive_chandelier_exit_reason(
                    px,
                    pos['avg_cost'],
                    pos['highest_price'],
                    atr,
                )
                if strategy_id in ('adaptive_alpha', 'etf_rotation') and code != SAFE_HAVEN_ETF
                else None
            )
            if trail_why is not None:
                sells[code] = trail_why
                if strategy_id == 'etf_rotation':
                    etf_protective_exit = True

    if etf_protective_exit:
        rebal_due = True
        _, new_note, ranked = _score_universe_at(
            panel,
            t_latest,
            strategy_id,
            params,
            prev_regime=bot['regime_state'],
            excluded_codes=set(sells.keys()),
        )
        note = new_note
        db.execute('UPDATE v2_quant_nav SET regime_note=? WHERE bot_id=? AND day=?',
                   (note[:160], bot['id'], day))
        rank_pos = {it['code']: i for i, it in enumerate(ranked, start=1)}

    if rebal_due and strategy_id not in ('short_reversal', 'turtle_breakout'):
        for code in positions:
            if code in sells:
                continue
            if code not in rank_pos or (strategy_id != 'etf_rotation' and rank_pos[code] > rank_buffer):
                sells[code] = '定期调仓：不再属于保留区间'

    signals = [(c, positions[c]['name'], 'sell', 0, why, False) for c, why in sells.items()]
    etf = strategy_id == 'etf_rotation'
    dd_stop_pct = float(params.get('max_drawdown_stop_pct', 0.0) or 0.0)
    cur_peak = max(float(bot['peak_equity']), equity)
    cur_dd_pct = (
        ((cur_peak - equity) / cur_peak * 100.0)
        if (not etf and dd_stop_pct > 0.0 and cur_peak > 0.0 and equity < cur_peak)
        else 0.0
    )
    dd_braked = dd_stop_pct > 0.0 and cur_dd_pct >= dd_stop_pct
    if dd_braked and "半仓刹车" not in note:
        note = f"{note} · 组合回撤 {cur_dd_pct:.1f}% 半仓刹车"
        db.execute(
            'UPDATE v2_quant_nav SET regime_note=? WHERE bot_id=? AND day=?',
            (note[:160], bot['id'], day),
        )

    def _live_industry_of(c: str) -> str | None:
        panel_ind = _series_industry_at(panel.series.get(c), t_latest)
        quote = quotes.get(c)
        if not isinstance(quote, dict):
            return panel_ind
        row = dict(quote)
        row.setdefault("fetched_at", stamp)
        q_ind, eff = _industry_at(row, day, snapshot=True)
        series = panel.series.get(c)
        current = series.ind_eff_date[t_latest] if series and series.ind_eff_date else None
        return q_ind if eff and (not current or eff > current) else panel_ind

    industry_cap = 1.0 if etf else float(params.get('industry_cap_pct', 100.0)) / 100.0
    single_cap = float(params['single_cap_pct']) / 100.0
    kept_codes = [c for c in positions if c not in sells]
    slots = max(0, max_pos - len(kept_codes))

    if dd_braked and regime != 'risk_off' and (kept_codes or rebal_due):
        candidates = [it for it in ranked if it['code'] not in positions][:slots] if (rebal_due and slots > 0) else []
        base_scale = (
            _regime_exposure_scale(panel, t_latest, strategy_id, params)
            if strategy_id == 'adaptive_alpha'
            else 1.0
        )
        hint_map = {it['code']: float(it.get('weight_hint', 1.0)) for it in ranked}
        kept_targets, pick_targets = _compute_drawdown_basket_targets(
            panel=panel,
            t=t_latest,
            strategy_id=strategy_id,
            kept_codes=kept_codes,
            picks=candidates,
            ranked_hints=hint_map,
            max_pos=max_pos,
            single_cap=single_cap,
            industry_cap=industry_cap,
            exposure_scale=base_scale * 0.5,
            industry_of=_live_industry_of,
        )
        if equity > 0.0:
            eq_fen_live = round(equity * 100)
            for kc in kept_codes:
                if kc not in kept_targets:
                    continue
                ref_px = _verified_close_quote(kc, quotes.get(kc), panel, day, stamp) or quotes[kc]['price']
                cur_val_fen = round(positions[kc]['quantity'] * ref_px * 100)
                tgt_w, was_clipped = kept_targets[kc]
                trim_gap_fen = cur_val_fen - int(eq_fen_live * Decimal(str(tgt_w)))
                if trim_gap_fen * 100 <= eq_fen_live * 8:
                    continue
                if _round_buy_qty(kc, trim_gap_fen * 10, round(float(ref_px) * 1000)) <= 0:
                    continue
                trim_why = f"组合回撤达 {cur_dd_pct:.1f}% 半仓刹车减仓"
                if was_clipped:
                    trim_why += " · 行业限额控仓"
                signals.append((kc, positions[kc]['name'], 'sell', tgt_w, trim_why, was_clipped))
        if rebal_due:
            for item in candidates:
                weight, was_clipped = pick_targets.get(item['code'], (0.0, False))
                why = f"{item['reason']} · 组合回撤半仓刹车"
                if was_clipped:
                    why += " · 行业限额控仓"
                signals.append((item['code'], item['name'], 'buy', weight, why, was_clipped))
    elif rebal_due and (regime != 'risk_off' or etf):
        candidates = [it for it in ranked if it['code'] not in positions] if etf else [it for it in ranked if it['code'] not in positions][:slots]
        weights = ranked if etf else candidates
        total = sum(it['weight_hint'] for it in weights)
        exposure_scale = (
            _regime_exposure_scale(panel, t_latest, strategy_id, params)
            if strategy_id == 'adaptive_alpha'
            else 1.0
        )
        kept_ind_w: dict[str, float] = {}
        if industry_cap < 0.9999 and equity > 0.0:
            for kc, kpos in positions.items():
                if kc in sells:
                    continue
                ind_k = _live_industry_of(kc)
                if ind_k is not None:
                    q_px = quotes[kc]['price']
                    kept_ind_w[ind_k] = kept_ind_w.get(ind_k, 0.0) + (kpos['quantity'] * q_px) / equity

        pending_entries = []
        for item in weights:
            code = item['code']
            weight = (item['weight_hint'] / total) * (1.0 if etf else slots / max_pos) * exposure_scale
            side, why = 'buy', item['reason']
            if etf and code == SAFE_HAVEN_ETF and code in positions:
                direction = _safe_haven_rebal_dir(equity, weight, positions[code]['quantity'] * quotes[code]['price'])
                if direction == 0:
                    continue
                if direction < 0:
                    side, why = 'sell', '国债 ETF 避险减仓'
            elif etf and item not in candidates:
                continue
            if code != SAFE_HAVEN_ETF:
                weight = min(weight, single_cap)
            pending_entries.append((code, item['name'], side, weight, why))

        buy_entries = [(idx, e[0], e[3]) for idx, e in enumerate(pending_entries) if e[2] == 'buy']
        capped_buys = _apply_industry_exposure_cap(
            [(c, w) for _, c, w in buy_entries],
            industry_cap=industry_cap,
            kept_weights_by_industry=kept_ind_w,
            industry_of=_live_industry_of,
        )
        capped_by_idx = {buy_entries[i][0]: (capped_buys[i][1], capped_buys[i][2]) for i in range(len(buy_entries))}
        for idx, (code, name, side, weight, why) in enumerate(pending_entries):
            clipped = False
            if idx in capped_by_idx:
                weight, clipped = capped_by_idx[idx]
                if clipped:
                    why = f"{why} · 行业限额控仓"
            signals.append((code, name, side, weight, why, clipped))
    decision = '待交易所日历确认' if target is None else '等待目标日开盘证据'
    for seq, (code, name, side, weight, why, clipped) in enumerate(signals, 1):
        status, explanation = 'pending', decision
        # 收盘只筛除预算连一手都不够的目标，保留原排名与权重，不递补；成交量按次日开盘重算。
        if side == 'buy':
            ref_px = _verified_close_quote(code, quotes.get(code), panel, day, stamp)
            if ref_px is None:
                series = panel.series.get(code)
                if series is not None and panel.dates and panel.dates[t_latest] == day and series.tradable[t_latest]:
                    close = _clean_finite(series.close[t_latest])
                    if close is not None and close > 0:
                        ref_px = close
            if weight <= 1e-9 and clipped:
                status, explanation = 'rejected', '单行业仓位已达上限，未再加仓同赛道'
            elif ref_px is None:
                status, explanation = 'rejected', '缺少信号日收盘价依据，未进入待执行名单'
            elif not _round_buy_qty(code, equity * weight, ref_px):
                status = 'rejected'
                explanation = '单行业限额后预算不足一手，未进入待执行名单' if clipped else '信号日预算不足一手，未进入待执行名单'
        db.execute('''INSERT INTO v2_quant_signals(bot_id,version,signal_date,available_at,target_date,code,name,
                         side,seq,rank_num,weight,params_json,reason,status,decision,processed_at)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (bot['id'], bot['execution_version'], day, stamp, target, code, name, side, seq,
                    rank_pos.get(code), weight, bot['params_json'], why, status, explanation,
                    stamp if status == 'rejected' else None))
    return bool(rebal_due and (regime != 'risk_off' or strategy_id == 'etf_rotation')), note


def _can_sync_day(bot, day: str) -> bool:
    return (bot['execution_version'] == 'open-v2' and bot['status'] == 'active' and bot['archived_at'] is None
            and (bot['last_run_date'] is None or bot['last_run_date'] < day)
            and bot['last_synced_at'][:10] <= day)


def _positions_locked(db, bot_id: int) -> dict:
    return {r['code']: dict(r) for r in db.execute(
        'SELECT * FROM v2_quant_positions WHERE bot_id=? ORDER BY opened_date, code', (bot_id,))}


def _due_signals_locked(db, bot, stamp: str) -> list[dict]:
    bot_id = bot['id']
    day = stamp[:10]
    signals = []
    for row in db.execute("""SELECT * FROM v2_quant_signals WHERE bot_id=? AND status='pending'
                           ORDER BY signal_date, side DESC, seq""", (bot_id,)).fetchall():
        signal = dict(row)
        if signal['target_date'] is None:
            target, known = workbench_v2.resolve_trade_date_offset(db, signal['signal_date'])
            if not known:
                # 即使目标日期仍有歧义，信号形成后已经历的确定交易日也是有效期上界。
                seen = bot['last_synced_at'][:10]
                if (signal['signal_date'] < seen < day
                        and workbench_v2._is_exchange_trading_day(db, seen) == (True, True)):
                    db.execute("""UPDATE v2_quant_signals SET status='expired', decision='目标日未确认，已过可执行窗口',
                                  processed_at=? WHERE id=?""", (stamp, signal['id']))
                continue
            db.execute('UPDATE v2_quant_signals SET target_date=? WHERE id=?', (target, signal['id']))
            signal['target_date'] = target
        if signal['target_date'] < day:
            db.execute("""UPDATE v2_quant_signals SET status='expired', decision='已错过目标日，不追单',
                       processed_at=? WHERE id=?""", (stamp, signal['id']))
        elif signal['target_date'] == day:
            signals.append(signal)
    return signals


def _bot_actions(codes, feed, day):
    actions, coverage = workbench_v2.prefetch_corporate_actions_with_coverage(codes, feed=feed)
    result = {}
    for code, acts in actions.items():
        first, last = coverage.get(code, (None, None))
        if (last is not None and last < day) or (first is not None and first > day):
            continue
        # 空事件只能证明来源成功，不能豁免持仓价格连续性核验。
        result[code] = [a for a in acts if a["ex_date"] <= day]
    return result


def _bot_entitlement_codes(db, bot_id, day):
    # 原仓卖清后仍可能分批补报，未交付的应收和送转不限回查期。
    since = (date.fromisoformat(day) - timedelta(days=60)).isoformat()
    return [r[0] for r in db.execute(
        """SELECT code FROM v2_corp_actions_applied WHERE scope_key=? AND
           (ex_date BETWEEN ? AND ? OR bonus_status='scheduled' OR (bonus_entitled_qty>0 AND bonus_posted_at IS NULL)
            OR (cash_per_10>0 AND cash_posted_at IS NULL))
           UNION SELECT code FROM v2_quant_orders WHERE bot_id=? AND status='filled' AND trade_date>=?""",
        (f"bot:{bot_id}", since, day, bot_id, since),
    )]


def _current_bot_quote(q, day, stamp):
    if not isinstance(q, dict) or q.get("trade_date") != day:
        return False
    quoted = q.get("quote_at") or ""
    return (isinstance(quoted, str) and quoted <= stamp and not q.get("stale_quote")
            and not q.get("out_of_order") and not q.get("corrupt_quote"))


def _checked_bot_quotes(feed, panel, quotes, actions, day, stamp):
    checked = {}
    for code, q in quotes.items():
        if not _current_bot_quote(q, day, stamp):
            continue
        if q.get("source") != "fixture":
            act = next((a for a in actions.get(code, ()) if a["ex_date"] == day), None)
            anchor = _prior_close(code, _prior_bar(feed, panel, code, day), act)
            if not _matches_prev_close(code, _clean_finite(q.get("prev_close")), anchor):
                continue
        checked[code] = q
    return checked


def _effective_actions(actions, quotes, day, stamp):
    # 冻结撮合器会无报价重放，未获核准的当日权益不能被表示成“已查无事件”。
    result = {}
    for code, acts in actions.items():
        q = quotes.get(code)
        if not _current_bot_quote(q, day, stamp) and any(a["ex_date"] >= day for a in acts):
            continue
        result[code] = [a for a in acts if a["ex_date"] <= day]
    return result


def _opening_quotes(codes, quotes, actions, panel, day, stamp):
    result = {}
    if panel is not None:
        panel = _with_close_actions(panel, actions, day)
    for code in codes:
        q = quotes.get(code)
        if not isinstance(q, dict):
            q = {}
        prev = _clean_finite(q.get("prev_close"))
        if not prev or not 0 < prev <= 1e6:
            prev = _historical_prev(panel, code, day)
        dn, up = market_feed.calc_price_limits(code, prev, is_st=bool(q.get("is_st")), day=day)
        if not dn or not up:
            dn, up = q.get("limit_down"), q.get("limit_up")
        if (not _current_bot_quote(q, day, stamp)
                or (code not in actions and not market_feed.is_etf_code(code))
                or not _valid_open_price(code, q.get("open"), None, dn, up, day)):
            q = dict(q, open=None, open_tradable=None)
        else:
            q = dict(q, limit_down=dn, limit_up=up)
        result[code] = q
    return result


def _bot_etf_history_since(db, bot_id: int, last_run_date: str | None, day: str) -> str | None:
    """计算 ETF 持仓连续性核验所需覆盖的最早历史日期（覆盖上次运行、当前持仓与未上市送转原仓）。"""
    candidates: list[str] = []
    if isinstance(last_run_date, str) and last_run_date:
        candidates.append(last_run_date)
    pos_rows = db.execute(
        "SELECT code, opened_date, entry_reason FROM v2_quant_positions WHERE bot_id=?",
        (bot_id,),
    ).fetchall()
    etf_pos = {
        str(r["code"]): dict(r)
        for r in pos_rows
        if market_feed.is_etf_code(str(r["code"]))
    }
    for pos in etf_pos.values():
        opened = pos.get("opened_date")
        if isinstance(opened, str) and opened:
            candidates.append(opened)
    unlisted = {
        c for c in workbench_v2.quant_bot_unlisted_shares(db, bot_id, day)
        if market_feed.is_etf_code(c)
    }
    if etf_pos or unlisted:
        ledger: dict[str, list] = {}
        for row in db.execute(
            """SELECT code, ex_date, bonus_per_10, cash_per_10, pre_qty, post_qty, share_listing_date,
                      record_date, bonus_opened_date, bonus_posted_at, bonus_entitled_qty
               FROM v2_corp_actions_applied WHERE scope_key=? AND ex_date<=? ORDER BY ex_date""",
            (f"bot:{bot_id}", day),
        ):
            code = str(row["code"])
            if code in etf_pos or code in unlisted:
                ledger.setdefault(code, []).append(row)
        for code, rows in ledger.items():
            pos = etf_pos.get(code)
            for row in rows:
                if (row["bonus_entitled_qty"] or 0) <= 0:
                    continue
                posted = (row["bonus_posted_at"] or "")[:10]
                is_unlisted = code in unlisted and (not posted or posted > day)
                is_rebuilt = (
                    pos is not None
                    and pos.get("entry_reason") == "送转份额上市"
                    and (row["share_listing_date"] == pos.get("opened_date") or posted == pos.get("opened_date"))
                )
                is_merged_bonus = (
                    pos is not None
                    and bool(posted)
                    and isinstance(pos.get("opened_date"), str)
                    and pos["opened_date"] <= posted <= day
                )
                if not (is_unlisted or is_rebuilt or is_merged_bonus):
                    continue
                origin = row["bonus_opened_date"]
                if not origin:
                    try:
                        origin = _bonus_cycle_start(db, bot_id, code, row, rows)
                    except market_feed.MarketDataError:
                        origin = row["ex_date"]
                if isinstance(origin, str) and origin:
                    candidates.append(origin)
    return min(candidates) if candidates else None


def sync_bot(db, bot_id: int, *, force_rebalance: bool = False, feed: market_feed.MarketFeed | None = None) -> dict:
    """开盘按冻结顺序独立入账。所有到期信号有结论后，才允许归档收盘并冻结下一期。"""
    import quant_open
    feed = market_feed.default_feed() if feed is None else feed
    workbench_v2.ensure_v2_schema(db, feed=feed)
    meta = db.execute('SELECT * FROM v2_quant_bots WHERE id=?', (bot_id,)).fetchone()
    if meta is None:
        raise KeyError(f'未找到自动策略舱 #{bot_id}')
    stamp = _now_iso(feed)
    day = stamp[:10]
    if (not _can_sync_day(meta, day) or stamp[11:] < '09:30:00'
            or workbench_v2._is_exchange_trading_day(db, day) != (True, True)):
        return get_bot_detail(db, bot_id, feed=feed)

    needed = [r[0] for r in db.execute("""SELECT code FROM v2_quant_signals WHERE bot_id=? AND status='pending'
              AND (target_date IS NULL OR target_date=?)""", (bot_id, day))]
    held_codes = [r[0] for r in db.execute(
        'SELECT code FROM v2_quant_positions WHERE bot_id=?', (bot_id,))]
    entitlements = _bot_entitlement_codes(db, bot_id, day)
    held_codes.extend(workbench_v2.quant_bot_unlisted_shares(db, bot_id, day))
    needed = list(dict.fromkeys([*needed, *held_codes, *entitlements]))
    quotes = feed.batch_quotes(needed) if needed else {}
    actions = _bot_actions(needed, feed, day)
    open_etf_panel = None
    if any(market_feed.is_etf_code(c) for c in needed):
        open_history_since = _bot_etf_history_since(db, bot_id, meta["last_run_date"], day)
        open_etf_panel = _load_etf_panel(feed, limit=250)
        if open_history_since and open_etf_panel.dates and open_history_since < open_etf_panel.dates[0]:
            open_etf_panel = _load_etf_panel(feed, limit=640)
    checked = _checked_bot_quotes(feed, open_etf_panel, quotes, actions, day, stamp)
    notice = None
    ready = False
    with db_backend.transaction(db):
        bot = _lock_bot(db, bot_id)
        stamp = _now_iso(feed)
        if _can_sync_day(bot, day) and stamp[:10] == day and stamp >= bot['last_synced_at']:
            # 强制检查只对当日收盘有效。缺证据时保留请求，普通重试也能接续。
            if force_rebalance and stamp[11:] >= '15:00:00' and bot['force_rebalance_date'] != day:
                db.execute('UPDATE v2_quant_bots SET force_rebalance_date=? WHERE id=?', (day, bot_id))
            signals = _due_signals_locked(db, bot, stamp)
            positions = _positions_locked(db, bot_id)
            open_actions = _effective_actions(actions, checked, day, stamp)
            prior_cash = bot["cash"]
            bot['cash'] = workbench_v2.apply_quant_bot_corporate_actions_locked(
                db, bot_id, positions, bot['cash'], day, actions_by_code=open_actions, stamp=stamp, quotes=checked)
            if open_etf_panel is not None:
                _verify_held_etf_basis_continuity(
                    db, bot, positions, open_etf_panel, checked, day, verified_codes=set(open_actions),
                    at_open=stamp[11:] < "15:00:00")
            elif (any(market_feed.is_etf_code(c) for c in positions)
                  or any(market_feed.is_etf_code(c) for c in workbench_v2.quant_bot_unlisted_shares(db, bot_id, day))):
                raise market_feed.MarketDataError('持仓已变，缺少开盘折算核验依据，请重试')
            if signals:
                # 账本会自行补查已登记的到期批次。若带报价的首次处理仍暂缓，不能无报价重放。
                deferred = db.execute(
                    """SELECT code FROM v2_corp_actions_applied WHERE scope_key=? AND ex_date<=?
                       AND ((bonus_status='scheduled' AND share_listing_date<=?) OR
                            (cash_per_10>0 AND cash_posted_at IS NULL AND pay_date<=?)) LIMIT 1""",
                    (f"bot:{bot_id}", day, day, day),
                ).fetchone()
                if deferred:
                    raise market_feed.MarketDataError(f"{deferred['code']} 已登记权益尚未完成交付，暂不成交")
                before = bot['total_trades']
                open_quotes = _opening_quotes(needed, checked, open_actions, open_etf_panel, day, stamp)
                quant_open.execute(db, bot, positions, signals, open_quotes, open_actions, stamp=stamp)
                db.execute("""UPDATE v2_quant_bots SET cash=?, realized_pnl=?, total_trades=?, win_trades=?,
                              closed_trades=?, last_synced_at=? WHERE id=?""",
                           (bot['cash'], bot['realized_pnl'], bot['total_trades'], bot['win_trades'],
                            bot['closed_trades'], stamp, bot_id))
                if bot['total_trades'] > before:
                    notice = workbench_v2.queue_alert(db, 'quant_rebalance', f'quant:{bot_id}:{day}:{bot["total_trades"]}', feed)
            elif bot['last_synced_at'][:10] < day or bot['cash'] != prior_cash:
                db.execute('UPDATE v2_quant_bots SET cash=?, last_synced_at=? WHERE id=?', (bot['cash'], stamp, bot_id))
            ready = stamp[11:] >= '15:00:00' and not _unresolved_open(db, bot_id, day)
    workbench_v2.start_delivery(db, notice, feed)
    if ready:
        held = [r[0] for r in db.execute('SELECT code FROM v2_quant_positions WHERE bot_id=?', (bot_id,))]
        held = list(dict.fromkeys([*held, *workbench_v2.quant_bot_unlisted_shares(db, bot_id, day)]))
        is_etf_bot = bot['strategy_id'] == 'etf_rotation' or bot['pool'] == 'etf_core'
        action_codes = list(dict.fromkeys([
            *held,
            *_bot_entitlement_codes(db, bot_id, day),
            *(CORE_ETF_NAMES if is_etf_bot else ()),
        ]))
        closing_actions = _bot_actions(action_codes, feed, day)
        close_history_since = (
            _bot_etf_history_since(db, bot_id, bot["last_run_date"], day)
            if is_etf_bot
            else bot["last_run_date"]
        )
        cycle = _live_signals_for_bot(db, bot['strategy_id'], bot['pool'], json.loads(bot['params_json']), held,
                                      prev_regime=bot['regime_state'], feed=feed, verified_actions=closing_actions,
                                      bot_id=bot_id, history_since=close_history_since)
        if cycle[0] == day:
            closing_quotes = _checked_bot_quotes(feed, cycle[-1], cycle[4], closing_actions, day, _now_iso(feed))
            with db_backend.transaction(db):
                bot = _lock_bot(db, bot_id)
                stamp = _now_iso(feed)
                if stamp[:10] == day and stamp >= bot['last_synced_at'] and _can_sync_day(bot, day):
                    positions = _positions_locked(db, bot_id)
                    if any(not market_feed.is_etf_code(c) and c not in closing_actions for c in positions):
                        raise market_feed.MarketDataError('持仓权益待核实，不生成新信号')
                    bot['cash'] = workbench_v2.apply_quant_bot_corporate_actions_locked(
                        db, bot_id, positions, bot['cash'], day,
                        actions_by_code=_effective_actions(closing_actions, closing_quotes, day, stamp),
                        stamp=stamp, quotes=closing_quotes)
                    db.execute('UPDATE v2_quant_bots SET cash=? WHERE id=?', (bot['cash'], bot_id))
                    _settle_close(db, bot, positions, cycle, stamp, verified_codes=set(closing_actions))
    return get_bot_detail(db, bot_id, feed=feed)


def _editable_bot(db, bot_id: int) -> dict:
    row = _lock_bot(db, bot_id)
    if row['execution_version'] != 'open-v2' or row['archived_at'] is not None:
        raise ValueError('历史策略只读，请另建新版独立策略舱')
    return row


def update_bot_status(db, bot_id: int, status: str, *, feed: market_feed.MarketFeed | None = None) -> dict:
    if status not in ('active', 'paused', 'cancel_signals'):
        raise ValueError('不支持的策略舱操作')
    workbench_v2.ensure_v2_schema(db, feed=feed)
    with db_backend.transaction(db):
        _editable_bot(db, bot_id)
        if status == 'cancel_signals':
            db.execute("""UPDATE v2_quant_signals SET status='cancelled', decision='用户已撤销', processed_at=?
                          WHERE bot_id=? AND status='pending'""", (_now_iso(feed), bot_id))
        else:
            db.execute('UPDATE v2_quant_bots SET status=? WHERE id=?', (status, bot_id))
    return get_bot_detail(db, bot_id, feed=feed)


def restart_bot(db, bot_id: int, *, feed) -> dict:
    old = get_bot_detail(db, bot_id, feed=feed)
    if old['execution_version'] != 'legacy-v1':
        raise ValueError('仅旧版策略可迁移至独立新舱')
    return create_bot(db, dict(strategy_id=old['strategy_id'], params=old['params'], pool=old['pool'],
                               initial_cash=old['initial_cash']), predecessor_id=bot_id, feed=feed)


def delete_bot(db, bot_id: int, *, feed: market_feed.MarketFeed | None = None) -> dict:
    workbench_v2.ensure_v2_schema(db, feed=feed)
    with db_backend.transaction(db):
        _editable_bot(db, bot_id)
        stamp = _now_iso(feed)
        db.execute("UPDATE v2_quant_bots SET archived_at=?, status='paused' WHERE id=?", (stamp, bot_id))
        db.execute("""UPDATE v2_quant_signals SET status='cancelled', decision='策略舱已归档', processed_at=?
                      WHERE bot_id=? AND status='pending'""", (stamp, bot_id))
    return {'ok': True, 'deleted_id': bot_id, 'archived_at': stamp}


def unarchive_bot(db, bot_id: int, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """将已归档的 open-v2 策略舱恢复至列表（恢复后保持暂停态，待用户确认再启动运行）。"""
    workbench_v2.ensure_v2_schema(db, feed=feed)
    with db_backend.transaction(db):
        row = _lock_bot(db, bot_id)
        if row['execution_version'] != 'open-v2':
            raise ValueError('仅新版独立策略舱支持取消归档恢复')
        if row['archived_at'] is not None:
            active_cnt = int(db.execute("SELECT COUNT(*) FROM v2_quant_bots WHERE archived_at IS NULL").fetchone()[0])
            if active_cnt >= 20:
                raise ValueError('当前策略舱数量已达上限（20个），请先归档其他策略舱后再恢复')
            db.execute("UPDATE v2_quant_bots SET archived_at=NULL, status='paused' WHERE id=?", (bot_id,))
    return get_bot_detail(db, bot_id, feed=feed)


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


def get_manual_performance(db, *, feed: market_feed.MarketFeed, maintain: bool = True) -> dict:
    account = workbench_v2.get_account_overview(db, feed=feed, persist_equity=maintain,
                                                persist_marks=maintain, reconcile_and_match=maintain)
    curve = account["equity_curve"]
    returns = _index_returns([p["date"] for p in curve], _index_closes(feed))
    for p, value in zip(curve, returns, strict=True):
        p["benchmark_return_pct"] = value
    account["benchmark_code"] = SIMULATION_INDEX
    return account


def _closing_day(db, feed) -> str | None:
    stamp = _now_iso(feed)
    if stamp[11:] >= '15:00:00' and workbench_v2._is_exchange_trading_day(db, stamp[:10])[0]:
        return stamp[:10]
    return None


def _extract_live_bot_quote(code, quotes, *, earliest, today):
    """拒绝早于持仓或已确认净值的报价，也不拿无日期的价格计算当前权重。"""
    q = quotes.get(code)
    if not isinstance(q, dict):
        return None, None
    day = q.get("trade_date")
    if not _valid_stamp(day) or not earliest <= day <= today:
        return None, None
    price = _valid_quote_price(code, q, day)
    return (price, day) if price is not None else (None, None)


def _confirmed_bot_valuation(
    *,
    initial_cash: float,
    cash_r: float,
    pos_rows: list,
    nav_rows: list,
    order_rows: list,
    receivable_dividend: float = 0.0,
) -> dict | None:
    """若最近一条正式收盘净值与当前持仓/现金一致（此后无新成交或持仓变动），返回带日期的已确认估值。"""
    if not nav_rows:
        return None
    last_nav = nav_rows[-1]
    nav_day = str(last_nav["day"])
    nav_cash = round(float(last_nav["cash"]), 2)
    nav_mv = round(float(last_nav["market_value"]), 2)
    nav_eq = round(float(last_nav["equity"]), 2)
    nav_pos_cnt = int(last_nav["position_count"])
    if not (math.isfinite(nav_cash) and math.isfinite(nav_mv) and math.isfinite(nav_eq) and nav_eq >= 0.0):
        return None
    # 严禁将旧仓位或旧现金余额对应的历史收盘净值冒充当前持仓估值。
    if nav_cash != cash_r or round(nav_cash + nav_mv + receivable_dividend, 2) != nav_eq:
        return None
    if nav_pos_cnt != len(pos_rows):
        return None
    if any(str(pr["last_buy_date"]) > nav_day or str(pr["opened_date"]) > nav_day for pr in pos_rows):
        return None
    if any(str(o["status"]) == "filled" and str(o["trade_date"]) > nav_day for o in order_rows):
        return None
    return {
        "date": nav_day,
        "equity": nav_eq,
        "cash": nav_cash,
        "market_value": nav_mv,
        "total_pnl": round(nav_eq - initial_cash, 2),
        "return_pct": round(float(last_nav["return_pct"]), 2),
        "position_ratio_pct": round(nav_mv / nav_eq * 100.0, 1) if nav_eq > 0.0 else 0.0,
    }


def _format_bot_row(
    row,
    quotes,
    *,
    index_closes,
    closing_day,
    pos_rows,
    nav_rows,
    order_rows,
    signals,
    today,
    receivable_dividend: float = 0.0,
    unlisted_shares: dict[str, int] | None = None,
    last_ex_dates: dict[str, str] | None = None,
    quotes_error: str | None = None,
    fee_stat: dict | None = None,
) -> dict:
    bot_id = int(row["id"])
    strategy_id = str(row["strategy_id"])
    spec = STRATEGY_BY_ID.get(strategy_id, {"name": strategy_id, "category": "量化", "category_tone": "neutral"})
    initial_cash = float(row["initial_cash"])
    cash = float(row["cash"])
    cash_r = round(cash, 2)

    unlisted_shares = unlisted_shares or {}
    last_ex_dates = last_ex_dates or {}
    positions: list[dict] = []
    missing_quote_codes: list[str] = []
    mv = 0.0
    for pr in pos_rows:
        code = str(pr["code"])
        is_etf = market_feed.is_etf_code(code)
        digits = 3 if is_etf else 2
        qty = int(pr["quantity"])
        avg_cost = float(pr["avg_cost"])
        locked = unlisted_shares.get(code, 0)
        earliest = max(str(pr["opened_date"]), str(pr["last_buy_date"]), last_ex_dates.get(code, ""),
                       str(nav_rows[-1]["day"]) if nav_rows else "")
        px, price_date = _extract_live_bot_quote(code, quotes, earliest=earliest, today=today)
        if px is not None:
            val = px * (qty + locked)
            mv += val
            pnl = (px - avg_cost) * (qty + locked)
            pnl_pct = (px / avg_cost - 1.0) * 100.0 if avg_cost > 0.0 else 0.0
            positions.append(
                {
                    "code": code,
                    "name": str(pr["name"]),
                    "quantity": qty,
                    "avg_cost": round(avg_cost, digits),
                    "price": round(px, digits),
                    "price_date": price_date,
                    "valuation_status": "live",
                    "market_value": round(val, 2),
                    "pnl": round(pnl, 2),
                    "pnl_pct": round(pnl_pct, 2),
                    "opened_date": str(pr["opened_date"]),
                    "stop_price": round(float(pr["stop_price"]), digits) if pr["stop_price"] is not None else None,
                    "entry_reason": str(pr["entry_reason"]),
                }
            )
        else:
            # 缺实时报价时绝不用 avg_cost 伪造 0 盈亏。
            missing_quote_codes.append(code)
            positions.append(
                {
                    "code": code,
                    "name": str(pr["name"]),
                    "quantity": qty,
                    "avg_cost": round(avg_cost, digits),
                    "price": None,
                    "price_date": None,
                    "valuation_status": "unavailable",
                    "market_value": None,
                    "pnl": None,
                    "pnl_pct": None,
                    "weight_pct": None,
                    "opened_date": str(pr["opened_date"]),
                    "stop_price": round(float(pr["stop_price"]), digits) if pr["stop_price"] is not None else None,
                    "entry_reason": str(pr["entry_reason"]),
                }
            )

        if locked:
            positions[-1]["unlisted_quantity"] = locked

    # 未上市权益单独估值，即使原仓已卖清也不能从资产中消失或变成可卖库存。
    for code in unlisted_shares.keys() - {p["code"] for p in positions}:
        earliest = max(last_ex_dates.get(code, ""), str(nav_rows[-1]["day"]) if nav_rows else "")
        px, _ = _extract_live_bot_quote(code, quotes, earliest=earliest, today=today)
        if px is None:
            missing_quote_codes.append(code)
        else:
            mv += px * unlisted_shares[code]

    confirmed_valuation = _confirmed_bot_valuation(
        initial_cash=initial_cash,
        cash_r=cash_r,
        pos_rows=pos_rows,
        nav_rows=nav_rows,
        order_rows=order_rows,
        receivable_dividend=receivable_dividend,
    )
    if confirmed_valuation and any(d > confirmed_valuation["date"] for d in last_ex_dates.values()):
        confirmed_valuation = None
    if not missing_quote_codes:
        mv_r: float | None = round(mv, 2)
        equity: float | None = round(cash_r + mv_r + receivable_dividend, 2)
        total_pnl: float | None = round(equity - initial_cash, 2)
        total_ret: float | None = round((equity / initial_cash - 1.0) * 100.0, 2) if initial_cash > 0.0 else 0.0
        pos_ratio_pct: float | None = round(mv_r / equity * 100.0, 1) if equity > 0.0 else 0.0
        for p in positions:
            p["weight_pct"] = round(p["market_value"] / equity * 100.0, 1) if equity > 0.0 else 0.0
        valuation_status = "live"
        valuation_degraded = False
        valuation_date: str | None = None
        valuation_note = ""
    else:
        # 只要舱内任一持仓缺价，实时总资产与分股实时权重均不可算，置 None 防空值变 0 或残缺汇总误导。
        for p in positions:
            p["weight_pct"] = None
        mv_r = None
        equity = None
        total_pnl = None
        total_ret = None
        pos_ratio_pct = None
        valuation_degraded = True
        miss_txt = "、".join(missing_quote_codes[:4]) + (" 等" if len(missing_quote_codes) > 4 else "")
        err_tail = f"（{quotes_error}）" if quotes_error else ""
        if confirmed_valuation is not None:
            valuation_status = "stale_confirmed"
            valuation_date = confirmed_valuation["date"]
            valuation_note = (
                f"实时报价暂缺（{miss_txt}）{err_tail}；当前展示 {valuation_date} 收盘已确认估值，"
                "未用成本价估算，依赖实时报价的操作已禁用。"
            )
        else:
            valuation_status = "unavailable"
            valuation_date = None
            valuation_note = (
                f"实时报价暂缺（{miss_txt}）{err_tail}，且尚无对应当前持仓的收盘确认估值；"
                "未用成本价估算，依赖实时报价的操作已禁用。"
            )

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

    bench_ret = index_returns[-1] if index_returns else None
    closed = int(row["closed_trades"])
    wins = int(row["win_trades"])
    last_nav = nav_rows[-1] if nav_rows else None
    settled_date = str(last_nav["day"]) if last_nav is not None else None
    settled_equity = round(float(last_nav["equity"]), 2) if last_nav is not None else None
    settled_return_pct = round(float(last_nav["return_pct"]), 2) if last_nav is not None else None
    live_quote_dates = [str(p["price_date"]) for p in positions if p.get("price_date")]
    if valuation_status == "live":
        live_quote_date: str | None = max(live_quote_dates) if live_quote_dates else (today if not positions else None)
    else:
        live_quote_date = valuation_date
    total_fees = round(float((fee_stat or {}).get("total_fees") or 0.0), 2)
    first_day_fee = round(float((fee_stat or {}).get("first_day_fee") or 0.0), 2)
    first_trade_date = (fee_stat or {}).get("first_trade_date")

    out = {
        "execution_version": row['execution_version'],
        "predecessor_id": row['predecessor_id'],
        "archived_at": row['archived_at'],
        "pending_signals": [s for s in signals if s['status'] == 'pending'],
        "signals": signals,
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
        "receivable_dividend": receivable_dividend,
        "unlisted_shares": unlisted_shares,
        "market_value": mv_r,
        "equity": equity,
        "total_pnl": total_pnl,
        "total_return_pct": total_ret,
        "settled_date": settled_date,
        "settled_equity": settled_equity,
        "settled_return_pct": settled_return_pct,
        "live_quote_date": live_quote_date,
        "total_fees": total_fees,
        "first_day_fee": first_day_fee,
        "first_trade_date": first_trade_date,
        "valuation_status": valuation_status,
        "valuation_degraded": valuation_degraded,
        "valuation_date": valuation_date,
        "valuation_note": valuation_note,
        "missing_quote_codes": missing_quote_codes,
        "confirmed_valuation": confirmed_valuation,
        "benchmark_code": SIMULATION_INDEX,
        "benchmark_return_pct": bench_ret,
        "excess_return_pct": round(nav_curve[-1]["return_pct"] - bench_ret, 2) if bench_ret is not None else None,
        "position_ratio_pct": pos_ratio_pct,
        "position_count": len(positions),
        "max_drawdown_pct": round(float(row["max_drawdown_pct"]), 2),
        "total_trades": int(row["total_trades"]),
        "win_rate_pct": round(wins / closed * 100.0, 1) if closed > 0 else None,
        "started_date": str(row["started_date"]),
        "last_run_date": str(row["last_run_date"]) if row["last_run_date"] is not None else None,
        "pending_close_date": closing_day if closing_day and _can_sync_day(row, closing_day) else None,
        "last_synced_at": str(row["last_synced_at"]),
        "regime_state": str(row["regime_state"]),
        "regime_note": str(row["regime_note"]),
        "positions": positions,
        "nav_curve": nav_curve,
    }
    out["orders"] = [_format_order(o) for o in order_rows]
    return out


def _format_order(o):
    return {
        "id": int(o["id"]),
        "trade_date": str(o["trade_date"]),
        "signal_date": str(o["signal_date"]),
        "code": str(o["code"]),
        "name": str(o["name"]),
        "side": str(o["side"]),
        "side_label": "买入" if str(o["side"]) == "buy" else "卖出",
        "quantity": int(o["quantity"]),
        "exec_price": round(float(o["exec_price"]), 3 if market_feed.is_etf_code(str(o["code"])) else 2) if o["exec_price"] is not None else None,
        "amount": round(float(o["amount"]), 2) if o["amount"] is not None else None,
        "net_cash_fen": workbench_v2.order_cash_fen(o["status"],o["side"],o["amount"],o["fee"]),
        "fee": round(float(o["fee"]), 2) if o["fee"] is not None else None,
        "status": str(o["status"]),
        "status_label": "已成交" if str(o["status"]) == "filled" else "已顺延",
        "realized_pnl": round(float(o["realized_pnl"]), 2) if o["realized_pnl"] is not None else None,
        "reason": str(o["reason"]),
        "created_at": str(o["created_at"]),
    }


def _read_bots(db, feed, index_closes, bot_id: int | None = None) -> list[dict]:
    """一次快照取齐账本，释放事务后再询价，避免详情混用结算前后的现金与成交。"""
    with db_backend.read_snapshot(db):
        if bot_id is None:
            rows = db.execute("SELECT * FROM v2_quant_bots WHERE archived_at IS NULL ORDER BY id DESC").fetchall()
        else:
            rows = db.execute("SELECT * FROM v2_quant_bots WHERE id=?", (bot_id,)).fetchall()
            if not rows:
                raise KeyError(f"未找到自动策略舱 #{bot_id}")
        if not rows:
            return []
        ids = [r['id'] for r in rows]
        selected = ','.join('?' for _ in ids)
        positions = {bid: [] for bid in ids}
        nav = {bid: [] for bid in ids}
        orders = {bid: [] for bid in ids}
        signals = {bid: [] for bid in ids}
        for r in db.execute(f"""SELECT * FROM v2_quant_positions WHERE bot_id IN ({selected})
                                ORDER BY bot_id, opened_date DESC, code""", ids):
            positions[r['bot_id']].append(r)
        current = {r['id'] for r in rows if r['execution_version'] == 'open-v2'}
        for r in db.execute(f"""SELECT bot_id, day, equity, cash, market_value, return_pct, position_count, regime_note
                                FROM v2_quant_nav
                                WHERE bot_id IN ({selected}) ORDER BY bot_id, day""", ids):
            if r['bot_id'] in current and r['regime_note'] == '目标日开盘模拟':
                continue
            nav[r['bot_id']].append(r)
        for r in db.execute(f"""SELECT * FROM (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY bot_id ORDER BY id DESC) AS rn
                FROM v2_quant_orders WHERE bot_id IN ({selected})
            ) recent WHERE rn<=60 ORDER BY bot_id, rn""", ids):
            orders[r['bot_id']].append(r)
        for r in db.execute(f"""SELECT * FROM (
                SELECT bot_id, id, signal_date, available_at, target_date, code, name, side, rank_num,
                       weight, reason, status, decision, order_id, budget_fen, processed_at,
                       ROW_NUMBER() OVER (PARTITION BY bot_id ORDER BY signal_date DESC, seq) AS rn
                FROM v2_quant_signals WHERE bot_id IN ({selected})
            ) recent WHERE rn<=60 ORDER BY bot_id, rn""", ids):
            signals[r['bot_id']].append({k: r[k] for k in r.keys() if k not in ('bot_id', 'rn')})
        fee_stats = {bid: {"total_fees": 0.0, "first_trade_date": None, "first_day_fee": 0.0} for bid in ids}
        for r in db.execute(
            f"""SELECT bot_id, trade_date, COALESCE(SUM(fee), 0.0) AS day_fee
                FROM v2_quant_orders
                WHERE bot_id IN ({selected}) AND status = 'filled'
                GROUP BY bot_id, trade_date
                ORDER BY bot_id, trade_date ASC""",
            ids,
        ):
            st = fee_stats[r["bot_id"]]
            df = float(r["day_fee"] or 0.0)
            st["total_fees"] += df
            if st["first_trade_date"] is None:
                st["first_trade_date"] = str(r["trade_date"])
                st["first_day_fee"] = df
        closing_day = _closing_day(db, feed)
        stamp = _now_iso(feed)
        today = stamp[:10]
        receivables = {bid: workbench_v2.quant_bot_receivable_dividend(db, bid, today) for bid in ids}

        unlisted = {bid: workbench_v2.quant_bot_unlisted_shares(db, bid, today) for bid in ids}
        last_ex_dates = {bid: {} for bid in ids}
        last_actions = {bid: {} for bid in ids}
        scopes = {f"bot:{bid}": bid for bid in ids}
        for act in db.execute(
            f"""SELECT scope_key, code, ex_date, bonus_per_10 AS bonus_share_per_10, cash_per_10 AS cash_div_per_10
                FROM v2_corp_actions_applied WHERE scope_key IN ({selected}) AND ex_date<=? ORDER BY ex_date""",
            (*scopes, today),
        ):
            bid = scopes[act["scope_key"]]
            last_ex_dates[bid][act["code"]] = act["ex_date"]
            last_actions[bid][act["code"]] = act

    codes = list(dict.fromkeys(
        [r["code"] for group in positions.values() for r in group] + [c for group in unlisted.values() for c in group]
    ))
    quotes_error: str | None = None
    if codes:
        try:
            quotes = feed.batch_quotes(codes)
        except market_feed.MarketDataError as exc:
            quotes = {}
            quotes_error = str(exc) or "实时行情暂不可用"
    else:
        quotes = {}
    # 各舱共享独立日线，除权依据则必须取自本舱同一账本快照。
    priors = {}
    for code in codes:
        q = quotes.get(code)
        if not isinstance(q, dict) or q.get("source") == "fixture":
            continue
        day = q.get("trade_date")
        if _valid_stamp(day) and day <= today and _current_bot_quote(q, day, stamp):
            priors[code] = _prior_bar(feed, None, code, day)

    def valuation_quotes(bid):
        result = {}
        for code in {p["code"] for p in positions[bid]} | unlisted[bid].keys():
            q = quotes.get(code)
            if not isinstance(q, dict):
                continue
            act = last_actions[bid].get(code) if last_ex_dates[bid].get(code) == q.get("trade_date") else None
            anchor = _prior_close(code, priors.get(code), act)
            if q.get("source") == "fixture" or _matches_prev_close(code, _clean_finite(q.get("prev_close")), anchor):
                result[code] = q
        return result

    return [_format_bot_row(r, valuation_quotes(r["id"]), index_closes=index_closes, closing_day=closing_day, today=today,
                            receivable_dividend=receivables[r['id']],
                            unlisted_shares=unlisted[r['id']], last_ex_dates=last_ex_dates[r['id']],
                            pos_rows=positions[r['id']], nav_rows=nav[r['id']],
                            order_rows=orders[r['id']], signals=signals[r['id']],
                            quotes_error=quotes_error, fee_stat=fee_stats[r['id']]) for r in rows]


def get_bot_detail(db, bot_id: int, *, feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    return _read_bots(db, feed, _index_closes(feed), int(bot_id))[0]


def get_quant_overview(db, *, feed: market_feed.MarketFeed | None = None, capital: float | None = None) -> dict:
    """返回量化自动模拟总览：成熟策略体检卡、市场温度×本金推荐、用户所有策略舱实盘态与手动账户同场 PK 榜。

    一次快照按舱批量读取，信号和订单各取最近 60 条。
    """
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    ref_capital = 500_000.0 if capital is None else float(capital)
    if not math.isfinite(ref_capital) or ref_capital <= 0.0:
        raise ValueError("参考本金须为正的有限数字")

    strategies = _strategy_showcase_metrics(db, feed=feed)
    for card in strategies:
        card["plain_guide"] = _plain_guide_for(str(card["id"]))
    recommendations = build_quant_recommendations(strategies, reference_capital=ref_capital)
    core_satellite = build_core_satellite_overview(
        db, reference_capital=ref_capital, strategies=strategies, feed=feed
    )
    index_closes = _index_closes(feed)
    bots = _read_bots(db, feed, index_closes)

    manual = get_manual_performance(db, feed=feed, maintain=False)
    ms = manual["summary"]
    manual_curve = manual["equity_curve"]

    # 与收益曲线共用扣除外部资金变动的净值，避免把转出当作投资损失。
    m_peak = 1.0
    manual_max_dd = 0.0
    for pt in manual_curve:
        level = pt["performance_nav"]
        m_peak = max(m_peak, level)
        manual_max_dd = max(manual_max_dd, (1 - level / m_peak) * 100)
    if ms['marked_nav'] is not None:
        manual_max_dd = max(manual_max_dd, (1 - ms['marked_nav'] / m_peak) * 100)

    # 统一竞技榜（手动账户 + 全部自动策略舱 + 沪深300基准）
    manual_degraded = bool(ms.get("valuation_degraded"))
    # 资金清零后重新起算，不能把以前的成交费用计入新周期。
    manual_fee_row = db.execute("""
        SELECT COALESCE(SUM(fee), 0.0) FROM v2_orders o WHERE o.status = 'filled' AND NOT EXISTS (
          SELECT 1 FROM v2_position_events e WHERE e.code='' AND e.capital_after_cents=0
          AND (CASE WHEN o.fill_sequence IS NOT NULL THEN o.fill_sequence<=e.account_sequence
                    ELSE COALESCE(o.settled_at,o.submitted_at)<=e.occurred_at END))
    """).fetchone()
    manual_total_fees = round(float(manual_fee_row[0] or 0.0), 2) if manual_fee_row is not None else 0.0
    manual_live_dates = [str(p["price_date"]) for p in manual.get("positions", []) if p.get("valuation_status") == "live" and p.get("price_date")]
    manual_settled_date = manual_curve[-1]["date"] if manual_curve else None
    manual_settled_ret = manual_curve[-1]["account_return_pct"] if manual_curve else None
    arena_rows = [
        {
            "key": "manual",
            "name": "我的手动模拟账户",
            "kind": "manual",
            "category": "人工操盘",
            "status": "active",
            "initial_cash": ms["initial_cash"],
            "equity": ms["total_assets"],
            "total_return_pct": round((ms["marked_nav"] - 1) * 100, 2) if ms["marked_nav"] is not None else None,
            "unpriced": bool(ms.get("unpriced_position_codes")),
            "settled_date": manual_settled_date,
            "settled_equity": manual_curve[-1]["total_assets"] if manual_curve else None,
            "settled_return_pct": manual_settled_ret,
            "live_quote_date": max(manual_live_dates) if manual_live_dates else (manual["session"]["today"] if not manual.get("positions") else None),
            "total_fees": manual_total_fees,
            "first_day_fee": None,
            "first_trade_date": None,
            "max_drawdown_pct": round(manual_max_dd, 2),
            "position_ratio_pct": ms["position_ratio_pct"],
            "position_count": ms["position_count"],
            "valuation_status": "stale" if manual_degraded else "live",
            "valuation_degraded": manual_degraded,
            "valuation_date": None,
            "valuation_note": ms.get("valuation_note") or "",
            "missing_quote_codes": list(ms.get("stale_position_codes") or []),
            "confirmed_valuation": None,
        }
    ]
    for b in bots:
        arena_rows.append(
            {
                "key": f"bot:{b['id']}",
                "bot_id": b["id"],
                "name": b["name"],
                "kind": "bot",
                "execution_version": b["execution_version"],
                "category": b["category"],
                "status": b["status"],
                "started_date": b["started_date"],
                "initial_cash": b["initial_cash"],
                "equity": b["equity"],
                "total_return_pct": b["total_return_pct"],
                "settled_date": b["settled_date"],
                "settled_equity": b["settled_equity"],
                "settled_return_pct": b["settled_return_pct"],
                "live_quote_date": b["live_quote_date"],
                "total_fees": b["total_fees"],
                "first_day_fee": b["first_day_fee"],
                "first_trade_date": b["first_trade_date"],
                "max_drawdown_pct": b["max_drawdown_pct"],
                "position_ratio_pct": b["position_ratio_pct"],
                "position_count": b["position_count"],
                "valuation_status": b["valuation_status"],
                "valuation_degraded": b["valuation_degraded"],
                "valuation_date": b["valuation_date"],
                "valuation_note": b["valuation_note"],
                "missing_quote_codes": list(b["missing_quote_codes"]),
                "confirmed_valuation": b["confirmed_valuation"],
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
        row["period_start_date"] = all_days[0] if len(all_days) >= 2 else None
        row["period_end_date"] = all_days[-1] if len(all_days) >= 2 else None
        row["period_start_value"] = (
            round(float(levels[all_days[0]]), 4 if row["kind"] == "manual" else 2)
            if len(all_days) >= 2 and all_days[0] in levels
            else None
        )
        row["period_end_value"] = (
            round(float(levels[all_days[-1]]), 4 if row["kind"] == "manual" else 2)
            if len(all_days) >= 2 and all_days[-1] in levels
            else None
        )
        row["benchmark_return_pct"] = benchmark
        row["excess_return_pct"] = (
            round(period_ret - benchmark, 2) if period_ret is not None and benchmark is not None else None
        )
        if i < len(palette):
            series_list.append({"key": row["key"], "label": row["name"], "color": palette[i], "values": values})
    arena_rows.sort(
        key=lambda row: (
            row["period_return_pct"] is not None,
            row["period_return_pct"] if row["period_return_pct"] is not None else float("-inf"),
        ),
        reverse=True,
    )
    series_list.append({"key": "benchmark", "label": "沪深300指数（000300）", "color": "#8b98b0",
                        "dashed": True, "values": index_returns})

    res_panel = _load_research_panel(db, pool="hs300")
    research_pool_spans = {}
    research_etf_span = None
    if res_panel is not None:
        for pool in res_panel.available_pools:
            pool_panel = res_panel if pool == "hs300" else _load_research_panel(db, pool=pool)
            if pool_panel is not None and (span := _research_stock_span(pool_panel)) is not None:
                research_pool_spans[pool] = span
        etf_range = _research_etf_range(res_panel)
        if etf_range is not None:
            start, end = etf_range
            research_etf_span = {"start": res_panel.dates[start], "end": res_panel.dates[end - 1]}
    research_pools = list(research_pool_spans)
    archived_rows = db.execute(
        """
        SELECT id, name, strategy_id, pool, initial_cash, cash, archived_at, execution_version
        FROM v2_quant_bots
        WHERE archived_at IS NOT NULL
        ORDER BY archived_at DESC, id DESC
        LIMIT 20
        """
    ).fetchall()
    archived_bots = [
        {
            "id": int(r["id"]),
            "name": str(r["name"] or ""),
            "strategy_id": str(r["strategy_id"] or ""),
            "pool": str(r["pool"] or ""),
            "pool_label": POOL_LABELS.get(str(r["pool"] or ""), str(r["pool"] or "")),
            "initial_cash": round(float(r["initial_cash"] or 0.0), 2),
            "cash": round(float(r["cash"] or 0.0), 2),
            "archived_at": str(r["archived_at"] or ""),
            "execution_version": str(r["execution_version"] or "open-v2"),
        }
        for r in archived_rows
    ]
    return {
        "session": manual["session"],
        "pools": [{"id": k, "label": v} for k, v in POOL_LABELS.items() if k != "etf_core"],
        "research_pools": research_pools,
        "research_pool_spans": research_pool_spans,
        "research_etf_span": research_etf_span,
        "research_span": research_pool_spans.get("hs300"),
        "strategies": strategies,
        "recommendations": recommendations,
        "core_satellite": core_satellite,
        "bots": bots,
        "archived_bots": archived_bots,
        "arena": {
            "benchmark_code": SIMULATION_INDEX,
            "common_start_date": all_days[0] if len(all_days) >= 2 else None,
            "common_end_date": all_days[-1] if len(all_days) >= 2 else None,
            "leaderboard": arena_rows,
            "dates": all_days,
            "series": series_list,
        },
    }


def _copy_order_scope(db, owner: str | None = None) -> str:
    owner_tag = str(owner or "local")
    if db_backend.is_postgres_conn(db):
        return f"pg:{db.dsn}:{db.current_schema}:{owner_tag}"
    row = db.execute("SELECT file FROM pragma_database_list WHERE name = 'main'").fetchone()
    main_file = str(row[0] or "") if row is not None else ""
    if main_file:
        return f"sqlite:{Path(main_file).resolve()}:{owner_tag}"
    return f"sqlite-mem:{id(db)}:{owner_tag}"


def _prune_copy_preview_store_locked(now_m: float) -> None:
    stale_keys = []
    for k, rec in _COPY_PREVIEW_STORE.items():
        state = rec.get("state")
        if state == "in_flight":
            continue
        if state == "committed":
            if now_m - float(rec.get("committed_mono", 0.0)) > COPY_REPLAY_RETENTION_SECONDS:
                stale_keys.append(k)
        elif now_m > float(rec.get("expires_mono", 0.0)):
            stale_keys.append(k)
    for k in stale_keys:
        _COPY_PREVIEW_STORE.pop(k, None)
    while len(_COPY_PREVIEW_STORE) >= _COPY_PREVIEW_MAX:
        evict = next((k for k, r in _COPY_PREVIEW_STORE.items() if r.get("state") != "in_flight"), None)
        if evict is None:
            break
        _COPY_PREVIEW_STORE.pop(evict, None)


def _parse_positive_int_qty(raw_qty) -> int:
    """严格解析正整数委托股数，拒绝布尔值、小数或非整数字符串（绝不静默截断）。"""
    if isinstance(raw_qty, str) and raw_qty.strip().isdigit():
        raw_qty = int(raw_qty.strip())
    if type(raw_qty) is not int:
        raise ValueError("委托数量须为正整数")
    if raw_qty <= 0 or raw_qty > 100_000_000:
        raise ValueError("委托数量须为 1 至 1 亿之间的正整数")
    return raw_qty


def _parse_copy_payload(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("跟单参数须为对象")
    canon = market_feed.normalize_symbol(str(payload.get("code", "")))
    side = str(payload.get("side") or "buy").strip().lower()
    if side not in ("buy", "sell"):
        raise ValueError("抄单方向须为 buy 或 sell")
    strategy_name = str(payload.get("strategy_name") or "量化策略").strip()[:40] or "量化策略"
    source_kind = str(payload.get("source_kind") or "").strip().lower()
    if source_kind not in ("", "backtest", "bot", "signal"):
        source_kind = ""
    source_label = str(payload.get("source_label") or strategy_name).strip()[:60] or strategy_name
    raw_sdate = str(payload.get("source_date") or "").strip()[:16]
    source_date = raw_sdate or None

    reference_capital: float | None = None
    raw_ref_cap = payload.get("reference_capital")
    if raw_ref_cap not in (None, ""):
        if isinstance(raw_ref_cap, bool):
            raise ValueError("来源参考本金须为正数")
        try:
            rc_val = float(raw_ref_cap)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("来源参考本金须为正数") from exc
        if not math.isfinite(rc_val) or rc_val <= 0.0:
            raise ValueError("来源参考本金须为正数")
        reference_capital = round(rc_val, 2)

    raw_qty = payload.get("quantity")
    if raw_qty is not None and raw_qty != "":
        qty = _parse_positive_int_qty(raw_qty)
        return {
            "code": canon,
            "side": side,
            "strategy_name": strategy_name,
            "source_kind": source_kind,
            "source_label": source_label,
            "source_date": source_date,
            "reference_capital": reference_capital,
            "sizing_mode": "quantity",
            "quantity": qty,
            "weight_pct": None,
        }

    weight_pct: float | None = None
    if side == "buy":
        # 仅省略参数时使用原有默认值。缺失估值产生的显式空权重不能触发委托。
        raw_w = payload.get("weight_pct", 18.0)
        if isinstance(raw_w, bool):
            raise ValueError("目标仓位权重须为有效数字")
        try:
            weight_pct = float(raw_w)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("目标仓位权重须为有效数字") from exc
        if not math.isfinite(weight_pct) or weight_pct <= 0.0:
            raise ValueError("目标仓位权重须为大于 0 的有限数字")

    return {
        "code": canon,
        "side": side,
        "strategy_name": strategy_name,
        "source_kind": source_kind,
        "source_label": source_label,
        "source_date": source_date,
        "reference_capital": reference_capital,
        "sizing_mode": "weight",
        "quantity": None,
        "weight_pct": weight_pct,
    }


def _copy_quote_current(db, trade_date: str, now: datetime) -> bool:
    """开盘后须有当日价。开盘前和休市日可用最近交易日，不跨已知开市日。"""
    today = now.astimezone(SHANGHAI)
    if not _valid_stamp(trade_date) or trade_date > today.date().isoformat():
        return False
    if trade_date == today.date().isoformat():
        return True
    start = today.date() - timedelta(days=30)
    if trade_date < start.isoformat():
        return False
    calendar = workbench_v2._load_db_calendar_state(db, start.isoformat())
    for offset in range(0 if today.strftime("%H:%M") >= "09:30" else 1, 31):
        d = today.date() - timedelta(days=offset)
        opened, known = workbench_v2._classify_calendar_day(d, *calendar)
        if not known:
            return False
        if opened:
            return d.isoformat() == trade_date
    return False


def _compute_copy_preview(db, parsed: dict, *, feed: market_feed.MarketFeed,
                          confirming: bool = False) -> tuple[dict, dict]:
    """预览只读。本人确认时先按手动盘规则核对已在途的订单和除权，快照改变则不跟单。"""
    canon = parsed["code"]
    side = parsed["side"]
    sizing_mode = parsed["sizing_mode"]
    digits = 3 if market_feed.is_etf_code(canon) else 2
    min_lot = 200 if canon.startswith(("sh.688", "sh.689")) else 100
    lot_step = 1 if canon.startswith(("sh.688", "sh.689", "bj.")) else 100

    acc = workbench_v2.get_account_overview(
        db,
        feed=feed,
        include_history=False,
        persist_equity=False,
        persist_marks=False,
        reconcile_and_match=confirming,
    )
    detail = feed.stock_detail(canon)
    name = str(detail.get("name") or canon)
    raw_px_obj = detail.get("price")
    has_valid_price = workbench_v2._usable_quote(detail) and not detail.get("price_backfilled")
    raw_px = float(raw_px_obj) if has_valid_price else None
    ref_price = round(raw_px, digits) if raw_px is not None else None

    trade_date = str(detail.get("trade_date") or "")
    sess = market_feed.session_info(feed._now(), latest_trade_date=trade_date)
    is_trading = bool(sess["is_trading_hours"])
    has_offhours_buffer = not is_trading
    buffer_mult = 1.02 if has_offhours_buffer else 1.0

    s_acc = acc["summary"]
    available_cash = round(float(s_acc["available_cash"]), 2)
    frozen_cash = round(float(s_acc["frozen_cash"]), 2)
    total_assets = round(float(s_acc["total_assets"]), 2)
    target_val_degraded = bool(s_acc.get("valuation_degraded"))
    stale_codes = list(s_acc.get("stale_position_codes") or [])

    existing_pos = next((p for p in acc["positions"] if p["code"] == canon), None)
    existing_qty = int(existing_pos["quantity"]) if existing_pos is not None else 0
    existing_sellable = int(existing_pos["sellable_qty"]) if existing_pos is not None else 0
    existing_mv = round(float(existing_pos["market_value"]), 2) if existing_pos is not None else 0.0
    existing_weight_pct = (
        round(existing_mv / total_assets * 100.0, 1)
        if (existing_pos is not None and not target_val_degraded and total_assets > 0.0)
        else None
    )

    raw_weight_pct: float | None = None
    effective_weight_pct: float | None = None
    weight_adjusted = "none"
    weight_adjust_note = ""
    if sizing_mode == "weight" and side == "buy":
        raw_w = float(parsed["weight_pct"])
        raw_weight_pct = round(raw_w, 1)
        clamped_w = max(5.0, min(50.0, raw_w))
        effective_weight_pct = round(clamped_w, 1)
        if raw_w < 5.0 - 1e-9:
            weight_adjusted = "raised_to_min"
            weight_adjust_note = f"来源权重 {raw_weight_pct:.1f}% 低于单笔比例跟单下限 5.0%，已按 5.0% 放大计算"
        elif raw_w > 50.0 + 1e-9:
            weight_adjusted = "capped_to_max"
            weight_adjust_note = f"来源权重 {raw_weight_pct:.1f}% 高于单笔比例跟单上限 50.0%，已按 50.0% 截断计算"

    can_submit = True
    block_code: str | None = None
    block_reason: str | None = None
    qty: int | None = None
    est_amount: float | None = None
    est_fee: float | None = None
    est_total_cost: float | None = None
    est_net_proceeds: float | None = None
    frozen_cash_required: float | None = None

    def _buy_costs(n_shares: int, px_val: float) -> tuple[float, float, float]:
        amt = round(px_val * n_shares, 2)
        fee = workbench_v2.ledger_fee(canon, "buy", amt, sess["today"])
        f_amt = round(px_val * buffer_mult * n_shares, 2)
        f_fee = workbench_v2.ledger_fee(canon, "buy", f_amt, sess["today"])
        return amt, fee, round(f_amt + f_fee, 2)

    if not has_valid_price or raw_px is None:
        can_submit = False
        block_code = "missing_quote"
        block_reason = f"{name} 当前暂无有效报价，无法试算或提交模拟委托"
    elif not _copy_quote_current(db, trade_date, feed._now()):
        can_submit = False
        block_code = "stale_quote"
        block_reason = f"{name} 的报价日期缺失或过旧，请等待行情更新后再试算"
    elif detail.get("tradable") is not True:
        can_submit = False
        block_code = "suspended"
        block_reason = f"{name} 暂无可交易的报价，可能停牌或仍未成交，请核对后再试"
    elif sizing_mode == "weight" and side == "buy":
        if target_val_degraded or total_assets <= 0.0:
            can_submit = False
            block_code = "target_valuation_degraded"
            if target_val_degraded:
                miss_txt = "、".join(stale_codes[:4]) + (" 等" if len(stale_codes) > 4 else "")
                block_reason = (
                    f"目标手动模拟账户估值暂缺（{miss_txt}），总资产含历史/成本估算，已禁用按比例跟单；"
                    "请待报价恢复后重试，或前往手动模拟页按明确股数下单。"
                )
            else:
                block_reason = "目标手动模拟账户总资产为 0，已禁用按比例跟单。"
        else:
            weight_frac = max(0.05, min(0.5, float(parsed["weight_pct"]) / 100.0))
            weight_budget = round(total_assets * weight_frac, 2)
            cash_budget = round(available_cash * 0.95, 2)
            budget = min(cash_budget, weight_budget)
            calc_qty = _round_buy_qty(canon, budget, raw_px)
            # 若休市 2% 冻结缓冲叠加税费刚好超出可用现金，按最小交易步进向下收敛，避免试算通过但下单拒单。
            while calc_qty >= min_lot:
                _, _, f_need = _buy_costs(calc_qty, raw_px)
                if f_need <= available_cash + 1e-6:
                    break
                calc_qty -= lot_step
            if calc_qty < min_lot:
                can_submit = False
                _, _, min_lot_freeze = _buy_costs(min_lot, raw_px)
                if available_cash + 1e-6 >= min_lot_freeze and weight_budget < min_lot_freeze:
                    block_code = "weight_below_min_lot"
                    block_reason = (
                        f"按策略 {weight_frac * 100:.1f}% 权重分配预算约 ¥{weight_budget:,.2f}，"
                        f"不足买入 1 手 {name}（{min_lot} 股需冻结约 ¥{min_lot_freeze:,.2f}，"
                        f"当前可用现金 ¥{available_cash:,.2f}）；可调高手动账户本金，或前往个股看盘页按整手手动下单。"
                    )
                elif available_cash + 1e-6 >= min_lot_freeze:
                    block_code = "insufficient_cash"
                    block_reason = (
                        f"按单笔 95% 现金安全上限折算（约 ¥{cash_budget:,.2f}）不足买入 1 手 {name}"
                        f"（{min_lot} 股需冻结约 ¥{min_lot_freeze:,.2f}，当前可用现金 ¥{available_cash:,.2f}）"
                    )
                else:
                    block_code = "insufficient_cash"
                    block_reason = (
                        f"手动模拟账户可用现金不足买入 1 手（{min_lot} 股需约 ¥{min_lot_freeze:,.2f}，"
                        f"当前可用 ¥{available_cash:,.2f}）{name}"
                    )
            else:
                qty = calc_qty
    elif sizing_mode == "weight" and side == "sell":
        if existing_sellable <= 0:
            can_submit = False
            block_code = "insufficient_shares"
            block_reason = f"手动模拟账户当前无可卖持仓 {name}"
        else:
            qty = existing_sellable
    else:
        req_qty = int(parsed["quantity"])
        try:
            workbench_v2.validate_order_quantity(canon, side, req_qty, sellable_qty=existing_sellable)
        except ValueError as exc:
            can_submit = False
            block_code = "invalid_quantity"
            block_reason = str(exc)
        else:
            qty = req_qty
            if side == "buy":
                _, _, f_need = _buy_costs(qty, raw_px)
                if f_need > available_cash + 1e-6:
                    can_submit = False
                    block_code = "insufficient_cash"
                    block_reason = (
                        f"可用资金不足：预计需冻结 {f_need:,.2f} 元（含预估税费），当前可用 {available_cash:,.2f} 元"
                    )

    if can_submit and qty is not None and raw_px is not None:
        if side == "buy":
            est_amount, est_fee, frozen_cash_required = _buy_costs(qty, raw_px)
            est_total_cost = round(est_amount + est_fee, 2)
        else:
            est_amount = round(raw_px * qty, 2)
            est_fee = workbench_v2.ledger_fee(canon, "sell", est_amount, sess["today"])
            frozen_cash_required = 0.0
            est_net_proceeds = round(est_amount - est_fee, 2)

    actual_order_weight_pct = (
        round(est_amount / total_assets * 100.0, 1)
        if (est_amount is not None and not target_val_degraded and total_assets > 0.0)
        else None
    )
    projected_total_qty = (
        (existing_qty + qty if side == "buy" else max(0, existing_qty - qty))
        if qty is not None
        else existing_qty
    )
    projected_total_weight_pct = (
        round((existing_mv + est_amount) / total_assets * 100.0, 1)
        if (side == "buy" and est_amount is not None and not target_val_degraded and total_assets > 0.0)
        else None
    )
    available_cash_after = (
        round(available_cash - frozen_cash_required, 2)
        if (side == "buy" and frozen_cash_required is not None)
        else available_cash
    )

    warnings: list[str] = []
    if acc["positions"] or s_acc["pending_count"] or s_acc["conditional_active_count"]:
        warnings.append("试算不处理旧委托。确认时会先核对手动盘已有订单与分红送转，若资金或持仓变化，请重新试算。")
    if weight_adjust_note:
        warnings.append(weight_adjust_note)
    if side == "buy" and existing_qty > 0:
        if qty is not None:
            w_before_txt = f"，原占 {existing_weight_pct:.1f}%" if existing_weight_pct is not None else ""
            w_after_txt = f"（约占 {projected_total_weight_pct:.1f}%）" if projected_total_weight_pct is not None else ""
            warnings.append(
                f"手动模拟盘已持有 {name} {existing_qty} 股（约 {existing_mv:,.2f} 元{w_before_txt}），"
                f"本次为新增买入 {qty} 股，成交后合计 {projected_total_qty} 股{w_after_txt}。"
            )
        else:
            warnings.append(f"手动模拟盘当前已持有 {name} {existing_qty} 股（约 {existing_mv:,.2f} 元）。")
    ref_cap = parsed["reference_capital"]
    if ref_cap is not None and abs(ref_cap - total_assets) >= 1.0:
        warnings.append(
            f"下单金额按手动模拟盘总资产（¥{total_assets:,.2f}）与可用现金另算，不受来源本金（¥{ref_cap:,.2f}）约束。"
        )
    if can_submit:
        if has_offhours_buffer and side == "buy" and frozen_cash_required is not None:
            warnings.append(
                f"当前已休市（非连续竞价时段），确认后将作为次日开盘市价单预埋提交，按参考价上浮 2% 预留冻结 ¥{frozen_cash_required:,.2f}。"
            )
        elif is_trading:
            warnings.append("当前为连续竞价时段，确认后可能按实时盘口立即模拟成交（A 股当日买入 T+1 次日可卖）。")

    preview = {
        "can_submit": can_submit,
        "block_code": block_code,
        "block_reason": block_reason,
        "code": canon,
        "name": name,
        "side": side,
        "side_label": "买入" if side == "buy" else "卖出",
        "order_type": "market",
        "order_type_label": "市价单",
        "sizing_mode": sizing_mode,
        "source": {
            "kind": parsed["source_kind"] or "signal",
            "label": parsed["source_label"],
            "strategy_name": parsed["strategy_name"],
            "date": parsed["source_date"],
            "reference_capital": ref_cap,
        },
        "target_account": {
            "name": "我的手动模拟账户",
            "available_cash": available_cash,
            "frozen_cash": frozen_cash,
            "total_assets": total_assets,
            "valuation_degraded": target_val_degraded,
            "stale_position_codes": stale_codes,
            "valuation_note": str(s_acc.get("valuation_note") or ""),
        },
        "existing_position": {
            "quantity": existing_qty,
            "sellable_qty": existing_sellable,
            "market_value": existing_mv,
            "weight_pct": existing_weight_pct,
        },
        "raw_weight_pct": raw_weight_pct,
        "effective_weight_pct": effective_weight_pct,
        "weight_adjusted": weight_adjusted,
        "weight_adjust_note": weight_adjust_note,
        "actual_order_weight_pct": actual_order_weight_pct,
        "projected_total_quantity": projected_total_qty,
        "projected_total_weight_pct": projected_total_weight_pct,
        "min_lot": min_lot,
        "quantity": qty,
        "ref_price": ref_price,
        "price_digits": digits,
        "quote_trade_date": trade_date,
        "is_trading_hours": is_trading,
        "has_offhours_buffer": has_offhours_buffer,
        "estimated_amount": est_amount,
        "estimated_fee": est_fee,
        "estimated_total_cost": est_total_cost,
        "estimated_net_proceeds": est_net_proceeds,
        "frozen_cash_required": frozen_cash_required,
        "available_cash_after": available_cash_after,
        "warnings": warnings,
    }
    snapshot = {
        "raw_price": round(raw_px, 6) if raw_px is not None else None,
        "ref_price": ref_price,
        "quote_trade_date": trade_date,
        "is_trading_hours": is_trading,
        "available_cash": available_cash,
        "frozen_cash": frozen_cash,
        "total_assets": total_assets,
        "target_val_degraded": target_val_degraded,
        "existing_qty": existing_qty,
        "existing_sellable": existing_sellable,
        "quantity": qty,
        "estimated_amount": est_amount,
        "estimated_fee": est_fee,
        "frozen_cash_required": frozen_cash_required,
    }
    return preview, snapshot


def _copy_price_within_intraday_tolerance(old: dict, new: dict) -> bool:
    if not (old.get("is_trading_hours") and new.get("is_trading_hours")):
        return False
    old_px, new_px = old.get("raw_price"), new.get("raw_price")
    if old_px is None or new_px is None or old_px <= 0 or new_px <= 0:
        return False
    return abs(new_px - old_px) / old_px <= workbench_v2.COPY_INTRADAY_PRICE_TOLERANCE


def _describe_copy_snapshot_diff(
    old: dict,
    new: dict,
    digits: int,
    *,
    side: str = "buy",
    canon: str | None = None,
    today: str | None = None,
) -> str:
    diffs: list[str] = []
    intraday_both = bool(old.get("is_trading_hours") and new.get("is_trading_hours"))
    if old["quote_trade_date"] != new["quote_trade_date"]:
        diffs.append("报价日期已切换")
    price_ok = old["raw_price"] == new["raw_price"] or _copy_price_within_intraday_tolerance(old, new)
    if not price_ok:
        fmt = f".{digits}f"
        o_px = f"{old['ref_price']:{fmt}}" if old["ref_price"] is not None else "—"
        n_px = f"{new['ref_price']:{fmt}}" if new["ref_price"] is not None else "—"
        diffs.append(f"参考价由 {o_px} 变为 {n_px}")
    if old["available_cash"] != new["available_cash"]:
        diffs.append(f"手动盘可用现金由 ¥{old['available_cash']:,.2f} 变为 ¥{new['available_cash']:,.2f}")
    elif old["frozen_cash"] != new["frozen_cash"]:
        diffs.append(f"手动盘挂单冻结资金由 ¥{old['frozen_cash']:,.2f} 变为 ¥{new['frozen_cash']:,.2f}")
    elif old["total_assets"] != new["total_assets"]:
        ta_ok = (
            intraday_both
            and old["total_assets"] > 0
            and abs(new["total_assets"] - old["total_assets"]) / old["total_assets"]
            <= workbench_v2.COPY_INTRADAY_PRICE_TOLERANCE
        )
        if not ta_ok:
            diffs.append(f"手动盘总资产由 ¥{old['total_assets']:,.2f} 变为 ¥{new['total_assets']:,.2f}")
    if old["is_trading_hours"] != new["is_trading_hours"]:
        diffs.append("交易时段已切换")
    if old["existing_qty"] != new["existing_qty"] or old["existing_sellable"] != new["existing_sellable"]:
        diffs.append(f"同股持仓由 {old['existing_qty']} 股变为 {new['existing_qty']} 股")
    if intraday_both and price_ok and not diffs:
        # 盘中微幅跳动允许继续按用户确认的股数成交，但仍必须保证按最新价计算不超可用现金。
        if side == "buy" and old["quantity"] is not None and new["raw_price"] is not None and canon and today:
            est_amt = round(float(new["raw_price"]) * int(old["quantity"]), 2)
            est_fee = workbench_v2.ledger_fee(canon, "buy", est_amt, today)
            need = round(est_amt + est_fee, 2)
            if need > float(new["available_cash"]) + 1e-6:
                diffs.append(f"最新价买入原确认 {old['quantity']} 股需 ¥{need:,.2f}，已超出可用现金")
    else:
        if old["quantity"] != new["quantity"]:
            diffs.append(f"预计股数由 {old['quantity']} 股变为 {new['quantity']} 股")
        elif old["estimated_amount"] != new["estimated_amount"] or old["estimated_fee"] != new["estimated_fee"] or old["frozen_cash_required"] != new["frozen_cash_required"]:
            diffs.append("预计金额或费用已变化")
    return "、".join(diffs)


def preview_copy_signal_to_manual(
    db,
    payload: dict,
    *,
    feed: market_feed.MarketFeed | None = None,
    owner: str | None = None,
) -> dict:
    """统一无副作用跟单试算：供回测结果与策略舱持仓共用，签发短时确认令牌（绝不写库）。"""
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    parsed = _parse_copy_payload(payload)
    preview, snapshot = _compute_copy_preview(db, parsed, feed=feed)

    confirm_token: str | None = None
    expires_in: int | None = None
    if preview["can_submit"]:
        scope = _copy_order_scope(db, owner)
        now_m = time.monotonic()
        now_feed_ts = feed._now().timestamp()
        ttl = float(COPY_PREVIEW_TTL_SECONDS)
        confirm_token = secrets.token_urlsafe(24)
        with _COPY_PREVIEW_LOCK:
            _prune_copy_preview_store_locked(now_m)
            _COPY_PREVIEW_STORE[(scope, confirm_token)] = {
                "state": "pending",
                "parsed": dict(parsed),
                "snapshot": snapshot,
                "digits": preview["price_digits"],
                "created_mono": now_m,
                "expires_mono": now_m + ttl,
                "created_feed_ts": now_feed_ts,
                "ttl": ttl,
                "flight": None,
                "result": None,
                "committed_mono": 0.0,
            }
        expires_in = int(ttl)

    return dict(preview, confirm_token=confirm_token, expires_in_seconds=expires_in)


def copy_signal_to_manual(
    db,
    payload: dict,
    *,
    feed: market_feed.MarketFeed | None = None,
    owner: str | None = None,
) -> dict:
    """将量化策略或自动策略舱的推荐标的/持仓跟单至用户的手动模拟账户。

    - 带 confirm_token 时执行严格试算一致性校验（过期、报价/资金/估值变动拒绝下单）与重放幂等保护；
    - 不带 confirm_token 时保留旧手动接口合法契约，但统一受目标估值缺失禁比例跟单约束。
    """
    feed = feed or market_feed.default_feed()
    workbench_v2.ensure_v2_schema(db, feed=feed)
    if not isinstance(payload, dict):
        raise ValueError("跟单参数须为对象")

    scope = _copy_order_scope(db, owner)
    raw_token = payload.get("confirm_token")
    if "confirm_token" in payload:
        if not isinstance(raw_token, str) or not raw_token.strip():
            raise CopyOrderStaleError("无效的跟单确认凭证，请重新试算后再确认", reason_code="expired")
        token = raw_token.strip()
        now_m = time.monotonic()
        now_feed_ts = feed._now().timestamp()
        wait_flight: _PanelFlight | None = None
        rec: dict | None = None
        with _COPY_PREVIEW_LOCK:
            _prune_copy_preview_store_locked(now_m)
            rec = _COPY_PREVIEW_STORE.get((scope, token))
            if rec is None:
                raise CopyOrderStaleError("本次跟单试算已过期或不存在，请重新试算并复核后再确认", reason_code="expired")
            state = rec["state"]
            # 防止调用方将令牌错配到不同标的、方向或显式数量/权重。
            if payload.get("code") not in (None, ""):
                if market_feed.normalize_symbol(str(payload["code"])) != rec["parsed"]["code"]:
                    raise ValueError("确认标的与试算记录不一致，请重新试算")
            if payload.get("side") not in (None, ""):
                if str(payload["side"]).strip().lower() != rec["parsed"]["side"]:
                    raise ValueError("确认方向与试算记录不一致，请重新试算")
            if payload.get("quantity") not in (None, ""):
                if rec["parsed"]["sizing_mode"] != "quantity" or _parse_positive_int_qty(payload["quantity"]) != rec["parsed"]["quantity"]:
                    raise ValueError("确认股数与试算记录不一致，请重新试算")
            if payload.get("weight_pct") not in (None, ""):
                raw_w_chk = payload["weight_pct"]
                if isinstance(raw_w_chk, bool):
                    raise ValueError("确认权重与试算记录不一致，请重新试算")
                try:
                    w_chk = float(raw_w_chk)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError("确认权重与试算记录不一致，请重新试算") from exc
                if (
                    rec["parsed"]["sizing_mode"] != "weight"
                    or rec["parsed"]["weight_pct"] is None
                    or not math.isfinite(w_chk)
                    or abs(w_chk - float(rec["parsed"]["weight_pct"])) > 1e-6
                ):
                    raise ValueError("确认权重与试算记录不一致，请重新试算")
            if state == "committed":
                replayed_res = copy.deepcopy(rec["result"])
                replayed_res["replayed"] = True
                return replayed_res
            if state == "in_flight":
                wait_flight = rec["flight"]
            elif state != "pending":
                raise CopyOrderStaleError("本次跟单试算已失效，请重新试算并复核后再确认", reason_code="expired")
            else:
                if now_m > rec["expires_mono"] or (now_feed_ts - rec["created_feed_ts"]) > rec["ttl"]:
                    rec["state"] = "expired"
                    raise CopyOrderStaleError("本次跟单试算已过期，请重新试算并复核后再确认", reason_code="expired")
                flight = _PanelFlight()
                rec["state"] = "in_flight"
                rec["flight"] = flight

        if wait_flight is not None:
            wait_flight.event.wait()
            with _COPY_PREVIEW_LOCK:
                if rec["state"] == "committed":
                    replayed_res = copy.deepcopy(rec["result"])
                    replayed_res["replayed"] = True
                    return replayed_res
                err = wait_flight.error
            if err is not None:
                raise err
            raise CopyOrderStaleError("本次跟单试算已失效，请重新试算并复核后再确认", reason_code="expired")

        assert rec is not None
        flight = rec["flight"]
        assert flight is not None
        parsed = rec["parsed"]
        snap = rec["snapshot"]
        try:
            fresh_preview, fresh_snap = _compute_copy_preview(db, parsed, feed=feed, confirming=True)
            if not fresh_preview["can_submit"]:
                rc = "valuation_degraded" if fresh_preview["block_code"] == "target_valuation_degraded" else "changed"
                raise CopyOrderStaleError(
                    fresh_preview["block_reason"] or "账户估值或报价状态已变动，请重新试算复核",
                    reason_code=rc,
                )
            diff_text = _describe_copy_snapshot_diff(
                snap,
                fresh_snap,
                rec["digits"],
                side=parsed["side"],
                canon=parsed["code"],
                today=fresh_snap["quote_trade_date"],
            )
            if diff_text:
                raise CopyOrderStaleError(
                    f"确认期间{diff_text}，已中止本次下单，请按最新试算复核后再确认",
                    reason_code="changed",
                )
            try:
                res = workbench_v2.submit_order(
                    db,
                    {
                        "code": parsed["code"],
                        "side": parsed["side"],
                        "order_type": "market",
                        "quantity": int(snap["quantity"]),
                        "note": f"一键跟单 · {parsed['strategy_name']}",
                    },
                    feed=feed, confirmed_copy=snap,
                )
            except ValueError as exc:
                if str(exc).startswith("跟单确认期间"):
                    raise CopyOrderStaleError(str(exc), reason_code="changed") from None
                raise
            final_res = dict(res, replayed=False)
        except BaseException as exc:
            with _COPY_PREVIEW_LOCK:
                rec["state"] = "invalidated"
                flight.error = exc
                flight.event.set()
            raise
        with _COPY_PREVIEW_LOCK:
            rec["state"] = "committed"
            rec["result"] = copy.deepcopy(final_res)
            rec["committed_mono"] = time.monotonic()
            flight.value = rec["result"]
            flight.event.set()
        return copy.deepcopy(final_res)

    # 旧接口兼容路径（无 confirm_token），统一复用试算风控（含目标估值缺失禁比例跟单）。
    parsed = _parse_copy_payload(payload)
    preview, _ = _compute_copy_preview(db, parsed, feed=feed)
    if not preview["can_submit"] or preview["quantity"] is None:
        raise ValueError(preview["block_reason"] or "当前不满足模拟跟单条件")
    return workbench_v2.submit_order(
        db,
        {
            "code": parsed["code"],
            "side": parsed["side"],
            "order_type": "market",
            "quantity": int(preview["quantity"]),
            "note": f"一键跟单 · {parsed['strategy_name']}",
        },
        feed=feed,
    )


def sync_all_active_bots_for_db(db, *, feed: market_feed.MarketFeed | None = None) -> int:
    """推进当前连接可见 Schema 下的全部运行中自动策略舱，返回同步数量。"""
    feed = feed or market_feed.default_feed()
    if not db_backend.has_table(db, "v2_quant_bots", current_schema_only=True):
        return 0
    workbench_v2.ensure_v2_schema(db, feed=feed)
    rows = db.execute("SELECT id FROM v2_quant_bots WHERE status='active' AND execution_version='open-v2' AND archived_at IS NULL ORDER BY id ASC").fetchall()
    count = 0
    for r in rows:
        result = sync_bot(db, int(r["id"]), force_rebalance=False, feed=feed)
        if not result['pending_close_date']:
            count += 1
    return count


def run_scheduled_sync_all_users(db_target, *, feed: market_feed.MarketFeed | None = None) -> dict[str, int]:
    """盘后后台定时任务：遍历全部用户独立 Schema，隔离单舱/单用户异常，自动推进所有运行中的量化策略舱。"""
    import scheduler_health
    feed = market_feed.default_feed() if feed is None else feed
    synced = 0
    failed = 0
    calendar_unconfirmed = 0

    def _sync_schema_isolated(conn, label: str) -> None:
        nonlocal synced, failed, calendar_unconfirmed
        if not db_backend.has_table(conn, "v2_quant_bots", current_schema_only=True):
            return
        workbench_v2.ensure_v2_schema(conn, feed=feed)
        rows = conn.execute("SELECT id FROM v2_quant_bots WHERE status='active' AND execution_version='open-v2' AND archived_at IS NULL ORDER BY id ASC").fetchall()
        now_stamp = _now_iso(feed)
        _is_open_d, is_cal_conf = workbench_v2._is_exchange_trading_day(conn, now_stamp[:10], feed=feed)
        if not is_cal_conf:
            calendar_unconfirmed += 1
            if rows:
                scheduler_health.record(
                    conn,
                    'strategy',
                    now_stamp,
                    len(rows),
                    0,
                    f'{now_stamp[:10]} 交易所日历待确认，暂缓策略同步',
                )
            return
        synced_before = synced
        for r in rows:
            bid = int(r["id"])
            try:
                result = sync_bot(conn, bid, force_rebalance=False, feed=feed)
                if result.get('pending_close_date'):
                    # 后台仅在全部完成后停止当天的重试。
                    failed += 1
                else:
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
        valid = synced - synced_before
        reason = f'{len(rows) - valid} 个策略舱同步失败或待结算' if valid < len(rows) else ''
        scheduler_health.record(conn, 'strategy', _now_iso(feed), len(rows), valid, reason)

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
    out = {"synced": synced, "failed": failed}
    if calendar_unconfirmed:
        out["calendar_unconfirmed"] = calendar_unconfirmed
    return out
