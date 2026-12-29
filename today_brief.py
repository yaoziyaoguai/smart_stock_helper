"""3 分钟今日简报（严格只读聚合）：统一盘面红绿灯、持仓与计划警报、精选机会止损参考与量化策略速览。"""
from __future__ import annotations

import math

import action_center
import market_feed
import quant_auto
import quant_v2
import workbench_v2

_VALID_MODES = ("swing", "trend")
_MIN_CAPITAL = 10_000.0
_MAX_CAPITAL = 100_000_000.0


def _validate_inputs(mode: str, capital: float) -> tuple[str, float]:
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in _VALID_MODES:
        raise ValueError("评分周期 mode 须为 swing 或 trend")
    if isinstance(capital, bool):
        raise ValueError("参考本金 capital 须为 10,000 至 100,000,000 之间的有限数字")
    try:
        cap = float(capital)
    except (TypeError, ValueError) as exc:
        raise ValueError("参考本金 capital 须为 10,000 至 100,000,000 之间的有限数字") from exc
    if not math.isfinite(cap) or not (_MIN_CAPITAL <= cap <= _MAX_CAPITAL):
        raise ValueError("参考本金 capital 须为 10,000 至 100,000,000 之间的有限数字")
    return norm_mode, round(cap, 2)


def _build_traffic_light(feed: market_feed.MarketFeed) -> dict:
    try:
        ov = feed.market_overview()
    except (market_feed.MarketDataError, ValueError, KeyError):
        ov = {"unavailable": True}

    if not isinstance(ov, dict) or ov.get("unavailable"):
        return {
            "available": False,
            "code": "yellow",
            "label": "行情待更新 · 均衡观察",
            "temperature": None,
            "temperature_label": "暂缺",
            "pos_cap_pct": 50,
            "summary": "大盘全景数据暂时不可用，建议控制节奏、等待行情刷新后再操作。",
            "trade_date": None,
            "session": {"state": "unknown", "label": "时段待确认", "is_trading_hours": False},
            "indices": [],
            "leading_sectors": [],
            "up_count": None,
            "down_count": None,
            "flat_count": None,
            "total_turnover_yi": None,
        }

    breadth = ov.get("breadth") if isinstance(ov.get("breadth"), dict) else {}
    raw_temp = breadth.get("temperature")
    breadth_ok = breadth.get("available") is not False and raw_temp is not None and math.isfinite(float(raw_temp))
    if not breadth_ok:
        code, label, pos_cap = "yellow", "数据待补齐 · 均衡观察", 50
        temp_val = None
        summary = str(breadth.get("action_hint") or "盘面温度数据暂缺，建议以均衡仓位观察主线强弱。")
    else:
        temp_val = round(float(raw_temp), 1)
        if temp_val >= 58.0:
            code, label, pos_cap = "green", "偏暖可攻", 75
            fallback_hint = "涨多跌少情绪偏暖，可围绕高分主线回踩低吸，总仓位上限 75%。"
        elif temp_val >= 38.0:
            code, label, pos_cap = "yellow", "震荡均衡", 50
            fallback_hint = "盘面强弱分化，建议去弱留强并严守破位止损，总仓位上限 50%。"
        else:
            code, label, pos_cap = "red", "偏冷防守", 25
            fallback_hint = "市场亏钱效应偏重，以控仓防守和回避破位为主，总仓位上限 25%。"
        summary = str(breadth.get("action_hint") or fallback_hint)

    indices = [
        {
            "code": str(idx.get("code") or ""),
            "name": str(idx.get("name") or ""),
            "price": idx.get("price"),
            "pct_change": idx.get("pct_change"),
        }
        for idx in (ov.get("indices") or [])[:4]
        if isinstance(idx, dict)
    ]
    leading = [
        {
            "name": str(sec.get("name") or ""),
            "pct_change": sec.get("pct_change"),
            "board_code": sec.get("board_code"),
        }
        for sec in (ov.get("leading_sectors") or [])[:4]
        if isinstance(sec, dict)
    ]
    return {
        "available": breadth_ok,
        "code": code,
        "label": label,
        "temperature": temp_val,
        "temperature_label": str(breadth.get("temperature_label") or label),
        "pos_cap_pct": pos_cap,
        "summary": summary,
        "trade_date": ov.get("trade_date"),
        "session": ov.get("session") or {},
        "indices": indices,
        "leading_sectors": leading,
        "up_count": breadth.get("up_count") if breadth_ok else None,
        "down_count": breadth.get("down_count") if breadth_ok else None,
        "flat_count": breadth.get("flat_count") if breadth_ok else None,
        "total_turnover_yi": breadth.get("total_turnover_yi"),
    }


