"""同花顺个人观察。只有当晚已知的公开收盘名单能进入对照，不写任何账户。"""
from datetime import datetime
import json
import math
import re
from statistics import median

import db_backend
import hithink_observation as obs
import provider_hithink as th

RULE = "hs300-swing3-cashflow-v1"
CAPITAL = 100000
DAYS = 5


def _number(v):
    return type(v) in (int, float) and abs(v) <= 1e30 and math.isfinite(v)


def _inspect(row, cutoff):
    industry = row.get("industry") or {}
    valuation = row.get("valuations") or {}
    check = row.get("verification") or {}
    year = row.get("years") or []
    day = cutoff[:10]
    result = dict(code=row["code"][7:].lower() + "." + row["code"][:6],
                  name=valuation.get("name"), industry=industry.get("name"),
                  status="unknown", reasons=[], pe=valuation.get("pe_ttm"),
                  close_fen=check.get("daily_fen"))
    def unknown(reason):
        result["reasons"].append(reason)
        return result

    if not industry.get("name") or not industry.get("code"):
        return unknown("行业待确认")
    if re.search("银行|证券|保险|多元金融", industry["name"]):
        return unknown("金融企业需另看资本与资产质量")
    if (check.get("state") != "within" or check.get("snapshot_state") != "same"
            or not _number(check.get("daily_fen")) or not _number(check.get("reference_fen"))
            or abs(check["daily_fen"] - check["reference_fen"]) > 1
            or check["daily_fen"] != check.get("snapshot_fen")):
        return unknown("两路收盘价或快照待核对")
    if not obs._valid_stamp(valuation.get("timestamp"), day+" 15:00:00", cutoff) or not _number(result["pe"]):
        return unknown("缺同日收盘后市盈率")
    if len(year) != 3:
        return unknown("三年报表或披露日期待核")
    for y in year:
        if (not y.get("complete") or not all(_number(y.get(k)) for k in th.CORE_FIELDS)
                or not isinstance(y.get("dates"), list) or len(y["dates"]) != 3
                or not isinstance(y.get("period"), str) or not re.fullmatch(r"[0-9]{4}-12-31", y["period"])
                or not all(isinstance(d, str) and y["period"] <= d <= day for d in y["dates"])):
            return unknown("三年报表或披露日期待核")
    latest, prior = year[:2]
    # 4 月底之后必须能看到上一年度，避免把缺了一年的年报当作最新年报。
    if not th.current_years(year, datetime.fromisoformat(day)):
        return unknown("缺近三年连续年报")
    result.update(period=latest["period"], disclosed=max(latest["dates"]), mixed=latest["mixed_dates"],
                  cash=latest["act_cash_flow_net"], profit=latest["net_profit"])
    reasons = result["reasons"]
    if result["profit"] <= 0:
        reasons.append("年报净利润非正")
    if result["cash"] <= 0:
        reasons.append("经营现金流非正")
    if result["pe"] <= 0:
        reasons.append("滚动市盈率非正，不能按低估解读")
    receivable, base = latest.get("accounts_receivable"), prior.get("accounts_receivable")
    if (_number(receivable) and receivable >= 0 and _number(base) and base > 0
            and prior["operating_income"] > 0 and latest["operating_income"] > 0):
        result["receivable_share"] = [base*100 / prior["operating_income"],
                                      receivable*100 / latest["operating_income"]]
        gap = (receivable / base - latest["operating_income"] / prior["operating_income"]) * 100
        if not math.isfinite(gap) or not all(map(math.isfinite, result["receivable_share"])):
            result.pop("receivable_share")
            return unknown("应收或营收基数过小")
        result["gap"] = round(gap, 3)
        if gap > 10 + 1e-9:
            reasons.append("应收增速超过营收增速 10 个百分点以上")
    if _number(receivable) and receivable == 0 and _number(base) and base == 0:
        result["both_zero"] = True
    if reasons:
        result["status"] = "watch"
    elif "gap" not in result and not result.get("both_zero"):
        return unknown("应收或营收缺可比基数")
    else:
        result["status"] = "pass"
    return result


def quality(report):
    result = [_inspect(row, report["observed_at"]) for row in report["rows"]]
    # 只用固定公开样本作同行参照，避免手动关注名单改变估值基准。
    for item, row in zip(result, report["rows"]):
        if item["status"] == "unknown" or item["pe"] <= 0:
            continue
        peers = [other["pe"] for other, source in zip(result, report["rows"])
                 if source["code"] in obs.CODES and source["code"] != row["code"]
                 and source.get("industry") == row.get("industry") and other["status"] != "unknown"
                 and other["pe"] > 0]
        item["peers"] = len(peers)
        if len(peers) >= 2:
            item["peer_pe"] = median(peers)
            if item["pe"] > 1.5 * item["peer_pe"]:
                item["status"] = "watch"
                item["reasons"].append("市盈率超过样本同行中位数的 1.5 倍")
    return result


