"""盘后资料。采集与账户分离，页面只读已存结果。"""
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
import http.client
import json
import logging
import math
import os
import re
import sqlite3

import db_backend
import hithink_observation as obs
import hithink_store as store
from hithink_store import reserve as _reserve
import market_feed
import provider_hithink as th


def now():
    return datetime.now(th.SHANGHAI)


def canonical(code):
    return code[7:].lower() + "." + code[:6]


def _saved_rows(raw, observed):
    rows = json.loads(raw)
    for row in rows:
        # 早期观测只保存了三路价格，没有快照状态。只根据当时保存的字段核对。
        v = row["verification"]
        if "snapshot_state" not in v:
            quote = row.get("quotes", {})
            v["snapshot_state"] = "missing"
            if (v.get("snapshot_fen") and v.get("daily_fen") and (quote.get("volume") or 0) > 0
                    and v["snapshot_fen"] == obs._fen(quote.get("last_price"))
                    and obs._valid_stamp(quote.get("timestamp"), observed[:10]+" 15:00:00", observed)):
                v["snapshot_state"] = "same" if v["snapshot_fen"] == v["daily_fen"] else "conflict"
    return rows


def _late_batch(rows):
    # 快照已显示有量成交，日线为空常见于批次晚到。无量与停牌不据此反复重拉。
    for row in rows:
        quote = row.get("quotes",{})
        if (quote.get("volume") or 0) <= 0:
            continue
        if (row["verification"]["daily_fen"] is None or "quotes" in row["errors"]
                or "valuations" in row["errors"] or quote["timestamp"][11:] < "15:00:00"
                or row.get("valuations",{}).get("timestamp","")[11:] < "15:00:00"):
            return True
    return False


def _publish_sample(target, meter, result):
    db = meter.db
    if db_backend.is_postgres_conn(db):
        return store.save_public(db,result,meter.attempt), None
    active = db.execute("SELECT attempts FROM daily_usage WHERE day=?", (meter.day,)).fetchone()
    if not active or active[0] != meter.attempt:
        raise ValueError("当日任务已由其他进程接管")
    summary, report_path = obs.save_in_transaction(target,db,result,retry=meter.refresh)
    return summary["days"][-1]["version"], report_path


def _sample(target, meter, reference, clock, reuse):
    db, day = meter.db, meter.day
    row = db.execute(f"""SELECT day,version,samples,observed_at,calendar FROM {store.prefix(db)}observations
                         ORDER BY day DESC, version DESC LIMIT 1""").fetchone()
    if row and (row[0] > day or row[3] > clock().strftime("%F %T")):
        raise ValueError("观测记录晚于当前时间")
    if row and row[0] == day:
        rows = _saved_rows(row[2],row[3])
        # 当晚补查行情也只重取失效项。采集器不复用此处的价格、估值或独立对价。
        reuse.update({r["code"]:dict(r,day=day) for r in rows})
        extra = db.execute(f"""SELECT extra FROM {store.prefix(db)}daily_research
                               WHERE day=? AND version=? AND updated<=?""",
                           (day,row[1],clock().strftime("%F %T"))).fetchone()
        if extra:
            reuse.update({r["code"]:dict(r,day=day) for r in json.loads(extra[0])})
        if not meter.refresh:
            meter.transient = meter.refresh = _late_batch(rows)
            return row[1], rows, json.loads(row[4]), None
    result = obs.observe(meter,reference,clock=clock,reuse=reuse)
    if result["calendar"][-1] != day:
        raise ValueError("观测跨日")
    meter.transient |= _late_batch(result["rows"])
    if row and row[0] == day:
        # 重试必须在行业等增补数据也就绪时一起发布。中途失败继续使用上一整版。
        return None, result["rows"], result["calendar"], result
    created_report = None
    try:
        with db_backend.transaction(db):
            version, created_report = _publish_sample(target,meter,result)
    except BaseException:
        if created_report is not None:
            try:
                os.unlink(created_report)
            except OSError:
                pass
        raise
    meter.refresh = meter.transient
    return version, result["rows"], result["calendar"], None


