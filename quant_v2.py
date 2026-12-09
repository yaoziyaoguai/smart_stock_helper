"""观市 2.0 多维量化评分、技术指标、买卖参考点位与轻量回测引擎。"""
from __future__ import annotations

from itertools import repeat
import math
import operator

MODES = ("swing", "trend")

RATING_META = {
    "strong_bull": {"label": "强势看多", "tone": "bull"},
    "pullback_watch": {"label": "回踩关注", "tone": "watch"},
    "neutral": {"label": "中性观望", "tone": "neutral"},
    "avoid": {"label": "破位回避", "tone": "bear"},
}

_GET_OPEN = operator.itemgetter("open")
_GET_CLOSE = operator.itemgetter("close")
_GET_HIGH = operator.itemgetter("high")
_GET_LOW = operator.itemgetter("low")
_MUL = operator.mul
_SUB = operator.sub
_TRUEDIV = operator.truediv


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return low if value < low else (high if value > high else value)


def _round2(value: float | None) -> float | None:
    if value is None:
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return round(f, 2)


def _round_vec(vals: list[float], scale: float, ndigits: int):
    # 利用 IEEE-754 单参 round(x * scale) / scale 在 C 层批量舍入；贴近 .5 边界时回退精确十进制 round 保证结果完全一致
    scaled = list(map(_MUL, vals, repeat(scale)))
    rounded = list(map(round, scaled))
    if max(map(abs, map(_SUB, scaled, rounded))) < 0.49999:
        return map(_TRUEDIV, rounded, repeat(scale))
    return [k / scale if -0.49999 < s - k < 0.49999 else round(v, ndigits) for v, s, k in zip(vals, scaled, rounded)]


def _prep_2dp(vals: list[float]):
    cand = list(map(_TRUEDIV, map(round, map(_MUL, vals, repeat(100.0))), repeat(100.0)))
    return vals if cand == vals else _round_vec(vals, 100.0, 2)


def _enrich_bars_nonfinite(
    raw_bars: list[dict],
    opens: list[float],
    closes: list[float],
    highs: list[float],
    lows: list[float],
) -> list[dict]:
    out: list[dict] = []
    ema12 = 0.0
    ema26 = 0.0
    dea = 0.0
    k_val = 50.0
    d_val = 50.0
    avg_gain = 0.0
    avg_loss = 0.0
    atr = 0.0

    for idx, bar in enumerate(raw_bars):
        close = closes[idx]
        high = highs[idx]
        low = lows[idx]
        open_p = opens[idx]
        prev_c = closes[idx - 1] if idx > 0 else close

        ma5 = sum(closes[idx - 4 : idx + 1]) / 5.0 if idx >= 4 else None
        ma10 = sum(closes[idx - 9 : idx + 1]) / 10.0 if idx >= 9 else None
        ma20 = sum(closes[idx - 19 : idx + 1]) / 20.0 if idx >= 19 else None
        ma60 = sum(closes[idx - 59 : idx + 1]) / 60.0 if idx >= 59 else None

        if idx == 0:
            ema12 = close
            ema26 = close
            dif = 0.0
            dea = 0.0
        else:
            ema12 = ema12 * (11.0 / 13.0) + close * (2.0 / 13.0)
            ema26 = ema26 * (25.0 / 27.0) + close * (2.0 / 27.0)
            dif = ema12 - ema26
            dea = dea * (8.0 / 10.0) + dif * (2.0 / 10.0)
        macd_hist = (dif - dea) * 2.0

        win_start = 0 if idx < 8 else idx - 8
        low9 = min(lows[win_start : idx + 1])
        high9 = max(highs[win_start : idx + 1])
        rsv = 50.0 if high9 <= low9 else (close - low9) / (high9 - low9) * 100.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
        j_val = 3.0 * k_val - 2.0 * d_val

        delta = close - prev_c
        gain = delta if delta > 0.0 else 0.0
        loss = -delta if delta < 0.0 else 0.0
        if idx == 0:
            rsi14 = 50.0
        elif idx < 14:
            avg_gain = (avg_gain * (idx - 1) + gain) / idx
            avg_loss = (avg_loss * (idx - 1) + loss) / idx
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsi14 = 100.0 - (100.0 / (1.0 + rs))
        else:
            avg_gain = (avg_gain * 13.0 + gain) / 14.0
            avg_loss = (avg_loss * 13.0 + loss) / 14.0
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsi14 = 100.0 - (100.0 / (1.0 + rs))

        tr = max(high - low, abs(high - prev_c), abs(low - prev_c))
def _safe_round(val: float, digits: int) -> float | None:
    return round(val, digits) if math.isfinite(val) else None


def _sma(vals: list[float], idx: int, period: int) -> float | None:
    if idx + 1 < period:
        return None
    return sum(vals[idx - period + 1 : idx + 1]) / period


