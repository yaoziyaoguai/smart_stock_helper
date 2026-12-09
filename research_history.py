"""个人免费研究库。历史周名单、原始收盘与截至当日的后复权价格分别保留。"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import sys
from bisect import bisect_left
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import db_backend
import provider_baostock as bs_source


BENCHMARK = "sh.510300"
DEFAULT_PATH = Path.home() / ".guanshi" / "research.sqlite3"
EXTRA = ("amount", "turn", "peTTM", "pbMRQ")
FIELDS = bs_source.PRICE_FIELDS + "," + ",".join(EXTRA)
COLUMNS = ("date", "code", "open", "high", "low", "close", "previous_close", "adjusted_close",
           "back_adjust_factor", "amount", "volume", "turnover", "pe_ttm", "pb", "tradable", "is_st")
INSERT_BAR = "INSERT INTO bars VALUES(" + ",".join("?" for _ in COLUMNS) + ")"


def open_research(path=DEFAULT_PATH):
    if db_backend.is_postgres_target(path):
        return db_backend.connect(path, research=True)
    db = sqlite3.connect(Path(path).expanduser().resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def _research_session(path, *, require_existing: bool = False):
    """以互斥锁打开可写研究库连接（PostgreSQL 用咨询锁，SQLite 用本地锁文件）。"""
    if db_backend.is_postgres_target(path):
        with db_backend.advisory_lock(path, db_backend.RESEARCH_LOCK_KEY, non_blocking=True):
            with closing(db_backend.connect(path, research=True)) as db:
                if require_existing and not db_backend.has_table(db, "span"):
                    raise ValueError("请先建成研究库")
                yield db
        return
    file_path = Path(path).expanduser()
    if require_existing:
        if not file_path.is_file():
            raise ValueError("请先建成研究库")
    else:
        file_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(file_path, timeout=45)) as db, Path(str(file_path) + ".build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield db


def _setup(db):
    if db_backend.is_postgres_conn(db):
        db_backend.init_pg_research(db)
        db.set_search_path("research")
        return
    tables = db_backend.list_tables(db)
    if tables and not {"span", "calendar", "weeks", "members", "symbols", "bars"}.issubset(tables):
        raise ValueError("所选文件已有其他数据，请使用独立的研究库路径")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS build_state(id INTEGER PRIMARY KEY CHECK(id=1), pid INTEGER, status TEXT, error TEXT, revision TEXT);
    CREATE TABLE IF NOT EXISTS extension(id INTEGER PRIMARY KEY CHECK(id=1), pid INTEGER, target TEXT, status TEXT, error TEXT);
    CREATE TABLE IF NOT EXISTS quality(id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL,
        slots INTEGER, priced INTEGER, amount INTEGER, turnover INTEGER, pe INTEGER, pb INTEGER, missing_etf INTEGER);
    CREATE TABLE IF NOT EXISTS span(start TEXT, end TEXT, warmup_start TEXT);
    CREATE TABLE IF NOT EXISTS calendar(date TEXT PRIMARY KEY, previous TEXT, week TEXT);
    CREATE TABLE IF NOT EXISTS weeks(week TEXT PRIMARY KEY, anchor TEXT NOT NULL, stamp TEXT);
    CREATE TABLE IF NOT EXISTS members(stamp TEXT, code TEXT, name TEXT NOT NULL, PRIMARY KEY(stamp,code));
    CREATE TABLE IF NOT EXISTS symbols(code TEXT PRIMARY KEY, done INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS securities(
      code TEXT PRIMARY KEY, name TEXT NOT NULL, ipo_date TEXT NOT NULL,
      out_date TEXT NOT NULL, security_type TEXT NOT NULL, status TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS gap_notes(
      date TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL,
      reason TEXT NOT NULL, evidence TEXT NOT NULL,
      PRIMARY KEY(date, code));
    CREATE TABLE IF NOT EXISTS revision_notes(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      detected_at TEXT NOT NULL, date TEXT NOT NULL, code TEXT NOT NULL,
      kind TEXT NOT NULL, old_value TEXT, new_value TEXT, source TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS bars(date TEXT, code TEXT, open REAL, high REAL, low REAL, close REAL,
      previous_close REAL, adjusted_close REAL, back_adjust_factor REAL, amount REAL, volume REAL,
      turnover REAL, pe_ttm REAL, pb REAL, tradable INTEGER NOT NULL, is_st INTEGER NOT NULL,
      PRIMARY KEY(date,code)) WITHOUT ROWID;
    """)


def _seed(db, api, start, end):
    since = bs_source._date(start)
    if since > _closed_date(end):
        raise ValueError("研究起点不能晚于截止日期")
    span = db.execute('SELECT start,"end" FROM span').fetchone()
    if span:
        if tuple(span) != (start, end):
            raise ValueError("研究库区间与本次请求不同，请另建数据库")
        return
    trading = bs_source._calendar(api, (since - timedelta(days=240)).isoformat(), end)
    research = [i for i, day in enumerate(trading) if day >= start]
    if not research or research[0] < 121:
        raise ValueError("研究日期范围缺少足够的交易日和预热日历")
    first = research[0] - 120
    with db:
        db.execute("INSERT INTO span VALUES(?,?,?)", (start, end, trading[first]))
        for i in range(first, len(trading)):
            day = trading[i]
            d = date.fromisoformat(day)
            week = (d - timedelta(days=d.weekday())).isoformat()
            db.execute("INSERT INTO calendar VALUES(?,?,?)", (day, trading[i - 1], week))
            if day >= start:
                db.execute("INSERT INTO weeks(week,anchor) VALUES(?,?) ON CONFLICT(week) DO NOTHING", (week, day))
        db.execute("INSERT INTO symbols(code) VALUES(?)", (BENCHMARK,))


