"""交易风格分类、60 日收益相关性矩阵与 FIFO 交易归因。"""
from __future__ import annotations

from collections import deque
from datetime import date
import math
import threading
import time
import weakref

import db_backend
import market_feed


def _classify_order_style(note: str, plan_dir: str | None) -> str:
    if plan_dir == "buy_dip" or "回踩低吸" in note:
        return "回踩低吸"
    if plan_dir == "buy_breakout" or "突破追" in note:
        return "突破追入"
    if "一键跟单" in note or "量化" in note or "策略" in note:
        return "量化跟单"
    if "条件单" in note or plan_dir in ("take_profit", "stop_loss"):
        return "纪律止盈止损"
    return "盘中自主"


def _pearson_corr(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 10 or n != len(ys):
        return None
    if not (all(math.isfinite(x) for x in xs) and all(math.isfinite(y) for y in ys)):
        return None
    mx = math.fsum(xs) / n
    my = math.fsum(ys) / n
    sxx = math.fsum((x - mx) * (x - mx) for x in xs)
    syy = math.fsum((y - my) * (y - my) for y in ys)
    if not (math.isfinite(sxx) and math.isfinite(syy)) or sxx <= 1e-12 or syy <= 1e-12:
        return None
    sxy = math.fsum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    c = sxy / math.sqrt(sxx * syy)
    if not math.isfinite(c):
        return None
    return round(max(-1.0, min(1.0, c)), 2)


_ANALYTICS_LOCK = threading.Lock()
_FIFO_ATTR_CACHE: dict[tuple, dict] = {}
_CORR_MATRIX_CACHE: dict[tuple, tuple[weakref.ReferenceType | None, list[list[float | None]], list[dict], float | None]] = {}


def _invalidate_fifo_attr_cache(db) -> None:
    import workbench_v2 as wb

    scope = wb._v2_schema_cache_key(db)
    if scope is None:
        return
    with _ANALYTICS_LOCK:
        stale = [k for k in _FIFO_ATTR_CACHE if k[0] == scope]
        for k in stale:
            _FIFO_ATTR_CACHE.pop(k, None)


def _day_ordinal_fast(day_s: str, cache: dict[str, int | None]) -> int | None:
    hit = cache.get(day_s, False)  # type: ignore[arg-type]
    if hit is not False:
        return hit  # type: ignore[return-value]
    try:
        ord_v: int | None = date.fromisoformat(day_s).toordinal()
    except ValueError:
        ord_v = None
    cache[day_s] = ord_v
    return ord_v


def get_trading_analytics(db, *, feed: market_feed.MarketFeed | None = None, account: dict | None = None) -> dict:
    """计算个人交易行为归因（FIFO 批次持仓周期与模式胜率/盈亏比/纪律执行率）与当前持仓行业暴露及 60 日收益相关性矩阵。"""
    import workbench_v2 as wb

    feed = market_feed.default_feed() if feed is None else feed
    wb.ensure_v2_schema(db, feed=feed)

    # 先执行账户除权与挂单/条件单撮合，确保刚成交平仓的订单立即计入下方行为归因，与持仓口径严格一致。
    acc = wb.get_account_overview(db, feed=feed, include_history=False) if account is None else account

    ord_agg = db.execute(
        """
        SELECT COUNT(*),
               COALESCE(MAX(id), 0),
               COALESCE(MIN(id), 0),
               COALESCE(SUM(quantity), 0),
               COALESCE(ROUND(CAST(SUM(COALESCE(realized_pnl, 0.0)) AS NUMERIC), 4), 0.0),
               COALESCE(ROUND(CAST(SUM(COALESCE(fee, 0.0)) AS NUMERIC), 4), 0.0),
               COALESCE(MAX(COALESCE(settled_at, '')), ''),
               COALESCE(MAX(COALESCE(submitted_at, '')), ''),
               COUNT(DISTINCT code),
               COALESCE(SUM(CASE WHEN side = 'buy' THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(LENGTH(COALESCE(note, ''))), 0)
        FROM v2_orders WHERE status = 'filled'
        """
    ).fetchone() if db_backend.is_postgres_conn(db) else db.execute(
        """
        SELECT COUNT(*),
               COALESCE(MAX(id), 0),
               COALESCE(MIN(id), 0),
               COALESCE(SUM(quantity), 0),
               COALESCE(ROUND(SUM(COALESCE(realized_pnl, 0.0)), 4), 0.0),
               COALESCE(ROUND(SUM(COALESCE(fee, 0.0)), 4), 0.0),
               COALESCE(MAX(COALESCE(settled_at, '')), ''),
               COALESCE(MAX(COALESCE(submitted_at, '')), ''),
               COUNT(DISTINCT code),
               COALESCE(SUM(CASE WHEN side = 'buy' THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(LENGTH(COALESCE(note, ''))), 0)
        FROM v2_orders WHERE status = 'filled'
        """
    ).fetchone()
    plans = db.execute("""
        SELECT p.id, p.direction, p.stop_price, p.linked_order_id, p.outcome_status, o.status AS order_status
        FROM v2_trade_plans p LEFT JOIN v2_orders o ON p.linked_order_id = o.id ORDER BY p.id DESC
    """).fetchall()
    changes = db.execute("""
        SELECT code, account_sequence, trade_date, occurred_at, quantity_after, sellable_after
        FROM v2_position_events WHERE code <> '' ORDER BY account_sequence
    """).fetchall()
    plan_links_tuple = tuple(
        (int(p["linked_order_id"]), str(p["direction"]))
        for p in plans
        if p["linked_order_id"] is not None and int(p["linked_order_id"]) > 0
    )
    corp_splits = db.execute(
        "SELECT code, ex_date, bonus_per_10, pre_qty, post_qty FROM v2_corp_actions_applied WHERE scope_key = 'manual' ORDER BY ex_date ASC"
    ).fetchall()

    # 仅在具有稳定落盘路径/PG schema 标识时启用进程缓存，杜绝 :memory: 数据库对象地址复用串味。
    db_scope_sig = wb._v2_schema_cache_key(db)
    fifo_sig = (
        (
            db_scope_sig,
            int(ord_agg[0]),
            int(ord_agg[1]),
            int(ord_agg[2]),
            int(ord_agg[3]),
            float(ord_agg[4]),
            float(ord_agg[5]),
            str(ord_agg[6]),
            str(ord_agg[7]),
            int(ord_agg[8]),
            int(ord_agg[9]),
            int(ord_agg[10]),
            plan_links_tuple,
            tuple(tuple(row) for row in changes),
            tuple((str(sr[0]), str(sr[1]), sr[2], int(sr[3]), int(sr[4])) for sr in corp_splits),
        )
        if db_scope_sig is not None
        else None
    )
    attr_cached: dict | None = None
    if fifo_sig is not None:
        with _ANALYTICS_LOCK:
            hit_attr = _FIFO_ATTR_CACHE.get(fifo_sig)
            if hit_attr is not None:
                attr_cached = {
                    **hit_attr,
                    "by_style": [dict(x) for x in hit_attr["by_style"]],
                    "recent_closed": [dict(x) for x in hit_attr["recent_closed"]],
                }

    if attr_cached is None:
        filled_orders = db.execute(
            """SELECT id, code, name, side, quantity, fee, realized_pnl, filled_trade_date, settled_at,
                      submitted_at, note, fill_sequence, filled_at, source_snapshot_id,
                      COALESCE(NULLIF(filled_trade_date, ''), SUBSTR(settled_at,1,10), SUBSTR(submitted_at,1,10)) AS eff_day
               FROM v2_orders WHERE status = 'filled'"""
        ).fetchall()
        filled_orders = wb._replay_fill_order(filled_orders)
        resets = {}
        for change in changes:
            resets.setdefault(change["code"], deque()).append(change)
        plan_by_order = dict(plan_links_tuple)
        splits_by_code: dict[str, list[tuple[str, float, list[bool]]]] = {}
        for sr in corp_splits:
            bonus_10 = float(sr["bonus_per_10"] or 0.0)
            pre_q = int(sr["pre_qty"])
            post_q = int(sr["post_qty"])
            if bonus_10 > 0.0:
                mult = 1.0 + bonus_10 / 10.0
            elif pre_q > 0 and post_q > pre_q:
                mult = post_q / pre_q
            else:
                continue
            splits_by_code.setdefault(str(sr["code"]), []).append((str(sr["ex_date"]), mult, [False]))

        buy_lots: dict[str, deque[list]] = {}
        closed_trades: list[dict] = []
        total_fees = 0.0
        ord_cache: dict[str, int | None] = {}
        for r in filled_orders:
            oid = int(r[0])
            code = str(r[1])
            side = str(r[3])
            qty_ord = int(r[4])
            fee = float(r[5] or 0.0)
            total_fees += fee
            day_s = str(r[7] or r[8] or r[9])[:10]
            note = str(r[10] or "")
            # 导入和手工校准会重设持仓，不能延用旧买入批次的风格和持有日。
            events = resets.get(code)
            while events and not wb._fill_before_event(r, events[0]["account_sequence"], events[0]["occurred_at"]):
                change = events.popleft()
                buy_lots[code] = deque()
                if change["quantity_after"]:
                    buy_lots[code].append(dict(open_qty=change["quantity_after"], day=change["trade_date"],
                                               locked_qty=change["quantity_after"] - change["sellable_after"],
                                               lock_day=change["trade_date"], style="导入或校准",
                                               buy_id=None, source_snapshot_id=None))
            if code in splits_by_code:
                for ex_d, mult, done_flag in splits_by_code[code]:
                    if not done_flag[0] and day_s >= ex_d:
                        for lot in buy_lots.get(code, ()):
                            if lot["day"] < ex_d:
                                lot["open_qty"] = max(1, int(round(lot["open_qty"] * mult)))
                        done_flag[0] = True
            style = _classify_order_style(note, plan_by_order.get(oid))
            if side == "buy":
                buy_lots.setdefault(code, deque()).append(dict(open_qty=qty_ord, day=day_s,
                    locked_qty=qty_ord, lock_day=day_s, style=style, buy_id=oid,
                    source_snapshot_id=r["source_snapshot_id"]))
            elif r[6] is not None:
                pnl = float(r[6])
                q_lots = buy_lots.get(code, ())
                # 原单按账户移动均价结算。即使本次只扣第一批，另一个风格也已进成本。
                styles = {lot["style"] for lot in q_lots}
                remaining = qty_ord
                sources = []
                sid = r["source_snapshot_id"]
                eligible = sorted(q_lots, key=lambda lot: sid is not None and lot["source_snapshot_id"] != sid)
                for lot in eligible:
                    take = min(wb._execution_lot_sellable(lot, day_s), remaining)
                    if take <= 0:
                        continue
                    sources.append(dict(quantity=take, style=lot["style"], buy_id=lot["buy_id"],
                                        day=lot["day"] if lot["buy_id"] else None))
                    lot["open_qty"] -= take
                    remaining -= take
                    if not remaining:
                        break
                q_lots = buy_lots[code] = deque(lot for lot in q_lots if lot["open_qty"])
                if remaining:
                    sources.append(dict(quantity=remaining, style="来源待核实", buy_id=None, day=None))
                    styles.add("来源待核实")
                eff_style = next(iter(styles)) if len(styles) == 1 else "混合来源"
                # 仅按消耗股数计算卖单的加权持有天数，原单盈亏不拆给任一风格。
                end = _day_ordinal_fast(day_s, ord_cache)
                days = [_day_ordinal_fast(x["day"], ord_cache) if x["day"] else None for x in sources]
                hold_days = None
                if end is not None and all(d is not None and d <= end for d in days):
                    hold_days = round(sum(x["quantity"] * (end - d) for x, d in zip(sources, days)) / qty_ord, 1)
                closed_trades.append(
                    {
                        "order_id": oid,
                        "code": code,
                        "name": str(r[2]),
                        "date": day_s,
                        "pnl": round(pnl, 2),
                        "style": eff_style,
                        "sources": sources,
                        "cost_styles": sorted(styles),
                        "partial": bool(q_lots) if all(x["buy_id"] for x in sources) else None,
                        "hold_days": hold_days,
                    }
                )

        n_closed = len(closed_trades)
        wins = [t for t in closed_trades if t["pnl"] > 0]
        losses = [t for t in closed_trades if t["pnl"] < 0]
        win_rate = round(len(wins) / n_closed * 100.0, 1) if n_closed > 0 else None
        avg_win = round(sum(t["pnl"] for t in wins) / len(wins), 2) if wins else 0.0
        avg_loss = round(abs(sum(t["pnl"] for t in losses) / len(losses)), 2) if losses else 0.0
        payoff_ratio = round(avg_win / avg_loss, 2) if (avg_win > 0 and avg_loss > 0) else None
        durations = [t["hold_days"] for t in closed_trades if t["hold_days"] is not None]
        avg_hold = round(sum(durations) / len(durations), 1) if durations else None
        realized_sum = round(sum(t["pnl"] for t in closed_trades), 2)

        buckets: dict[str, list[dict]] = {}
        for t in closed_trades:
            buckets.setdefault(t["style"], []).append(t)
        by_style = []
        for st_name, items in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            w_cnt = sum(1 for x in items if x["pnl"] > 0)
            w_sum = sum(x["pnl"] for x in items if x["pnl"] > 0)
            l_cnt = sum(1 for x in items if x["pnl"] < 0)
            l_sum = abs(sum(x["pnl"] for x in items if x["pnl"] < 0))
            st_pr = round((w_sum / w_cnt) / (l_sum / l_cnt), 2) if (w_cnt > 0 and l_cnt > 0 and l_sum > 0) else None
            by_style.append(
                {
                    "style": st_name,
                    "trades": len(items),
                    "win_rate_pct": round(w_cnt / len(items) * 100.0, 1),
                    "realized_pnl": round(sum(x["pnl"] for x in items), 2),
                    "payoff_ratio": st_pr,
                }
            )
        attr_cached = {
            "closed_trades": n_closed,
            "win_trades": len(wins),
            "loss_trades": len(losses),
            "win_rate_pct": win_rate,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "payoff_ratio": payoff_ratio,
            "avg_holding_days": avg_hold,
            "holding_samples": len(durations),
            "total_realized_pnl": realized_sum,
            "total_fees": round(total_fees, 2),
            "by_style": by_style,
            "recent_closed": list(reversed(closed_trades[-15:])),
        }
        if fifo_sig is not None:
            with _ANALYTICS_LOCK:
                if len(_FIFO_ATTR_CACHE) >= 64:
                    _FIFO_ATTR_CACHE.clear()
                _FIFO_ATTR_CACHE[fifo_sig] = {
                    **attr_cached,
                    "by_style": [dict(x) for x in attr_cached["by_style"]],
                    "recent_closed": [dict(x) for x in attr_cached["recent_closed"]],
                }

    total_plans = len(plans)
    actionable_plans = [p for p in plans if str(p["direction"]) != "watch"]
    buy_plans = [p for p in plans if str(p["direction"]) in ("buy_dip", "buy_breakout")]
    plans_with_stop = sum(1 for p in buy_plans if p["stop_price"] is not None)
    linked = {p["id"] for p in actionable_plans if p["order_status"] in ("filled", "pending")}
    executed = {p["id"] for p in actionable_plans if p["order_status"] == "filled"}
    today = feed._now().astimezone(wb.SHANGHAI).date().isoformat()
    for pid, status, order_status, expires in db.execute("""
            SELECT c.linked_plan_id, c.status, o.status, c.expire_date
            FROM v2_conditional_orders c JOIN v2_trade_plans p ON p.id=c.linked_plan_id
            LEFT JOIN v2_orders o ON o.id=c.triggered_order_id WHERE p.direction <> 'watch'"""):
        if status == "active" and (not expires or expires >= today):
            linked.add(pid)
        elif status == "triggered" and order_status in ("pending", "filled"):
            linked.add(pid)
            if order_status == "filled":
                executed.add(pid)
    linked_plans = len(linked)
    triggered_plans = sum(1 for p in plans if str(p["outcome_status"]) == "triggered")
    stopped_plans = sum(1 for p in plans if str(p["outcome_status"]) == "stopped")

    # 组合行业集中度与 60 日收益相关性矩阵
    positions = acc["positions"]
    total_assets = float(acc["summary"]["total_assets"] or 1.0)
    ind_acc: dict[str, dict] = {}
    board_acc: dict[str, dict] = {}
    unprotected_codes: list[str] = []

    for p in positions:
        ind = str(p.get("industry") or "—")
        if market_feed.is_etf_code(p["code"]):
            ind = "ETF（未穿透）"
        elif ind.strip() in ("", "—", "-", "未知", "行业未知", "未分类", "未分类行业"):
            ind = "行业待确认"
        node = ind_acc.setdefault(ind, {"industry": ind, "market_value": 0.0, "stock_count": 0, "codes": []})
        node["market_value"] = round(node["market_value"] + float(p["market_value"]), 2)
        node["stock_count"] += 1
        node["codes"].append(p["name"])

        bd = str(p["board"])
        b_node = board_acc.setdefault(bd, {"board": bd, "market_value": 0.0, "stock_count": 0})
        b_node["market_value"] = round(b_node["market_value"] + float(p["market_value"]), 2)
        b_node["stock_count"] += 1
        if not p["configured_qty"]:
            unprotected_codes.append(p["name"])

    industry_exposure = sorted(
        [
            {
                **v,
                "weight_pct": round(v["market_value"] / total_assets * 100.0, 1),
            }
            for v in ind_acc.values()
        ],
        key=lambda x: x["weight_pct"],
        reverse=True,
    )
    board_exposure = sorted(
        [
            {
                **v,
                "weight_pct": round(v["market_value"] / total_assets * 100.0, 1),
            }
            for v in board_acc.values()
        ],
        key=lambda x: x["weight_pct"],
        reverse=True,
    )

    top_holdings = sorted(positions, key=lambda x: float(x["market_value"]), reverse=True)[:10]
    corr_codes = [p["code"] for p in top_holdings]
    corr_names = [p["name"] for p in top_holdings]
    corr_matrix: list[list[float | None]] = []
    high_corr_pairs: list[dict] = []
    avg_corr: float | None = None

    if len(corr_codes) >= 2:
        corr_key = (
            id(feed),
            str(acc.get("trade_date") or acc["session"].get("today") or ""),
            wb._feed_method_sig(feed, "stock_chart"),
            int(time.monotonic() // 15.0) if type(feed) is market_feed.MarketFeed else 0,
            tuple((p["code"], p["name"], p["price"]) for p in top_holdings),
        )
        corr_hit = None
        with _ANALYTICS_LOCK:
            cand_corr = _CORR_MATRIX_CACHE.get(corr_key)
            if cand_corr is not None and cand_corr[0] is not None and cand_corr[0]() is feed:
                corr_hit = cand_corr
        if corr_hit is not None:
            corr_matrix = [list(row_c) for row_c in corr_hit[1]]
            high_corr_pairs = [dict(hp) for hp in corr_hit[2]]
            avg_corr = corr_hit[3]
        else:
            bars_by_code = wb._parallel_day_charts(corr_codes, feed=feed, allow_fetch=True, max_fetch=10)
            ret_maps: dict[str, dict[str, float]] = {}
            all_dates_set: set[str] = set()
            for c in corr_codes:
                bars = bars_by_code.get(c, [])
                rmap: dict[str, float] = {}
                for idx in range(1, len(bars)):
                    c0 = bars[idx - 1].get("close")
                    c1 = bars[idx].get("close")
                    d1 = bars[idx].get("date")
                    if c0 is None or c1 is None or not d1:
                        continue
                    f0, f1 = float(c0), float(c1)
                    if math.isfinite(f0) and math.isfinite(f1) and f0 > 0.0 and f1 > 0.0:
                        ret_v = f1 / f0 - 1.0
                        if math.isfinite(ret_v):
                            ds_key = str(d1)
                            rmap[ds_key] = ret_v
                            all_dates_set.add(ds_key)
                ret_maps[c] = rmap

            ordered_dates = sorted(all_dates_set)
            pair_vals: list[float] = []
            n_c = len(corr_codes)
            corr_matrix = [[1.0 if i == j else None for j in range(n_c)] for i in range(n_c)]
            for i in range(n_c):
                ca = corr_codes[i]
                ma = ret_maps.get(ca, {})
                for j in range(i + 1, n_c):
                    cb = corr_codes[j]
                    mb = ret_maps.get(cb, {})
                    common = [d for d in ordered_dates if d in ma and d in mb][-60:]
                    c_val = _pearson_corr([ma[d] for d in common], [mb[d] for d in common])
                    corr_matrix[i][j] = c_val
                    corr_matrix[j][i] = c_val
                    if c_val is not None:
                        pair_vals.append(c_val)
                        if c_val >= 0.70:
                            high_corr_pairs.append(
                                {
                                    "a_code": ca,
                                    "a_name": corr_names[i],
                                    "b_code": cb,
                                    "b_name": corr_names[j],
                                    "corr": c_val,
                                }
                            )
            high_corr_pairs.sort(key=lambda x: x["corr"], reverse=True)
            if pair_vals:
                avg_corr = round(sum(pair_vals) / len(pair_vals), 2)
            try:
                feed_ref: weakref.ReferenceType | None = weakref.ref(feed)
            except TypeError:
                feed_ref = None
            if feed_ref is not None:
                with _ANALYTICS_LOCK:
                    if len(_CORR_MATRIX_CACHE) >= 64:
                        _CORR_MATRIX_CACHE.clear()
                    _CORR_MATRIX_CACHE[corr_key] = (
                        feed_ref,
                        [list(row_c) for row_c in corr_matrix],
                        [dict(hp) for hp in high_corr_pairs],
                        avg_corr,
                    )

    risk_warnings: list[str] = []
    for row in industry_exposure:
        row["classified"] = row["industry"] not in ("行业待确认", "ETF（未穿透）")
    top_ind = next((row for row in industry_exposure if row["classified"]), None)
    if top_ind and top_ind["weight_pct"] >= 40.0:
        risk_warnings.append(
            f"单一行业集中度较高：{top_ind['industry']} 占总资产 {top_ind['weight_pct']:.1f}%（含 {'、'.join(top_ind['codes'][:3])}），注意板块共振回撤。"
        )
    if high_corr_pairs:
        p0 = high_corr_pairs[0]
        risk_warnings.append(
            f"高同涨同跌暴露：{p0['a_name']} 与 {p0['b_name']} 近 60 日收益相关系数达 {p0['corr']:.2f}，分散度有限。"
        )
    for p in positions:
        if p["configured_qty"] > p["protected_qty"]:
            risk_warnings.append(f"{p['name']} 的在途卖单占用了部分或全部保护股数，请查看委托。")
    partial_stops = [p["name"] for p in positions if 0 < p["protected_qty"] < p["quantity"]]
    if partial_stops:
        risk_warnings.append(f"仅部分股数设置了保护条件 · {'、'.join(partial_stops[:4])}")
    if unprotected_codes:
        risk_warnings.append(
            f"未设保护条件：{'、'.join(unprotected_codes[:4])} 当前未挂载破位止损或移动止盈条件单。"
        )

    fully_protected = sum(p["protected_qty"] == p["quantity"] for p in positions)
    return {
        "attribution": attr_cached,
        "discipline": {
            "total_plans": total_plans,
            "actionable_plans": len(actionable_plans),
            "linked_plans": linked_plans,
            "executed_plans": len(executed),
            "buy_plans": len(buy_plans),
            "plans_with_stop": plans_with_stop,
            "protection": [{k: p[k] for k in ("code", "quantity", "configured_qty", "protected_qty", "sellable_qty")} for p in positions],
            "fully_protected": fully_protected,
            "triggered_plans": triggered_plans,
            "stopped_plans": stopped_plans,
            "stop_loss_coverage_pct": round(100 * fully_protected / len(positions), 1) if positions else None,
            "plan_stop_completion_pct": round(plans_with_stop / len(buy_plans) * 100.0, 1) if buy_plans else None,
            "execution_rate_pct": round(len(executed) / len(actionable_plans) * 100.0, 1) if actionable_plans else None,
        },
        "portfolio_risk": {
            "position_count": len(positions),
            "position_ratio_pct": acc["summary"]["position_ratio_pct"],
            "max_single_weight_pct": max((p["weight_pct"] for p in positions), default=0.0),
            "top_industry_weight_pct": top_ind["weight_pct"] if top_ind else None,
            "industry_exposure": industry_exposure,
            "board_exposure": board_exposure,
            "correlation": {
                "codes": corr_codes,
                "names": corr_names,
                "matrix": corr_matrix,
                "avg_pairwise_corr": avg_corr,
                "high_corr_pairs": high_corr_pairs,
            },
            "risk_warnings": risk_warnings,
        },
    }
