"""3 分钟今日简报（严格只读聚合）：统一盘面红绿灯、持仓与计划警报、精选机会止损参考与量化策略速览。"""
from __future__ import annotations

import math
import threading

import action_center
import market_feed
import quant_auto
import quant_v2
import workbench_v2

_VALID_MODES = ("swing", "trend")
_MIN_CAPITAL = 10_000.0
_MAX_CAPITAL = 100_000_000.0
_BREADTH_LOCK = threading.Lock()
_LAST_DEFAULT_SETTLED_BREADTH: tuple[str, dict] | None = None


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

    global _LAST_DEFAULT_SETTLED_BREADTH
    breadth = ov.get("breadth") if isinstance(ov.get("breadth"), dict) else {}
    raw_temp = breadth.get("temperature")
    breadth_ok = breadth.get("available") is not False and raw_temp is not None and math.isfinite(float(raw_temp))
    ov_day = str(ov.get("trade_date") or "")
    is_trading = bool((ov.get("session") or {}).get("is_trading_hours"))
    if breadth_ok and getattr(feed, "_uses_default_http", False) and ov_day and not is_trading:
        with _BREADTH_LOCK:
            _LAST_DEFAULT_SETTLED_BREADTH = (ov_day, dict(breadth))
    elif not breadth_ok and getattr(feed, "_uses_default_http", False) and ov_day and not is_trading:
        with _BREADTH_LOCK:
            cached_b = _LAST_DEFAULT_SETTLED_BREADTH
        if cached_b is not None and cached_b[0] == ov_day:
            breadth = dict(cached_b[1])
            raw_temp = breadth.get("temperature")
            breadth_ok = raw_temp is not None and math.isfinite(float(raw_temp))

    if not breadth_ok:
        code, label, pos_cap = "yellow", "数据待补齐 · 均衡观察", 50
        temp_val = None
        summary = str(breadth.get("action_hint") or "盘面温度数据暂缺，建议以均衡仓位观察主线强弱。")
    else:
        temp_val = round(float(raw_temp), 1)
        raw_cap = breadth.get("suggested_pos_cap_pct")
        cap_override = int(round(float(raw_cap))) if (raw_cap is not None and math.isfinite(float(raw_cap))) else None
        if temp_val >= 58.0:
            code, label, default_cap = "green", "偏暖可攻", 70
            fallback_hint = "涨多跌少情绪偏暖，可围绕高分主线回踩低吸，总仓位上限 70%。"
        elif temp_val >= 38.0:
            code, label, default_cap = "yellow", "震荡均衡", 50
            fallback_hint = "盘面强弱分化，建议去弱留强并严守破位止损，总仓位上限 50%。"
        else:
            code, label, default_cap = "red", "偏冷防守", 25
            fallback_hint = "市场亏钱效应偏重，以控仓防守和回避破位为主，总仓位上限 25%。"
        pos_cap = cap_override if cap_override is not None else default_cap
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


