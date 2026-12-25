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
CORE_ETF_CODES: tuple[str, ...] = (
    "sh.510300",
    "sh.510500",
    "sz.159915",
    "sh.510880",
    "sh.518880",
    "sh.511010",
)
DEFAULT_PATH = Path.home() / ".guanshi" / "research.sqlite3"
EXTRA = ("amount", "turn", "peTTM", "pbMRQ")
FIELDS = bs_source.PRICE_FIELDS + "," + ",".join(EXTRA)
COLUMNS = ("date", "code", "open", "high", "low", "close", "previous_close", "adjusted_close",
           "back_adjust_factor", "amount", "volume", "turnover", "pe_ttm", "pb", "tradable", "is_st")
INSERT_BAR = "INSERT INTO bars VALUES(" + ",".join("?" for _ in COLUMNS) + ")"
INDUSTRY_COLUMNS = ("code", "effective_date", "industry", "classification", "source")
FINANCIAL_COLUMNS = (
    "code", "stat_date", "pub_date", "roe_ytd_pct", "gp_margin_pct", "np_margin_pct",
    "net_profit_yuan", "mb_revenue_yuan", "revenue_yoy_pct", "net_profit_yoy_pct",
    "parent_profit_yoy_pct", "eps_yoy_pct", "equity_yoy_pct",
)
ENRICHMENT_STATE_COLUMNS = ("code", "scope", "through_date", "updated_at")
RESEARCH_SYNC_TABLES: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("build_state", ("id", "pid", "status", "error", "revision"), "id"),
    ("extension", ("id", "pid", "target", "status", "error"), "id"),
    ("quality", ("id", "revision", "slots", "priced", "amount", "turnover", "pe", "pb", "missing_etf"), "id"),
    ("span", ("start", "end", "warmup_start"), None),
    ("calendar", ("date", "previous", "week"), "date"),
    ("weeks", ("week", "anchor", "stamp"), "week"),
    ("members", ("stamp", "code", "name"), "stamp, code"),
    ("symbols", ("code", "done"), "code"),
    ("securities", ("code", "name", "ipo_date", "out_date", "security_type", "status"), "code"),
    ("gap_notes", ("date", "code", "name", "reason", "evidence"), "date, code"),
    ("revision_notes", ("id", "detected_at", "date", "code", "kind", "old_value", "new_value", "source"), "id"),
    ("industries", INDUSTRY_COLUMNS, "code, effective_date"),
    ("financials", FINANCIAL_COLUMNS, "code, stat_date, pub_date"),
    ("enrichment_state", ENRICHMENT_STATE_COLUMNS, "code, scope"),
)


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
    CREATE TABLE IF NOT EXISTS industries(
      code TEXT NOT NULL, effective_date TEXT NOT NULL, industry TEXT NOT NULL,
      classification TEXT NOT NULL, source TEXT NOT NULL,
      PRIMARY KEY(code, effective_date));
    CREATE TABLE IF NOT EXISTS financials(
      code TEXT NOT NULL, stat_date TEXT NOT NULL, pub_date TEXT NOT NULL,
      roe_ytd_pct REAL, gp_margin_pct REAL, np_margin_pct REAL,
      net_profit_yuan REAL, mb_revenue_yuan REAL, revenue_yoy_pct REAL,
      net_profit_yoy_pct REAL, parent_profit_yoy_pct REAL, eps_yoy_pct REAL, equity_yoy_pct REAL,
      PRIMARY KEY(code, stat_date, pub_date));
    CREATE TABLE IF NOT EXISTS enrichment_state(
      code TEXT NOT NULL, scope TEXT NOT NULL, through_date TEXT NOT NULL, updated_at TEXT NOT NULL,
      PRIMARY KEY(code, scope));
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