def freeze(cache, db, info, stamp):
    """只允许当天收盘后首个完整信号。资料不足的原席位原样保留。"""
    import guanshi
    import selection_lab
    import workbench_v2 as w
    day = stamp[:10]
    report = info["report"]
    if (stamp[11:] < "20:30:00" or datetime.fromisoformat(day).weekday() >= 5 or not report
            or not day+" 15:05:00" <= report["observed_at"] <= stamp
            or not info["state"] or info["state"]["day"] != day or info["state"]["status"] not in ("ready", "partial")):
        return False
    archive = db.execute("""SELECT created FROM archives WHERE day=? AND verified=1 AND
                          mode='forward' AND origin='provider'""", (day,)).fetchone()
    if not archive or not day+" 15:00:00" <= archive[0].replace("T", " ")[:19] <= stamp:
        return False
    if not all(db_backend.has_table(db,name,current_schema_only=True)
               for name in ("v2_candidate_runs","v2_candidate_snapshots")):
        return False
    ranked = selection_lab._closing_rows(db, day, stamp, "swing")
    if not ranked:
        return False
    checks = {q["code"]:q for q in quality(report)}
    flagged = selection_lab._risk_codes(db, "local", day, stamp)
    candidates, omitted = [], []
    for r in ranked:
        code, lot, price = r["code"], r["lot"], r["price"]
        if lot != selection_lab._lot(code) or not obs._fen(price) or not isinstance(r["risks"], list):
            return False
        if not r["eligible"] or r["risks"] or code in flagged:
            omitted.append(dict(code=code, reason="当晚有风险标记" if r["eligible"] else "原榜不符合观察条件"))
            continue
        q = checks.get(code)
        if not q or q.get("close_fen") != obs._fen(price):
            q = dict(status="unknown", industry=None, reasons=["缺同价资料，保留原席位"])
        gross = round(price*100)*lot
        minimum = gross + round(w.calc_trade_fee(code,"buy",gross/100)*100)
        candidates.append(dict(code=code, name=r["name"], rank=r["rank"], snapshot_id=day+"/"+code,
                               price=price, min_lot=lot, min_cost_fen=minimum,
                               industry=q["industry"], board=guanshi._board_label(code),
                               decision=q["status"], reasons=q["reasons"]))
    record = dict(signal_date=day, available_at=stamp, provenance="live_frozen", candidates=candidates,
                  omitted=omitted, version=info["version"], observed_at=report["observed_at"], source_rule=ranked[0]["version"])
    schema = ""
    if db_backend.is_postgres_conn(cache):
        schema = db_backend.validate_schema_name(cache.current_schema,user_only=True) + "."
    with cache:
        cache.execute(f"""CREATE TABLE IF NOT EXISTS {schema}daily_pairs(
                day TEXT, rule TEXT, recorded TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY(day, rule))""")
        cache.execute(f"""INSERT INTO {schema}daily_pairs VALUES(?,?,?,?) ON CONFLICT(day,rule) DO NOTHING""",
                      (day, RULE, stamp, json.dumps(record, ensure_ascii=False, allow_nan=False)))
    return True


def pairs(cache, db, cutoff):
    import workday_experiment as wd
    summary = dict(rule=RULE, capital=CAPITAL, days=DAYS, rows=[], counted=0, changed=0,
                   comparable=0, delta_fen=None)
    if not db_backend.has_table(cache,"daily_pairs",current_schema_only=True):
        return summary
    signals = [json.loads(r[0]) for r in cache.execute("""SELECT record FROM daily_pairs WHERE rule=?
               AND recorded<=? ORDER BY day DESC LIMIT 60""", (RULE, cutoff))]
    if not signals:
        return summary
    calendar = dict(db.execute("SELECT day,is_open FROM trading_calendar WHERE day>=? AND updated_at<=?",
                               (signals[-1]["signal_date"], cutoff)))
    days, codes = set(), {wd.BENCHMARK}
    for signal in signals:
        signal["window"] = wd._sessions(signal["signal_date"], DAYS+1, calendar)
        days.update(signal["window"])
        codes.update(c["code"] for c in signal["candidates"])
    marks = {key:v for key, v in wd._archive(db, days, codes, cutoff).items()
             if v["provenance"] == "forward" and v["observed_at"][:10] == key[0]}
    panel = wd._panel(marks) if marks else None
    total = 0
    for s in signals:
        original = s["candidates"]
        retained = [c for c in original if c["decision"] != "watch"]
        changed = len(retained) != len(original)
        summary["changed"] += int(changed)
        row = dict(day=s["signal_date"], observed_at=s["observed_at"], recorded=s["available_at"],
                   candidates=original, changed=changed, delta_fen=None, status="pending",
                   entry=s["window"][0] if s["window"] else None, exit=s["window"][-1] if s["window"] else None)
        row["omitted"] = s["omitted"]
        summary["rows"].append(row)
        if not original:
            row["status"] = "no_signal"
            continue
        if not s["window"]:
            row["status"] = "calendar_unknown"
            continue
        if cutoff < row["exit"]+" 15:00:00":
            continue
        results = [wd._period(dict(s, candidates=group), CAPITAL, "cash", "next_open", cutoff, marks, panel, slots=4)
                   for group in (original, retained)]
        if any(res["status"] != "verified" or res["benchmark_pct"] is None for res in results):
            row["status"] = "insufficient"
            continue
        row.update(status="verified", baseline=results[0]["net_pnl_fen"], filtered=results[1]["net_pnl_fen"],
                   benchmark_pct=results[0]["benchmark_pct"],
                   trades=[r["trades"] for r in results], excluded=[r["excluded"] for r in results])
        row["delta_fen"] = row["filtered"] - row["baseline"]
        summary["counted"] += 1
        if changed:
            total += row["delta_fen"]
            summary["comparable"] += 1
    if summary["comparable"]:
        summary["delta_fen"] = total / summary["comparable"]
    return summary