def _enrich_bars_nonfinite(raw_bars, opens, closes, highs, lows):
    """含 NaN/Inf 的罕见异常 K 线回退路径：保证与主路径完全一致并过滤非有限数值。"""
    out: list[dict] = []
    ema12 = 0.0
    ema26 = 0.0
    dea = 0.0
    k_val = 50.0
    d_val = 50.0
    avg_gain = 0.0
    avg_loss = 0.0
    atr = 0.0
    for idx, bar in enumerate(raw_bars):
        close = closes[idx]
        high = highs[idx]
        low = lows[idx]
        open_p = opens[idx]
        prev_c = closes[idx - 1] if idx > 0 else close

        ma5 = _sma(closes, idx, 5)
        ma10 = _sma(closes, idx, 10)
        ma20 = _sma(closes, idx, 20)
        ma60 = _sma(closes, idx, 60)

        if idx == 0:
            ema12 = close
            ema26 = close
            dif = 0.0
            dea = 0.0
        else:
            ema12 = ema12 * (11.0 / 13.0) + close * (2.0 / 13.0)
            ema26 = ema26 * (25.0 / 27.0) + close * (2.0 / 27.0)
            dif = ema12 - ema26
            dea = dea * (8.0 / 10.0) + dif * (2.0 / 10.0)
        macd_hist = (dif - dea) * 2.0

        lo_win = min(lows[max(0, idx - 8) : idx + 1])
        hi_win = max(highs[max(0, idx - 8) : idx + 1])
        rsv = 50.0 if hi_win <= lo_win else (close - lo_win) / (hi_win - lo_win) * 100.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
        j_val = 3.0 * k_val - 2.0 * d_val

        delta = close - prev_c
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        if idx == 0:
            rsi14 = 50.0
        elif idx < 14:
            avg_gain = (avg_gain * (idx - 1) + gain) / idx
            avg_loss = (avg_loss * (idx - 1) + loss) / idx
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsi14 = 100.0 - (100.0 / (1.0 + rs))
        else:
            avg_gain = (avg_gain * 13.0 + gain) / 14.0
            avg_loss = (avg_loss * 13.0 + loss) / 14.0
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsi14 = 100.0 - (100.0 / (1.0 + rs))

        tr = max(high - low, abs(high - prev_c), abs(low - prev_c))
        if idx == 0:
            atr = tr
        elif idx < 14:
            atr = (atr * idx + tr) / (idx + 1)
        else:
            atr = (atr * 13.0 + tr) / 14.0

        out.append(
            {
                **bar,
                "open": _round2(open_p),
                "close": _round2(close),
                "high": _round2(high),
                "low": _round2(low),
                "ma5": _round2(ma5),
                "ma10": _round2(ma10),
                "ma20": _round2(ma20),
                "ma60": _round2(ma60),
                "macd_dif": _safe_round(dif, 3),
                "macd_dea": _safe_round(dea, 3),
                "macd_hist": _safe_round(macd_hist, 3),
                "kdj_k": _safe_round(k_val, 2),
                "kdj_d": _safe_round(d_val, 2),
                "kdj_j": _safe_round(j_val, 2),
                "rsi14": _safe_round(rsi14, 2),
                "atr14": _safe_round(atr, 3),
            }
        )
    return out


def enrich_bars(raw_bars: list[dict]) -> list[dict]:
    """在标准日/周/月 K 线序列上计算 MA5/10/20/60、MACD(12,26,9)、KDJ(9,3,3)、RSI(14) 与 ATR(14)。"""
    n = len(raw_bars)
    if n == 0:
        return []

    closes = list(map(float, map(_GET_CLOSE, raw_bars)))
    highs = list(map(float, map(_GET_HIGH, raw_bars)))
    lows = list(map(float, map(_GET_LOW, raw_bars)))
    opens = list(map(float, map(_GET_OPEN, raw_bars)))

    _sum = sum
    if not math.isfinite(_sum(closes) + _sum(highs) + _sum(lows) + _sum(opens)):
        return _enrich_bars_nonfinite(raw_bars, opens, closes, highs, lows)

    _round = round
    _min = min
    _max = max

    ma5s: list[float | None] = [None] * n
    ma10s: list[float | None] = [None] * n
    ma20s: list[float | None] = [None] * n
    ma60s: list[float | None] = [None] * n
    difs = [0.0] * n
    deas = [0.0] * n
    hists = [0.0] * n
    ks = [0.0] * n
    ds = [0.0] * n
    js = [0.0] * n
    rsis = [50.0] * n
    atrs = [0.0] * n

    s5 = 0.0
    s10 = 0.0
    s20 = 0.0
    s60 = 0.0

    c0 = closes[0]
    ema12 = c0
    ema26 = c0
    dea = 0.0
    k_val = 50.0
    d_val = 50.0
    avg_gain = 0.0
    avg_loss = 0.0
    atr = highs[0] - lows[0]
    prev_c = c0
    low9 = lows[0]
    low9_idx = 0
    high9 = highs[0]
    high9_idx = 0

    c_11_13 = 11.0 / 13.0
    c_2_13 = 2.0 / 13.0
    c_25_27 = 25.0 / 27.0
    c_2_27 = 2.0 / 27.0
    c_8_10 = 8.0 / 10.0
    c_2_10 = 2.0 / 10.0
    c_2_3 = 2.0 / 3.0
    c_1_3 = 1.0 / 3.0
    c_100_60 = 100.0 / 60.0

    for idx in range(n):
        c = closes[idx]
        h = highs[idx]
        l = lows[idx]

        s5 += c
        s10 += c
        s20 += c
        s60 += c
        if idx >= 5:
            s5 -= closes[idx - 5]
        if idx >= 10:
            s10 -= closes[idx - 10]
        if idx >= 20:
            s20 -= closes[idx - 20]
        if idx >= 60:
            s60 -= closes[idx - 60]

        if idx >= 4:
            t = s5 * 20.0
            k = _round(t)
            ma5s[idx] = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 4 : idx + 1]) / 5.0, 2)
            if idx >= 9:
                t = s10 * 10.0
                k = _round(t)
                ma10s[idx] = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 9 : idx + 1]) / 10.0, 2)
                if idx >= 19:
                    t = s20 * 5.0
                    k = _round(t)
                    ma20s[idx] = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 19 : idx + 1]) / 20.0, 2)
                    if idx >= 59:
                        t = s60 * c_100_60
                        k = _round(t)
                        ma60s[idx] = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 59 : idx + 1]) / 60.0, 2)

        if idx > 0:
            ema12 = ema12 * c_11_13 + c * c_2_13
            ema26 = ema26 * c_25_27 + c * c_2_27
            dif = ema12 - ema26
            dea = dea * c_8_10 + dif * c_2_10
            difs[idx] = dif
            deas[idx] = dea
            hists[idx] = (dif - dea) * 2.0

            dlt = c - prev_c
            if idx < 14:
                if dlt >= 0.0:
                    avg_gain = (avg_gain * (idx - 1) + dlt) / idx
                    avg_loss = avg_loss * (idx - 1) / idx
                else:
                    avg_gain = avg_gain * (idx - 1) / idx
                    avg_loss = (avg_loss * (idx - 1) - dlt) / idx
                tr = h - l
                d1 = h - prev_c if h >= prev_c else prev_c - h
                d2 = l - prev_c if l >= prev_c else prev_c - l
                if d1 > tr:
                    tr = d1
                if d2 > tr:
                    tr = d2
                atr = (atr * idx + tr) / (idx + 1)
            else:
                if dlt >= 0.0:
                    avg_gain = (avg_gain * 13.0 + dlt) / 14.0
                    avg_loss = avg_loss * 13.0 / 14.0
                else:
                    avg_gain = avg_gain * 13.0 / 14.0
                    avg_loss = (avg_loss * 13.0 - dlt) / 14.0
                tr = h - l
                d1 = h - prev_c if h >= prev_c else prev_c - h
                d2 = l - prev_c if l >= prev_c else prev_c - l
                if d1 > tr:
                    tr = d1
                if d2 > tr:
                    tr = d2
                atr = (atr * 13.0 + tr) / 14.0
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsis[idx] = 100.0 - (100.0 / (1.0 + rs))
        atrs[idx] = atr

        win_start = idx - 8
        if l <= low9:
            low9 = l
            low9_idx = idx
        elif low9_idx < win_start:
            w_l = lows[win_start : idx + 1]
            low9 = _min(w_l)
            low9_idx = win_start + w_l.index(low9)

        if h >= high9:
            high9 = h
            high9_idx = idx
        elif high9_idx < win_start:
            w_h = highs[win_start : idx + 1]
            high9 = _max(w_h)
            high9_idx = win_start + w_h.index(high9)

        rsv = 50.0 if high9 <= low9 else (c - low9) / (high9 - low9) * 100.0
        k_val = c_2_3 * k_val + c_1_3 * rsv
        d_val = c_2_3 * d_val + c_1_3 * k_val
        ks[idx] = k_val
        ds[idx] = d_val
        js[idx] = 3.0 * k_val - 2.0 * d_val
        prev_c = c

    return [
        {
            **bar,
            "open": o,
            "close": c,
            "high": h,
            "low": l,
            "ma5": m5,
            "ma10": m10,
            "ma20": m20,
            "ma60": m60,
            "macd_dif": md,
            "macd_dea": mdea,
            "macd_hist": mh,
            "kdj_k": kk,
            "kdj_d": kd,
            "kdj_j": kj,
            "rsi14": rsi,
            "atr14": a,
        }
        for bar, o, c, h, l, m5, m10, m20, m60, md, mdea, mh, kk, kd, kj, rsi, a in zip(
            raw_bars,
            _prep_2dp(opens),
            _prep_2dp(closes),
            _prep_2dp(highs),
            _prep_2dp(lows),
            ma5s,
            ma10s,
            ma20s,
            ma60s,
            _round_vec(difs, 1000.0, 3),
            _round_vec(deas, 1000.0, 3),
            _round_vec(hists, 1000.0, 3),
            _round_vec(ks, 100.0, 2),
            _round_vec(ds, 100.0, 2),
            _round_vec(js, 100.0, 2),
            _round_vec(rsis, 100.0, 2),
            _round_vec(atrs, 1000.0, 3),
        )
    ]


