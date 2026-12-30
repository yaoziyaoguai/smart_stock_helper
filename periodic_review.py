"""个人复盘按当时已知的凭证计算，不写入模拟账户、个人账户或模型缓存。"""

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

import action_center
import db_backend
import guanshi
import personal_records
import workbench_v2 as w


STATES = ("immature", "insufficient", "unverified", "skipped", "missed", "matched")


def simulation(db, period, now):
    """仅汇总本期手动模拟原单。打开总结不能顺便撮合、校准持仓或创建账户。"""
    if period not in ("week", "month"):
        raise ValueError("请选择本周或本月")
    day = date.fromisoformat(now[:10])
    start = day - timedelta(days=day.weekday()) if period == "week" else day.replace(day=1)
    rows = []
    if db_backend.is_postgres_conn(db):
        columns = {r[0] for r in db.execute(
            """SELECT column_name FROM information_schema.columns
               WHERE table_schema=current_schema() AND table_name='v2_orders'""")}
    else:
        columns = {r[1] for r in db.execute("PRAGMA table_info(v2_orders)")}
    if columns:
        # 升级后可能先打开周月页。沿用 workbench_v2 的成交日迁移规则，只读推定并标注。
        recorded = "NULLIF(filled_trade_date, '')" if "filled_trade_date" in columns else "NULL"
        rows = db.execute(
            f"""WITH executed AS (
                    SELECT id, code, name, side, fee, realized_pnl, filled_amount,
                           {recorded} IS NULL AS estimated_day,
                           COALESCE({recorded}, CASE
                               WHEN LENGTH(settled_at)>=10 AND SUBSTR(settled_at,1,10)>=submitted_trade_date
                               THEN SUBSTR(settled_at,1,10) ELSE submitted_trade_date END) AS trade_day
                    FROM v2_orders WHERE status='filled' AND (settled_at IS NULL OR settled_at<=?)
                )
                SELECT * FROM executed WHERE trade_day BETWEEN ? AND ?
                ORDER BY trade_day DESC, id DESC""",
            (now, start.isoformat(), day.isoformat()),
        ).fetchall()

    def cents(amount):
        if amount is None:
            return None
        return int((Decimal(str(amount)) * 100).to_integral_value(rounding=ROUND_HALF_UP))

    def total(values):
        return sum(values) if values and None not in values else None

    fills = [dict(id=r["id"], code=r["code"], name=r["name"], side=r["side"], day=r["trade_day"],
                  estimated_day=bool(r["estimated_day"]),
                  fee=cents(r["fee"]), profit=cents(r["realized_pnl"]) if r["side"] == "sell" else None,
                  cash=w.order_cash_fen("filled", r["side"], r["filled_amount"], r["fee"])) for r in rows]
    # 只累计卖单已记录的实现盈亏，跨期持仓不按本期成交金额重新计算成本。
    by_code = {}
    for fill in fills:
        if fill["side"] == "sell":
            by_code.setdefault(fill["code"], []).append(fill["profit"])
    contributions = [
        dict(code=code, sales=len(values), profit=total(values)) for code, values in by_code.items()
    ]
    return dict(period=period, start=start.isoformat(), end=day.isoformat(), fills=fills,
                contributions=contributions, sales=sum(r["sales"] for r in contributions),
                profit=total([r["profit"] for r in contributions]),
                fees=total([r["fee"] for r in fills]), cash=total([r["cash"] for r in fills]))


def _signals(db, day, mode, feed):
    # 独立显示工作台的整份候选成绩单，不能把个人选择作为筛选器。
    results = {str(n): dict(total=0, mature=0, unknown=0, unmatured=0, avg_return_pct=None) for n in (5, 20)}
    if not db_backend.has_table(db, "v2_candidate_snapshots", current_schema_only=True):
        return results
    if (
        db.execute(
            "SELECT 1 FROM v2_candidate_snapshots WHERE snapshot_date<=? AND mode=? LIMIT 1", (day, mode)
        ).fetchone()
        is None
    ):
        return results
    scores = w.get_candidate_maturity_scorecard(db, mode=mode, cutoff_date=day, feed=feed)
    for card in scores["horizons"]:
        results[str(card["horizon_days"])] = dict(
            total=card["settled_count"] + card["pending_count"],
            mature=card["settled_count"],
            unknown=card["missing_quote_count"] + card["calendar_unconfirmed_count"],
            unmatured=card["unmatured_count"],
            avg_return_pct=card["avg_signal_return_pct"],
            live=card["live_frozen_stats"],
            backfill=card["backfill_stats"],
        )
    return results


