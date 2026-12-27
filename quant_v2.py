"""观市 2.0 多维量化评分、技术指标、买卖参考点位与轻量回测引擎。"""
from __future__ import annotations

from itertools import repeat
import math
import operator
import threading

MODES = ("swing", "trend")
RULE_VERSION = "v2.2"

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


def _finite_or(value: object, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return f if math.isfinite(f) else default


def _finite_default(value: object, default: float) -> float:
    """将输入解析为有限浮点；缺失或非有限时回退 default，严格保留合法 0.0。"""
    v = _finite_or(value)
    return default if v is None else v


def _clean_label(value: object, default: str = "") -> str:
    """清洗代码/名称等文本标识：拒绝 None、bool 与非有限 float。"""
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(value) if math.isfinite(value) else default
    return default


def _clean_industry(value: object) -> str:
    """清洗行业名称：仅接受非空字符串，非字符串或非有限值统一回退 '—'。"""
    if isinstance(value, str):
        s = value.strip()
        return s if s else "—"
    return "—"


def _sanitize_bar_extra(bar: dict) -> dict:
    """将单根 K 线字典中的非有限 float 透传字段清洗为 None，不修改原字典。"""
    _isfinite = math.isfinite
    if any(isinstance(v, float) and not _isfinite(v) for v in bar.values()):
        return {k: (None if isinstance(v, float) and not _isfinite(v) else v) for k, v in bar.items()}
    return bar


def _sanitize_nonfinite_bars(raw_bars: list[dict]) -> list[dict]:
    """仅对含非有限 float 附加字段的异常 K 线做浅拷贝清洗，无异常时不分配新对象。"""
    _isfinite = math.isfinite
    out = raw_bars
    copied = False
    for idx, bar in enumerate(raw_bars):
        if any(isinstance(v, float) and not _isfinite(v) for v in bar.values()):
            if not copied:
                out = list(raw_bars)
                copied = True
            out[idx] = {k: (None if isinstance(v, float) and not _isfinite(v) else v) for k, v in bar.items()}
    return out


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


def _safe_round(val: float, digits: int) -> float | None:
    return round(val, digits) if math.isfinite(val) else None


def _sma(vals: list[float | None], idx: int, period: int) -> float | None:
    if idx + 1 < period:
        return None
    win = [v for v in vals[idx - period + 1 : idx + 1] if v is not None and math.isfinite(v)]
    if len(win) < max(1, (period * 3) // 4):
        return None
    return sum(win) / len(win)


def _enrich_bars_nonfinite(raw_bars, opens, closes, highs, lows):
    """含 NaN/Inf 的罕见异常 K 线回退路径：单根异常沿用前一根有效状态，防止后续指标连锁污染为 NaN/None。"""
    out: list[dict] = []
    eff_closes: list[float | None] = []
    eff_highs: list[float | None] = []
    eff_lows: list[float | None] = []
    last_valid_close: float | None = None
    ema_ready = False
    ema12 = 0.0
    ema26 = 0.0
    dea = 0.0
    k_val = 50.0
    d_val = 50.0
    avg_gain = 0.0
    avg_loss = 0.0
    atr = 0.0
    valid_step = 0
    for idx, bar in enumerate(raw_bars):
        close = closes[idx]
        high = highs[idx]
        low = lows[idx]
        open_p = opens[idx]

        c_ok = math.isfinite(close)
        if c_ok:
            eff_c: float | None = close
            last_valid_close = close
        else:
            eff_c = last_valid_close

        eff_h = high if math.isfinite(high) else eff_c
        eff_l = low if math.isfinite(low) else eff_c
        prev_c = eff_closes[-1] if eff_closes and eff_closes[-1] is not None else eff_c
        eff_closes.append(eff_c)
        eff_highs.append(eff_h)
        eff_lows.append(eff_l)

        ma5 = _sma(eff_closes, idx, 5)
        ma10 = _sma(eff_closes, idx, 10)
        ma20 = _sma(eff_closes, idx, 20)
        ma60 = _sma(eff_closes, idx, 60)

        if eff_c is None:
            dif = 0.0
            macd_hist = 0.0
            j_val = 50.0
            rsi14 = 50.0
        else:
            if not ema_ready:
                ema12 = eff_c
                ema26 = eff_c
                dif = 0.0
                dea = 0.0
                ema_ready = True
            else:
                ema12 = ema12 * (11.0 / 13.0) + eff_c * (2.0 / 13.0)
                ema26 = ema26 * (25.0 / 27.0) + eff_c * (2.0 / 27.0)
                dif = ema12 - ema26
                dea = dea * (8.0 / 10.0) + dif * (2.0 / 10.0)
            macd_hist = (dif - dea) * 2.0

            win_lo = [v for v in eff_lows[max(0, idx - 8) : idx + 1] if v is not None]
            win_hi = [v for v in eff_highs[max(0, idx - 8) : idx + 1] if v is not None]
            lo_win = min(win_lo) if win_lo else eff_c
            hi_win = max(win_hi) if win_hi else eff_c
            rsv = 50.0 if hi_win <= lo_win else (eff_c - lo_win) / (hi_win - lo_win) * 100.0
            k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
            d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
            j_val = 3.0 * k_val - 2.0 * d_val

            p_ref = prev_c if prev_c is not None else eff_c
            delta = eff_c - p_ref
            gain = max(delta, 0.0)
            loss = max(-delta, 0.0)
            if valid_step == 0:
                rsi14 = 50.0
            elif valid_step < 14:
                avg_gain = (avg_gain * (valid_step - 1) + gain) / valid_step
                avg_loss = (avg_loss * (valid_step - 1) + loss) / valid_step
                rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
                rsi14 = 100.0 - (100.0 / (1.0 + rs))
            else:
                avg_gain = (avg_gain * 13.0 + gain) / 14.0
                avg_loss = (avg_loss * 13.0 + loss) / 14.0
                rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
                rsi14 = 100.0 - (100.0 / (1.0 + rs))

            hi_use = eff_h if eff_h is not None else eff_c
            lo_use = eff_l if eff_l is not None else eff_c
            tr = max(hi_use - lo_use, abs(hi_use - p_ref), abs(lo_use - p_ref))
            if valid_step == 0:
                atr = tr
            elif valid_step < 14:
                atr = (atr * valid_step + tr) / (valid_step + 1)
            else:
                atr = (atr * 13.0 + tr) / 14.0
            valid_step += 1

        clean_bar = _sanitize_bar_extra(bar)
        out.append(
            {
                **clean_bar,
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


_ENRICH_PREFIX_LOCK = threading.Lock()
_ENRICH_PREFIX_CACHE: dict[tuple, tuple[tuple[tuple, ...], tuple[float, ...]]] = {}
_ENRICH_PREFIX_MAX = 512


def _trim_cache_oldest(cache: dict, target_len: int) -> None:
    """按插入顺序淘汰最旧条目至 target_len，避免整表 clear() 导致冷启动尖刺。"""
    excess = len(cache) - target_len
    if excess <= 0:
        return
    for old_k in list(cache.keys())[:excess]:
        cache.pop(old_k, None)


def enrich_bars(raw_bars: list[dict]) -> list[dict]:
    """在标准日/周/月 K 线序列上单遍零临时数组计算 MA5/10/20/60、MACD(12,26,9)、KDJ(9,3,3)、RSI(14) 与 ATR(14)，支持盘中 N-1 因果前缀 O(1) 增量计算。"""
    n = len(raw_bars)
    if n == 0:
        return []

    try:
        closes = list(map(float, map(_GET_CLOSE, raw_bars)))
        highs = list(map(float, map(_GET_HIGH, raw_bars)))
        lows = list(map(float, map(_GET_LOW, raw_bars)))
        opens = list(map(float, map(_GET_OPEN, raw_bars)))
    except (TypeError, ValueError, KeyError):
        nan = math.nan
        opens = [_finite_default(b.get("open"), nan) for b in raw_bars]
        closes = [_finite_default(b.get("close"), nan) for b in raw_bars]
        highs = [_finite_default(b.get("high"), nan) for b in raw_bars]
        lows = [_finite_default(b.get("low"), nan) for b in raw_bars]
        return _enrich_bars_nonfinite(raw_bars, opens, closes, highs, lows)

    _sum = sum
    if not math.isfinite(_sum(closes) + _sum(highs) + _sum(lows) + _sum(opens)):
        return _enrich_bars_nonfinite(raw_bars, opens, closes, highs, lows)

    # 检测透传附加字段（如 volume/pct_change/turnover_rate）是否含非有限 float；正常热路径零拷贝
    if not math.isfinite(_sum(v for b in raw_bars for v in b.values() if isinstance(v, float))):
        raw_bars = _sanitize_nonfinite_bars(raw_bars)

    _round = round
    c_11_13 = 11.0 / 13.0
    c_2_13 = 2.0 / 13.0
    c_25_27 = 25.0 / 27.0
    c_2_27 = 2.0 / 27.0
    c_8_10 = 8.0 / 10.0
    c_2_10 = 2.0 / 10.0
    c_2_3 = 2.0 / 3.0
    c_1_3 = 1.0 / 3.0
    c_100_60 = 100.0 / 60.0

    prefix_key: tuple | None = None
    if n >= 16:
        prefix_key = tuple(zip(opens[:-1], closes[:-1], highs[:-1], lows[:-1]))
        with _ENRICH_PREFIX_LOCK:
            p_hit = _ENRICH_PREFIX_CACHE.get(prefix_key)
        if p_hit is not None:
            prefix_inds, st = p_hit
            (
                s5_p,
                s10_p,
                s20_p,
                s60_p,
                ema12_p,
                ema26_p,
                dea_p,
                k_p,
                d_p,
                ag_p,
                al_p,
                atr_p,
                prev_c_p,
            ) = st
            idx = n - 1
            o = opens[idx]
            c = closes[idx]
            h = highs[idx]
            l = lows[idx]

            s5 = s5_p + c - closes[idx - 5]
            s10 = s10_p + c - closes[idx - 10]
            s20 = (s20_p + c) - closes[idx - 20] if idx >= 20 else (s20_p + c)
            s60 = (s60_p + c) - closes[idx - 60] if idx >= 60 else (s60_p + c)

            t = s5 * 20.0
            k = _round(t)
            m5 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 4 : idx + 1]) / 5.0, 2)
            t = s10 * 10.0
            k = _round(t)
            m10 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 9 : idx + 1]) / 10.0, 2)
            m20 = None
            m60 = None
            if idx >= 19:
                t = s20 * 5.0
                k = _round(t)
                m20 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 19 : idx + 1]) / 20.0, 2)
                if idx >= 59:
                    t = s60 * c_100_60
                    k = _round(t)
                    m60 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 59 : idx + 1]) / 60.0, 2)

            ema12 = ema12_p * c_11_13 + c * c_2_13
            ema26 = ema26_p * c_25_27 + c * c_2_27
            dif = ema12 - ema26
            dea = dea_p * c_8_10 + dif * c_2_10
            hist = (dif - dea) * 2.0

            dlt = c - prev_c_p
            if dlt >= 0.0:
                avg_gain = (ag_p * 13.0 + dlt) / 14.0
                avg_loss = al_p * 13.0 / 14.0
            else:
                avg_gain = ag_p * 13.0 / 14.0
                avg_loss = (al_p * 13.0 - dlt) / 14.0
            tr = h - l
            d1 = h - prev_c_p if h >= prev_c_p else prev_c_p - h
            d2 = l - prev_c_p if l >= prev_c_p else prev_c_p - l
            if d1 > tr:
                tr = d1
            if d2 > tr:
                tr = d2
            atr = (atr_p * 13.0 + tr) / 14.0
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsi_val = 100.0 - (100.0 / (1.0 + rs))

            win_start = idx - 8
            low9 = min(lows[win_start : idx + 1])
            high9 = max(highs[win_start : idx + 1])
            rsv = 50.0 if high9 <= low9 else (c - low9) / (high9 - low9) * 100.0
            k_val = c_2_3 * k_p + c_1_3 * rsv
            d_val = c_2_3 * d_p + c_1_3 * k_val
            j_val = 3.0 * k_val - 2.0 * d_val

            to = o * 100.0; ko = _round(to); ro = o if ko / 100.0 == o else (ko / 100.0 if -0.49999 < to - ko < 0.49999 else _round(o, 2))
            tc = c * 100.0; kc = _round(tc); rc = c if kc / 100.0 == c else (kc / 100.0 if -0.49999 < tc - kc < 0.49999 else _round(c, 2))
            th = h * 100.0; kh = _round(th); rh = h if kh / 100.0 == h else (kh / 100.0 if -0.49999 < th - kh < 0.49999 else _round(h, 2))
            tl = l * 100.0; kl = _round(tl); rl = l if kl / 100.0 == l else (kl / 100.0 if -0.49999 < tl - kl < 0.49999 else _round(l, 2))
            td = dif * 1000.0; kd_i = _round(td); rdif = kd_i / 1000.0 if -0.49999 < td - kd_i < 0.49999 else _round(dif, 3)
            tdea = dea * 1000.0; kdea = _round(tdea); rdea = kdea / 1000.0 if -0.49999 < tdea - kdea < 0.49999 else _round(dea, 3)
            tmh = hist * 1000.0; kmh = _round(tmh); rhist = kmh / 1000.0 if -0.49999 < tmh - kmh < 0.49999 else _round(hist, 3)
            tkk = k_val * 100.0; kkk = _round(tkk); rkk = kkk / 100.0 if -0.49999 < tkk - kkk < 0.49999 else _round(k_val, 2)
            tkd = d_val * 100.0; kkd = _round(tkd); rkd = kkd / 100.0 if -0.49999 < tkd - kkd < 0.49999 else _round(d_val, 2)
            tkj = j_val * 100.0; kkj = _round(tkj); rkj = kkj / 100.0 if -0.49999 < tkj - kkj < 0.49999 else _round(j_val, 2)
            trsi = rsi_val * 100.0; krsi = _round(trsi); rrsi = krsi / 100.0 if -0.49999 < trsi - krsi < 0.49999 else _round(rsi_val, 2)
            tatr = atr * 1000.0; katr = _round(tatr); ratr = katr / 1000.0 if -0.49999 < tatr - katr < 0.49999 else _round(atr, 3)

            res_fast = [
                {
                    **bar,
                    "open": pt[0],
                    "close": pt[1],
                    "high": pt[2],
                    "low": pt[3],
                    "ma5": pt[4],
                    "ma10": pt[5],
                    "ma20": pt[6],
                    "ma60": pt[7],
                    "macd_dif": pt[8],
                    "macd_dea": pt[9],
                    "macd_hist": pt[10],
                    "kdj_k": pt[11],
                    "kdj_d": pt[12],
                    "kdj_j": pt[13],
                    "rsi14": pt[14],
                    "atr14": pt[15],
                }
                for bar, pt in zip(raw_bars, prefix_inds)
            ]
            res_fast.append(
                {
                    **raw_bars[idx],
                    "open": ro,
                    "close": rc,
                    "high": rh,
                    "low": rl,
                    "ma5": m5,
                    "ma10": m10,
                    "ma20": m20,
                    "ma60": m60,
                    "macd_dif": rdif,
                    "macd_dea": rdea,
                    "macd_hist": rhist,
                    "kdj_k": rkk,
                    "kdj_d": rkd,
                    "kdj_j": rkj,
                    "rsi14": rrsi,
                    "atr14": ratr,
                }
            )
            return res_fast

    out: list[dict] = [None] * n  # type: ignore[list-item]
    ind_only_prefix: list[tuple] | None = [None] * (n - 1) if prefix_key is not None else None  # type: ignore[list-item]
    saved_state: tuple[float, ...] | None = None

    s5 = 0.0
    s10 = 0.0
    s20 = 0.0
    s60 = 0.0

    c0 = closes[0]
    ema12 = c0
    ema26 = c0
    dif = 0.0
    dea = 0.0
    hist = 0.0
    k_val = 50.0
    d_val = 50.0
    avg_gain = 0.0
    avg_loss = 0.0
    rsi_val = 50.0
    atr = highs[0] - lows[0]
    prev_c = c0
    low9 = lows[0]
    low9_idx = 0
    high9 = highs[0]
    high9_idx = 0

    for idx in range(n):
        o = opens[idx]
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

        m5 = None
        m10 = None
        m20 = None
        m60 = None
        if idx >= 4:
            t = s5 * 20.0
            k = _round(t)
            m5 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 4 : idx + 1]) / 5.0, 2)
            if idx >= 9:
                t = s10 * 10.0
                k = _round(t)
                m10 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 9 : idx + 1]) / 10.0, 2)
                if idx >= 19:
                    t = s20 * 5.0
                    k = _round(t)
                    m20 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 19 : idx + 1]) / 20.0, 2)
                    if idx >= 59:
                        t = s60 * c_100_60
                        k = _round(t)
                        m60 = k / 100.0 if -0.49999 < t - k < 0.49999 else _round(_sum(closes[idx - 59 : idx + 1]) / 60.0, 2)

        if idx > 0:
            ema12 = ema12 * c_11_13 + c * c_2_13
            ema26 = ema26 * c_25_27 + c * c_2_27
            dif = ema12 - ema26
            dea = dea * c_8_10 + dif * c_2_10
            hist = (dif - dea) * 2.0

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
            rsi_val = 100.0 - (100.0 / (1.0 + rs))

        win_start = idx - 8
        if l <= low9:
            low9 = l
            low9_idx = idx
        elif low9_idx < win_start:
            best_l = lows[win_start]
            best_li = win_start
            for j in range(win_start + 1, idx + 1):
                lj = lows[j]
                if lj < best_l:
                    best_l = lj
                    best_li = j
            low9 = best_l
            low9_idx = best_li

        if h >= high9:
            high9 = h
            high9_idx = idx
        elif high9_idx < win_start:
            best_h = highs[win_start]
            best_hi = win_start
            for j in range(win_start + 1, idx + 1):
                hj = highs[j]
                if hj > best_h:
                    best_h = hj
                    best_hi = j
            high9 = best_h
            high9_idx = best_hi

        rsv = 50.0 if high9 <= low9 else (c - low9) / (high9 - low9) * 100.0
        k_val = c_2_3 * k_val + c_1_3 * rsv
        d_val = c_2_3 * d_val + c_1_3 * k_val
        j_val = 3.0 * k_val - 2.0 * d_val
        prev_c = c

        to = o * 100.0; ko = _round(to); ro = o if ko / 100.0 == o else (ko / 100.0 if -0.49999 < to - ko < 0.49999 else _round(o, 2))
        tc = c * 100.0; kc = _round(tc); rc = c if kc / 100.0 == c else (kc / 100.0 if -0.49999 < tc - kc < 0.49999 else _round(c, 2))
        th = h * 100.0; kh = _round(th); rh = h if kh / 100.0 == h else (kh / 100.0 if -0.49999 < th - kh < 0.49999 else _round(h, 2))
        tl = l * 100.0; kl = _round(tl); rl = l if kl / 100.0 == l else (kl / 100.0 if -0.49999 < tl - kl < 0.49999 else _round(l, 2))
        td = dif * 1000.0; kd_i = _round(td); rdif = kd_i / 1000.0 if -0.49999 < td - kd_i < 0.49999 else _round(dif, 3)
        tdea = dea * 1000.0; kdea = _round(tdea); rdea = kdea / 1000.0 if -0.49999 < tdea - kdea < 0.49999 else _round(dea, 3)
        tmh = hist * 1000.0; kmh = _round(tmh); rhist = kmh / 1000.0 if -0.49999 < tmh - kmh < 0.49999 else _round(hist, 3)
        tkk = k_val * 100.0; kkk = _round(tkk); rkk = kkk / 100.0 if -0.49999 < tkk - kkk < 0.49999 else _round(k_val, 2)
        tkd = d_val * 100.0; kkd = _round(tkd); rkd = kkd / 100.0 if -0.49999 < tkd - kkd < 0.49999 else _round(d_val, 2)
        tkj = j_val * 100.0; kkj = _round(tkj); rkj = kkj / 100.0 if -0.49999 < tkj - kkj < 0.49999 else _round(j_val, 2)
        trsi = rsi_val * 100.0; krsi = _round(trsi); rrsi = krsi / 100.0 if -0.49999 < trsi - krsi < 0.49999 else _round(rsi_val, 2)
        tatr = atr * 1000.0; katr = _round(tatr); ratr = katr / 1000.0 if -0.49999 < tatr - katr < 0.49999 else _round(atr, 3)

        out[idx] = {
            **raw_bars[idx],
            "open": ro,
            "close": rc,
            "high": rh,
            "low": rl,
            "ma5": m5,
            "ma10": m10,
            "ma20": m20,
            "ma60": m60,
            "macd_dif": rdif,
            "macd_dea": rdea,
            "macd_hist": rhist,
            "kdj_k": rkk,
            "kdj_d": rkd,
            "kdj_j": rkj,
            "rsi14": rrsi,
            "atr14": ratr,
        }
        if ind_only_prefix is not None and idx < n - 1:
            ind_only_prefix[idx] = (
                ro,
                rc,
                rh,
                rl,
                m5,
                m10,
                m20,
                m60,
                rdif,
                rdea,
                rhist,
                rkk,
                rkd,
                rkj,
                rrsi,
                ratr,
            )
            if idx == n - 2:
                saved_state = (
                    s5,
                    s10,
                    s20,
                    s60,
                    ema12,
                    ema26,
                    dea,
                    k_val,
                    d_val,
                    avg_gain,
                    avg_loss,
                    atr,
                    prev_c,
                )

    if prefix_key is not None and ind_only_prefix is not None and saved_state is not None:
        with _ENRICH_PREFIX_LOCK:
            if len(_ENRICH_PREFIX_CACHE) >= _ENRICH_PREFIX_MAX and prefix_key not in _ENRICH_PREFIX_CACHE:
                _trim_cache_oldest(_ENRICH_PREFIX_CACHE, (_ENRICH_PREFIX_MAX * 3) // 4)
            _ENRICH_PREFIX_CACHE[prefix_key] = (tuple(ind_only_prefix), saved_state)
    return out


def compute_price_levels(bars: list[dict], current_price: float, mode: str = "swing") -> dict:
    """结合均线、近期高低点与 ATR 波动幅度计算随周期重算的介入区间、支撑位、压力位与止损参考位。"""
    if mode not in MODES:
        raise ValueError("评分周期须为 swing 或 trend")
    price = _finite_default(current_price, 0.0)
    if price <= 0.0:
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
    atr_f = _finite_default(last.get("atr14"), price * 0.028)
    min_atr = price * 0.012
    atr = atr_f if atr_f >= min_atr else min_atr

    # 单遍原地索引区间扫描求近期高低点，彻底消除切片拷贝与多层 map 迭代器分配
    if mode == "swing":
        low_start = n_bars - 12 if n_bars > 12 else 0
        high_start = n_bars - 20 if n_bars > 20 else 0
        look_high = -math.inf
        look_low = math.inf
        for i in range(high_start, low_start):
            bh = _finite_or(bars[i].get("high"))
            if bh is not None and bh > look_high:
                look_high = bh
        for i in range(low_start, n_bars):
            b = bars[i]
            bh = _finite_or(b.get("high"))
            bl = _finite_or(b.get("low"))
            if bh is not None and bh > look_high:
                look_high = bh
            if bl is not None and bl < look_low:
                look_low = bl
        cap = price * 1.01
        best_anchor = -math.inf
        f10 = _finite_or(last.get("ma10"))
        if f10 is not None and f10 <= cap and f10 > best_anchor:
            best_anchor = f10
        f20 = _finite_or(last.get("ma20"))
        if f20 is not None and f20 <= cap and f20 > best_anchor:
            best_anchor = f20
        if look_low < math.inf and look_low <= cap and look_low > best_anchor:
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
            bh = _finite_or(bars[i].get("high"))
            if bh is not None and bh > look_high:
                look_high = bh
        for i in range(low_start, n_bars):
            b = bars[i]
            bh = _finite_or(b.get("high"))
            bl = _finite_or(b.get("low"))
            if bh is not None and bh > look_high:
                look_high = bh
            if bl is not None and bl < look_low:
                look_low = bl
        cap = price * 1.015
        best_anchor = -math.inf
        f20 = _finite_or(last.get("ma20"))
        if f20 is not None and f20 <= cap and f20 > best_anchor:
            best_anchor = f20
        f60 = _finite_or(last.get("ma60"))
        if f60 is not None and f60 <= cap and f60 > best_anchor:
            best_anchor = f60
        if look_low < math.inf and look_low <= cap and look_low > best_anchor:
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
    roe = _finite_or(roe)
    pe = _finite_or(pe)
    pb = _finite_or(pb)
    revenue_yoy = _finite_or(revenue_yoy)
    profit_yoy = _finite_or(profit_yoy)
    total_mv_yi = _finite_or(total_mv_yi)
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
            if (profit_yoy is not None and profit_yoy <= -15.0) or (
                revenue_yoy is not None and revenue_yoy <= -10.0
            ):
                # 低 PE 叠加业绩明显下滑时按价值陷阱扣分，避免误给安全边际加分
                score -= 6.0
                risks.insert(0, "低市盈率伴随业绩下滑，警惕基本面价值陷阱")
            elif (profit_yoy is None or profit_yoy > -10.0) and (roe is None or roe >= 6.0):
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

        if 0 < pe <= 55.0 and profit_yoy is not None and profit_yoy >= 20.0 and (roe is None or roe >= 12.0):
            peg = pe / profit_yoy
            if peg <= 1.10:
                score += 7.0
                bulls.insert(0, f"PEG 约 {peg:.2f}（PE {pe:.1f} / 净利增速 +{profit_yoy:.1f}%），成长与估值匹配度高")

    if pb is not None:
        if 0 < pb <= 2.2 and (roe is None or roe >= 8.0):
            score += 5.0
        elif pb > 12.0 and (roe is None or roe < 15.0):
            score -= 5.0

    if total_mv_yi is not None and total_mv_yi >= 500.0:
        score += 3.0

    return (0.0 if score < 0.0 else (100.0 if score > 100.0 else score)), bulls, risks


def _refine_trend_fundamental(
    fund_raw: float,
    *,
    pe: float | None,
    pb: float | None,
    roe: float | None,
    profit_yoy: float | None,
    is_st: bool,
) -> float:
    """中线趋势（20-60日）专属 QARP 基本面细分：强化合理估值盈利质量区分度，抑制高估无成长风险；不影响短线 swing。"""
    if is_st:
        return fund_raw
    pe = _finite_or(pe)
    pb = _finite_or(pb)
    roe = _finite_or(roe)
    profit_yoy = _finite_or(profit_yoy)
    adj = 0.0
    if pe is not None:
        if roe is not None and (profit_yoy is None or profit_yoy > -10.0):
            if 0.0 < pe <= 16.0 and roe >= 12.0:
                adj += 5.0
            elif 0.0 < pe <= 28.0 and roe >= 18.0:
                adj += 6.0
        if pe > 60.0 and (profit_yoy is None or profit_yoy < 30.0):
            adj -= 6.0
    if pb is not None and pb > 8.0 and (roe is None or roe < 18.0):
        adj -= 4.0
    return _clamp(fund_raw + adj)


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


_BAR_SCORE_LOCK = threading.Lock()
_BAR_SCORE_CACHE: dict[tuple, dict] = {}
_BAR_SCORE_CACHE_MAX = 4096

_POOL_SCORE_LOCK = threading.Lock()
# 按 (mode, code) 槽位原地覆写：(input_sig, cloned_result)，消除全市场跳价导致的缓存膨胀与整表清空抖动
_POOL_SCORE_CACHE: dict[tuple[str, str], tuple[tuple, dict]] = {}
_POOL_SCORE_CACHE_MAX = 16384


def _clone_bar_score(s: dict) -> dict:
    return {
        **s,
        "dimensions": dict(s["dimensions"]),
        "levels": dict(s["levels"]),
        "highlights": list(s["highlights"]),
        "risks": list(s["risks"]),
        "metrics_ext": dict(s["metrics_ext"]) if isinstance(s.get("metrics_ext"), dict) else None,
    }


def _clone_pool_score(s: dict) -> dict:
    return {
        **s,
        "dimensions": dict(s["dimensions"]),
        "levels": dict(s["levels"]),
    }


def _build_action_guide(
    setup_tag: str,
    levels: dict,
    *,
    is_st: bool,
    tradable: bool,
) -> str:
    if is_st or not tradable:
        return "风险警示或停牌状态，当前不建议介入，优先回避观望"
    entry_low = levels.get("entry_low")
    entry_high = levels.get("entry_high")
    support = levels.get("support_price")
    stop_loss = levels.get("stop_loss_price")
    if support is None or stop_loss is None or entry_low is None or entry_high is None:
        return "当前缺少有效报价与参考点位，建议待行情恢复后再评估"
    if setup_tag == "乖离过热":
        return f"短线涨幅偏离均线过大，切勿追高，等回踩 {support} 元缩量再看"
    if setup_tag == "破位防守":
        return f"趋势偏弱处于空头压制，先防守观望，待放量站回支撑位再评估"
    if setup_tag == "缩量回踩":
        return f"缩量回踩承接良好，可在 {entry_low}–{entry_high} 元区间分批关注，跌破 {stop_loss} 元止损"
    if setup_tag == "超跌企稳":
        return f"短线超跌初现企稳，可轻仓在 {entry_low}–{entry_high} 元观察反弹，破 {stop_loss} 元止损"
    if setup_tag == "主升顺势":
        return f"可在 {entry_low}–{entry_high} 元区间观察承接，跌破 {stop_loss} 元止损"
    return f"当前箱体整理，建议观望或等回踩 {support} 元缩量企稳再看，破 {stop_loss} 元放弃"


def _pool_score_to_bar_score(ps: dict, detail: dict, mode: str) -> dict:
    """将快照评分结果补齐为与 score_stock_with_bars 100% 同构的字典，避免下游缺键崩溃。"""
    mode_label = "短线波段(5-10日)" if mode == "swing" else "中线趋势(20-60日)"
    total_score = ps["total_score"]
    rating = ps["rating"]
    rating_label = ps["rating_label"]
    levels = dict(ps["levels"])
    has_levels = (
        levels.get("entry_low") is not None
        and levels.get("entry_high") is not None
        and levels.get("support_price") is not None
        and levels.get("resistance_price") is not None
        and levels.get("stop_loss_price") is not None
    )
    if not has_levels:
        verdict = (
            f"{mode_label}综合评分 {total_score} 分（{rating_label}）："
            "当前缺少有效 K 线或最新报价，已按可用盘口与基本面快照生成参考结论，建议待行情恢复后再评估点位。"
        )
    elif rating == "strong_bull":
        verdict = f"{mode_label}综合评分 {total_score} 分（{rating_label}）：趋势与量价共振向上，可关注 {levels['entry_low']}–{levels['entry_high']} 元支撑带承接，上方目标看 {levels['resistance_price']} 元，跌破 {levels['stop_loss_price']} 元严格止损。"
    elif rating == "pullback_watch":
        verdict = f"{mode_label}综合评分 {total_score} 分（{rating_label}）：整体结构稳健，建议不追高、耐心等回踩 {levels['support_price']} 元附近缩量企稳再介入，破 {levels['stop_loss_price']} 元放弃。"
    elif rating == "neutral":
        verdict = f"{mode_label}综合评分 {total_score} 分（{rating_label}）：多空力量均衡，当前处于 {levels['support_price']}–{levels['resistance_price']} 元箱体震荡，宜等放量方向选择。"
    else:
        verdict = f"{mode_label}综合评分 {total_score} 分（{rating_label}）：均线或量价结构偏弱，右侧企稳信号出现前建议观望回避。"

    chg20_val = _finite_or(detail.get("chg_20d"))
    return {
        "mode": mode,
        "mode_label": mode_label,
        "total_score": total_score,
        "rating": rating,
        "rating_label": rating_label,
        "rating_tone": ps["rating_tone"],
        "setup_tag": ps["setup_tag"],
        "action_guide": ps["action_guide"],
        "metrics_ext": {
            "bias20_pct": None,
            "efficiency_20d": None,
            "drawdown_60d_pct": None,
        },
        "dimensions": dict(ps["dimensions"]),
        "levels": levels,
        "chg_5d": ps.get("chg_5d"),
        "chg_20d": round(chg20_val, 2) if chg20_val is not None else None,
        "highlights": [ps["highlight"]] if ps.get("highlight") else [],
        "risks": [ps["risk"]] if ps.get("risk") else [],
        "verdict": verdict,
    }


def score_stock_with_bars(detail: dict, enriched_bars: list[dict], mode: str = "swing") -> dict:
    """基于完整复权 K 线指标与实时财务盘口数据，计算 0-100 四维评分、分级结论与关键点位（全输入指纹纯函数记忆化加速）。"""
    if mode not in MODES:
        raise ValueError("评分周期须为 swing 或 trend")
    if not enriched_bars:
        return _pool_score_to_bar_score(score_pool_item(detail, mode=mode), detail, mode)

    n_bars = len(enriched_bars)
    last = enriched_bars[-1]
    prev = enriched_bars[-2] if n_bars >= 2 else last
    b6 = enriched_bars[-6] if n_bars >= 6 else None
    b21 = enriched_bars[-21] if n_bars >= 21 else None
    b61 = enriched_bars[-61] if n_bars >= 61 else None
    is_st = bool(detail.get("is_st", False))
    tradable = bool(detail.get("tradable", True))
    price_raw = detail.get("price")

    # 依次从实时价、末根收盘价、历史最近有效收盘价与昨收价解析正有限价格；全缺失时走同构快照回退
    price_cand = _finite_or(price_raw)
    if price_cand is None or price_cand <= 0.0:
        price_cand = _finite_or(last.get("close"))
    if price_cand is None or price_cand <= 0.0:
        for b in reversed(enriched_bars[:-1]):
            cand = _finite_or(b.get("close"))
            if cand is not None and cand > 0.0:
                price_cand = cand
                break
    if price_cand is None or price_cand <= 0.0:
        prev_cand = _finite_or(detail.get("prev_close"))
        if prev_cand is not None and prev_cand > 0.0:
            price_cand = prev_cand
    if price_cand is None or price_cand <= 0.0:
        return _pool_score_to_bar_score(score_pool_item(detail, mode=mode), detail, mode)
    price = price_cand

    hl_win = enriched_bars[-60:] if n_bars > 60 else enriched_bars
    er_span = min(20, n_bars - 1)
    er_win = enriched_bars[-(er_span + 1) :] if er_span > 0 else enriched_bars[-1:]
    cache_key = (
        mode,
        is_st,
        tradable,
        price,
        detail.get("volume_ratio"),
        detail.get("trade_date"),
        detail.get("pct_change"),
        detail.get("turnover_rate"),
        detail.get("roe"),
        detail.get("pe_dynamic"),
        detail.get("pb"),
        detail.get("revenue_yoy"),
        detail.get("net_profit_yoy"),
        detail.get("total_mv_yi"),
        n_bars,
        last.get("date"),
        last.get("close"),
        last.get("high"),
        last.get("low"),
        last.get("volume"),
        last.get("pct_change"),
        last.get("ma5"),
        last.get("ma10"),
        last.get("ma20"),
        last.get("ma60"),
        last.get("macd_dif"),
        last.get("macd_dea"),
        last.get("macd_hist"),
        last.get("rsi14"),
        last.get("kdj_k"),
        last.get("kdj_d"),
        last.get("atr14"),
        prev.get("macd_dif"),
        prev.get("macd_dea"),
        prev.get("macd_hist"),
        b6.get("ma20") if b6 is not None else None,
        b6.get("close") if b6 is not None else None,
        b21.get("close") if b21 is not None else None,
        b61.get("close") if b61 is not None else None,
        tuple(b.get("volume") for b in enriched_bars[-6:-1]),
        tuple((b.get("high"), b.get("low")) for b in hl_win),
        tuple(b.get("close") for b in er_win),
    )
    try:
        with _BAR_SCORE_LOCK:
            hit = _BAR_SCORE_CACHE.get(cache_key)
        if hit is not None:
            return _clone_bar_score(hit)
        cacheable_key = True
    except TypeError:
        cacheable_key = False

    bulls: list[str] = []
    risks: list[str] = []
    ma5 = _finite_or(last.get("ma5"))
    ma10 = _finite_or(last.get("ma10"))
    ma20 = _finite_or(last.get("ma20"))
    ma60 = _finite_or(last.get("ma60"))
    pct = _finite_or(detail.get("pct_change"))
    if pct is None:
        pct = _finite_default(last.get("pct_change"), 0.0)
    c5 = _finite_default(enriched_bars[-6].get("close"), 0.0) if n_bars >= 6 else 0.0
    chg5_raw = (price / c5 - 1.0) * 100.0 if c5 > 0.0 else pct
    chg5 = chg5_raw if math.isfinite(chg5_raw) else pct
    c20 = _finite_default(enriched_bars[-21].get("close"), 0.0) if n_bars >= 21 else 0.0
    chg20_raw = (price / c20 - 1.0) * 100.0 if c20 > 0.0 else chg5
    chg20 = chg20_raw if math.isfinite(chg20_raw) else chg5
    c60 = _finite_default(b61.get("close"), 0.0) if b61 is not None else 0.0
    chg60_raw = (price / c60 - 1.0) * 100.0 if c60 > 0.0 else chg20
    chg60 = chg60_raw if math.isfinite(chg60_raw) else chg20
    is_trend_mode = mode == "trend"

    # 近 20 日 Kaufman 趋势效率系数与已实现波动率（纯因果窗口），衡量走势平滑度与筹码锁定质量
    vol20: float | None = None
    if er_span > 0:
        er_closes = [c for b in er_win[:-1] if (c := _finite_or(b.get("close"))) is not None] + [price]
        if len(er_closes) >= 2:
            net_move = abs(price - er_closes[0])
            path_move = sum(abs(er_closes[i] - er_closes[i - 1]) for i in range(1, len(er_closes)))
            er20 = min(1.0, net_move / path_move) if path_move > 1e-9 else 0.5
            rets20 = [
                er_closes[i] / er_closes[i - 1] - 1.0
                for i in range(1, len(er_closes))
                if er_closes[i - 1] > 0.0
            ]
            if len(rets20) >= 5:
                mu20 = sum(rets20) / len(rets20)
                var20 = sum((r - mu20) ** 2 for r in rets20) / (len(rets20) - 1)
                if math.isfinite(var20) and var20 >= 0.0:
                    vol20 = math.sqrt(var20)
        else:
            er20 = 0.5
    else:
        er20 = 0.5

    # 近 60 日高点回撤幅度与 MA20 乖离率
    highs60 = [h for b in hl_win if (h := _finite_or(b.get("high"))) is not None and h > 0.0]
    high60 = max(highs60) if highs60 else price
    dd60 = max(0.0, 1.0 - price / high60) if high60 > 0.0 else 0.0
    bias20_raw = ((price / ma20 - 1.0) * 100.0) if (ma20 is not None and ma20 > 0.0) else None
    bias20_pct = bias20_raw if (bias20_raw is not None and math.isfinite(bias20_raw)) else None

    # 1. 趋势强度 (0-100)
    # 中线趋势采用去饱和基线（38），为平滑趋势效率 er20 留出头部区分空间
    trend = 38.0 if is_trend_mode else 46.0
    if ma5 is not None and price >= ma5:
        trend += 7.0 if is_trend_mode else 9.0
    if ma10 is not None and price >= ma10:
        trend += 7.0 if is_trend_mode else 9.0
    if ma20 is not None:
        if price >= ma20:
            trend += 13.0 if is_trend_mode else 14.0
        else:
            trend -= 10.0
    if ma60 is not None:
        if price >= ma60:
            trend += 13.0 if is_trend_mode else 12.0
        else:
            trend -= 10.0 if is_trend_mode else 8.0
    if ma5 is not None and ma20 is not None and ma60 is not None:
        if ma5 > ma20 > ma60:
            trend += 8.0 if is_trend_mode else 10.0
            bulls.append("MA5 / MA20 / MA60 呈标准多头排列，中期上升通道保持完好")
        elif ma5 < ma20 < ma60 and price < ma20:
            trend -= 12.0
            risks.append("股价运行于 20 日与 60 日均线下方，均线空头压制明显")

    if len(enriched_bars) >= 6 and ma20 is not None:
        base_ma20 = _finite_or(enriched_bars[-6].get("ma20"))
        if base_ma20 is not None and base_ma20 > 0.0:
            slope20 = (ma20 / base_ma20 - 1.0) * 100.0
            trend += _clamp(slope20 * 2.2, -8.0, 8.0)

    is_uptrend_ma20 = ma20 is not None and price >= ma20 and chg20 > 0.0
    trend_struct_penalty = 0.0
    if is_trend_mode:
        if is_uptrend_ma20:
            trend += _clamp((er20 - 0.25) * 30.0, -6.0, 14.0)
            if er20 >= 0.40:
                bulls.append(f"近20日趋势效率 {er20:.2f}，上升斜率平滑、筹码锁定稳健")
        elif er20 < 0.18:
            trend_struct_penalty += 6.0
        if dd60 >= 0.22:
            trend_struct_penalty += 6.0
            risks.append(f"距近60日高点回撤 {dd60 * 100.0:.1f}%，上方套牢盘仍需消化")
        if chg60 < -10.0 and chg5 > 8.0:
            trend_struct_penalty += 8.0
            risks.append(f"近60日仍跌 {chg60:.1f}% 仅近5日急拉 +{chg5:.1f}%，防范弱势反抽诱多")
    else:
        if is_uptrend_ma20:
            if er20 >= 0.42:
                trend += 6.0
                bulls.append(f"近20日趋势效率 {er20:.2f}，上升斜率平滑、筹码锁定稳健")
            elif er20 < 0.18:
                trend_struct_penalty += 6.0
        if dd60 >= 0.22:
            trend_struct_penalty += 6.0
            risks.append(f"距近60日高点回撤 {dd60 * 100.0:.1f}%，上方套牢盘仍需消化")
        elif is_uptrend_ma20 and dd60 <= 0.06 and ma60 is not None and price >= ma60:
            trend += 3.0

    dif = _finite_default(last.get("macd_dif"), 0.0)
    dea = _finite_default(last.get("macd_dea"), 0.0)
    hist = _finite_default(last.get("macd_hist"), 0.0)
    prev_dif = _finite_default(prev.get("macd_dif"), 0.0)
    prev_dea = _finite_default(prev.get("macd_dea"), 0.0)
    prev_hist = _finite_default(prev.get("macd_hist"), 0.0)
    if dif > dea:
        trend += 7.0
        if prev_dif <= prev_dea:
            bulls.append("MACD 日线刚刚形成金叉，短线多头动能拐头向上")
        elif hist > prev_hist and dif > 0:
            bulls.append("MACD 零轴上方红柱持续放大，趋势动能强化")
    else:
        trend -= 6.0
        if prev_dif >= prev_dea:
            risks.append("MACD 出现死叉信号，短线存在获利盘消化压力")
    # 结构性扣分（宽幅低效拉锯 / 60日深回撤套牢）在正向封顶后扣减，避免被均线满分冗余吞没
    trend_score = round(_clamp(_clamp(trend) - trend_struct_penalty))

    # 2. 量价配合 (0-100)
    vol_score = 52.0
    vols = [v for b in enriched_bars[-6:-1] if (v := _finite_or(b.get("volume"))) is not None and v >= 0.0]
    last_vol = _finite_or(last.get("volume"))
    avg_vol5 = (sum(vols) / len(vols)) if vols else (last_vol if (last_vol is not None and last_vol > 0.0) else 1.0)
    cur_vol = last_vol if (last_vol is not None and last_vol >= 0.0) else avg_vol5
    vol_ratio_calc = cur_vol / max(avg_vol5, 1.0)
    # 若上游缺失实时量比且盘中半根 K 线成交量偏低，不误判为全天缩量（保守回退 1.0）。
    vr_detail = _finite_or(detail.get("volume_ratio"))
    if vr_detail is not None:
        vr = vr_detail
    elif detail.get("trade_date") == last.get("date") and vol_ratio_calc < 0.85:
        vr = 1.0
    else:
        vr = vol_ratio_calc
    turnover = _finite_or(detail.get("turnover_rate"))

    overheat_bias_th = 16.0 if is_trend_mode else 13.0
    overheat_rsi_th = 80.0 if is_trend_mode else 78.0
    is_overheated_bias = bias20_pct is not None and bias20_pct > overheat_bias_th
    if pct >= 1.8 and vr >= 1.25:
        if is_overheated_bias:
            # 均线乖离过热后的放量急拉视为追高分歧风险，不再给予满额放量启动加分
            vol_score += 4.0 if is_trend_mode else -4.0
        else:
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

    high_p = _finite_default(last.get("high"), price)
    low_p = _finite_default(last.get("low"), price)
    if high_p > low_p:
        close_pos = (price - low_p) / (high_p - low_p)
        vol_score += (close_pos - 0.5) * 14.0

    if turnover is not None:
        if 1.5 <= turnover <= 12.0:
            vol_score += 8.0
        elif turnover > 24.0:
            vol_score -= 10.0
            risks.append(f"日换手率高达 {turnover:.1f}%，筹码博弈剧烈注意追高波动")
        elif turnover < 0.35:
            vol_score -= 6.0
    if is_trend_mode and vol20 is not None and vol20 >= 0.048:
        vol_score -= 8.0
    volume_score = round(_clamp(vol_score))

    # 3. 动量位置 (0-100)
    mom = 50.0
    rsi = _finite_default(last.get("rsi14"), 50.0)

    if is_trend_mode:
        # 中线趋势适度降低 5 日短线噪声、提高 20 日中期趋势权重，并放宽中期过热阈值至 bias20>16% / RSI>80
        mom += _clamp(chg5 * 1.30, -14.0, 15.0)
        mom += _clamp(chg20 * 0.72, -14.0, 17.0)
        if bias20_pct is not None and bias20_pct > overheat_bias_th:
            mom -= min(10.0, (bias20_pct - overheat_bias_th) * 0.8 + 3.0)
            risks.insert(0, f"股价偏离20日均线 +{bias20_pct:.1f}%，中期乖离过热切勿追高")
        if 50.0 <= rsi <= 69.0:
            mom += 12.0
        elif 30.0 <= rsi <= 42.0 and pct >= -0.5:
            mom += 7.0
            bulls.append(f"RSI(14) 处于 {rsi:.1f} 低位企稳区，具备超跌修复空间")
        elif rsi > overheat_rsi_th:
            mom -= 12.0
            risks.append(f"RSI(14) 升至 {rsi:.1f} 超买区间，短线不宜盲目追涨")
        elif rsi < 28.0:
            mom -= 10.0
    else:
        mom += _clamp(chg5 * 1.4, -14.0, 16.0)
        mom += _clamp(chg20 * 0.65, -14.0, 16.0)

        if bias20_pct is not None:
            if 0.0 <= bias20_pct <= 6.5 and (ma60 is None or ma20 >= ma60):
                mom += 4.0
            elif bias20_pct > overheat_bias_th:
                mom -= min(15.0, (bias20_pct - overheat_bias_th) * 1.1 + 5.0)
                risks.insert(0, f"股价偏离20日均线 +{bias20_pct:.1f}%，短线乖离过热切勿追高")

        if 50.0 <= rsi <= 69.0:
            mom += 12.0
        elif 30.0 <= rsi <= 42.0 and pct >= -0.5:
            mom += 7.0
            bulls.append(f"RSI(14) 处于 {rsi:.1f} 低位企稳区，具备超跌修复空间")
        elif rsi > overheat_rsi_th:
            mom -= 12.0
            risks.append(f"RSI(14) 升至 {rsi:.1f} 超买区间，短线不宜盲目追涨")
        elif rsi < 28.0:
            mom -= 10.0

    kdj_k = _finite_default(last.get("kdj_k"), 50.0)
    kdj_d = _finite_default(last.get("kdj_d"), 50.0)
    if kdj_k > kdj_d and kdj_k < 80.0:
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
    if is_trend_mode:
        fund_raw = _refine_trend_fundamental(
            fund_raw,
            pe=detail.get("pe_dynamic"),
            pb=detail.get("pb"),
            roe=detail.get("roe"),
            profit_yoy=detail.get("net_profit_yoy"),
            is_st=is_st,
        )
    fundamental_score = round(fund_raw)
    bulls.extend(f_bulls)
    if f_risks and "价值陷阱" in f_risks[0]:
        risks.insert(0, f_risks[0])
        risks.extend(f_risks[1:])
    else:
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
    if is_overheated_bias and rating == "strong_bull":
        rating = "pullback_watch"
    levels = compute_price_levels(enriched_bars, price, mode=mode)

    if is_st or not tradable or rating == "avoid":
        setup_tag = "破位防守"
    elif (bias20_pct is not None and bias20_pct > overheat_bias_th) or rsi > overheat_rsi_th:
        setup_tag = "乖离过热"
    elif -2.2 <= pct <= 0.8 and vr <= 0.85 and ma20 is not None and price >= float(ma20) * 0.985:
        setup_tag = "缩量回踩"
    elif 30.0 <= rsi <= 42.0 and pct >= -0.5:
        setup_tag = "超跌企稳"
    elif rating == "strong_bull" or (ma20 is not None and price >= float(ma20) and trend_score >= 68):
        setup_tag = "主升顺势"
    elif rating == "pullback_watch" and ma20 is not None and price >= float(ma20) * 0.985 and vr <= 1.0:
        setup_tag = "缩量回踩"
    else:
        setup_tag = "箱体观望"

    action_guide = _build_action_guide(setup_tag, levels, is_st=is_st, tradable=tradable)
    metrics_ext = {
        "bias20_pct": round(bias20_pct, 2) if (bias20_pct is not None and math.isfinite(bias20_pct)) else None,
        "efficiency_20d": round(er20, 2),
        "drawdown_60d_pct": round(dd60 * 100.0, 2),
    }

    if not bulls:
        bulls.append(f"近20日涨跌幅 {chg20:+.2f}%，当前围绕关键支撑位 {levels['support_price']} 元整理")
    if not risks:
        risks.append(f"若有效跌破止损参考位 {levels['stop_loss_price']} 元，需防范趋势转弱风险")

    # 避免技术面条目过多时将关键基本面（如 GARP PEG）亮点完全截断
    if f_bulls and len(bulls) > 4:
        tech_bull_cnt = len(bulls) - len(f_bulls)
        picked_bulls = (bulls[:3] + [f_bulls[0]]) if tech_bull_cnt >= 4 else bulls[:4]
    else:
        picked_bulls = bulls[:4]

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

    res_dict = {
        "mode": mode,
        "mode_label": mode_label,
        "total_score": total_score,
        "rating": rating,
        "rating_label": meta["label"],
        "rating_tone": meta["tone"],
        "setup_tag": setup_tag,
        "action_guide": action_guide,
        "metrics_ext": metrics_ext,
        "dimensions": {
            "trend": trend_score,
            "volume": volume_score,
            "momentum": momentum_score,
            "fundamental": fundamental_score,
        },
        "levels": levels,
        "chg_5d": round(chg5, 2),
        "chg_20d": round(chg20, 2),
        "highlights": picked_bulls,
        "risks": risks[:3],
        "verdict": verdict,
    }
    if cacheable_key:
        cloned_bar = _clone_bar_score(res_dict)
        with _BAR_SCORE_LOCK:
            if len(_BAR_SCORE_CACHE) >= _BAR_SCORE_CACHE_MAX and cache_key not in _BAR_SCORE_CACHE:
                _trim_cache_oldest(_BAR_SCORE_CACHE, (_BAR_SCORE_CACHE_MAX * 3) // 4)
            _BAR_SCORE_CACHE[cache_key] = cloned_bar
    return res_dict


def _pool_item_slot_and_sig(item: dict, mode: str) -> tuple[tuple[str, str], tuple]:
    ig = item.get
    code_val = ig("code")
    if not isinstance(code_val, str) or not code_val:
        raise KeyError("code")
    slot = (mode, code_val)
    sig = (
        _clean_label(ig("name")),
        _clean_industry(ig("industry")),
        bool(ig("is_st", False)),
        bool(ig("tradable", True)),
        ig("price"),
        ig("pct_change"),
        ig("chg_5d"),
        ig("chg_60d"),
        ig("volume_ratio"),
        ig("turnover_rate"),
        ig("high"),
        ig("low"),
        ig("pe_dynamic"),
        ig("pb"),
        ig("roe"),
        ig("revenue_yoy"),
        ig("net_profit_yoy"),
        ig("total_mv_yi"),
    )
    return slot, sig


def _score_pool_item_uncached(item: dict, mode: str) -> dict:
    _round = round
    isfinite = math.isfinite
    item_get = item.get

    is_st = bool(item_get("is_st", False))
    tradable = bool(item_get("tradable", True))
    price_clean = _finite_or(item_get("price"))
    price = price_clean if (price_clean is not None and price_clean > 0.0) else 0.0
    pct_clean = _finite_or(item_get("pct_change"))
    pct = pct_clean if pct_clean is not None else 0.0
    chg5 = _finite_or(item_get("chg_5d"))
    chg60 = _finite_or(item_get("chg_60d"))
    vr_raw = _finite_or(item_get("volume_ratio"))
    vr_clean = vr_raw if (vr_raw is not None and vr_raw >= 0.0) else None
    tr_raw = _finite_or(item_get("turnover_rate"))
    tr_clean = tr_raw if (tr_raw is not None and tr_raw >= 0.0) else None
    high_clean = _finite_or(item_get("high"))
    high_p = high_clean if (high_clean is not None and high_clean > 0.0) else price
    low_clean = _finite_or(item_get("low"))
    low_p = low_clean if (low_clean is not None and low_clean > 0.0) else price

    # 1. 趋势分：以中期 chg60 为锚，消除弱势反抽虚高
    is_trend_mode = mode == "trend"
    if chg60 is not None and chg5 is not None:
        if is_trend_mode:
            t_c60 = chg60 * 0.65
            t_c5 = chg5 * 1.25
            trend = (
                50.0
                + (-24.0 if t_c60 < -24.0 else (26.0 if t_c60 > 26.0 else t_c60))
                + (-16.0 if t_c5 < -16.0 else (18.0 if t_c5 > 18.0 else t_c5))
            )
        else:
            t_c60 = chg60 * 0.80
            t_c5 = chg5 * 0.45
            trend = (
                50.0
                + (-26.0 if t_c60 < -26.0 else (28.0 if t_c60 > 28.0 else t_c60))
                + (-8.0 if t_c5 < -8.0 else (10.0 if t_c5 > 10.0 else t_c5))
            )
        if pct > 0.0 and chg5 > 0.0 and chg60 > 0.0:
            trend += 6.0
        if chg60 < -10.0 and chg5 > 10.0:
            trend -= 6.0
    elif chg60 is not None:
        t_c60 = chg60 * (0.65 if is_trend_mode else 0.80)
        lo_c60, hi_c60 = (-24.0, 26.0) if is_trend_mode else (-26.0, 28.0)
        trend = 50.0 + (lo_c60 if t_c60 < lo_c60 else (hi_c60 if t_c60 > hi_c60 else t_c60))
        if pct > 0.0 and chg60 > 0.0:
            trend += 4.0
    elif chg5 is not None:
        t_c5 = chg5 * (1.25 if is_trend_mode else 1.15)
        trend = 50.0 + (-16.0 if t_c5 < -16.0 else (18.0 if t_c5 > 18.0 else t_c5))
        if pct > 0.0 and chg5 > 0.0:
            trend += 4.0
    else:
        t_pct = pct * 2.2
        trend = 50.0 + (-14.0 if t_pct < -14.0 else (16.0 if t_pct > 16.0 else t_pct))
    trend_score = _round(0.0 if trend < 0.0 else (100.0 if trend > 100.0 else trend))

    # 2. 量价分（缺失换手率或量比时不再编造默认数值加减分，严格保留合法 0.0）
    vol = 52.0
    if vr_clean is not None and vr_clean > 0.0 and pct >= 1.5 and vr_clean >= 1.2:
        vol += 20.0
    elif (
        vr_clean is not None
        and vr_clean > 0.0
        and -2.0 <= pct <= 0.8
        and vr_clean <= 0.85
        and (chg60 is None or chg60 > 0.0)
    ):
        vol += 13.0
    elif vr_clean is not None and vr_clean > 0.0 and pct <= -2.5 and vr_clean >= 1.3:
        vol -= 18.0
    elif pct > 0.0:
        vol += 6.0
    if high_p > low_p:
        vol += ((price - low_p) / (high_p - low_p) - 0.5) * 12.0
    if tr_clean is not None and tr_clean >= 0.0:
        if 1.5 <= tr_clean <= 12.0:
            vol += 7.0
        elif tr_clean > 24.0:
            vol -= 9.0
    if is_trend_mode and price > 0.0 and high_p > low_p and (high_p - low_p) / price >= 0.075:
        vol -= 6.0
    volume_score = _round(0.0 if vol < 0.0 else (100.0 if vol > 100.0 else vol))

    # 3. 动量分：抑制短线急拉过热，奖励中期多头下的温和缩量回踩
    pool_overheat_chg5 = 18.0 if is_trend_mode else 14.0
    m_pct = pct * 2.0
    if is_trend_mode:
        if chg5 is not None:
            m_c5 = chg5 * 1.8
            mom = (
                50.0
                + (-22.0 if m_c5 < -22.0 else (24.0 if m_c5 > 24.0 else m_c5))
                + (-14.0 if m_pct < -14.0 else (16.0 if m_pct > 16.0 else m_pct))
            )
            if chg5 > pool_overheat_chg5 and pct > 6.0:
                mom -= 8.0
            elif chg5 > pool_overheat_chg5:
                mom -= min(8.0, (chg5 - pool_overheat_chg5) * 0.7 + 2.0)
            if (
                chg60 is not None
                and chg60 >= 8.0
                and -4.5 <= chg5 <= 1.5
                and vr_clean is not None
                and 0.0 < vr_clean <= 0.92
            ):
                mom += 6.0
        else:
            mom = 50.0 + (-16.0 if m_pct < -16.0 else (18.0 if m_pct > 18.0 else m_pct))
    else:
        if chg5 is not None:
            m_c5 = chg5 * 1.5
            mom = (
                50.0
                + (-20.0 if m_c5 < -20.0 else (20.0 if m_c5 > 20.0 else m_c5))
                + (-12.0 if m_pct < -12.0 else (12.0 if m_pct > 12.0 else m_pct))
            )
            if chg5 > pool_overheat_chg5:
                mom -= min(14.0, (chg5 - pool_overheat_chg5) * 1.0 + 4.0)
            if (
                chg60 is not None
                and chg60 >= 8.0
                and -4.5 <= chg5 <= 1.5
                and vr_clean is not None
                and 0.0 < vr_clean <= 0.92
            ):
                mom += 8.0
        else:
            mom = 50.0 + (-16.0 if m_pct < -16.0 else (18.0 if m_pct > 18.0 else m_pct))
    momentum_score = _round(0.0 if mom < 0.0 else (100.0 if mom > 100.0 else mom))

    # 4. 基本面分
    pe_f = _finite_or(item_get("pe_dynamic"))
    pb_f = _finite_or(item_get("pb"))
    roe_f = _finite_or(item_get("roe"))
    mv_f = _finite_or(item_get("total_mv_yi"))
    profit_yoy_f = _finite_or(item_get("net_profit_yoy"))
    fund_raw, bulls, risks = _score_fundamental(
        roe=roe_f,
        pe=pe_f,
        pb=pb_f,
        revenue_yoy=_finite_or(item_get("revenue_yoy")),
        profit_yoy=profit_yoy_f,
        total_mv_yi=mv_f,
        is_st=is_st,
    )
    if is_trend_mode:
        fund_raw = _refine_trend_fundamental(
            fund_raw,
            pe=pe_f,
            pb=pb_f,
            roe=roe_f,
            profit_yoy=profit_yoy_f,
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

    if price > 0.0:
        amp = (high_p - low_p) / price if high_p > low_p else 0.026
        est_atr = max(price * amp, price * 0.018)
        if mode == "swing":
            support: float | None = _round(max(min(low_p, price - 0.85 * est_atr), price * 0.92), 2)
            stop_loss: float | None = _round(max(support - 0.8 * est_atr, price * 0.90), 2)
            resistance: float | None = _round(min(max(high_p, price + 2.1 * est_atr), price * 1.22), 2)
        else:
            support = _round(max(price - 1.6 * est_atr, price * 0.86), 2)
            stop_loss = _round(max(support - 1.1 * est_atr, price * 0.82), 2)
            resistance = _round(min(price + 3.6 * est_atr, price * 1.38), 2)
        risk_amt = max(price - stop_loss, max(price * 0.01, 0.01))
        levels = {
            "entry_low": support,
            "entry_high": _round(min(price * 1.01, support + 0.65 * est_atr), 2),
            "support_price": support,
            "resistance_price": resistance,
            "stop_loss_price": stop_loss,
            "risk_reward": _round(max(resistance - price, 0.01) / risk_amt, 2),
        }
    else:
        stop_loss = None
        levels = {
            "entry_low": None,
            "entry_high": None,
            "support_price": None,
            "resistance_price": None,
            "stop_loss_price": None,
            "risk_reward": None,
        }

    if chg5 is not None and chg5 >= 3.0 and vr_clean is not None and vr_clean >= 1.15:
        highlight = f"近5日累涨 {chg5:+.2f}% 且量比 {vr_clean:.2f}，波段资金活跃"
    elif chg60 is not None and chg60 >= 8.0:
        highlight = f"近60日涨幅 {chg60:+.2f}%，中期上升趋势明确"
    elif bulls:
        highlight = bulls[0]
    elif tr_clean is not None:
        highlight = f"当日涨跌 {pct:+.2f}%，换手率 {tr_clean:.2f}%"
    else:
        highlight = f"当日涨跌 {pct:+.2f}%，换手率暂缺"
    if risks:
        risk_txt = risks[0]
    elif chg5 is not None and chg5 > pool_overheat_chg5:
        risk_txt = f"近5日急涨 +{chg5:.1f}%，短线乖离偏热切勿追高"
    elif stop_loss is not None:
        risk_txt = f"跌破 {stop_loss:.2f} 元需防范波段走弱"
    else:
        risk_txt = "当前缺少有效报价，暂不评估止损点位"

    if is_st or not tradable or rating == "avoid":
        setup_tag = "破位防守"
    elif chg5 is not None and chg5 > pool_overheat_chg5:
        setup_tag = "乖离过热"
    elif (
        chg60 is not None
        and chg60 >= 8.0
        and chg5 is not None
        and -4.5 <= chg5 <= 1.5
        and vr_clean is not None
        and 0.0 < vr_clean <= 0.92
    ):
        setup_tag = "缩量回踩"
    elif chg5 is not None and chg5 <= -6.0 and pct >= -0.5:
        setup_tag = "超跌企稳"
    elif rating == "strong_bull":
        setup_tag = "主升顺势"
    else:
        setup_tag = "箱体观望"
    action_guide = _build_action_guide(setup_tag, levels, is_st=is_st, tradable=tradable)
    return {
        "code": _clean_label(item_get("code")),
        "name": _clean_label(item_get("name")),
        "industry": _clean_industry(item_get("industry")),
        "price": _round(price_clean, 2) if (price_clean is not None and isfinite(price_clean)) else None,
        "pct_change": _round(pct_clean, 2) if (pct_clean is not None and isfinite(pct_clean)) else None,
        "chg_5d": _round(chg5, 2) if chg5 is not None else None,
        "chg_60d": _round(chg60, 2) if chg60 is not None else None,
        "turnover_rate": (0.0 if tr_clean == 0.0 else _round(tr_clean, 2)) if tr_clean is not None else None,
        "volume_ratio": (0.0 if vr_clean == 0.0 else _round(vr_clean, 2)) if vr_clean is not None else None,
        "pe_dynamic": _round(pe_f, 2) if (pe_f is not None and isfinite(pe_f)) else None,
        "pb": _round(pb_f, 2) if (pb_f is not None and isfinite(pb_f)) else None,
        "roe": _round(roe_f, 2) if (roe_f is not None and isfinite(roe_f)) else None,
        "total_mv_yi": _round(mv_f, 2) if (mv_f is not None and isfinite(mv_f)) else None,
        "mode": mode,
        "total_score": total_score,
        "rating": rating,
        "rating_label": meta["label"],
        "rating_tone": meta["tone"],
        "setup_tag": setup_tag,
        "action_guide": action_guide,
        "dimensions": {
            "trend": trend_score,
            "volume": volume_score,
            "momentum": momentum_score,
            "fundamental": fundamental_score,
        },
        "levels": levels,
        "highlight": highlight,
        "risk": risk_txt,
    }


def score_pool_item(item: dict, mode: str = "swing") -> dict:
    """对股票池截面行情与财务快照进行毫秒级四维量化打分，用于全池筛选排名。"""
    if mode not in MODES:
        raise ValueError("评分周期须为 swing 或 trend")
    try:
        slot, sig = _pool_item_slot_and_sig(item, mode)
    except (TypeError, KeyError):
        return _score_pool_item_uncached(item, mode)
    with _POOL_SCORE_LOCK:
        entry = _POOL_SCORE_CACHE.get(slot)
    if entry is not None and entry[0] == sig:
        return _clone_pool_score(entry[1])
    res = _score_pool_item_uncached(item, mode)
    cloned = _clone_pool_score(res)
    with _POOL_SCORE_LOCK:
        if len(_POOL_SCORE_CACHE) >= _POOL_SCORE_CACHE_MAX and slot not in _POOL_SCORE_CACHE:
            _trim_cache_oldest(_POOL_SCORE_CACHE, (_POOL_SCORE_CACHE_MAX * 3) // 4)
        _POOL_SCORE_CACHE[slot] = (sig, cloned)
    return res


def score_pool_batch(items: list[dict], mode: str = "swing") -> list[dict]:
    """批量对全市场 5000+ 股票快照计算四维评分：按 (mode, code) 槽位原地覆写，未变动个股 O(1) 命中且锁外完成拷贝。"""
    if mode not in MODES:
        raise ValueError("评分周期须为 swing 或 trend")
    n = len(items)
    if n == 0:
        return []
    out: list[dict] = [None] * n  # type: ignore[list-item]
    prepared: list[tuple[int, tuple[str, str], tuple, dict]] = []
    uncacheable: list[tuple[int, dict]] = []
    for idx, it in enumerate(items):
        try:
            slot, sig = _pool_item_slot_and_sig(it, mode)
            prepared.append((idx, slot, sig, it))
        except (TypeError, KeyError):
            uncacheable.append((idx, it))

    hits: list[tuple[int, dict]] = []
    misses: list[tuple[int, tuple[str, str], tuple, dict]] = []
    if prepared:
        with _POOL_SCORE_LOCK:
            cache_get = _POOL_SCORE_CACHE.get
            for idx, slot, sig, it in prepared:
                entry = cache_get(slot)
                if entry is not None and entry[0] == sig:
                    hits.append((idx, entry[1]))
                else:
                    misses.append((idx, slot, sig, it))

    for idx, hit_res in hits:
        out[idx] = _clone_pool_score(hit_res)

    for idx, it in uncacheable:
        out[idx] = _score_pool_item_uncached(it, mode)

    if misses:
        computed: list[tuple[tuple[str, str], tuple, dict]] = []
        for idx, slot, sig, it in misses:
            res = _score_pool_item_uncached(it, mode)
            out[idx] = res
            computed.append((slot, sig, _clone_pool_score(res)))
        with _POOL_SCORE_LOCK:
            for slot, sig, cloned in computed:
                _POOL_SCORE_CACHE[slot] = (sig, cloned)
            if len(_POOL_SCORE_CACHE) > _POOL_SCORE_CACHE_MAX:
                _trim_cache_oldest(_POOL_SCORE_CACHE, (_POOL_SCORE_CACHE_MAX * 3) // 4)
    return out


TECHNICAL_BACKTEST_SCOPE_NOTE = (
    "本回测仅检验历史复权量价技术信号（MA/MACD/RSI/ATR 进出场），不含历史时点财报基本面回放；"
    "中线趋势综合评分含 35% 当期基本面权重，请结合收盘候选到期成绩单对照判断。"
)


def backtest_stock_signal(enriched_bars: list[dict], benchmark_bars: list[dict] | None = None, mode: str = "swing") -> dict:
    """在个股历史复权 K 线上回测纯量价技术信号（扣双边万8税费），并对照同期沪深300基准表现。"""
    hold_days = 7 if mode == "swing" else 20
    stop_mult = 1.45 if mode == "swing" else 2.30
    fee_roundtrip = 0.0008
    n = len(enriched_bars)
    if n < 35:
        return {
            "ready": False,
            "mode": mode,
            "backtest_kind": "technical_signal",
            "backtest_label": "技术信号回测",
            "scope_note": TECHNICAL_BACKTEST_SCOPE_NOTE,
            "message": "历史 K 线不足 35 根，暂不生成技术信号回测统计",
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
    bench_by_date: dict = {}
    for b in bench_rows:
        b_dt = b.get("date")
        b_cl = _finite_or(b.get("close"))
        if b_dt is not None and b_cl is not None and b_cl > 0.0:
            bench_by_date[b_dt] = b_cl
    first_date = enriched_bars[start_idx]["date"]
    bench_base = bench_by_date.get(first_date)
    if bench_base is None and bench_rows:
        for b in bench_rows:
            b_dt = b.get("date")
            if b_dt is not None and str(b_dt) >= str(first_date):
                b_cl = _finite_or(b.get("close"))
                if b_cl is not None and b_cl > 0.0:
                    bench_base = b_cl
                    break
    has_bench = bench_base is not None and bench_base > 0.0
    last_b_nav = 1.0

    in_pos = False
    entry_price = 0.0
    entry_date = ""
    stop_price = 0.0
    entry_atr = 0.0
    highest_close = 0.0
    held = 0
    last_entry_idx = n - 1
    hold_exit_reason = f"满{hold_days}日止盈/轮换"
    trail_mult = 1.8 if is_swing else 2.5
    max_bias_mult = 1.12 if is_swing else 1.16
    bench_get = bench_by_date.get
    daily_rets: list[float] = []
    prev_mark_nav = 1.0

    prev_bar = enriched_bars[start_idx - 1]
    prev_c = _finite_default(prev_bar.get("close"), 0.0)

    for idx in range(start_idx, n):
        bar = enriched_bars[idx]
        close = _finite_default(bar.get("close"), 0.0)
        high = _finite_default(bar.get("high"), 0.0)
        low = _finite_default(bar.get("low"), 0.0)
        open_p = _finite_default(bar.get("open"), 0.0)
        vol = _finite_default(bar.get("volume"), 1.0)
        b_date = bar["date"]
        is_halted = vol <= 0.0 or open_p <= 0.0 or close <= 0.0 or high <= 0.0 or low <= 0.0
        is_flat_bar = -1e-6 <= (high - low) <= 1e-6

        if in_pos:
            held += 1
            exit_reason = None
            exit_price = close
            one_word_dn = not is_halted and prev_c > 0.0 and is_flat_bar and open_p <= prev_c * 0.905
            p_atr_val = _finite_default(prev_bar.get("atr14"), entry_atr)
            min_atr_eff = entry_price * 0.018
            atr_eff = p_atr_val if p_atr_val >= min_atr_eff else min_atr_eff
            # 严格因果：仅依据截至昨日收盘的 highest_close 与 atr14 判断是否激活吊灯移动止盈
            trail_stop = (highest_close - trail_mult * atr_eff) if (highest_close - entry_price) > 2.2 * atr_eff else None
            if not is_halted and not one_word_dn:
                # 严格按时间因果顺序：盘前已知昨日跌破 MA20 先在 09:30 开盘离场，其次硬止损/吊灯止盈，最后收盘满期离场。
                p_ma20 = _finite_or(prev_bar.get("ma20"))
                if is_swing and held >= 3 and p_ma20 is not None and prev_c < p_ma20:
                    exit_price = open_p
                    exit_reason = "跌破MA20离场"
                elif open_p <= stop_price:
                    exit_price = open_p
                    exit_reason = "触及止损"
                elif trail_stop is not None and (low <= trail_stop or close <= trail_stop):
                    exit_price = open_p if open_p < trail_stop else trail_stop
                    exit_reason = "移动止盈锁利"
                elif low <= stop_price:
                    exit_price = open_p if open_p < stop_price else stop_price
                    exit_reason = "触及止损"
                elif held >= hold_days:
                    exit_reason = hold_exit_reason

            if exit_reason is not None and entry_price > 0.0 and exit_price > 0.0 and math.isfinite(exit_price):
                ret = (exit_price / entry_price - 1.0) - fee_roundtrip
                if not math.isfinite(ret):
                    ret = 0.0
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
            elif close > highest_close:
                highest_close = close
        elif idx < last_entry_idx and not is_halted and not (prev_c > 0.0 and is_flat_bar and open_p >= prev_c * 1.095):
            ma20_f = _finite_or(prev_bar.get("ma20"))
            ma5_f = _finite_or(prev_bar.get("ma5"))
            p_dif = _finite_or(prev_bar.get("macd_dif"))
            p_dea = _finite_or(prev_bar.get("macd_dea"))
            p_rsi = _finite_or(prev_bar.get("rsi14"))
            if (
                ma20_f is not None
                and ma5_f is not None
                and p_dif is not None
                and p_dea is not None
                and p_rsi is not None
                and prev_c > 0.0
            ):
                if (
                    prev_c > ma20_f
                    and prev_c <= ma20_f * max_bias_mult
                    and ma5_f >= ma20_f * 0.995
                    and p_dif >= p_dea
                    and 42.0 <= p_rsi <= 74.0
                ):
                    in_pos = True
                    entry_price = open_p
                    entry_date = b_date
                    p_atr = _finite_default(prev_bar.get("atr14"), entry_price * 0.018)
                    min_atr = entry_price * 0.018
                    entry_atr = p_atr if p_atr >= min_atr else min_atr
                    stop_price = entry_price - stop_mult * entry_atr
                    highest_close = close if close > entry_price else entry_price
                    held = 0

        mark_nav = nav * (close / entry_price if in_pos and entry_price > 0.0 and close > 0.0 else 1.0)
        if not math.isfinite(mark_nav):
            mark_nav = prev_mark_nav
        if idx > start_idx and prev_mark_nav > 0.0:
            daily_ret = mark_nav / prev_mark_nav - 1.0
            if math.isfinite(daily_ret):
                daily_rets.append(daily_ret)
        prev_mark_nav = mark_nav
        if mark_nav > peak:
            peak = mark_nav
        elif peak > 0.0:
            dd = (peak - mark_nav) / peak
            if math.isfinite(dd) and dd > max_dd:
                max_dd = dd

        b_close = bench_get(b_date)
        if b_close is not None and has_bench and bench_base is not None:
            b_nav_cand = b_close / bench_base
            if math.isfinite(b_nav_cand) and b_nav_cand > 0.0:
                last_b_nav = b_nav_cand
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
    if len(daily_rets) >= 5:
        mean_r = sum(daily_rets) / len(daily_rets)
        std_r = math.sqrt(sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1))
        rf_daily = 0.02 / 242.0
        sharpe = ((mean_r - rf_daily) / std_r * math.sqrt(242.0)) if std_r > 1e-9 else 0.0
        if not math.isfinite(sharpe):
            sharpe = 0.0
    else:
        sharpe = 0.0
    total_ret = final_nav - 1.0
    years = max(len(daily_rets), 1) / 242.0
    try:
        annual_ret = ((1.0 + total_ret) ** (1.0 / years) - 1.0) if total_ret > -0.99 else -0.99
    except OverflowError:
        annual_ret = 0.0
    if not math.isfinite(annual_ret):
        annual_ret = 0.0
    calmar = (annual_ret / max_dd) if max_dd > 1e-4 else 0.0
    if not math.isfinite(calmar):
        calmar = 0.0
    gross_profit = sum(t["return_pct"] for t in trades if t["return_pct"] > 0.0)
    gross_loss = abs(sum(t["return_pct"] for t in trades if t["return_pct"] < 0.0))
    if not trades:
        profit_factor: float | None = 0.0
    elif gross_loss > 0.0:
        profit_factor = _safe_round(gross_profit / gross_loss, 2)
    elif gross_profit > 0.0:
        profit_factor = None
    else:
        profit_factor = 0.0
    avg_trade_ret = _round(sum(t["return_pct"] for t in trades) / len(trades), 2) if trades else 0.0
    return {
        "ready": True,
        "mode": mode,
        "backtest_kind": "technical_signal",
        "backtest_label": "技术信号回测",
        "scope_note": TECHNICAL_BACKTEST_SCOPE_NOTE,
        "period_start": first_date,
        "period_end": enriched_bars[-1]["date"],
        "trade_count": len(trades),
        "win_rate_pct": win_rate,
        "strategy_return_pct": _round((final_nav - 1.0) * 100.0, 2),
        "benchmark_return_pct": _round((bench_nav - 1.0) * 100.0, 2),
        "excess_return_pct": _round((final_nav - bench_nav) * 100.0, 2),
        "max_drawdown_pct": _round(max_dd * 100.0, 2),
        "sharpe_ratio": _round(sharpe, 2),
        "calmar_ratio": _round(calmar, 2),
        "profit_factor": profit_factor,
        "avg_trade_return_pct": avg_trade_ret,
        "trades": list(reversed(trades[-12:])),
        "curve": curve,
    }
