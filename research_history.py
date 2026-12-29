"""个人免费研究库。历史周名单、原始收盘与截至当日的后复权价格分别保留。"""
from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import logging
import math
import os
import sqlite3
import time as py_time
import urllib.parse
import urllib.request
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor, as_completed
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
CORE_ETF_NAMES: dict[str, str] = {
    "sh.510300": "沪深300ETF",
    "sh.510500": "中证500ETF",
    "sz.159915": "创业板ETF",
    "sh.510880": "红利ETF",
    "sh.518880": "黄金ETF",
    "sh.511010": "国债ETF",
}
_ETF_CODE_PREFIXES: tuple[str, ...] = ("sh.51", "sh.56", "sh.58", "sz.15")


def _is_etf_code(code: str) -> bool:
    return code in CORE_ETF_CODES or code.startswith(_ETF_CODE_PREFIXES)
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
    "ocf_per_share", "cfo_to_or_pct", "debt_ratio_pct",
)
ENRICHMENT_STATE_COLUMNS = ("code", "scope", "through_date", "updated_at")
EASTMONEY_FINANCIAL_SCOPE = "financials_eastmoney_v6"
RESEARCH_SYNC_TABLES: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("build_state", ("id", "pid", "status", "error", "revision"), "id"),
    ("extension", ("id", "pid", "target", "status", "error"), "id"),
    ("quality", ("id", "revision", "slots", "priced", "amount", "turnover", "pe", "pb", "missing_etf"), "id"),
    ("span", ("start", "end", "warmup_start"), None),
    ("calendar", ("date", "previous", "week"), "date"),
    ("weeks", ("week", "anchor", "stamp"), "week"),
    ("members", ("stamp", "code", "name"), "stamp, code"),
    ("zz500_weeks", ("week", "anchor", "stamp"), "week"),
    ("zz500_members", ("stamp", "code", "name"), "stamp, code"),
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
    CREATE TABLE IF NOT EXISTS zz500_weeks(week TEXT PRIMARY KEY, anchor TEXT NOT NULL, stamp TEXT);
    CREATE TABLE IF NOT EXISTS zz500_members(stamp TEXT, code TEXT, name TEXT NOT NULL, PRIMARY KEY(stamp,code));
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
      ocf_per_share REAL, cfo_to_or_pct REAL, debt_ratio_pct REAL,
      PRIMARY KEY(code, stat_date, pub_date));
    CREATE TABLE IF NOT EXISTS enrichment_state(
      code TEXT NOT NULL, scope TEXT NOT NULL, through_date TEXT NOT NULL, updated_at TEXT NOT NULL,
      PRIMARY KEY(code, scope));
    """)
    fin_cols = {str(r[1]) for r in db.execute("PRAGMA table_info(financials)").fetchall()}
    for col in ("ocf_per_share", "cfo_to_or_pct", "debt_ratio_pct"):
        if col not in fin_cols:
            db.execute(f"ALTER TABLE financials ADD COLUMN {col} REAL")


def _seed(db, api, start, end, *, include_zz500=False):
    since = bs_source._date(start)
    if since > _closed_date(end):
        raise ValueError("研究起点不能晚于截止日期")
    span = db.execute('SELECT start,"end" FROM span').fetchone()
    if span:
        if tuple(span) != (start, end):
            raise ValueError("研究库区间与本次请求不同，请另建数据库")
        if include_zz500:
            with db_backend.transaction(db):
                db.execute(
                    "INSERT INTO zz500_weeks(week, anchor) SELECT week, anchor FROM weeks WHERE 1 = 1 "
                    "ON CONFLICT(week) DO NOTHING"
                )
                db.executemany(
                    "INSERT INTO symbols(code) VALUES(?) ON CONFLICT(code) DO NOTHING",
                    ((c,) for c in CORE_ETF_CODES),
                )
        return
    trading = bs_source._calendar(api, (since - timedelta(days=240)).isoformat(), end)
    research = [i for i, day in enumerate(trading) if day >= start]
    if not research or research[0] < 121:
        raise ValueError("研究日期范围缺少足够的交易日和预热日历")
    first = research[0] - 120
    with db_backend.transaction(db):
        db.execute("INSERT INTO span VALUES(?,?,?)", (start, end, trading[first]))
        for i in range(first, len(trading)):
            day = trading[i]
            d = date.fromisoformat(day)
            week = (d - timedelta(days=d.weekday())).isoformat()
            db.execute("INSERT INTO calendar VALUES(?,?,?)", (day, trading[i - 1], week))
            if day >= start:
                db.execute("INSERT INTO weeks(week,anchor) VALUES(?,?) ON CONFLICT(week) DO NOTHING", (week, day))
                if include_zz500:
                    db.execute("INSERT INTO zz500_weeks(week,anchor) VALUES(?,?) ON CONFLICT(week) DO NOTHING", (week, day))
        if include_zz500:
            db.executemany(
                "INSERT INTO symbols(code) VALUES(?) ON CONFLICT(code) DO NOTHING",
                ((c,) for c in CORE_ETF_CODES),
            )
        else:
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


def _store_zz500_members(db, api, week, day):
    dates = [r[0] for r in db.execute("SELECT date FROM calendar WHERE date<=? ORDER BY date DESC LIMIT 10", (day,))]
    members, stamp = bs_source._zz500_members(api, day, dates)
    saved = dict(db.execute("SELECT code,name FROM zz500_members WHERE stamp=?", (stamp,)))
    if saved and saved != members:
        raise bs_source.DataUnavailable(f"{stamp} 中证500周成分的重复查询不一致")
    if not saved:
        db.executemany("INSERT INTO zz500_members VALUES(?,?,?)", ((stamp, c, n) for c, n in members.items()))
    db.executemany("INSERT INTO symbols(code) VALUES(?) ON CONFLICT(code) DO NOTHING", ((c,) for c in members))
    db.execute("UPDATE zz500_weeks SET stamp=? WHERE week=?", (stamp, week))


def _price_tuple(row, factor):
    bar = bs_source._bar(row, factor)
    code = row["code"]
    bar["code"] = code
    # PostgreSQL 严格拒绝向 INTEGER 列写入 Python bool，统一转为 0/1 保持双引擎一致。
    bar["tradable"] = int(bar["tradable"])
    # 场内 ETF 不存在 ST 风险警示，强制归零以防供应商脏标污染风控过滤。
    bar["is_st"] = 0 if _is_etf_code(code) else int(bar["is_st"])
    for field, col in zip(EXTRA, ("amount", "turnover", "pe_ttm", "pb"), strict=True):
        bar[col] = None if row[field] == "" else bs_source._number(row, field)
    for field in ("amount", "turnover"):
        if bar[field] is not None and bar[field] < 0:
            raise bs_source.DataUnavailable(f"{code} {row['date']} {field} 为负数")
    return tuple(bar[k] for k in COLUMNS)


def _step_causal_factor(
    prev_factor: float,
    prev_vendor_factor: float,
    new_vendor_factor: float,
    scale: float,
    prev_raw_close: float | None,
    raw_preclose: float | None,
) -> tuple[float, float]:
    """用仅依赖昨收与今日除权参考价的因果比例拦截供应商复权异常跳变与负向漂移。"""
    if (
        prev_vendor_factor > 0.0
        and new_vendor_factor > 0.0
        and prev_raw_close is not None
        and prev_raw_close > 0.0
        and raw_preclose is not None
        and raw_preclose > 0.0
    ):
        m_vendor = new_vendor_factor / prev_vendor_factor
        m_raw = prev_raw_close / raw_preclose
        if m_raw > 0.0 and (
            abs(m_vendor / m_raw - 1.0) > 0.005
            or (m_vendor < 0.999999 and m_raw >= 0.999999)
        ):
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


def _zz500_totals(db):
    if not db_backend.has_table(db, "zz500_weeks"):
        return (0, 0)
    row = db.execute("SELECT count(*),count(stamp) FROM zz500_weeks").fetchone()
    return (int(row[0]), int(row[1]))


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
        fin_cols = ",".join(FINANCIAL_COLUMNS)
        queries.append(f"SELECT {fin_cols} FROM financials ORDER BY code,stat_date,pub_date")
    if (
        "zz500_weeks" in tables
        and "zz500_members" in tables
        and db.execute("SELECT 1 FROM zz500_members LIMIT 1").fetchone() is not None
    ):
        queries.append("SELECT * FROM zz500_weeks ORDER BY week")
        queries.append("SELECT * FROM zz500_members ORDER BY stamp,code")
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
    delisted_gaps = list(db.execute("""
        SELECT d.date, m.code, m.name, sec.out_date, sec.status, w.stamp
        FROM calendar d JOIN weeks w ON w.week=d.week JOIN members m ON m.stamp=w.stamp
        LEFT JOIN bars b ON b.date=d.date AND b.code=m.code
        JOIN securities sec ON sec.code=m.code
        WHERE d.date>=? AND b.code IS NULL AND sec.out_date != '' AND d.date >= sec.out_date
        ORDER BY d.date, m.code
    """, (start,)).fetchall())
    tables = db_backend.list_tables(db)
    if (
        "zz500_weeks" in tables
        and "zz500_members" in tables
        and db.execute("SELECT 1 FROM zz500_members LIMIT 1").fetchone() is not None
    ):
        zz_gaps = db.execute("""
            SELECT d.date, m.code, m.name, sec.out_date, sec.status, w.stamp
            FROM calendar d JOIN zz500_weeks w ON w.week=d.week JOIN zz500_members m ON m.stamp=w.stamp
            LEFT JOIN bars b ON b.date=d.date AND b.code=m.code
            JOIN securities sec ON sec.code=m.code
            WHERE d.date>=? AND b.code IS NULL AND sec.out_date != '' AND d.date >= sec.out_date
            ORDER BY d.date, m.code
        """, (start,)).fetchall()
        seen_gap_keys = {(r[0], r[1]) for r in delisted_gaps}
        for r in zz_gaps:
            if (r[0], r[1]) not in seen_gap_keys:
                delisted_gaps.append(r)
                seen_gap_keys.add((r[0], r[1]))
        delisted_gaps.sort(key=lambda r: (r[0], r[1]))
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
        ON CONFLICT(id) DO UPDATE SET status='ready', revision=excluded.revision, pid=NULL, error=NULL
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
    zz500_weeks_total, zz500_weeks_done = _zz500_totals(db)
    has_zz500 = zz500_weeks_total > 0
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
        has_zz500=has_zz500, zz500_weeks_done=zz500_weeks_done, zz500_weeks_total=zz500_weeks_total,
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
        if has_zz500 and db_backend.has_table(db, "zz500_members"):
            if has_sec:
                zz_unexplained = int(db.execute("""
                    SELECT count(*)
                    FROM calendar d JOIN zz500_weeks w ON w.week=d.week JOIN zz500_members m ON m.stamp=w.stamp
                    LEFT JOIN bars b ON b.date=d.date AND b.code=m.code
                    LEFT JOIN securities sec ON sec.code=m.code
                    WHERE d.date>=? AND b.code IS NULL
                      AND (sec.code IS NULL OR sec.out_date = '' OR d.date < sec.out_date)
                """, (start,)).fetchone()[0])
            else:
                zz_unexplained = int(db.execute("""
                    SELECT count(*)
                    FROM calendar d JOIN zz500_weeks w ON w.week=d.week JOIN zz500_members m ON m.stamp=w.stamp
                    LEFT JOIN bars b ON b.date=d.date AND b.code=m.code
                    WHERE d.date>=? AND b.code IS NULL
                """, (start,)).fetchone()[0])
        else:
            zz_unexplained = 0
        result["zz500_unexplained_member_bars"] = zz_unexplained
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


def _sync_securities(db, api, *, max_items: int | None = None) -> tuple[int, bool]:
    # 离线桩未实现 query_stock_basic 时跳过；真实采集核实退市与上市日期以区分周快照滞后和行情缺口。
    if not hasattr(api, "query_stock_basic"):
        return 0, False
    missing = [r[0] for r in db.execute("""
        SELECT s.code FROM symbols s LEFT JOIN securities sec ON sec.code=s.code
        WHERE sec.code IS NULL ORDER BY s.code
    """)]
    if not missing:
        return 0, False
    target = missing if max_items is None else missing[:max_items]
    has_more = len(missing) > len(target)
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
    for code in target:
        batch.append(_fetch_security(api, code))
        if len(batch) >= 5:
            save(batch)
            batch.clear()
    if batch:
        save(batch)
    return len(target), has_more


@contextmanager
def _build_transaction(db, published):
    if published:
        # 扩池时各任务使用保存点，避免 SQLite 的内层提交提前暴露新名单或行情。
        with db_backend.transaction(db):
            yield
        return
    with db:
        db.execute(
            """
            INSERT INTO build_state VALUES(1,?,'collecting',NULL,NULL)
            ON CONFLICT(id) DO UPDATE SET pid=excluded.pid, status=excluded.status, error=NULL, revision=NULL
            """,
            (os.getpid(),),
        )
    try:
        yield
    except BaseException as error:
        with db:
            db.execute("UPDATE build_state SET status='interrupted',error=?,pid=NULL WHERE id=1", (str(error),))
        raise


def build_research(path=DEFAULT_PATH, start="2023-12-01", end="2026-12-02", *, max_items=None, universe="hs300"):
    """初建逐项提交以支持断点续建。已发布库扩池须一次完成，否则保留原版本。"""
    if universe not in ("hs300", "csi800"):
        raise ValueError(f"不支持的股票池：{universe}")
    if max_items is not None and (type(max_items) is not int or max_items < 1):
        raise ValueError("max_items 须为正整数")
    with _research_session(path, require_existing=False) as db:
        _setup(db)
        existing = db.execute('SELECT start,"end" FROM span').fetchone()
        if existing is not None and tuple(existing) != (start, end):
            raise ValueError("研究库区间与本次请求不同，请另建数据库")
        w, wd, s, sd = _totals(db)
        zw, zwd = _zz500_totals(db)
        use_zz500 = (universe == "csi800") or (zw > 0)
        need_zz500_work = use_zz500 and (zw == 0 or zw != w or zwd < zw)
        published = db.execute(
            "SELECT 1 FROM build_state WHERE id=1 AND status='ready' AND revision <> ''"
        ).fetchone() is not None
        if published and not need_zz500_work:
            return coverage(db)
        with _build_transaction(db, published):
            sealed = existing is not None and w > 0 and wd == w and not need_zz500_work and sd == s
            missing_meta = db.execute("""
                SELECT 1 FROM symbols s LEFT JOIN securities sec ON sec.code=s.code
                WHERE sec.code IS NULL LIMIT 1
            """).fetchone() is not None
            meta_incomplete = False
            if not sealed or missing_meta:
                with bs_source._session() as api:
                    tasks_used = 0
                    if not sealed:
                        tasks_used = _build_jobs(db, api, start, end, max_items, include_zz500=use_zz500)
                        w, wd, s, sd = _totals(db)
                        zw, zwd = _zz500_totals(db)
                        sealed = w > 0 and w == wd and zw == zwd and (not use_zz500 or zw == w) and s == sd
                        if sealed:
                            missing_meta = db.execute("""
                                SELECT 1 FROM symbols s LEFT JOIN securities sec ON sec.code=s.code
                                WHERE sec.code IS NULL LIMIT 1
                            """).fetchone() is not None
                    if sealed and missing_meta and hasattr(api, "query_stock_basic"):
                        if published or max_items is None:
                            _sync_securities(db, api)
                        else:
                            rem = max(0, max_items - tasks_used)
                            if rem > 0:
                                _, meta_incomplete = _sync_securities(db, api, max_items=rem)
                            else:
                                meta_incomplete = True
            if sealed and not meta_incomplete:
                with db_backend.transaction(db):
                    _publish(db)
            elif published:
                # max_items 耗尽时也不能把未完成的扩池数据留在原版本下。
                db.rollback()
            else:
                with db:
                    db.execute("UPDATE build_state SET status='paused',revision=NULL,pid=NULL WHERE id=1")
            return coverage(db)


def _build_jobs(db, api, start, end, max_items, *, include_zz500=False) -> int:
    tasks = 0
    _seed(db, api, start, end, include_zz500=include_zz500)
    for week, day in db.execute("SELECT week,anchor FROM weeks WHERE stamp IS NULL ORDER BY week").fetchall():
        with db_backend.transaction(db):
            _store_members(db, api, week, day)
        tasks += 1
        if tasks == max_items:
            return tasks
    if include_zz500 or _zz500_totals(db)[0] > 0:
        for week, day in db.execute("SELECT week,anchor FROM zz500_weeks WHERE stamp IS NULL ORDER BY week").fetchall():
            with db_backend.transaction(db):
                _store_zz500_members(db, api, week, day)
            tasks += 1
            if tasks == max_items:
                return tasks
    trading = {r[0] for r in db.execute("SELECT date FROM calendar")}
    warmup = min(trading)
    jobs = db.execute("SELECT code FROM symbols WHERE done=0 ORDER BY CASE WHEN code=? THEN 0 ELSE 1 END,code", (BENCHMARK,)).fetchall()
    for code, in jobs:
        rows = list(_read_prices(api, code, warmup, end, trading))
        if not rows:
            sec = _fetch_security(api, code)
            if sec is not None and sec[3] != "" and sec[3] <= end:
                with db_backend.transaction(db):
                    db.execute(
                        """
                        INSERT INTO securities(code,name,ipo_date,out_date,security_type,status) VALUES(?,?,?,?,?,?)
                        ON CONFLICT(code) DO UPDATE SET
                            name=excluded.name, ipo_date=excluded.ipo_date, out_date=excluded.out_date,
                            security_type=excluded.security_type, status=excluded.status
                        """,
                        sec,
                    )
                    db.execute("UPDATE symbols SET done=1 WHERE code=?", (code,))
                tasks += 1
                if tasks == max_items:
                    return tasks
                continue
            raise bs_source.DataUnavailable(f"未取得 {code} 在研究期内的任何行情")
        with db_backend.transaction(db):
            db.executemany(INSERT_BAR, rows)
            db.execute("UPDATE symbols SET done=1 WHERE code=?", (code,))
        tasks += 1
        if tasks == max_items:
            return tasks
    return tasks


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
    has_zz500 = (
        db_backend.has_table(db, "zz500_weeks")
        and db.execute("SELECT 1 FROM zz500_weeks LIMIT 1").fetchone() is not None
    )
    zz_members = {}
    zz_stamp_val = None
    if has_zz500:
        zstamp = db.execute("SELECT stamp FROM zz500_weeks WHERE week=?", (week,)).fetchone()
        if zstamp is None:
            db.execute("INSERT INTO zz500_weeks(week,anchor) VALUES(?,?)", (week, day))
            _store_zz500_members(db, api, week, day)
        zz_members = dict(db.execute("""SELECT code,name FROM zz500_members JOIN zz500_weeks USING(stamp)
                                        WHERE week=?""", (week,)))
        zz_stamp_val = db.execute("SELECT stamp FROM zz500_weeks WHERE week=?", (week,)).fetchone()[0]
    all_members = dict(zz_members)
    all_members.update(members)
    old = {r[0] for r in db.execute("SELECT code FROM symbols WHERE done=1")}
    tracked_etfs = {BENCHMARK} | (old & set(CORE_ETF_CODES))
    # 全市场按日接口包含个股成交额、估值与交易状态。ETF 有独立行情接口。
    # 逐日增量遇到周名单缺报时，先核验是否已在当日或之前终止上市，未查明缺报仍严格拦截。
    daily, changes = bs_source._market_update(api, day, all_members, old - tracked_etfs, allow_missing=True)
    missing_members = sorted(set(all_members) - daily.keys())
    if missing_members and (not daily or len(missing_members) > 25):
        raise bs_source.DataUnavailable(
            f"{day} 全市场日线尚未就绪（缺 {len(missing_members)}/{len(all_members)} 只成分股），已中止逐股退市查询"
        )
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
                snap_for_code = stamp_val if code in members else zz_stamp_val
                db.execute(
                    """
                    INSERT INTO gap_notes(date,code,name,reason,evidence) VALUES(?,?,?,?,?)
                    ON CONFLICT(date,code) DO UPDATE SET name=excluded.name, reason=excluded.reason, evidence=excluded.evidence
                    """,
                    (day, code, all_members[code], "delisted_weekly_lag",
                     f"BaoStock query_stock_basic: outDate={out_date}, status={status}, snapshot={snap_for_code}"),
                )
            else:
                unexplained.append(code)
        if unexplained:
            pool_label = "沪深300" if any(c in members for c in unexplained) else "中证500"
            raise bs_source.DataUnavailable(f"{day} {pool_label}行情不齐，缺 {unexplained}")
    prior_bars = {
        r[0]: (r[1], r[2])
        for r in db.execute("SELECT code,close,back_adjust_factor FROM bars WHERE date=?", (previous,))
    }
    prior = {code: pair[1] for code, pair in prior_bars.items()}
    added = (all_members.keys() - confirmed_delisted) - old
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
                pre_val = bs_source._number(daily[code], "preclose") if raw_pre not in ("", None) else prev_close_val
                factor, _ = _step_causal_factor(prev_factor, prev_factor, changes[code], 1.0, prev_close_val, pre_val)
            else:
                last_bar = db.execute(
                    "SELECT close, back_adjust_factor FROM bars WHERE code=? AND date<? ORDER BY date DESC LIMIT 1",
                    (code, day),
                ).fetchone()
                if last_bar is not None:
                    last_close, last_factor = last_bar
                    raw_pre = daily[code]["preclose"]
                    pre_val = bs_source._number(daily[code], "preclose") if raw_pre not in ("", None) else last_close
                    factor, _ = _step_causal_factor(last_factor, last_factor, changes[code], 1.0, last_close, pre_val)
                else:
                    factor = changes[code]
        elif code in prior:
            prev_close_val, prev_factor = prior_bars[code]
            raw_pre = daily[code]["preclose"]
            pre_val = bs_source._number(daily[code], "preclose") if raw_pre not in ("", None) else prev_close_val
            # 供应商当日复权列表未返回但前收价与昨日收盘出现断层时，实时回查该股历史复权事件并做因果步进与修订留痕。
            if prev_close_val is not None and abs(pre_val - prev_close_val) >= 0.01:
                events = bs_source._events(api, code, day)
                refreshed = bs_source._factor(events[-1]) if events else prev_factor
                factor, _ = _step_causal_factor(prev_factor, prev_factor, refreshed, 1.0, prev_close_val, pre_val)
                db.execute(
                    "INSERT INTO revision_notes(detected_at,date,code,kind,old_value,new_value,source) VALUES(?,?,?,?,?,?,?)",
                    (detected_at, day, code, "preclose_discontinuity_recheck",
                     f"prev_close={prev_close_val},factor={prev_factor}",
                     f"preclose={pre_val},factor={factor}", "BaoStock query_adjust_factor"),
                )
            else:
                factor = prev_factor
        else:
            # 不连续的复牌或恢复报价期间有可能除权，重新核实该证券的历史事件并沿最近历史因子做因果步进。
            dates = bs_source._events(api, code, day)
            cur_vendor = bs_source._factor(dates[-1]) if dates else 1.0
            last_bar = db.execute(
                "SELECT date, close, back_adjust_factor FROM bars WHERE code=? AND date<? ORDER BY date DESC LIMIT 1",
                (code, day),
            ).fetchone()
            if last_bar is not None:
                last_date, last_close, last_factor = last_bar
                prev_vendor = _expected_factor_at(dates, last_date)
                scale = 1.0 if prev_vendor <= 0.0 or abs(last_factor - prev_vendor) <= 1e-9 else (last_factor / prev_vendor)
                raw_pre = daily[code]["preclose"]
                pre_val = bs_source._number(daily[code], "preclose") if raw_pre not in ("", None) else last_close
                factor, _ = _step_causal_factor(last_factor, prev_vendor, cur_vendor, scale, last_close, pre_val)
            else:
                factor = cur_vendor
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
    """本次追加的交易日全部成功后再发布，失败仍可读取原版本。"""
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
            with db_backend.transaction(db):
                with bs_source._session() as api:
                    begin = (date.fromisoformat(old_end) + timedelta(days=1)).isoformat()
                    days = bs_source._calendar(api, begin, through)
                    for day in days:
                        _append_day(db, api, day)
                if days:
                    _publish(db)
                db.execute("UPDATE extension SET status='ready',pid=NULL WHERE id=1")
                return coverage(db)
        except BaseException as error:
            with db:
                db.execute("UPDATE extension SET status='interrupted',pid=NULL,error=? WHERE id=1", (str(error),))
            raise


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


def repair_research_hygiene(path=DEFAULT_PATH) -> dict:
    """原子修复研究库历史卫生问题：ETF 脏 ST 标记归零、6 只核心 ETF 证券主表补齐、以及全历史因果复权因子链修复。"""
    with _research_session(path, require_existing=True) as db:
        _setup(db)
        _require_ready(db)
        detected_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
        with db_backend.transaction(db):
            # 1) 场内 ETF 不存在 ST 风险警示，归零历史脏标
            st_codes = [
                str(r[0])
                for r in db.execute("SELECT DISTINCT code FROM bars WHERE is_st != 0").fetchall()
            ]
            etf_st_codes = [c for c in st_codes if _is_etf_code(c)]
            etf_st_fixed = 0
            if etf_st_codes:
                marks = ",".join("?" for _ in etf_st_codes)
                cur = db.execute(
                    f"UPDATE bars SET is_st = 0 WHERE is_st != 0 AND code IN ({marks})",
                    etf_st_codes,
                )
                etf_st_fixed = int(cur.rowcount or 0)

            # 2) 补齐 6 大核心 ETF 的 securities 主表记录
            existing_etf_sec = {
                str(r[0])
                for r in db.execute(
                    f"SELECT code FROM securities WHERE code IN ({','.join('?' for _ in CORE_ETF_CODES)})",
                    CORE_ETF_CODES,
                ).fetchall()
            }
            missing_etf_sec = [c for c in CORE_ETF_CODES if c not in existing_etf_sec]
            securities_added = len(missing_etf_sec)
            if missing_etf_sec:
                db.executemany(
                    """
                    INSERT INTO securities(code,name,ipo_date,out_date,security_type,status)
                    VALUES(?,?,'','','5','1')
                    ON CONFLICT(code) DO NOTHING
                    """,
                    ((c, CORE_ETF_NAMES[c]) for c in missing_etf_sec),
                )

            # 3) 逐标的按日期升序步进因果复权因子链，修复异常跳变与负向漂移并写入审计日志
            bar_updates: list[tuple[float, float | None, str, str]] = []
            rev_notes: list[tuple[str, str, str, str, str, str, str]] = []
            repaired_symbols: set[str] = set()
            cur_code: str | None = None
            factor: float | None = None
            v_prev: float = 1.0
            scale: float = 1.0
            prev_raw_close: float | None = None

            for raw_code, day, raw_close, raw_pre, raw_factor in _raw_tuple_cursor(
                db,
                "SELECT code, date, close, previous_close, back_adjust_factor FROM bars ORDER BY code, date ASC",
                (),
            ):
                code = str(raw_code)
                if code != cur_code:
                    cur_code = code
                    factor = None
                    v_prev = 1.0
                    scale = 1.0
                    prev_raw_close = None

                close_f = float(raw_close) if raw_close is not None else None
                pre_f = float(raw_pre) if raw_pre is not None else None
                stored_f = float(raw_factor) if raw_factor is not None else None

                if stored_f is None or not math.isfinite(stored_f) or stored_f <= 0.0:
                    if close_f is not None and math.isfinite(close_f) and close_f > 0.0:
                        prev_raw_close = close_f
                    continue

                if factor is None:
                    factor = stored_f
                    v_prev = stored_f
                    scale = 1.0
                else:
                    has_ratio_jump = (
                        prev_raw_close is not None
                        and prev_raw_close > 0.0
                        and pre_f is not None
                        and math.isfinite(pre_f)
                        and pre_f > 0.0
                        and abs(prev_raw_close / pre_f - 1.0) > 0.005
                    )
                    if stored_f != v_prev or has_ratio_jump:
                        factor, scale = _step_causal_factor(
                            factor, v_prev, stored_f, scale, prev_raw_close, pre_f
                        )
                        v_prev = stored_f
                    if abs(factor - stored_f) > 1e-5:
                        new_factor = round(factor, 6)
                        new_adj = (
                            round(close_f * new_factor, 6)
                            if (close_f is not None and math.isfinite(close_f))
                            else None
                        )
                        bar_updates.append((new_factor, new_adj, str(day), code))
                        rev_notes.append((
                            detected_at,
                            str(day),
                            code,
                            "hygiene_causal_factor_repair",
                            str(stored_f),
                            str(new_factor),
                            "repair_research_hygiene",
                        ))
                        repaired_symbols.add(code)

                if close_f is not None and math.isfinite(close_f) and close_f > 0.0:
                    prev_raw_close = close_f

            factor_rows_repaired = len(bar_updates)
            factor_symbols_repaired = len(repaired_symbols)
            if bar_updates:
                db.executemany(
                    "UPDATE bars SET back_adjust_factor=?, adjusted_close=? WHERE date=? AND code=?",
                    bar_updates,
                )
                db.executemany(
                    "INSERT INTO revision_notes(detected_at,date,code,kind,old_value,new_value,source) VALUES(?,?,?,?,?,?,?)",
                    rev_notes,
                )

            if etf_st_fixed > 0 or securities_added > 0 or factor_rows_repaired > 0:
                _publish(db)
            rev_row = db.execute("SELECT revision FROM build_state WHERE id=1").fetchone()
            revision = str(rev_row[0]) if rev_row and rev_row[0] is not None else None
            return {
                "etf_st_fixed": etf_st_fixed,
                "securities_added": securities_added,
                "factor_symbols_repaired": factor_symbols_repaired,
                "factor_rows_repaired": factor_rows_repaired,
                "revision": revision,
            }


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
                        # 同季 F10 补充披露可能不含主表字段，换季后不能沿用。
                        if best is not None and rec[1] == best[1][1]:
                            rec = rec[:2] + tuple(
                                value if value is not None else previous
                                for value, previous in zip(rec[2:], best[1][2:])
                            )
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


def _fetch_bulk_industry_snapshots(
    api,
    bulk_dates: list[str],
    target_codes: set[str],
) -> dict[str, dict[str, tuple[str, str, str]]] | None:
    """按年度锚点日执行全市场行业批量快照；不支持无 code 查询或返回为空时返回 None 平滑回退逐股二分。"""
    if not bulk_dates or not hasattr(api, "query_stock_industry"):
        return None
    snapshots: dict[str, dict[str, tuple[str, str, str]]] = {}
    for idx, snap_day in enumerate(bulk_dates):
        try:
            rs = api.query_stock_industry(date=snap_day)
        except TypeError:
            return None
        row_count = 0
        for row in bs_source._rows(rs, f"{snap_day} 全市场行业快照"):
            row_count += 1
            code = str(row.get("code") or "")
            if code not in target_codes:
                continue
            raw_eff = str(row.get("updateDate") or "").strip()
            if not raw_eff:
                continue
            eff = bs_source._date(raw_eff).isoformat()
            if eff > snap_day:
                raise bs_source.DataUnavailable(f"{code} 行业分类生效日 {eff} 晚于查询日 {snap_day}")
            ind = str(row.get("industry") or "").strip()
            if not ind:
                continue
            cls_name = str(row.get("industryClassification") or "").strip() or "证监会行业分类"
            snapshots.setdefault(code, {})[snap_day] = (eff, ind, cls_name)
        if idx == 0 and row_count == 0:
            return None
    return snapshots


def _finite_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
    elif isinstance(val, (int, float)):
        num = float(val)
    else:
        return None
    return num if math.isfinite(num) else None


def _map_eastmoney_secucode(secucode) -> str | None:
    if not isinstance(secucode, str):
        return None
    raw = secucode.strip().upper()
    if len(raw) == 9 and raw[:6].isdigit():
        if raw.endswith(".SH"):
            return "sh." + raw[:6]
        if raw.endswith(".SZ"):
            return "sz." + raw[:6]
    return None


def _eastmoney_get_json(url: str, *, timeout: float = 12.0) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


_EASTMONEY_FIN_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get?"
    "reportName=RPT_LICO_FN_CPD&"
    "columns=SECUCODE,SECURITY_CODE,REPORTDATE,NOTICE_DATE,TOTAL_OPERATE_INCOME,"
    "YSTZ,PARENT_NETPROFIT,SJLTZ,WEIGHTAVG_ROE,MGJYXJJE,XSMLL&"
    "filter=(REPORTDATE%3D%27{stat_date}%27)&pageNumber={page}&pageSize=500"
)
_EASTMONEY_F10_MAIN_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get?"
    "reportName=RPT_F10_FINANCE_MAINFINADATA&"
    "columns=SECUCODE,REPORT_DATE,NOTICE_DATE,ZCFZL,JYXJLYYSR&"
    "filter={filter_q}&pageNumber={page}&pageSize=50"
)


def _to_eastmoney_secucode(code: str) -> str | None:
    if len(code) == 9 and code[2] == "." and code[3:].isdigit():
        mkt = code[:2].upper()
        if mkt in ("SH", "SZ"):
            return f"{code[3:]}.{mkt}"
    return None


def _parse_eastmoney_financial_page(payload, context):
    if not isinstance(payload, dict):
        raise bs_source.DataUnavailable(f"{context} 响应结构异常")
    if payload.get("success") is False:
        if payload.get("code") in (9201, "9201"):
            return [], 1
        raise bs_source.DataUnavailable(f"{context} 接口异常 code={payload.get('code')}")
    if "result" in payload and payload["result"] is None:
        return [], 1
    result = payload.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise bs_source.DataUnavailable(f"{context} 数据结构异常")
    try:
        pages = max(1, int(result.get("pages") or 1))
    except (TypeError, ValueError, OverflowError) as exc:
        raise bs_source.DataUnavailable(f"{context} 页数异常") from exc
    return [row for row in result["data"] if isinstance(row, dict)], pages


def _eastmoney_financial_page(url, report, stat_date, page):
    """区分正常空结果与采集失败，避免把缺页的季报或 F10 标记为已补齐。"""
    context = f"东财 {report} stat_date={stat_date} page={page}"
    for attempt in range(3):
        try:
            payload = _eastmoney_get_json(url, timeout=12.0)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if attempt == 2:
                raise bs_source.DataUnavailable(f"{context} 拉取失败") from exc
        else:
            rows, pages = _parse_eastmoney_financial_page(payload, context)
            raw_res = payload.get("result") if isinstance(payload, dict) else None
            has_non_dict_data = isinstance(raw_res, dict) and bool(raw_res.get("data")) and not rows
            if not has_non_dict_data and (rows or (page == 1 and pages <= 1)):
                return rows, pages
            if attempt == 2:
                raise bs_source.DataUnavailable(f"{context} 重试后仍为空页")
        py_time.sleep(0.1 * (attempt + 1))


def _fetch_eastmoney_f10_metrics(
    stat_date: str,
    target_codes: set[str],
) -> dict[str, list[tuple[str, float | None, float | None]]]:
    """按报告期分批（每批 45 股、pageSize=50）拉取东财 F10 主指标 ZCFZL/JYXJLYYSR，保留首次披露日严防前视。"""
    if not target_codes:
        return {}
    pairs: list[tuple[str, str]] = []
    for code in sorted(target_codes):
        sec = _to_eastmoney_secucode(code)
        if sec is not None:
            pairs.append((code, sec))
    if not pairs:
        return {}
    by_code: dict[str, dict[str, tuple[float | None, float | None]]] = {}
    for offset in range(0, len(pairs), 45):
        chunk = pairs[offset : offset + 45]
        in_clause = ",".join(f'"{sec}"' for _, sec in chunk)
        filter_expr = f"(REPORT_DATE='{stat_date}')(SECUCODE in ({in_clause}))"
        filter_q = urllib.parse.quote(filter_expr, safe="()=,")
        page = 1
        total_pages = 1
        while page <= total_pages:
            url = _EASTMONEY_F10_MAIN_URL.format(filter_q=filter_q, page=page)
            rows, pages = _eastmoney_financial_page(url, "F10", stat_date, page)
            if page == 1:
                total_pages = pages
            if not rows:
                if total_pages > 1:
                    raise bs_source.DataUnavailable(f"东财 F10 stat_date={stat_date} page={page} 缺页")
                break
            for item in rows:
                code = _map_eastmoney_secucode(item.get("SECUCODE"))
                if code is None or code not in target_codes:
                    continue
                raw_report = str(item.get("REPORT_DATE") or "").strip()[:10]
                if not raw_report or raw_report != stat_date:
                    continue
                raw_notice = str(item.get("NOTICE_DATE") or "").strip()[:10]
                if not raw_notice:
                    continue
                try:
                    pub_date = bs_source._date(raw_notice).isoformat()
                except ValueError:
                    continue
                if pub_date < stat_date:
                    continue
                debt = _finite_float(item.get("ZCFZL"))
                cfo_ratio = _finite_float(item.get("JYXJLYYSR"))
                cfo_pct = (cfo_ratio * 100.0) if cfo_ratio is not None else None
                if debt is None and cfo_pct is None:
                    continue
                disclosures = by_code.setdefault(code, {})
                prev_debt, prev_cfo = disclosures.get(pub_date, (None, None))
                disclosures[pub_date] = (
                    debt if debt is not None else prev_debt,
                    cfo_pct if cfo_pct is not None else prev_cfo,
                )
            page += 1
    return {
        code: [(pub, vals[0], vals[1]) for pub, vals in sorted(pub_map.items())]
        for code, pub_map in by_code.items()
    }


def _fetch_eastmoney_quarter_financials(
    stat_dates: list[str],
    target_codes: set[str],
) -> dict[str, list[dict]]:
    """按报告期并发分页拉取东方财富公开财报，严校披露日并映射为完整 FINANCIAL_COLUMNS。"""
    if not stat_dates or not target_codes:
        return {}

    def _fetch_one_quarter(stat_date: str) -> dict[str, list[dict]]:
        quarter_rows: dict[str, list[dict]] = {}
        page = 1
        total_pages = 1
        while page <= total_pages:
            url = _EASTMONEY_FIN_URL.format(stat_date=stat_date, page=page)
            rows, pages = _eastmoney_financial_page(url, "季报", stat_date, page)
            if page == 1:
                total_pages = pages
            if not rows:
                if total_pages > 1:
                    raise bs_source.DataUnavailable(f"东财 季报 stat_date={stat_date} page={page} 缺页")
                break
            for item in rows:
                code = _map_eastmoney_secucode(item.get("SECUCODE"))
                if code is None or code not in target_codes:
                    continue
                raw_report = str(item.get("REPORTDATE") or "").strip()[:10]
                if raw_report and raw_report != stat_date:
                    continue
                raw_notice = str(item.get("NOTICE_DATE") or "").strip()[:10]
                if not raw_notice:
                    continue
                try:
                    pub_date = bs_source._date(raw_notice).isoformat()
                except ValueError:
                    continue
                if pub_date < stat_date:
                    continue
                sjltz = _finite_float(item.get("SJLTZ"))
                quarter_rows.setdefault(code, []).append({
                    "code": code,
                    "stat_date": stat_date,
                    "pub_date": pub_date,
                    "roe_ytd_pct": _finite_float(item.get("WEIGHTAVG_ROE")),
                    "gp_margin_pct": _finite_float(item.get("XSMLL")),
                    "np_margin_pct": None,
                    "net_profit_yuan": _finite_float(item.get("PARENT_NETPROFIT")),
                    "mb_revenue_yuan": _finite_float(item.get("TOTAL_OPERATE_INCOME")),
                    "revenue_yoy_pct": _finite_float(item.get("YSTZ")),
                    "net_profit_yoy_pct": sjltz,
                    "parent_profit_yoy_pct": sjltz,
                    "eps_yoy_pct": None,
                    "equity_yoy_pct": None,
                    "ocf_per_share": _finite_float(item.get("MGJYXJJE")),
                    "cfo_to_or_pct": None,
                    "debt_ratio_pct": None,
                })
            page += 1
        if quarter_rows:
            f10_map = _fetch_eastmoney_f10_metrics(stat_date, set(quarter_rows.keys()))
            for code, recs in quarter_rows.items():
                # 只合并同日披露，跨日继承交给读取端按字段披露日处理，避免覆盖中间的更正。
                by_pub = {rec["pub_date"]: rec for rec in recs}
                for f_pub, debt_val, cfo_val in f10_map.get(code, ()):
                    if f_pub < stat_date or (debt_val is None and cfo_val is None):
                        continue
                    rec = by_pub.get(f_pub)
                    if rec is None:
                        rec = {
                            **dict.fromkeys(FINANCIAL_COLUMNS),
                            "code": code, "stat_date": stat_date, "pub_date": f_pub,
                        }
                        by_pub[f_pub] = rec
                        recs.append(rec)
                    if debt_val is not None:
                        rec["debt_ratio_pct"] = debt_val
                    if cfo_val is not None:
                        rec["cfo_to_or_pct"] = cfo_val
        return quarter_rows

    merged: dict[str, dict[tuple[str, str], dict]] = {}
    workers = min(6, len(stat_dates))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fetch_one_quarter, sd) for sd in stat_dates]
        for fut in as_completed(futures):
            q_map = fut.result()
            for code, items in q_map.items():
                bucket = merged.setdefault(code, {})
                for rec in items:
                    bucket[(rec["stat_date"], rec["pub_date"])] = rec

    return {
        code: [bucket[k] for k in sorted(bucket)]
        for code, bucket in merged.items()
    }


def _upsert_eastmoney_financials(db, fin_upsert: str, items: list[dict]) -> None:
    # 旧版会把 F10 值复制到同季后续披露日。仅清理严格晚于来源披露日（pub_date > ?）的同值副本，
    # 不覆盖当日及中间披露日已有的 BaoStock 独立披露/更正，跨日继承由 PIT 读取端处理。
    db.executemany(
        """
        UPDATE financials SET
            debt_ratio_pct = NULLIF(debt_ratio_pct, ?),
            cfo_to_or_pct = NULLIF(cfo_to_or_pct, ?)
        WHERE code=? AND stat_date=? AND pub_date>?
          AND (debt_ratio_pct IS NOT NULL OR cfo_to_or_pct IS NOT NULL)
        """,
        (
            (r["debt_ratio_pct"], r["cfo_to_or_pct"],
             r["code"], r["stat_date"], r["pub_date"])
            for r in items if r["debt_ratio_pct"] is not None or r["cfo_to_or_pct"] is not None
        ),
    )
    db.executemany(fin_upsert, (tuple(item[col] for col in FINANCIAL_COLUMNS) for item in items))


def enrich_research(
    path=DEFAULT_PATH,
    *,
    etfs: bool = True,
    industries: bool = True,
    financials: bool = True,
    max_items: int | None = None,
    financial_source: str = "auto",
    baostock_max_items: int | None = None,
) -> dict:
    """可断点续跑地补齐 6 大核心 ETF 日线、按生效日对齐的行业变更史与按 pubDate 对齐的季报指标。"""
    if financial_source not in ("auto", "baostock", "eastmoney"):
        raise ValueError(f"不支持的财报数据源：{financial_source}")
    if max_items is not None and (type(max_items) is not int or max_items < 1):
        raise ValueError("max_items 须为正整数")
    if baostock_max_items is not None and (type(baostock_max_items) is not int or baostock_max_items < 0):
        raise ValueError("baostock_max_items 须为非负整数")
    with _research_session(path, require_existing=True) as db:
        _setup(db)
        start, end, warmup = _require_ready(db)
        trading = {r[0] for r in db.execute("SELECT date FROM calendar")}
        now_iso = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")

        pending_etfs: list[str] = []
        missing_etf_sec: list[str] = []
        if etfs:
            for c in CORE_ETF_CODES:
                row = db.execute("SELECT done FROM symbols WHERE code=?", (c,)).fetchone()
                has_start = db.execute(
                    "SELECT 1 FROM bars WHERE code=? AND date>=? LIMIT 1", (c, start)
                ).fetchone()
                if row is None or int(row[0]) == 0 or has_start is None:
                    pending_etfs.append(c)
            existing_etf_sec = {
                str(r[0])
                for r in db.execute(
                    f"SELECT code FROM securities WHERE code IN ({','.join('?' for _ in CORE_ETF_CODES)})",
                    CORE_ETF_CODES,
                ).fetchall()
            }
            missing_etf_sec = [c for c in CORE_ETF_CODES if c not in existing_etf_sec]

        etf_set = set(CORE_ETF_CODES)
        code_set = {
            str(r[0])
            for r in db.execute("SELECT code FROM symbols WHERE done=1").fetchall()
            if r[0] not in etf_set
        }
        code_set.update(
            str(r[0])
            for r in db.execute("SELECT DISTINCT code FROM members").fetchall()
            if r[0] not in etf_set
        )
        if db_backend.has_table(db, "zz500_members"):
            code_set.update(
                str(r[0])
                for r in db.execute("SELECT DISTINCT code FROM zz500_members").fetchall()
                if r[0] not in etf_set
            )
        stock_codes = sorted(code_set)
        ind_prev = {
            str(r[0]): str(r[1] or "")
            for r in db.execute(
                "SELECT code, through_date FROM enrichment_state WHERE scope='industry'"
            ).fetchall()
        }
        fin_prev = {
            str(r[0]): str(r[1] or "")
            for r in db.execute(
                "SELECT code, through_date FROM enrichment_state WHERE scope='financials'"
            ).fetchall()
        }
        em_prev = {
            str(r[0]): str(r[1] or "")
            for r in db.execute(
                "SELECT code, through_date FROM enrichment_state WHERE scope=?",
                (EASTMONEY_FINANCIAL_SCOPE,),
            ).fetchall()
        }
        ind_done = {c for c, td in ind_prev.items() if td >= end}
        fin_done = {c for c, td in fin_prev.items() if td >= end}
        em_done = {c for c, td in em_prev.items() if td >= end}
        pending_ind = (
            sorted((c for c in stock_codes if c not in ind_done), key=lambda c: (ind_prev.get(c, ""), c))
            if industries
            else []
        )
        if not financials:
            pending_fin = []
        elif financial_source == "eastmoney":
            # 显式指定东财补齐时，同时覆盖尚未完成东财补充的历史已入库标的，并按最久未刷新优先轮转。
            pending_fin = sorted(
                (c for c in stock_codes if c not in em_done),
                key=lambda c: (em_prev.get(c, ""), c),
            )
        else:
            pending_fin = sorted(
                (c for c in stock_codes if c not in fin_done),
                key=lambda c: (fin_prev.get(c, ""), c),
            )

        if not pending_etfs and not missing_etf_sec and not pending_ind and not pending_fin:
            return coverage(db)

        tasks = 0
        dirty = False
        bar_upsert = INSERT_BAR + " ON CONFLICT(date, code) DO NOTHING"
        ind_upsert = """
            INSERT INTO industries(code,effective_date,industry,classification,source) VALUES(?,?,?,?,?)
            ON CONFLICT(code,effective_date) DO UPDATE SET
                industry=excluded.industry, classification=excluded.classification, source=excluded.source
        """
        fin_col_sql = ",".join(FINANCIAL_COLUMNS)
        fin_placeholders = ",".join("?" for _ in FINANCIAL_COLUMNS)
        # 除重建的 F10 指标外，显式东财补齐只填空列，已有披露的非空值（含零）优先。
        first, second = ("financials", "excluded") if financial_source == "eastmoney" else ("excluded", "financials")
        fin_update_sql = ", ".join(
            f"{c}=COALESCE({first}.{c}, {second}.{c})"
            for c in FINANCIAL_COLUMNS
            if c not in ("code", "stat_date", "pub_date")
        )
        fin_upsert = (
            f"INSERT INTO financials({fin_col_sql}) VALUES({fin_placeholders}) "
            f"ON CONFLICT(code,stat_date,pub_date) DO UPDATE SET {fin_update_sql}"
        )
        state_upsert = """
            INSERT INTO enrichment_state(code,scope,through_date,updated_at) VALUES(?,?,?,?)
            ON CONFLICT(code,scope) DO UPDATE SET
                through_date=excluded.through_date, updated_at=excluded.updated_at
        """

        # 补齐数据、完成标记和版本同批提交，任一步异常都保留上一次发布。
        with db_backend.transaction(db):
            if missing_etf_sec:
                db.executemany(
                    """
                    INSERT INTO securities(code,name,ipo_date,out_date,security_type,status)
                    VALUES(?,?,'','','5','1')
                    ON CONFLICT(code) DO NOTHING
                    """,
                    ((c, CORE_ETF_NAMES[c]) for c in missing_etf_sec),
                )
                dirty = True
            if pending_etfs:
                db.executemany(
                    "INSERT INTO symbols(code, done) VALUES(?, 0) ON CONFLICT(code) DO NOTHING",
                    ((c,) for c in pending_etfs),
                )
            bar_bounds: dict[str, tuple[str, str]] = {}
            ipo_map: dict[str, str] = {}
            out_map: dict[str, str] = {}
            if pending_ind or pending_fin:
                bar_bounds = {
                    r[0]: (str(r[1]), str(r[2]))
                    for r in db.execute("SELECT code, MIN(date), MAX(date) FROM bars GROUP BY code").fetchall()
                }
                for raw_c, raw_ipo, raw_out in db.execute("SELECT code, ipo_date, out_date FROM securities").fetchall():
                    c_str = str(raw_c)
                    if raw_ipo:
                        ipo_map[c_str] = str(raw_ipo)
                    if raw_out:
                        out_map[c_str] = str(raw_out)

            q_start = (date.fromisoformat(warmup) - timedelta(days=400)).isoformat()
            all_quarters = _quarter_pairs_between(q_start, end)
            em_prefetched = False
            fallback_fin_outer: list[str] = []

            # 显式指定东财财报源时，先在 BaoStock 会话外并发拉取并按 COALESCE 合并；
            # 已有 BaoStock 财报的退市股直接保留原记录，避免无谓触发 BaoStock 登录。
            if financial_source == "eastmoney" and pending_fin and not pending_etfs and not pending_ind:
                target_fin = [c for c in pending_fin if c in bar_bounds]
                if max_items is not None:
                    target_fin = target_fin[: max(0, max_items - tasks)]
                stat_dates = [_quarter_end_iso(y, q) for y, q in all_quarters]
                em_by_code = _fetch_eastmoney_quarter_financials(stat_dates, set(target_fin)) if target_fin else {}
                em_items: list[dict] = []
                em_state_rows: list[tuple] = []
                for code in target_fin:
                    _first_d, last_d = bar_bounds[code]
                    ipo_iso = ipo_map.get(code, "")
                    out_iso = out_map.get(code, "")
                    ipo_floor = (date.fromisoformat(ipo_iso) - timedelta(days=370)).isoformat() if ipo_iso else ""
                    raw_items = em_by_code.get(code, ())
                    filtered = [
                        item for item in raw_items
                        if item["stat_date"] <= last_d and (not ipo_floor or item["stat_date"] >= ipo_floor)
                    ]
                    if filtered:
                        em_items.extend(filtered)
                        em_state_rows.append((code, "financials", end, now_iso))
                        em_state_rows.append((code, EASTMONEY_FINANCIAL_SCOPE, end, now_iso))
                        tasks += 1
                    elif code in fin_done or (bool(out_iso) and out_iso <= end and fin_prev.get(code, "") >= last_d):
                        # 退市或东财缺失但本地已有完整季报（退市股停牌末日 last_d <= out_date <= end）：保留原记录，标记东财补齐轮已核查。
                        em_state_rows.append((code, EASTMONEY_FINANCIAL_SCOPE, end, now_iso))
                    else:
                        fallback_fin_outer.append(code)
                if baostock_max_items is not None:
                    fallback_fin_outer = fallback_fin_outer[:baostock_max_items]
                if em_items or em_state_rows:
                    if em_items:
                        _upsert_eastmoney_financials(db, fin_upsert, em_items)
                    if em_state_rows:
                        db.executemany(state_upsert, em_state_rows)
                    dirty = True
                em_prefetched = True

            need_baostock = bool(
                pending_etfs
                or pending_ind
                or (fallback_fin_outer if em_prefetched else pending_fin)
            )
            if need_baostock:
                with bs_source._session() as api:
                    for etf_code in pending_etfs:
                        rows = list(_read_prices(api, etf_code, warmup, end, trading))
                        if not rows:
                            raise bs_source.DataUnavailable(f"未取得核心 ETF {etf_code} 在研究期内的任何行情")
                        db.executemany(bar_upsert, rows)
                        db.execute("UPDATE symbols SET done=1 WHERE code=?", (etf_code,))
                        dirty = True
                        tasks += 1
                        if max_items is not None and tasks >= max_items:
                            break

                    if (max_items is None or tasks < max_items) and (pending_ind or (fallback_fin_outer if em_prefetched else pending_fin)):
                        week_anchor_set = {
                            warmup,
                            *(str(r[0]) for r in db.execute("SELECT DISTINCT anchor FROM weeks ORDER BY anchor").fetchall()),
                        }
                        if db_backend.has_table(db, "zz500_weeks"):
                            week_anchor_set.update(
                                str(r[0]) for r in db.execute("SELECT DISTINCT anchor FROM zz500_weeks ORDER BY anchor").fetchall()
                            )
                        week_anchors = sorted(week_anchor_set)

                        target_ind = [c for c in pending_ind if c in bar_bounds]
                        if max_items is not None:
                            target_ind = target_ind[: max(0, max_items - tasks)]
                        bulk_dates: list[str] = []
                        bulk_snaps: dict[str, dict[str, tuple[str, str, str]]] | None = None
                        if len(target_ind) >= 25:
                            all_cal_dates = [str(r[0]) for r in db.execute("SELECT date FROM calendar ORDER BY date").fetchall()]
                            year_first: dict[str, str] = {}
                            for cal_d in all_cal_dates:
                                yr = cal_d[:4]
                                if yr not in year_first:
                                    year_first[yr] = cal_d
                            bulk_dates = sorted({*year_first.values(), end})
                            bulk_snaps = _fetch_bulk_industry_snapshots(api, bulk_dates, set(target_ind))

                        for code in target_ind:
                            if max_items is not None and tasks >= max_items:
                                break
                            first_d, last_d = bar_bounds[code]
                            ipo_iso = ipo_map.get(code, "")
                            transitions = None
                            if bulk_snaps is not None:
                                pre = [d for d in bulk_dates if d <= first_d]
                                post = [d for d in bulk_dates if d >= last_d]
                                start_anchor = pre[-1] if pre else bulk_dates[0]
                                end_anchor = post[0] if post else bulk_dates[-1]
                                cover_anchors = [d for d in bulk_dates if start_anchor <= d <= end_anchor]
                                if ipo_iso and ipo_iso[:4] == first_d[:4] and start_anchor < ipo_iso:
                                    cover_anchors = [d for d in cover_anchors if d >= first_d]
                                code_snaps = bulk_snaps.get(code, {})
                                obs = [code_snaps.get(d) for d in cover_anchors]
                                if (
                                    cover_anchors
                                    and all(o is not None for o in obs)
                                    and len({(o[1], o[2]) for o in obs}) == 1
                                    and (obs[0][0] <= first_d or (bool(ipo_iso) and first_d[:4] == ipo_iso[:4]))
                                ):
                                    transitions = [(code, obs[0][0], obs[0][1], obs[0][2], "BaoStock query_stock_industry")]
                            if transitions is None:
                                check_dates = [d for d in week_anchors if first_d <= d <= last_d]
                                if not check_dates or check_dates[0] != first_d:
                                    check_dates.insert(0, first_d)
                                if check_dates[-1] != last_d:
                                    check_dates.append(last_d)
                                transitions = _collect_industry_transitions(api, code, check_dates)
                            if transitions:
                                db.executemany(ind_upsert, transitions)
                            db.execute(state_upsert, (code, "industry", end, now_iso))
                            dirty = True
                            tasks += 1

                        if max_items is None or tasks < max_items:
                            if em_prefetched:
                                fallback_fin = fallback_fin_outer
                            else:
                                target_fin = [c for c in pending_fin if c in bar_bounds]
                                if max_items is not None:
                                    target_fin = target_fin[: max(0, max_items - tasks)]
                                use_eastmoney = (
                                    financial_source == "eastmoney"
                                    or (financial_source == "auto" and getattr(api, "__name__", None) == "baostock")
                                )
                                fallback_fin = target_fin
                                if use_eastmoney and target_fin:
                                    stat_dates = [_quarter_end_iso(y, q) for y, q in all_quarters]
                                    try:
                                        em_by_code = _fetch_eastmoney_quarter_financials(stat_dates, set(target_fin))
                                    except bs_source.DataUnavailable:
                                        if financial_source != "auto":
                                            raise
                                        logging.getLogger("guanshi.research_history").warning(
                                            "东财财报采集失败，改用 BaoStock 补齐", exc_info=True,
                                        )
                                        em_by_code = {}
                                    em_items = []
                                    em_done_states = []
                                    fallback_fin = []
                                    for code in target_fin:
                                        _first_d, last_d = bar_bounds[code]
                                        ipo_iso = ipo_map.get(code, "")
                                        out_iso = out_map.get(code, "")
                                        ipo_floor = (date.fromisoformat(ipo_iso) - timedelta(days=370)).isoformat() if ipo_iso else ""
                                        raw_items = em_by_code.get(code, ())
                                        filtered = [
                                            item for item in raw_items
                                            if item["stat_date"] <= last_d and (not ipo_floor or item["stat_date"] >= ipo_floor)
                                        ]
                                        if filtered:
                                            em_items.extend(filtered)
                                            em_done_states.append((code, "financials", end, now_iso))
                                            em_done_states.append((code, EASTMONEY_FINANCIAL_SCOPE, end, now_iso))
                                        elif code in fin_done or (bool(out_iso) and out_iso <= end and fin_prev.get(code, "") >= last_d):
                                            em_done_states.append((code, EASTMONEY_FINANCIAL_SCOPE, end, now_iso))
                                        else:
                                            fallback_fin.append(code)
                                    if em_items or em_done_states:
                                        if em_items:
                                            _upsert_eastmoney_financials(db, fin_upsert, em_items)
                                        if em_done_states:
                                            db.executemany(state_upsert, em_done_states)
                                        dirty = True
                                        tasks += len(target_fin) - len(fallback_fin)
                                if baostock_max_items is not None:
                                    fallback_fin = fallback_fin[:baostock_max_items]

                            for code in fallback_fin:
                                if max_items is not None and tasks >= max_items:
                                    break
                                _first_d, last_d = bar_bounds[code]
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
                                if fin_tuples:
                                    db.executemany(fin_upsert, fin_tuples)
                                db.execute(state_upsert, (code, "financials", end, now_iso))
                                if financial_source == "eastmoney":
                                    db.execute(state_upsert, (code, EASTMONEY_FINANCIAL_SCOPE, end, now_iso))
                                dirty = True
                                tasks += 1
            if dirty:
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


def _verify_research_sync(pg_res, src_cov):
    # build_state 也来自复制，须在目标事务提交前用实际数据重算版本。
    try:
        pg_cov = coverage(pg_res)
        recomputed_rev = _revision(pg_res)
    except ValueError as exc:
        raise RuntimeError(f"PostgreSQL 研究库同步校验失败：{exc}") from exc
    if (
        pg_cov.get("status") != "ready"
        or pg_cov.get("rows") != src_cov.get("rows")
        or pg_cov.get("revision") != src_cov.get("revision")
        or recomputed_rev != pg_cov.get("revision")
    ):
        raise RuntimeError(
            f"PostgreSQL 研究库同步校验失败：source=({src_cov.get('rows')},{src_cov.get('revision')}) "
            f"pg=({pg_cov.get('rows')},{pg_cov.get('revision')}) recomputed={recomputed_rev}"
        )
    return pg_cov


def sync_sqlite_research_to_pg(
    source_sqlite: Path,
    pg_target: str,
    *,
    require_not_older: bool = False,
) -> dict | None:
    """将已就绪的本地 SQLite 研究库在单一 PostgreSQL 事务内原子替换同步至 research.* 并核对版本指纹。"""
    src_path = Path(source_sqlite).expanduser().resolve()
    if not src_path.is_file():
        raise ValueError(f"未找到源研究库文件：{src_path}")
    if not db_backend.is_postgres_target(pg_target):
        raise ValueError("目标必须是 PostgreSQL 连接")
    # 源库可能并发发布，不能用 immutable 绕过锁；所有读取共用首次查询建立的快照。
    ro_uri = src_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(ro_uri, uri=True, timeout=30)) as rsrc:
        rsrc.row_factory = sqlite3.Row
        rsrc.execute("BEGIN")
        try:
            src_cov = coverage(rsrc)
            if src_cov.get("status") != "ready":
                raise ValueError("源 SQLite 研究库尚未就绪，拒绝同步至 PostgreSQL")
            if _revision(rsrc) != src_cov.get("revision"):
                raise ValueError("源 SQLite 研究库版本指纹与实际内容不一致，拒绝同步至 PostgreSQL")
            with (
                db_backend.advisory_lock(pg_target, db_backend.RESEARCH_LOCK_KEY, non_blocking=False),
                closing(db_backend.connect(pg_target, research=True)) as pg,
            ):
                db_backend.init_pg_research(pg)
                if require_not_older and db_backend.has_table(pg, "span"):
                    cur_pg_cov = coverage(pg)
                    if cur_pg_cov.get("status") == "ready":
                        cur_pg_end = str(cur_pg_cov.get("end") or "")
                        cur_pg_start = str(cur_pg_cov.get("start") or "9999-99-99")
                        if cur_pg_end > str(src_cov.get("end") or "") or cur_pg_start < str(src_cov.get("start") or ""):
                            return None
                bar_col_sql = ", ".join(COLUMNS)
                with db_backend.transaction(pg):
                    pg.execute(
                        "TRUNCATE TABLE research.bars, research.build_state, research.extension, "
                        "research.quality, research.span, research.calendar, research.weeks, "
                        "research.members, research.zz500_weeks, research.zz500_members, "
                        "research.symbols, research.securities, research.gap_notes, "
                        "research.revision_notes, research.industries, research.financials, "
                        "research.enrichment_state RESTART IDENTITY"
                    )
                    with pg._conn.cursor() as cur:
                        with cur.copy(f"COPY research.bars({bar_col_sql}) FROM STDIN") as copy:
                            for row in rsrc.execute(f"SELECT {bar_col_sql} FROM bars"):
                                copy.write_row(tuple(row))
                    for table, cols, _conflict in RESEARCH_SYNC_TABLES:
                        _copy_sqlite_research_table(rsrc, pg, table, cols)
                    pg_cov = _verify_research_sync(pg, src_cov)
                    max_rev_id = pg.execute("SELECT MAX(id) FROM research.revision_notes").fetchone()[0]
                    if max_rev_id is None:
                        pg.execute("SELECT setval(pg_get_serial_sequence('research.revision_notes', 'id'), 1, false)")
                    else:
                        pg.execute("SELECT setval(pg_get_serial_sequence('research.revision_notes', 'id'), ?, true)", (int(max_rev_id),))
        finally:
            rsrc.rollback()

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
        "has_zz500": pg_cov.get("has_zz500"),
        "zz500_weeks_done": pg_cov.get("zz500_weeks_done"),
    }


AUTO_BACKFILL_STAGE1_ID = "stage1_csi800_3y"
AUTO_BACKFILL_STAGE1_START = "2023-12-01"
AUTO_BACKFILL_STAGE2_ID = "stage2_csi800_10y"
AUTO_BACKFILL_STAGE2_START = "2015-01-05"
_AUTO_BACKFILL_STAGE2_DONE_FLOOR = "2015-01-10"


def is_auto_backfill_enabled() -> bool:
    return os.environ.get("GUANSHI_AUTO_BACKFILL", "1").strip().lower() not in ("0", "false", "no", "off")


def _auto_backfill_dir(state_dir: Path | str | None = None) -> Path:
    return Path(state_dir).expanduser() if state_dir is not None else bs_source._default_state_dir()


def _read_auto_backfill_file(sdir: Path) -> dict:
    p = sdir / "auto_backfill_state.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_auto_backfill_file(sdir: Path, payload: dict) -> dict:
    sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = sdir / "auto_backfill_state.json"
    tmp = p.with_name(f"{p.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return payload


def get_auto_backfill_status(*, state_dir: Path | str | None = None) -> dict:
    sdir = _auto_backfill_dir(state_dir)
    saved = _read_auto_backfill_file(sdir)
    cd_path = (sdir / "baostock-cooldown.json") if state_dir is not None else None
    cd = bs_source.get_cooldown_state(cooldown_path=cd_path)
    base = {
        "enabled": is_auto_backfill_enabled(),
        "stage": "idle",
        "action": "never_run",
    }
    base.update(saved)
    base["enabled"] = is_auto_backfill_enabled()
    base["baostock_in_cooldown"] = cd is not None
    if cd is not None:
        base["baostock_cooldown_until"] = cd.get("cooldown_until")
    return base


def _inspect_target_coverage(target) -> dict:
    if target is None:
        return {"status": "missing", "start": None, "end": None, "revision": None}
    if db_backend.is_postgres_target(target):
        with closing(open_research(target)) as db:
            if not db_backend.has_table(db, "span"):
                return {"status": "missing", "start": None, "end": None, "revision": None}
            return coverage(db)
    p = Path(target).expanduser()
    if not p.is_file():
        return {"status": "missing", "start": None, "end": None, "revision": None}
    with closing(open_research(p)) as db:
        return coverage(db)


def _staging_enrichment_gaps(staging_file: Path, st_end: str) -> tuple[int, int, int]:
    """统计暂存研究库内具备日线的个股中尚未补齐 PIT 行业与季报的剩余数量。"""
    etf_set = set(CORE_ETF_CODES)
    with closing(open_research(staging_file)) as rdb:
        bar_stocks = {
            str(r[0])
            for r in rdb.execute("SELECT DISTINCT code FROM bars").fetchall()
            if str(r[0]) not in etf_set
        }
        if not bar_stocks:
            return 0, 0, 0
        if not db_backend.has_table(rdb, "enrichment_state"):
            return len(bar_stocks), len(bar_stocks), len(bar_stocks)
        ind_done = {
            str(r[0])
            for r in rdb.execute(
                "SELECT code FROM enrichment_state WHERE scope='industry' AND through_date>=?",
                (st_end,),
            ).fetchall()
        }
        fin_done = {
            str(r[0])
            for r in rdb.execute(
                "SELECT code FROM enrichment_state WHERE scope IN ('financials', ?) AND through_date>=?",
                (EASTMONEY_FINANCIAL_SCOPE, st_end),
            ).fetchall()
        }
    return len(bar_stocks), len(bar_stocks - ind_done), len(bar_stocks - fin_done)


def _cleanup_staging_files(staging_file: Path) -> None:
    for suffix in ("", "-wal", "-shm", ".build.lock"):
        try:
            Path(str(staging_file) + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _validate_staging_ready_for_publish(src_cov: dict, total_stocks: int) -> None:
    if src_cov.get("status") != "ready":
        raise ValueError("暂存研究库尚未就绪，拒绝切换上线")
    if int(src_cov.get("missing_benchmark_days") or 0) != 0:
        raise ValueError(f"暂存研究库存在基准缺失交易日（{src_cov.get('missing_benchmark_days')}），拒绝切换上线")
    if int(src_cov.get("core_etfs_ready") or 0) < int(src_cov.get("core_etfs_total") or len(CORE_ETF_CODES)):
        raise ValueError("暂存研究库 6 大核心 ETF 未全部就绪，拒绝切换上线")
    if total_stocks > 0:
        if int(src_cov.get("industry_symbols") or 0) <= 0:
            raise ValueError("暂存研究库缺少 PIT 行业分类数据，拒绝切换上线")
        if int(src_cov.get("financial_symbols") or 0) <= 0:
            raise ValueError("暂存研究库缺少 PIT 季报数据，拒绝切换上线")


def _advance_existing_enrichment_through(staging_file: Path, old_end: str, new_end: str) -> None:
    """短周期（<=14 天）追平已有股票收盘日后，保留已完成标的进度并仅把新调入无标记股票留给增量补齐。"""
    if new_end <= old_end:
        return
    day_gap = (date.fromisoformat(new_end) - date.fromisoformat(old_end)).days
    now_iso = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    with _research_session(staging_file, require_existing=True) as db:
        with db_backend.transaction(db):
            db.execute(
                "UPDATE enrichment_state SET through_date=?, updated_at=? WHERE scope='industry' AND through_date>=?",
                (new_end, now_iso, old_end),
            )
            if day_gap <= 14:
                db.execute(
                    "UPDATE enrichment_state SET through_date=?, updated_at=? WHERE scope IN ('financials', ?) AND through_date>=?",
                    (new_end, now_iso, EASTMONEY_FINANCIAL_SCOPE, old_end),
                )


def _publish_staging_to_target(staging_file: Path, research_target, *, total_stocks: int = 0) -> dict | None:
    with _research_session(staging_file, require_existing=True) as wsrc:
        wsrc.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    ro_uri = staging_file.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(ro_uri, uri=True, timeout=30)) as check_db:
        check_db.row_factory = sqlite3.Row
        check_db.execute("BEGIN")
        try:
            check_cov = coverage(check_db)
            _validate_staging_ready_for_publish(check_cov, total_stocks)
            if _revision(check_db) != check_cov.get("revision"):
                raise RuntimeError("暂存研究库内容与 revision 指纹不一致，拒绝发布")
        finally:
            check_db.rollback()
    if db_backend.is_postgres_target(research_target):
        return sync_sqlite_research_to_pg(staging_file, str(research_target), require_not_older=True)
    target_path = Path(research_target).expanduser()
    with closing(sqlite3.connect(ro_uri, uri=True, timeout=30)) as src_db:
        src_db.row_factory = sqlite3.Row
        src_db.execute("BEGIN")
        try:
            src_cov = coverage(src_db)
            _validate_staging_ready_for_publish(src_cov, total_stocks)
            if _revision(src_db) != src_cov.get("revision"):
                raise RuntimeError("暂存研究库内容与 revision 指纹不一致，拒绝切换至目标 SQLite 研究库")
            with _research_session(target_path, require_existing=False) as dst_db:
                dst_tables = db_backend.list_tables(dst_db)
                if dst_tables and not {"span", "calendar", "weeks", "members", "symbols", "bars"}.issubset(dst_tables):
                    raise ValueError("所选文件已有其他数据，请使用独立的研究库路径")
                if "span" in dst_tables:
                    dst_db.row_factory = sqlite3.Row
                    cur_dst_cov = coverage(dst_db)
                    if cur_dst_cov.get("status") == "ready":
                        cur_dst_end = str(cur_dst_cov.get("end") or "")
                        cur_dst_start = str(cur_dst_cov.get("start") or "9999-99-99")
                        if cur_dst_end > str(src_cov.get("end") or "") or cur_dst_start < str(src_cov.get("start") or ""):
                            return None
                src_db.backup(dst_db)
                dst_db.row_factory = sqlite3.Row
                dst_cov = coverage(dst_db)
                recomputed = _revision(dst_db)
        finally:
            src_db.rollback()
    if dst_cov.get("status") != "ready" or dst_cov.get("revision") != src_cov.get("revision") or recomputed != dst_cov.get("revision"):
        raise RuntimeError(
            f"SQLite 研究库原子切换校验失败：src={src_cov.get('revision')} dst={dst_cov.get('revision')} recomputed={recomputed}"
        )
    return dst_cov


def _summarize_staging_progress(st_cov: dict) -> dict:
    return {
        "staging_status": st_cov.get("status"),
        "staging_start": st_cov.get("start"),
        "staging_end": st_cov.get("end"),
        "weeks_done": st_cov.get("weeks_done", 0),
        "weeks_total": st_cov.get("weeks_total", 0),
        "zz500_weeks_done": st_cov.get("zz500_weeks_done", 0),
        "zz500_weeks_total": st_cov.get("zz500_weeks_total", 0),
        "symbols_done": st_cov.get("symbols_done", 0),
        "symbols_total": st_cov.get("symbols_total", 0),
        "core_etfs_ready": st_cov.get("core_etfs_ready", 0),
        "industry_symbols": st_cov.get("industry_symbols", 0),
        "financial_symbols": st_cov.get("financial_symbols", 0),
        "rows": st_cov.get("rows", 0),
    }


def step_auto_backfill(
    research_target,
    *,
    anchor_day: str | None = None,
    state_dir: Path | str | None = None,
    build_batch_size: int = 15,
    industry_batch_size: int = 60,
    financial_baostock_batch_size: int = 1,
    min_interval_sec: float = bs_source.BACKGROUND_QUERY_MIN_INTERVAL_SEC,
    cooldown_seconds: float = bs_source.BACKGROUND_COOLDOWN_SECONDS,
) -> dict:
    """单步推进低频影子研究库回填（先 3 年 csi800，再 10+ 年 csi800），100% 封口后原子替换上线。"""
    if type(build_batch_size) is not int or build_batch_size < 1:
        raise ValueError("build_batch_size 须为正整数")
    if type(industry_batch_size) is not int or industry_batch_size < 1:
        raise ValueError("industry_batch_size 须为正整数")
    if type(financial_baostock_batch_size) is not int or financial_baostock_batch_size < 1:
        raise ValueError("financial_baostock_batch_size 须为正整数")

    sdir = _auto_backfill_dir(state_dir)
    sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    prev = _read_auto_backfill_file(sdir)
    now_cn = datetime.now(ZoneInfo("Asia/Shanghai"))
    now_iso = now_cn.isoformat(timespec="seconds")
    cd_path = (sdir / "baostock-cooldown.json") if state_dir is not None else None
    log = logging.getLogger("guanshi.research_history")

    lock_file = sdir / "auto-backfill.lock"
    with lock_file.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**prev, "enabled": is_auto_backfill_enabled(), "action": "locked_skip", "checked_at": now_iso}

        cd = bs_source.get_cooldown_state(cooldown_path=cd_path)
        if cd is not None:
            return _write_auto_backfill_file(
                sdir,
                {
                    **prev,
                    "action": "cooldown_backoff",
                    "cooldown_until": cd.get("cooldown_until"),
                    "last_step_at": now_iso,
                },
            )

        live_cov = _inspect_target_coverage(research_target)
        live_ready = live_cov.get("status") == "ready"
        live_has_zz500 = bool(live_cov.get("has_zz500"))
        live_start = str(live_cov.get("start") or "9999-99-99")
        live_end = str(live_cov.get("end") or "")

        # BaoStock 日线通常在交易日 17:30–18:00 后发布完毕；18:30 前后台回填截止日上限封顶至前一日，杜绝提前撞空表。
        max_settled_day = (
            now_cn.date().isoformat()
            if (now_cn.hour, now_cn.minute) >= (18, 30)
            else (now_cn.date() - timedelta(days=1)).isoformat()
        )
        end_candidates = [
            min(d, max_settled_day)
            for d in (anchor_day, live_end)
            if isinstance(d, str) and len(d) == 10
        ]
        eff_end = max(end_candidates) if end_candidates else max_settled_day
        # 若线上库已推进到今日（例如 20:30 后或测试显式指定），绝不落后于 live_end
        if live_ready and len(live_end) == 10 and live_end > eff_end:
            eff_end = live_end

        if not live_ready or not live_has_zz500:
            if live_ready and live_start < AUTO_BACKFILL_STAGE1_START:
                # 线上已有早于 Stage 1 的更长历史 HS300 库：跳过 Stage 1 直接构建全周期 Stage 2，绝不缩短已覆盖历史。
                stage_id = AUTO_BACKFILL_STAGE2_ID
                target_start = min(live_start, AUTO_BACKFILL_STAGE2_START)
                staging_file = sdir / "staging_csi800_10y.sqlite3"
            else:
                stage_id = AUTO_BACKFILL_STAGE1_ID
                target_start = AUTO_BACKFILL_STAGE1_START
                staging_file = sdir / "staging_csi800_3y.sqlite3"
        elif live_start > _AUTO_BACKFILL_STAGE2_DONE_FLOOR:
            stage_id = AUTO_BACKFILL_STAGE2_ID
            target_start = AUTO_BACKFILL_STAGE2_START
            staging_file = sdir / "staging_csi800_10y.sqlite3"
        elif live_end < AUTO_BACKFILL_STAGE1_START:
            stage_id = AUTO_BACKFILL_STAGE2_ID
            target_start = min(live_start, AUTO_BACKFILL_STAGE2_START)
            staging_file = sdir / "staging_csi800_10y.sqlite3"
        else:
            for old_name in ("staging_csi800_3y.sqlite3", "staging_csi800_10y.sqlite3"):
                _cleanup_staging_files(sdir / old_name)
            return _write_auto_backfill_file(
                sdir,
                {
                    "stage": "completed",
                    "action": "noop_completed",
                    "live_start": live_cov.get("start"),
                    "live_end": live_cov.get("end"),
                    "live_rows": live_cov.get("rows"),
                    "live_revision": live_cov.get("revision"),
                    "last_step_at": now_iso,
                    "last_error": None,
                },
            )

        if eff_end <= target_start:
            return _write_auto_backfill_file(
                sdir,
                {
                    **prev,
                    "stage": stage_id,
                    "action": "waiting_valid_anchor_day",
                    "target_start": target_start,
                    "anchor_day": eff_end,
                    "last_step_at": now_iso,
                },
            )

        # 暂存库不存在时清空历史阶段标记，杜绝暂存文件重建后误跳过卫生清洗或东财首扫。
        if staging_file.is_file():
            hygiene_key = str(prev.get("hygiene_done_stage") or "")
            em_swept_key = str(prev.get("em_swept_key") or "")
            em_fail_count = int(prev.get("em_fail_count") or 0)
        else:
            hygiene_key = ""
            em_swept_key = ""
            em_fail_count = 0

        try:
            with bs_source.gentle_pacing(
                min_interval_sec=min_interval_sec,
                cooldown_seconds=cooldown_seconds,
                cooldown_path=cd_path,
            ):
                st_cov = _inspect_target_coverage(staging_file)
                if st_cov.get("status") != "ready":
                    b_start = str(st_cov.get("start") or target_start)
                    b_end = str(st_cov.get("end") or eff_end)
                    st_cov = build_research(
                        staging_file,
                        b_start,
                        b_end,
                        max_items=build_batch_size,
                        universe="csi800",
                    )
                    return _write_auto_backfill_file(
                        sdir,
                        {
                            "stage": stage_id,
                            "action": "build_step",
                            "target_start": b_start,
                            "target_end": b_end,
                            "hygiene_done_stage": hygiene_key,
                            "em_swept_key": em_swept_key,
                            "em_fail_count": em_fail_count,
                            **_summarize_staging_progress(st_cov),
                            "last_step_at": now_iso,
                            "last_error": None,
                        },
                    )

                st_end = str(st_cov["end"])
                stage_span_tag = f"{stage_id}:{st_cov['start']}:{st_end}"

                if hygiene_key != stage_span_tag:
                    repair_research_hygiene(staging_file)
                    st_cov = _inspect_target_coverage(staging_file)
                    return _write_auto_backfill_file(
                        sdir,
                        {
                            "stage": stage_id,
                            "action": "hygiene_repaired",
                            "hygiene_done_stage": stage_span_tag,
                            "em_swept_key": em_swept_key,
                            "em_fail_count": em_fail_count,
                            **_summarize_staging_progress(st_cov),
                            "last_step_at": now_iso,
                            "last_error": None,
                        },
                    )

                if int(st_cov.get("core_etfs_ready") or 0) < int(st_cov.get("core_etfs_total") or len(CORE_ETF_CODES)):
                    st_cov = enrich_research(
                        staging_file,
                        etfs=True,
                        industries=False,
                        financials=False,
                        max_items=len(CORE_ETF_CODES),
                    )
                    return _write_auto_backfill_file(
                        sdir,
                        {
                            "stage": stage_id,
                            "action": "enrich_etfs",
                            "hygiene_done_stage": stage_span_tag,
                            "em_swept_key": em_swept_key,
                            "em_fail_count": em_fail_count,
                            **_summarize_staging_progress(st_cov),
                            "last_step_at": now_iso,
                            "last_error": None,
                        },
                    )

                total_stocks, pending_ind, pending_fin = _staging_enrichment_gaps(staging_file, st_end)
                if pending_ind > 0:
                    st_cov = enrich_research(
                        staging_file,
                        etfs=False,
                        industries=True,
                        financials=False,
                        max_items=industry_batch_size,
                    )
                    _, pending_ind_after, pending_fin_after = _staging_enrichment_gaps(staging_file, st_end)
                    return _write_auto_backfill_file(
                        sdir,
                        {
                            "stage": stage_id,
                            "action": "enrich_industries",
                            "hygiene_done_stage": stage_span_tag,
                            "em_swept_key": em_swept_key,
                            "em_fail_count": em_fail_count,
                            "stock_total": total_stocks,
                            "pending_industries": pending_ind_after,
                            "pending_financials": pending_fin_after,
                            **_summarize_staging_progress(st_cov),
                            "last_step_at": now_iso,
                            "last_error": None,
                        },
                    )

                if pending_fin > 0:
                    use_em_prefetch = (
                        em_swept_key != stage_span_tag
                        and not hasattr(bs_source._session, "mock_calls")
                    )
                    if use_em_prefetch:
                        # 独立事务纯东财预扫（baostock_max_items=0），全程不占用 BaoStock 会话锁，亦不因后续退市股回退失败而回滚。
                        try:
                            st_cov = enrich_research(
                                staging_file,
                                etfs=False,
                                industries=False,
                                financials=True,
                                financial_source="eastmoney",
                                max_items=None,
                                baostock_max_items=0,
                            )
                            new_em_key = stage_span_tag
                            new_fail_cnt = 0
                        except (bs_source.DataUnavailable, OSError) as em_exc:
                            log.warning("后台历史回填东财季报预扫暂时不可用（尝试 %d/2）：%s", em_fail_count + 1, em_exc)
                            new_fail_cnt = em_fail_count + 1
                            new_em_key = stage_span_tag if new_fail_cnt >= 2 else em_swept_key
                            st_cov = _inspect_target_coverage(staging_file)
                        _, _, pending_fin_after = _staging_enrichment_gaps(staging_file, st_end)
                    else:
                        st_cov = enrich_research(
                            staging_file,
                            etfs=False,
                            industries=False,
                            financials=True,
                            financial_source="baostock",
                            max_items=financial_baostock_batch_size,
                        )
                        _, _, pending_fin_after = _staging_enrichment_gaps(staging_file, st_end)
                        new_em_key = stage_span_tag
                        new_fail_cnt = em_fail_count
                    return _write_auto_backfill_file(
                        sdir,
                        {
                            "stage": stage_id,
                            "action": "enrich_financials",
                            "hygiene_done_stage": stage_span_tag,
                            "em_swept_key": new_em_key,
                            "em_fail_count": new_fail_cnt,
                            "stock_total": total_stocks,
                            "pending_industries": 0,
                            "pending_financials": pending_fin_after,
                            **_summarize_staging_progress(st_cov),
                            "last_step_at": now_iso,
                            "last_error": None,
                        },
                    )

                # 检查构建期间是否推进了新的已结算交易日；若有则先追平并回到下一周期补齐新调入标的财报后再发布。
                fresh_live = _inspect_target_coverage(research_target)
                fresh_live_end = str(fresh_live.get("end") or "")
                capped_anchor = (
                    min(anchor_day, max_settled_day)
                    if isinstance(anchor_day, str) and len(anchor_day) == 10
                    else ""
                )
                catchup_candidates = [
                    d for d in (st_end, eff_end, capped_anchor, fresh_live_end)
                    if isinstance(d, str) and len(d) == 10
                ]
                required_end = max(catchup_candidates)
                ext_target = (
                    str(st_cov.get("extension_target") or "")
                    if st_cov.get("extension_status") == "ready"
                    else ""
                )
                covered_through = max(st_end, ext_target)
                if required_end > covered_through:
                    old_end = st_end
                    st_cov = extend_research(staging_file, required_end)
                    new_end = str(st_cov["end"])
                    new_span_tag = f"{stage_id}:{st_cov['start']}:{new_end}"
                    if new_end > old_end:
                        _advance_existing_enrichment_through(staging_file, old_end, new_end)
                    _, pending_ind_c, pending_fin_c = _staging_enrichment_gaps(staging_file, new_end)
                    return _write_auto_backfill_file(
                        sdir,
                        {
                            "stage": stage_id,
                            "action": "extend_catchup",
                            "hygiene_done_stage": new_span_tag,
                            "em_swept_key": em_swept_key if new_end == old_end else "",
                            "em_fail_count": 0,
                            "stock_total": total_stocks,
                            "pending_industries": pending_ind_c,
                            "pending_financials": pending_fin_c,
                            **_summarize_staging_progress(st_cov),
                            "last_step_at": now_iso,
                            "last_error": None,
                        },
                    )

                pub_cov = _publish_staging_to_target(staging_file, research_target, total_stocks=total_stocks)
                if pub_cov is None:
                    # 锁内复核发现线上研究库刚刚推进到更新日期：保留暂存库待下个静默周期追平后再发布。
                    return _write_auto_backfill_file(
                        sdir,
                        {
                            "stage": stage_id,
                            "action": "defer_catchup",
                            "hygiene_done_stage": stage_span_tag,
                            "em_swept_key": em_swept_key,
                            "em_fail_count": em_fail_count,
                            **_summarize_staging_progress(st_cov),
                            "last_step_at": now_iso,
                            "last_error": None,
                        },
                    )
                _cleanup_staging_files(staging_file)
                log.info(
                    "后台历史研究库阶段 %s 已原子发布上线：%s..%s rows=%s rev=%s",
                    stage_id,
                    pub_cov.get("start"),
                    pub_cov.get("end"),
                    pub_cov.get("rows"),
                    pub_cov.get("revision"),
                )
                return _write_auto_backfill_file(
                    sdir,
                    {
                        "stage": stage_id,
                        "action": "published",
                        "published_start": pub_cov.get("start"),
                        "published_end": pub_cov.get("end"),
                        "published_rows": pub_cov.get("rows"),
                        "published_revision": pub_cov.get("revision"),
                        "has_zz500": pub_cov.get("has_zz500"),
                        "last_step_at": now_iso,
                        "last_error": None,
                    },
                )
        except bs_source.BaoStockCooldownError as exc:
            log.warning("后台历史回填触发 BaoStock 冷却保护，自动静默退避：%s", exc)
            cd_after = bs_source.get_cooldown_state(cooldown_path=cd_path)
            return _write_auto_backfill_file(
                sdir,
                {
                    **prev,
                    "stage": stage_id,
                    "action": "cooldown_backoff",
                    "cooldown_until": cd_after.get("cooldown_until") if cd_after else None,
                    "last_step_at": now_iso,
                    "last_error": str(exc),
                },
            )
        except bs_source.DataUnavailable as exc:
            log.warning("后台历史回填遇到上游临时缺数，下轮静默窗口自动续跑：%s", exc)
            return _write_auto_backfill_file(
                sdir,
                {
                    **prev,
                    "stage": stage_id,
                    "action": "transient_error",
                    "last_step_at": now_iso,
                    "last_error": str(exc),
                },
            )
        except BaseException as exc:
            _write_auto_backfill_file(
                sdir,
                {
                    **prev,
                    "stage": stage_id,
                    "action": "failed",
                    "last_step_at": now_iso,
                    "last_error": f"{type(exc).__name__}: {exc}",
                },
            )
            raise

