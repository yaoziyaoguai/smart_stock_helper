"""上班族预算与缺席对照。只读指定工作空间已冻结的排名和可见的原始开盘归档。"""

from collections import defaultdict
from datetime import date, datetime, timedelta
import math

import db_backend
import guanshi
import market_feed
import quant_auto as qa
import workbench_v2 as w


VERSION = "workday-open-v2"
BUDGETS = (30000, 50000, 100000)
VARIANTS = ("original", "cash", "substitute")
TIMINGS = ("next_open", "late_open", "skip")
TOP = 4
BENCHMARK = qa.BENCHMARK_CODE


def _sessions(day, count, calendar):
    cursor = date.fromisoformat(day)
    days = []
    while len(days) < count:
        cursor += timedelta(days=1)
        opened, known = w._classify_calendar_day(cursor, calendar, None, set())
        if not known:
            return []
        if opened:
            days.append(cursor.isoformat())
    return days


def _archive(db, days, codes, cutoff):
    if not days or not db_backend.has_table(db, "archives"):
        return {}
    # 只取各日自己的归档，不从今天的前复权图表回看过去，也不重写原始快照。
    marks = {}
    for row in db.execute(
        """SELECT day,created,mode,compact FROM archives
            WHERE day BETWEEN ? AND ? AND verified=1 AND origin='provider' ORDER BY day""",
        (min(days), max(days)),
    ):
        day = row["day"]
        at = row["created"].replace("T", " ")[:19]
        if day not in days or at > cutoff or at < day + " 15:00:00":
            continue
        # compact 与原始快照同一事务冻结，保留当天原始栏位，避免每次解压 121 天历史。
        snap = guanshi.decoded(row["compact"])
        if "stocks" not in snap:
            raw = db.execute("SELECT snapshot FROM archives WHERE day=?", (day,)).fetchone()
            snap = guanshi.decoded(raw[0])
        if snap["date"] != day or snap["source"] != "BaoStock":
            continue
        for code, bar in guanshi._index_snapshot_by_code(snap).items():
            if code not in codes or bar["date"] != day or bar.get("price_basis", "raw") != "raw":
                continue
            marks[day, code] = dict(
                open=bar.get("open"),
                previous_close=bar.get("previous_close"),
                tradable=bar.get("tradable"),
                is_st=bar.get("is_st"),
                factor=bar.get("back_adjust_factor"),
                observed_at=at,
                provenance=row["mode"],
            )
    return marks


def _load(db, cutoff, mode, horizon):
    samples = []
    if not db_backend.has_table(db, "v2_candidate_runs", current_schema_only=True):
        return samples, {}
    rows = db.execute(
        """SELECT c.id,c.snapshot_date,c.code,c.rank_num,c.signal_close,c.min_lot,c.rule_version,
               c.provenance,c.created_at,r.item_count,r.updated_at FROM v2_candidate_snapshots c
               JOIN v2_candidate_runs r ON r.snapshot_date=c.snapshot_date AND r.mode=c.mode AND r.provenance=c.provenance
               WHERE c.mode=? AND c.snapshot_date<=? AND r.status='succeeded'
               ORDER BY c.snapshot_date,c.rank_num,c.id""",
        (mode, cutoff[:10]),
    )
    by_day = defaultdict(list)
    for row in rows:
        if max(row["created_at"], row["updated_at"]) <= cutoff:
            by_day[row["snapshot_date"]].append(row)
    if not by_day:
        return samples, {}
    calendar = {}
    if db_backend.has_table(db, "trading_calendar"):
        calendar = dict(
            db.execute(
                "SELECT day,is_open FROM trading_calendar WHERE day>=? AND updated_at<=?", (min(by_day), cutoff)
            )
        )
    classifications = defaultdict(list)
    if db_backend.has_table(db, "industry_classifications"):
        for label in db.execute(
            """SELECT code,industry,standard,effective_date,observed_at,source
                    FROM industry_classifications WHERE effective_date<=? ORDER BY effective_date DESC,observed_at DESC,standard""",
            (cutoff[:10],),
        ):
            classifications[label["code"]].append(label)
    days = set()
    codes = {BENCHMARK}
    for day, signals in by_day.items():
        run = signals[0]
        stamp = max(run["updated_at"], max(s["created_at"] for s in signals))
        if len(signals) != run["item_count"]:
            continue
        window = _sessions(day, horizon + 1, calendar)
        candidates = []
        for s in signals:
            code = s["code"]
            codes.add(code)
            px = s["signal_close"]
            lot = s["min_lot"]
            # 回填日再早，当时尚未看到的分类也不能算作已知行业。
            observed_by = min(day + " 23:59:59", stamp)
            label = next(
                (
                    r
                    for r in classifications[code]
                    if r["effective_date"] <= day
                    and r["observed_at"].replace("T", " ")[:19] <= observed_by
                    and r["industry"] not in ("", "—", "未知")
                ),
                None,
            )
            candidates.append(
                dict(
                    code=code,
                    rank=s["rank_num"],
                    price=px,
                    min_lot=lot,
                    min_cost_fen=round(px * lot * 100),
                    snapshot_id=s["id"],
                    rule_version=s["rule_version"],
                    industry=label["industry"] if label is not None else None,
                    classification=dict(label) if label is not None else None,
                    board=market_feed.board_name(code),
                )
            )
        days.update(d for d in window if d <= cutoff[:10])
        samples.append(
            dict(
                signal_date=day,
                available_at=stamp,
                provenance=run["provenance"],
                window=window,
                candidates=candidates,
            )
        )
    return samples, _archive(db, days, codes, cutoff)