def _store_members(db, api, week, day):
    dates = [r[0] for r in db.execute("SELECT date FROM calendar WHERE date<=? ORDER BY date DESC LIMIT 10", (day,))]
    members, stamp = bs_source._members(api, day, dates)
    saved = dict(db.execute("SELECT code,name FROM members WHERE stamp=?", (stamp,)))
    if saved and saved != members:
        raise bs_source.DataUnavailable(f"{stamp} 周成分的重复查询不一致")
    if not saved:
        db.executemany("INSERT INTO members VALUES(?,?,?)", ((stamp, c, n) for c, n in members.items()))
    db.executemany("INSERT INTO symbols(code) VALUES(?) ON CONFLICT(code) DO NOTHING", ((c,) for c in members))
    db.execute("UPDATE weeks SET stamp=? WHERE week=?", (stamp, week))


def _price_tuple(row, factor):
    bar = bs_source._bar(row, factor)
    bar["code"] = row["code"]
    # PostgreSQL 严格拒绝向 INTEGER 列写入 Python bool，统一转为 0/1 保持双引擎一致。
    bar["tradable"] = int(bar["tradable"])
    bar["is_st"] = int(bar["is_st"])
    for field, col in zip(EXTRA, ("amount", "turnover", "pe_ttm", "pb"), strict=True):
        bar[col] = None if row[field] == "" else bs_source._number(row, field)
    for field in ("amount", "turnover"):
        if bar[field] is not None and bar[field] < 0:
            raise bs_source.DataUnavailable(f"{row['code']} {row['date']} {field} 为负数")
    return tuple(bar[k] for k in COLUMNS)


def _read_prices(api, code, start, end, trading, *, opening_factor=None):
    if opening_factor is None:
        events = bs_source._events(api, code, end)
        factor = 1.0
    else:
        # 延续已冻结的因子，只取新增区间内生效的除权记录。
        result = api.query_adjust_factor(code, start_date=start, end_date=end)
        events = list(bs_source._rows(result, f"{code} 增量后复权因子"))
        dates = [e["dividOperateDate"] for e in events]
        if dates != sorted(set(dates)) or any(e["code"] != code or not start <= e["dividOperateDate"] <= end for e in events):
            raise bs_source.DataUnavailable(f"{code} 增量复权事件日期或代码异常")
        factor = opening_factor
    pos = 0
    result = api.query_history_k_data_plus(code, FIELDS, start_date=start, end_date=end, frequency="d", adjustflag="3")
    prior_date = ""
    for row in bs_source._rows(result, code + " 研究行情"):
        day = row["date"]
        if row["code"] != code or day not in trading or not prior_date < day:
            raise bs_source.DataUnavailable(f"{code} 行情日期或证券代码无效，日期 {day}")
        prior_date = day
        while pos < len(events) and events[pos]["dividOperateDate"] <= day:
            factor = bs_source._factor(events[pos])
            pos += 1
        yield _price_tuple(row, factor)


def _totals(db):
    weeks = db.execute("SELECT count(*),count(stamp) FROM weeks").fetchone()
    symbols = db.execute("SELECT count(*),coalesce(sum(done),0) FROM symbols").fetchone()
    return (*weeks, *symbols)