def _is_pending_action(item: dict) -> bool:
    if item.get("expired") or item.get("deferred"):
        return False
    dec = item.get("decision")
    if isinstance(dec, dict) and dec.get("action") in ("read", "keep", "skip"):
        return False
    return True


def _build_risk_alerts(db, *, now_iso: str, user=None) -> dict:
    owner = action_center.workspace(db, user)
    ac = action_center.read(db, {}, now_iso, owner)
    items = ac.get("items") or []
    pending_items = [it for it in items if _is_pending_action(it)]
    holding_risk_count = sum(1 for it in pending_items if it.get("kind") in ("holding_risk", "risk"))
    jobs = (ac.get("health") or {}).get("jobs") or {}
    has_job_issue = any(isinstance(j, dict) and j.get("status") in ("failed", "partial") for j in jobs.values())
    status = "warn" if (pending_items or has_job_issue) else "clear"
    top_items = [
        {
            "id": it.get("id"),
            "kind": it.get("kind"),
            "code": it.get("code"),
            "reason": it.get("reason"),
            "observed_at": it.get("observed_at"),
            "priority": it.get("priority"),
            "quality": it.get("quality"),
        }
        for it in pending_items[:3]
    ]
    return {
        "status": status,
        "pending_count": len(pending_items),
        "holding_risk_count": holding_risk_count,
        "has_health_issue": has_job_issue,
        "last_success_at": ac.get("last_success_at"),
        "top_items": top_items,
    }