def _public_pool(db, previous, stamp):
    """只使用指定交易日已验证的公开成分。排除另存的跟踪行情和个人名单。"""
    import guanshi
    row = db.execute("""SELECT compact FROM public.archives WHERE day=? AND verified=1
        AND origin='provider' AND mode='forward' AND substr(replace(created,'T',' '),1,19)
        BETWEEN ? AND ?""", (previous,previous+" 15:00:00",stamp)).fetchone()
    if not row:
        return []
    snap = guanshi.decoded(row[0])
    if (snap.get("date") != previous or snap.get("source") != "BaoStock" or snap.get("universe") != "沪深300"
            or len(snap.get("stocks",[])) != 300):
        logging.getLogger("guanshi.hithink").warning("公开股票池日期或范围不符 %s",previous)
        return []
    # 原归档只允许完整的 300 只成分。按各观察期涨幅中的最大值安排取数，不参与推荐。
    def priority(stock):
        scores = [x for x in stock["momentum_pct"].values() if isinstance(x,(float,int)) and math.isfinite(x)]
        return (not stock["tradable"] or stock["is_st"], -max(scores, default=-math.inf), stock["code"])
    codes = th.codes_for(",".join(s["code"] for s in sorted(snap["stocks"],key=priority)),limit=300)
    if len(codes) != 300:
        logging.getLogger("guanshi.hithink").warning("公开股票池代码重复 %s",previous)
        return []
    return codes


def _fits(group, previous, reuse, today, remaining):
    industry, years = th._prepare_reuse(group,reuse,today)
    missing = len(group)-len(industry)
    calls = 2 + math.ceil(len(group)/10) + int(missing > 0) + 3*math.ceil((len(group)-len(years))/10)
    known = {r["industry"]["code"] for r in previous if r.get("industry")}
    known.update(value[0]["code"] for value in industry.values())
    # 尚未核对行业的每只股票最多新增一个指数。
    return calls + math.ceil((len(known)+missing)/30) <= remaining


def _sectors(request, rows, day, clock):
    # 只取报告已识别的行业指数，一次批量请求，不把个股均值当作行业。
    names = {r["industry"]["code"]: r["industry"]["name"] for r in rows
             if r.get("industry") and re.fullmatch(r"[0-9]{6}\.TI", r["industry"]["code"])}
    if not names:
        return []
    ordered = sorted(names)
    return [item for start in range(0,len(ordered),30)
            for item in _sector_batch(request,{c:names[c] for c in ordered[start:start+30]},day,clock)]


def _sector_batch(request, names, day, clock):
    raw = request("a-share-index/prices/snapshot", {"thscodes": ",".join(names)})
    stamp = th._timestamp(raw.get("timestamp"))
    if not day + " 15:00:00" <= stamp <= clock().strftime("%F %T"):
        raise th.TemporarySourceError("行业指数批次不是当日收盘后")
    found = {}
    for item in th._items(raw):
        code = item.get("thscode")
        if not isinstance(code, str) or code not in names or code in found:
            raise th.SourceError("行业指数重复或与请求不符")
        pct = th._number(item.get("price_change_ratio_pct"))
        price = th._number(item.get("last_price"))
        found[code] = dict(code=code, name=names[code], at=stamp,
                           pct=pct if price and price > 0 and pct is not None and pct > -100 else None)
    return [found.get(c, dict(code=c, name=n, at=None, pct=None)) for c, n in names.items()]


def _notices(request, follow, day, clock):
    items = []
    for code in follow:
        try:
            data = request("news/notice/list", dict(thscode=code, ctime="0", limit=2))
            entries = th._parse_group("notices", data, data, day)
        except (th.StopCollection, th.MissingPermission):
            raise
        except th.SourceError:
            items.extend(dict(code=c, entries=None, checked_at=None) for c in follow[len(items):])
            break
        items.append(dict(code=code, entries=entries, checked_at=clock().strftime("%F %T")))
    return items