def _step_causal_factor(
    prev_factor: float,
    prev_vendor_factor: float,
    new_vendor_factor: float,
    scale: float,
    prev_raw_close: float | None,
    raw_preclose: float | None,
) -> tuple[float, float]:
    """用仅依赖昨收与今日除权参考价的因果比例拦截供应商缺失早期基准导致的复权跳变（如 sh.510500 2024-05-17）。"""
    if prev_vendor_factor > 0.0 and prev_raw_close is not None and prev_raw_close > 0.0 and raw_preclose is not None and raw_preclose > 0.0:
        m_vendor = new_vendor_factor / prev_vendor_factor
        m_raw = prev_raw_close / raw_preclose
        if m_raw > 0.0 and not (0.50 <= (m_vendor / m_raw) <= 2.00):
            repaired = round(prev_factor * m_raw, 6)
            return repaired, (repaired / new_vendor_factor)
    if scale == 1.0:
        return new_vendor_factor, 1.0
    return round(scale * new_vendor_factor, 6), scale


def _read_prices(api, code, start, end, trading, *, opening_factor=None, prev_close_before=None):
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
    v_prev = 1.0 if opening_factor is None else opening_factor
    scale = 1.0
    prev_raw_close = prev_close_before
    first_bar = True
    result = api.query_history_k_data_plus(code, FIELDS, start_date=start, end_date=end, frequency="d", adjustflag="3")
    prior_date = ""
    for row in bs_source._rows(result, code + " 研究行情"):
        day = row["date"]
        if row["code"] != code or day not in trading or not prior_date < day:
            raise bs_source.DataUnavailable(f"{code} 行情日期或证券代码无效，日期 {day}")
        prior_date = day
        if first_bar and opening_factor is None:
            # 窗口首日之前已生效的历史事件属于合法初始基准（如 sh.510300=1.18248、sh.510880=1.58045）。
            while pos < len(events) and events[pos]["dividOperateDate"] <= day:
                v_prev = bs_source._factor(events[pos])
                factor = v_prev
                pos += 1
            first_bar = False
        else:
            first_bar = False
            v_cur = None
            while pos < len(events) and events[pos]["dividOperateDate"] <= day:
                v_cur = bs_source._factor(events[pos])
                pos += 1
            if v_cur is not None:
                raw_pre = None if row["preclose"] == "" else bs_source._number(row, "preclose")
                factor, scale = _step_causal_factor(factor, v_prev, v_cur, scale, prev_raw_close, raw_pre)
                v_prev = v_cur
        yield _price_tuple(row, factor)
        if row["close"] != "":
            prev_raw_close = bs_source._number(row, "close")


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
    if "industries" in tables and db.execute("SELECT 1 FROM industries LIMIT 1").fetchone() is not None:
        queries.append("SELECT code,effective_date,industry,classification,source FROM industries ORDER BY code,effective_date")
    if "financials" in tables and db.execute("SELECT 1 FROM financials LIMIT 1").fetchone() is not None:
        queries.append(
            "SELECT code,stat_date,pub_date,roe_ytd_pct,gp_margin_pct,np_margin_pct,"
            "net_profit_yuan,mb_revenue_yuan,revenue_yoy_pct,net_profit_yoy_pct,"
            "parent_profit_yoy_pct,eps_yoy_pct,equity_yoy_pct "
            "FROM financials ORDER BY code,stat_date,pub_date"
        )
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
        etf_marks = ",".join("?" for _ in CORE_ETF_CODES)
        core_etfs_ready = int(
            db.execute(
                f"SELECT COUNT(DISTINCT code) FROM bars WHERE code IN ({etf_marks}) AND date>=?",
                (*CORE_ETF_CODES, start),
            ).fetchone()[0]
        )
        ind_syms = (
            int(db.execute("SELECT COUNT(DISTINCT code) FROM industries").fetchone()[0])
            if db_backend.has_table(db, "industries")
            else 0
        )
        if db_backend.has_table(db, "financials"):
            fin_syms, fin_rows = db.execute("SELECT COUNT(DISTINCT code), COUNT(*) FROM financials").fetchone()
            fin_syms, fin_rows = int(fin_syms), int(fin_rows)
        else:
            fin_syms, fin_rows = 0, 0
        result.update(
            core_etfs_total=len(CORE_ETF_CODES),
            core_etfs_ready=core_etfs_ready,
            industry_symbols=ind_syms,
            financial_symbols=fin_syms,
            financial_rows=fin_rows,
        )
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
    tracked_etfs = {BENCHMARK} | (old & set(CORE_ETF_CODES))
    # 全市场按日接口包含个股成交额、估值与交易状态。ETF 有独立行情接口。
    # 逐日增量遇到周名单缺报时，先核验是否已在当日或之前终止上市，未查明缺报仍严格拦截。
    daily, changes = bs_source._market_update(api, day, members, old - tracked_etfs, allow_missing=True)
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
        if db_backend.has_table(db, "industries") and db.execute("SELECT 1 FROM industries LIMIT 1").fetchone() is not None and hasattr(api, "query_stock_industry"):
            ind_rows = []
            for code in sorted(added):
                got = bs_source.fetch_industry_at(api, code, day)
                if got is not None and got[1]:
                    ind_rows.append((code, got[0], got[1], got[2], "BaoStock query_stock_industry"))
            if ind_rows:
                db.executemany(
                    """
                    INSERT INTO industries(code,effective_date,industry,classification,source) VALUES(?,?,?,?,?)
                    ON CONFLICT(code,effective_date) DO UPDATE SET
                        industry=excluded.industry, classification=excluded.classification, source=excluded.source
                    """,
                    ind_rows,
                )
    detected_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    for code in sorted(daily.keys()-added):
        if code in changes:
            if code in prior_bars:
                prev_close_val, prev_factor = prior_bars[code]
                raw_pre = daily[code]["preclose"]
                pre_val = float(raw_pre) if raw_pre not in ("", None) else prev_close_val
                factor, _ = _step_causal_factor(prev_factor, prev_factor, changes[code], 1.0, prev_close_val, pre_val)
            else:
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
    for etf_code in sorted(tracked_etfs):
        prev_etf_close = prior_bars[etf_code][0] if etf_code in prior_bars else None
        etf = list(
            _read_prices(
                api,
                etf_code,
                day,
                day,
                {day},
                opening_factor=prior.get(etf_code),
                prev_close_before=prev_etf_close,
            )
        )
        if etf_code == BENCHMARK:
            if len(etf) != 1 or not etf[0][COLUMNS.index("tradable")]:
                raise bs_source.DataUnavailable(f"{day} 缺少可交易沪深300ETF收盘")
        elif len(etf) != 1:
            raise bs_source.DataUnavailable(f"{day} 缺少核心 ETF {etf_code} 收盘")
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


