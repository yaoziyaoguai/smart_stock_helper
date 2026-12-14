"""独立选股研究。只读取当时的周名单和行情，复用模拟引擎，永不创建策略舱或订单。"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, timedelta
import json
import math
import threading
from copy import deepcopy
from statistics import median

import db_backend
import market_feed
import quant_auto as qa
import workbench_v2 as workbench
import workday_experiment as wd


VERSION = "selection-1"
_COMPARISONS = {}
_RESEARCH_LOCK = threading.Lock()
CONTROL = "multifactor_core"
RULES = {
    "base": ("原多因子", "价值、估算盈利、低波换手与动量反转，沿用原排名。"),
    "quiet": ("低换手", "在合格池中优先选择过去 20 日平均换手率低的股票。"),
    "blend": ("低换手复合", "低换手、60 日低波和剔除最近 5 日的中期趋势分别标准化后等权。"),
    "refill": ("新仓递补", "保留原排序与退出规则，仅在收盘选新仓时跳过预算不足一手的股票。"),
}


def _factors(series, t):
    turn = qa._series_avg_turnover(series, t, 20)
    vol = qa._series_vol(series, t, 60)
    trend = qa._series_return(series, t - 5, 55)
    if any(x is None or not math.isfinite(x) for x in (turn, vol, trend)):
        return None
    return turn, vol, trend


def _lot(code):
    return 200 if code.startswith(("sh.688", "sh.689")) else 100


def _recent_closes(db, stamp):
    """只比较相邻两次已收盘的交易日。日历不明时不跨过缺口。"""
    today = date.fromisoformat(stamp[:10])
    state = workbench._load_db_calendar_state(db, (today - timedelta(days=30)).isoformat())
    days = []
    for offset in range(0 if stamp[11:] >= "15:00:00" else 1, 31):
        day = today - timedelta(days=offset)
        opened, known = workbench._classify_calendar_day(day, *state)
        if not known:
            break
        if opened:
            days.append(day.isoformat())
            if len(days) == 2:
                break
    return days


def _closing_rows(db, day, stamp, mode):
    # 首次失败、同晚补采成功时，recorded_at 仍是失败时间。
    run = db.execute("""SELECT status,item_count,updated_at FROM v2_candidate_runs
        WHERE snapshot_date=? AND mode=? AND pool='hs300' AND provenance='live_frozen'""",
        (day, mode)).fetchone()
    if not run or not day+" 15:00:00" <= run["updated_at"] <= min(stamp, day+" 23:59:59"):
        return None
    rows = db.execute("""SELECT code,name,rank_num,rule_version,rating,signal_close,min_lot,
        entry_reason,invalidation_rule,risk_flags_json FROM v2_candidate_snapshots
        WHERE snapshot_date=? AND mode=? AND pool='hs300' AND provenance='live_frozen'
        AND created_at BETWEEN ? AND ? ORDER BY rank_num""",
        (day, mode, day+" 15:00:00", run["updated_at"])).fetchall()
    if run["status"] == "empty_valid" and run["item_count"] == 0 and not rows:
        return []
    if (run["status"] != "succeeded" or not rows or len(rows) != run["item_count"]
            or any(r["rank_num"] != i for i, r in enumerate(rows, 1))
            or len({r["rule_version"] for r in rows}) != 1):
        return None
    return [dict(code=r["code"], name=r["name"], rank=r["rank_num"], version=r["rule_version"],
                 price=r["signal_close"], lot=r["min_lot"], reason=r["entry_reason"],
                 invalidation=r["invalidation_rule"], risks=json.loads(r["risk_flags_json"]),
                 eligible=r["rating"] in ("strong_bull", "pullback_watch"))
            for r in rows[:3]]


def _quiet_rows(db, day, stamp):
    import guanshi
    row = db.execute("""SELECT o.ranking,a.compact FROM selection_observations o
        JOIN archives a ON a.day=o.day WHERE o.day=? AND o.version=?
        AND o.recorded_at BETWEEN ? AND ? AND a.mode='forward' AND a.verified=1
        AND a.origin='provider' AND substr(replace(a.created,'T',' '),1,19)
        BETWEEN ? AND o.recorded_at""", (day, VERSION, day+" 20:30:00",
        min(stamp, day+" 23:59:59"), day+" 15:00:00")).fetchone()
    if not row:
        return None
    snapshot = guanshi.decoded(row["compact"])
    if snapshot.get("date") != day or snapshot.get("source") != "BaoStock":
        return None
    names = {item["code"]: item["name"] for item in snapshot["stocks"]}
    return [dict(code=c, name=names.get(c, c), rank=i, version=VERSION, price=px, lot=_lot(c),
                 reason="在合格股中，近 20 日平均换手率较低。",
                 invalidation="交易清淡也可能意味着流动性弱，需核对公告和行业集中度。", risks=[], eligible=True)
            for i, (c, px) in enumerate(json.loads(row["ranking"])["quiet"][:3], 1)]


def _risk_codes(db, owner, day, stamp):
    """风险只作当晚复盘的排除条件，不把其他账户的备注或事件带入公共排名。"""
    until = min(stamp, day + " 23:59:59")
    codes = set()
    if owner == "local" and db_backend.has_table(db, "v2_candidate_snapshots", current_schema_only=True):
        rows = db.execute("""SELECT code,risk_flags_json FROM v2_candidate_snapshots
            WHERE snapshot_date=? AND provenance='live_frozen' AND created_at BETWEEN ? AND ?
            AND risk_flags_json <> '[]'""", (day, day + " 15:00:00", until))
        for row in rows:
            flags = json.loads(row["risk_flags_json"])
            if not isinstance(flags, list):
                raise ValueError("收盘风险标记格式异常，需核对")
            if flags:
                codes.add(row["code"])
    if db_backend.has_table(db, "v2_action_events", current_schema_only=True):
        # 盘中预警虽已过提醒窗口，仍需纳入同一天的收盘复盘。
        rows = db.execute("""SELECT DISTINCT code FROM v2_action_events WHERE owner=?
            AND kind IN ('risk','holding_risk') AND quality='verified' AND code IS NOT NULL
            AND observed_at BETWEEN ? AND ? AND (source_at IS NULL OR source_at<=?)""",
            (owner, day+" 00:00:00", until, until))
        codes.update(r[0] for r in rows)
    return codes


def tonight(db, stamp, *, owner):
    """只读收盘记录，预算在浏览器计算。缺档与有记录但无新增分开。"""
    with db_backend.read_snapshot(db):
        days = _recent_closes(db, stamp)
        result = dict(day=days[0] if days else None, previous=days[1] if len(days) > 1 else None,
                      sources=[])
        if not days:
            return result
        local = owner == "local"
        flagged = _risk_codes(db, owner, days[0], stamp)
        radar = local and db_backend.has_table(db, "v2_candidate_runs", current_schema_only=True)
        lab = db_backend.has_table(db, "selection_observations")
        sources = []
        if local:
            sources.extend([("swing", "短线波段"), ("trend", "中线趋势")])
        sources.append(("quiet", "低换手研究"))

        def read(day, mode):
            if mode == "quiet":
                return _quiet_rows(db, day, stamp) if lab else None
            return _closing_rows(db, day, stamp, mode) if radar else None

        for mode, label in sources:
            current = read(days[0], mode)
            prior = read(days[1], mode) if current and len(days) == 2 else None
            for item in current or ():
                if (not math.isfinite(item["price"]) or item["price"] <= 0
                        or item["lot"] != _lot(item["code"]) or not isinstance(item["risks"], list)):
                    raise ValueError("收盘候选价格、起购数量或风险数据待核对")
                if item["code"] in flagged and not item["risks"]:
                    item["risks"] = ["当日有已记录的风险"]
                gross = round(item["price"] * item["lot"], 2)
                fee = workbench.calc_trade_fee(item["code"], "buy", gross)
                before = next((r["rank"] for r in prior or () if r["code"] == item["code"] and r["eligible"]), None)
                comparable = prior is not None and all(r["version"] == item["version"] for r in prior)
                item.update(minimum_fen=round(gross*100) + round(fee*100), fee_fen=round(fee*100),
                            previous_rank=before if comparable else None,
                            change="first" if not comparable else "new" if before is None else
                            "up" if item["rank"] < before else "held")
            result["sources"].append(dict(key=mode, label=label, ready=current is not None,
                                          rows=[r for r in current or () if r["eligible"]]))
        return result


class Study:
    """只在当前请求内持有排序计算缓存。分支使用同一行情版本和同一组组合参数。"""

    def __init__(self, panel, variant, rankings, exclude=frozenset()):
        self.exclude = exclude
        self.panel = panel
        self.variant = variant
        self.rankings = rankings

    def rank(self, panel, t, strategy_id, params, *, prev_regime):
        # 研究固定使用原多因子默认参数（无市场择时），只改截面次序。
        family = "base" if self.variant == "refill" else self.variant
        key = family, t
        if key in self.rankings:
            regime, note, ranked = self.rankings[key]
            if self.exclude:
                ranked = [v for v in ranked if v["code"] not in self.exclude]
            return regime, note, ranked
        if ("base", t) not in self.rankings:
            self.rankings["base", t] = qa._score_universe_at(
                panel, t, strategy_id, params, prev_regime=prev_regime)
        regime, note, ranked = self.rankings["base", t]
        if family != "base":
            factors = {}
            for row in ranked:
                f = _factors(panel.series[row["code"]], t)
                if f:
                    turn, vol, trend = f
                    factors[row["code"]] = (-math.log(max(turn, .05)), -vol, trend)
            n = 1 if family == "quiet" else 3
            normalized = [qa._zscore_map({c: v[i] for c, v in factors.items()}) for i in range(n)]
            ranked = [
                dict(item, score=sum(z[item["code"]] for z in normalized) / n,
                     reason=RULES[family][1]) for item in ranked if item["code"] in factors
            ]
            ranked.sort(key=lambda item: -item["score"])
        self.rankings[key] = regime, note, ranked
        if self.exclude:
            ranked = [v for v in ranked if v["code"] not in self.exclude]
        return regime, note, ranked

    def entries(self, rows, t, equity, max_pos, cap):
        if self.variant != "refill":
            return rows
        limit = equity * min(1 / max_pos, cap)
        return [row for row in rows if self.affordable(row, t, limit)]

    def affordable(self, row, t, limit):
        px = self.panel.series[row["code"]].close[t]
        return px is not None and math.isfinite(px) and qa._round_buy_qty(row["code"], limit, px) > 0

    def diagnostics(self, trades, positions, curve, cash, equity):
        pnl = defaultdict(float)
        fees = 0
        for trade in trades:
            fees += round(trade["fee"] * 100)
            if trade["side"] == "sell":
                pnl[trade["code"]] += trade["pnl"]
        for code, position in positions.items():
            pnl[code] += position["adj_units"] * position["last_mark"] - position["cost_basis"]
        if abs(sum(pnl.values()) + cash - equity) >= .05:
            raise ValueError("分股盈亏与组合权益未对齐，已停止展示该次研究")
        names = self.panel.series
        leaders = sorted(pnl, key=pnl.get, reverse=True)[:3]
        return dict(
            fees_fen=fees, invested_pct=round(sum(p["position_ratio_pct"] for p in curve) / len(curve), 2),
            stock_count=len(pnl),
            leaders=[dict(code=c, name=names[c].name, pnl_fen=round(pnl[c] * 100)) for c in leaders],
            top3_pp=round(sum(pnl[c] for c in leaders) * 100 / cash, 2),
            # 名称仅作事后敏感度检查，不参与历史排名或持仓约束。
            bank_proxy_pp=round(sum(v for c, v in pnl.items() if "银行" in names[c].name) * 100 / cash, 2),
        )


def _eligible_window(panel, end):
    if panel is None or panel.universe_mode != "pit_weekly" or panel.member_counts is None:
        return None, "缺少历史周名单。请先准备完整研究库，本页不会用今天的成分回推。"
    bench = panel.series.get(qa.BENCHMARK_CODE)
    if bench is None:
        return None, "缺少 510300 基准，暂停比较。"
    first = next((i for i in range(end) if panel.member_counts[i]), end)
    first = max(62, first)
    if end - first < 40:
        return None, "至少需要 62 日指标预热和 40 个有历史周名单的交易日。"
    for t in range(first, end):
        if panel.member_counts[t] != 300:
            return None, f"{panel.dates[t]} 的周名单不满或超过 300 只，暂停比较。"
        price = bench.adj_close[t]
        if price is None or not math.isfinite(price) or price <= 0:
            return None, f"{panel.dates[t]} 的基准缺收盘价，暂停比较。"
    return first, None


def _coverage(panel, first, end):
    observed = [0] * end
    available = [0] * end
    for s in panel.series.values():
        if s.is_etf:
            continue
        for t in range(first, end):
            if not s.in_universe[t]:
                continue
            if all(v is not None and math.isfinite(v) and v > 0 for v in (s.close[t], s.adj_close[t])):
                observed[t] += 1
                if all(v is not None and math.isfinite(v) for v in (s.pe[t], s.pb[t], s.turnover[t])):
                    available[t] += 1
    return observed[first:], available[first:]


def _classification(db, day):
    if not db_backend.has_table(db, "industry_classifications"):
        return {}
    rows = db.execute("""SELECT code, industry, standard FROM industry_classifications
        WHERE effective_date<=? AND observed_at<=?
        ORDER BY code, effective_date DESC, observed_at DESC, standard""", (day, day + " 23:59:59"))
    result = {}
    for row in rows:
        if row["industry"] in ("", "未知", "—", None):
            continue
        result.setdefault(row["code"], f"{row['industry']} · {row['standard']}")
    return result


def _candidates(study, t, cash):
    params = qa.normalize_strategy_params(CONTROL, None)
    ranked = study.rank(study.panel, t, CONTROL, params, prev_regime="risk_on")[2]
    n = params["max_positions"]
    limit = cash * min(1 / n, params["single_cap_pct"] / 100)
    selected = study.entries(ranked, t, cash, n, params["single_cap_pct"] / 100)[:n]
    chosen = {item["code"] for item in selected}
    rows = []
    affordable = skipped = 0
    for rank, item in enumerate(ranked, 1):
        code = item["code"]
        if rank > n and code not in chosen:
            if study.variant != "refill" or affordable == n:
                break
            skipped += 1
            continue
        series = study.panel.series[code]
        price = series.close[t]
        ready = study.affordable(item, t, limit)
        if ready and code in chosen:
            affordable += 1
        elif not ready:
            skipped += 1
        factors = _factors(series, t)
        lot = _lot(code)
        gross = round(price * lot, 2) if price and price > 0 else None
        rows.append(dict(code=code, name=series.name, rank=rank, selected=code in chosen and ready,
                         affordable=ready, replacement=rank > n,
                         price=price, lot=lot, gross=gross,
                         fee=workbench.calc_trade_fee(code, "buy", gross) if gross else None,
                         factors=[round(factors[0], 3), round(factors[1]*100, 2), round(factors[2]*100, 2)]
                         if factors else None, reason=item["reason"]))
    return dict(rows=rows, eligible=len(ranked), affordable=affordable, slots=n, skipped=skipped,
                slot_budget=round(limit, 2))


def freeze(db, clock):
    """只由收盘调度产生当晚公共排名。缺当日研究数据或真实归档时等待，不允许事后补选。"""
    now = clock().astimezone(qa.SHANGHAI)
    day = now.date().isoformat()
    if now.weekday() >= 5 or (now.hour, now.minute) < (20, 30):
        return False
    if db.execute("SELECT 1 FROM selection_observations WHERE day=? AND version=?", (day, VERSION)).fetchone():
        return True
    archive = db.execute("""SELECT created FROM archives WHERE day=? AND verified=1
                        AND mode='forward' AND origin='provider'""", (day,)).fetchone()
    if not archive or not (day + " 15:00:00" <= archive[0].replace("T", " ")[:19] <= now.strftime("%F %T")):
        return False
    panel = qa._load_research_panel(db)
    if not panel or not panel.revision or not panel.dates or panel.dates[-1] != day:
        return False
    t = len(panel.dates) - 1
    if _eligible_window(panel, t+1)[1] or _coverage(panel, t, t+1)[1][0] < 270:
        return False
    cache, rankings = {}, {}
    params = qa.normalize_strategy_params(CONTROL)
    for key in ("base", "quiet", "blend"):
        ranked = Study(panel, key, cache).rank(panel, t, CONTROL, params, prev_regime="risk_on")[2]
        if not ranked:
            return False
        rankings[key] = [[r["code"], panel.series[r["code"]].close[t]] for r in ranked]
        if any(not px or px <= 0 or not math.isfinite(px) for _, px in rankings[key]):
            return False
    payload = json.dumps(rankings, allow_nan=False, separators=(",", ":"))
    with db_backend.transaction(db):
        recorded = clock().astimezone(qa.SHANGHAI)
        if recorded.date() != now.date() or recorded < now:
            return False
        db.execute("""INSERT INTO selection_observations(day,version,recorded_at,revision,ranking)
                   VALUES(?,?,?,?,?) ON CONFLICT(day,version) DO NOTHING""",
                   (day, VERSION, recorded.strftime("%F %T"), panel.revision, payload))
    return True


def _forward(db, cash, cutoff, horizon=20):
    """各信号独立开仓、固定到期，共同可验证日配对。与连续调仓回测分开。"""
    report = dict(frozen=0, paired=0, latest=None, waiting=0, incomplete=0, results=[], horizon=horizon,
                  disjoint=0, delay_pairs=0, benchmark=None, missing_dates=[])
    if not db_backend.has_table(db, "selection_observations"):
        return report
    rows = list(db.execute("""SELECT day,recorded_at,ranking FROM selection_observations
        WHERE day<=? AND recorded_at<=? AND version=? ORDER BY day DESC LIMIT 300""",
                           (cutoff[:10], cutoff, VERSION)))
    if not rows:
        return report
    report.update(frozen=len(rows), latest=rows[0]["day"])
    calendar = dict(db.execute("SELECT day,is_open FROM trading_calendar WHERE day>=? AND updated_at<=?",
                               (rows[-1]["day"], cutoff)))
    # 日历只用于找缺档。仅从本版首次封存起算，不在首日以前制造漏报。
    expected = [d for d, is_open in calendar.items() if is_open and d+" 23:59:59" <= cutoff]
    taken = {r["day"] for r in rows}
    report["missing_dates"] = [d for d in sorted(expected)[-60:] if d not in taken]
    days, codes, batches = set(), {wd.BENCHMARK}, []
    slots = qa.normalize_strategy_params(CONTROL)["max_positions"]
    for row in rows:
        day, stamp = row["day"], row["recorded_at"]
        window = wd._sessions(day, horizon+1, calendar)
        if not window or window[-1] > cutoff[:10]:
            report["waiting"] += 1
            continue
        rankings = json.loads(row["ranking"])
        batch = {}
        for key in RULES:
            items = []
            for rank, (code, px) in enumerate(rankings["base" if key == "refill" else key], 1):
                lot = _lot(code)
                cost = round(px * lot * 100)
                if key == "refill" and cost > cash * 100 // slots:
                    continue
                codes.add(code)
                items.append(dict(code=code, rank=rank, price=px, min_lot=lot, min_cost_fen=cost,
                                  snapshot_id=f"{day}/{key}/{rank}", industry=None, board=market_feed.board_name(code)))
                if len(items) == slots:
                    break
            batch[key] = dict(signal_date=day, available_at=stamp, provenance="live_frozen",
                              window=window, candidates=items)
        batches.append(batch)
        days.update(window)
    if not batches:
        return report
    marks = wd._archive(db, days, codes, cutoff)
    panel = wd._panel(marks)
    totals, late_diffs = Counter(), Counter()
    benchmark_sum = 0
    deltas = defaultdict(list)
    prior_end = ""
    for batch in reversed(batches):
        def assess(timing):
            return {k: wd._period(sample, cash, "cash", timing, cutoff, marks, panel, slots=slots)
                    for k, sample in batch.items()}

        paired = assess("next_open")
        window = batch["base"]["window"]
        # 先按日期取互不重叠的窗口，再看能否结算，不能遇到缺失就往后挑。
        independent = window[0] > prior_end
        if independent:
            prior_end = window[-1]
        if any(p["status"] != "verified" or p["benchmark_pct"] is None for p in paired.values()):
            report["incomplete"] += 1
            continue
        report["disjoint"] += int(independent)
        report["paired"] += 1
        benchmark_sum += paired["base"]["benchmark_pct"]
        for key, period in paired.items():
            totals[key] += period["net_pnl_fen"]
            deltas[key].append(period["net_pnl_fen"] - paired["base"]["net_pnl_fen"])
        late = assess("late_open")
        if all(p["status"] == "verified" for p in late.values()):
            report["delay_pairs"] += 1
            for key, period in late.items():
                late_diffs[key] += period["net_pnl_fen"] - paired[key]["net_pnl_fen"]
    if report["paired"]:
        report["benchmark"] = round(benchmark_sum/report["paired"], 4)
        report["results"] = [dict(key=k, label=v[0], mean_pct=round(totals[k]/cash/report["paired"], 4),
                                  median_delta=round(median(deltas[k])/cash, 4),
                                  delay_delta=round(late_diffs[k]/cash/report["delay_pairs"], 4)
                                  if report["delay_pairs"] else None)
                             for k, v in RULES.items()]
    return report


def compare(db, body, feed):
    if not isinstance(body, dict) or set(body) - {"cash", "as_of"}:
        raise ValueError("仅接受研究本金与截止日")
    cash = body.get("cash", 100000)
    if type(cash) is not int or not 10000 <= cash <= 100000000:
        raise ValueError("研究本金须为 1 万至 1 亿元的整数")
    now = feed._now().astimezone(qa.SHANGHAI)
    latest = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    until = body.get("as_of", latest.isoformat())
    if not isinstance(until, str) or not qa._valid_stamp(until) or until > latest.isoformat():
        raise ValueError("请选择已收盘的历史截止日期")
    forward = _forward(db, cash, min(now.strftime("%F %T"), until + " 23:59:59"))
    panel = qa._load_research_panel(db)
    end = bisect_right(panel.dates, until) if panel else 0
    first, reason = _eligible_window(panel, end)
    if reason:
        return dict(ready=False, reason=reason, forward=forward)
    # 只缓存公共行情产出的研究结果。用户行业映射在取出副本后单独附加。
    key = (panel.panel_seq, cash, end)
    if not _RESEARCH_LOCK.acquire(timeout=12):
        raise ValueError("研究队列繁忙，请稍后再试")
    try:
        if key not in _COMPARISONS:
            result = _compare_panel(db, panel, first, end, cash, feed)
            if not result["ready"]:
                return dict(result, forward=forward)
            if len(_COMPARISONS) >= 8:
                del _COMPARISONS[next(iter(_COMPARISONS))]
            _COMPARISONS[key] = result
        result = deepcopy(_COMPARISONS[key])
    finally:
        _RESEARCH_LOCK.release()
    result["cutoff"] = until
    result["forward"] = forward
    industries = _classification(db, result["end"])
    for variant in result["results"]:
        candidates = variant["candidates"]
        for item in candidates["rows"]:
            item["industry"] = industries.get(item["code"])
        sectors = Counter(row["industry"] for row in candidates["rows"] if row["selected"] and row["industry"])
        candidates.update(classified=sum(sectors.values()), sectors=dict(sectors))
    return result


def _monthly(curve, cash):
    """以分为单位从上月末复算，首尾不足整月按区间内实际交易日展示。"""
    months = []
    peak = start = cash * 100
    longest = under = 0
    for i, row in enumerate(curve):
        end = row["equity_fen"]
        if end >= peak:
            peak, under = end, 0
        else:
            under += 1
            longest = max(longest, under)
        month = row["date"][:7]
        if i+1 == len(curve) or curve[i+1]["date"][:7] != month:
            months.append(dict(month=month, index=i, pct=round(100*(end/start-1), 2) if start else None))
            start = end
    return dict(months=months, longest=longest, current=under)


def _compare_panel(db, panel, first, end, cash, feed):
    coverage, fields = _coverage(panel, first, end)
    # 显式质量门槛。个别退市断档保留在覆盖统计里，不冒充完整历史。
    if min(fields) < 270:
        bad = next(i for i, n in enumerate(fields) if n < 270)
        return dict(ready=False, reason=f"{panel.dates[first+bad]} 价量及估值覆盖少于 270 只，暂停比较。")
    day = panel.dates[end-1]
    banks = {s.code for s in panel.series.values()
             if not s.is_etf and "银行" in s.name and any(s.in_universe[first:end])}
    rankings = {}
    results = []
    windows = [(i, i + 242) for i in range(first, end-241, 20)]
    for variant, (label, description) in RULES.items():
        study = Study(panel, variant, rankings)

        def simulate(start, stop, slip=5, exclude=None):
            return qa.run_portfolio_backtest(
                db, CONTROL, pool="hs300", initial_cash=cash, slippage_bps=slip,
                restated_fees=True, lookback_days=stop-start, end_date=panel.dates[stop-1], feed=feed,
                _study=Study(panel, variant, rankings, exclude) if exclude else study)

        main = simulate(first, end)
        stress = simulate(first, end, 15)
        rolling = [simulate(a, b) for a, b in windows]
        best = {lead["code"] for lead in main["diagnostics"]["leaders"]}
        diag = main["diagnostics"]
        diag["without_three"] = simulate(first, end, exclude=best)["total_return_pct"] if len(best) == 3 else None
        diag["without_banks"] = simulate(first, end, exclude=banks)["total_return_pct"] if banks else None
        results.append(dict(
            key=variant, label=label, description=description, total=main["total_return_pct"],
            drawdown=main["max_drawdown_pct"], count=main["trade_count"], stress=stress["total_return_pct"],
            excess=main["excess_return_pct"], diagnostics=main["diagnostics"],
            calendar=_monthly(main["equity_curve"], cash),
            candidates=_candidates(study, end-1, cash),
            curve=[v["strategy_return_pct"] for v in main["equity_curve"]],
            rolling=[dict(start=v["period_start"], end=v["period_end"], total=v["total_return_pct"],
                          benchmark=v["benchmark_return_pct"]) for v in rolling]))
        deltas = [round(r["total"] - base["total"], 2)
                  for r, base in zip(results[-1]["rolling"], results[0]["rolling"])]
        results[-1].update(beat_base=sum(d > 0 for d in deltas), median_delta=median(deltas) if deltas else None,
                           beat_etf=sum(v["excess_return_pct"] > 0 for v in rolling))

    return dict(ready=True, version=VERSION, fee_version=workbench.FEE_VERSION, start=panel.dates[first],
                end=day, bank_count=len(banks), days=end-first, cash=cash, benchmark=main["benchmark_return_pct"],
                dates=[p["date"] for p in main["equity_curve"]],
                passive=[p["benchmark_return_pct"] for p in main["equity_curve"]],
                missing=sum(300-v for v in coverage), min_fields=min(fields), windows=len(windows),
                results=results)