def update(directory, request, follow=(), *, clock=now, reference=None, retry=False,
           automatic=False, limit=store.DEFAULT_LIMIT, coverage=30):
    started = clock()
    obs._check_window(started)
    shared = db_backend.is_postgres_target(directory)
    if coverage not in (30,60,100,300,"hs300") or (coverage != 30 and not shared):
        raise ValueError("扩展公开池仅供 PostgreSQL 服务使用")
    if shared and follow:
        raise ValueError("公共采集不接收私人关注名单")
    if follow and list(follow) != th.codes_for(",".join(follow)):
        raise ValueError("关注列表限十只不重复的 A 股")
    day, stamp = started.strftime("%F"), started.strftime("%F %T")
    attempt = _reserve(directory,stamp,retry,automatic=automatic,limit=limit,hs300=coverage=="hs300")
    if not attempt:
        return False
    with closing(store.connect(directory,write=True)) as db:
        meter = store.Meter(db,day,attempt,request,clock)
        try:
            if reference is None:
                reference = market_feed.MarketFeed(enable_datacenter_funda=False).batch_quotes

            def verify(codes):
                try:
                    return reference(codes)
                except market_feed.MarketDataError:
                    meter.transient = True
                    raise

            if coverage == "hs300":
                from hithink_index import collect
                return collect(meter,started,verify)
            reuse = store.previous_rows(db,day)
            version, rows, calendar, pending = _sample(directory,meter,verify,clock,reuse)
            refresh_next = meter.transient
            other = [code for code in follow if code not in obs.CODES]
            if coverage > 30:
                pool = _public_pool(db,calendar[-2],stamp)
                other = [code for code in pool if code not in obs.CODES][:coverage-30]
            extra = []
            while len(extra) < len(other):
                group = other[len(extra):len(extra)+30]
                if shared:
                    remaining = meter.limit-sum(meter.counts.values())
                    while group and not _fits(group,rows+extra,reuse,started.date(),remaining):
                        group = group[:-10]
                    if not group:
                        break
                extra.extend(obs.verified_rows(group,meter,verify,clock=clock,started=started,reuse=reuse)["rows"])
            meter.transient |= _late_batch(extra)
            sectors = _sectors(meter,rows+extra,day,clock)
            notices = _notices(meter,follow,day,clock)
            finished = clock()
            if finished.date() != started.date() or finished < started:
                raise ValueError("更新跨日或时钟异常")
            short = len(rows)+len(extra) < coverage
            partial = (short or meter.transient or not sectors or any(v["pct"] is None for v in sectors) or
                       any(v["entries"] is None for v in notices) or
                       any(set(r["errors"]) - {"notices"} or r["verification"]["state"] != "within"
                           or r["verification"]["snapshot_state"] != "same" for r in rows + extra))
            note = "部分资料待核，保留可用项" if partial else "更新完成"
            if short:
                note = "请求预算不足，已缩小扩展范围" if other else "缺上一交易日已核对名单，仅查固定样本"
            created_report = None
            prev_refresh = meter.refresh
            try:
                with db_backend.transaction(db):
                    if pending:
                        version, created_report = _publish_sample(directory,meter,pending)
                        meter.refresh = refresh_next
                    meter.finish(finished.strftime("%F %T"),"partial" if partial else "ready",
                                 note,version,extra,notices,sectors)
            except BaseException:
                meter.refresh = prev_refresh
                if created_report is not None:
                    try:
                        os.unlink(created_report)
                    except OSError:
                        pass
                raise
            return True
        except Exception as exc:
            note = str(exc) if isinstance(exc, th.SourceError) else "更新失败，请检查数据和网络"
            meter.transient |= isinstance(exc,(th.TemporarySourceError,http.client.HTTPException))
            try:
                meter.finish(clock().strftime("%F %T"),"failed",note)
            except Exception as finish_exc:
                logging.getLogger("guanshi.hithink").warning("更新失败后回写任务状态失败 %s %s",day,type(finish_exc).__name__)
            raise


def _changes(db, day, records):
    """公告只取首屏，对照前一次成功查询。空列表、未查和失败各有含义。"""
    prior = {}
    wanted = {r["code"] for r in records}
    if wanted:
        for (raw,) in db.execute(f"""SELECT notices FROM {store.prefix(db)}daily_research WHERE day<?
                            AND status IN ('ready','partial') ORDER BY day DESC""", (day,)):
            for row in json.loads(raw):
                if row["code"] in wanted and row["entries"] is not None:
                    prior[row["code"]] = row
                    wanted.remove(row["code"])
            if not wanted:
                break
    changes = []
    for record in records:
        code = record["code"]
        previous = prior.get(code)
        items = record["entries"]
        state = "failed" if items is None else "ok" if previous else "baseline"
        seen = {(n["date"], n["title"]) for n in previous["entries"]} if previous else set()
        additions = []
        if state == "ok":
            for n in items:
                key = n["date"], n["title"]
                if key not in seen:
                    additions.append(n)
                    seen.add(key)
        changes.append(dict(code=canonical(code), checked_at=record["checked_at"], status=state,
                            additions=additions, previous_at=previous["checked_at"] if previous else None))
    return changes


def _reports(db, *, include_index=True):
    p = store.prefix(db)
    base = f"SELECT day,updated,status,note,version,extra,notices,sectors,NULL AS members FROM {p}daily_research"
    if include_index and p and store.exists(db,"index_reports"):
        base += """ UNION ALL SELECT day,updated,status,note,version,extra,'[]',sectors,members
                   FROM public.hithink_index_reports"""
    return base


