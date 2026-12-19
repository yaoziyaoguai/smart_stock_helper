"""沪深 300 盘后截面。成员覆盖、价格核验和财报完备分别计数。"""
from datetime import date, timedelta
import http.client
import json
import re

import xlrd
import xlrd.compdoc

import db_backend
import hithink_daily as daily
import hithink_dump
import hithink_observation as obs
import hithink_store as store
import live_universe
import market_feed
import provider_hithink as th


def _members(db, day, stamp):
    # 优先使用当天已核验归档。归档前只接受日期完全一致的中证文件，调样日不沿用昨天名单。
    codes = daily._public_pool(db, day, stamp)
    if not codes:
        members, _ = live_universe.load_members(day)
        codes = th.codes_for(",".join(members), limit=300)
    if len(codes) != 300 or len(set(codes)) != 300:
        raise ValueError("沪深300名单不完整")
    return codes


def _priority(db, day, stamp):
    # 仅从公共榜单中选择补报表的先后顺序，不接触个人账户或改变选股排序。
    symbols = []
    if db_backend.has_table(db, "v2_candidate_snapshots", current_schema_only=True):
        symbols.extend(r[0] for r in db.execute("""SELECT code FROM public.v2_candidate_snapshots
            WHERE snapshot_date=? AND provenance='live_frozen' AND pool='hs300'
            AND mode IN ('swing','trend') AND rank_num<=3 AND created_at BETWEEN ? AND ?
            ORDER BY rank_num,mode""", (day, day+" 15:00:00", stamp)))
    if db_backend.has_table(db, "selection_observations", current_schema_only=True):
        row = db.execute("""SELECT ranking FROM public.selection_observations
            WHERE day=? AND recorded_at BETWEEN ? AND ? ORDER BY recorded_at DESC LIMIT 1""",
            (day, day+" 20:30:00", stamp)).fetchone()
        if row:
            symbols.extend(c for c, _ in json.loads(row[0])["quiet"][:3])
    return th.codes_for(",".join(symbols), limit=300) if symbols else []


def _verified(row):
    check = row.get("verification", {})
    return check.get("state") == "within" and check.get("snapshot_state") == "same"


def coverage(rows, members, day):
    by_code = {r["code"]: r for r in rows}
    if (len(members) != 300 or len(set(members)) != 300 or len(rows) != len(by_code)
            or set(by_code) != set(members).union(obs.CODES)):
        raise ValueError("公共报告和成分名单不一致")
    stats = dict(index="hs300", roster_day=day, members=[daily.canonical(c) for c in members],
                 prices=0, valuations=0, industries=0, years=0, complete=0)
    for code in members:
        row = by_code[code]
        flags = dict(prices=_verified(row), valuations=row.get("valuations", {}).get("pe_ttm") is not None,
                     industries=bool(row.get("industry_as_of")), years=bool(row.get("years_as_of")))
        for key, ok in flags.items():
            stats[key] += ok
        stats["complete"] += all(flags.values())
    return stats


def _batches(items, size):
    for offset in range(0, len(items), size):
        yield items[offset:offset+size]


def _fetch(meter, kind, path, codes, *, field="thscodes", **kwargs):
    try:
        data = meter(path, {field: ",".join(codes), **kwargs})
        groups = th.batch_rows(data, set(codes))
    except (th.StopCollection, th.MissingPermission):
        raise
    except th.SourceError as exc:
        for code in codes:
            yield code, None, str(exc)
        return
    for code in codes:
        try:
            if code not in groups:
                raise th.SourceError("批次未返回这只股票")
            item = th._parse_group(kind, data, groups[code], meter.day)
            if kind in ("quotes", "valuations") and not obs._valid_stamp(
                    item["timestamp"], meter.day+" 15:00:00", meter.clock().strftime("%F %T")):
                meter.transient = True
                raise th.SourceError("尚无当日收盘批次")
            yield code, item, None
        except th.SourceError as exc:
            yield code, None, str(exc)


def _cache(db, rows, codes, today):
    # 每个字段单独保留原核对日。旧模式迁移时也可沿用最后一份仍有效的公开资料。
    previous = {r["code"]:r for r in rows}
    industry, years = th._prepare_reuse(codes, previous, today)
    insufficient = set()
    for code, kind, checked, raw in db.execute("""SELECT code,kind,checked,value
            FROM public.hithink_fundamentals WHERE checked BETWEEN ? AND ?""",
            ((today-timedelta(days=30)).isoformat(), today.isoformat())):
        if code not in codes:
            continue
        if kind not in ("industry","years"):
            raise ValueError("公共资料种类未知")
        if kind == "years" and raw is None:
            if checked[:4] == str(today.year) and today-timedelta(days=2) <= date.fromisoformat(checked) < today:
                insufficient.add(code)
            continue
        old = {"code":code, kind:json.loads(raw), kind+"_as_of":checked, "errors":{}}
        target, read = (industry, th._reuse_industry) if kind == "industry" else (years, th._reuse_years)
        value = read(old, {}, today)
        if value and (code not in target or value[1] > target[code][1]):
            target[code] = value
    return industry, years, insufficient