def compute_price_levels(bars: list[dict], current_price: float, mode: str = "swing") -> dict:
    """结合均线、近期高低点与 ATR 波动幅度计算随周期重算的介入区间、支撑位、压力位与止损参考位。"""
    if mode not in MODES:
        raise ValueError("评分周期须为 swing 或 trend")
    price = float(current_price)
    if price <= 0:
        return {
            "entry_low": None,
            "entry_high": None,
            "support_price": None,
            "resistance_price": None,
            "stop_loss_price": None,
            "risk_reward": None,
        }
    if not bars:
        step = price * (0.045 if mode == "swing" else 0.085)
        support = round(price - step * 0.75, 2)
        stop_loss = round(price - step * 1.15, 2)
        resistance = round(price + step * 1.75, 2)
        return {
            "entry_low": support,
            "entry_high": round(price * 1.005, 2),
            "support_price": support,
            "resistance_price": resistance,
            "stop_loss_price": stop_loss,
            "risk_reward": round((resistance - price) / max(price - stop_loss, 0.01), 2),
        }

    n_bars = len(bars)
    last = bars[-1]
    atr_raw = last.get("atr14")
    atr_f = float(atr_raw) if atr_raw is not None else price * 0.028
    min_atr = price * 0.012
    atr = atr_f if atr_f >= min_atr else min_atr

    # 单遍原地索引区间扫描求近期高低点，彻底消除切片拷贝与多层 map 迭代器分配
    if mode == "swing":
        low_start = n_bars - 12 if n_bars > 12 else 0
        high_start = n_bars - 20 if n_bars > 20 else 0
        look_high = -math.inf
        look_low = math.inf
        for i in range(high_start, low_start):
            bh = float(bars[i]["high"])
            if bh > look_high:
                look_high = bh
        for i in range(low_start, n_bars):
            b = bars[i]
            bh = float(b["high"])
            bl = float(b["low"])
            if bh > look_high:
                look_high = bh
            if bl < look_low:
                look_low = bl
        cap = price * 1.01
        best_anchor = -math.inf
        ma10 = last.get("ma10")
        if ma10 is not None:
            f10 = float(ma10)
            if f10 <= cap and f10 > best_anchor:
                best_anchor = f10
        ma20 = last.get("ma20")
        if ma20 is not None:
            f20 = float(ma20)
            if f20 <= cap and f20 > best_anchor:
                best_anchor = f20
        if look_low <= cap and look_low > best_anchor:
            best_anchor = look_low
        raw_support = best_anchor if best_anchor > -math.inf else price - 1.0 * atr
        support = _clamp(raw_support, price * 0.91, price * 0.985)
        s1 = support - 0.75 * atr
        s2 = price - 1.45 * atr
        stop_loss = _clamp(s1 if s1 < s2 else s2, price * 0.89, price * 0.972)
        r_cand = price + 2.15 * atr
        r_high = look_high if look_high > r_cand else r_cand
        r_cap = price * 1.24
        resistance = r_high if r_high < r_cap else r_cap
        entry_low = support
        e_cand = support + 0.75 * atr
        e_cap = price * 1.012
        entry_high = e_cap if e_cap < e_cand else e_cand
    else:
        low_start = n_bars - 45 if n_bars > 45 else 0
        high_start = n_bars - 60 if n_bars > 60 else 0
        look_high = -math.inf
        look_low = math.inf
        for i in range(high_start, low_start):
            bh = float(bars[i]["high"])
            if bh > look_high:
                look_high = bh
        for i in range(low_start, n_bars):
            b = bars[i]
            bh = float(b["high"])
            bl = float(b["low"])
            if bh > look_high:
                look_high = bh
            if bl < look_low:
                look_low = bl
        cap = price * 1.015
        best_anchor = -math.inf
        ma20 = last.get("ma20")
        if ma20 is not None:
            f20 = float(ma20)
            if f20 <= cap and f20 > best_anchor:
                best_anchor = f20
        ma60 = last.get("ma60")
        if ma60 is not None:
            f60 = float(ma60)
            if f60 <= cap and f60 > best_anchor:
                best_anchor = f60
        if look_low <= cap and look_low > best_anchor:
            best_anchor = look_low
        raw_support = best_anchor if best_anchor > -math.inf else price - 1.8 * atr
        support = _clamp(raw_support, price * 0.84, price * 0.965)
        s1 = support - 1.15 * atr
        s2 = price - 2.35 * atr
        stop_loss = _clamp(s1 if s1 < s2 else s2, price * 0.80, price * 0.945)
        r_cand = price + 3.8 * atr
        r_high = look_high if look_high > r_cand else r_cand
        r_cap = price * 1.42
        resistance = r_high if r_high < r_cap else r_cap
        entry_low = support
        e_cand = support + 1.1 * atr
        e_cap = price * 1.015
        entry_high = e_cap if e_cap < e_cand else e_cand

    if entry_high < entry_low:
        entry_high = entry_low
    risk = max(price - stop_loss, price * 0.01)
    reward = max(resistance - price, price * 0.01)
    return {
        "entry_low": round(entry_low, 2),
        "entry_high": round(entry_high, 2),
        "support_price": round(support, 2),
        "resistance_price": round(resistance, 2),
        "stop_loss_price": round(stop_loss, 2),
        "risk_reward": round(reward / risk, 2),
    }