def _rotation(db, day, sectors, reports, cutoff):
    history = {}
    sessions = set()
    for date, raw, calendar in db.execute(f"""SELECT d.day,d.sectors,o.calendar FROM (
            SELECT day,sectors,version,row_number() OVER(PARTITION BY day ORDER BY version DESC) AS n
            FROM ({reports}) AS r WHERE day<=? AND updated<=? AND status IN ('ready','partial')) d
            JOIN {store.prefix(db)}observations o ON o.day=d.day AND d.version=o.version
            WHERE d.n=1 ORDER BY d.day DESC LIMIT 20""", (day,cutoff)):
        sessions.update(json.loads(calendar))
        history[date] = {s["code"]:s["pct"] for s in json.loads(raw)}
    def compounded(code, n):
        days = sorted(sessions)[-n:]
        series = [history.get(d, {}).get(code) for d in days]
        if len(series) != n or None in series:
            return None
        change = (math.prod(1+p/100 for p in series)-1)*100
        return round(change, 3) if math.isfinite(change) else None
    return [dict(s, five=compounded(s["code"], 5), twenty=compounded(s["code"], 20)) for s in sectors]


def payload(db, cutoff, *, include_index=True):
    """只接受同一交易日、同一版本的资料，不能把昨天的板块或公告拼到今天。"""
    p = store.prefix(db)
    has_index_reports = bool(p and store.exists(db, "index_reports"))
    if not include_index and has_index_reports:
        # 沪深 300 截面仅限管理员；非管理员只读常规观测版本，不混入管理员截面。
        current = db.execute(f"""SELECT o.day,o.version,o.observed_at,o.samples FROM {p}observations o
                               WHERE o.observed_at<=? AND NOT EXISTS (
                                   SELECT 1 FROM public.hithink_index_reports ir
                                   WHERE ir.day=o.day AND ir.version=o.version
                               ) ORDER BY o.day DESC,o.version DESC LIMIT 1""", (cutoff,)).fetchone()
    else:
        current = db.execute(f"""SELECT day,version,observed_at,samples FROM {p}observations
                               WHERE observed_at<=? ORDER BY day DESC,version DESC LIMIT 1""",(cutoff,)).fetchone()
    info = dict(report=None, notices=None, sectors=[], state=None)
    if current:
        day, version, observed, raw = current
        rows = _saved_rows(raw, observed)
        info["report"] = dict(observed_at=observed, rows=rows)
        info["version"] = version
    if not store.exists(db, "daily_research"):
        return info
    reports = _reports(db, include_index=include_index)
    task = db.execute(f"SELECT * FROM ({reports}) AS r WHERE updated<=? ORDER BY day DESC,version DESC LIMIT 1",
                      (cutoff,)).fetchone()
    latest = None
    if store.exists(db, "daily_updates"):
        latest = db.execute(f"""SELECT day,updated,status,note FROM {p}daily_updates WHERE updated<=?
                             ORDER BY day DESC LIMIT 1""",(cutoff,)).fetchone()
        if (not include_index and latest and has_index_reports and db.execute(
                "SELECT 1 FROM public.hithink_index_reports WHERE day=? AND updated<=?",
                (latest[0], cutoff)).fetchone()):
            latest = None
    # 重试会更新任务行。回看当日较早版本时，前一天的任务状态不能遮住当时已发布的资料。
    state = task if task and (not latest or latest[0] < task[0]) else latest
    if not state:
        return info
    info["state"] = dict(day=state[0], at=state[1], status=state[2], note=state[3])
    if not current or not task or task[2] not in ("ready","partial"):
        return info
    if task[0] != state[0] and not (task[8] and state[2] in ("running","waiting","failed")):
        return info
    if (day, version) != (task[0], task[4]):
        if state[2] in ("ready","partial"):
            info["state"].update(status="older", note="增补资料与当前报告版本不一致，已隔离")
        return info
    if state[2] in ("running","waiting","failed"):
        info["state"]["note"] += "，仍显示上一次可用资料 " + task[1]
    rows.extend(json.loads(task[5]))
    info["report"]["observed_at"] = task[1]
    info["report"]["sample_at"] = observed
    notices = json.loads(task[6])
    info["notices"] = _changes(db, day, notices)
    by_code = {r["code"]:r for r in rows}
    for record in notices:
        row = by_code[record["code"]]
        if record["entries"] is not None:
            row["notices"] = record["entries"]
            row["errors"].pop("notices", None)
        else:
            row["errors"]["notices"] = "本次未查到有效响应，请稍后核对"
    info["sectors"] = _rotation(db, day, json.loads(task[7]), reports, cutoff)
    if task[8] is not None:
        from hithink_index import coverage
        info["coverage"] = coverage(rows, json.loads(task[8]), day)
    return info