def _panel(marks):
    charts = {}
    for (day, code), mark in marks.items():
        if code not in charts:
            charts[code] = (code, [], {})
        charts[code][1].append(
            dict(
                date=day,
                open=mark["open"],
                price_basis="raw",
                tradable=mark["tradable"],
                previous_close=mark["previous_close"],
                is_st=mark["is_st"],
            )
        )
    return qa._build_panel_from_charts(charts, bench_code=BENCHMARK, data_source="archive")


def _period(sample, budget, variant, timing, cutoff, marks, panel, *, slots=TOP):
    capital = budget * 100
    cap = capital // slots
    candidates = [dict(c, affordable=c["min_cost_fen"] <= cap) for c in sample["candidates"]]
    window = sample["window"]
    day = sample["signal_date"]
    buy_index = 1 if timing == "late_open" else 0
    target = None if not window or timing == "skip" else window[buy_index]
    exit_day = window[-1] if window else None
    excluded, trades = [], []
    result = dict(
        signal_date=day,
        available_at=sample["available_at"],
        target_date=target,
        exit_date=exit_day,
        candidates=candidates,
        excluded=excluded,
        trades=trades,
        status="pending",
        net_pnl_fen=None,
        idle_fen=None,
        benchmark_pct=None,
        max_drawdown_pct=None,
        known_at=None,
    )
    if not window:
        result["status"] = "calendar_unknown"
        return result
    if target == exit_day:
        result["status"] = "no_t1_window"
        return result
    if (
        sample["provenance"] == "live_frozen"
        and not day + " 15:00:00" <= sample["available_at"] < window[0] + " 09:25:00"
    ):
        result["status"] = "late_signal"
        return result
    if exit_day + " 09:30:00" > cutoff:
        return result
    latest = exit_day + " 09:30:00"

    def observe(date_key, code):
        nonlocal latest
        bar = marks.get((date_key, code))
        if bar is not None:
            if sample["provenance"] == "live_frozen" and bar["provenance"] != "forward":
                return None
            latest = max(latest, bar["observed_at"])
        return bar

    benchmark = [observe(d, BENCHMARK) for d in window]
    start, end = benchmark[0], benchmark[-1]
    if all(_consistent_open(mark, start) for mark in benchmark):
        result["benchmark"] = dict(
            code=BENCHMARK, start_day=window[0], end_day=exit_day, start_open=start["open"], end_open=end["open"]
        )
        result["benchmark_pct"] = round((end["open"] / start["open"] - 1) * 100, 6)
    cash = capital
    failed = False
    selected = 0
    for i, item in enumerate(candidates):
        code = item["code"]

        def exclude(reason):
            excluded.append(dict(code=code, reason=reason))

        if timing == "skip":
            exclude("明确跳过，不模拟成交")
            continue
        if (variant != "substitute" and i >= slots) or selected >= slots:
            exclude("不在冻结的目标席位内")
            continue
        if variant != "original" and not item["affordable"]:
            exclude("收盘预算不足一手" + ("，按原排名递补" if variant == "substitute" else "，留现"))
            continue
        # 递补只能按收盘时的可负担性选择；开盘停牌和涨停绝不触发事后换股。
        selected += 1
        bar = observe(target, code)
        if bar is None or bar["tradable"] is None:
            failed = True
            exclude("缺少原始开盘价或交易状态")
            continue
        if bar["tradable"] is False:
            exclude("停牌或不可交易")
            continue
        if (
            not _positive_open(bar)
            or bar["is_st"] is None
            or bar["previous_close"] is None
            or bar["previous_close"] <= 0
        ):
            failed = True
            exclude("开盘或涨跌停依据不足")
            continue
        series = panel.series[code]
        ok, reason = qa._can_fill_at_open(series, panel.date_idx[target], target, "buy")
        if not ok:
            exclude(reason)
            if reason.startswith("缺少"):
                failed = True
            continue
        px = bar["open"]
        allowance = min(cap, cash)
        qty, amount, buy_fee = qa._funded_buy(code, round(px * 1000), cap, cash, target)
        if qty < item["min_lot"]:
            exclude("目标日开盘预算不足一手或费用")
            continue
        cash -= amount + buy_fee
        trade = dict(
            code=code,
            snapshot_id=item["snapshot_id"],
            quantity=qty,
            entry_price=px,
            entry_fee_version=w.FEE_VERSION if target >= w.FEE_V2_START else "legacy-v1",
            amount_fen=amount,
            budget_fen=allowance,
            cash_after_buy_fen=cash,
            entry_net_cash_fen=-amount - buy_fee,
            entry_factor=bar["factor"],
            entry_archive_day=target,
            exit_archive_day=exit_day,
            buy_fee_fen=buy_fee,
            entry_observed_at=bar["observed_at"],
            exit_price=None,
            fee_fen=None,
            sell_fee_fen=None,
            net_pnl_fen=None,
            industry=item["industry"],
            board=item["board"],
        )
        trades.append(trade)
        sell = observe(exit_day, code)
        if (
            not _positive_open(sell)
            or sell["is_st"] is None
            or sell["previous_close"] is None
            or sell["previous_close"] <= 0
        ):
            failed = True
            exclude("缺少可验证的退出开盘证据")
            continue
        can_sell, why = qa._can_fill_at_open(series, panel.date_idx[exit_day], exit_day, "sell")
        if not can_sell or sell["factor"] is None or sell["factor"] <= 0 or sell["factor"] != bar["factor"]:
            failed = True
            exclude(why if not can_sell else "持有区间复权因子缺失或变化，权益待核验")
            continue
        # 先验证整个实际持有区间，再标记单笔已实现盈亏。晚一天入场无需首日个股行情。
        invalid = next((d for d in window[buy_index:] if not _consistent_open(observe(d, code), bar)), None)
        if invalid is not None:
            failed = True
            exclude(f"{invalid} 持有期开盘证据不足或复权因子变化，权益待核验")
            continue
        proceeds = round(sell["open"] * qty * 100)
        sell_fee = round(w.ledger_fee(code, "sell", proceeds / 100, exit_day) * 100)
        fee = buy_fee + sell_fee
        trade.update(
            exit_price=sell["open"],
            exit_fee_version=w.FEE_VERSION if exit_day >= w.FEE_V2_START else "legacy-v1",
            exit_amount_fen=proceeds,
            exit_observed_at=sell["observed_at"],
            exit_net_cash_fen=proceeds - sell_fee,
            exit_factor=sell["factor"],
            fee_fen=fee,
            sell_fee_fen=sell_fee,
            net_pnl_fen=proceeds - amount - fee,
        )
    if failed:
        result["status"] = "insufficient"
        return result
    peak = capital
    drawdown = 0
    for d in window[buy_index:]:
        equity = cash + sum(round(marks[d, t["code"]]["open"] * t["quantity"] * 100) for t in trades)
        if d == exit_day:
            equity -= sum(t["sell_fee_fen"] for t in trades)
        peak = max(peak, equity)
        drawdown = max(drawdown, 100 * (peak - equity) / peak)
    result.update(
        status="skipped" if timing == "skip" else "verified",
        idle_fen=cash,
        net_pnl_fen=sum(t["net_pnl_fen"] for t in trades),
        max_drawdown_pct=round(drawdown, 4),
        known_at=latest,
    )
    return result