def _enrich_opportunity_with_bars(
    row: dict,
    detail: dict | None,
    bars: list[dict] | None,
    *,
    price: float,
    mode: str,
) -> dict:
    fallback_mult = 0.94 if mode == "swing" else 0.92
    fallback_stop = round(price * fallback_mult, 2)
    fallback_sup = round(price * (0.97 if mode == "swing" else 0.95), 2)
    fallback_res = round(price * (1.08 if mode == "swing" else 1.15), 2)
    code = str(row.get("code") or "")
    row_levels = row.get("levels")
    quote_detail = detail if isinstance(detail, dict) else row

    scored: dict | None = None
    if bars:
        bar_sc = quant_v2.score_stock_with_bars(quote_detail, bars, mode=mode)
        if row.get("alpha_blended"):
            bar_sc = quant_v2.blend_bar_score_with_alpha(
                bar_sc,
                row,
                mode=mode,
                is_st=bool(quote_detail.get("is_st")),
                tradable=bool(quote_detail.get("tradable", True)),
            )
        scored = bar_sc
        lv = bar_sc.get("levels") if isinstance(bar_sc.get("levels"), dict) else {}
        sl = lv.get("stop_loss_price")
        if sl is not None and math.isfinite(float(sl)) and 0.0 < float(sl) < price:
            stop_info = {
                "stop_loss_price": round(float(sl), 2),
                "support_price": lv.get("support_price") or lv.get("entry_low") or fallback_sup,
                "resistance_price": lv.get("resistance_price") or fallback_res,
                "stop_source": "kline_atr",
            }
        else:
            stop_info = {
                "stop_loss_price": fallback_stop,
                "support_price": lv.get("support_price") or lv.get("entry_low") or fallback_sup,
                "resistance_price": lv.get("resistance_price") or fallback_res,
                "stop_source": "pct_ref",
            }
    elif isinstance(row_levels, dict):
        sl = row_levels.get("stop_loss_price")
        if sl is not None and math.isfinite(float(sl)) and 0.0 < float(sl) < price:
            stop_info = {
                "stop_loss_price": round(float(sl), 2),
                "support_price": row_levels.get("support_price") or row_levels.get("entry_low") or fallback_sup,
                "resistance_price": row_levels.get("resistance_price") or fallback_res,
                "stop_source": "pct_ref",
            }
        else:
            stop_info = {
                "stop_loss_price": fallback_stop,
                "support_price": row_levels.get("support_price") or row_levels.get("entry_low") or fallback_sup,
                "resistance_price": row_levels.get("resistance_price") or fallback_res,
                "stop_source": "pct_ref",
            }
    else:
        stop_info = {
            "stop_loss_price": fallback_stop,
            "support_price": fallback_sup,
            "resistance_price": fallback_res,
            "stop_source": "pct_ref",
        }

    if scored is not None:
        hl_list = scored.get("highlights")
        highlight = (
            str(hl_list[0])
            if isinstance(hl_list, list) and hl_list
            else str(scored.get("highlight") or row.get("highlight") or "")
        )
        total_score = scored.get("total_score", row.get("total_score"))
        rating_label = scored.get("rating_label", row.get("rating_label"))
        rating_tone = scored.get("rating_tone", row.get("rating_tone"))
        setup_tag = scored.get("setup_tag") or row.get("setup_tag") or ""
        action_guide = scored.get("action_guide") or row.get("action_guide") or ""
        score_basis = "kline_deep"
    else:
        highlight = row.get("highlight") or ""
        total_score = row.get("total_score")
        rating_label = row.get("rating_label")
        rating_tone = row.get("rating_tone")
        setup_tag = row.get("setup_tag") or ""
        action_guide = row.get("action_guide") or ""
        score_basis = "snapshot_quick"

    item = {
        "code": code,
        "name": str(row.get("name") or code),
        "industry": str(row.get("industry") or "—"),
        "price": round(price, 3 if market_feed.is_etf_code(code) else 2),
        "pct_change": row.get("pct_change"),
        "total_score": total_score,
        "rating_label": rating_label,
        "rating_tone": rating_tone,
        "highlight": highlight,
        "setup_tag": setup_tag,
        "action_guide": action_guide,
        "stop_loss_price": stop_info["stop_loss_price"],
        "support_price": stop_info["support_price"],
        "resistance_price": stop_info["resistance_price"],
        "stop_source": stop_info["stop_source"],
        "score_basis": score_basis,
    }
    if row.get("alpha_grade") is not None:
        item["alpha_grade"] = row.get("alpha_grade")
    if row.get("sector_percentile") is not None:
        item["sector_percentile"] = row.get("sector_percentile")
    if row.get("alpha_score") is not None:
        item["alpha_score"] = row.get("alpha_score")
    return item