def _expected_causal_factors(events, rows):
    """按与 _read_prices 完全一致的因果基准校验规则计算全历史预期复权因子序列。"""
    pos = 0
    v_prev = 1.0
    factor = 1.0
    scale = 1.0
    prev_raw_close = None
    expected_by_day = {}
    for idx, (day, close_px, pre_close_px, _stored_factor) in enumerate(rows):
        if idx == 0:
            while pos < len(events) and events[pos]["dividOperateDate"] <= day:
                v_prev = bs_source._factor(events[pos])
                factor = v_prev
                pos += 1
        else:
            v_cur = None
            while pos < len(events) and events[pos]["dividOperateDate"] <= day:
                v_cur = bs_source._factor(events[pos])
                pos += 1
            if v_cur is not None:
                raw_pre = float(pre_close_px) if pre_close_px is not None else None
                factor, scale = _step_causal_factor(factor, v_prev, v_cur, scale, prev_raw_close, raw_pre)
                v_prev = v_cur
        expected_by_day[day] = factor
        prev_raw_close = float(close_px) if close_px is not None else prev_raw_close
    return expected_by_day


def reconcile_recent_factors(path=DEFAULT_PATH, *, lookback_days=10):
    """回查最近 N 个交易日供应商后复权因子是否修订；任一标的命中修订时按该股全史因果重算，避免窗口左边界产生伪跳空。"""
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
        reconciled_expected = {}
        reconciled_events = {}
        with bs_source._session() as api:
            for code in codes:
                events = bs_source._events(api, code, end_day)
                all_rows = db.execute(
                    "SELECT date, close, previous_close, back_adjust_factor FROM bars WHERE code=? ORDER BY date",
                    (code,),
                ).fetchall()
                expected_map = _expected_causal_factors(events, all_rows)
                has_mismatch = any(
                    day >= start_day and (stored_factor is None or abs(float(stored_factor) - expected_map[day]) > 1e-6)
                    for day, _c, _pc, stored_factor in all_rows
                )
                if not has_mismatch:
                    continue
                # 仅以 lookback_days 做发现触发器；命中后必须对该标的全历史重算因子与复权收盘，严禁在左边界截断制造伪跳空。
                reconciled_events[code] = events
                reconciled_expected[code] = expected_map
                for day, close_px, _pc, stored_factor in all_rows:
                    expected = expected_map[day]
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
                    exp_map = reconciled_expected[code]
                    exp_before = exp_map[before_row[0]]
                    exp_at = exp_map[at_row[0]]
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
    has_ind = (
        db_backend.has_table(db, "industries")
        and db.execute("SELECT 1 FROM industries LIMIT 1").fetchone() is not None
    )
    ind_by_code: dict[str, list[tuple[str, str]]] = {}
    ind_cursor: dict[str, int] = {}
    ind_active: dict[str, str | None] = {}
    if has_ind:
        for ic, ieff, iname in _raw_tuple_cursor(
            db, "SELECT code,effective_date,industry FROM industries ORDER BY code,effective_date", ()
        ):
            if ic and iname:
                ind_by_code.setdefault(str(ic), []).append((str(ieff), str(iname)))

    has_fin = (
        db_backend.has_table(db, "financials")
        and db.execute("SELECT 1 FROM financials LIMIT 1").fetchone() is not None
    )
    fin_by_code: dict[str, list[tuple]] = {}
    fin_cursor: dict[str, int] = {}
    fin_best: dict[str, tuple[tuple[str, str], tuple]] = {}
    if has_fin:
        for fc, fstat, fpub, froe, frev_yoy, fni_yoy, fpni_yoy in _raw_tuple_cursor(
            db,
            "SELECT code,stat_date,pub_date,roe_ytd_pct,revenue_yoy_pct,net_profit_yoy_pct,parent_profit_yoy_pct "
            "FROM financials ORDER BY code,pub_date,stat_date",
            (),
        ):
            if fc and fpub and fstat:
                fin_by_code.setdefault(str(fc), []).append(
                    (str(fpub), str(fstat), froe, frev_yoy, fpni_yoy if fpni_yoy is not None else fni_yoy)
                )

    def _enrich_bar_pit(code: str, day_str: str, target_bar: dict) -> None:
        if has_ind:
            timeline = ind_by_code.get(code)
            if timeline:
                pos = ind_cursor.get(code, 0)
                cur_val = ind_active.get(code)
                while pos < len(timeline) and timeline[pos][0] <= day_str:
                    cur_val = timeline[pos][1]
                    pos += 1
                ind_cursor[code] = pos
                ind_active[code] = cur_val
                if cur_val is not None:
                    target_bar["industry"] = cur_val
        if has_fin:
            ftimeline = fin_by_code.get(code)
            if ftimeline:
                fpos = fin_cursor.get(code, 0)
                best = fin_best.get(code)
                while fpos < len(ftimeline) and ftimeline[fpos][0] <= day_str:
                    rec = ftimeline[fpos]
                    cand_key = (rec[1], rec[0])
                    if best is None or cand_key >= best[0]:
                        best = (cand_key, rec)
                    fpos += 1
                fin_cursor[code] = fpos
                if best is not None:
                    fin_best[code] = best
                    rec = best[1]
                    target_bar["financial_pub_date"] = rec[0]
                    target_bar["financial_stat_date"] = rec[1]
                    target_bar["roe_ytd_pct"] = rec[2]
                    target_bar["revenue_yoy"] = rec[3]
                    target_bar["net_profit_yoy"] = rec[4]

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
                    if has_ind or has_fin:
                        _enrich_bar_pit(c, day, b)
                    stocks.append(b)
        else:
            stocks = []
            for c, n in members.items():
                q = quotes.get(c)
                if q is not None:
                    b = q.copy()
                    b["name"] = n
                    b["unbounded_ipo"] = False
                    if has_ind or has_fin:
                        _enrich_bar_pit(c, day, b)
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