def _consistent_open(mark, entry):
    return (_positive_open(mark) and entry is not None and mark["factor"] is not None
            and math.isfinite(mark["factor"]) and mark["factor"] > 0 and mark["factor"] == entry["factor"])


def _positive_open(bar):
    return (
        bar is not None
        and bar["tradable"] is True
        and bar["open"] is not None
        and math.isfinite(bar["open"])
        and bar["open"] > 0
    )


def _aggregate(row, common):
    periods = row["periods"]
    usable = [p for p in periods if p["signal_date"] in common]
    candidates = [c for p in periods for c in p["candidates"][:TOP]]
    execution_slots = sum(min(TOP, len(p["candidates"])) for p in usable)
    fills = sum(len(p["trades"]) for p in usable)
    count = len(usable)
    base = row["budget"] * 100
    row.update(
        candidate_count=len(candidates),
        affordable_count=sum(c["affordable"] for c in candidates),
        executed_count=fills,
        filled_pct=round(fills * 100 / execution_slots, 2) if execution_slots else None,
        coverage_pct=round(row["observed_periods"] * 100 / len(periods), 2) if periods else None,
        valid_periods=count,
        idle_pct=None,
        industry_max_pct=None,
        unknown_industry_pct=None,
        board_max_pct=None,
        net_return_pct=None,
        max_drawdown_pct=None,
        excess_pct=None,
        benchmark_pct=None,
    )
    if not count:
        return
    net = sum(p["net_pnl_fen"] for p in usable) * 100 / (count * base)
    row.update(
        net_return_pct=round(net, 6), idle_pct=round(sum(p["idle_fen"] for p in usable) * 100 / (count * base), 2)
    )
    if all(p["max_drawdown_pct"] is not None for p in usable):
        row["max_drawdown_pct"] = max(p["max_drawdown_pct"] for p in usable)
    if all(p["benchmark_pct"] is not None for p in usable):
        bench = sum(p["benchmark_pct"] for p in usable) / count
        row.update(benchmark_pct=round(bench, 6), excess_pct=round(net - bench, 6))
    for key in ("board", "industry"):
        known = []
        unknown = invested = 0
        for p in usable:
            exposure = defaultdict(int)
            for trade in p["trades"]:
                value = trade["amount_fen"]
                invested += value
                if trade[key] is not None:
                    exposure[trade[key]] += value
                else:
                    unknown += value
            known.extend(exposure.values())
        if known:
            row[key + "_max_pct"] = round(max(known) * 100 / base, 2)
        if key == "industry" and invested:
            row["unknown_industry_pct"] = round(unknown * 100 / invested, 2)