def _build_opportunities(db, *, mode: str, feed: market_feed.MarketFeed) -> list[dict]:
    try:
        screen = workbench_v2.screen_pool(
            db,
            pool="hs300",
            mode=mode,
            limit=12,
            exclude_st=True,
            feed=feed,
        )
    except (market_feed.MarketDataError, ValueError, KeyError):
        return []

    rows = screen.get("rows") if isinstance(screen, dict) else []
    valid_candidates: list[tuple[dict, float, str]] = []
    for row in rows or []:
        raw_price = row.get("price")
        if raw_price is None:
            continue
        try:
            price = float(raw_price)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 0.0:
            continue
        code = str(row.get("code") or "")
        if not code:
            continue
        valid_candidates.append((row, price, code))
        if len(valid_candidates) >= 12:
            break

    if not valid_candidates:
        return []

    # 并发复用日 K 与原始报价缓存，使今日简报前排机会与个股详情页、K线深评保持 100% 同一评分与止损口径。
    cand_codes = [c for _, _, c in valid_candidates]
    try:
        raw_quotes = feed.batch_quotes(cand_codes)
    except (market_feed.MarketDataError, ValueError, KeyError):
        raw_quotes = {}
    chart_bars, chart_futs = workbench_v2._submit_day_charts(
        cand_codes,
        feed=feed,
        allow_fetch=True,
        inline_single=True,
    )
    bars_by_code = workbench_v2._collect_day_charts(chart_bars, chart_futs)

    opps = [
        _enrich_opportunity_with_bars(row, raw_quotes.get(code), bars_by_code.get(code), price=price, mode=mode)
        for row, price, code in valid_candidates
    ]
    opps.sort(
        key=lambda x: (
            -float(x["total_score"] if x.get("total_score") is not None else -1.0),
            -float(x["pct_change"] if x.get("pct_change") is not None else -999.0),
            str(x.get("code") or ""),
        )
    )
    return opps[:4]


def _build_quant_highlights(db, *, capital: float, feed: market_feed.MarketFeed) -> tuple[list[dict], list[dict]]:
    try:
        ov = quant_auto.get_quant_overview(db, feed=feed, capital=capital)
    except (market_feed.MarketDataError, ValueError, KeyError, RuntimeError):
        return [], []
    if not isinstance(ov, dict):
        return [], []
    strat_by_id = {
        str(s.get("id")): s
        for s in (ov.get("strategies") or [])
        if isinstance(s, dict) and s.get("id")
    }
    rec = ov.get("recommendations") if isinstance(ov.get("recommendations"), dict) else {}
    featured: list[dict] = []
    for item in (rec.get("featured") or []):
        if not isinstance(item, dict):
            continue
        sid = str(item.get("strategy_id") or "")
        st = strat_by_id.get(sid) or {}
        metrics = st.get("metrics") if isinstance(st.get("metrics"), dict) else {}
        enriched = dict(item)
        if "name" not in enriched and st.get("name"):
            enriched["name"] = st["name"]
        if metrics:
            enriched.setdefault("annual_return_pct", metrics.get("annual_return_pct"))
            enriched.setdefault("max_drawdown_pct", metrics.get("max_drawdown_pct"))
            enriched.setdefault("sharpe_ratio", metrics.get("sharpe_ratio"))
        featured.append(enriched)
    core_satellite = [dict(cs) for cs in (ov.get("core_satellite") or []) if isinstance(cs, dict)]
    return featured, core_satellite


def build_today_brief(
    db,
    *,
    mode: str = "swing",
    capital: float = 500_000.0,
    user=None,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """构建严格只读的 3 分钟今日简报，不产生任何数据库写入。"""
    norm_mode, cap = _validate_inputs(mode, capital)
    feed = market_feed.default_feed() if feed is None else feed
    now_iso = workbench_v2._now_iso(feed)

    traffic_light = _build_traffic_light(feed)
    risk_alerts = _build_risk_alerts(db, now_iso=now_iso, user=user)
    opportunities = _build_opportunities(db, mode=norm_mode, feed=feed)
    featured_strategies, core_satellite = _build_quant_highlights(db, capital=cap, feed=feed)

    return {
        "generated_at": now_iso,
        "trade_date": traffic_light.get("trade_date"),
        "mode": norm_mode,
        "mode_label": "短线波段(5-10日)" if norm_mode == "swing" else "中线趋势(20-60日)",
        "capital": cap,
        "traffic_light": traffic_light,
        "risk_alerts": risk_alerts,
        "opportunities": opportunities,
        "featured_strategies": featured_strategies,
        "core_satellite": core_satellite,
    }