def _score_fundamental(
    *,
    roe: float | None,
    pe: float | None,
    pb: float | None,
    revenue_yoy: float | None,
    profit_yoy: float | None,
    total_mv_yi: float | None,
    is_st: bool,
) -> tuple[float, list[str], list[str]]:
    if is_st:
        return 18.0, [], ["标的带 ST 风险警示标识，基本面与退市风险较高"]
    score = 52.0
    bulls: list[str] = []
    risks: list[str] = []

    if roe is not None:
        if roe >= 20.0:
            score += 20.0
            bulls.append(f"ROE 达 {roe:.1f}%，盈利质量优异")
        elif roe >= 12.0:
            score += 13.0
            bulls.append(f"ROE {roe:.1f}%，盈利回报稳健")
        elif roe >= 6.0:
            score += 5.0
        elif roe < 0:
            score -= 18.0
            risks.append(f"ROE 为负（{roe:.1f}%），当前处于亏损区间")
        else:
            score -= 4.0

    if profit_yoy is not None:
        if profit_yoy >= 30.0:
            score += 12.0
            bulls.append(f"归母净利同比 +{profit_yoy:.1f}%，业绩高景气增长")
        elif profit_yoy >= 10.0:
            score += 6.0
        elif profit_yoy <= -25.0:
            score -= 11.0
            risks.append(f"净利润同比下滑 {profit_yoy:.1f}%，业绩承压")

    if revenue_yoy is not None:
        if revenue_yoy >= 20.0:
            score += 6.0
        elif revenue_yoy <= -15.0:
            score -= 6.0

    if pe is not None:
        if 0 < pe <= 22.0:
            score += 10.0
            bulls.append(f"动态市盈率 {pe:.1f} 倍，估值具备安全边际")
        elif 22.0 < pe <= 45.0:
            score += 4.0
        elif pe > 95.0:
            if profit_yoy is None or profit_yoy < 35.0:
                score -= 9.0
                risks.append(f"动态 PE 达 {pe:.1f} 倍，高估值对市场情绪较敏感")
        elif pe < 0:
            score -= 12.0

    if pb is not None:
        if 0 < pb <= 2.2 and (roe is None or roe >= 8.0):
            score += 5.0
        elif pb > 12.0 and (roe is None or roe < 15.0):
            score -= 5.0

    if total_mv_yi is not None and total_mv_yi >= 500.0:
        score += 3.0

    return (0.0 if score < 0.0 else (100.0 if score > 100.0 else score)), bulls, risks


def _classify_rating(total: int, trend: int, is_st: bool, tradable: bool) -> str:
    if is_st or not tradable:
        return "avoid"
    if total >= 72 and trend >= 60:
        return "strong_bull"
    if total >= 58:
        return "pullback_watch"
    if total >= 44:
        return "neutral"
    return "avoid"