def _save_cache(db, rows, day, insufficient):
    values = [(r["code"], kind, r[kind+"_as_of"], store.dump(r[kind]))
              for r in rows for kind in ("years", "industry") if r.get(kind+"_as_of")]
    values.extend((code,"years",day,None) for code in insufficient)
    db.executemany("""INSERT INTO public.hithink_fundamentals AS f(code,kind,checked,value)
        VALUES(?,?,?,?) ON CONFLICT(code,kind) DO UPDATE SET checked=excluded.checked,value=excluded.value
        WHERE f.checked<excluded.checked OR
              (f.checked=excluded.checked AND f.value IS NULL AND excluded.value IS NOT NULL)""",values)


WAIT_BARS = "日线待补"


def _daily_bars(meter, codes, started):
    if not codes:
        return {}, ""
    bars = {}
    if meter.remaining >= 2:
        try:
            bars = hithink_dump.daily_bars(meter, codes, started)
        except (th.StopCollection, th.MissingPermission):
            raise
        except th.SourceError:
            # 文件未到或损坏时改用同日未复权日线；两种取数都必须通过同样的独立价格校验。
            bars = {}
    missing = [c for c in codes if c not in bars or bars[c].get("daily_fen") is None]
    if len(missing) > 40 and started.hour < 20 and meter.attempt == 1:
        # 晚到时先留出一次整包重试机会，避免立即打满几十次分批查询。
        meter.transient = True
        return bars, WAIT_BARS
    midnight = started.replace(hour=0, minute=0, second=0, microsecond=0)
    for group in _batches(missing, 10):
        if not meter.remaining:
            break
        try:
            data = meter("a-share/prices/historical-batch", dict(
                thscodes=",".join(group), interval="1d", adjust="none",
                start=int(midnight.timestamp()*1000), end=int(started.timestamp()*1000)))
            bars.update(obs._daily_rows(data, group, meter.day))
        except (th.StopCollection, th.MissingPermission):
            raise
        except th.SourceError as exc:
            for code in group:
                bars[code] = {"reason":str(exc)}
    return bars, "日线使用逐批补查" if missing else ""


def _verify(meter, rows, previous, reference, started):
    needed = []
    for c, row in rows.items():
        old = previous.get(c, {})
        if _verified(old) and old.get("quotes") == row.get("quotes"):
            row["verification"] = old["verification"]
        else:
            needed.append(c)
    bars, fallback = _daily_bars(meter, needed, started)
    try:
        independent = reference([daily.canonical(c) for c in needed]) if needed else {}
    except market_feed.MarketDataError:
        independent = {}
        meter.transient = True
    finished = meter.clock()
    for c in needed:
        ref = independent.get(daily.canonical(c), {})
        rows[c]["verification"] = obs._compare(rows[c], bars.get(c,{}), ref, finished)
    return fallback


def _reports(meter, rows, recent, today, reserve):
    # 每批 10 家预留三次请求，三表通过核验后才计为齐全。临近到期时分散续查。
    waiting = [c for c,r in rows.items() if not r.get("years_as_of") and c not in recent]
    due = today - timedelta(days=2 if today.month <= 4 else 26)
    renew = sorted((c for c,r in rows.items() if r.get("years_as_of") and
                    date.fromisoformat(r["years_as_of"]) <= due), key=lambda c:rows[c]["years_as_of"])
    insufficient = set()
    for group in _batches((waiting+renew)[:100], 10):
        if meter.remaining < 3 + reserve:
            break
        tables = {c:{} for c in group}
        for kind in th.STATEMENTS:
            for code, values, error in _fetch(meter, kind, f"a-share/financials/{kind}-batch",
                                              group, period="annual", limit=3):
                if error:
                    if not rows[code].get("years_as_of"):
                        rows[code]["errors"][kind] = error
                else:
                    tables[code][kind] = values
        for c, data in tables.items():
            if len(data) != len(th.STATEMENTS):
                continue
            years = th._validate_years_list(th._align_years(data), meter.day)
            if th.current_years(years, today):
                rows[c].update(years=years, years_as_of=meter.day)
            elif not rows[c].get("years_as_of"):
                insufficient.add(c)
    for code, row in rows.items():
        if not row.get("years_as_of"):
            row["years"] = []
            row["errors"]["years"] = ("三年连续年报或核心字段未齐" if code in insufficient or code in recent
                                      else "三年年报待补，暂不判断")
    return insufficient