def _quarter_end_iso(year: int, quarter: int) -> str:
    quarter_ends = ((3, 31), (6, 30), (9, 30), (12, 31))
    return date(year, *quarter_ends[quarter - 1]).isoformat()


def _quarter_pairs_between(start_iso: str, end_iso: str) -> list[tuple[int, int]]:
    sd = date.fromisoformat(start_iso)
    ed = date.fromisoformat(end_iso)
    pairs: list[tuple[int, int]] = []
    for y in range(sd.year, ed.year + 1):
        for q in (1, 2, 3, 4):
            pe = _quarter_end_iso(y, q)
            if start_iso <= pe <= end_iso:
                pairs.append((y, q))
    return pairs


def _collect_industry_transitions(api, code: str, check_dates: list[str]) -> list[tuple[str, str, str, str, str]]:
    """按周锚点稀疏探测 + 递归二分定位行业切换生效日，最小化 RPC 并严格杜绝前视回填。"""
    if not check_dates:
        return []
    memo: dict[int, tuple[str, str, str] | None] = {}

    def _probe(idx: int) -> tuple[str, str, str] | None:
        if idx not in memo:
            memo[idx] = bs_source.fetch_industry_at(api, code, check_dates[idx])
        return memo[idx]

    n = len(check_dates)
    if n <= 4:
        anchors = list(range(n))
    else:
        anchors = sorted({0, (n - 1) // 3, ((n - 1) * 2) // 3, n - 1})

    def _key(val: tuple[str, str, str] | None) -> tuple[str, str] | None:
        return (val[1], val[2]) if val is not None else None

    def _bisect_pair(lo: int, hi: int) -> None:
        if hi - lo <= 1:
            return
        if _key(_probe(lo)) == _key(_probe(hi)):
            return
        mid = (lo + hi) // 2
        _probe(mid)
        _bisect_pair(lo, mid)
        _bisect_pair(mid, hi)

    for idx in anchors:
        _probe(idx)
    for i in range(len(anchors) - 1):
        _bisect_pair(anchors[i], anchors[i + 1])

    observed = sorted(
        (val for val in memo.values() if val is not None and val[1]),
        key=lambda x: x[0],
    )
    transitions: list[tuple[str, str, str, str, str]] = []
    last_pair: tuple[str, str] | None = None
    for eff, ind, cls_name in observed:
        pair = (ind, cls_name)
        if pair == last_pair:
            continue
        transitions.append((code, eff, ind, cls_name, "BaoStock query_stock_industry"))
        last_pair = pair
    return transitions


def _compute_revenue_yoy(rows_by_yq: dict[tuple[int, int], list[dict]]) -> None:
    """按严格 pub_date <= 当前报告披露日口径计算营收同比，防止事后重述泄露。"""
    for (y, q), cur_rows in rows_by_yq.items():
        prev_rows = rows_by_yq.get((y - 1, q), ())
        for row in cur_rows:
            cur_rev = row["mb_revenue_yuan"]
            if cur_rev is None:
                row["revenue_yoy_pct"] = None
                continue
            eligible = [
                pr for pr in prev_rows
                if pr["pub_date"] <= row["pub_date"] and pr["mb_revenue_yuan"] is not None and pr["mb_revenue_yuan"] > 0.0
            ]
            if not eligible:
                row["revenue_yoy_pct"] = None
                continue
            base_rev = max(eligible, key=lambda pr: pr["pub_date"])["mb_revenue_yuan"]
            row["revenue_yoy_pct"] = round((cur_rev / base_rev - 1.0) * 100.0, 6)


def enrich_research(
    path=DEFAULT_PATH,
    *,
    etfs: bool = True,
    industries: bool = True,
    financials: bool = True,
    max_items: int | None = None,
) -> dict:
    """可断点续跑地补齐 6 大核心 ETF 日线、按生效日对齐的行业变更史与按 pubDate 对齐的季报指标。"""
    if max_items is not None and (type(max_items) is not int or max_items < 1):
        raise ValueError("max_items 须为正整数")
    with _research_session(path, require_existing=True) as db:
        _setup(db)
        start, end, warmup = _require_ready(db)
        trading = {r[0] for r in db.execute("SELECT date FROM calendar")}
        now_iso = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")

        pending_etfs: list[str] = []
        if etfs:
            with db:
                db.executemany(
                    "INSERT INTO symbols(code, done) VALUES(?, 0) ON CONFLICT(code) DO NOTHING",
                    ((c,) for c in CORE_ETF_CODES),
                )
            for c in CORE_ETF_CODES:
                row = db.execute("SELECT done FROM symbols WHERE code=?", (c,)).fetchone()
                has_start = db.execute(
                    "SELECT 1 FROM bars WHERE code=? AND date>=? LIMIT 1", (c, start)
                ).fetchone()
                if row is None or int(row[0]) == 0 or has_start is None:
                    pending_etfs.append(c)

        etf_set = set(CORE_ETF_CODES)
        stock_codes = [
            r[0]
            for r in db.execute("SELECT code FROM symbols WHERE done=1 ORDER BY code").fetchall()
            if r[0] not in etf_set
        ]
        ind_done = {
            r[0]
            for r in db.execute(
                "SELECT code FROM enrichment_state WHERE scope='industry' AND through_date>=?",
                (end,),
            ).fetchall()
        }
        fin_done = {
            r[0]
            for r in db.execute(
                "SELECT code FROM enrichment_state WHERE scope='financials' AND through_date>=?",
                (end,),
            ).fetchall()
        }
        pending_ind = [c for c in stock_codes if c not in ind_done] if industries else []
        pending_fin = [c for c in stock_codes if c not in fin_done] if financials else []

        if not pending_etfs and not pending_ind and not pending_fin:
            return coverage(db)

        tasks = 0
        dirty = False
        bar_upsert = INSERT_BAR + " ON CONFLICT(date, code) DO NOTHING"
        ind_upsert = """
            INSERT INTO industries(code,effective_date,industry,classification,source) VALUES(?,?,?,?,?)
            ON CONFLICT(code,effective_date) DO UPDATE SET
                industry=excluded.industry, classification=excluded.classification, source=excluded.source
        """
        fin_upsert = """
            INSERT INTO financials(
                code,stat_date,pub_date,roe_ytd_pct,gp_margin_pct,np_margin_pct,
                net_profit_yuan,mb_revenue_yuan,revenue_yoy_pct,net_profit_yoy_pct,
                parent_profit_yoy_pct,eps_yoy_pct,equity_yoy_pct
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(code,stat_date,pub_date) DO UPDATE SET
                roe_ytd_pct=excluded.roe_ytd_pct, gp_margin_pct=excluded.gp_margin_pct,
                np_margin_pct=excluded.np_margin_pct, net_profit_yuan=excluded.net_profit_yuan,
                mb_revenue_yuan=excluded.mb_revenue_yuan, revenue_yoy_pct=excluded.revenue_yoy_pct,
                net_profit_yoy_pct=excluded.net_profit_yoy_pct, parent_profit_yoy_pct=excluded.parent_profit_yoy_pct,
                eps_yoy_pct=excluded.eps_yoy_pct, equity_yoy_pct=excluded.equity_yoy_pct
        """
        state_upsert = """
            INSERT INTO enrichment_state(code,scope,through_date,updated_at) VALUES(?,?,?,?)
            ON CONFLICT(code,scope) DO UPDATE SET
                through_date=excluded.through_date, updated_at=excluded.updated_at
        """

        try:
            with bs_source._session() as api:
                for etf_code in pending_etfs:
                    rows = list(_read_prices(api, etf_code, warmup, end, trading))
                    if not rows:
                        raise bs_source.DataUnavailable(f"未取得核心 ETF {etf_code} 在研究期内的任何行情")
                    with db:
                        db.executemany(bar_upsert, rows)
                        db.execute("UPDATE symbols SET done=1 WHERE code=?", (etf_code,))
                    dirty = True
                    tasks += 1
                    if max_items is not None and tasks >= max_items:
                        break

                if (max_items is None or tasks < max_items) and (pending_ind or pending_fin):
                    bar_bounds = {
                        r[0]: (str(r[1]), str(r[2]))
                        for r in db.execute("SELECT code, MIN(date), MAX(date) FROM bars GROUP BY code").fetchall()
                    }
                    week_anchors = sorted(
                        {warmup, *(str(r[0]) for r in db.execute("SELECT DISTINCT anchor FROM weeks ORDER BY anchor").fetchall())}
                    )
                    ipo_map = {
                        str(r[0]): str(r[1])
                        for r in db.execute("SELECT code, ipo_date FROM securities").fetchall()
                        if r[1]
                    }

                    for code in pending_ind:
                        if max_items is not None and tasks >= max_items:
                            break
                        bounds = bar_bounds.get(code)
                        if bounds is None:
                            continue
                        first_d, last_d = bounds
                        check_dates = [d for d in week_anchors if first_d <= d <= last_d]
                        if not check_dates or check_dates[0] != first_d:
                            check_dates.insert(0, first_d)
                        if check_dates[-1] != last_d:
                            check_dates.append(last_d)
                        transitions = _collect_industry_transitions(api, code, check_dates)
                        with db:
                            if transitions:
                                db.executemany(ind_upsert, transitions)
                            db.execute(state_upsert, (code, "industry", end, now_iso))
                        dirty = True
                        tasks += 1

                    if max_items is None or tasks < max_items:
                        q_start = (date.fromisoformat(warmup) - timedelta(days=400)).isoformat()
                        all_quarters = _quarter_pairs_between(q_start, end)
                        for code in pending_fin:
                            if max_items is not None and tasks >= max_items:
                                break
                            bounds = bar_bounds.get(code)
                            if bounds is None:
                                continue
                            _first_d, last_d = bounds
                            ipo_iso = ipo_map.get(code, "")
                            ipo_floor = (date.fromisoformat(ipo_iso) - timedelta(days=370)).isoformat() if ipo_iso else ""
                            rows_by_yq: dict[tuple[int, int], list[dict]] = {}
                            for y, q in all_quarters:
                                pe = _quarter_end_iso(y, q)
                                if pe > last_d or (ipo_floor and pe < ipo_floor):
                                    continue
                                rows_by_yq[(y, q)] = bs_source.fetch_quarter_financials(api, code, y, q)
                            _compute_revenue_yoy(rows_by_yq)
                            fin_tuples = [
                                tuple(item[col] for col in FINANCIAL_COLUMNS)
                                for q_rows in rows_by_yq.values()
                                for item in q_rows
                            ]
                            with db:
                                if fin_tuples:
                                    db.executemany(fin_upsert, fin_tuples)
                                db.execute(state_upsert, (code, "financials", end, now_iso))
                            dirty = True
                            tasks += 1
        finally:
            if dirty:
                with db:
                    _publish(db)
        return coverage(db)


def _quote_col(col: str) -> str:
    return f'"{col}"' if col == "end" else col


def _sqlite_has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _copy_sqlite_research_table(
    src: sqlite3.Connection,
    dst: db_backend.PgConnection,
    table: str,
    columns: tuple[str, ...],
) -> int:
    if not _sqlite_has_table(src, table):
        return 0
    src_cols = {str(r[1]) for r in src.execute(f"PRAGMA table_info({table})").fetchall()}
    eff_cols = tuple(c for c in columns if c in src_cols)
    if not eff_cols:
        return 0
    col_sql = ", ".join(_quote_col(c) for c in eff_cols)
    placeholders = ", ".join("?" for _ in eff_cols)
    sql = f"INSERT INTO research.{table}({col_sql}) VALUES({placeholders})"
    total = 0
    batch: list[tuple] = []
    for row in src.execute(f"SELECT {col_sql} FROM {table}"):
        batch.append(tuple(row))
        if len(batch) >= 2000:
            dst.executemany(sql, batch)
            total += len(batch)
            batch.clear()
    if batch:
        dst.executemany(sql, batch)
        total += len(batch)
    return total


def sync_sqlite_research_to_pg(source_sqlite: Path, pg_target: str) -> dict:
    """将已就绪的本地 SQLite 研究库在单一 PostgreSQL 事务内原子替换同步至 research.* 并核对版本指纹。"""
    src_path = Path(source_sqlite).expanduser().resolve()
    if not src_path.is_file():
        raise ValueError(f"未找到源研究库文件：{src_path}")
    if not db_backend.is_postgres_target(pg_target):
        raise ValueError("目标必须是 PostgreSQL 连接")
    ro_uri = src_path.as_uri() + ("?mode=ro&immutable=1" if not Path(str(src_path) + "-wal").exists() else "?mode=ro")
    with closing(sqlite3.connect(ro_uri, uri=True, timeout=30)) as rsrc:
        rsrc.row_factory = sqlite3.Row
        src_cov = coverage(rsrc)
        if src_cov.get("status") != "ready":
            raise ValueError("源 SQLite 研究库尚未就绪，拒绝同步至 PostgreSQL")
        with db_backend.advisory_lock(pg_target, db_backend.RESEARCH_LOCK_KEY, non_blocking=False):
            with closing(db_backend.connect(pg_target, research=True)) as pg:
                db_backend.init_pg_research(pg)
                bar_col_sql = ", ".join(COLUMNS)
                with db_backend.transaction(pg):
                    pg.execute(
                        "TRUNCATE TABLE research.bars, research.build_state, research.extension, "
                        "research.quality, research.span, research.calendar, research.weeks, "
                        "research.members, research.symbols, research.securities, research.gap_notes, "
                        "research.revision_notes, research.industries, research.financials, "
                        "research.enrichment_state RESTART IDENTITY"
                    )
                    with pg._conn.cursor() as cur:
                        with cur.copy(f"COPY research.bars({bar_col_sql}) FROM STDIN") as copy:
                            for row in rsrc.execute(f"SELECT {bar_col_sql} FROM bars"):
                                copy.write_row(tuple(row))
                    for table, cols, _conflict in RESEARCH_SYNC_TABLES:
                        _copy_sqlite_research_table(rsrc, pg, table, cols)
                    max_rev_id = pg.execute("SELECT MAX(id) FROM research.revision_notes").fetchone()[0]
                    if max_rev_id is None:
                        pg.execute("SELECT setval(pg_get_serial_sequence('research.revision_notes', 'id'), 1, false)")
                    else:
                        pg.execute("SELECT setval(pg_get_serial_sequence('research.revision_notes', 'id'), ?, true)", (int(max_rev_id),))

    with closing(open_research(pg_target)) as pg_res:
        pg_cov = coverage(pg_res)
    if (
        pg_cov.get("status") != "ready"
        or pg_cov.get("rows") != src_cov.get("rows")
        or pg_cov.get("revision") != src_cov.get("revision")
    ):
        raise RuntimeError(
            f"PostgreSQL 研究库同步校验失败：source=({src_cov.get('rows')},{src_cov.get('revision')}) "
            f"pg=({pg_cov.get('rows')},{pg_cov.get('revision')})"
        )
    return {
        "status": "ready",
        "start": pg_cov.get("start"),
        "end": pg_cov.get("end"),
        "rows": pg_cov.get("rows"),
        "revision": pg_cov.get("revision"),
        "core_etfs_ready": pg_cov.get("core_etfs_ready"),
        "industry_symbols": pg_cov.get("industry_symbols"),
        "financial_symbols": pg_cov.get("financial_symbols"),
        "financial_rows": pg_cov.get("financial_rows"),
    }