def score_stock_with_bars(detail: dict, enriched_bars: list[dict], mode: str = "swing") -> dict:
    """基于完整复权 K 线指标与实时财务盘口数据，计算 0-100 四维评分、分级结论与关键点位。"""
    if mode not in MODES:
        raise ValueError("评分周期须为 swing 或 trend")
    is_st = bool(detail["is_st"])
    tradable = bool(detail["tradable"])
    price_raw = detail["price"]
    price = float(price_raw) if price_raw is not None else (float(enriched_bars[-1]["close"]) if enriched_bars else 0.0)

    bulls: list[str] = []
    risks: list[str] = []

    if not enriched_bars:
        return score_pool_item(detail, mode=mode)

    last = enriched_bars[-1]
    prev = enriched_bars[-2] if len(enriched_bars) >= 2 else last
    ma5 = last["ma5"]
    ma10 = last["ma10"]
    ma20 = last["ma20"]
    ma60 = last["ma60"]

    # 1. 趋势强度 (0-100)
    trend = 46.0
    if ma5 is not None and price >= ma5:
        trend += 9.0
    if ma10 is not None and price >= ma10:
        trend += 9.0
    if ma20 is not None:
        if price >= ma20:
            trend += 14.0
        else:
            trend -= 10.0
    if ma60 is not None:
        if price >= ma60:
            trend += 12.0
        else:
            trend -= 8.0
    if ma5 is not None and ma20 is not None and ma60 is not None:
        if ma5 > ma20 > ma60:
            trend += 10.0
            bulls.append("MA5 / MA20 / MA60 呈标准多头排列，中期上升通道保持完好")
        elif ma5 < ma20 < ma60 and price < ma20:
            trend -= 12.0
            risks.append("股价运行于 20 日与 60 日均线下方，均线空头压制明显")

    if len(enriched_bars) >= 6 and enriched_bars[-6]["ma20"] is not None and ma20 is not None:
        base_ma20 = float(enriched_bars[-6]["ma20"])
        if base_ma20 > 0.0:
            slope20 = (ma20 / base_ma20 - 1.0) * 100.0
            trend += _clamp(slope20 * 2.2, -8.0, 8.0)

    dif = float(last["macd_dif"])
    dea = float(last["macd_dea"])
    hist = float(last["macd_hist"])
    prev_hist = float(prev["macd_hist"])
    if dif > dea:
        trend += 7.0
        if prev["macd_dif"] <= prev["macd_dea"]:
            bulls.append("MACD 日线刚刚形成金叉，短线多头动能拐头向上")
        elif hist > prev_hist and dif > 0:
            bulls.append("MACD 零轴上方红柱持续放大，趋势动能强化")
    else:
        trend -= 6.0
        if prev["macd_dif"] >= prev["macd_dea"]:
            risks.append("MACD 出现死叉信号，短线存在获利盘消化压力")
    trend_score = round(_clamp(trend))

    # 2. 量价配合 (0-100)
    vol_score = 52.0
    vols = [float(b["volume"]) for b in enriched_bars[-6:-1] if b.get("volume") is not None]
    avg_vol5 = (sum(vols) / len(vols)) if vols else float(last["volume"] if last.get("volume") is not None else 1.0)
    cur_vol = float(last["volume"]) if last.get("volume") is not None else avg_vol5
    vol_ratio_calc = cur_vol / max(avg_vol5, 1.0)
    # 若上游缺失实时量比且盘中半根 K 线成交量偏低，不误判为全天缩量（保守回退 1.0）。
    if detail.get("volume_ratio") is not None:
        vr = float(detail["volume_ratio"])
    elif detail.get("trade_date") == last.get("date") and vol_ratio_calc < 0.85:
        vr = 1.0
    else:
        vr = vol_ratio_calc
    pct = (
        float(detail["pct_change"])
        if detail.get("pct_change") is not None
        else float(last["pct_change"] if last.get("pct_change") is not None else 0.0)
    )
    turnover = detail.get("turnover_rate")

    if pct >= 1.8 and vr >= 1.25:
        vol_score += 20.0
        bulls.append(f"放量上涨（量比 {vr:.2f}，涨 {pct:+.2f}%），资金主动承接意愿强")
    elif -2.2 <= pct <= 0.6 and vr <= 0.82 and (ma20 is not None and price >= ma20 * 0.985):
        vol_score += 14.0
        bulls.append(f"回踩过程明显缩量（量比 {vr:.2f}），抛压较轻")
    elif pct <= -2.5 and vr >= 1.35:
        vol_score -= 20.0
        risks.append(f"放量下跌（量比 {vr:.2f}，跌 {pct:.2f}%），短线资金流出明显")
    elif pct > 0:
        vol_score += 7.0

    high_p = float(last["high"])
    low_p = float(last["low"])
    if high_p > low_p:
        close_pos = (price - low_p) / (high_p - low_p)
        vol_score += (close_pos - 0.5) * 14.0

    if turnover is not None:
        tr_val = float(turnover)
        if 1.5 <= tr_val <= 12.0:
            vol_score += 8.0
        elif tr_val > 24.0:
            vol_score -= 10.0
            risks.append(f"日换手率高达 {tr_val:.1f}%，筹码博弈剧烈注意追高波动")
        elif tr_val < 0.35:
            vol_score -= 6.0
    volume_score = round(_clamp(vol_score))

    # 3. 动量位置 (0-100)
    mom = 50.0
    rsi = float(last["rsi14"])
    c5 = float(enriched_bars[-6]["close"]) if len(enriched_bars) >= 6 else 0.0
    chg5 = (price / c5 - 1.0) * 100.0 if c5 > 0.0 else pct
    c20 = float(enriched_bars[-21]["close"]) if len(enriched_bars) >= 21 else 0.0
    chg20 = (price / c20 - 1.0) * 100.0 if c20 > 0.0 else chg5

    mom += _clamp(chg5 * 1.4, -14.0, 16.0)
    mom += _clamp(chg20 * 0.65, -14.0, 16.0)

    if 50.0 <= rsi <= 69.0:
        mom += 12.0
    elif 30.0 <= rsi <= 42.0 and pct >= -0.5:
        mom += 7.0
        bulls.append(f"RSI(14) 处于 {rsi:.1f} 低位企稳区，具备超跌修复空间")
    elif rsi > 78.0:
        mom -= 12.0
        risks.append(f"RSI(14) 升至 {rsi:.1f} 超买区间，短线不宜盲目追涨")
    elif rsi < 28.0:
        mom -= 10.0

    if float(last["kdj_k"]) > float(last["kdj_d"]) and float(last["kdj_k"]) < 80.0:
        mom += 5.0
    momentum_score = round(_clamp(mom))

    # 4. 基本面估值 (0-100)
    fund_raw, f_bulls, f_risks = _score_fundamental(
        roe=detail.get("roe"),
        pe=detail.get("pe_dynamic"),
        pb=detail.get("pb"),
        revenue_yoy=detail.get("revenue_yoy"),
        profit_yoy=detail.get("net_profit_yoy"),
        total_mv_yi=detail.get("total_mv_yi"),
        is_st=is_st,
    )
    fundamental_score = round(fund_raw)
    bulls.extend(f_bulls)
    risks.extend(f_risks)

    if mode == "swing":
        composite = 0.35 * trend_score + 0.30 * volume_score + 0.25 * momentum_score + 0.10 * fundamental_score
    else:
        composite = 0.30 * trend_score + 0.15 * volume_score + 0.20 * momentum_score + 0.35 * fundamental_score

    total_score = round(_clamp(composite))
    if is_st:
        total_score = min(total_score, 35)
    if not tradable:
        risks.insert(0, "当前停牌或不可正常连续竞价交易")

    rating = _classify_rating(total_score, trend_score, is_st, tradable)
    levels = compute_price_levels(enriched_bars, price, mode=mode)

    if not bulls:
        bulls.append(f"近20日涨跌幅 {chg20:+.2f}%，当前围绕关键支撑位 {levels['support_price']} 元整理")
    if not risks:
        risks.append(f"若有效跌破止损参考位 {levels['stop_loss_price']} 元，需防范趋势转弱风险")

    mode_label = "短线波段(5-10日)" if mode == "swing" else "中线趋势(20-60日)"
    meta = RATING_META[rating]
    if rating == "strong_bull":
        verdict = f"{mode_label}综合评分 {total_score} 分（{meta['label']}）：趋势与量价共振向上，可关注 {levels['entry_low']}–{levels['entry_high']} 元支撑带承接，上方目标看 {levels['resistance_price']} 元，跌破 {levels['stop_loss_price']} 元严格止损。"
    elif rating == "pullback_watch":
        verdict = f"{mode_label}综合评分 {total_score} 分（{meta['label']}）：整体结构稳健，建议不追高、耐心等回踩 {levels['support_price']} 元附近缩量企稳再介入，破 {levels['stop_loss_price']} 元放弃。"
    elif rating == "neutral":
        verdict = f"{mode_label}综合评分 {total_score} 分（{meta['label']}）：多空力量均衡，当前处于 {levels['support_price']}–{levels['resistance_price']} 元箱体震荡，宜等放量方向选择。"
    else:
        verdict = f"{mode_label}综合评分 {total_score} 分（{meta['label']}）：均线或量价结构偏弱，右侧企稳信号出现前建议观望回避。"

    return {
        "mode": mode,
        "mode_label": mode_label,
        "total_score": total_score,
        "rating": rating,
        "rating_label": meta["label"],
        "rating_tone": meta["tone"],
        "dimensions": {
            "trend": trend_score,
            "volume": volume_score,
            "momentum": momentum_score,
            "fundamental": fundamental_score,
        },
        "levels": levels,
        "chg_5d": round(chg5, 2),
        "chg_20d": round(chg20, 2),
        "highlights": bulls[:4],
        "risks": risks[:3],
        "verdict": verdict,
    }