def _inspect_personal_holdings_readonly(
    db,
    *,
    owner: str,
    now_iso: str,
    feed: market_feed.MarketFeed | None,
) -> dict:
    """严格只读扫描个人实盘账本（#personal）当前持仓的破止损、深回撤、当日急跌与已缓存事件风险，如实区分已核验、过期参考与取数失败，不写数据库、不触发外发。"""
    import db_backend
    import personal_records

    result = {
        "total_codes": 0,
        "verified_codes": 0,
        "stale_codes": 0,
        "unchecked_codes": 0,
        "unchecked_list": [],
        "stale_list": [],
        "book_error": None,
        "quote_error": None,
        "alerts": [],
    }
    if not db_backend.has_table(db, "personal_accounts"):
        return result
    try:
        accounts, _ = personal_records._books(db, owner, now_iso)
    except (*db_backend.OperationalError, ValueError) as exc:
        result["book_error"] = str(exc) or "实盘账本读取异常"
        return result
    if not accounts:
        return result

    agg_qty: dict[str, int] = {}
    agg_cost_fen: dict[str, int] = {}
    has_full_cost: dict[str, bool] = {}
    for acc in accounts:
        summ = acc.get("summary") if isinstance(acc, dict) else None
        for pos in (summ.get("positions") or ()) if isinstance(summ, dict) else ():
            code = str(pos.get("code") or "").strip()
            qty = int(pos.get("quantity") or 0)
            if not code or qty <= 0:
                continue
            agg_qty[code] = agg_qty.get(code, 0) + qty
            c_fen = pos.get("cost_fen")
            if c_fen is not None and has_full_cost.get(code, True):
                agg_cost_fen[code] = agg_cost_fen.get(code, 0) + int(c_fen)
                has_full_cost[code] = True
            else:
                has_full_cost[code] = False

    if not agg_qty:
        return result

    codes = sorted(agg_qty)
    result["total_codes"] = len(codes)
    plan_stops: dict[str, float] = {}
    if db_backend.has_table(db, "v2_trade_plans"):
        placeholders = ",".join("?" for _ in codes)
        for prow in db.execute(
            f"""SELECT code, COALESCE(stop_price, CASE WHEN direction = 'stop_loss' THEN trigger_price END) AS eff_stop
                FROM v2_trade_plans
                WHERE outcome_status = 'pending' AND code IN ({placeholders})
                ORDER BY id DESC""",
            tuple(codes),
        ).fetchall():
            c_p = str(prow["code"])
            sl_p = prow["eff_stop"]
            if c_p not in plan_stops and sl_p is not None and float(sl_p) > 0:
                plan_stops[c_p] = float(sl_p)

    quotes: dict[str, dict] = {}
    if feed is None:
        result["quote_error"] = "缺少行情数据源"
    else:
        try:
            quotes = feed.batch_quotes(codes)
        except market_feed.MarketDataError as exc:
            quotes = {}
            result["quote_error"] = str(exc) or "实时行情暂不可用"

    now_day = now_iso[:10]
    now_hms = now_iso[11:19] if len(now_iso) >= 19 else "00:00:00"
    expect_today_quote = (
        now_hms >= "09:30:00"
        and workbench_v2._is_exchange_trading_day(db, now_day) == (True, True)
    )

    funda_cache = getattr(feed, "_funda_cache", None) if feed is not None else None
    personal_alerts: list[dict] = []
    for code in codes:
        q = quotes.get(code) if isinstance(quotes, dict) else None
        px = quant_v2._finite_or(q.get("price")) if isinstance(q, dict) else None
        pct = quant_v2._finite_or(q.get("pct_change")) if isinstance(q, dict) else None
        raw_q_at = str(q.get("quote_at") or "").strip() if isinstance(q, dict) else ""
        raw_td = str(q.get("trade_date") or "").strip() if isinstance(q, dict) else ""
        name = str(q.get("name") or "").strip() if isinstance(q, dict) else ""
        disp = f"{name}({code})" if name and name != code else code

        is_bad_quote = (
            not isinstance(q, dict)
            or bool(q.get("corrupt_quote"))
            or bool(q.get("out_of_order"))
            or px is None
            or px <= 0
        )
        if is_bad_quote:
            result["unchecked_codes"] += 1
            result["unchecked_list"].append(code)
            q_quality = "missing"
            q_at = "时间未知"
        else:
            is_stale = (
                bool(q.get("stale_quote"))
                or (expect_today_quote and bool(raw_td) and raw_td < now_day)
            )
            if raw_q_at:
                q_at = raw_q_at[:16]
            elif raw_td:
                q_at = f"{raw_td} 时间未知"
            else:
                q_at = "时间未知"
            if is_stale:
                q_quality = "stale"
                result["stale_codes"] += 1
                result["stale_list"].append(code)
            elif not raw_q_at:
                q_quality = "unverified"
                result["stale_codes"] += 1
                result["stale_list"].append(code)
            else:
                q_quality = "verified"
                result["verified_codes"] += 1

        stale_suffix = ""
        if q_quality == "stale":
            stale_suffix = f"（基于 {raw_td or '历史'} 旧行情参考，待刷新核验）"
        elif q_quality == "unverified":
            stale_suffix = "（行情缺少精确时间戳，待刷新核验）"

        if not is_bad_quote and px is not None and px > 0:
            stop_px = plan_stops.get(code)
            qty = agg_qty[code]
            avg_cost = (
                (agg_cost_fen[code] / 100.0 / qty)
                if (has_full_cost.get(code) and agg_cost_fen.get(code, 0) > 0 and qty > 0)
                else None
            )
            if stop_px is not None and px <= stop_px:
                personal_alerts.append({
                    "id": "",
                    "target_href": "#personal",
                    "kind": "personal_holding_risk",
                    "code": disp,
                    "reason": f"实盘持仓现价 {px:.2f} 元已触及/跌破计划止损位 {stop_px:.2f} 元，请核对止损纪律{stale_suffix}",
                    "observed_at": q_at,
                    "priority": 0,
                    "quality": q_quality,
                })
            elif avg_cost is not None and avg_cost > 0 and px <= avg_cost * 0.92:
                dd_pct = (1.0 - px / avg_cost) * 100.0
                personal_alerts.append({
                    "id": "",
                    "target_href": "#personal",
                    "kind": "personal_holding_risk",
                    "code": disp,
                    "reason": f"实盘持仓较记账成本（{avg_cost:.2f} 元）回撤 {dd_pct:.1f}%，请核对仓位与防守位{stale_suffix}",
                    "observed_at": q_at,
                    "priority": 0,
                    "quality": q_quality,
                })
            elif pct is not None and pct <= -5.0:
                personal_alerts.append({
                    "id": "",
                    "target_href": f"#watch?code={code}",
                    "kind": "personal_holding_risk",
                    "code": disp,
                    "reason": f"实盘持仓当日下跌 {pct:.2f}%，建议查看支撑位与公告异动{stale_suffix}",
                    "observed_at": q_at,
                    "priority": 1,
                    "quality": q_quality,
                })

        if funda_cache is not None and hasattr(funda_cache, "inspect"):
            st_ev, ev_obj = funda_cache.inspect(f"events:{code}")
            if st_ev in ("fresh", "stale") and isinstance(ev_obj, dict) and ev_obj.get("risk_flags"):
                flags_txt = "、".join(str(x) for x in ev_obj["risk_flags"][:2])
                ev_time = str(ev_obj.get("fetched_at") or ev_obj.get("as_of") or "").strip()
                ev_obs = ev_time[:16] if ev_time else "时间未知"
                ev_qual = "verified" if (st_ev == "fresh" and bool(ev_time)) else ("stale" if st_ev == "stale" else "unverified")
                ev_note = "（历史缓存事件参考，建议打开个股页刷新核验）" if ev_qual != "verified" else ""
                personal_alerts.append({
                    "id": "",
                    "target_href": f"#watch?code={code}",
                    "kind": "personal_holding_risk",
                    "code": disp,
                    "reason": f"实盘持仓事件排雷提醒：{flags_txt}{ev_note}",
                    "observed_at": ev_obs,
                    "priority": 0,
                    "quality": ev_qual,
                })

    result["alerts"] = personal_alerts
    return result