def _portfolio(db, report, stamp):
    """同一个只读快照。核对账面记价，不调用会初始化账户、刷新行情或撮合的请求。"""
    if not all(db_backend.has_table(db,name,current_schema_only=True) for name in
               ("v2_account","v2_watchlist","v2_orders","v2_positions")):
        return None, None
    import selection_lab
    observed = report["observed_at"][:10]
    checks = {canonical(r["code"]):r["verification"] for r in report["rows"]}
    with db_backend.read_snapshot(db):
        import workbench_v2
        recent = selection_lab._recent_closes(db, stamp)
        # 只有确认为交易日的盘中才接受当日账面估算，不能把它当作已核对的收盘价。
        intraday = (recent and recent[0] == observed < stamp[:10] and "09:25:00" <= stamp[11:] < "15:00:00"
                    and workbench_v2._is_exchange_trading_day(db,stamp[:10]) == (True,True))
        watchlist = [dict(r) for r in db.execute("SELECT code,name FROM v2_watchlist ORDER BY sort_order")]
        cash = db.execute("SELECT cash FROM v2_account WHERE id=1").fetchone()
        if not cash:
            return None, watchlist
        reserved = db.execute("""SELECT COALESCE(SUM(frozen_cash),0) FROM v2_orders
                                 WHERE side='buy' AND status='pending'""").fetchone()[0]
        holdings = db.execute("SELECT code,name,quantity,last_price,last_price_date FROM v2_positions").fetchall()
        intraday_book = bool(intraday and any(r["last_price_date"] == stamp[:10] for r in holdings))
        positions = []
        for r in holdings:
            price = r["last_price"]
            checked = checks.get(r["code"])
            priced = price is not None and price > 0
            same_day = bool(priced and recent and recent[0] == observed == r["last_price_date"])
            # 仅有账面定标日时可作估算，不冒充已核对的收盘行情。基金和未覆盖行业另列。
            status = "stale" if priced else "unpriced"
            if intraday_book:
                if priced and r["last_price_date"] == stamp[:10]:
                    status = "book"
            elif same_day and checked is None:
                status = "book"
            elif (same_day and checked["state"] == "within" and checked["snapshot_state"] == "same"
                  and obs._fen(price) and abs(checked["daily_fen"] - obs._fen(price)) <= 1):
                status = "matched"
            positions.append(dict(code=r["code"], name=r["name"], quantity=r["quantity"],
                                  market_value=round(price*r["quantity"], 2) if priced else None,
                                  valuation_status=status))
    value = sum(p["market_value"] for p in positions if p["market_value"] is not None)
    total = None if any(p["market_value"] is None for p in positions) else round(cash[0]+round(reserved, 2)+value, 2)
    return dict(positions=positions, summary=dict(available_cash=cash[0], total_assets=total,
                intraday_book=intraday_book, valuation_day=stamp[:10] if intraday_book else observed,
                valuation_degraded=any(p["valuation_status"] in ("stale","unpriced") for p in positions))), watchlist


def _is_index_only_note(note) -> bool:
    text = str(note or "")
    return "沪深300" in text or "中证名单" in text