def _snapshots(meter, codes, same, industry, years, stamp):
    rows = {}
    for code in codes:
        row = rows[code] = dict(code=code, errors={"notices": "公共采集不查询逐股公告"},
                                industry_as_of=None, years_as_of=None)
        for kind, cache in (("industry", industry), ("years", years)):
            if code in cache:
                row[kind], row[kind+"_as_of"] = cache[code]
        old = same.get(code, {})
        for kind in ("quotes", "valuations"):
            item = old.get(kind)
            if (item and kind not in old["errors"] and
                    obs._valid_stamp(item["timestamp"], meter.day+" 15:00:00", stamp)):
                row[kind] = item
    for kind, path, size in (
            ("quotes", "a-share/prices/snapshot", 30),
            ("valuations", "a-share/valuations/snapshot", 100),
            ("industry", "a-share-index/constituents/ths-index-list-by-stock", 100)):
        missing = [c for c in codes if kind not in rows[c]]
        for group in _batches(missing, size):
            if not meter.remaining:
                for c in group:
                    rows[c]["errors"][kind] = "今日额度已用完，暂未补齐"
                continue
            field = "thscode" if kind == "industry" else "thscodes"
            for code, item, error in _fetch(meter, kind, path, group, field=field):
                if error:
                    rows[code]["errors"][kind] = error
                else:
                    rows[code][kind] = item
                    if kind == "industry":
                        rows[code]["industry_as_of"] = meter.day
    return rows


def _sectors(meter, rows, saved, stamp):
    names = {r["industry"]["code"]:r["industry"]["name"] for r in rows.values()
             if r.get("industry") and re.fullmatch(r"[0-9]{6}\.TI", r["industry"]["code"])}
    data = {s["code"]: dict(code=s["code"], name=names[s["code"]], pct=s["pct"], at=s["at"])
            for s in saved if s["code"] in names and s["pct"] is not None
            and obs._valid_stamp(s["at"], meter.day+" 15:00:00", stamp)}
    for batch in _batches(sorted(names.keys()-data.keys()), 30):
        if not meter.remaining:
            break
        try:
            items = daily._sector_batch(meter, {c:names[c] for c in batch}, meter.day, meter.clock)
        except (th.StopCollection, th.MissingPermission):
            raise
        except th.SourceError as exc:
            meter.transient |= isinstance(exc, th.TemporarySourceError)
            continue
        data.update((s["code"],s) for s in items)
    return [data.get(c, dict(code=c,name=names[c],at=None,pct=None)) for c in sorted(names)]


def collect(meter, started, reference):
    db, day, today = meter.db, meter.day, started.date()
    stamp = started.strftime("%F %T")
    if db.execute("SELECT 1 FROM public.hithink_observations WHERE observed_at>? LIMIT 1",(stamp,)).fetchone():
        raise ValueError("已有观测记录晚于当前时间")
    prior = daily.payload(db, stamp)
    report = prior["report"] or {}
    old = report.get("rows", [])
    same = {r["code"]:r for r in old} if report.get("observed_at","")[:10] == day else {}
    try:
        members = _members(db, day, stamp)
    except (ValueError, OSError, http.client.HTTPException, xlrd.biffh.XLRDError, xlrd.compdoc.CompDocError) as exc:
        if stamp < day+" 20:35:00":
            meter.finish(stamp, "waiting", "等待当日中证名单，20:35 再核对", defer_until=day+" 20:35:00")
            return True
        raise th.TemporarySourceError("当日沪深300名单待核对，未沿用旧成分") from exc
    if same:
        calendar = json.loads(db.execute("""SELECT calendar FROM public.hithink_observations
            WHERE day=? AND version=?""", (day, prior["version"])).fetchone()[0])
    else:
        calendar = obs._calendar(meter, today)
    active = set(members)
    priority = [c for c in _priority(db,day,stamp) if c in active]
    codes = list(dict.fromkeys(obs.CODES + priority + members))
    industry, years, recent = _cache(db, old, set(codes), today)
    rows = _snapshots(meter, codes, same, industry, years, stamp)
    fallback = _verify(meter, rows, same, reference, started)
    sectors = _sectors(meter, rows, prior["sectors"] if same else [], stamp)
    meter.transient |= daily._late_batch(rows.values())
    # 整包晚到优先等下一轮。个别报价异常仍需给其他公司的年报留出更新机会。
    reserve = 6 if meter.transient and meter.attempt <= len(store.RETRY_MINUTES) else 0
    if fallback == WAIT_BARS:
        reserve = meter.remaining
    insufficient = _reports(meter, rows, recent, today, reserve)
    finished = meter.clock()
    if finished.date() != today or finished < started:
        raise ValueError("更新跨日或时钟异常")
    stamp = finished.strftime("%F %T")
    stats = coverage(rows.values(), members, day)
    missing_sectors = not sectors or any(s["pct"] is None for s in sectors)
    partial = (stats["complete"] < 300 or missing_sectors or meter.transient or
               any(not _verified(r) or set(r["errors"])-{"notices"} for r in rows.values()))
    note = f"沪深300 收盘核对 {stats['prices']}/300，三年年报 {stats['years']}/300"
    if fallback:
        note += "，"+fallback
    if missing_sectors:
        note += "，部分行业指数待核"
    result = dict(calendar=calendar, observed_at=stamp, rows=[rows[c] for c in obs.CODES])
    extra = [rows[c] for c in members if c not in obs.CODES]
    with db_backend.transaction(db):
        version = store.save_public(db, result, meter.attempt)
        _save_cache(db, rows.values(), day, insufficient)
        meter.finish(stamp, "partial" if partial else "ready", note, version, extra, [], sectors,
                     members=members)
    return True
