"""观市 2.0 多维量化评分、技术指标、买卖参考点位与轻量回测引擎。"""
from __future__ import annotations

import math

MODES = ("swing", "trend")

RATING_META = {
    "strong_bull": {"label": "强势看多", "tone": "bull"},
    "pullback_watch": {"label": "回踩关注", "tone": "watch"},
    "neutral": {"label": "中性观望", "tone": "neutral"},
    "avoid": {"label": "破位回避", "tone": "bear"},
}


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _round2(value: float | None) -> float | None:
    if value is None or math.isnan(value) or math.isinf(value):
        return None
    return round(float(value), 2)


def enrich_bars(raw_bars: list[dict]) -> list[dict]:
    """在标准日/周/月 K 线序列上计算 MA5/10/20/60、MACD(12,26,9)、KDJ(9,3,3)、RSI(14) 与 ATR(14)。"""
    if not raw_bars:
        return []
    out: list[dict] = []
    closes: list[float] = []
    ema12 = 0.0
    ema26 = 0.0
    dea = 0.0
    k_val = 50.0
    d_val = 50.0
    avg_gain = 0.0
    avg_loss = 0.0
    atr = 0.0

    for idx, bar in enumerate(raw_bars):
        close = float(bar["close"])
        high = float(bar["high"])
        low = float(bar["low"])
        open_p = float(bar["open"])
        prev_c = closes[-1] if closes else close
        closes.append(close)

        ma5 = sum(closes[-5:]) / 5.0 if len(closes) >= 5 else None
        ma10 = sum(closes[-10:]) / 10.0 if len(closes) >= 10 else None
        ma20 = sum(closes[-20:]) / 20.0 if len(closes) >= 20 else None
        ma60 = sum(closes[-60:]) / 60.0 if len(closes) >= 60 else None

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

        win_start = max(0, idx - 8)
        low9 = min(float(raw_bars[j]["low"]) for j in range(win_start, idx + 1))
        high9 = max(float(raw_bars[j]["high"]) for j in range(win_start, idx + 1))
        rsv = 50.0 if high9 <= low9 else (close - low9) / (high9 - low9) * 100.0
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

        enriched = dict(bar)
        enriched.update(
            {
                "open": _round2(open_p),
                "close": _round2(close),
                "high": _round2(high),
                "low": _round2(low),
                "ma5": _round2(ma5),
                "ma10": _round2(ma10),
                "ma20": _round2(ma20),
                "ma60": _round2(ma60),
                "macd_dif": round(dif, 3),
                "macd_dea": round(dea, 3),
                "macd_hist": round(macd_hist, 3),
                "kdj_k": round(k_val, 2),
                "kdj_d": round(d_val, 2),
                "kdj_j": round(j_val, 2),
                "rsi14": round(rsi14, 2),
                "atr14": round(atr, 3),
            }
        )
        out.append(enriched)
    return out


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

    last = bars[-1]
    atr_raw = last["atr14"] if "atr14" in last and last["atr14"] is not None else price * 0.028
    atr = max(float(atr_raw), price * 0.012)

    if mode == "swing":
        look_low = min(float(b["low"]) for b in bars[-12:])
        look_high = max(float(b["high"]) for b in bars[-20:])
        anchors = [v for v in (last.get("ma10"), last.get("ma20"), look_low) if v is not None and float(v) <= price * 1.01]
        raw_support = max(anchors) if anchors else price - 1.0 * atr
        support = _clamp(float(raw_support), price * 0.91, price * 0.985)
        stop_loss = _clamp(min(support - 0.75 * atr, price - 1.45 * atr), price * 0.89, price * 0.972)
        resistance = max(look_high, price + 2.15 * atr)
        resistance = min(resistance, price * 1.24)
        entry_low = support
        entry_high = min(price * 1.012, support + 0.75 * atr)
    else:
        look_low = min(float(b["low"]) for b in bars[-45:])
        look_high = max(float(b["high"]) for b in bars[-60:])
        anchors = [v for v in (last.get("ma20"), last.get("ma60"), look_low) if v is not None and float(v) <= price * 1.015]
        raw_support = max(anchors) if anchors else price - 1.8 * atr
        support = _clamp(float(raw_support), price * 0.84, price * 0.965)
        stop_loss = _clamp(min(support - 1.15 * atr, price - 2.35 * atr), price * 0.80, price * 0.945)
        resistance = max(look_high, price + 3.8 * atr)
        resistance = min(resistance, price * 1.42)
        entry_low = support
        entry_high = min(price * 1.015, support + 1.1 * atr)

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

    return _clamp(score), bulls, risks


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
        slope20 = (ma20 / float(enriched_bars[-6]["ma20"]) - 1.0) * 100.0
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
    avg_vol5 = (sum(vols) / len(vols)) if vols else float(last.get("volume") if last.get("volume") is not None else 1.0)
    cur_vol = float(last["volume"]) if last.get("volume") is not None else avg_vol5
    vol_ratio_calc = cur_vol / max(avg_vol5, 1.0)
    vr = float(detail["volume_ratio"]) if detail.get("volume_ratio") is not None else vol_ratio_calc
    pct = float(detail["pct_change"]) if detail.get("pct_change") is not None else float(last.get("pct_change") if last.get("pct_change") is not None else 0.0)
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
    chg5 = (price / float(enriched_bars[-6]["close"]) - 1.0) * 100.0 if len(enriched_bars) >= 6 else pct
    chg20 = (price / float(enriched_bars[-21]["close"]) - 1.0) * 100.0 if len(enriched_bars) >= 21 else chg5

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
    is_st = bool(item.get("is_st", False))
    tradable = bool(item.get("tradable", True))
    price = float(item["price"]) if item.get("price") is not None else 0.0
    pct = float(item["pct_change"]) if item.get("pct_change") is not None else 0.0
    chg5 = float(item["chg_5d"]) if item.get("chg_5d") is not None else pct * 1.6
    chg60 = float(item["chg_60d"]) if item.get("chg_60d") is not None else chg5 * 2.0
    vr = float(item["volume_ratio"]) if item.get("volume_ratio") is not None else 1.0
    tr = float(item["turnover_rate"]) if item.get("turnover_rate") is not None else 1.5
    high_p = float(item["high"]) if item.get("high") is not None else price
    low_p = float(item["low"]) if item.get("low") is not None else price

    # 1. 趋势分
    trend = 50.0 + _clamp(chg60 * 0.65, -24.0, 26.0) + _clamp(chg5 * 1.25, -16.0, 18.0)
    if pct > 0 and chg5 > 0 and chg60 > 0:
        trend += 6.0
    trend_score = round(_clamp(trend))

    # 2. 量价分
    vol = 52.0
    if pct >= 1.5 and vr >= 1.2:
        vol += 20.0
    elif -2.0 <= pct <= 0.8 and vr <= 0.85 and chg60 > 0:
        vol += 13.0
    elif pct <= -2.5 and vr >= 1.3:
        vol -= 18.0
    elif pct > 0:
        vol += 6.0
    if high_p > low_p:
        vol += ((price - low_p) / (high_p - low_p) - 0.5) * 12.0
    if 1.5 <= tr <= 12.0:
        vol += 7.0
    elif tr > 24.0:
        vol -= 9.0
    volume_score = round(_clamp(vol))

    # 3. 动量分
    mom = 50.0 + _clamp(chg5 * 1.8, -22.0, 24.0) + _clamp(pct * 2.0, -14.0, 16.0)
    if chg5 > 18.0 and pct > 6.0:
        mom -= 8.0
    momentum_score = round(_clamp(mom))

    # 4. 基本面分
    fund_raw, bulls, risks = _score_fundamental(
        roe=item.get("roe"),
        pe=item.get("pe_dynamic"),
        pb=item.get("pb"),
        revenue_yoy=item.get("revenue_yoy"),
        profit_yoy=item.get("net_profit_yoy"),
        total_mv_yi=item.get("total_mv_yi"),
        is_st=is_st,
    )
    fundamental_score = round(fund_raw)

    if mode == "swing":
        composite = 0.35 * trend_score + 0.30 * volume_score + 0.25 * momentum_score + 0.10 * fundamental_score
    else:
        composite = 0.30 * trend_score + 0.15 * volume_score + 0.20 * momentum_score + 0.35 * fundamental_score

    total_score = round(_clamp(composite))
    if is_st:
        total_score = min(total_score, 35)
    rating = _classify_rating(total_score, trend_score, is_st, tradable)
    meta = RATING_META[rating]

    amp = (high_p - low_p) / price if price > 0 and high_p > low_p else 0.026
    est_atr = max(price * amp, price * 0.018)
    if mode == "swing":
        support = round(max(min(low_p, price - 0.85 * est_atr), price * 0.92), 2)
        stop_loss = round(max(support - 0.8 * est_atr, price * 0.90), 2)
        resistance = round(min(max(high_p, price + 2.1 * est_atr), price * 1.22), 2)
    else:
        support = round(max(price - 1.6 * est_atr, price * 0.86), 2)
        stop_loss = round(max(support - 1.1 * est_atr, price * 0.82), 2)
        resistance = round(min(price + 3.6 * est_atr, price * 1.38), 2)

    if chg5 >= 3.0 and vr >= 1.15:
        bulls.insert(0, f"近5日累涨 {chg5:+.2f}% 且量比 {vr:.2f}，波段资金活跃")
    elif chg60 >= 8.0:
        bulls.insert(0, f"近60日涨幅 {chg60:+.2f}%，中期上升趋势明确")
    if not bulls:
        bulls.append(f"当日涨跌 {pct:+.2f}%，换手率 {tr:.2f}%")
    if not risks:
        risks.append(f"跌破 {stop_loss:.2f} 元需防范波段走弱")

    risk_amt = max(price - stop_loss, max(price * 0.01, 0.01))
    levels = {
        "entry_low": support,
        "entry_high": round(min(price * 1.01, support + 0.65 * est_atr), 2),
        "support_price": support,
        "resistance_price": resistance,
        "stop_loss_price": stop_loss,
        "risk_reward": round(max(resistance - price, 0.01) / risk_amt, 2) if price > 0 else None,
    }
    ind_val = item.get("industry")
    return {
        "code": item["code"],
        "name": item["name"],
        "industry": ind_val if ind_val not in (None, "") else "—",
        "price": _round2(price),
        "pct_change": _round2(pct),
        "chg_5d": _round2(chg5),
        "chg_60d": _round2(chg60),
        "turnover_rate": _round2(tr),
        "volume_ratio": _round2(vr),
        "pe_dynamic": _round2(item.get("pe_dynamic")),
        "pb": _round2(item.get("pb")),
        "roe": _round2(item.get("roe")),
        "total_mv_yi": _round2(item.get("total_mv_yi")),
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
    if len(enriched_bars) < 35:
        return {
            "ready": False,
            "mode": mode,
            "message": "历史 K 线不足 35 根，暂不生成策略回测统计",
            "trades": [],
            "curve": [],
        }

    start_idx = 22
    nav = 1.0
    peak = 1.0
    max_dd = 0.0
    trades: list[dict] = []
    curve: list[dict] = []

    bench_rows = benchmark_bars if benchmark_bars is not None else []
    bench_by_date = {b["date"]: float(b["close"]) for b in bench_rows if b.get("close") is not None}
    first_date = enriched_bars[start_idx]["date"]
    bench_base = bench_by_date.get(first_date)
    if bench_base is None and benchmark_bars:
        bench_base = float(benchmark_bars[0]["close"])
    stock_base = float(enriched_bars[start_idx]["close"])

    in_pos = False
    entry_price = 0.0
    entry_date = ""
    stop_price = 0.0
    held = 0

    for idx in range(start_idx, len(enriched_bars)):
        bar = enriched_bars[idx]
        close = float(bar["close"])
        low = float(bar["low"])
        open_p = float(bar["open"])
        prev_bar = enriched_bars[idx - 1]

        if in_pos:
            held += 1
            exit_reason = None
            exit_price = close
            if low <= stop_price:
                exit_price = min(open_p, stop_price)
                exit_reason = "触及止损"
            elif held >= hold_days:
                exit_reason = f"满{hold_days}日止盈/轮换"
            elif prev_bar["ma20"] is not None and float(prev_bar["close"]) < float(prev_bar["ma20"]) and mode == "swing" and held >= 3:
                exit_price = open_p
                exit_reason = "跌破MA20离场"

            if exit_reason is not None:
                ret = (exit_price / entry_price - 1.0) - fee_roundtrip
                nav *= (1.0 + ret)
                trades.append(
                    {
                        "entry_date": entry_date,
                        "exit_date": bar["date"],
                        "entry_price": round(entry_price, 2),
                        "exit_price": round(exit_price, 2),
                        "return_pct": round(ret * 100.0, 2),
                        "reason": exit_reason,
                    }
                )
                in_pos = False
        else:
            ma20 = prev_bar["ma20"]
            ma5 = prev_bar["ma5"]
            dif = float(prev_bar["macd_dif"])
            dea = float(prev_bar["macd_dea"])
            rsi = float(prev_bar["rsi14"])
            prev_c = float(prev_bar["close"])
            bull_signal = (
                ma20 is not None
                and ma5 is not None
                and prev_c > float(ma20)
                and float(ma5) >= float(ma20) * 0.995
                and dif >= dea
                and 42.0 <= rsi <= 74.0
            )
            if bull_signal and idx < len(enriched_bars) - 1:
                in_pos = True
                entry_price = open_p
                entry_date = bar["date"]
                atr = max(float(prev_bar["atr14"]), entry_price * 0.018)
                stop_price = entry_price - stop_mult * atr
                held = 0

        mark_nav = nav * (close / entry_price if in_pos and entry_price > 0 else 1.0)
        peak = max(peak, mark_nav)
        if peak > 0:
            max_dd = max(max_dd, (peak - mark_nav) / peak)
        b_close = bench_by_date.get(bar["date"])
        b_nav = (b_close / bench_base) if (b_close is not None and bench_base) else (close / stock_base)
        curve.append(
            {
                "date": bar["date"],
                "strategy_nav": round(mark_nav, 4),
                "benchmark_nav": round(b_nav, 4),
            }
        )

    final_nav = curve[-1]["strategy_nav"] if curve else 1.0
    bench_nav = curve[-1]["benchmark_nav"] if curve else 1.0
    wins = sum(1 for t in trades if t["return_pct"] > 0)
    win_rate = round(wins / len(trades) * 100.0, 1) if trades else 0.0
    return {
        "ready": True,
        "mode": mode,
        "period_start": first_date,
        "period_end": enriched_bars[-1]["date"],
        "trade_count": len(trades),
        "win_rate_pct": win_rate,
        "strategy_return_pct": round((final_nav - 1.0) * 100.0, 2),
        "benchmark_return_pct": round((bench_nav - 1.0) * 100.0, 2),
        "excess_return_pct": round((final_nav - bench_nav) * 100.0, 2),
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "trades": list(reversed(trades[-12:])),
        "curve": curve,
    }