class _Research:
    shared = False
    coverage = 30

    def patrol(self, db, clock=now, *, include_index=True):
        """提醒中心仅读任务元数据，不解码组合、候选或历史行情。"""
        import workbench_v2
        stamp = clock().strftime("%F %T")
        day = stamp[:10]
        state = dict(status="waiting", note="等待首次更新", at=None, automatic=bool(self.request))
        reuse_pg = self.shared and db_backend.is_postgres_conn(db)
        if reuse_pg or self.shared or self.path.is_file():
            cache_cm = nullcontext(db) if reuse_pg else closing(store.connect(self.directory))
            with cache_cm as cache:
                if store.exists(cache,"daily_updates"):
                    p = store.prefix(cache)
                    has_index = bool(p and store.exists(cache, "index_reports"))
                    if not include_index and has_index:
                        # 非管理员跳过管理员专属沪深 300 截面任务记录，防止泄露 hs300 核对进度摘要。
                        last = cache.execute(f"""SELECT u.day,u.updated,u.status,u.note FROM {p}daily_updates u
                                             WHERE u.updated<=? AND NOT EXISTS (
                                                 SELECT 1 FROM public.hithink_index_reports ir
                                                 WHERE ir.day=u.day AND ir.updated<=?
                                             ) ORDER BY u.day DESC LIMIT 1""", (stamp, stamp)).fetchone()
                    else:
                        last = cache.execute(f"""SELECT day,updated,status,note FROM {p}daily_updates
                                             WHERE updated<=? ORDER BY day DESC LIMIT 1""", (stamp,)).fetchone()
                    skipped_today_index = False
                    if not include_index and last and _is_index_only_note(last[3]):
                        skipped_today_index = last[0] == day
                        last = None
                    if not include_index and store.exists(cache, "daily_research"):
                        fallback = cache.execute(
                            f"""SELECT day,updated,status,note FROM {p}daily_research
                                WHERE updated<=? ORDER BY day DESC LIMIT 1""",
                            (stamp,),
                        ).fetchone()
                        if fallback and (last is None or fallback[0] > last[0]):
                            last = fallback
                    if last:
                        state.update(status=last[2],note=last[3],at=last[1])
                        hide_today_usage = skipped_today_index or bool(
                            not include_index and has_index and cache.execute(
                                "SELECT 1 FROM public.hithink_index_reports WHERE day=? AND updated<=?",
                                (day, stamp),
                            ).fetchone()
                        )
                        if not hide_today_usage and store.exists(cache,"daily_usage"):
                            usage = cache.execute(f"""SELECT calls,ceiling,retry_at,changed FROM {p}daily_usage
                                                   WHERE day=? AND changed<=?""",(day,stamp)).fetchone()
                            if usage:
                                state.update(calls=usage[0],limit=usage[1],retry_at=usage[2] if self.request else None)
                                if last[2]=="running" and (datetime.fromisoformat(stamp) -
                                        datetime.fromisoformat(usage[3])).total_seconds() >= 1800:
                                    state.update(status="stalled",note="更新超过半小时无进展，请检查任务")
        if (self.request and stamp[11:] >= "17:30:00" and (state["at"] or "")[:10] != day
                and workbench_v2._is_exchange_trading_day(db,day) == (True,True)):
            state.update(status="missed",note="今天尚无采集记录，请检查自动更新")
        return state

    def _brief(self, cache, db, stamp, *, include_index=True):
        import hithink_study
        info = payload(cache,stamp,include_index=include_index)
        info.update(automatic=bool(self.request), shared=self.shared,
                    health=store.health(cache,info,stamp,self.limit))
        if info["report"]:
            info["quality"] = hithink_study.quality(info["report"])
            info["forward"] = hithink_study.pairs(cache,db,stamp)
            info["account"], info["watchlist"] = _portfolio(db,info["report"],stamp)
        return info

    def scheduled(self, path, stop, clock=now):
        # 后台计时独立于收盘归档。重启先核对持久化状态，不重复消费已完成的日预算。
        attempted = paired = retry_at = next_capture = None
        log = logging.getLogger("guanshi.hithink")
        while not stop.is_set():
            at = clock()
            stamp = at.strftime("%F %T")
            day, hm = stamp[:10], stamp[11:16]
            if at.weekday() < 5 and hm >= "17:15" and (attempted != day or retry_at and stamp >= retry_at):
                attempted, retry_at = day, None
                try:
                    update(self.directory,self.request,self.follow,clock=clock,automatic=True,
                           limit=self.limit,coverage=self.coverage)
                except Exception as exc:
                    log.warning("同花顺资料未完成 %s %s，请核对更新状态",day,type(exc).__name__)
                try:
                    retry_at = store.next_attempt(self.directory,stamp)
                except Exception as exc:
                    log.warning("无法确认盘后更新状态 %s %s",day,type(exc).__name__)
                    attempted = None
            if (at.weekday() < 5 and hm >= "20:30" and paired != day and (self.shared or self.path.is_file())
                    and (not next_capture or at >= next_capture)):
                if self.shared:
                    next_capture = at + timedelta(minutes=10)
                try:
                    if self.capture(path,stamp):
                        paired = day
                except Exception as exc:
                    log.warning("当晚二筛对照尚未记录 %s %s",day,type(exc).__name__)
            stop.wait(60)