def _build_risk_alerts(db, *, now_iso: str, user=None, feed: market_feed.MarketFeed | None = None) -> dict:
    owner = action_center.workspace(db, user)
    ac = action_center.read(db, {}, now_iso, owner)
    items = ac.get("items") or []
    pending_items = [it for it in items if _is_pending_action(it)]
    pcheck = _inspect_personal_holdings_readonly(
        db, owner=owner, now_iso=now_iso, feed=feed
    )
    personal_total = int(pcheck["total_codes"])
    personal_checked = int(pcheck["verified_codes"])
    personal_stale = int(pcheck["stale_codes"])
    personal_unchecked = int(pcheck["unchecked_codes"])
    personal_alerts = list(pcheck["alerts"])
    book_error = pcheck["book_error"]
    quote_error = pcheck["quote_error"]

    holding_risk_count = (
        sum(1 for it in pending_items if it.get("kind") in ("holding_risk", "risk"))
        + len(personal_alerts)
    )
    jobs = (ac.get("health") or {}).get("jobs") or {}
    has_job_issue = any(isinstance(j, dict) and j.get("status") in ("failed", "partial") for j in jobs.values())
    checkup_incomplete = bool(book_error or personal_unchecked > 0 or personal_stale > 0)
    total_pending = len(pending_items) + len(personal_alerts)
    status = "warn" if (total_pending or has_job_issue or checkup_incomplete) else "clear"
    merged_top = list(personal_alerts) + [
        {
            "id": it.get("id"),
            "target_href": f"#actions?id={it.get('id')}" if it.get("id") else "#actions",
            "kind": it.get("kind"),
            "code": it.get("code"),
            "reason": it.get("reason"),
            "observed_at": it.get("observed_at") or "时间未知",
            "priority": it.get("priority"),
            "quality": it.get("quality") or "unverified",
        }
        for it in pending_items
    ]
    if book_error:
        coverage_scope = "degraded"
        coverage_note = f"实盘记账账本读取失败（{book_error}），尚未完成实盘持仓核验，请重试或前往实盘记账检查。"
    elif personal_total > 0:
        if not checkup_incomplete:
            coverage_scope = "all_books"
            coverage_note = f"已同步核验 {personal_checked}/{personal_total} 只实盘记账持仓、模拟盘持仓与待执行计划（行情与已缓存事件）。"
        else:
            coverage_scope = "partial_books"
            parts = [f"实盘记账应查 {personal_total} 只：实时已核验 {personal_checked} 只"]
            if personal_stale > 0:
                parts.append(f"旧行情/缺时间戳参考 {personal_stale} 只")
            if personal_unchecked > 0:
                miss_preview = "、".join(pcheck["unchecked_list"][:3])
                parts.append(f"未获取行情 {personal_unchecked} 只（{miss_preview}）")
            why = f"；原因：{quote_error}" if quote_error else ""
            coverage_note = "，".join(parts) + f"{why}。未核验完前不判定为安全，请点击重试刷新。"
    else:
        coverage_scope = "sim_and_watch_only"
        coverage_note = "当前体检范围：模拟盘持仓、自选与计划（尚未登记实盘持仓，导入交割单或快照后自动纳入）。"
    return {
        "status": status,
        "pending_count": total_pending,
        "holding_risk_count": holding_risk_count,
        "personal_holdings_total": personal_total,
        "personal_holdings_checked": personal_checked,
        "personal_holdings_stale": personal_stale,
        "personal_holdings_unchecked": personal_unchecked,
        "unchecked_codes": pcheck["unchecked_list"],
        "checkup_incomplete": checkup_incomplete,
        "quote_error": quote_error,
        "book_error": book_error,
        "coverage_scope": coverage_scope,
        "coverage_note": coverage_note,
        "has_health_issue": has_job_issue,
        "last_success_at": ac.get("last_success_at"),
        "top_items": merged_top[:4],
    }