def score_pool_item(item: dict, mode: str = "swing") -> dict:
    """对股票池截面行情与财务快照进行毫秒级四维量化打分，用于全池筛选排名。"""
    if mode not in MODES:
        raise ValueError("评分周期须为 swing 或 trend")
    _round = round
    isfinite = math.isfinite
    item_get = item.get

    is_st = bool(item_get("is_st", False))
    tradable = bool(item_get("tradable", True))
    p_raw = item_get("price")
    price = float(p_raw) if p_raw is not None else 0.0
    pct_raw = item_get("pct_change")
    pct = float(pct_raw) if pct_raw is not None else 0.0
    c5_raw = item_get("chg_5d")
    if c5_raw is not None:
        c5_f = float(c5_raw)
        chg5 = c5_f if isfinite(c5_f) else None
    else:
        chg5 = None
    c60_raw = item_get("chg_60d")
    if c60_raw is not None:
        c60_f = float(c60_raw)
        chg60 = c60_f if isfinite(c60_f) else None
    else:
        chg60 = None
    vr_raw = item_get("volume_ratio")
    vr = float(vr_raw) if vr_raw is not None else 1.0
    tr_raw = item_get("turnover_rate")
    tr = float(tr_raw) if tr_raw is not None else 1.5
    h_raw = item_get("high")
    high_p = float(h_raw) if h_raw is not None else price
    l_raw = item_get("low")
    low_p = float(l_raw) if l_raw is not None else price

    # 1. 趋势分（仅使用真实多日涨幅，缺失时按当日强弱温和估算，不造假多日收益字段）
    if chg60 is not None and chg5 is not None:
        t_c60 = chg60 * 0.65
        t_c5 = chg5 * 1.25
        trend = (
            50.0
            + (-24.0 if t_c60 < -24.0 else (26.0 if t_c60 > 26.0 else t_c60))
            + (-16.0 if t_c5 < -16.0 else (18.0 if t_c5 > 18.0 else t_c5))
        )
        if pct > 0.0 and chg5 > 0.0 and chg60 > 0.0:
            trend += 6.0
    elif chg5 is not None:
        t_c5 = chg5 * 1.35
        trend = 50.0 + (-18.0 if t_c5 < -18.0 else (20.0 if t_c5 > 20.0 else t_c5))
        if pct > 0.0 and chg5 > 0.0:
            trend += 4.0
    else:
        t_pct = pct * 2.2
        trend = 50.0 + (-14.0 if t_pct < -14.0 else (16.0 if t_pct > 16.0 else t_pct))
    trend_score = _round(0.0 if trend < 0.0 else (100.0 if trend > 100.0 else trend))

    # 2. 量价分
    vol = 52.0
    if pct >= 1.5 and vr >= 1.2:
        vol += 20.0
    elif -2.0 <= pct <= 0.8 and vr <= 0.85 and (chg60 is None or chg60 > 0.0):
        vol += 13.0
    elif pct <= -2.5 and vr >= 1.3:
        vol -= 18.0
    elif pct > 0.0:
        vol += 6.0
    if high_p > low_p:
        vol += ((price - low_p) / (high_p - low_p) - 0.5) * 12.0
    if 1.5 <= tr <= 12.0:
        vol += 7.0
    elif tr > 24.0:
        vol -= 9.0
    volume_score = _round(0.0 if vol < 0.0 else (100.0 if vol > 100.0 else vol))

    # 3. 动量分
    m_pct = pct * 2.0
    if chg5 is not None:
        m_c5 = chg5 * 1.8
        mom = (
            50.0
            + (-22.0 if m_c5 < -22.0 else (24.0 if m_c5 > 24.0 else m_c5))
            + (-14.0 if m_pct < -14.0 else (16.0 if m_pct > 16.0 else m_pct))
        )
        if chg5 > 18.0 and pct > 6.0:
            mom -= 8.0
    else:
        mom = 50.0 + (-16.0 if m_pct < -16.0 else (18.0 if m_pct > 18.0 else m_pct))
    momentum_score = _round(0.0 if mom < 0.0 else (100.0 if mom > 100.0 else mom))

    # 4. 基本面分
    pe_raw = item_get("pe_dynamic")
    pe_f = float(pe_raw) if pe_raw is not None else None
    pb_raw = item_get("pb")
    pb_f = float(pb_raw) if pb_raw is not None else None
    roe_raw = item_get("roe")
    roe_f = float(roe_raw) if roe_raw is not None else None
    mv_raw = item_get("total_mv_yi")
    mv_f = float(mv_raw) if mv_raw is not None else None
    fund_raw, bulls, risks = _score_fundamental(
        roe=roe_f,
        pe=pe_f,
        pb=pb_f,
        revenue_yoy=item_get("revenue_yoy"),
        profit_yoy=item_get("net_profit_yoy"),
        total_mv_yi=mv_f,
        is_st=is_st,
    )
    fundamental_score = _round(fund_raw)

    if mode == "swing":
        composite = 0.35 * trend_score + 0.30 * volume_score + 0.25 * momentum_score + 0.10 * fundamental_score
    else:
        composite = 0.30 * trend_score + 0.15 * volume_score + 0.20 * momentum_score + 0.35 * fundamental_score

    total_score = _round(0.0 if composite < 0.0 else (100.0 if composite > 100.0 else composite))
    if is_st and total_score > 35:
        total_score = 35
    rating = _classify_rating(total_score, trend_score, is_st, tradable)
    meta = RATING_META[rating]

    amp = (high_p - low_p) / price if price > 0.0 and high_p > low_p else 0.026
    est_atr = max(price * amp, price * 0.018)
    if mode == "swing":
        support = _round(max(min(low_p, price - 0.85 * est_atr), price * 0.92), 2)
        stop_loss = _round(max(support - 0.8 * est_atr, price * 0.90), 2)
        resistance = _round(min(max(high_p, price + 2.1 * est_atr), price * 1.22), 2)
    else:
        support = _round(max(price - 1.6 * est_atr, price * 0.86), 2)
        stop_loss = _round(max(support - 1.1 * est_atr, price * 0.82), 2)
        resistance = _round(min(price + 3.6 * est_atr, price * 1.38), 2)

    if chg5 is not None and chg5 >= 3.0 and vr >= 1.15:
        bulls.insert(0, f"近5日累涨 {chg5:+.2f}% 且量比 {vr:.2f}，波段资金活跃")
    elif chg60 is not None and chg60 >= 8.0:
        bulls.insert(0, f"近60日涨幅 {chg60:+.2f}%，中期上升趋势明确")
    if not bulls:
        bulls.append(f"当日涨跌 {pct:+.2f}%，换手率 {tr:.2f}%")
    if not risks:
        risks.append(f"跌破 {stop_loss:.2f} 元需防范波段走弱")

    risk_amt = max(price - stop_loss, max(price * 0.01, 0.01))
    levels = {
        "entry_low": support,
        "entry_high": _round(min(price * 1.01, support + 0.65 * est_atr), 2),
        "support_price": support,
        "resistance_price": resistance,
        "stop_loss_price": stop_loss,
        "risk_reward": _round(max(resistance - price, 0.01) / risk_amt, 2) if price > 0.0 else None,
    }
    ind_val = item_get("industry")
    return {
        "code": item["code"],
        "name": item["name"],
        "industry": ind_val if ind_val not in (None, "") else "—",
        "price": _round(price, 2) if isfinite(price) else None,
        "pct_change": _round(pct, 2) if isfinite(pct) else None,
        "chg_5d": _round(chg5, 2) if chg5 is not None else None,
        "chg_60d": _round(chg60, 2) if chg60 is not None else None,
        "turnover_rate": _round(tr, 2) if isfinite(tr) else None,
        "volume_ratio": _round(vr, 2) if isfinite(vr) else None,
        "pe_dynamic": _round(pe_f, 2) if (pe_f is not None and isfinite(pe_f)) else None,
        "pb": _round(pb_f, 2) if (pb_f is not None and isfinite(pb_f)) else None,
        "roe": _round(roe_f, 2) if (roe_f is not None and isfinite(roe_f)) else None,
        "total_mv_yi": _round(mv_f, 2) if (mv_f is not None and isfinite(mv_f)) else None,
        "mode": mode,
        "total_score": total_score,
        "rating": rating,
        "rating_label": meta["label"],
        "rating_tone": meta["tone"],
        "dimensions": {
            "trend": trend_score,
            "volume": volume_score,
            "momentum": momentum_score,
            "fundamental": fundamental_score,
        },
        "levels": levels,
        "highlight": bulls[0],
        "risk": risks[0],
    }