def _plans(db, owner, cutoff, book, horizon):
    if not db_backend.has_table(db, "v2_plan_reminders", current_schema_only=True):
        return []
    events = defaultdict(list)
    risks = defaultdict(list)
    for r in db.execute(
        """SELECT id,kind,source_id,source_version,code,observed_at,source_at,quality,reason,evidence_ref
                         FROM v2_action_events WHERE owner=? AND observed_at<=? ORDER BY observed_at,id""",
        (owner, cutoff),
    ):
        if r["kind"] in ("risk", "holding_risk", "pending"):
            risks[r["code"]].append(dict(r))
        if r["evidence_ref"].startswith("plan:"):
            events[(r["source_id"], r["source_version"])].append(dict(r))
    choices = {}
    for r in db.execute(
        """SELECT d.* FROM v2_action_decisions d JOIN v2_action_events e ON d.event_id=e.id
                          WHERE e.owner=? AND d.created_at<=? ORDER BY d.created_at,d.version""",
        (owner, cutoff),
    ):
        if r["action"]!="read" or r["event_id"] not in choices:
            choices[r["event_id"]] = dict(r)
    receipts = {r["entry_key"]: r for r in book["entries"]}
    paired = defaultdict(list)
    for link in book["links"]:
        entry = receipts[link["entry_key"]]
        size = link["quantity"]
        amount, fee = link["amount_fen"], link["fee_fen"]
        net = None if fee is None or amount is None else (amount if entry["side"] == "sell" else -amount) - fee
        paired[link["event_id"]].append(
            dict(
                entry_key=entry["entry_key"],
                code=entry["code"],
                business_at=entry["business_at"],
                recorded_at=entry["recorded_at"],
                version=entry["version"],
                price=entry["price"],
                quantity=size,
                side=entry["side"],
                amount_fen=amount,
                fee_fen=fee,
                net_cash_fen=net,
            )
        )
    reports = {r["event_id"]: r for r in book["reports"]}
    plans = []
    observations = {}
    rows = db.execute(
        """SELECT m.*,p.quantity,p.plan_date FROM v2_plan_reminders m
                       LEFT JOIN v2_trade_plans p ON p.id=m.plan_id
                       WHERE m.owner=? AND m.created_at<=? ORDER BY m.target_date DESC,m.plan_id,m.version DESC""",
        (owner, cutoff),
    )
    for row in rows:
        group = events[(str(row["plan_id"]), str(row["version"]))]
        original = next((e for e in group if e["kind"] == "plan"), None)
        alerts = [e for e in group if e["kind"] != "plan"]
        # 已替换而从未触及、也无用户选择的草案不是另一个样本。
        if (
            row["retired_at"] is not None
            and row["retired_at"] <= cutoff
            and not alerts
            and not any(e["id"] in choices for e in group)
        ):
            continue
        eligible = [a for a in alerts if a["kind"] == "price" and a["quality"] == "verified"]
        decision = max(
            (choices[e["id"]] for e in group if e["id"] in choices), key=lambda d: d["created_at"], default=None
        )
        report = next((reports[e["id"]] for e in reversed(group) if e["id"] in reports), None)
        fills = [fill for e in group for fill in paired[e["id"]]]
        code = row["code"]
        target = row["target_date"]
        if target not in observations:
            observations[target] = w.resolve_trade_date_offset(db, target, horizon)
        until, confirmed = observations[target]
        observed = eligible[0]["observed_at"] if eligible else min(cutoff, row["valid_until"])
        risk = [r for r in risks[code] if row["created_at"] <= r["observed_at"] <= observed]
        gaps = []
        chosen_skip = decision is not None and decision["action"] == "skip"
        if report is not None and report["status"] in ("skipped", "changed_mind", "busy", "unfilled"):
            chosen_skip = True
        if chosen_skip and not fills:
            state = "skipped"
        elif target > cutoff[:10] or (not eligible and row["valid_until"] > cutoff):
            state = "immature"
        elif not eligible:
            state = "insufficient"
            gaps.append("缺少有效时段内的提醒证据")
        elif not fills:
            state = "missed" if decision is None and row["valid_until"] < cutoff else "unverified"
            gaps.append("未见关联凭证，不能推断未操作原因")
        else:
            if chosen_skip:
                gaps.append("未操作记录与已匹配凭证冲突，需人工复核")
            side = w.PLAN_DIRECTIONS[row["direction"]]["side"]
            if row["trigger_price"] is None or row["quantity"] is None:
                gaps.append("计划价格或数量未确定")
            if sum(f["quantity"] for f in fills) != row["quantity"]:
                gaps.append("个人成交与计划数量不同")
            for fill in fills:
                if fill["code"] != code:
                    gaps.append("成交证券与计划不一致")
                if fill["net_cash_fen"] is None:
                    gaps.append("凭证费用不完整")
                if side is not None and fill["side"] != side:
                    gaps.append("成交方向不可比")
                if (
                    not confirmed
                    or not target <= fill["business_at"][:10] <= until
                    or fill["business_at"] < observed
                ):
                    gaps.append("交易时间不在已证实的观察区间")
            state = "insufficient" if gaps else "matched"
        plans.append(
            dict(
                id=original["id"] if original else None,
                code=code,
                plan_id=row["plan_id"],
                version=row["version"],
                plan_date=row["plan_date"] if row["plan_date"] is not None else row["created_at"][:10],
                target_date=target,
                direction=row["direction"],
                trigger_price=row["trigger_price"],
                quantity=row["quantity"],
                state=state,
                reason=original["reason"] if original else "缺少原计划依据",
                decision=decision,
                report=report,
                alerts=alerts,
                risks=risk,
                fills=fills,
                gaps=sorted(set(gaps)),
                observation_end=until if confirmed else None,
            )
        )
    return plans