def _revision(db):
    # 收盘行情、名单、上市/退市元数据与缺口台账完整冻结后生成版本，任意影响判定的元数据变更都会生成新版本。
    digest = hashlib.sha256(b"guanshi-research-history-v2\n")
    queries = [
        "SELECT * FROM span",
        "SELECT * FROM calendar ORDER BY date",
        "SELECT * FROM weeks ORDER BY week",
        "SELECT * FROM members ORDER BY stamp,code",
        "SELECT * FROM bars ORDER BY date,code",
    ]
    tables = db_backend.list_tables(db)
    if "securities" in tables:
        queries.append("SELECT code,name,ipo_date,out_date,security_type,status FROM securities ORDER BY code")
    if "gap_notes" in tables:
        queries.append("SELECT date,code,name,reason,evidence FROM gap_notes ORDER BY date,code")
    for query in queries:
        for row in db.execute(query):
            digest.update(json.dumps(tuple(row), separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode())
            digest.update(b"\n")
    return "baostock-weekly-v2-" + digest.hexdigest()


def _quality_counts(db, start):
    members = db.execute("""
        SELECT count(*), count(b.code), count(b.amount), count(b.turnover), count(b.pe_ttm), count(b.pb)
        FROM calendar d JOIN weeks w ON w.week=d.week JOIN members m ON m.stamp=w.stamp
        LEFT JOIN bars b ON b.date=d.date AND b.code=m.code WHERE d.date>=?
    """, (start,)).fetchone()
    missing = db.execute("""
        SELECT count(*) FROM calendar d LEFT JOIN bars b ON b.date=d.date AND b.code=?
        WHERE d.date>=? AND b.code IS NULL
    """, (BENCHMARK, start)).fetchone()[0]
    return (*members, missing)


def _publish(db):
    start = db.execute("SELECT start FROM span").fetchone()[0]
    # 先同步退市滞后缺口台账，再计算研究版本指纹，保证退市日期变更立即体现于 revision 与缓存键。
    db.execute("DELETE FROM gap_notes WHERE reason='delisted_weekly_lag'")
    delisted_gaps = db.execute("""
        SELECT d.date, m.code, m.name, sec.out_date, sec.status, w.stamp
        FROM calendar d JOIN weeks w ON w.week=d.week JOIN members m ON m.stamp=w.stamp
        LEFT JOIN bars b ON b.date=d.date AND b.code=m.code
        JOIN securities sec ON sec.code=m.code
        WHERE d.date>=? AND b.code IS NULL AND sec.out_date != '' AND d.date >= sec.out_date
        ORDER BY d.date, m.code
    """, (start,)).fetchall()
    if delisted_gaps:
        db.executemany(
            """
            INSERT INTO gap_notes(date,code,name,reason,evidence) VALUES(?,?,?,?,?)
            ON CONFLICT(date,code) DO UPDATE SET name=excluded.name, reason=excluded.reason, evidence=excluded.evidence
            """,
            [(day, code, name, "delisted_weekly_lag",
              f"BaoStock query_stock_basic: outDate={out_date}, status={status}, snapshot={stamp}")
             for day, code, name, out_date, status, stamp in delisted_gaps],
        )
    revision = _revision(db)
    db.execute(
        """
        INSERT INTO quality VALUES(1,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            revision=excluded.revision, slots=excluded.slots, priced=excluded.priced,
            amount=excluded.amount, turnover=excluded.turnover, pe=excluded.pe,
            pb=excluded.pb, missing_etf=excluded.missing_etf
        """,
        (revision, *_quality_counts(db, start)),
    )
    db.execute(
        """
        INSERT INTO build_state VALUES(1,NULL,'ready',NULL,?)
        ON CONFLICT(id) DO UPDATE SET status='ready', revision=excluded.revision, pid=NULL
        """,
        (revision,),
    )


def _state(status, pid):
    if status == "collecting":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "interrupted"
    return status


def coverage(db):
    empty = dict(status="empty", sessions=0, rows=0, revision=None, benchmark=BENCHMARK)
    if not db_backend.has_table(db, "span"):
        return empty
    run = db.execute("SELECT pid,status,error,revision FROM build_state WHERE id=1").fetchone()
    span = db.execute('SELECT start,"end",warmup_start FROM span').fetchone()
    if span is None:
        if run is not None:
            empty.update(status=_state(run[1], run[0]), last_error=run[2])
        return empty

    start, end, warmup = span
    week, weeks_done, symbols, symbols_done = _totals(db)
    sessions, warmup_sessions = db.execute(
        "SELECT count(*) FILTER (WHERE date>=?),count(*) FILTER (WHERE date<?) FROM calendar",
        (start, start),
    ).fetchone()
    rows = db.execute("SELECT count(*) FROM bars").fetchone()[0]
    state = "incomplete" if run is None else _state(run[1], run[0])
    result = dict(
        status=state, revision=run[3] if run else None, last_error=run[2] if run else None,
        start=start, end=end, warmup_start=warmup, warmup_sessions=warmup_sessions,
        sessions=sessions, weeks_done=weeks_done, weeks_total=week,
        symbols_done=symbols_done, symbols_total=symbols, rows=rows, benchmark=BENCHMARK,
        precision="weekly_snapshot", source="BaoStock",
        price_adjustment="原始 OHLC 与截至各交易日生效的涨跌幅后复权因子",
        valuation_note="PE(TTM)、PB(MRQ)来自供应商当前保存的历史日线，缺失保留为空。财报原始披露版本未经验证。",
    )
    ext = db.execute("SELECT pid,target,status,error FROM extension WHERE id=1").fetchone()
    if ext:
        result.update(extension_status=_state(ext[2], ext[0]), extension_target=ext[1], extension_error=ext[3])

    if state == "ready":
        counts = db.execute("SELECT slots,priced,amount,turnover,pe,pb,missing_etf FROM quality WHERE revision=?",
                            (result["revision"],)).fetchone()
        if counts is None:
            raise ValueError("已发布研究库缺少匹配的质量统计")
        slots, priced, amount, turn, pe, pb, missing_etf = counts
        result.update(member_slots=slots, missing_member_bars=slots-priced,
                      missing_member_fields=dict(amount=slots-amount, turnover=slots-turn, pe_ttm=slots-pe, pb=slots-pb))
        result["missing_benchmark_days"] = missing_etf
        has_sec = db_backend.has_table(db, "securities")
        delisted_rows = db.execute("""
            SELECT m.code, m.name, sec.out_date, d.date
            FROM calendar d JOIN weeks w ON w.week=d.week JOIN members m ON m.stamp=w.stamp
            LEFT JOIN bars b ON b.date=d.date AND b.code=m.code
            JOIN securities sec ON sec.code=m.code
            WHERE d.date>=? AND b.code IS NULL AND sec.out_date != '' AND d.date >= sec.out_date
            ORDER BY m.code, d.date
        """, (start,)).fetchall() if has_sec else []
        grouped = {}
        for code, name, out_date, day in delisted_rows:
            entry = grouped.setdefault(code, dict(code=code, name=name, out_date=out_date, dates=[]))
            entry["dates"].append(day)
        result.update(delisted_member_bars=len(delisted_rows),
                      unexplained_member_bars=(slots - priced) - len(delisted_rows),
                      delisted_members=list(grouped.values()))
        has_gaps = db_backend.has_table(db, "gap_notes")
        if has_gaps:
            result["gap_notes"] = [
                dict(date=r[0], code=r[1], name=r[2], reason=r[3], evidence=r[4])
                for r in db.execute("SELECT date,code,name,reason,evidence FROM gap_notes ORDER BY date,code")
            ]
        has_revs = db_backend.has_table(db, "revision_notes")
        if has_revs:
            result["revision_notes"] = [
                dict(detected_at=r[0], date=r[1], code=r[2], kind=r[3], old_value=r[4], new_value=r[5], source=r[6])
                for r in db.execute("SELECT detected_at,date,code,kind,old_value,new_value,source FROM revision_notes ORDER BY id DESC LIMIT 50")
            ]
    return result


def _fetch_security(api, code):
    if not hasattr(api, "query_stock_basic"):
        return None
    rows = list(bs_source._rows(api.query_stock_basic(code=code), f"{code} 证券基本资料"))
    if len(rows) != 1 or rows[0]["code"] != code:
        raise bs_source.DataUnavailable(f"{code} 证券基本资料缺失或异常")
    row = rows[0]
    return (code, row["code_name"], row["ipoDate"], row["outDate"], row["type"], row["status"])


def _sync_securities(db, api):
    # 离线桩未实现 query_stock_basic 时跳过；真实采集核实退市与上市日期以区分周快照滞后和行情缺口。
    if not hasattr(api, "query_stock_basic"):
        return
    missing = [r[0] for r in db.execute("""
        SELECT s.code FROM symbols s LEFT JOIN securities sec ON sec.code=s.code
        WHERE sec.code IS NULL ORDER BY s.code
    """)]
    if not missing:
        return
    sec_upsert = """
        INSERT INTO securities(code,name,ipo_date,out_date,security_type,status) VALUES(?,?,?,?,?,?)
        ON CONFLICT(code) DO UPDATE SET
            name=excluded.name, ipo_date=excluded.ipo_date, out_date=excluded.out_date,
            security_type=excluded.security_type, status=excluded.status
    """
    def save(batch):
        if db.in_transaction:
            db.executemany(sec_upsert, batch)
        else:
            with db:
                db.executemany(sec_upsert, batch)
    batch = []
    for code in missing:
        batch.append(_fetch_security(api, code))
        if len(batch) >= 25:
            save(batch)
            batch.clear()
    if batch:
        save(batch)


def build_research(path=DEFAULT_PATH, start="2023-12-01", end="2026-12-02", *, max_items=None):
    """每完成一周名单或一个证券即提交。中断或上游报错后使用同样参数继续。"""
    if max_items is not None and (type(max_items) is not int or max_items < 1):
        raise ValueError("max_items 须为正整数")
    with _research_session(path, require_existing=False) as db:
        _setup(db)
        existing = db.execute('SELECT start,"end" FROM span').fetchone()
        if existing is not None and tuple(existing) != (start, end):
            raise ValueError("研究库区间与本次请求不同，请另建数据库")
        published = db.execute("SELECT revision FROM build_state WHERE id=1 AND status='ready'").fetchone()
        if published:
            return coverage(db)
        with db:
            db.execute(
                """
                INSERT INTO build_state VALUES(1,?,'collecting',NULL,NULL)
                ON CONFLICT(id) DO UPDATE SET pid=excluded.pid, status=excluded.status, error=excluded.error, revision=excluded.revision
                """,
                (os.getpid(),),
            )
        try:
            w, wd, s, sd = _totals(db)
            missing_meta = db.execute("""
                SELECT 1 FROM symbols s LEFT JOIN securities sec ON sec.code=s.code
                WHERE sec.code IS NULL LIMIT 1
            """).fetchone() is not None
            if existing is None or wd < w or sd < s or (max_items is None and missing_meta):
                with bs_source._session() as api:
                    if existing is None or wd < w or sd < s:
                        _build_jobs(db, api, start, end, max_items)
                    w2, wd2, s2, sd2 = _totals(db)
                    if max_items is None and wd2 == w2 and sd2 == s2:
                        _sync_securities(db, api)
            week, wdone, symbols, sdone = _totals(db)
            sealed = week == wdone and symbols == sdone
            with db:
                if sealed:
                    _publish(db)
                else:
                    db.execute("UPDATE build_state SET status='paused',revision=NULL,pid=NULL WHERE id=1")
        finally:
            error = sys.exc_info()[1]
            if error is not None:
                with db:
                    db.execute("UPDATE build_state SET status='interrupted',error=?,pid=NULL WHERE id=1", (str(error),))
        return coverage(db)


def _build_jobs(db, api, start, end, max_items):
    tasks = 0
    _seed(db, api, start, end)
    for week, day in db.execute("SELECT week,anchor FROM weeks WHERE stamp IS NULL ORDER BY week").fetchall():
        with db:
            _store_members(db, api, week, day)
        tasks += 1
        if tasks == max_items:
            return
    trading = {r[0] for r in db.execute("SELECT date FROM calendar")}
    warmup = min(trading)
    jobs = db.execute("SELECT code FROM symbols WHERE done=0 ORDER BY CASE WHEN code=? THEN 0 ELSE 1 END,code", (BENCHMARK,)).fetchall()
    for code, in jobs:
        rows = list(_read_prices(api, code, warmup, end, trading))
        if not rows:
            raise bs_source.DataUnavailable(f"未取得 {code} 在研究期内的任何行情")
        with db:
            db.executemany(INSERT_BAR, rows)
            db.execute("UPDATE symbols SET done=1 WHERE code=?", (code,))
        tasks += 1
        if tasks == max_items:
            return


def _append_day(db, api, day):
    previous = db.execute("SELECT max(date) FROM calendar").fetchone()[0]
    d = date.fromisoformat(day)
    week = (d - timedelta(days=d.weekday())).isoformat()
    db.execute("INSERT INTO calendar VALUES(?,?,?)", (day, previous, week))
    stamp = db.execute("SELECT stamp FROM weeks WHERE week=?", (week,)).fetchone()
    if stamp is None:
        db.execute("INSERT INTO weeks(week,anchor) VALUES(?,?)", (week, day))
        _store_members(db, api, week, day)
    members = dict(db.execute("""SELECT code,name FROM members JOIN weeks USING(stamp)
                                  WHERE week=?""", (week,)))
    old = {r[0] for r in db.execute("SELECT code FROM symbols WHERE done=1")}
    # 全市场按日接口包含个股成交额、估值与交易状态。ETF 有独立行情接口。
    # 逐日增量遇到周名单缺报时，先核验是否已在当日或之前终止上市，未查明缺报仍严格拦截。
    daily, changes = bs_source._market_update(api, day, members, old-{BENCHMARK}, allow_missing=True)
    missing_members = sorted(set(members) - daily.keys())
    confirmed_delisted = set()
    if missing_members:
        unexplained = []
        stamp_val = db.execute("SELECT stamp FROM weeks WHERE week=?", (week,)).fetchone()[0]
        for code in missing_members:
            sec = db.execute("SELECT out_date,status FROM securities WHERE code=?", (code,)).fetchone()
            out_date = sec[0] if sec is not None else ""
            status = sec[1] if sec is not None else ""
            if not out_date or day < out_date:
                fresh = _fetch_security(api, code)
                if fresh is not None:
                    db.execute(
                        """
                        INSERT INTO securities(code,name,ipo_date,out_date,security_type,status) VALUES(?,?,?,?,?,?)
                        ON CONFLICT(code) DO UPDATE SET
                            name=excluded.name, ipo_date=excluded.ipo_date, out_date=excluded.out_date,
                            security_type=excluded.security_type, status=excluded.status
                        """,
                        fresh,
                    )
                    out_date, status = fresh[3], fresh[5]
            if out_date and day >= out_date:
                confirmed_delisted.add(code)
                db.execute(
                    """
                    INSERT INTO gap_notes(date,code,name,reason,evidence) VALUES(?,?,?,?,?)
                    ON CONFLICT(date,code) DO UPDATE SET name=excluded.name, reason=excluded.reason, evidence=excluded.evidence
                    """,
                    (day, code, members[code], "delisted_weekly_lag",
                     f"BaoStock query_stock_basic: outDate={out_date}, status={status}, snapshot={stamp_val}"),
                )
            else:
                unexplained.append(code)
        if unexplained:
            raise bs_source.DataUnavailable(f"{day} 沪深300行情不齐，缺 {unexplained}")
    prior_bars = {
        r[0]: (r[1], r[2])
        for r in db.execute("SELECT code,close,back_adjust_factor FROM bars WHERE date=?", (previous,))
    }
    prior = {code: pair[1] for code, pair in prior_bars.items()}
    added = (members.keys() - confirmed_delisted) - old
    if added:
        recent = [r[0] for r in db.execute("SELECT date FROM calendar ORDER BY date DESC LIMIT 121")]
        for code in sorted(added):
            history = list(_read_prices(api, code, recent[-1], day, set(recent)))
            if not history or history[-1][0] != day:
                raise bs_source.DataUnavailable(f"{code} 缺少调入日 {day} 收盘")
            db.executemany(INSERT_BAR, history)
            db.execute("UPDATE symbols SET done=1 WHERE code=?", (code,))
        _sync_securities(db, api)
    detected_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    for code in sorted(daily.keys()-added):
        if code in changes:
            factor = changes[code]
        elif code in prior:
            prev_close_val, prev_factor = prior_bars[code]
            raw_pre = daily[code]["preclose"]
            pre_val = float(raw_pre) if raw_pre not in ("", None) else prev_close_val
            # 供应商当日复权列表未返回但前收价与昨日收盘出现断层时，实时回查该股历史复权事件并登记修订记录。
            if prev_close_val is not None and abs(pre_val - prev_close_val) >= 0.01:
                events = bs_source._events(api, code, day)
                refreshed = bs_source._factor(events[-1]) if events else prev_factor
                factor = refreshed
                db.execute(
                    "INSERT INTO revision_notes(detected_at,date,code,kind,old_value,new_value,source) VALUES(?,?,?,?,?,?,?)",
                    (detected_at, day, code, "preclose_discontinuity_recheck",
                     f"prev_close={prev_close_val},factor={prev_factor}",
                     f"preclose={pre_val},factor={refreshed}", "BaoStock query_adjust_factor"),
                )
            else:
                factor = prev_factor
        else:
            # 不连续的复牌或恢复报价期间有可能除权，重新核实该证券的历史事件。
            dates = bs_source._events(api, code, day)
            factor = bs_source._factor(dates[-1]) if dates else 1.0
        db.execute(INSERT_BAR, _price_tuple(daily[code], factor))
    # ETF 按相同后复权定义核实除权，比对当日未复权 OHLC，不借用指数收盘价。
    etf = list(_read_prices(api, BENCHMARK, day, day, {day}, opening_factor=prior.get(BENCHMARK)))
    if len(etf) != 1 or not etf[0][COLUMNS.index("tradable")]:
        raise bs_source.DataUnavailable(f"{day} 缺少可交易沪深300ETF收盘")
    db.execute(INSERT_BAR, etf[0])
    db.execute('UPDATE span SET "end"=?', (day,))


def _closed_date(value):
    requested = bs_source._date(value)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    if requested > now.date() or (requested == now.date() and now.time() < time(15)):
        raise ValueError("仅可使用已收盘日期")
    return requested


def extend_research(path, through):
    """逐批追加已收盘的交易日。每五日原子发布一次，失败仍可读取上一个完整版本。"""
    _closed_date(through)
    with _research_session(path, require_existing=True) as db:
        _setup(db)
        _, old_end, _ = _require_ready(db)
        seen = db.execute("SELECT target FROM extension WHERE status='ready'").fetchone()
        if through <= old_end or (seen and through <= seen[0]):
            return coverage(db)
        with db:
            db.execute(
                """
                INSERT INTO extension VALUES(1,?,?,'collecting',NULL)
                ON CONFLICT(id) DO UPDATE SET pid=excluded.pid, target=excluded.target, status=excluded.status, error=excluded.error
                """,
                (os.getpid(), through),
            )
        try:
            with bs_source._session() as api:
                begin = (date.fromisoformat(old_end) + timedelta(days=1)).isoformat()
                days = bs_source._calendar(api, begin, through)
                for i in range(0, len(days), 5):
                    with db:
                        for day in days[i:i+5]:
                            _append_day(db, api, day)
                        _publish(db)
            with db:
                db.execute("UPDATE extension SET status='ready',pid=NULL WHERE id=1")
        finally:
            error = sys.exc_info()[1]
            if error is not None:
                with db:
                    db.execute("UPDATE extension SET status='interrupted',pid=NULL,error=? WHERE id=1", (str(error),))
        return coverage(db)


def _expected_factor_at(events, day):
    factor = 1.0
    for ev in events:
        if ev["dividOperateDate"] <= day:
            factor = bs_source._factor(ev)
        else:
            break
    return factor


def reconcile_recent_factors(path=DEFAULT_PATH, *, lookback_days=10):
    """回查最近 N 个交易日供应商后复权因子是否修订；任一标的命中修订时按该股全史重算，避免窗口左边界产生伪跳空。"""
    if type(lookback_days) is not int or lookback_days < 1:
        raise ValueError("lookback_days 须为正整数")
    with _research_session(path, require_existing=True) as db:
        _setup(db)
        _require_ready(db)
        recent_days = [r[0] for r in db.execute(
            "SELECT date FROM calendar ORDER BY date DESC LIMIT ?", (lookback_days,)
        )]
        if not recent_days:
            return dict(updated=0, revision_notes=[], revision=coverage(db)["revision"])
        recent_days.reverse()
        start_day, end_day = recent_days[0], recent_days[-1]
        codes = [r[0] for r in db.execute(
            "SELECT DISTINCT code FROM bars WHERE date BETWEEN ? AND ? ORDER BY code",
            (start_day, end_day),
        )]
        detected_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
        updates = []
        notes = []
        reconciled_events = {}
        with bs_source._session() as api:
            for code in codes:
                events = bs_source._events(api, code, end_day)
                recent_rows = db.execute(
                    "SELECT date, close, back_adjust_factor FROM bars WHERE code=? AND date BETWEEN ? AND ? ORDER BY date",
                    (code, start_day, end_day),
                ).fetchall()
                pos = 0
                expected = 1.0
                has_mismatch = False
                for day, _close_px, stored_factor in recent_rows:
                    while pos < len(events) and events[pos]["dividOperateDate"] <= day:
                        expected = bs_source._factor(events[pos])
                        pos += 1
                    if stored_factor is None or abs(float(stored_factor) - expected) > 1e-6:
                        has_mismatch = True
                        break
                if not has_mismatch:
                    continue
                # 仅以 lookback_days 做发现触发器；命中后必须对该标的全历史重算因子与复权收盘，严禁在左边界截断制造伪跳空。
                reconciled_events[code] = events
                all_rows = db.execute(
                    "SELECT date, close, back_adjust_factor FROM bars WHERE code=? ORDER BY date",
                    (code,),
                ).fetchall()
                pos = 0
                expected = 1.0
                for day, close_px, stored_factor in all_rows:
                    while pos < len(events) and events[pos]["dividOperateDate"] <= day:
                        expected = bs_source._factor(events[pos])
                        pos += 1
                    if stored_factor is None or abs(float(stored_factor) - expected) > 1e-6:
                        new_adj = round(float(close_px) * expected, 6) if close_px is not None else None
                        updates.append((expected, new_adj, day, code))
                        notes.append((
                            detected_at, day, code, "factor_reconcile",
                            str(stored_factor), str(expected), "BaoStock query_adjust_factor",
                        ))
        if updates:
            with db:
                db.executemany(
                    "UPDATE bars SET back_adjust_factor=?, adjusted_close=? WHERE date=? AND code=?",
                    updates,
                )
                # 核验窗口左边界因子连续性：若 start_day 前后无真实除权事件，因子必须严格连续，否则回滚不发布。
                for code, events in reconciled_events.items():
                    before_row = db.execute(
                        "SELECT date, back_adjust_factor FROM bars WHERE code=? AND date < ? ORDER BY date DESC LIMIT 1",
                        (code, start_day),
                    ).fetchone()
                    at_row = db.execute(
                        "SELECT date, back_adjust_factor FROM bars WHERE code=? AND date >= ? ORDER BY date ASC LIMIT 1",
                        (code, start_day),
                    ).fetchone()
                    if before_row is None or at_row is None:
                        continue
                    exp_before = _expected_factor_at(events, before_row[0])
                    exp_at = _expected_factor_at(events, at_row[0])
                    if abs(float(before_row[1]) - exp_before) > 1e-6 or abs(float(at_row[1]) - exp_at) > 1e-6:
                        raise RuntimeError(f"{code} 在 {start_day} 边界复权因子校验不一致，已回滚")
                    has_boundary_event = any(
                        before_row[0] < ev["dividOperateDate"] <= at_row[0] for ev in events
                    )
                    if not has_boundary_event and abs(float(at_row[1]) - float(before_row[1])) > 1e-6:
                        raise RuntimeError(f"{code} 在 {start_day} 左边界存在未对齐复权跳变，已回滚")
                db.executemany(
                    "INSERT INTO revision_notes(detected_at,date,code,kind,old_value,new_value,source) VALUES(?,?,?,?,?,?,?)",
                    notes,
                )
                _publish(db)
        cov = coverage(db)
        return dict(
            updated=len(updates),
            revision=cov["revision"],
            revision_notes=cov["revision_notes"] if "revision_notes" in cov else [],
        )


def _require_ready(db):
    row = db.execute("""
        SELECT s.start, s."end", s.warmup_start
        FROM span s JOIN build_state b ON b.id=1
        WHERE b.status='ready'
    """).fetchone()
    if row is None:
        raise ValueError("研究库尚未采集完成")
    return row


def _ipo_free_dates(sec_rows, cal_dates):
    if not cal_dates:
        return {}
    first_cal = cal_dates[0]
    free = {}
    for code, ipo_date, _ in sec_rows:
        if not ipo_date or code.startswith(("sh.51", "sh.56", "sh.58", "sz.15")):
            continue
        # 注册制新股上市前 5 个交易日无日涨跌幅限制（科创板全程、创业板 2020-08-24 起、主板 2023-04-10 起）。
        is_reg_ipo = (
            code.startswith("sh.688")
            or (code.startswith("sz.30") and ipo_date >= "2020-08-24")
            or ipo_date >= "2023-04-10"
        )
        if not is_reg_ipo or ipo_date < first_cal:
            continue
        idx = bisect_left(cal_dates, ipo_date)
        if idx < len(cal_dates):
            free[code] = frozenset(cal_dates[idx:idx + 5])
    return free


_BAR_SELECT_SQL = (
    "SELECT date,code,open,high,low,close,previous_close,adjusted_close,"
    "back_adjust_factor,amount,volume,turnover,pe_ttm,pb,tradable,is_st "
    "FROM bars WHERE date BETWEEN ? AND ? ORDER BY date,code"
)


def _raw_tuple_cursor(db, sql, params):
    """在 SQLite 上使用零包装原始元组游标避免 sqlite3.Row + dict(row) 双重物化开销；PostgreSQL 保持兼容。"""
    if isinstance(db, sqlite3.Connection):
        cur = sqlite3.Cursor(db)
        cur.execute(sql, params)
        return cur
    return db.execute(sql, params)


def iter_bars(db, start=None, end=None):
    _, through, warmup = _require_ready(db)
    lo = warmup if start is None else start
    hi = through if end is None else end
    for (
        d, c, o, h, l, cl, pc, ac, baf, amt, vol, turn, pe, pb, tr, st
    ) in _raw_tuple_cursor(db, _BAR_SELECT_SQL, (lo, hi)):
        yield {
            "date": d,
            "code": c,
            "open": o,
            "high": h,
            "low": l,
            "close": cl,
            "previous_close": pc,
            "adjusted_close": ac,
            "back_adjust_factor": baf,
            "amount": amt,
            "volume": vol,
            "turnover": turn,
            "pe_ttm": pe,
            "pb": pb,
            "tradable": bool(tr),
            "is_st": bool(st),
        }


def iter_sessions(db, start=None, end=None, *, bars_by_date=None):
    first, last, _ = _require_ready(db)
    start = first if start is None else max(first, start)
    end = last if end is None else min(last, end)
    memberships = {}
    for stamp, code, name in _raw_tuple_cursor(db, "SELECT stamp,code,name FROM members", ()):
        bucket = memberships.get(stamp)
        if bucket is None:
            bucket = {}
            memberships[stamp] = bucket
        bucket[code] = name
    has_sec = db_backend.has_table(db, "securities")
    sec_rows = list(_raw_tuple_cursor(db, "SELECT code,ipo_date,out_date FROM securities", ())) if has_sec else []
    out_dates = {code: out_date for code, _, out_date in sec_rows if out_date}
    ipo_free = (
        _ipo_free_dates(sec_rows, [r[0] for r in _raw_tuple_cursor(db, "SELECT date FROM calendar ORDER BY date", ())])
        if any(ipo_date for _, ipo_date, _ in sec_rows)
        else {}
    )
    has_ipo_free = bool(ipo_free)
    has_out_dates = bool(out_dates)
    if bars_by_date is None:
        bars_by_date = {}
        cur_day = None
        day_bars = None
        for (
            d, c, o, h, l, cl, pc, ac, baf, amt, vol, turn, pe, pb, tr, st
        ) in _raw_tuple_cursor(db, _BAR_SELECT_SQL, (start, end)):
            if d != cur_day:
                cur_day = d
                day_bars = []
                bars_by_date[d] = day_bars
            day_bars.append({
                "date": d,
                "code": c,
                "open": o,
                "high": h,
                "low": l,
                "close": cl,
                "previous_close": pc,
                "adjusted_close": ac,
                "back_adjust_factor": baf,
                "amount": amt,
                "volume": vol,
                "turnover": turn,
                "pe_ttm": pe,
                "pb": pb,
                "tradable": bool(tr),
                "is_st": bool(st),
            })
    seen = {}
    last_stamp = object()
    members = None
    ex_member_codes = ()
    for day, previous, stamp in _raw_tuple_cursor(
        db,
        "SELECT date,previous,stamp FROM calendar JOIN weeks USING(week) WHERE date BETWEEN ? AND ? ORDER BY date",
        (first, end),
    ):
        if stamp != last_stamp:
            last_stamp = stamp
            members = memberships[stamp]
            seen.update(members)
            ex_member_codes = None
        if day < start:
            continue
        day_bars = bars_by_date.get(day, ())
        quotes = {r["code"]: r for r in day_bars}
        if has_ipo_free:
            stocks = []
            for c, n in members.items():
                q = quotes.get(c)
                if q is not None:
                    b = q.copy()
                    b["name"] = n
                    free_days = ipo_free.get(c)
                    b["unbounded_ipo"] = free_days is not None and day in free_days
                    stocks.append(b)
        else:
            stocks = []
            for c, n in members.items():
                q = quotes.get(c)
                if q is not None:
                    b = q.copy()
                    b["name"] = n
                    b["unbounded_ipo"] = False
                    stocks.append(b)

        if len(seen) == len(members):
            tracked = []
            tracking_missing = []
        else:
            if ex_member_codes is None:
                ex_member_codes = sorted(seen.keys() - members.keys())
            tracked = []
            tracking_missing = []
            if has_ipo_free:
                for c in ex_member_codes:
                    q = quotes.get(c)
                    if q is not None:
                        b = q.copy()
                        b["name"] = seen[c]
                        free_days = ipo_free.get(c)
                        b["unbounded_ipo"] = free_days is not None and day in free_days
                        tracked.append(b)
                    else:
                        tracking_missing.append(c)
            else:
                for c in ex_member_codes:
                    q = quotes.get(c)
                    if q is not None:
                        b = q.copy()
                        b["name"] = seen[c]
                        b["unbounded_ipo"] = False
                        tracked.append(b)
                    else:
                        tracking_missing.append(c)

        if len(stocks) == len(members):
            missing = []
            delisted = []
            delisted_details = []
        else:
            absent = sorted(c for c in members if c not in quotes)
            if has_out_dates:
                delisted = [c for c in absent if c in out_dates and day >= out_dates[c]]
                if delisted:
                    delisted_set = set(delisted)
                    missing = [c for c in absent if c not in delisted_set]
                    delisted_details = [{"code": c, "name": members[c], "out_date": out_dates[c]} for c in delisted]
                else:
                    missing = absent
                    delisted_details = []
            else:
                delisted = []
                missing = absent
                delisted_details = []

        yield {
            "date": day,
            "previous_trading_date": previous,
            "snapshot_date": stamp,
            "universe_precision": "weekly_snapshot",
            "stocks": stocks,
            "tracking_quotes": tracked,
            "benchmark": quotes.get(BENCHMARK),
            "missing_members": missing,
            "delisted_members": delisted,
            "delisted_details": delisted_details,
            "tracking_missing": tracking_missing,
        }