def _enrich_opportunity_with_bars(
    row: dict,
    detail: dict | None,
    bars: list[dict] | None,
    *,
    price: float,
    mode: str,
    alpha_row: dict | None = None,
) -> dict:
    fallback_mult = 0.94 if mode == "swing" else 0.92
    fallback_stop = round(price * fallback_mult, 2)
    fallback_sup = round(price * (0.97 if mode == "swing" else 0.95), 2)
    fallback_res = round(price * (1.08 if mode == "swing" else 1.15), 2)
    code = str(row.get("code") or "")
    row_levels = row.get("levels")
    quote_detail = detail if isinstance(detail, dict) else row
    eff_alpha_row = alpha_row if isinstance(alpha_row, dict) else row

    scored: dict | None = None
    if bars:
        bar_sc = quant_v2.score_stock_with_bars(quote_detail, bars, mode=mode)
        if eff_alpha_row.get("alpha_blended"):
            bar_sc = quant_v2.blend_bar_score_with_alpha(
                bar_sc,
                eff_alpha_row,
                mode=mode,
                is_st=bool(quote_detail.get("is_st")),
                tradable=quant_v2.effective_tradable(quote_detail),
                bars=bars,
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
    src_alpha = scored if (scored is not None and scored.get("alpha_blended")) else row
    if src_alpha.get("alpha_grade") is not None:
        item["alpha_grade"] = src_alpha.get("alpha_grade")
    if src_alpha.get("alpha_percentile") is not None:
        item["alpha_percentile"] = src_alpha.get("alpha_percentile")
    if src_alpha.get("sector_percentile") is not None:
        item["sector_percentile"] = src_alpha.get("sector_percentile")
    if src_alpha.get("sector_peer_count") is not None:
        item["sector_peer_count"] = src_alpha.get("sector_peer_count")
    if src_alpha.get("sector_ranked") is not None:
        item["sector_ranked"] = bool(src_alpha.get("sector_ranked"))
    if src_alpha.get("alpha_score") is not None:
        item["alpha_score"] = src_alpha.get("alpha_score")
    if eff_alpha_row.get("alpha_pool_label"):
        item["alpha_pool_label"] = eff_alpha_row.get("alpha_pool_label")
    return item


def _build_opportunities_with_status(
    db, *, mode: str, feed: market_feed.MarketFeed
) -> tuple[list[dict], str, str]:
    try:
        screen = workbench_v2.screen_pool(
            db,
            pool="hs300",
            mode=mode,
            limit=12,
            exclude_st=True,
            feed=feed,
        )
    except market_feed.MarketDataError as exc:
        return [], "unavailable", f"沪深 300 实时行情暂不可用（{exc}），暂未生成精选候选。"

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
        return [], "empty", "当前沪深 300 池暂无符合条件的精选候选。"

    # 并发复用日 K 与原始报价缓存，使今日简报前排机会与个股详情页、K线深评保持 100% 同一评分与止损口径。
    cand_codes = [c for _, _, c in valid_candidates]
    opp_status = "ok"
    opp_note = ""
    try:
        raw_quotes = feed.batch_quotes(cand_codes)
    except market_feed.MarketDataError as exc:
        raw_quotes = {}
        opp_status = "partial"
        opp_note = f"部分实时盘口暂缺（{exc}），已按可用快照与日 K 线生成候选。"
    chart_bars, chart_futs = workbench_v2._submit_day_charts(
        cand_codes,
        feed=feed,
        allow_fetch=True,
        inline_single=True,
    )
    bars_by_code = workbench_v2._collect_day_charts(chart_bars, chart_futs)

    opps = [
        _enrich_opportunity_with_bars(
            row,
            raw_quotes.get(code),
            bars_by_code.get(code),
            price=price,
            mode=mode,
            alpha_row=workbench_v2._lookup_cached_pool_alpha(
                feed,
                code,
                mode,
                db=db,
                preferred_pool="hs300",
                expected_trade_date=str(row.get("trade_date") or "") or None,
            ),
        )
        for row, price, code in valid_candidates
    ]
    opps.sort(
        key=lambda x: (
            -float(x["total_score"] if x.get("total_score") is not None else -1.0),
            -float(x["pct_change"] if x.get("pct_change") is not None else -999.0),
            str(x.get("code") or ""),
        )
    )
    return opps[:4], opp_status, opp_note


def _build_opportunities(db, *, mode: str, feed: market_feed.MarketFeed) -> list[dict]:
    opps, _, _ = _build_opportunities_with_status(db, mode=mode, feed=feed)
    return opps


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
    risk_alerts = _build_risk_alerts(db, now_iso=now_iso, user=user, feed=feed)
    opportunities, opp_status, opp_note = _build_opportunities_with_status(db, mode=norm_mode, feed=feed)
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
        "opportunities_status": opp_status,
        "opportunities_note": opp_note,
        "featured_strategies": featured_strategies,
        "core_satellite": core_satellite,
    }