def _walk_forward(rows, common):
    # 每个决策日只看前一天已经可见且各组完成的标签；当天及以后均为测试窗口。
    # 这里是预先固定的执行规则，不用收益调参，重叠窗口也不并作一条实盘净值。
    labels = {}
    folds = []
    for periods in zip(*(r["periods"] for r in rows), strict=True):
        day = periods[0]["signal_date"]
        cutoff = (date.fromisoformat(day) - timedelta(days=1)).isoformat() + " 23:59:59"
        eligible = [d for d, available in labels.items() if available <= cutoff]
        matured = day in common
        if matured:
            labels[day] = max(p["known_at"] for p in periods)
        folds.append(
            dict(
                signal_date=day,
                train_cutoff=cutoff,
                eligible_train_labels=eligible,
                train_count=len(eligible),
                last_label_at=max((labels[d] for d in eligible), default=None),
                test_matured=matured,
                test_label_at=labels.get(day),
                rule=VERSION,
            )
        )
    return folds


def evaluate(samples, marks, *, as_of, mode, horizon):
    """固定同一输入作逐单重放。净收益按固定预算分期均值，不把重叠持仓串成账户净值。"""
    panel = _panel(marks)
    groups = []
    for source in ("live_frozen", "backfill"):
        cohort = [s for s in samples if s["provenance"] == source]
        dates = [s["signal_date"] for s in cohort]
        rows = []
        issues = []
        if not dates:
            issues.append("没有截止时点可见的完整候选快照")
        common = set(dates)
        for budget in BUDGETS:
            for variant in VARIANTS:
                for timing in TIMINGS:
                    periods = [_period(s, budget, variant, timing, as_of, marks, panel) for s in cohort]
                    valid = {p["signal_date"] for p in periods if p["net_pnl_fen"] is not None}
                    common.intersection_update(valid)
                    rows.append(
                        dict(
                            budget=budget,
                            variant=variant,
                            timing=timing,
                            observed_periods=len(valid),
                            periods=periods,
                        )
                    )
        for row in rows:
            _aggregate(row, common)
        if any(c["industry"] is None for s in cohort for c in s["candidates"]):
            issues.append("行业未核验的证券单列；市场板块不能代替行业")
        if len(common) < len(dates):
            issues.append("未到期、停牌无法退出或开盘证据不足的窗口不纳入共同样本")
        if any(p["benchmark_pct"] is None for r in rows for p in r["periods"] if p["signal_date"] in common):
            issues.append("缺少共同窗口的 510300 基准，超额待核验")
        folds = _walk_forward(rows, common) if source == "live_frozen" else []
        groups.append(
            dict(
                provenance=source,
                sample_count=len(dates),
                dates=dates,
                common_dates=sorted(common),
                issues=issues,
                rows=rows,
                folds=folds,
            )
        )
    return dict(
        version=VERSION,
        mode=mode,
        as_of=as_of,
        horizon=horizon,
        groups=groups,
        params=dict(
            top_n=TOP,
            cap_pct=25,
            benchmark=BENCHMARK,
            budgets=list(BUDGETS),
            slippage_bps=0,
            walk_forward="前瞻组按信号日前一日已成熟的共同样本滚动对照，固定参数，不看测试期调参；回填组不作样本外证据",
            price_basis="原始开盘；跨因子变化不推算权益",
            fees="按模拟费率逐笔计费，金额单位分",
            horizon="统一在信号后第 N+1 个交易日开盘退出，不复原盘中时点",
            eligibility="原始前列仅开盘核算；留现按信号日先剔除；递补只认信号日名单，不根据次日开盘换股",
            coverage="各时间方案可核期数 / 冻结期数；成交率按共同样本原席位数计算，非收盘可负担率",
            return_basis="共同日期逐期等额净收益均值；回撤为各期逐日开盘最大回撤的最大值",
            exposure_basis="行业及板块取单期最高初始预算占比，未知行业为占成交额比例",
        ),
    )


def report(db, *, as_of: str, mode: str, horizon: int):
    if mode not in ("swing", "trend") or type(horizon) is not int or not 1 <= horizon <= 120:
        raise ValueError("请选择短线或中线，观察期为 1 至 120 个交易日")
    if len(as_of) == 10:
        cutoff = date.fromisoformat(as_of).isoformat() + " 23:59:59"
    else:
        cutoff = datetime.strptime(as_of.replace("T", " "), "%Y-%m-%d %H:%M:%S").isoformat(sep=" ")
    with db_backend.read_snapshot(db):
        samples, marks = _load(db, cutoff, mode, horizon)
    return evaluate(samples, marks, as_of=cutoff, mode=mode, horizon=horizon)