class LocalResearch(_Research):
    """仅绑定单机回环服务。自动任务、只读展示和手动更新有各自的入口。"""

    def __init__(self, directory, request=None, follow=(), *, limit=store.DEFAULT_LIMIT):
        self.limit = limit
        self.directory = directory.expanduser().absolute()
        self.path = self.directory / obs.FILENAME
        self.request = request
        self.follow = follow
        if self.path.exists() or self.path.is_symlink():
            obs._checked(self.path).close()

    def check_server(self, path, host, public_origin, schedule_enabled):
        if (host not in ("127.0.0.1", "localhost") or public_origin or db_backend.is_postgres_target(path)
                or str(path) == ":memory:" or self.path.resolve() == path.resolve()):
            raise ValueError("个人资料仅限本机回环地址与独立 SQLite，不能对外发布")
        if self.request and not schedule_enabled:
            raise ValueError("已关闭计划任务，不能同时开启同花顺自动更新")

    def can_read(self, user):
        return user is None or user["role"] == "admin"

    def brief(self, db, clock=now, *, include_index=True):
        if not self.path.exists():
            return dict(report=None, automatic=bool(self.request), state=None)
        with closing(obs._checked(self.path)) as cache, db_backend.read_snapshot(cache):
            return self._brief(cache,db,clock().strftime("%F %T"),include_index=include_index)

    def capture(self, path, stamp):
        import hithink_study
        with closing(obs._checked(self.path, "rw")) as cache:
            if db_backend.has_table(cache, "daily_pairs") and cache.execute(
                    "SELECT 1 FROM daily_pairs WHERE day=? AND rule=?", (stamp[:10], hithink_study.RULE)).fetchone():
                return True
            info = payload(cache, stamp)
            if not info["state"] or info["state"]["day"] != stamp[:10] or info["state"]["status"] not in ("ready", "partial"):
                return False
            with closing(sqlite3.connect(path.absolute().as_uri()+"?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                return hithink_study.freeze(cache, db, info, stamp)


class SharedResearch(_Research):
    """仅公共市场快照共享。身份由已认证的观市会话决定，账户关联和前瞻对照留在个人空间。"""
    shared = True
    follow = ()

    def __init__(self, path, *, readers=(), request=None, limit=store.DEFAULT_LIMIT, coverage=30):
        if coverage == "hs300" and (limit > 60 or readers):
            raise ValueError("沪深300仅限管理员，每日最多 60 次")
        self.directory, self.request = path, request
        self.readers, self.limit, self.coverage = frozenset(readers), limit, coverage

    def check_server(self, path, host, public_origin, schedule_enabled):
        if path != self.directory or not db_backend.is_postgres_target(path):
            raise ValueError("公共盘后资料须使用当前服务的 PostgreSQL 数据库")
        if host not in ("127.0.0.1","localhost") and not public_origin:
            raise ValueError("公开访问需配置 --public-origin 并开启登录")
        if self.request and not schedule_enabled:
            raise ValueError("已关闭计划任务，不能同时开启自动更新")

    def prepare(self):
        with closing(store.connect(self.directory)) as db:
            store.initialize(db)

    def can_read(self, user):
        if not user or user.get("schema_name") != f"user_{user['id']}":
            return False
        if user["role"] == "admin":
            return True
        return self.coverage != "hs300" and user["id"] in self.readers

    def brief(self, db, clock=now, *, include_index=None):
        if not db_backend.is_postgres_conn(db):
            raise ValueError("缺少个人空间")
        db_backend.validate_schema_name(db.current_schema,user_only=True)
        with db_backend.read_snapshot(db):
            if include_index is None:
                role_row = db.execute("SELECT role FROM public.auth_users WHERE schema_name=?",
                                      (db.current_schema,)).fetchone()
                include_index = bool(role_row and role_row[0] == "admin")
            return self._brief(db,db,clock().strftime("%F %T"),include_index=bool(include_index))

    def capture(self, path, stamp):
        import hithink_study
        with closing(store.connect(path)) as market, db_backend.read_snapshot(market):
            admin_info = payload(market,stamp,include_index=True)
            state = admin_info["state"]
            if not state or state["day"] != stamp[:10] or state["status"] not in ("ready","partial"):
                return False
            users = [dict(r) for r in market.execute("SELECT id,role,schema_name FROM public.auth_users")]
            readable = [u for u in users if self.can_read(u)]
            reader_info = (payload(market,stamp,include_index=False)
                           if any(u["role"] != "admin" for u in readable) else None)
        complete = True
        for user in readable:
            info = admin_info if user["role"] == "admin" else reader_info
            u_state = info["state"] if info else None
            if not u_state or u_state["day"] != stamp[:10] or u_state["status"] not in ("ready","partial"):
                continue
            try:
                with closing(db_backend.connect(path,user_schema=user["schema_name"])) as db, db:
                    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    if db_backend.has_table(db,"daily_pairs",current_schema_only=True) and db.execute(
                            "SELECT 1 FROM daily_pairs WHERE day=? AND rule=?",
                            (stamp[:10],hithink_study.RULE)).fetchone():
                        continue
                    if not hithink_study.freeze(db,db,info,stamp):
                        complete = False
            except (ValueError,KeyError,TypeError,db_backend.TenantWorkspaceError,*store.DB_ERRORS) as exc:
                logging.getLogger("guanshi.hithink").warning("个人对照未完成 %s %s",stamp[:10],type(exc).__name__)
                complete = False
        return complete


def _env_number(key):
    raw = os.environ.get(key)
    if raw is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,3}",raw):
        raise ValueError(f"{key} 应为正整数")
    return int(raw)


def configure(args, path):
    # 部署脚本以固定参数启动容器。单独配置 Key 不开启采集，也不开放任何读权限。
    mode = os.environ.get("GUANSHI_HITHINK_MODE","off")
    if mode not in ("off","shared-read","shared-auto"):
        raise ValueError("GUANSHI_HITHINK_MODE 仅可设为 off、shared-read 或 shared-auto")
    if mode != "off":
        args.hithink_shared = True
        args.hithink_auto |= mode == "shared-auto"
        if args.hithink_readers is None:
            args.hithink_readers = os.environ.get("GUANSHI_HITHINK_READERS") or None
        if args.hithink_auto:
            if args.hithink_limit is None:
                args.hithink_limit = _env_number("GUANSHI_HITHINK_LIMIT")
            if args.hithink_coverage is None:
                args.hithink_coverage = _env_number("GUANSHI_HITHINK_COVERAGE")
            universe = os.environ.get("GUANSHI_HITHINK_UNIVERSE")
            if universe:
                if universe != "hs300" or args.hithink_coverage not in (None,300,"hs300"):
                    raise ValueError("沪深300成分模式需使用 hs300，不能指定其他样本大小")
                args.hithink_coverage = universe
    if args.hithink_coverage not in (None,30,60,100,300,"hs300"):
        raise ValueError("公共范围可设为 30、60、100、300 或 hs300")
    if args.hithink_auto and args.no_schedule:
        raise ValueError("已关闭计划任务，不能同时开启同花顺自动更新")
    if not args.hithink_auto and (args.hithink_follow or args.hithink_limit is not None or args.hithink_coverage):
        raise ValueError("关注、请求上限和覆盖范围仅用于自动更新")
    limit = args.hithink_limit if args.hithink_limit is not None else store.DEFAULT_LIMIT
    if not 1 <= limit <= 1000:
        raise ValueError("每日请求上限应在 1 至 1000 之间")
    if args.hithink_shared:
        if args.hithink_dir or args.hithink_follow:
            raise ValueError("公共采集不能使用个人资料目录或私人关注名单")
        raw = args.hithink_readers
        if raw is not None and not re.fullmatch(r"[1-9][0-9]{0,18}(,[1-9][0-9]{0,18})*",raw):
            raise ValueError("请明确指定允许读取公共资料的用户编号，以英文逗号分隔")
        readers = [int(n) for n in raw.split(",")] if raw else []
        if args.hithink_coverage == "hs300" and (limit > 60 or readers):
            raise ValueError("沪深300仅限管理员，每日最多 60 次")
        config = SharedResearch(path,readers=readers,limit=limit,coverage=args.hithink_coverage or 30)
    else:
        if args.hithink_readers is not None or args.hithink_coverage:
            raise ValueError("授权用户和扩展公开池须先开启 --hithink-shared")
        if not args.hithink_dir:
            if args.hithink_auto or args.hithink_follow:
                raise ValueError("请用 --hithink-dir 指定独立的本机资料目录")
            return None
        follow = th.codes_for(args.hithink_follow) if args.hithink_follow else []
        config = LocalResearch(args.hithink_dir,follow=follow,limit=limit)
    config.check_server(path,args.host,args.public_origin,not args.no_schedule)
    if args.hithink_auto:
        config.request = th.local_client()
    return config


def run(directory, follow, retry, *, limit=store.DEFAULT_LIMIT, coverage=30):
    if not 1 <= limit <= 1000:
        raise ValueError("每日请求上限应在 1 至 1000 之间")
    if db_backend.is_postgres_target(directory):
        if follow:
            raise ValueError("公共采集不能使用私人关注名单")
        with closing(store.connect(directory)) as db:
            if not store.exists(db,"daily_usage"):
                raise ValueError("请先在 PostgreSQL 服务启用 --hithink-shared")
    else:
        if coverage != 30:
            raise ValueError("扩展公开池仅供 PostgreSQL 服务使用")
        directory = directory.expanduser()
    targets = th.codes_for(follow) if follow else []
    obs._check_window(now())
    updated = update(directory,th.local_client(),targets,retry=retry,limit=limit,coverage=coverage,clock=now)
    with closing(store.connect(directory)) as db:
        stamp = now().strftime("%F %T")
        info = payload(db,stamp)
        usage = store.health(db,info,stamp,limit)
    if not updated:
        print("当日已有任务，未重复请求")
    state = info["state"]
    if not state:
        raise ValueError("未能确认本机任务时间")
    print(state["at"], state["note"], "今日盘后任务请求", usage["calls"], "/", usage["limit"])
    print("覆盖股票", len((info["report"] or {}).get("rows", [])), "行业指数", len(info["sectors"]),
          "关注公告", len(info["notices"]) if info["notices"] is not None else "未核对")
    return 0 if state["status"] == "ready" and state["day"] == now().strftime("%F") else 2