def backtest_stock_signal(enriched_bars: list[dict], benchmark_bars: list[dict] | None = None, mode: str = "swing") -> dict:
    """在个股历史复权 K 线上回测四维多头信号（扣双边万8税费），并对照同期沪深300基准表现。"""
    hold_days = 7 if mode == "swing" else 20
    stop_mult = 1.45 if mode == "swing" else 2.30
    fee_roundtrip = 0.0008
    n = len(enriched_bars)
    if n < 35:
        return {
            "ready": False,
            "mode": mode,
            "message": "历史 K 线不足 35 根，暂不生成策略回测统计",
            "trades": [],
            "curve": [],
        }

    _round = round
    is_swing = mode == "swing"
    start_idx = 22
    nav = 1.0
    peak = 1.0
    max_dd = 0.0
    trades: list[dict] = []
    curve: list[dict] = []
    curve_append = curve.append
    trades_append = trades.append

    bench_rows = benchmark_bars if benchmark_bars is not None else []
    bench_by_date = {b["date"]: float(b["close"]) for b in bench_rows if b.get("close") is not None and float(b["close"]) > 0.0}
    first_date = enriched_bars[start_idx]["date"]
    bench_base = bench_by_date.get(first_date)
    if bench_base is None and bench_rows:
        for b in bench_rows:
            if b.get("date") is not None and str(b["date"]) >= str(first_date) and b.get("close") is not None and float(b["close"]) > 0.0:
                bench_base = float(b["close"])
                break
    has_bench = bench_base is not None and bench_base > 0.0
    last_b_nav = 1.0

    in_pos = False
    entry_price = 0.0
    entry_date = ""
    stop_price = 0.0
    held = 0
    last_entry_idx = n - 1
    hold_exit_reason = f"满{hold_days}日止盈/轮换"
    bench_get = bench_by_date.get

    prev_bar = enriched_bars[start_idx - 1]
    prev_c = float(prev_bar["close"])

    for idx in range(start_idx, n):
        bar = enriched_bars[idx]
        close = float(bar["close"])
        high = float(bar["high"])
        low = float(bar["low"])
        open_p = float(bar["open"])
        v_raw = bar.get("volume")
        vol = float(v_raw) if v_raw is not None else 1.0
        b_date = bar["date"]
        is_halted = vol <= 0.0 or open_p <= 0.0 or close <= 0.0
        is_flat_bar = -1e-6 <= (high - low) <= 1e-6

        if in_pos:
            held += 1
            exit_reason = None
            exit_price = close
            one_word_dn = not is_halted and prev_c > 0.0 and is_flat_bar and open_p <= prev_c * 0.905
            if not is_halted and not one_word_dn:
                # 严格按时间因果顺序：盘前已知昨日跌破 MA20 先在 09:30 开盘离场，其次盘中止损，最后收盘满期离场。
                p_ma20 = prev_bar["ma20"]
                if is_swing and held >= 3 and p_ma20 is not None and prev_c < float(p_ma20):
                    exit_price = open_p
                    exit_reason = "跌破MA20离场"
                elif low <= stop_price:
                    exit_price = open_p if open_p < stop_price else stop_price
                    exit_reason = "触及止损"
                elif held >= hold_days:
                    exit_reason = hold_exit_reason

            if exit_reason is not None and entry_price > 0.0 and exit_price > 0.0:
                ret = (exit_price / entry_price - 1.0) - fee_roundtrip
                nav *= 1.0 + ret
                trades_append(
                    {
                        "entry_date": entry_date,
                        "exit_date": b_date,
                        "entry_price": _round(entry_price, 2),
                        "exit_price": _round(exit_price, 2),
                        "return_pct": _round(ret * 100.0, 2),
                        "reason": exit_reason,
                    }
                )
                in_pos = False
        elif idx < last_entry_idx and not is_halted and not (prev_c > 0.0 and is_flat_bar and open_p >= prev_c * 1.095):
            ma20 = prev_bar["ma20"]
            ma5 = prev_bar["ma5"]
            if ma20 is not None and ma5 is not None and prev_c > 0.0:
                ma20_f = float(ma20)
                if (
                    prev_c > ma20_f
                    and float(ma5) >= ma20_f * 0.995
                    and float(prev_bar["macd_dif"]) >= float(prev_bar["macd_dea"])
                    and 42.0 <= float(prev_bar["rsi14"]) <= 74.0
                ):
                    in_pos = True
                    entry_price = open_p
                    entry_date = b_date
                    p_atr = float(prev_bar["atr14"])
                    min_atr = entry_price * 0.018
                    atr = p_atr if p_atr >= min_atr else min_atr
                    stop_price = entry_price - stop_mult * atr
                    held = 0

        mark_nav = nav * (close / entry_price if in_pos and entry_price > 0.0 and close > 0.0 else 1.0)
        if mark_nav > peak:
            peak = mark_nav
        elif peak > 0.0:
            dd = (peak - mark_nav) / peak
            if dd > max_dd:
                max_dd = dd

        b_close = bench_get(b_date)
        if b_close is not None and has_bench and bench_base is not None:
            last_b_nav = b_close / bench_base
        b_nav = last_b_nav
        curve_append(
            {
                "date": b_date,
                "strategy_nav": _round(mark_nav, 4),
                "benchmark_nav": _round(b_nav, 4),
            }
        )
        prev_bar = bar
        prev_c = close

    final_nav = curve[-1]["strategy_nav"] if curve else 1.0
    bench_nav = curve[-1]["benchmark_nav"] if curve else 1.0
    wins = sum(1 for t in trades if t["return_pct"] > 0.0)
    win_rate = _round(wins / len(trades) * 100.0, 1) if trades else 0.0
    return {
        "ready": True,
        "mode": mode,
        "period_start": first_date,
        "period_end": enriched_bars[-1]["date"],
        "trade_count": len(trades),
        "win_rate_pct": win_rate,
        "strategy_return_pct": _round((final_nav - 1.0) * 100.0, 2),
        "benchmark_return_pct": _round((bench_nav - 1.0) * 100.0, 2),
        "excess_return_pct": _round((final_nav - bench_nav) * 100.0, 2),
        "max_drawdown_pct": _round(max_dd * 100.0, 2),
        "trades": list(reversed(trades[-12:])),
        "curve": curve,
    }