def _fen(price, qty):
    return int((Decimal(str(price)) * qty * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _round_trip(code, entries, matched, net_reference, problems):
    buys = [r for r in entries if r["side"] == "buy"]
    sells = [r for r in entries if r["side"] == "sell"]
    size = sum(r["quantity"] for r in buys)
    result = dict(
        code=code,
        quantity=size,
        buy_keys=[r["entry_key"] for r in buys],
        sell_keys=[r["entry_key"] for r in sells],
        reference_pnl_fen=None,
        actual_pnl_fen=None,
        buy_gap_fen=None,
        sell_gap_fen=None,
        fee_gap_fen=None,
        residual_fen=None,
        actual_fee_fen=None,
        reference_fee_fen=None,
        status="unknown",
    )
    if not buys or size != sum(r["quantity"] for r in sells):
        problems.add("未平仓或数量不一致")
    prices = {"buy": 0, "sell": 0}
    actual = {"buy": 0, "sell": 0}
    actual_fees = reference_fees = 0
    fee_bases = defaultdict(int)
    for row in entries:
        links = matched[row["entry_key"]]
        if row["remaining_qty"] or sum(fill["quantity"] for _, fill in links) != row["quantity"]:
            problems.add("部分成交未匹配到可核对计划")
        if row["fee_fen"] is None or row["amount_fen"] is None:
            problems.add("成交或费用未知")
            continue
        actual[row["side"]] += row["amount_fen"]
        actual_fees += row["fee_fen"]
        for plan, fill in links:
            if plan["state"] != "matched":
                problems.add("计划窗口、数量或费用不一致")
                continue
            reference = _fen(plan["trigger_price"], fill["quantity"])
            prices[row["side"]] += reference
            fee_bases[(plan["id"], row["side"])] += reference
    if problems:
        return dict(result, reason="；".join(sorted(problems)))
    if net_reference:
        reference_fees = sum(
            round(w.calc_trade_fee(code, side, amount / 100) * 100) for (_, side), amount in fee_bases.items()
        )
    benchmark = prices["sell"] - prices["buy"] - reference_fees
    pnl = actual["sell"] - actual["buy"] - actual_fees
    buy_gap = prices["buy"] - actual["buy"]
    sell_gap = actual["sell"] - prices["sell"]
    fee_gap = reference_fees - actual_fees
    residual = pnl - benchmark - buy_gap - sell_gap - fee_gap
    if residual or pnl != sum(r["net_cash_fen"] for r in entries):
        raise ValueError("成交凭证净额和归因不一致")
    return dict(
        result,
        reference_pnl_fen=benchmark,
        actual_pnl_fen=pnl,
        buy_gap_fen=buy_gap,
        sell_gap_fen=sell_gap,
        fee_gap_fen=fee_gap,
        residual_fen=residual,
        actual_fee_fen=actual_fees,
        reference_fee_fen=reference_fees,
        status="verified",
        reason="同量完整交易，参考仅为触发价假设",
    )


def _compare(entries, plans, start, reference):
    # 只在持仓归零处切分，不按订单号臆造批次先后。期前买入可以进入本期卖出的成本。
    links = defaultdict(list)
    for plan in plans:
        for fill in plan["fills"]:
            links[fill["entry_key"]].append((plan, fill))
    grouped = defaultdict(list)
    for row in entries:
        if row["kind"] in ("trade", "snapshot", "bonus"):
            grouped[row["code"]].append(row)
    results = []
    for code, rows in grouped.items():
        held = 0
        basket = []
        gaps = set()
        moments = defaultdict(list)
        imprecise = {r["business_at"][:10] for r in rows if len(r["business_at"]) == 10}
        for row in rows:
            at = row["business_at"]
            moments[at[:10] if at[:10] in imprecise else at].append(row)
        for moment, records in moments.items():
            if len({r["side"] for r in records}) > 1:
                gaps.add("同一时点的交易先后未知")
            for row in records:
                if row["kind"] == "snapshot":
                    held = row["quantity"]
                    gaps.add("仅有快照，不能反推成交")
                elif row["kind"] == "bonus":
                    held += row["quantity"]
                    gaps.add("送转导致基准数量变化，单列权益")
                else:
                    held += row["quantity"] if row["side"] == "buy" else -row["quantity"]
                    basket.append(row)
            if held < 0:
                gaps.add("缺少期初份额")
            if held == 0 and basket:
                if moment[:10] >= start:
                    results.append(_round_trip(code, basket, links, reference == "net", gaps))
                basket, gaps = [], set()
        if basket:
            results.append(_round_trip(code, basket, links, reference == "net", gaps | {"未平仓或缺少对应成交"}))
    return results


def parameters(params, now):
    raw = params.get("as_of", now[:10])
    if not isinstance(raw, str):
        raise ValueError("请输入截止日 YYYY-MM-DD")
    day = date.fromisoformat(raw).isoformat()
    if day > now[:10]:
        raise ValueError("不可提前查看未来复盘")
    horizon = params.get("horizon", 5)
    if isinstance(horizon, str) and horizon.isdigit():
        horizon = int(horizon)
    mode = params.get("mode", "swing")
    if type(horizon) is not int or not 1 <= horizon <= 60 or mode not in ("swing", "trend"):
        raise ValueError("请指定 1 至 60 个交易日及有效策略周期")
    return day, horizon, mode


def report(db, params, now, user, feed):
    end, horizon, mode = parameters(params, now)
    period, reference = params.get("period", "month"), params.get("reference", "gross")
    if period not in ("week", "month") or reference not in ("gross", "net"):
        raise ValueError("不支持的周期或参考费用口径")
    day = date.fromisoformat(end)
    start = (day.replace(day=1) if period == "month" else day - timedelta(days=day.weekday())).isoformat()
    cutoff = min(now, end + " 23:59:59")
    owner = action_center.workspace(db, user)
    if not db_backend.has_table(db, "personal_accounts", current_schema_only=True):
        raise guanshi.NotFound("请先选择个人记录账户")
    with db_backend.read_snapshot(db):
        account = personal_records._account(db, owner, params.get("account_id"))
        book = personal_records.book(db, account, cutoff)
        plans = _plans(db, owner, cutoff, book, horizon)
        later = [
            dict(
                code=entry["code"],
                recorded_at=entry["recorded_at"],
                business_at=entry["business_at"],
                entry_key=entry["entry_key"],
                reason="后来核实 · " + entry["reason"],
            )
            for entry in personal_records._history(db, account["id"], now)
            if start <= entry["business_at"][:10] <= end and entry["recorded_at"] > cutoff
        ]
    items = [
        p
        for p in plans
        if start <= p["target_date"] <= end or p["target_date"] > end and start <= p["plan_date"] <= end
    ]
    counts = Counter(p["state"] for p in items)
    counts = dict(total=len(items), **{s: counts[s] for s in STATES})
    uncertain = {r["code"] for r in book["entries"] if r.get("problem")}
    parts = _compare([r for r in book["entries"] if r["code"] not in uncertain], plans, start, reference)
    current = [r for r in book["entries"] if r["business_at"][:10] >= start]
    flows = sum(r["net_cash_fen"] for r in current if r["kind"] in ("deposit", "withdrawal"))
    income = [r["net_cash_fen"] for r in current if r["kind"] in ("tax", "dividend")]
    if any(r.get("problem") and r["kind"] in ("deposit","withdrawal") for r in current):
        flows = None
    if any(r.get("problem") and r["kind"] in ("tax","dividend") for r in current):
        income = [None]
    unmatched = sum(r["remaining_qty"] for r in current if r["kind"] == "trade")
    gaps = set(book["summary"]["gaps"])
    gaps.update(p["reason"] for p in parts if p["status"] == "unknown")
    gaps.update(reason for i in items for reason in i["gaps"])
    if unmatched:
        gaps.add(f"{unmatched} 股尚未分配至计划")
    valid = [p for p in parts if p["status"] == "verified"]
    highlights = [f"本期 {len(items)} 项计划，{counts['matched']} 项已匹配可信凭证。"]
    if valid:
        difference = sum(row["actual_pnl_fen"] - row["reference_pnl_fen"] for row in valid)
        residual = sum(abs(row["residual_fen"]) for row in valid)
        highlights.append(f"仅计 {len(valid)} 组可比交易：实际相对参考 {difference / 100:+.2f} 元，归因残差 {residual} 分。")
    if gaps:
        highlights.append(f"{len(gaps)} 处缺口，请先核对，未计算缺失部分的收益。")
    elif not valid:
        highlights.append("缺少完整对照样本，不作表现判断。")
    idle = None  # 旧流水末时点的余额不代表收盘可用资金。
    current_trades = [r for r in current if r["kind"] == "trade"]
    current_trade_keys = {r["entry_key"] for r in current_trades}
    closed_in_period = [c for c in book["summary"].get("closed", ()) if c.get("entry_key") in current_trade_keys]
    has_trade_problem = any(r.get("problem") or r.get("fee_fen") is None or r.get("amount_fen") is None for r in current_trades)
    period_fee_fen = None if has_trade_problem else sum(int(r["fee_fen"]) for r in current_trades)
    period_realized_fen = (
        None
        if (has_trade_problem or book["summary"].get("realized_pnl_fen") is None)
        else (sum(int(c["realized_pnl_fen"]) for c in closed_in_period) if closed_in_period else None)
    )
    receipt_summary = dict(
        trade_count=len(current_trades),
        buy_count=sum(1 for r in current_trades if r.get("side") == "buy"),
        sell_count=sum(1 for r in current_trades if r.get("side") == "sell"),
        closed_count=len(closed_in_period),
        period_realized_pnl_fen=period_realized_fen,
        period_fee_fen=period_fee_fen,
        account_realized_pnl_fen=book["summary"].get("realized_pnl_fen"),
    )
    return dict(
        period=period,
        start=start,
        end=end,
        cutoff=cutoff,
        horizon=horizon,
        mode=mode,
        reference=reference,
        account=dict(id=account["id"], alias=account["alias"]),
        highlights=highlights,
        counts=counts,
        items=items,
        attributions=parts,
        carry=[i for i in plans if i["target_date"] < start and i["fills"]],
        later=later,
        gaps=sorted(gaps),
        signals=_signals(db, end, mode, feed),
        external_flow_fen=flows,
        income_fen=sum(income) if None not in income else None,
        unmatched_qty=unmatched,
        idle_cash_fen=idle,
        issues=book["issues"],
        capital_events=[r for r in current if r["kind"] not in ("trade", "snapshot")],
        unpaired=[r for r in current if r["kind"] == "trade" and r["remaining_qty"]],
        code_names=dict(book.get("code_names") or {}),
        receipt_summary=receipt_summary,
    )


def answer(db, params, now, user, feed):
    question = params.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 300:
        raise ValueError("请输入 300 字以内的复盘问题")
    result = report(db, params, now, user, feed)
    counts = result["counts"]
    items = result["items"]
    ids = [i["id"] for i in items if i["id"] is not None]
    ids.extend(f["entry_key"] for i in items for f in i["fills"])
    cases = []
    text = [f"{result['start']} 至 {result['end']} · {len(items)} 项计划，{len(result['gaps'])} 处缺口。"]
    if "风险" in question:
        explicit = [
            i
            for i in items
            if i["decision"] is not None and i["decision"]["action"] == "skip" and "风险" in i["decision"]["reason"]
        ]
        text.append(f"本人明确记录因风险跳过 {len(explicit)} 项。仅有风险提示不能推断未操作原因。")
        text.extend(f"计划 #{i['plan_id']}：{i['decision']['reason']}" for i in explicit)
    elif "少看" in question or "晚一" in question:
        from workday_experiment import report as experiment

        replay = experiment(db, as_of=result["cutoff"], mode=result["mode"], horizon=result["horizon"])
        # 共同样本内逐期呈现，不把“留现”和“跳过”计作实际持仓，不混入回填结果。
        for group in replay["groups"]:
            rows = {r["timing"]: r for r in group["rows"] if r["variant"] == "cash" and r["budget"] == 100000}
            for day in group["common_dates"]:
                if not result["start"] <= day <= result["end"]:
                    continue
                periods = {
                    timing: next(p for p in row["periods"] if p["signal_date"] == day)
                    for timing, row in rows.items()
                }
                cases.append(
                    dict(
                        signal_date=day,
                        source=group["provenance"],
                        budget=100000,
                        next_fen=periods["next_open"]["net_pnl_fen"],
                        late_fen=periods["late_open"]["net_pnl_fen"],
                        skip_fen=periods["skip"]["net_pnl_fen"],
                    )
                )
        text.append(
            f"本期同一批信号的共同样本 {len(cases)} 期。10 万元固定预算，不可买留现；日线不能证明盘中成交。"
        )
        for row in cases[:3]:
            label = "前瞻" if row["source"] == "live_frozen" else "回填"
            text.append(
                f"{label} {row['signal_date']}：次日开盘 {row['next_fen'] / 100:+.2f} 元，迟一日 {row['late_fen'] / 100:+.2f} 元，跳过 {row['skip_fen'] / 100:+.2f} 元。"
            )
        if len(cases) < 2:
            text.append("样本不足，不判断策略优劣。")
    else:
        text.append(
            f"主动放弃未做 {counts['skipped']} 项，到价提醒后未记录处理 {counts['missed']} 项，待补凭证核验 {counts['unverified']} 项。"
        )
        for item in result["attributions"]:
            if item["status"] == "verified":
                text.append(
                    f"{item['code']} 参考 {item['reference_pnl_fen'] / 100:.2f} 元，实际 {item['actual_pnl_fen'] / 100:.2f} 元，买入、卖出、费用差依次为 {item['buy_gap_fen']}、{item['sell_gap_fen']}、{item['fee_gap_fen']} 分。"
                )
    return dict(
        answer="\n".join(text),
        experiment=cases,
        sample_count=len(items),
        evidence_ids=ids,
        gaps=result["gaps"],
        source="local_evidence",
    )
