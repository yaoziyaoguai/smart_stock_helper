"""观市个人版，真实行情的收盘归档和本地服务。"""
import argparse
from collections import OrderedDict
import csv
import io
import hashlib
import json
import logging
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
import zlib
from contextlib import closing, contextmanager
from datetime import date, datetime, time as day_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import db_backend
import live_quant
import scheduler_health
from live_universe import load_members

SHANGHAI = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
DEFAULT_DB = Path.home() / ".guanshi" / "personal.sqlite3"

_COMPACT_JSON_ENCODE = json.JSONEncoder(
    ensure_ascii=False, allow_nan=False, separators=(",", ":")
).encode

# 归档表由触发器保证不可变（archive_immutable_update / archive_immutable_delete）；
# 内部严格只读路径按压缩 BLOB 字节直接寻址复用，并将轻量 compact 与重型 report/snapshot 分池管理防跨尺度 LRU 驱逐。
_RO_CACHE_LOCK = threading.Lock()
_RO_BLOB_CACHE: OrderedDict[bytes, dict] = OrderedDict()
_RO_COMPACT_CACHE: OrderedDict[bytes, dict] = OrderedDict()
_RO_SNAP_CACHE: OrderedDict[bytes, tuple[dict, dict[str, dict], dict[str, dict[str, float]]]] = OrderedDict()
_RO_BLOB_MAX = 512
_RO_COMPACT_MAX = 2048
_RO_SNAP_MAX = 24


def now():
    return datetime.now(SHANGHAI)


def iso_day(value):
    if not isinstance(value, str):
        raise ValueError("日期须为 YYYY-MM-DD 字符串")
    result = date.fromisoformat(value).isoformat()
    if result != value:
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return result


def encoded(value):
    return zlib.compress(_COMPACT_JSON_ENCODE(value).encode("utf-8"), 3)


def decoded(blob):
    raw = blob if isinstance(blob, (bytes, bytearray, memoryview)) else bytes(blob)
    return json.loads(zlib.decompress(raw))


def _decode_readonly_blob(blob) -> dict:
    """按压缩字节寻址解码不可变 report/fundamentals BLOB（仅供内部只读路径使用）。"""
    key = blob if type(blob) is bytes else bytes(blob)
    with _RO_CACHE_LOCK:
        hit = _RO_BLOB_CACHE.get(key)
        if hit is not None:
            _RO_BLOB_CACHE.move_to_end(key)
            return hit
    parsed = json.loads(zlib.decompress(key))
    with _RO_CACHE_LOCK:
        _RO_BLOB_CACHE[key] = parsed
        _RO_BLOB_CACHE.move_to_end(key)
        while len(_RO_BLOB_CACHE) > _RO_BLOB_MAX:
            _RO_BLOB_CACHE.popitem(last=False)
    return parsed


def _decode_readonly_compact(blob) -> dict:
    """大容量独立 LRU 缓存解码不可变 compact BLOB（支持 >=2000 交易日连续扫描 100% 命中不颠簸）。"""
    key = blob if type(blob) is bytes else bytes(blob)
    with _RO_CACHE_LOCK:
        hit = _RO_COMPACT_CACHE.get(key)
        if hit is not None:
            _RO_COMPACT_CACHE.move_to_end(key)
            return hit
    parsed = json.loads(zlib.decompress(key))
    with _RO_CACHE_LOCK:
        _RO_COMPACT_CACHE[key] = parsed
        _RO_COMPACT_CACHE.move_to_end(key)
        while len(_RO_COMPACT_CACHE) > _RO_COMPACT_MAX:
            _RO_COMPACT_CACHE.popitem(last=False)
    return parsed


def _index_snapshot_by_code(snap: dict) -> dict[str, dict]:
    by_code = {s["code"]: s for s in snap["stocks"]}
    tracking = snap.get("tracking_quotes")
    if tracking:
        for s in tracking:
            c = s["code"]
            if c not in by_code:
                by_code[c] = s
    return by_code


def _build_immutable_adj_by_code(snap: dict, by_code: dict[str, dict]) -> dict[str, dict[str, float]]:
    snap_day = snap.get("date")
    adj_by_code: dict[str, dict[str, float]] = {}
    for c_code, s_bar in by_code.items():
        m: dict[str, float] = {}
        hist = s_bar.get("history")
        if isinstance(hist, list):
            for item in hist:
                adj = item.get("adjusted_close")
                if adj is not None:
                    f_adj = float(adj)
                    if f_adj > 0.0:
                        m[item["date"]] = f_adj
        bar_day = s_bar.get("date") or snap_day
        if bar_day and bar_day not in m:
            adj_top = s_bar.get("adjusted_close")
            if adj_top is not None:
                f_top = float(adj_top)
                if f_top > 0.0:
                    m[bar_day] = f_top
        adj_by_code[c_code] = m
    return adj_by_code


def _decode_readonly_snapshot(blob) -> tuple[dict, dict[str, dict], dict[str, dict[str, float]]]:
    """按内容寻址解码不可变 300 股日线快照，在入池前一次性构建固定只读代码索引与复权价格映射（零运行期共享字典写竞态）。"""
    key = blob if type(blob) is bytes else bytes(blob)
    with _RO_CACHE_LOCK:
        hit = _RO_SNAP_CACHE.get(key)
        if hit is not None:
            _RO_SNAP_CACHE.move_to_end(key)
            return hit
    snap = json.loads(zlib.decompress(key))
    by_code = _index_snapshot_by_code(snap)
    adj_by_code = _build_immutable_adj_by_code(snap, by_code)
    entry = (snap, by_code, adj_by_code)
    with _RO_CACHE_LOCK:
        _RO_SNAP_CACHE[key] = entry
        _RO_SNAP_CACHE.move_to_end(key)
        while len(_RO_SNAP_CACHE) > _RO_SNAP_MAX:
            _RO_SNAP_CACHE.popitem(last=False)
    return entry


def connect(path, *, user_schema=None):
    return db_backend.connect(path, user_schema=user_schema)


@contextmanager
def transaction(db):
    with db_backend.transaction(db):
        yield


def initialize(path):
    if db_backend.is_postgres_target(path):
        import auth_service
        with closing(connect(path)) as db:
            db_backend.init_pg_core(db)
            auth_service.ensure_auth_schema(db)
        auth_service.bootstrap_from_env(path)
        return
    import live_ledger
    import live_model
    import live_pools
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS archives(
                day TEXT PRIMARY KEY, mode TEXT NOT NULL, strategy TEXT NOT NULL,
                created TEXT NOT NULL, fingerprint TEXT NOT NULL, verified INTEGER NOT NULL, origin TEXT NOT NULL, snapshot BLOB NOT NULL, compact BLOB NOT NULL, report BLOB NOT NULL);
            CREATE TRIGGER IF NOT EXISTS archive_immutable_update BEFORE UPDATE ON archives
                BEGIN SELECT RAISE(ABORT,'日报已封存'); END;
            CREATE TRIGGER IF NOT EXISTS archive_immutable_delete BEFORE DELETE ON archives
                BEGIN SELECT RAISE(ABORT,'日报已封存'); END;
            CREATE TABLE IF NOT EXISTS attempts(
                id INTEGER PRIMARY KEY, day TEXT NOT NULL, at TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS holdouts(
                id INTEGER PRIMARY KEY, starts TEXT NOT NULL, ends TEXT NOT NULL,
                registered TEXT NOT NULL, fingerprint TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS holdout_immutable_update BEFORE UPDATE ON holdouts
                BEGIN SELECT RAISE(ABORT,'验证区间已登记'); END;
            CREATE TRIGGER IF NOT EXISTS holdout_immutable_delete BEFORE DELETE ON holdouts
                BEGIN SELECT RAISE(ABORT,'验证区间已登记'); END;
            CREATE TABLE IF NOT EXISTS fundamentals(
                code TEXT NOT NULL, day TEXT NOT NULL, fetched TEXT NOT NULL, result BLOB NOT NULL,
                PRIMARY KEY(code,day));
            CREATE TABLE IF NOT EXISTS strategy_settings(id INTEGER PRIMARY KEY CHECK(id=1), budget REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS subscriptions(name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS research_experiments(
                id TEXT PRIMARY KEY, asof TEXT NOT NULL, horizon INTEGER NOT NULL,
                model_name TEXT NOT NULL, created TEXT NOT NULL, result BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS list_versions(
                name TEXT NOT NULL, starts TEXT NOT NULL, members TEXT NOT NULL,
                PRIMARY KEY(name,starts));
            CREATE TABLE IF NOT EXISTS watchlist(
                code TEXT PRIMARY KEY, name TEXT NOT NULL, added_date TEXT NOT NULL REFERENCES archives(day),
                horizon INTEGER NOT NULL, reason TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trading_calendar(
                day TEXT PRIMARY KEY, is_open INTEGER NOT NULL CHECK (is_open IN (0, 1)),
                source TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS runtime_state(
                id INTEGER PRIMARY KEY CHECK (id = 1), stage TEXT, day TEXT,
                status TEXT, message TEXT, next_retry_at TEXT, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS selection_observations(
                day TEXT NOT NULL, version TEXT NOT NULL, recorded_at TEXT NOT NULL,
                revision TEXT NOT NULL, ranking TEXT NOT NULL, PRIMARY KEY(day, version));
            CREATE TRIGGER IF NOT EXISTS selection_immutable_update BEFORE UPDATE ON selection_observations
                BEGIN SELECT RAISE(ABORT,'前瞻排名已封存'); END;
            CREATE TRIGGER IF NOT EXISTS selection_immutable_delete BEFORE DELETE ON selection_observations
                BEGIN SELECT RAISE(ABORT,'前瞻排名已封存'); END;
            CREATE TABLE IF NOT EXISTS industry_classifications(
                code TEXT NOT NULL, standard TEXT NOT NULL, industry TEXT NOT NULL,
                effective_date TEXT NOT NULL, observed_at TEXT NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY(code, standard, effective_date));
            CREATE TABLE IF NOT EXISTS pending_backfill_days(
                day TEXT PRIMARY KEY, discovered_at TEXT NOT NULL, last_error TEXT, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS decision_notes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_date TEXT NOT NULL REFERENCES archives(day),
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                horizon INTEGER NOT NULL CHECK (horizon IN (5, 20, 120)),
                stance TEXT NOT NULL CHECK (stance IN ('watch', 'skip', 'simulate')),
                reason_tag TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                report_sha256 TEXT NOT NULL,
                is_retrospective INTEGER NOT NULL CHECK (is_retrospective IN (0, 1)),
                created_at TEXT NOT NULL,
                reviewed_at TEXT,
                UNIQUE(report_date, code, horizon));
        """)
        live_ledger.init_ledger(db)
        live_model.init_model(db)
        live_pools.init_pools(db)
        import auth_service
        auth_service.ensure_auth_schema(db)
    auth_service.bootstrap_from_env(path)


def latest(db):
    return db.execute("SELECT MAX(day) FROM archives").fetchone()[0]


class NotFound(LookupError):
    pass


def get_blob(db, day, field):
    # 列名只由内部调用方选择。
    row = db.execute(f"SELECT {field} FROM archives WHERE day=?", (day,)).fetchone()
    if row is None:
        raise NotFound("该日没有完整归档")
    return decoded(row[0])


def _has_table(db, name):
    return db_backend.has_table(db, name)


def _user_schemas(db):
    if not db_backend.is_postgres_conn(db) or not _has_table(db, "auth_users"):
        return []
    rows = db.execute(
        "SELECT schema_name FROM public.auth_users WHERE schema_name IS NOT NULL ORDER BY id ASC"
    ).fetchall()
    return [str(r[0]) for r in rows]


def save_calendar(db, cal_map, *, source="BaoStock", overwrite=True):
    """持久化逐日开休市交易日历（cal_map: {YYYY-MM-DD: bool}）。"""
    if not cal_map or not _has_table(db, "trading_calendar"):
        return
    stamp = now().isoformat(timespec="seconds")
    rows = [(iso_day(day), 1 if opened else 0, source, stamp) for day, opened in sorted(cal_map.items())]
    conflict = (
        "ON CONFLICT(day) DO UPDATE SET is_open=excluded.is_open, source=excluded.source, updated_at=excluded.updated_at"
        if overwrite
        else "ON CONFLICT(day) DO NOTHING"
    )
    db.executemany(
        f"INSERT INTO trading_calendar(day,is_open,source,updated_at) VALUES(?,?,?,?) {conflict}",
        rows,
    )


def _seed_calendar_from_market_dates(db, market_dates, *, has_calendar_table=None):
    if not market_dates:
        return
    if has_calendar_table is None:
        has_calendar_table = _has_table(db, "trading_calendar")
    if not has_calendar_table:
        return
    open_set = {iso_day(d) for d in market_dates}
    min_s = min(open_set)
    max_s = max(open_set)
    start_d = date.fromisoformat(min_s)
    end_d = date.fromisoformat(max_s)
    expected = (end_d - start_d).days + 1
    existing_cnt = int(db.execute(
        "SELECT COUNT(*) FROM trading_calendar WHERE day BETWEEN ? AND ?",
        (min_s, max_s),
    ).fetchone()[0])
    if existing_cnt == expected:
        return
    stamp = now().isoformat(timespec="seconds")
    rows = []
    cur = start_d
    one_day = timedelta(days=1)
    while cur <= end_d:
        key = cur.isoformat()
        rows.append((key, 1 if key in open_set else 0, "snapshot_market_dates", stamp))
        cur += one_day
    db.executemany(
        "INSERT INTO trading_calendar(day,is_open,source,updated_at) VALUES(?,?,?,?) ON CONFLICT(day) DO NOTHING",
        rows,
    )


def _calendar_covers(db, start_day, end_day):
    if start_day > end_day or not _has_table(db, "trading_calendar"):
        return False
    expected = (date.fromisoformat(end_day) - date.fromisoformat(start_day)).days + 1
    found = int(db.execute(
        "SELECT COUNT(*) FROM trading_calendar WHERE day BETWEEN ? AND ?",
        (start_day, end_day),
    ).fetchone()[0])
    return found == expected


def _calendar_sync_end(day):
    d = date.fromisoformat(day)
    year_end = date(d.year, 12, 31)
    return min(year_end, d + timedelta(days=45)).isoformat()


def sync_calendar(path, start, end):
    """拉取并缓存 [start, end] 闭区间的交易所开休市日历。"""
    from provider_baostock import calendar_map, DataUnavailable
    start = iso_day(start)
    end = iso_day(end)
    d_end = date.fromisoformat(end)
    cal = calendar_map(start, end)
    # 岁末尝试多同步次年一月前 20 天；若次年日历尚未公布则保留本年已确认部分，不猜测次年开市日。
    if d_end.month == 12 and d_end.day >= 20:
        next_start = (d_end + timedelta(days=1)).isoformat()
        next_end = date(d_end.year + 1, 1, 20).isoformat()
        try:
            cal.update(calendar_map(next_start, next_end))
        except DataUnavailable:
            pass
    with closing(connect(path)) as db, transaction(db):
        save_calendar(db, cal, source="BaoStock", overwrite=True)
    return {"start": min(cal), "end": max(cal), "days": len(cal)}


def next_trade_date(db, report_day):
    """基于本地缓存的交易所日历返回 report_day 后的首个开市日；日历未覆盖到下一开市日时返回 None。"""
    iso_day(report_day)
    if db is None or not _has_table(db, "trading_calendar"):
        return None
    rows = db.execute(
        "SELECT day, is_open FROM trading_calendar WHERE day > ? ORDER BY day ASC",
        (report_day,),
    ).fetchall()
    cached = {row[0]: int(row[1]) for row in rows}
    cursor = date.fromisoformat(report_day) + timedelta(days=1)
    while True:
        key = cursor.isoformat()
        if key not in cached:
            return None
        if cached[key] == 1:
            return key
        cursor += timedelta(days=1)


def order_window(report_day, stamp, db=None):
    """判断 stamp 是否仍早于 report_day 后下一个交易日 09:15（上海时间）。"""
    iso_day(report_day)
    if db is not None:
        next_open = next_trade_date(db, report_day)
        if next_open is None:
            return False
        return stamp < datetime.combine(date.fromisoformat(next_open), day_time(9, 15), tzinfo=SHANGHAI)
    # 纯日期调用未提供数据库连接时，沿用跳过周六、周日的工作日近似。
    d = date.fromisoformat(report_day) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return stamp < datetime.combine(d, day_time(9, 15), tzinfo=SHANGHAI)


def missing_trading_days(db, before_day):
    """返回首个已归档日至 before_day 之间（不含两端）已确认开市但尚未归档的交易日，并合并持久化的待补清单。"""
    iso_day(before_day)
    found = set()
    first_day = db.execute("SELECT MIN(day) FROM archives").fetchone()[0]
    if first_day is not None and _has_table(db, "trading_calendar"):
        rows = db.execute(
            """
            SELECT tc.day FROM trading_calendar tc
            LEFT JOIN archives a ON a.day = tc.day
            WHERE tc.is_open = 1 AND tc.day > ? AND tc.day < ? AND a.day IS NULL
            ORDER BY tc.day ASC
            """,
            (first_day, before_day),
        ).fetchall()
        found.update(row[0] for row in rows)
    if _has_table(db, "pending_backfill_days"):
        rows = db.execute(
            """
            SELECT p.day FROM pending_backfill_days p
            LEFT JOIN archives a ON a.day = p.day
            WHERE p.day < ? AND a.day IS NULL
            ORDER BY p.day ASC
            """,
            (before_day,),
        ).fetchall()
        found.update(row[0] for row in rows)
    return sorted(found)


def _sync_pending_backfill_days(db, days, *, failed_day=None, error_msg=None):
    """将待补漏跑日持久化到数据库，确保今晚前瞻冻结后即便进程重启也不丢失旧漏跑日。"""
    if not _has_table(db, "pending_backfill_days"):
        return
    stamp = now().isoformat(timespec="seconds")
    archived = {r[0] for r in db.execute("SELECT day FROM archives")}
    if archived:
        db.execute(
            "DELETE FROM pending_backfill_days WHERE day IN (SELECT day FROM archives)"
        )
    for d in days:
        if d in archived:
            continue
        db.execute(
            """
            INSERT INTO pending_backfill_days(day, discovered_at, last_error, updated_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(day) DO UPDATE SET
                last_error = CASE WHEN excluded.last_error IS NOT NULL THEN excluded.last_error ELSE pending_backfill_days.last_error END,
                updated_at = excluded.updated_at
            """,
            (d, stamp, error_msg if d == failed_day else None, stamp),
        )


def affected_orders(db, today):
    """统计因存在未归档漏跑交易日而受影响的待撮合手动/自动委托笔数。"""
    missed = missing_trading_days(db, today)
    if not missed:
        return {"manual_pending": 0, "auto_pending": 0, "total": 0}
    first_missed = missed[0]
    manual_cnt = int(db.execute(
        "SELECT COUNT(*) FROM manual_orders WHERE status='pending' AND submitted_date < ?",
        (first_missed,),
    ).fetchone()[0])
    auto_cnt = int(db.execute(
        "SELECT COUNT(*) FROM auto_orders WHERE status='pending' AND submitted_date < ?",
        (first_missed,),
    ).fetchone()[0])
    return {"manual_pending": manual_cnt, "auto_pending": auto_cnt, "total": manual_cnt + auto_cnt}


def set_runtime_state(db, *, stage, day, state, message, next_retry_at=None):
    if not _has_table(db, "runtime_state"):
        return
    db.execute(
        """
        INSERT INTO runtime_state(id,stage,day,status,message,next_retry_at,updated_at)
        VALUES(1,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            stage=excluded.stage, day=excluded.day, status=excluded.status,
            message=excluded.message, next_retry_at=excluded.next_retry_at,
            updated_at=excluded.updated_at
        """,
        (stage, day, state, message, next_retry_at, now().isoformat(timespec="seconds")),
    )


def get_runtime_state(db):
    if not _has_table(db, "runtime_state"):
        return None
    row = db.execute("SELECT stage,day,status,message,next_retry_at,updated_at FROM runtime_state WHERE id=1").fetchone()
    return dict(row) if row is not None else None


def status(db):
    days = [r[0] for r in db.execute("SELECT day FROM archives ORDER BY day DESC")]
    row = db.execute("SELECT day AS date,at,status,message FROM attempts ORDER BY id DESC LIMIT 1").fetchone()
    clock = now()
    today = clock.date().isoformat()
    open_for_orders = False
    next_open = None
    order_deadline = None
    window_state = "empty"
    window_note = "等待首次盘后实时归档后即可提交委托。"
    if days:
        latest_day = days[0]
        mode = db.execute("SELECT mode FROM archives WHERE day=?", (latest_day,)).fetchone()[0]
        next_open = next_trade_date(db, latest_day)
        order_deadline = f"{next_open} 09:15" if next_open is not None else None
        if mode != "forward":
            window_state = "backfill_only"
            window_note = "最新归档为历史回填，仅收盘后的最新前瞻日报可提交模拟委托。"
        elif next_open is None:
            window_state = "unconfirmed"
            window_note = "下一交易日历待确认，暂未开放模拟委托。"
        else:
            open_for_orders = order_window(latest_day, clock, db=db)
            if open_for_orders:
                window_state = "open"
                window_note = f"可提交至 {order_deadline}（上海时间）。"
            else:
                window_state = "closed"
                window_note = f"已超过 {order_deadline} 截止时间，等待今日收盘实时归档。"
    missed = missing_trading_days(db, today)
    affected = affected_orders(db, today)
    return {
        "latest": days[0] if days else None,
        "dates": days,
        "last_attempt": dict(row) if row else None,
        "order_open": open_for_orders,
        "next_trade_date": next_open,
        "order_deadline": order_deadline,
        "order_window_state": window_state,
        "order_window_note": window_note,
        "missed_days": missed,
        "affected_orders": affected,
        "runtime": get_runtime_state(db),
    }


def attempt(db, day, state, message):
    db.execute("INSERT INTO attempts(day,at,status,message) VALUES(?,?,?,?)", (day, now().isoformat(), state, message))


def fingerprint():
    import live_ledger
    digest = hashlib.sha256()
    for module in (live_quant, live_ledger):
        digest.update(hashlib.sha256(Path(module.__file__).read_bytes()).digest())
    return digest.hexdigest()


def register_holdout(db, start, end):
    import live_research
    iso_day(start)
    iso_day(end)
    if start > end:
        raise ValueError("验证起止日期颠倒")
    fp = fingerprint()
    with transaction(db):
        research = live_research.status(live_research.research_path(db))
        if research.get("warmup_start") is not None and start <= research["end"] and end >= research["warmup_start"]:
            raise ValueError("研究库已收录或正在采集这段行情，不能事后登记为独立验证区间")
        exists = db.execute("SELECT 1 FROM archives WHERE day BETWEEN ? AND ? LIMIT 1", (start, end)).fetchone()
        attempted = db.execute("SELECT 1 FROM attempts WHERE day BETWEEN ? AND ? LIMIT 1", (start, end)).fetchone()
        overlaps = db.execute("SELECT 1 FROM holdouts WHERE starts<=? AND ends>=?", (end, start)).fetchone()
        if exists or attempted or overlaps:
            raise ValueError("所选期间已采集、尝试采集或登记，不能事后设为独立验证区间")
        db.execute("INSERT INTO holdouts(starts,ends,registered,fingerprint) VALUES(?,?,?,?)",
                   (start, end, now().isoformat(), fp))
    return {"starts": start, "ends": end, "fingerprint": fp}


def _load_study_inputs(db, through, *, readonly: bool):
    rows = db.execute("SELECT day,compact,mode,strategy,verified,fingerprint,created,origin FROM archives WHERE day<=? ORDER BY day", (through,))
    series, forward, independent = [], [], []
    lock = fingerprint()
    windows = db.execute("SELECT starts,ends,registered FROM holdouts WHERE fingerprint=?", (lock,)).fetchall()
    decode_fn = _decode_readonly_compact if readonly else decoded
    for row in rows:
        point = decode_fn(row["compact"])
        series.append(point)
        if row["fingerprint"] != lock or not row["verified"]:
            continue
        if row["mode"] == "forward" and row["strategy"] == live_quant.STRATEGY_VERSION:
            forward.append(row["day"])
        elif row["origin"] == "provider" and any(w["starts"] <= row["day"] <= w["ends"] and w["registered"] < row["created"] for w in windows):
            independent.append(row["day"])
    continuity(series)
    return series, forward, independent


def _study_inputs_readonly(db, through):
    return _load_study_inputs(db, through, readonly=True)


def study_inputs(db, through):
    return _load_study_inputs(db, through, readonly=False)


def study(db, through):
    series, forward, independent = _study_inputs_readonly(db, through)
    return live_quant.backtest(series, forward_dates=forward, independent_dates=independent)


def allocation(db, horizon, through=None):
    day = latest(db) if through is None else db.execute(
        "SELECT MAX(day) FROM archives WHERE day<=?", (iso_day(through),)
    ).fetchone()[0]
    if day is None:
        return {"available": False, "description": "尚无可用于比较的真实归档。"}
    try:
        series, forward, independent = _study_inputs_readonly(db, day)
    except ArchiveGap as exc:
        return {"available": False, "description": str(exc)}
    result = live_quant.compare_allocation(series, horizon=horizon, forward_dates=forward, independent_dates=independent)
    return dict(result, available=True)


def persist(db, snapshot, *, mode, membership, at, origin="provider"):
    import live_ledger
    day = iso_day(snapshot["date"])
    if mode not in {"forward", "backfill"}:
        raise ValueError("归档类别无效")
    if mode == "forward" and (at.date().isoformat() != day or at.time() < day_time(15) or membership is None or origin != "provider"):
        raise ValueError("前瞻归档须为当日收盘后并核对过当日名单")
    stocks = snapshot["stocks"]
    if len(stocks) != 300 or len({s["code"] for s in stocks}) != 300:
        raise ValueError("沪深300行情不完整，本次未归档")
    fp = fingerprint()
    with transaction(db):
        existing = db.execute("SELECT report FROM archives WHERE day=?", (day,)).fetchone()
        if existing:
            return decoded(existing[0])
        previous = db.execute("SELECT MAX(day) FROM archives WHERE day<?", (day,)).fetchone()[0]
        evidence = None
        evidence_note = "尚无已完成的独立验证期"
        prior_inputs = None
        if membership is not None and origin == "provider" and previous is not None and previous == snapshot["previous_trading_date"]:
            try:
                prior_inputs = _study_inputs_readonly(db, previous)
                series_p, forward_p, independent_p = prior_inputs
                evidence = live_quant.backtest(series_p, forward_dates=forward_p, independent_dates=independent_p)
                evidence_note = "按已归档的连续交易日核验"
            except ArchiveGap as exc:
                evidence_note = str(exc)
        elif previous is not None and previous != snapshot["previous_trading_date"]:
            evidence_note = "前一交易日归档缺失，本日只提供观察排名"
        elif mode == "backfill":
            evidence_note = "历史资料仅作研究，未参与独立验证的回填只显示观察排名"
        ranking = live_quant.rank_day(snapshot, evidence=evidence)
        report = dict(date=day, source=snapshot["source"], universe=snapshot["universe"],
                      snapshot_date=snapshot["snapshot_date"], stock_count=len(stocks),
                      strategy_version=live_quant.STRATEGY_VERSION, rankings=ranking, mode=mode,
                      membership=membership, origin=origin, universe_precision=snapshot["universe_precision"],
                      evidence_note=evidence_note, created_at=at.isoformat())
        setting = db.execute("SELECT budget FROM strategy_settings WHERE id=1").fetchone()
        if setting is not None and mode == "forward":
            if previous is not None and previous == snapshot["previous_trading_date"] and evidence is not None:
                series, forward, independent = prior_inputs if prior_inputs is not None else _study_inputs_readonly(db, previous)
                frozen = {r["day"]: _decode_readonly_blob(r["report"])["rankings"] for r in db.execute(
                    "SELECT day,report FROM archives WHERE day<? ORDER BY day",(day,))}
            else:
                series, forward, independent, frozen = [], [], [], {}
            report["auto_allocation"] = live_quant.auto_allocation_plan(
                series, frozen, ranking, budget_fraction=setting["budget"],
                forward_dates=forward, independent_dates=independent)
        compact = live_quant.compact_day(snapshot)
        continuous = previous == snapshot["previous_trading_date"]
        schemas = _user_schemas(db)
        if schemas:
            # 多用户 PostgreSQL 模式：共享自动账本在 public 推进，各用户手动账本在同一事务内按独立 Schema 原子推进。
            live_ledger.advance(
                db, snapshot, report, forward=mode == "forward", consecutive=continuous,
                include_manual=False, include_auto=True,
            )
            if setting is not None and mode == "forward":
                report["planned_buys"] = live_ledger.planned_buys(db, day)
            for schema_name in schemas:
                db.set_search_path(schema_name, "public", local=True)
                live_ledger.advance(
                    db, snapshot, report, forward=mode == "forward", consecutive=continuous,
                    include_manual=True, include_auto=False,
                )
            db.set_search_path("public", local=True)
        else:
            live_ledger.advance(db, snapshot, report, forward=mode == "forward", consecutive=continuous)
            if setting is not None and mode == "forward":
                report["planned_buys"] = live_ledger.planned_buys(db, day)
        snap_blob = encoded(snapshot)
        compact_blob = encoded(compact)
        report_blob = encoded(report)
        db.execute("INSERT INTO archives VALUES(?,?,?,?,?,?,?,?,?,?)", (day, mode, live_quant.STRATEGY_VERSION,
                   at.isoformat(), fp, int(membership is not None), origin, snap_blob, compact_blob, report_blob))
        tables = db_backend.list_tables(db)
        if "pending_backfill_days" in tables:
            db.execute("DELETE FROM pending_backfill_days WHERE day=?", (day,))
        if "market_dates" in snapshot and snapshot["market_dates"]:
            _seed_calendar_from_market_dates(db, snapshot["market_dates"], has_calendar_table=("trading_calendar" in tables))
        attempt(db, day, "ready", "已归档" if mode == "forward" else "已归档历史回填")
        return decoded(report_blob)


class ArchiveGap(ValueError):
    pass


def continuity(points):
    previous = None
    for point in points:
        if previous is not None and point["previous_trading_date"] != previous:
            raise ArchiveGap(f"归档不连续：{point['date']} 之前缺少交易日 {point['previous_trading_date']}，暂停计算成绩")
        previous = point["date"]


def validate_snapshot(snapshot, day):
    if snapshot["date"] != day or snapshot["source"] != "BaoStock" or snapshot["universe"] != "沪深300":
        raise ValueError("行情日期、来源或名单与本次任务不符")


def collect(path, day, members_file=None, import_file=None):
    from provider_baostock import collect_day, trading_days, NotTradingDay, DataUnavailable, TRACKING_ETF
    from urllib.error import URLError
    import xlrd
    iso_day(day)
    started = now()
    today = started.date().isoformat()
    if day > today or (day == today and started.time() < day_time(15)):
        raise ValueError("只能采集已收盘的交易日")
    with closing(connect(path)) as db:
        saved = db.execute("SELECT mode FROM archives WHERE day=?", (day,)).fetchone()
        if saved:
            return {"date": day, "status": "already_archived", "mode": saved[0]}
        attempt(db, day, "running", "正在取得当日行情")
        try:
            members = membership = None
            if members_file is not None or (day == today and import_file is None):
                if import_file is None and not trading_days(day, day):
                    raise NotTradingDay(f"{day} 休市")
                members, membership = load_members(day, members_file)
            if import_file is not None:
                with open(import_file, encoding="utf-8") as f:
                    snapshot = json.load(f)
            else:
                previous = db.execute("SELECT snapshot FROM archives WHERE day<? ORDER BY day DESC LIMIT 1", (day,)).fetchone()
                import live_ledger
                tracked = set(live_ledger.tracked_codes(db))
                tracked.add(TRACKING_ETF)
                for schema_name in _user_schemas(db):
                    s = db_backend.validate_schema_name(schema_name, user_only=True)
                    rows = db.execute(
                        f"SELECT code FROM {s}.manual_lots WHERE quantity > 0 "
                        f"UNION SELECT code FROM {s}.manual_orders WHERE status = 'pending'"
                    ).fetchall()
                    tracked.update(str(r[0]) for r in rows)
                track = sorted(tracked)
                snapshot = collect_day(day, previous=decoded(previous[0]) if previous else None,
                                       members=members, track_codes=track)
            validate_snapshot(snapshot, day)
            if members is not None and {s["code"] for s in snapshot["stocks"]} != set(members):
                raise ValueError("实际行情与指定日的中证名单不一致")
            ended = now()
            forward = day == ended.date().isoformat() and import_file is None and membership is not None
            mode = "forward" if forward else "backfill"
            report = persist(db, snapshot, mode=mode, membership=membership, at=ended, origin="import" if import_file else "provider")
        except NotTradingDay as exc:
            attempt(db, day, "closed", str(exc))
            return {"date": day, "status": "closed"}
        except (ValueError, DataUnavailable, OSError, URLError, xlrd.XLRDError) as exc:
            attempt(db, day, "failed", str(exc))
            raise
        if import_file is None:
            sync_end = _calendar_sync_end(day)
            if not _calendar_covers(db, day, sync_end):
                try:
                    sync_calendar(path, day, sync_end)
                except (DataUnavailable, OSError) as exc:
                    # 当日行情与归档已落盘，日历未能覆盖未来日期时保留“待确认”状态，由下次调度继续同步。
                    logging.getLogger("guanshi").warning("交易日历未来区间暂未同步：%s", exc)
        return {"date": day, "status": "ready", "mode": mode, "stock_count": report["stock_count"]}


def summary(db, horizon, through=None, method="momentum", start=None):
    import live_research
    path = live_research.research_path(db)
    info = live_research.status(path)
    if through is None:
        dates = [d for d in (latest(db), info.get("end")) if d is not None]
        through = max(dates) if dates else None
    else:
        through = iso_day(through)
    if start is not None:
        start = iso_day(start)
    comparison = live_research.comparison(path, info, through, horizon, method, start)
    end = db.execute("SELECT MAX(day) FROM archives WHERE day<=?", (through,)).fetchone()[0]
    shared = dict(horizon=horizon, asof=through, archive_through=end, comparison=comparison)
    empty = dict(shared, periods=0, completed=0, net_return=None, max_drawdown=None, records=[])
    if end is None:
        return dict(empty, description="尚无真实归档")
    try:
        result = study(db, end)["horizons"][str(horizon)]
    except ArchiveGap as exc:
        return dict(empty, description=str(exc))
    periods = result["periods"]
    return dict(shared, periods=len(periods), completed=result["completed_periods"],
                net_return=result["net_return"], max_drawdown=result["max_drawdown"],
                description="根据历史截面试算排名靠前的股票；交易费用采用研究假设。周快照回填可能遗漏周内临时调样。",
                records=[dict(date=p["signal_date"], detail=p["status"]) for p in reversed(periods)],
                details=result)


_UNSET = object()


def personal_changes(db, day, *, _report=None, _snap=None, _prior_report=_UNSET, _watch_rows=None):
    if _report is None or _snap is None:
        arch_row = db.execute("SELECT report, snapshot FROM archives WHERE day=?", (day,)).fetchone()
        if arch_row is None:
            raise NotFound("该日没有完整归档")
        current = _decode_readonly_blob(arch_row["report"]) if _report is None else _report
        snap = _decode_readonly_snapshot(arch_row["snapshot"])[0] if _snap is None else _snap
    else:
        current = _report
        snap = _snap
    previous = snap["previous_trading_date"]
    answer = dict(date=day, prior_date=previous, items=[], description="按当前自选和当日收盘模拟持仓，对照相邻两份日报。")
    if _prior_report is _UNSET:
        saved = db.execute("SELECT report FROM archives WHERE day=?", (previous,)).fetchone()
        if saved is None:
            answer.update(prior_date=None, description="上一交易日没有完整日报，无法比较变动。")
            return answer
        old = _decode_readonly_blob(saved[0])
    else:
        if _prior_report is None:
            answer.update(prior_date=None, description="上一交易日没有完整日报，无法比较变动。")
            return answer
        old = _prior_report

    items = (
        _watch_rows
        if _watch_rows is not None
        else db.execute(
            "SELECT code,horizon,name,added_date FROM watchlist WHERE added_date<=? ORDER BY added_date DESC, code",
            (day,),
        ).fetchall()
    )
    calendar = snap["market_dates"]
    cal_len = len(calendar)
    for item in items:
        h = item["horizon"]
        if cal_len > h and calendar[-h-1] == item["added_date"]:
            answer["items"].append(dict(code=item["code"],name=item["name"],horizon=h,kind="观察到期",detail=f"自选时设定的{h}个交易日观察期今日到期"))
    watched_by_h: dict[int, list[tuple[str, str]]] = {}
    seen_watched: dict[tuple[str, int], str] = {}
    for r in items:
        seen_watched[(r["code"], r["horizon"])] = r["name"]
    for r in db.execute("""SELECT code,name FROM manual_orders WHERE status='filled' AND settled_date<=?
            GROUP BY code,name HAVING SUM(CASE side WHEN 'buy' THEN quantity ELSE -quantity END)>0""",(day,)):
        c_code = r["code"]
        c_name = r["name"]
        for horizon in live_quant.HORIZONS:
            seen_watched[(c_code, horizon)] = c_name
    for (c_code, h), c_name in seen_watched.items():
        bucket = watched_by_h.get(h)
        if bucket is None:
            bucket = []
            watched_by_h[h] = bucket
        bucket.append((c_code, c_name))

    if watched_by_h:
        for horizon in live_quant.HORIZONS:
            h_list = watched_by_h.get(horizon)
            if not h_list:
                continue
            h_key = str(horizon)
            before = {r["code"]: (r["rank"] <= 3, r["decision"]) for r in old["rankings"][h_key]}
            after = {r["code"]: (r["rank"] <= 3, r["decision"]) for r in current["rankings"][h_key]}
            for code, name in h_list:
                b_st = before.get(code)
                a_st = after.get(code)
                if b_st == a_st:
                    continue
                if a_st is None:
                    detail = "今日退出可比较名单"
                elif b_st is None:
                    detail = "今日重新进入可比较名单"
                elif b_st[1] != a_st[1]:
                    detail = "今日通过买入门槛" if a_st[1] == "consider" else "今日降为观察"
                else:
                    detail = "今日进入前三" if a_st[0] else "今日跌出前三"
                answer["items"].append(dict(code=code,name=name,horizon=horizon,kind="判断变化",detail=detail))

    if current["mode"] == "forward":
        subscribed = {r[0] for r in db.execute("SELECT name FROM subscriptions")}
        if subscribed:
            import live_pools
            today_pools = [current, *live_pools._pool_summary_readonly(db,day)["pools"]]
            prior_pools = [old, *live_pools._pool_summary_readonly(db,previous)["pools"]]
            by_name = {(p["name"] if "name" in p else p["universe"]):p for p in prior_pools}
            for pool in today_pools:
                name = pool["name"] if "name" in pool else pool["universe"]
                if name not in subscribed or name not in by_name:
                    continue
                for h in live_quant.HORIZONS:
                    prior = {r["code"] for r in by_name[name]["rankings"][str(h)][:3]}
                    for r in pool["rankings"][str(h)][:3]:
                        if r["code"] not in prior:
                            answer["items"].append(dict(code=r["code"],name=r["name"],horizon=h,kind="订阅名单",detail=f"{name}本期新进入前三"))
    return answer


def _board_label(code):
    if code.startswith("sh.688"):
        return "科创板（sh.688）"
    if code.startswith("sz.30"):
        return "创业板（sz.30）"
    if code.startswith("sh.60"):
        return "沪市主板（sh.60）"
    if code.startswith("sz.00"):
        return "深市主板（sz.00）"
    return "其他板块"


def _industry_time(value):
    # 只知道日期时保守地按当日结束处理，避免把盘后披露带进盘中。
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), day_time.max)
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(SHANGHAI).replace(tzinfo=None) if stamp.tzinfo else stamp


def industry_labels(rows, day, *cutoffs):
    """按上海时间选择各股在决策当时已生效、可见的最新有效行业。"""
    limit = min(_industry_time(stamp) for stamp in (day, *cutoffs) if stamp is not None)
    labels, ranks = {}, {}
    for row in rows:
        if row["industry"] in (None, "", "—", "未知") or row["effective_date"] > day:
            continue
        seen = _industry_time(row["observed_at"])
        if seen > limit:
            continue
        code = row["code"]
        rank = (row["effective_date"], seen)
        if code not in ranks or rank > ranks[code]:
            labels[code], ranks[code] = row, rank
    return labels


def stored_industries(db, day, *, as_of=None, has_table=None, archive_at=None):
    if has_table is False or (has_table is None and not _has_table(db, "industry_classifications")):
        return {}
    if archive_at is None and _has_table(db, "archives"):
        archive = db.execute("SELECT created FROM archives WHERE day=?", (day,)).fetchone()
        archive_at = archive[0] if archive else None
    rows = db.execute("""SELECT code,industry,standard,effective_date,observed_at,source
                         FROM industry_classifications WHERE effective_date<=? ORDER BY standard""", (day,))
    return industry_labels(rows, day, as_of, archive_at)


def _industries_map_for_day(db, day, *, has_table=None, archive_at=None):
    rows = stored_industries(db, day, has_table=has_table, archive_at=archive_at)
    return {code: {"industry": f"{r['industry']}（{r['standard']}）", "source": r["source"],
                   "effective_date": r["effective_date"]} for code, r in rows.items()}


def _industry_for(db, code, day):
    return _industries_map_for_day(db, day).get(code, {
        "industry": "未知（未导入带生效日行业分类）", "source": None, "effective_date": None,
    })


def _watchlist_adjusted_metrics(db, w_code, w_added, day, snap, by_code):
    """按连续后复权序列核算自选加入以来的复权收益与距期间峰值回撤；缺报价或未复权跳变均显式标明状态。"""
    import live_ledger
    if w_code not in by_code:
        return {"status": "missing_quote", "return_since_added": None, "drawdown_from_peak": None}
    if w_added >= day:
        return {"status": "added_today", "return_since_added": None, "drawdown_from_peak": None}
    points = {}
    cur_bar = by_code[w_code]
    hist = cur_bar.get("history")
    if isinstance(hist, list):
        for b in hist:
            d = b["date"]
            if w_added <= d <= day:
                points[d] = b
    if w_added not in points:
        rows = db.execute(
            "SELECT day, compact FROM archives WHERE day BETWEEN ? AND ? ORDER BY day ASC",
            (w_added, day),
        ).fetchall()
        for r in rows:
            d = r["day"]
            if d in points:
                continue
            comp = _decode_readonly_compact(r["compact"])
            hit = next((s for s in comp["stocks"] if s["code"] == w_code), None)
            if hit is None and "tracking_quotes" in comp:
                hit = next((s for s in comp["tracking_quotes"] if s["code"] == w_code), None)
            if hit is not None:
                points[d] = hit
    if day not in points:
        points[day] = cur_bar
    ordered_days = sorted(d for d in points if w_added <= d <= day)
    if len(ordered_days) < 2 or ordered_days[0] != w_added:
        return {"status": "missing", "return_since_added": None, "drawdown_from_peak": None}

    adj_series = []
    prev_bar = None
    for d in ordered_days:
        b = points[d]
        adj = b.get("adjusted_close")
        raw_c = b.get("close")
        if adj is None or float(adj) <= 0 or raw_c is None or float(raw_c) <= 0:
            return {"status": "missing", "return_since_added": None, "drawdown_from_peak": None}
        if prev_bar is not None:
            prev_raw = float(prev_bar["close"])
            pre_v = b.get("previous_close")
            cur_pre = float(pre_v) if pre_v is not None else prev_raw
            if live_ledger._to_cents(cur_pre) != live_ledger._to_cents(prev_raw):
                f_prev = prev_bar.get("back_adjust_factor")
                f_cur = b.get("back_adjust_factor")
                prev_ratio = float(prev_bar["adjusted_close"]) / prev_raw
                cur_ratio = float(adj) / float(raw_c)
                factor_changed = (
                    (f_prev is not None and f_cur is not None and abs(float(f_cur) - float(f_prev)) > 1e-6)
                    or abs(cur_ratio - prev_ratio) > 1e-4 * max(1.0, prev_ratio)
                )
                if not factor_changed:
                    return {"status": "ex_rights_unverified", "return_since_added": None, "drawdown_from_peak": None}
        adj_series.append(float(adj))
        prev_bar = b

    ret_since = adj_series[-1] / adj_series[0] - 1.0
    peak_adj = max(adj_series)
    dd_from_peak = max(0.0, 1.0 - adj_series[-1] / peak_adj) if peak_adj > 0 else 0.0
    return {
        "status": "ok",
        "return_since_added": round(ret_since, 6),
        "drawdown_from_peak": round(dd_from_peak, 6),
    }


def _collect_watchlist_statuses(db, day, snap, by_code, *, watch_rows=None, has_table=None):
    """统一核算自选池截至 day 的复权涨跌、除权待核对与缺报价状态，供日报摘要与健康检查共用。"""
    if watch_rows is None:
        if has_table is False or (has_table is None and not _has_table(db, "watchlist")):
            return []
        watch_rows = db.execute(
            "SELECT code, name, added_date, horizon FROM watchlist WHERE added_date <= ? ORDER BY added_date DESC, code",
            (day,),
        ).fetchall()
    statuses = []
    for w in watch_rows:
        w_code = str(w["code"])
        w_added = str(w["added_date"])
        metrics = _watchlist_adjusted_metrics(db, w_code, w_added, day, snap, by_code)
        statuses.append({
            "code": w_code,
            "name": str(w["name"]),
            "added_date": w_added,
            "horizon": int(w["horizon"]),
            **metrics,
        })
    return statuses


def _adj_map_for_stock(bar, up_to_day, *, adj_cache=None, include_top_fallback=True):
    if adj_cache is not None and include_top_fallback:
        pre = adj_cache.get(bar["code"])
        if pre is not None:
            if not pre or max(pre) <= up_to_day:
                return pre
            return {d: v for d, v in pre.items() if d <= up_to_day}
    out = {}
    hist = bar.get("history")
    if isinstance(hist, list):
        for item in hist:
            d = item["date"]
            if d <= up_to_day:
                adj = item.get("adjusted_close")
                if adj is not None:
                    f_adj = float(adj)
                    if f_adj > 0.0:
                        out[d] = f_adj
    if include_top_fallback:
        bar_day = bar.get("date")
        fallback_day = bar_day if bar_day else (up_to_day if not hist else None)
        if fallback_day and fallback_day <= up_to_day and fallback_day not in out:
            adj_top = bar.get("adjusted_close")
            if adj_top is not None and float(adj_top) > 0.0:
                out[fallback_day] = float(adj_top)
    return out


def _pair_pearson_corr(map_a, map_b, window_returns=60, min_returns=20):
    common = sorted(map_a.keys() & map_b.keys())
    if len(common) < min_returns + 1:
        return None, max(0, len(common) - 1)
    tail = common[-(window_returns + 1):]
    rx = []
    ry = []
    d0 = tail[0]
    p0a = map_a[d0]
    p0b = map_b[d0]
    for idx in range(1, len(tail)):
        d1 = tail[idx]
        p1a = map_a[d1]
        p1b = map_b[d1]
        if p0a > 0.0 and p0b > 0.0:
            rx.append(p1a / p0a - 1.0)
            ry.append(p1b / p0b - 1.0)
        p0a = p1a
        p0b = p1b
    n = len(rx)
    if n < min_returns:
        return None, n
    mx = sum(rx) / n
    my = sum(ry) / n
    vx = 0.0
    vy = 0.0
    cov = 0.0
    for x, y in zip(rx, ry):
        dx = x - mx
        dy = y - my
        vx += dx * dx
        vy += dy * dy
        cov += dx * dy
    if vx <= 1e-18 or vy <= 1e-18:
        return None, n
    return round(cov / math.sqrt(vx * vy), 4), n


def _group_correlation_summary(codes, by_code, day, window_returns=60, *, adj_cache=None, pair_corr_cache=None):
    adj_maps = {c: _adj_map_for_stock(by_code[c], day, adj_cache=adj_cache) for c in codes if c in by_code}
    pairs = []
    valid = []
    for i in range(len(codes)):
        c1 = codes[i]
        if c1 not in adj_maps:
            continue
        for j in range(i + 1, len(codes)):
            c2 = codes[j]
            if c2 not in adj_maps:
                continue
            pk = (c1, c2) if c1 <= c2 else (c2, c1)
            if pair_corr_cache is not None and pk in pair_corr_cache:
                corr, n_ret = pair_corr_cache[pk]
            else:
                corr, n_ret = _pair_pearson_corr(adj_maps[c1], adj_maps[c2], window_returns=window_returns)
                if pair_corr_cache is not None:
                    pair_corr_cache[pk] = (corr, n_ret)
            pairs.append({
                "code_a": c1,
                "name_a": str(by_code[c1]["name"]),
                "code_b": c2,
                "name_b": str(by_code[c2]["name"]),
                "correlation": corr,
                "common_returns": n_ret,
            })
            if corr is not None:
                valid.append(corr)
    return {
        "codes": list(codes),
        "names": [str(by_code[c]["name"]) for c in codes if c in by_code],
        "window_returns": window_returns,
        "pairs": pairs,
        "min_corr": min(valid) if valid else None,
        "max_corr": max(valid) if valid else None,
        "mean_corr": round(sum(valid) / len(valid), 4) if valid else None,
    }


def _top3_streak(db, day, horizon, code, market_dates, *, _recent_rows=None):
    rows = (
        _recent_rows
        if _recent_rows is not None
        else db.execute(
            "SELECT day, report FROM archives WHERE day <= ? ORDER BY day DESC LIMIT 30",
            (day,),
        ).fetchall()
    )
    streak = 0
    h_key = str(horizon)
    md_pos = len(market_dates) - 1 if (market_dates and market_dates[-1] == day) else None
    for row in rows:
        r_day = str(row["day"])
        if md_pos is not None:
            if md_pos < 0 or market_dates[md_pos] != r_day:
                break
            md_pos -= 1
        rep = _decode_readonly_blob(row["report"])
        top3 = rep["rankings"][h_key][:3]
        if any(item["code"] == code for item in top3):
            streak += 1
        else:
            break
    return streak


def _window_bar_attribution(cur_bar, prior_bar, cur_md, prior_md, horizon, day, prior_day, *, cur_adj_cache=None, prior_adj_cache=None):
    cur_adj = _adj_map_for_stock(cur_bar, day, adj_cache=cur_adj_cache)
    prior_adj = _adj_map_for_stock(prior_bar, prior_day, adj_cache=prior_adj_cache)
    today_ret = None
    if day in cur_adj and prior_day in cur_adj and cur_adj[prior_day] > 0:
        today_ret = round((cur_adj[day] / cur_adj[prior_day] - 1.0) * 100.0, 2)
    rolled_date = None
    rolled_ret = None
    if cur_md and prior_md and len(cur_md) > horizon and len(prior_md) > horizon:
        old_base_day = prior_md[-horizon - 1]
        new_base_day = cur_md[-horizon - 1]
        if new_base_day != old_base_day:
            p_old = prior_adj[old_base_day] if old_base_day in prior_adj else (cur_adj[old_base_day] if old_base_day in cur_adj else None)
            p_new = cur_adj[new_base_day] if new_base_day in cur_adj else (prior_adj[new_base_day] if new_base_day in prior_adj else None)
            if p_old is not None and p_new is not None and p_old > 0:
                rolled_date = new_base_day
                rolled_ret = round((p_new / p_old - 1.0) * 100.0, 2)
    return today_ret, rolled_date, rolled_ret


def _closing_changes(
    db, day, horizon, report, snap, by_code, shortlist, affordable_shortlist, personal_events,
    *, _prior_row=_UNSET, _prior_report=None, _has_ca_table=None, _cur_adj_cache=None,
):
    """对比同期限相邻两份冻结日报，生成首页最多三项「今晚值得知道的变化」清单。"""
    prior_day = snap["previous_trading_date"]
    prior_row = (
        db.execute("SELECT report, snapshot FROM archives WHERE day = ?", (prior_day,)).fetchone()
        if _prior_row is _UNSET
        else _prior_row
    )
    if prior_row is None:
        return {
            "status": "unavailable",
            "date": day,
            "prior_date": None,
            "horizon": horizon,
            "summary": f"上一交易日（{prior_day}）缺少完整冻结日报，无法比较收盘变化。",
            "items": [],
        }

    prior_report = _prior_report if _prior_report is not None else _decode_readonly_blob(prior_row["report"])
    cur_md = snap.get("market_dates")

    # 惰性加载 prior_snap（36,300 根日线 JSON）：仅当第 2 步命中前三名内名次跃升时才按内容寻址解码。
    prior_snap_state = [None]
    recent_reports_state = [None]

    def _get_prior_snap():
        st = prior_snap_state[0]
        if st is None:
            st = _decode_readonly_snapshot(prior_row["snapshot"])
            prior_snap_state[0] = st
        return st

    def _get_recent_reports():
        rows = recent_reports_state[0]
        if rows is None:
            rows = db.execute(
                "SELECT day, report FROM archives WHERE day <= ? ORDER BY day DESC LIMIT 30",
                (day,),
            ).fetchall()
            recent_reports_state[0] = rows
        return rows

    cur_ranked = report["rankings"][str(horizon)]
    prior_ranked = prior_report["rankings"][str(horizon)]
    prior_rank_map = {r["code"]: r for r in prior_ranked}
    cur_top3 = cur_ranked[:3]
    prior_top3 = prior_ranked[:3]
    cur_top3_codes = {r["code"] for r in cur_top3}
    prior_top3_codes = {r["code"] for r in prior_top3}
    exited = [r for r in prior_top3 if r["code"] not in cur_top3_codes]
    shortlist_by_code = {s["code"]: s for s in shortlist}
    affordable_replaced_map = {item["code"]: item for item in affordable_shortlist if item["replaced"]}

    items = []
    used_codes = set()

    def _add(item):
        if len(items) >= 3:
            return
        code_key = item["code"]
        if code_key is not None and code_key in used_codes:
            return
        if code_key is not None:
            used_codes.add(code_key)
        items.append(item)

    # 1. 优先展示个人持仓/自选变动及已手工登记的公司行动（保留公告来源与当时可知日期）。
    for ev in personal_events:
        _add({
            "kind": ev["kind"],
            "code": ev["code"],
            "name": ev["name"],
            "title": f"{ev['name']}（{ev['kind']}）",
            "detail": ev["detail"],
            "evidence_date": day,
        })
    has_ca = _has_table(db, "corporate_actions") if _has_ca_table is None else _has_ca_table
    if len(items) < 3 and has_ca:
        ca_rows = db.execute(
            """
            SELECT code, announce_date, ex_date, pay_date, cash_per_10_cents, bonus_per_10, transfer_per_10, source_note
            FROM corporate_actions
            WHERE ex_date = ? OR pay_date = ? OR announce_date = ?
            ORDER BY ex_date ASC, id ASC
            """,
            (day, day, day),
        ).fetchall()
        for ca in ca_rows:
            c_code = str(ca["code"])
            c_name = str(by_code[c_code]["name"]) if c_code in by_code else c_code
            known_as_of = str(ca["announce_date"]) if ca["announce_date"] is not None else str(ca["ex_date"])
            parts = []
            if int(ca["cash_per_10_cents"]) > 0:
                parts.append(f"每10股派{int(ca['cash_per_10_cents']) / 100.0:.2f}元")
            if float(ca["bonus_per_10"]) > 0:
                parts.append(f"送{float(ca['bonus_per_10']):g}股")
            if float(ca["transfer_per_10"]) > 0:
                parts.append(f"转{float(ca['transfer_per_10']):g}股")
            _add({
                "kind": "公司行动",
                "code": c_code,
                "name": c_name,
                "title": f"{c_name}公司行动日历",
                "detail": f"{'、'.join(parts)}（除权日 {ca['ex_date']}，来源：{ca['source_note']}，当时可知日 {known_as_of}）。",
                "evidence_date": known_as_of,
                "source_note": str(ca["source_note"]),
            })

    # 2. 前三名内名次跃升 + 连续在榜天数 + 滚出窗口日线归因（如生益电子升至第 1）。
    if len(items) < 3:
        for r in cur_top3:
            if len(items) >= 3:
                break
            code = r["code"]
            if code in used_codes or code not in prior_top3_codes:
                continue
            pr = prior_rank_map[code]
            if r["rank"] >= pr["rank"]:
                continue
            streak = _top3_streak(db, day, horizon, code, cur_md, _recent_rows=_get_recent_reports())
            prior_snap, prior_by_code, prior_adj_cache = _get_prior_snap()
            prior_md = prior_snap.get("market_dates")
            today_ret, rolled_date, rolled_ret = (None, None, None)
            if code in by_code and code in prior_by_code:
                today_ret, rolled_date, rolled_ret = _window_bar_attribution(
                    by_code[code], prior_by_code[code], cur_md, prior_md, horizon, day, prior_day,
                    cur_adj_cache=_cur_adj_cache, prior_adj_cache=prior_adj_cache,
                )
            score_cur = float(r["score"])
            score_prev = float(pr["score"])
            detail_parts = [f"昨日第 {pr['rank']}，已连续 {streak} 个交易日在前三。"]
            if today_ret is not None:
                dir_word = "涨" if today_ret >= 0 else "跌"
                detail_parts.append(
                    f"当日{dir_word} {abs(today_ret):.2f}%，近 {horizon} 日涨幅从 {score_prev:+.2f}% 变为 {score_cur:+.2f}%。"
                )
            else:
                detail_parts.append(f"近 {horizon} 日涨幅从 {score_prev:+.2f}% 变为 {score_cur:+.2f}%。")
            if rolled_date is not None and rolled_ret is not None:
                rolled_dir = "上涨" if rolled_ret >= 0 else "下跌"
                detail_parts.append(f"{rolled_date} 那根{rolled_dir} {abs(rolled_ret):.2f}% 的日线刚滚出计算窗口。")
            _add({
                "kind": "名次变化",
                "code": code,
                "name": r["name"],
                "title": f"{r['name']}升至第 {r['rank']}",
                "detail": "".join(detail_parts),
                "rank_from": pr["rank"],
                "rank_to": r["rank"],
                "streak_days": streak,
                "today_return_pct": today_ret,
                "prior_score_pct": round(score_prev, 2),
                "score_pct": round(score_cur, 2),
                "rolled_out_date": rolled_date,
                "rolled_out_return_pct": rolled_ret,
                "evidence_date": day,
            })

    # 3. 新进前三 + 退出前三 + 整手预算阻断（如寒武纪新进前三）。
    if len(items) < 3:
        for r in cur_top3:
            code = r["code"]
            if code in prior_top3_codes:
                continue
            pr = prior_rank_map.get(code)
            prev_txt = f"昨日第 {pr['rank']}" if pr is not None else "昨日未入可比较名单"
            exit_txt = f"，{'、'.join(e['name'] for e in exited)}退出" if exited else ""
            sl = shortlist_by_code[code]
            if sl["budget_status"] != "affordable":
                budget_txt = f"{r['name']}以收盘价买最低 {sl['min_lot']} 股需 {sl['min_amount']:,.0f} 元（{sl['budget_label']}）。"
            else:
                budget_txt = f"以收盘价买最低 {sl['min_lot']} 股约 {sl['min_amount']:,.0f} 元（上限内最多 {sl['max_affordable_shares']} 股）。"
            _add({
                "kind": "新进前三",
                "code": code,
                "name": r["name"],
                "title": f"{r['name']}新进前三",
                "detail": f"{prev_txt}，今日第 {r['rank']}{exit_txt}。{budget_txt}",
                "rank_from": pr["rank"] if pr is not None else None,
                "rank_to": r["rank"],
                "exited": [{"code": e["code"], "name": e["name"], "prior_rank": e["rank"]} for e in exited],
                "min_lot": sl["min_lot"],
                "min_amount": sl["min_amount"],
                "budget_status": sl["budget_status"],
                "evidence_date": day,
            })

    # 4. 跨期限上升与预算内递补候选（如锐捷网络月档 6->4、120日档 19->3 且为月档预算内递补）。
    if len(items) < 3:
        other_horizons = [h for h in live_quant.HORIZONS if h != horizon]
        other_cur = {h: {r["code"]: r for r in report["rankings"][str(h)]} for h in other_horizons}
        other_prior = {h: {r["code"]: r for r in prior_report["rankings"][str(h)]} for h in other_horizons}
        cross_candidates = []
        for r in cur_ranked[:20]:
            code = r["code"]
            if code in used_codes or code not in prior_rank_map:
                continue
            pr = prior_rank_map[code]
            if r["rank"] >= pr["rank"]:
                continue
            best_other = None
            for oh in other_horizons:
                oc = other_cur[oh].get(code)
                op = other_prior[oh].get(code)
                if oc is not None and op is not None and oc["rank"] < op["rank"]:
                    entered_top3 = oc["rank"] <= 3 and op["rank"] > 3
                    jump = op["rank"] - oc["rank"]
                    cand_key = (not entered_top3, oc["rank"], -jump)
                    if best_other is None or cand_key < best_other[0]:
                        best_other = (cand_key, oh, op["rank"], oc["rank"], entered_top3, jump)
            is_aff_rep = code in affordable_replaced_map
            if best_other is None and not is_aff_rep:
                continue
            entered_top3 = best_other[4] if best_other is not None else False
            jump = best_other[5] if best_other is not None else 0
            if not entered_top3 and jump < 5 and not is_aff_rep:
                continue
            cross_candidates.append((
                (not is_aff_rep, not entered_top3, r["rank"], -jump, code),
                r, pr, best_other, is_aff_rep,
            ))
        cross_candidates.sort(key=lambda row: row[0])
        for _, r, pr, best_other, is_aff_rep in cross_candidates:
            code = r["code"]
            parts = [f"{horizon}日档从第 {pr['rank']} 升至第 {r['rank']}"]
            other_info = None
            if best_other is not None:
                _, oh, op_r, oc_r, _, _ = best_other
                parts.append(f"{oh}日档从第 {op_r} 升至第 {oc_r}")
                other_info = {"horizon": oh, "rank_from": op_r, "rank_to": oc_r}
            if is_aff_rep:
                aff = affordable_replaced_map[code]
                parts.append(f"也是{horizon}日档收盘预算内递补候选（第 {aff['affordable_rank']} 位）")
            is_cross = other_info is not None
            _add({
                "kind": "跨期限上升" if is_cross else "预算递补上升",
                "code": code,
                "name": r["name"],
                "title": f"{r['name']}跨期限上升" if is_cross else f"{r['name']}升入预算递补",
                "detail": "，".join(parts) + "。",
                "rank_from": pr["rank"],
                "rank_to": r["rank"],
                "other_horizon": other_info,
                "affordable_replacement": is_aff_rep,
                "evidence_date": day,
            })

    # 5. 若前三成员与名次无变化且无个人/跨期限显著变化，合并为一条连续在榜提醒避免重复刷屏。
    all_unchanged = [r["code"] for r in cur_top3] == [r["code"] for r in prior_top3]
    if not items and cur_top3:
        rec_rows = _get_recent_reports()
        names_streak = [
            f"{r['name']}（连续{_top3_streak(db, day, horizon, r['code'], cur_md, _recent_rows=rec_rows)}日）"
            for r in cur_top3
        ]
        items.append({
            "kind": "连续在榜",
            "code": cur_top3[0]["code"],
            "name": cur_top3[0]["name"],
            "title": "前三名单与昨日一致",
            "detail": f"与 {prior_day} 相比前三成员和顺序未变：{'、'.join(names_streak)}。",
            "evidence_date": day,
        })

    summary = (
        f"对照上一交易日（{prior_day}），今晚有 {len(items)} 项值得先核对的变化："
        + "；".join(it["title"] for it in items)
        + "。"
        if items
        else f"对照上一交易日（{prior_day}），当日无可比较候选变化。"
    )
    return {
        "status": "ok",
        "date": day,
        "prior_date": prior_day,
        "horizon": horizon,
        "all_unchanged": all_unchanged,
        "summary": summary,
        "items": items,
    }


def _build_portfolio_preview(
    db, day, horizon, snap, by_code, shortlist, affordable_shortlist,
    *, is_latest, acct, available_cash, cap_pct, equity_basis,
    evaluate_buyable=None, code=None, quantity=None, adj_cache=None,
):
    """严格只读的小账户组合预演：60日收益两两相关性、单股买入占用、剩余现金与 -5% 单股独立情景亏损。"""
    import live_ledger
    raw_codes = [item["code"] for item in shortlist]
    aff_codes = [item["code"] for item in affordable_shortlist]
    pair_corr_cache: dict[tuple[str, str], tuple[float | None, int]] = {}
    raw_corr = _group_correlation_summary(
        raw_codes, by_code, day, window_returns=60,
        adj_cache=adj_cache, pair_corr_cache=pair_corr_cache,
    )
    if aff_codes == raw_codes:
        aff_corr = {
            **raw_corr,
            "codes": list(raw_corr["codes"]),
            "names": list(raw_corr["names"]),
            "pairs": [dict(p) for p in raw_corr["pairs"]],
        }
    else:
        aff_corr = _group_correlation_summary(
            aff_codes, by_code, day, window_returns=60,
            adj_cache=adj_cache, pair_corr_cache=pair_corr_cache,
        )

    target_code = code
    if target_code is None:
        if aff_codes:
            target_code = aff_codes[0]
        elif raw_codes:
            target_code = raw_codes[0]
    if target_code is not None and target_code not in by_code:
        raise NotFound(f"股票 {target_code} 不在 {day} 的行情快照中")

    candidate_preview = None
    if target_code is not None:
        bar = by_code[target_code]
        close_p = float(bar["close"])
        close_cents = live_ledger._to_cents(close_p)
        min_lot = live_ledger._min_buy_lot(target_code)
        step = live_ledger._buy_step(target_code)
        if is_latest:
            eval_fn = evaluate_buyable if evaluate_buyable is not None else live_ledger.prepare_buyable_evaluator(db, snap)
            sizing = eval_fn(target_code)
            max_shares = int(sizing["max_shares"])
            budget_status = sizing["status"]
            budget_label = sizing["reason"]
        else:
            _, max_shares = live_ledger._size_buy(live_ledger.STARTING_CASH_CENTS, cap_pct / 100.0, close_cents, target_code)
            min_amt_cents = min_lot * close_cents
            min_cost_cents = min_amt_cents + live_ledger._fee_cents(min_amt_cents)
            avail_cents_ref = live_ledger._to_cents(available_cash)
            cap_cents_ref = live_ledger._to_cents(equity_basis * cap_pct / 100.0) if equity_basis is not None else 0
            if min_cost_cents > avail_cents_ref:
                budget_status = "exceeds_cash"
                budget_label = f"超参考资金（{min_lot}股含费需 {min_cost_cents / 100.0:,.2f} 元）"
            elif cap_pct < 100 and min_amt_cents > cap_cents_ref:
                budget_status = "exceeds_cap"
                budget_label = f"超单票{cap_pct}%上限（{min_lot}股需 {min_amt_cents / 100.0:,.0f} 元）"
            else:
                budget_status = "affordable"
                budget_label = f"预算内可买（上限内最多 {max_shares} 股）"

        if quantity is not None:
            if type(quantity) is not int or quantity <= 0:
                raise ValueError("预演股数须为正整数")
            preview_shares = quantity
        else:
            preview_shares = max_shares if max_shares >= min_lot else min_lot

        outlay_cents = preview_shares * close_cents
        fee_cents = live_ledger._fee_cents(outlay_cents)
        total_cost_cents = outlay_cents + fee_cents
        avail_cash_cents = live_ledger._to_cents(available_cash)
        remaining_cash = round((avail_cash_cents - total_cost_cents) / 100.0, 2)
        outlay = round(outlay_cents / 100.0, 2)
        est_fee = round(fee_cents / 100.0, 2)
        total_cost = round(total_cost_cents / 100.0, 2)
        position_weight = round(outlay / equity_basis, 6) if equity_basis is not None and equity_basis > 0 else None
        shock_5pct_loss = round(outlay * 0.05, 2)
        shock_5pct_portfolio_pct = (
            round(shock_5pct_loss / equity_basis, 6)
            if equity_basis is not None and equity_basis > 0
            else None
        )
        exceeds_budget = (
            total_cost_cents > avail_cash_cents
            or (max_shares > 0 and preview_shares > max_shares)
            or budget_status != "affordable"
        )

        # 查找与该股最同涨同跌的已有持仓或同榜候选，复用已计算的区间相关性避免重复扫描日线。
        target_adj = _adj_map_for_stock(bar, day, adj_cache=adj_cache)
        held_codes = [p["code"] for p in acct["positions"] if p["code"] != target_code and p["code"] in by_code] if acct is not None else []
        peer_codes = []
        for c in (*raw_codes, *aff_codes):
            if c != target_code and c in by_code and c not in peer_codes:
                peer_codes.append(c)

        def _most_corr(candidates):
            best = None
            for other in candidates:
                pk = (target_code, other) if target_code <= other else (other, target_code)
                cached_pair = pair_corr_cache.get(pk)
                if cached_pair is not None:
                    corr, n_ret = cached_pair
                else:
                    corr, n_ret = _pair_pearson_corr(
                        target_adj,
                        _adj_map_for_stock(by_code[other], day, adj_cache=adj_cache),
                        window_returns=60,
                    )
                    pair_corr_cache[pk] = (corr, n_ret)
                if corr is None:
                    continue
                if best is None or corr > best["correlation"]:
                    best = {
                        "code": other,
                        "name": str(by_code[other]["name"]),
                        "correlation": corr,
                        "common_returns": n_ret,
                    }
            return best

        candidate_preview = {
            "code": target_code,
            "name": str(bar["name"]),
            "close": close_p,
            "min_lot": min_lot,
            "step": step,
            "max_affordable_shares": max_shares,
            "preview_shares": preview_shares,
            "outlay": outlay,
            "est_fee": est_fee,
            "total_cost": total_cost,
            "remaining_cash": remaining_cash,
            "position_weight": position_weight,
            "shock_5pct_loss": shock_5pct_loss,
            "shock_5pct_portfolio_pct": shock_5pct_portfolio_pct,
            "budget_status": budget_status,
            "budget_label": budget_label,
            "exceeds_budget": exceeds_budget,
            "most_correlated_holding": _most_corr(held_codes),
            "most_correlated_peer": _most_corr(peer_codes),
        }

    return {
        "read_only": True,
        "date": day,
        "horizon": horizon,
        "basis": "current_account" if is_latest else "historical_reference",
        "raw_top3": raw_corr,
        "affordable_top3": aff_corr,
        "candidate": candidate_preview,
        "disclaimer": "组合预演严格只读，不修改账本与现金；-5% 情景为单股独立下跌的税费前直接影响估算，不代表次日实际跌幅或相关性保持不变。",
    }


def portfolio_preview(db, day, horizon=20, code=None, quantity=None):
    """独立只读接口：针对指定股票与股数输出 60 日相关性、资金占用与 -5% 独立情景试算。"""
    import live_ledger
    day = iso_day(day)
    if type(horizon) is not int or horizon not in live_quant.HORIZONS:
        raise ValueError("观察期应为 5、20 或 120 个交易日")
    arch_row = db.execute(
        "SELECT report, snapshot, (SELECT MAX(day) FROM archives) AS latest_day FROM archives WHERE day=?",
        (day,),
    ).fetchone()
    if arch_row is None:
        raise NotFound("该日没有完整归档")
    report = _decode_readonly_blob(arch_row["report"])
    snap, by_code, adj_cache = _decode_readonly_snapshot(arch_row["snapshot"])
    is_latest = day == arch_row["latest_day"]
    acct_row = db.execute("SELECT cash_cents, position_cap_pct FROM manual_account WHERE id=1").fetchone()
    cap_pct = int(acct_row["position_cap_pct"]) if acct_row is not None else live_ledger.DEFAULT_POSITION_CAP_PCT
    acct = None
    if is_latest:
        acct = live_ledger.account(db, snap)
        available_cash = float(acct["available_cash"])
        equity_basis = float(acct["total_assets"]) if acct["total_assets"] is not None else None
        evaluate_buyable = live_ledger.prepare_buyable_evaluator(db, snap)
    else:
        available_cash = round(live_ledger.STARTING_CASH_CENTS / 100.0, 2)
        equity_basis = available_cash
        evaluate_buyable = None

    ranked_all = report["rankings"][str(horizon)]
    shortlist = [{"code": r["code"], "name": r["name"], "rank": r["rank"]} for r in ranked_all[:3]]
    affordable_shortlist = []
    if equity_basis is not None:
        for r in ranked_all:
            c = r["code"]
            if is_latest:
                st = evaluate_buyable(c)["status"]
            else:
                close_cents = live_ledger._to_cents(float(by_code[c]["close"]))
                min_lot = live_ledger._min_buy_lot(c)
                min_amt_cents = min_lot * close_cents
                min_cost_cents = min_amt_cents + live_ledger._fee_cents(min_amt_cents)
                cap_cents_ref = live_ledger._to_cents(equity_basis * cap_pct / 100.0)
                st = "affordable" if (min_cost_cents <= live_ledger.STARTING_CASH_CENTS and (cap_pct >= 100 or min_amt_cents <= cap_cents_ref)) else "exceeds"
            if st == "affordable":
                affordable_shortlist.append({"code": c, "name": r["name"], "raw_rank": r["rank"]})
                if len(affordable_shortlist) >= 3:
                    break
    return _build_portfolio_preview(
        db, day, horizon, snap, by_code, shortlist, affordable_shortlist,
        is_latest=is_latest, acct=acct, available_cash=available_cash,
        cap_pct=cap_pct, equity_basis=equity_basis,
        evaluate_buyable=evaluate_buyable, code=code, quantity=quantity,
        adj_cache=adj_cache,
    )


def report_digest(db, day, horizon=20):
    """面向盘后10分钟核对的执行摘要：收盘变化清单、预算整手与可买递补、小账户组合预演及个人提醒。"""
    import live_ledger
    day = iso_day(day)
    if type(horizon) is not int or horizon not in live_quant.HORIZONS:
        raise ValueError("观察期应为 5、20 或 120 个交易日")
    arch_row = db.execute(
        "SELECT report, snapshot, created, (SELECT MAX(day) FROM archives) AS latest_day FROM archives WHERE day=?",
        (day,),
    ).fetchone()
    if arch_row is None:
        raise NotFound("该日没有完整归档")
    report = _decode_readonly_blob(arch_row["report"])
    snap, by_code, adj_cache = _decode_readonly_snapshot(arch_row["snapshot"])
    latest_day = arch_row["latest_day"]
    is_latest = day == latest_day

    tables = db_backend.list_tables(db)
    acct_row = db.execute("SELECT cash_cents, position_cap_pct FROM manual_account WHERE id=1").fetchone()
    cap_pct = int(acct_row["position_cap_pct"]) if acct_row is not None else live_ledger.DEFAULT_POSITION_CAP_PCT
    account_unresolved = False
    acct = None
    evaluate_buyable = None
    if is_latest:
        acct = live_ledger.account(db, snap)
        available_cash = float(acct["available_cash"])
        account_unresolved = acct["total_assets"] is None
        equity_basis = float(acct["total_assets"]) if acct["total_assets"] is not None else None
        budget_basis = "current_account"
        evaluate_buyable = live_ledger.prepare_buyable_evaluator(db, snap)
    else:
        available_cash = round(live_ledger.STARTING_CASH_CENTS / 100.0, 2)
        equity_basis = available_cash
        budget_basis = "historical_reference"
    cap_yuan = round(equity_basis * cap_pct / 100.0, 2) if equity_basis is not None else None
    industries_map = _industries_map_for_day(db, day, has_table=("industry_classifications" in tables),
                                             archive_at=arch_row["created"])
    unknown_ind = {"industry": "未知（未导入带生效日行业分类）", "source": None, "effective_date": None}

    def _evaluate_candidate(row):
        code = row["code"]
        bar = by_code[code]
        close_p = float(bar["close"])
        close_cents = live_ledger._to_cents(close_p)
        min_lot = live_ledger._min_buy_lot(code)
        step = live_ledger._buy_step(code)
        min_amount = round(close_p * min_lot, 2)
        min_fee = live_ledger._fee_cents(min_lot * close_cents) / 100.0
        min_cost_with_fee = round(min_amount + min_fee, 2)
        if is_latest:
            sizing = evaluate_buyable(code)
            max_affordable_shares = sizing["max_shares"]
            budget_status = sizing["status"]
            budget_label = sizing["reason"]
        else:
            _, max_affordable_shares = live_ledger._size_buy(
                live_ledger.STARTING_CASH_CENTS, cap_pct / 100.0, close_cents, code
            )
            if min_cost_with_fee > available_cash + 1e-9:
                budget_status = "exceeds_cash"
                budget_label = f"超参考资金（{min_lot}股含费需 {min_cost_with_fee:,.2f} 元）"
            elif cap_pct < 100 and cap_yuan is not None and min_amount > cap_yuan + 1e-9:
                budget_status = "exceeds_cap"
                budget_label = f"超单票{cap_pct}%上限（{min_lot}股需 {min_amount:,.0f} 元 > {cap_yuan:,.0f} 元）"
            else:
                budget_status = "affordable"
                budget_label = f"预算内可买（{min_lot}股约 {min_amount:,.0f} 元，上限内最多 {max_affordable_shares} 股）"

        if row["decision"] == "consider":
            gate_reason = "已通过独立验证扣费正收益门槛"
            recheck_rule = "维持前3名且非停牌/非ST；若次日开盘触及涨停则当期放弃"
        else:
            gate_reason = str(report["evidence_note"])
            if report["mode"] == "backfill":
                recheck_rule = "历史回填仅供研究；须改为收盘前瞻归档并积累至少20个非重叠独立验证期且扣费均值显著为正"
            else:
                recheck_rule = "需在同名次与市场方向下积累至少20个非重叠独立验证期且扣费均值显著为正，且维持前3名非停牌/非ST"
        ind = industries_map.get(code, unknown_ind)
        return {
            "rank": row["rank"],
            "code": code,
            "name": row["name"],
            "decision": row["decision"],
            "close": close_p,
            "min_lot": min_lot,
            "step": step,
            "min_amount": min_amount,
            "min_cost_with_fee": min_cost_with_fee,
            "max_affordable_shares": max_affordable_shares,
            "budget_status": budget_status,
            "budget_label": budget_label,
            "board": _board_label(code),
            "industry": ind["industry"],
            "industry_source": ind["source"],
            "gate_reason": gate_reason,
            "recheck_rule": recheck_rule,
        }

    ranked_all = report["rankings"][str(horizon)]
    top3 = ranked_all[:3]
    shortlist = [_evaluate_candidate(row) for row in top3]

    # 冻结收盘价静态递补对照：展示小账户预算内前 3 只可买候选及跳过的更高排名标的（次日触板绝不事后递补）。
    affordable_shortlist = []
    skipped_unaffordable = []
    if not account_unresolved:
        for row in ranked_all:
            item = shortlist[row["rank"] - 1] if row["rank"] <= len(shortlist) else _evaluate_candidate(row)
            if item["budget_status"] == "affordable":
                affordable_shortlist.append({
                    "affordable_rank": len(affordable_shortlist) + 1,
                    "raw_rank": item["rank"],
                    "replaced": item["rank"] > 3,
                    "code": item["code"],
                    "name": item["name"],
                    "board": item["board"],
                    "industry": item["industry"],
                    "min_lot": item["min_lot"],
                    "min_amount": item["min_amount"],
                    "max_affordable_shares": item["max_affordable_shares"],
                    "budget_label": item["budget_label"],
                })
                if len(affordable_shortlist) >= 3:
                    break
            else:
                skipped_unaffordable.append({
                    "raw_rank": item["rank"],
                    "code": item["code"],
                    "name": item["name"],
                    "min_lot": item["min_lot"],
                    "min_amount": item["min_amount"],
                    "budget_status": item["budget_status"],
                    "reason": item["budget_label"],
                })

    def _board_counts(items):
        counts = {}
        for it in items:
            b = it["board"]
            counts[b] = counts[b] + 1 if b in counts else 1
        return counts

    concentration = {
        "candidate_boards": _board_counts(shortlist),
        "affordable_boards": _board_counts(affordable_shortlist),
        "candidate_count": len(shortlist),
        "affordable_count": len(affordable_shortlist),
        "industry_note": "行业仅展示当日已生效且归档时已知的分类记录，缺失一律标注未知，不按代码板块猜测行业。",
    }

    buys = sum(1 for item in shortlist if item["decision"] == "consider")
    if buys > 0:
        why_title = "今日入选判断"
        why_summary = f"{buys}/{len(shortlist)} 只进入考虑买入，其余仅观察（{report['evidence_note']}）。"
    elif shortlist:
        why_title = "今日候选为什么只观察"
        why_summary = f"前 {len(shortlist)} 只均列观察：{report['evidence_note']}。须至少 20 个独立非重叠周期扣费显著为正才放行。"
    else:
        why_title = "今日候选状态"
        why_summary = "当前观察期没有可比较的合格股票。"
    why_detail = "；".join(f"第{item['rank']}名 {item['name']}（{item['code']}）" for item in shortlist)

    affordable_cnt = sum(1 for item in shortlist if item["budget_status"] == "affordable")
    if account_unresolved:
        budget_summary = "当前账户存在除权未决或缺报价持仓，总资产待核实，暂不判定单票上限内可买股数。"
    else:
        basis_label = (
            f"按当前可用现金 {available_cash:,.2f} 元、单票上限 {cap_pct}%（{cap_yuan:,.0f} 元）"
            if is_latest
            else f"历史回看按参考资金 {available_cash:,.0f} 元、单票上限 {cap_pct}%（{cap_yuan:,.0f} 元）"
        )
        budget_summary = (
            f"原前三中 {affordable_cnt}/{len(shortlist)} 只可在预算与上限内买进（{basis_label}）。"
            if shortlist
            else f"当前无候选股票（{basis_label}）。"
        )
    budget_detail = "；".join(
        f"{item['name']} {item['min_lot']}股需 {item['min_amount']:,.0f} 元（{'最多' + str(item['max_affordable_shares']) + '股' if item['budget_status'] == 'affordable' else item['budget_label']}）"
        for item in shortlist
    )

    # 单次查取上一交易日归档与截至当日的自选列表，供 personal_changes、_collect_watchlist_statuses 与 _closing_changes 零拷贝复用。
    prior_day = snap["previous_trading_date"]
    prior_row = db.execute("SELECT report, snapshot FROM archives WHERE day = ?", (prior_day,)).fetchone()
    prior_report = _decode_readonly_blob(prior_row["report"]) if prior_row is not None else None
    has_watch = "watchlist" in tables
    watch_rows = (
        db.execute(
            "SELECT code, name, added_date, horizon FROM watchlist WHERE added_date <= ? ORDER BY added_date DESC, code",
            (day,),
        ).fetchall()
        if has_watch
        else []
    )

    events = []
    changes = personal_changes(
        db, day, _report=report, _snap=snap, _prior_report=prior_report, _watch_rows=watch_rows
    )
    for ch in changes["items"]:
        events.append({
            "code": ch["code"],
            "name": ch["name"],
            "kind": ch["kind"],
            "detail": ch["detail"],
        })

    all_watch = _collect_watchlist_statuses(db, day, snap, by_code, watch_rows=watch_rows, has_table=has_watch)
    watchlist_status = [s for s in all_watch if s["status"] != "added_today"]
    for metrics in watchlist_status:
        w_code = metrics["code"]
        w_name = metrics["name"]
        w_added = metrics["added_date"]
        if metrics["status"] == "ex_rights_unverified":
            events.append({
                "code": w_code,
                "name": w_name,
                "kind": "除权待核对",
                "detail": f"自 {w_added} 加入以来检测到除权参考价跳变但复权因子未同步，暂不计为下跌回撤",
            })
        elif metrics["status"] == "missing_quote":
            events.append({
                "code": w_code,
                "name": w_name,
                "kind": "缺当日报价",
                "detail": f"自选股自 {w_added} 加入后于 {day} 缺失行情（如调出成分且无跟踪报价），暂无法核算复权收益",
            })
        elif metrics["status"] == "ok" and metrics["drawdown_from_peak"] >= 0.05:
            ret_pct = metrics["return_since_added"] * 100.0
            dd_pct = metrics["drawdown_from_peak"] * 100.0
            events.append({
                "code": w_code,
                "name": w_name,
                "kind": "自选回撤",
                "detail": f"自 {w_added} 加入以来后复权收益 {ret_pct:+.2f}%，距期间峰值回撤 {dd_pct:.2f}%",
            })

    settled_orders = db.execute(
        "SELECT id, code, name, side, quantity, status, message FROM manual_orders WHERE settled_date = ? ORDER BY id DESC",
        (day,),
    ).fetchall()
    for o in settled_orders:
        side_txt = "买入" if o["side"] == "buy" else "卖出"
        status_txt = "已成交" if o["status"] == "filled" else "已失效"
        events.append({
            "code": o["code"],
            "name": o["name"],
            "kind": f"委托{status_txt}",
            "detail": f"{side_txt} {o['quantity']} 股{status_txt}：{o['message']}",
        })

    if events:
        top_ev = "；".join(f"{e['name']}（{e['kind']}：{e['detail']}）" for e in events[:2])
        since_summary = f"共有 {len(events)} 项提醒：{top_ev}" + (" 等。" if len(events) > 2 else "。")
    elif all_watch:
        since_summary = f"在看自选 {len(all_watch)} 只，截至 {day} 无入出前三、复权峰值回撤（≥5%）或当日委托结算。"
    else:
        since_summary = f"截至 {day} 暂无自选股票、持仓变动或当日模拟委托结算。"

    closing = _closing_changes(
        db, day, horizon, report, snap, by_code, shortlist, affordable_shortlist, events,
        _prior_row=prior_row, _prior_report=prior_report,
        _has_ca_table=("corporate_actions" in tables), _cur_adj_cache=adj_cache,
    )
    preview = _build_portfolio_preview(
        db, day, horizon, snap, by_code, shortlist, affordable_shortlist,
        is_latest=is_latest, acct=acct, available_cash=available_cash,
        cap_pct=cap_pct, equity_basis=equity_basis, evaluate_buyable=evaluate_buyable,
        adj_cache=adj_cache,
    )

    return {
        "date": day,
        "horizon": horizon,
        "mode": report["mode"],
        "budget_basis": budget_basis,
        "account_unresolved": account_unresolved,
        "available_cash": available_cash,
        "cap_pct": cap_pct,
        "cap_yuan": cap_yuan,
        "cards": {
            "why_watch": {"title": why_title, "summary": why_summary, "detail": why_detail, "target": "backtest"},
            "budget_fit": {"title": "我的预算够不够", "summary": budget_summary, "detail": budget_detail, "target": "account"},
            "since_last": {"title": "上次关注后发生了什么", "summary": since_summary, "count": len(events), "target": "watch"},
        },
        "closing_changes": closing,
        "portfolio_preview": preview,
        "shortlist": shortlist,
        "affordable_shortlist": affordable_shortlist,
        "skipped_unaffordable": skipped_unaffordable,
        "replacement_note": "收盘可买递补仅按信号日收盘价与账户上限静态测算，次日开盘触板或跳空绝不事后递补。",
        "concentration": concentration,
        "watchlist_status": watchlist_status,
        "events": events,
    }


def daily_health(db, day=None):
    """盘后每日健康核对摘要（严格只读）：区分前瞻与回填份数、核对名单/除权跳变/缺报价/待到账分红与次日交易日历。"""
    import live_ledger
    import live_research
    target = latest(db) if day is None else iso_day(day)
    forward_count = int(db.execute("SELECT COUNT(*) FROM archives WHERE mode='forward'").fetchone()[0])
    backfill_count = int(db.execute("SELECT COUNT(*) FROM archives WHERE mode='backfill'").fetchone()[0])
    runtime = get_runtime_state(db)
    rinfo = live_research.status(live_research.research_path(db))
    research_brief = {
        "status": rinfo["status"],
        "end": rinfo["end"] if "end" in rinfo else None,
        "revision": rinfo["revision"] if "revision" in rinfo else None,
    }
    if target is None:
        return {
            "date": None,
            "archive_mode": None,
            "collected_at": None,
            "forward_count": forward_count,
            "backfill_count": backfill_count,
            "membership_verified": False,
            "membership_source": None,
            "account_as_of": None,
            "account_unresolved": False,
            "ex_rights_jumps": [],
            "missing_watchlist_quotes": [],
            "corporate_actions_pending": 0,
            "next_trade_date": None,
            "calendar_ready": False,
            "runtime": runtime,
            "research_status": research_brief,
        }
    row = db.execute("SELECT mode, created, report, snapshot FROM archives WHERE day=?", (target,)).fetchone()
    if row is None:
        raise NotFound("没有找到这一天的归档")
    report = _decode_readonly_blob(row["report"])
    snap, by_code, _ = _decode_readonly_snapshot(row["snapshot"])
    membership = report["membership"] if "membership" in report else None
    membership_verified = (
        isinstance(membership, dict)
        and "source" in membership
        and isinstance(membership["source"], str)
        and bool(membership["source"].strip())
        and "date" in membership
        and membership["date"] == target
    )
    latest_day = latest(db)
    if target == latest_day:
        acct_snap = snap
    else:
        latest_row = db.execute("SELECT snapshot FROM archives WHERE day=?", (latest_day,)).fetchone()
        if latest_row is None:
            raise NotFound("该日没有完整归档")
        acct_snap = _decode_readonly_snapshot(latest_row["snapshot"])[0]
    acct = live_ledger.account(db, acct_snap)
    tables = db_backend.list_tables(db)
    pending_divs = 0
    if "dividend_settlements" in tables:
        pending_divs = int(db.execute(
            "SELECT COUNT(*) FROM dividend_settlements WHERE cash_settled = 0 AND gross_dividend_cents > 0"
        ).fetchone()[0])
    elif "ledger_events" in tables:
        pending_divs = int(db.execute(
            "SELECT COUNT(*) FROM ledger_events WHERE cash_settled = 0 AND gross_dividend_cents > 0"
        ).fetchone()[0])

    ex_rights_jumps = []
    missing_watchlist_quotes = []
    seen_jump = set()
    for ws in _collect_watchlist_statuses(db, target, snap, by_code, has_table=("watchlist" in tables)):
        if ws["status"] == "ex_rights_unverified" and ws["code"] not in seen_jump:
            seen_jump.add(ws["code"])
            ex_rights_jumps.append({
                "code": ws["code"],
                "name": ws["name"],
                "source": "watchlist",
                "detail": f"自 {ws['added_date']} 以来检测到未同步复权因子的除权参考价跳变",
            })
        elif ws["status"] == "missing_quote":
            missing_watchlist_quotes.append({
                "code": ws["code"],
                "name": ws["name"],
                "added_date": ws["added_date"],
                "detail": f"{target} 缺失该自选股行情（如已调出成分且无跟踪报价）",
            })
    if "manual_lots" in tables:
        tainted_lots = db.execute(
            "SELECT DISTINCT code, name FROM manual_lots WHERE quantity > 0 AND ex_rights_tainted = 1 ORDER BY code"
        ).fetchall()
        for lot in tainted_lots:
            if lot["code"] not in seen_jump:
                seen_jump.add(lot["code"])
                ex_rights_jumps.append({
                    "code": lot["code"],
                    "name": lot["name"],
                    "source": "position",
                    "detail": "模拟持仓存在除权除息断层，请录入公告公司行动完成对账",
                })
    nxt = next_trade_date(db, target)
    return {
        "date": target,
        "archive_mode": row["mode"],
        "collected_at": row["created"],
        "forward_count": forward_count,
        "backfill_count": backfill_count,
        "membership_verified": membership_verified,
        "membership_source": membership["source"] if membership_verified else None,
        "account_as_of": acct["as_of"],
        "account_unresolved": acct["total_assets"] is None,
        "ex_rights_jumps": ex_rights_jumps,
        "missing_watchlist_quotes": missing_watchlist_quotes,
        "corporate_actions_pending": pending_divs,
        "next_trade_date": nxt,
        "calendar_ready": nxt is not None,
        "runtime": runtime,
        "research_status": research_brief,
    }


DECISION_STANCES = {"watch": "继续观察", "skip": "决定跳过", "simulate": "计划模拟"}
DECISION_REASON_TAGS = (
    "买不起整手",
    "同板块已持有",
    "刚除权待核对",
    "短期涨幅过大",
    "计划模拟跟进",
    "仅作观察对照",
    "其他",
)


def _format_decision_row(row):
    stance = str(row["stance"])
    return {
        "id": int(row["id"]),
        "report_date": str(row["report_date"]),
        "code": str(row["code"]),
        "name": str(row["name"]),
        "horizon": int(row["horizon"]),
        "stance": stance,
        "stance_label": DECISION_STANCES[stance],
        "reason_tag": str(row["reason_tag"]),
        "note": str(row["note"]),
        "report_sha256": str(row["report_sha256"]),
        "is_retrospective": bool(int(row["is_retrospective"]) == 1),
        "created_at": str(row["created_at"]),
        "reviewed_at": str(row["reviewed_at"]) if row["reviewed_at"] is not None else None,
    }


def save_decision_note(db, *, report_date, code, horizon, stance, reason_tag, note=""):
    """保存一条绑定冻结日报哈希的决策记录；绝不触动个人模拟账本现金或委托。"""
    import live_ledger
    day = iso_day(report_date)
    symbol = live_ledger._parse_symbol(code)
    if type(horizon) is not int or horizon not in live_quant.HORIZONS:
        raise ValueError("观察期应为 5、20 或 120 个交易日")
    if not isinstance(stance, str) or stance not in DECISION_STANCES:
        raise ValueError("决策立场须为 watch、skip 或 simulate")
    if not isinstance(reason_tag, str) or not reason_tag.strip() or len(reason_tag.strip()) > 40:
        raise ValueError("请选择或填写 1 至 40 字的决策理由标签")
    if not isinstance(note, str) or len(note.strip()) > 280:
        raise ValueError("补充说明最多 280 字")

    arch = db.execute("SELECT mode, report, snapshot FROM archives WHERE day = ?", (day,)).fetchone()
    if arch is None:
        raise NotFound(f"{day} 没有已封存的盘后日报")
    report_blob = arch["report"]
    report_sha = hashlib.sha256(report_blob).hexdigest()
    report = _decode_readonly_blob(report_blob)
    _, snap_by_code, _ = _decode_readonly_snapshot(arch["snapshot"])

    name = None
    for r in report["rankings"][str(horizon)]:
        if r["code"] == symbol:
            name = str(r["name"])
            break
    if name is None and symbol in snap_by_code:
        name = str(snap_by_code[symbol]["name"])
    if name is None:
        raise ValueError(f"{symbol} 不在 {day} 的已归档股票名单内")

    clock = now()
    latest_day = latest(db)
    live_window = (
        day == latest_day
        and str(arch["mode"]) == "forward"
        and (clock.date().isoformat() == day or order_window(day, clock, db=db))
    )
    is_retro = 0 if live_window else 1
    stamp = clock.isoformat(timespec="seconds")

    db.execute(
        """
        INSERT INTO decision_notes(
            report_date, code, name, horizon, stance, reason_tag, note,
            report_sha256, is_retrospective, created_at, reviewed_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        ON CONFLICT(report_date, code, horizon) DO UPDATE SET
            stance = excluded.stance,
            reason_tag = excluded.reason_tag,
            note = excluded.note,
            report_sha256 = excluded.report_sha256,
            is_retrospective = CASE
                WHEN decision_notes.is_retrospective >= excluded.is_retrospective
                THEN decision_notes.is_retrospective
                ELSE excluded.is_retrospective
            END,
            reviewed_at = NULL
        """,
        (day, symbol, name, horizon, stance, reason_tag.strip(), note.strip(), report_sha, is_retro, stamp),
    )
    saved = db.execute(
        "SELECT * FROM decision_notes WHERE report_date = ? AND code = ? AND horizon = ?",
        (day, symbol, horizon),
    ).fetchone()
    return _format_decision_row(saved)


def ack_decision_note(db, note_id):
    """将一条决策记录标记为已复盘，移出待复盘列表（每条到期仅提醒一次）。"""
    if type(note_id) is not int or note_id <= 0:
        raise ValueError("决策记录编号须为正整数")
    row = db.execute("SELECT * FROM decision_notes WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        raise NotFound("未找到该条决策记录")
    stamp = now().isoformat(timespec="seconds")
    db.execute("UPDATE decision_notes SET reviewed_at = ? WHERE id = ?", (stamp, note_id))
    updated = db.execute("SELECT * FROM decision_notes WHERE id = ?", (note_id,)).fetchone()
    return _format_decision_row(updated)


def decision_journal(db, as_of=None):
    """严格只读地核算决策日记与到期周复盘：对齐到期个股与 ETF 复权收益、10 万元可买性及手动委托真实成交与费用。"""
    from bisect import bisect_left
    import live_ledger
    import live_research
    import research_history

    view_day = latest(db) if as_of is None else iso_day(as_of)
    empty = {
        "as_of": view_day,
        "reason_tags": list(DECISION_REASON_TAGS),
        "pending_reviews": [],
        "upcoming": [],
        "reviewed": [],
        "summary": {"total": 0, "pending_count": 0, "upcoming_count": 0, "reviewed_count": 0},
        "pnl_isolation_note": "决策日记与到期周复盘严格独立于个人模拟账本，记录「跳过」或「观察」绝不改动现金或盈亏；仅对照已成交的手动委托流水与到期复权行情。",
    }
    if view_day is None or not _has_table(db, "decision_notes"):
        return empty
    rows = db.execute(
        "SELECT * FROM decision_notes WHERE report_date <= ? ORDER BY report_date DESC, id DESC",
        (view_day,),
    ).fetchall()
    if not rows:
        return empty

    cal_set = {r[0] for r in db.execute("SELECT day FROM archives WHERE day <= ?", (view_day,))}
    if _has_table(db, "trading_calendar"):
        cal_set.update(r[0] for r in db.execute("SELECT day FROM trading_calendar WHERE is_open = 1 AND day <= ?", (view_day,)))
    latest_arch_row = db.execute("SELECT snapshot FROM archives WHERE day <= ? ORDER BY day DESC LIMIT 1", (view_day,)).fetchone()
    latest_snap_entry = _decode_readonly_snapshot(latest_arch_row["snapshot"]) if latest_arch_row is not None else None
    latest_snap = latest_snap_entry[0] if latest_snap_entry is not None else None
    if latest_snap is not None and "market_dates" in latest_snap:
        cal_set.update(d for d in latest_snap["market_dates"] if d <= view_day)

    rpath = live_research.research_path(db)
    rinfo = live_research.status(rpath)
    research_db = research_history.open_research(rpath) if (rpath is not None and rinfo["status"] == "ready") else None
    try:
        if research_db is not None:
            cal_set.update(r[0] for r in research_db.execute("SELECT date FROM calendar WHERE date <= ?", (view_day,)))
        trading_days_list = sorted(cal_set)

        compact_cache = {}
        def _compact_bar(day_s, code_s):
            if day_s not in compact_cache:
                ar = db.execute("SELECT compact FROM archives WHERE day = ?", (day_s,)).fetchone()
                if ar is None:
                    compact_cache[day_s] = None
                else:
                    comp = _decode_readonly_compact(ar["compact"])
                    mp = {s["code"]: s for s in comp["stocks"]}
                    if "tracking_quotes" in comp:
                        for s in comp["tracking_quotes"]:
                            if s["code"] not in mp:
                                mp[s["code"]] = s
                    compact_cache[day_s] = mp
            mp = compact_cache[day_s]
            return mp[code_s] if (mp is not None and code_s in mp) else None

        latest_by_code = latest_snap_entry[1] if latest_snap_entry is not None else {}
        local_hist_maps: dict[str, dict[str, float]] = {}

        def _adj_close(code_s, day_s):
            bar = _compact_bar(day_s, code_s)
            if bar is not None and "adjusted_close" in bar and bar["adjusted_close"] is not None and float(bar["adjusted_close"]) > 0:
                return float(bar["adjusted_close"])
            s_bar = latest_by_code.get(code_s)
            if s_bar is not None:
                hist_map = local_hist_maps.get(code_s)
                if hist_map is None:
                    hist_map = _adj_map_for_stock(s_bar, view_day, include_top_fallback=False)
                    local_hist_maps[code_s] = hist_map
                if day_s in hist_map:
                    return hist_map[day_s]
            if research_db is not None:
                rb = research_db.execute(
                    "SELECT adjusted_close FROM bars WHERE date = ? AND code = ?",
                    (day_s, code_s),
                ).fetchone()
                if rb is not None and rb[0] is not None and float(rb[0]) > 0:
                    return float(rb[0])
            return None

        has_orders = _has_table(db, "manual_orders")
        pending_reviews = []
        upcoming = []
        reviewed = []

        for row in rows:
            item = _format_decision_row(row)
            r_day = item["report_date"]
            code_s = item["code"]
            h = item["horizon"]
            idx = bisect_left(trading_days_list, r_day)
            if idx < len(trading_days_list) and trading_days_list[idx] == r_day:
                elapsed = len(trading_days_list) - 1 - idx
                matured = elapsed >= h
                maturity_date = trading_days_list[idx + h] if matured else None
            else:
                elapsed = 0
                matured = False
                maturity_date = None
            remaining = max(0, h - elapsed)

            sig_bar = _compact_bar(r_day, code_s)
            if sig_bar is not None and "close" in sig_bar and sig_bar["close"] is not None:
                close_p = float(sig_bar["close"])
                min_lot = live_ledger._min_buy_lot(code_s)
                min_amount = round(close_p * min_lot, 2)
                _, qty_100k = live_ledger._size_buy(10_000_000, 0.25, live_ledger._to_cents(close_p), code_s)
                affordability = {
                    "signal_close": close_p,
                    "min_lot": min_lot,
                    "min_amount": min_amount,
                    "affordable_100k": qty_100k >= min_lot,
                    "max_shares_100k": qty_100k,
                }
            else:
                affordability = None

            stock_return = None
            etf_return = None
            excess_return = None
            if matured and maturity_date is not None:
                p0 = _adj_close(code_s, r_day)
                p1 = _adj_close(code_s, maturity_date)
                if p0 is not None and p1 is not None and p0 > 0:
                    stock_return = round(p1 / p0 - 1.0, 6)
                e0 = _adj_close(research_history.BENCHMARK, r_day)
                e1 = _adj_close(research_history.BENCHMARK, maturity_date)
                if e0 is not None and e1 is not None and e0 > 0:
                    etf_return = round(e1 / e0 - 1.0, 6)
                if stock_return is not None and etf_return is not None:
                    excess_return = round(stock_return - etf_return, 6)

            actual_fills = {
                "order_count": 0,
                "buy_shares": 0,
                "sell_shares": 0,
                "buy_amount": 0.0,
                "sell_amount": 0.0,
                "fees": 0.0,
                "pnl_impact": "none" if item["stance"] in {"watch", "skip"} else "tracked_via_manual_orders",
            }
            if has_orders:
                end_bound = maturity_date if maturity_date is not None else view_day
                o_rows = db.execute(
                    """
                    SELECT side, quantity, fill_price_cents, fee_cents
                    FROM manual_orders
                    WHERE code = ? AND status = 'filled' AND submitted_date >= ? AND settled_date <= ?
                    ORDER BY id ASC
                    """,
                    (code_s, r_day, end_bound),
                ).fetchall()
                buy_amt_c = 0
                sell_amt_c = 0
                fee_c = 0
                for o in o_rows:
                    actual_fills["order_count"] += 1
                    qty_o = int(o["quantity"])
                    amt_c = qty_o * int(o["fill_price_cents"])
                    fee_c += int(o["fee_cents"])
                    if o["side"] == "buy":
                        actual_fills["buy_shares"] += qty_o
                        buy_amt_c += amt_c
                    else:
                        actual_fills["sell_shares"] += qty_o
                        sell_amt_c += amt_c
                actual_fills["buy_amount"] = round(buy_amt_c / 100.0, 2)
                actual_fills["sell_amount"] = round(sell_amt_c / 100.0, 2)
                actual_fills["fees"] = round(fee_c / 100.0, 2)

            enriched = dict(
                item,
                elapsed_sessions=elapsed,
                remaining_sessions=remaining,
                matured=matured,
                maturity_date=maturity_date,
                affordability=affordability,
                stock_return=stock_return,
                etf_return=etf_return,
                excess_return=excess_return,
                actual_fills=actual_fills,
            )
            if not matured:
                upcoming.append(enriched)
            elif item["reviewed_at"] is None:
                pending_reviews.append(enriched)
            else:
                reviewed.append(enriched)
    finally:
        if research_db is not None:
            research_db.close()

    return {
        "as_of": view_day,
        "reason_tags": list(DECISION_REASON_TAGS),
        "pending_reviews": pending_reviews,
        "upcoming": upcoming,
        "reviewed": reviewed,
        "summary": {
            "total": len(pending_reviews) + len(upcoming) + len(reviewed),
            "pending_count": len(pending_reviews),
            "upcoming_count": len(upcoming),
            "reviewed_count": len(reviewed),
        },
        "pnl_isolation_note": empty["pnl_isolation_note"],
    }


def export_csv(snapshot):
    file = io.StringIO(newline="")
    out = csv.writer(file)
    out.writerow(["asof", "code", "name", "date", "open", "high", "low", "close", "adjusted_close", "volume", "tradable"])
    asof = snapshot["date"]
    for stock in snapshot["stocks"]:
        code = stock["code"]
        name = stock["name"]
        out.writerows(
            (asof, code, name, bar["date"], bar["open"], bar["high"], bar["low"], bar["close"], bar["adjusted_close"], bar["volume"], bar["tradable"])
            for bar in stock["history"]
        )
    return file.getvalue().encode("utf-8-sig")


def collect_isolated(path, day, members=None, seed=None):
    """将第三方 SDK 放在子进程中，断线卡死时保留旧归档，按失败状态退出。"""
    command = [sys.executable, str(Path(__file__).resolve()), "--db", db_backend.cli_db_arg(path), "_collect", "--date", day]
    if members:
        command += ["--members", str(members)]
    if seed:
        command += ["--import-snapshot", str(seed)]
    try:
        child = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        with closing(connect(path)) as db:
            attempt(db, day, "failed", "行情采集超过 30 分钟，已停止本次采集")
        raise RuntimeError("采集超时")
    if child.returncode:
        message = (child.stderr.strip() or child.stdout.strip())[-1500:]
        with closing(connect(path)) as db:
            attempt(db, day, "failed", message.splitlines()[-1] if message else "采集子进程退出")
        raise RuntimeError(message)
    return child.stdout.strip()


@contextmanager
def collection_lock(path):
    if db_backend.is_postgres_target(path):
        with db_backend.advisory_lock(path, db_backend.COLLECT_LOCK_KEY):
            yield
        return
    import fcntl
    lockfile = Path(str(path) + ".lock")
    with lockfile.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


_FINANCE_SEM = threading.Semaphore(4)


def finance_info(db, code, day):
    row = db.execute("SELECT result FROM fundamentals WHERE code=? AND day=?", (code, day)).fetchone()
    if row is not None:
        return decoded(row[0])
    command = [sys.executable, str(Path(__file__).resolve()), "_finance", "--code", code, "--date", day]
    if not _FINANCE_SEM.acquire(timeout=15):
        raise ValueError("财报查询并发繁忙，请稍后重试")
    try:
        try:
            child = subprocess.run(command, text=True, capture_output=True, timeout=45)
        except subprocess.TimeoutExpired:
            raise ValueError("财报来源响应超时，稍后可以重试")
    finally:
        _FINANCE_SEM.release()
    if child.returncode:
        last_error = child.stderr.strip().splitlines()
        logging.getLogger("guanshi").warning(
            "财报子进程异常 (%s %s): %s", code, day, last_error[-1][:300] if last_error else child.returncode
        )
        raise ValueError("财报来源暂不可用，请稍后重试")
    # SDK 自带登录提示；子进程在成功时以结构化的结果行结束。
    result = json.loads(child.stdout.splitlines()[-1])
    db.execute("INSERT INTO fundamentals VALUES(?,?,?,?) ON CONFLICT(code,day) DO NOTHING",
               (code, day, result["fetched_at"], encoded(result)))
    return decoded(db.execute("SELECT result FROM fundamentals WHERE code=? AND day=?", (code, day)).fetchone()[0])


def enable_pool(db, name, starts, source):
    import live_pools
    day = iso_day(starts)
    if day < now().date().isoformat():
        raise ValueError("新启用的持续名单须从今天或未来生效，历史单日名单请用 publish-pool")
    name = live_pools.normalize_pool_name(name)
    members = live_pools.read_pool_csv(source, day)
    with transaction(db):
        saved = db.execute("SELECT members FROM list_versions WHERE name=? AND starts=?", (name,day)).fetchone()
        if saved and json.loads(saved[0]) != members:
            raise ValueError("本期名单定义已冻结，变更请另选新生效日")
        if saved is None:
            db.execute("INSERT INTO list_versions VALUES(?,?,?)",(name,day,json.dumps(members,ensure_ascii=False)))
    return {"name":name,"starts":day,"stock_count":len(members)}


def publish_named(db, name, day, members, extra=None):
    import live_pools
    name = live_pools.normalize_pool_name(name)
    arch_row = db.execute("SELECT snapshot FROM archives WHERE day=?", (day,)).fetchone()
    if arch_row is None:
        raise NotFound("该日没有完整归档")
    snapshot, _, _ = _decode_readonly_snapshot(arch_row["snapshot"])
    if extra is None:
        known = {row["code"] for row in snapshot["stocks"]}
        missing = {k:v for k,v in members.items() if k not in known}
        if missing:
            from provider_baostock import collect_extra_quotes
            extra = collect_extra_quotes(day, missing)
        else:
            extra = ()
    with transaction(db):
        dated = [dict(date=day,code=code,name=label) for code,label in members.items()]
        return live_pools.publish_pool(db, name, snapshot, dated, extra_quotes=extra)


def pending_pools(db, day):
    rows = db.execute("""SELECT v.name,v.members FROM list_versions v WHERE v.starts=(
        SELECT MAX(w.starts) FROM list_versions w WHERE w.name=v.name AND w.starts<=?)""", (day,))
    import live_pools
    archived = {pool["name"] for pool in live_pools._pool_summary_readonly(db,day)["pools"]}
    return [(r["name"],json.loads(r["members"])) for r in rows if r["name"] not in archived]


def latest_for_day(path, day):
    with closing(connect(path)) as db:
        return db.execute("SELECT 1 FROM archives WHERE day=?", (day,)).fetchone() is not None


def sync_calendar_isolated(path, start, end):
    """在子进程中同步并持久化交易所开休市日历，避免 SDK 异常影响主服务。"""
    command = [
        sys.executable, str(Path(__file__).resolve()), "--db", db_backend.cli_db_arg(path),
        "_sync_calendar", "--start", start, "--end", end,
    ]
    try:
        child = subprocess.run(command, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise RuntimeError("交易日历同步超时")
    if child.returncode:
        message = (child.stderr.strip() or child.stdout.strip())[-800:]
        raise RuntimeError(message.splitlines()[-1] if message else "交易日历同步失败")
    return child.stdout.strip()


def _record_runtime(path, *, stage, day, state, message, next_retry_at=None):
    with closing(connect(path)) as db, transaction(db):
        set_runtime_state(db, stage=stage, day=day, state=state, message=message, next_retry_at=next_retry_at)


def _record_daily(path, requested, valid, reason=''):
    # 日报是共享任务；只分发统计结果，不向个人空间传播上游异常内容。
    checked_at = now().strftime('%Y-%m-%d %H:%M:%S')
    with closing(connect(path)) as db:
        if not db_backend.is_postgres_conn(db) and not _has_table(db, 'v2_job_health'):
            import workbench_v2
            workbench_v2.ensure_v2_schema(db)
        with transaction(db):
            scheduler_health.record(db, 'daily', checked_at, requested, valid, reason)
            for schema in _user_schemas(db):
                db.set_search_path(schema, local=True)
                scheduler_health.record(db, 'daily', checked_at, requested, valid, reason)


def _scheduled_tick(path, after, state):
    import live_research
    log = logging.getLogger("guanshi")
    clock = now()
    day = clock.date().isoformat()
    if clock.time() < after:
        return 30
    if "calendar_retry_at" not in state:
        state["calendar_retry_at"] = 0.0
    if "pending_missed" not in state:
        state["pending_missed"] = []
    with closing(connect(path)) as db:
        last_day = latest(db)
        done = db.execute("SELECT 1 FROM archives WHERE day=?", (day,)).fetchone() is not None
        closed = db.execute("SELECT 1 FROM attempts WHERE day=? AND status='closed' LIMIT 1", (day,)).fetchone() is not None
        need_cal = False
        cal_start = None
        if last_day is not None and last_day < day:
            cal_start = (date.fromisoformat(last_day) + timedelta(days=1)).isoformat()
            need_cal = not _calendar_covers(db, cal_start, day)
        next_known = next_trade_date(db, last_day) is not None if last_day is not None else True

    # 1. 若休眠跨越多个日期且本地日历未覆盖缺口区间，先同步交易所日历再按时间顺序回补漏跑日（只写 backfill，绝不补算成交）。
    if need_cal and cal_start is not None:
        _record_runtime(path, stage="calendar", day=day, state="running",
                        message=f"正在同步 {cal_start} 至 {day} 的交易所日历以核对漏跑交易日")
        try:
            sync_calendar_isolated(path, cal_start, _calendar_sync_end(day))
        except (OSError, RuntimeError) as exc:
            retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
            _record_runtime(path, stage="calendar", day=day, state="failed",
                            message=f"交易日历同步失败：{exc}", next_retry_at=retry_at)
            if not done and not closed:
                _record_daily(path, 1, 0, '交易日历未核实，日报待重试')
            log.error("交易日历同步失败 %s", exc)
            return 1800
    elif last_day is not None and not next_known and time.monotonic() >= state["calendar_retry_at"]:
        # 跨年（如 12-31 次年交易日历尚未公布）自动按小时重查日历，避免无限期停留在“下一交易日待确认”。
        try:
            sync_calendar_isolated(path, last_day, _calendar_sync_end(last_day))
            state["calendar_retry_at"] = time.monotonic() + 3600
        except (OSError, RuntimeError) as exc:
            state["calendar_retry_at"] = time.monotonic() + 3600
            log.warning("下一交易日历刷新失败（1小时后自动重试）：%s", exc)

    missed_error = None
    missed_failed_day = None
    with closing(connect(path)) as db:
        fresh_missed = missing_trading_days(db, day) if last_day is not None else []
        archived_set = {r[0] for r in db.execute("SELECT day FROM archives")}
    missed = sorted((set(fresh_missed) | set(state["pending_missed"])) - archived_set)
    missed = [d for d in missed if d < day]
    if missed:
        with closing(connect(path)) as db, transaction(db):
            _sync_pending_backfill_days(db, missed)
        for idx, missed_day in enumerate(missed, start=1):
            _record_runtime(
                path, stage="backfill_missed", day=missed_day, state="running",
                message=f"正在按序回补第 {idx}/{len(missed)} 个漏跑交易日 {missed_day}（不补算模拟成交）",
            )
            try:
                collect_isolated(path, missed_day)
            except (OSError, RuntimeError) as exc:
                # 历史漏跑日回补失败时将剩余清单落盘持久化，绝不阻断今晚实时前瞻日报冻结且重启不丢失。
                missed_error = str(exc)
                missed_failed_day = missed_day
                remaining = missed[idx - 1 :]
                state["pending_missed"] = remaining
                with closing(connect(path)) as db, transaction(db):
                    _sync_pending_backfill_days(db, remaining, failed_day=missed_day, error_msg=missed_error)
                log.error("漏跑交易日 %s 回补失败 %s；将继续尝试采集当日 %s 前瞻日报", missed_day, exc, day)
                break
            else:
                with closing(connect(path)) as db, transaction(db):
                    if _has_table(db, "pending_backfill_days"):
                        db.execute("DELETE FROM pending_backfill_days WHERE day=?", (missed_day,))
        if missed_error is None:
            state["pending_missed"] = []
            with closing(connect(path)) as db, transaction(db):
                _sync_pending_backfill_days(db, [])
            _record_runtime(
                path, stage="backfill_missed", day=missed[-1], state="ok",
                message=f"已按序回补 {len(missed)} 个漏跑交易日（{missed[0]} 至 {missed[-1]}），继续采集当日 {day}",
            )

    # 2. 采集当日盘后实时前瞻归档（即使旧漏跑日回补失败，也优先保住今晚前瞻观察窗口）。
    if not done and not closed:
        if missed_error is None:
            _record_runtime(path, stage="collect_today", day=day, state="running",
                            message=f"正在取得 {day} 当日收盘行情")
        try:
            collect_isolated(path, day)
        except (OSError, RuntimeError) as exc:
            retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
            if missed_error is not None:
                _record_runtime(
                    path, stage="backfill_missed", day=missed_failed_day, state="failed",
                    message=f"回补漏跑交易日 {missed_failed_day} 失败（当日 {day} 采集亦失败：{exc}）：{missed_error}",
                    next_retry_at=retry_at,
                )
            else:
                _record_runtime(path, stage="collect_today", day=day, state="failed",
                                message=str(exc), next_retry_at=retry_at)
            _record_daily(path, 1, 0, '当日归档失败，稍后重试')
            log.error("盘后采集失败 %s", exc)
            return 1800
        if latest_for_day(path, day):
            _record_daily(path, 1, 1, '当日已归档，历史漏跑待补' if missed_error is not None else '')
            if missed_error is not None:
                retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
                _record_runtime(
                    path, stage="backfill_missed", day=missed_failed_day, state="failed",
                    message=f"当日 {day} 前瞻归档已冻结；漏跑交易日 {missed_failed_day} 回补失败将自动重试：{missed_error}",
                    next_retry_at=retry_at,
                )
                return 1800
            _record_runtime(path, stage="collect_today", day=day, state="ok", message=f"{day} 盘后归档完成")
            return 30
        with closing(connect(path)) as db:
            is_closed = db.execute("SELECT 1 FROM attempts WHERE day=? AND status='closed' LIMIT 1", (day,)).fetchone() is not None
        if is_closed:
            _record_daily(path, 0, 0, '当日休市')
            if missed_error is not None:
                retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
                _record_runtime(
                    path, stage="backfill_missed", day=missed_failed_day, state="failed",
                    message=f"{day} 休市；漏跑交易日 {missed_failed_day} 回补失败将自动重试：{missed_error}",
                    next_retry_at=retry_at,
                )
                return 1800
            _record_runtime(path, stage="idle", day=day, state="ok", message=f"{day} 休市")
            return 30
        retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
        _record_daily(path, 1, 0, '当日归档未完成，稍后重试')
        _record_runtime(path, stage="collect_today", day=day, state="failed",
                        message=f"{day} 盘后采集未完成，稍后自动重试", next_retry_at=retry_at)
        return 1800

    if missed_error is not None:
        retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
        _record_runtime(
            path, stage="backfill_missed", day=missed_failed_day, state="failed",
            message=f"回补漏跑交易日 {missed_failed_day} 失败：{missed_error}", next_retry_at=retry_at,
        )
        return 1800

    # 3. 当日归档就绪后，刷新扩展名单与历史研究库。
    if done:
        with closing(connect(path)) as db:
            pending = pending_pools(db, day)
        if pending:
            _record_runtime(path, stage="refresh_pools", day=day, state="running",
                            message=f"正在更新 {day} 的 {len(pending)} 份扩展名单")
            try:
                subprocess.run([sys.executable, str(Path(__file__).resolve()), "--db", db_backend.cli_db_arg(path),
                                "refresh-pools", "--date", day], check=True, timeout=1800)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
                _record_runtime(path, stage="refresh_pools", day=day, state="failed",
                                message=f"扩展名单更新失败：{exc}", next_retry_at=retry_at)
                log.error("扩展名单更新失败 %s", exc)
                return 1800
        if state["research_checked"] != day and time.monotonic() >= state["research_retry_at"]:
            state["research_retry_at"] = time.monotonic() + 1800
            try:
                research_target = path if db_backend.is_postgres_target(path) else Path(path).with_name("research.sqlite3")
                info = live_research.status(research_target)
                if info["status"] == "ready" and info["end"] < day:
                    _record_runtime(path, stage="research_update", day=day, state="running",
                                    message=f"正在追加历史研究库至 {day}")
                    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--db", db_backend.cli_db_arg(path),
                                    "research-update", "--through", day], check=True, timeout=1800)
                if info["status"] in {"ready", "missing"}:
                    state["research_checked"] = day
                    _record_runtime(path, stage="idle", day=day, state="ok", message=f"{day} 盘后任务已完成")
            except (*db_backend.OperationalError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                retry_at = (now() + timedelta(seconds=1800)).isoformat(timespec="seconds")
                _record_runtime(path, stage="research_update", day=day, state="failed",
                                message=f"历史研究库更新失败：{exc}", next_retry_at=retry_at)
                log.error("历史研究库更新失败 %s", exc)
    return 30


def _run_tick_with_lock_guard(path, after, state):
    """对 SQLite 锁竞争或 PostgreSQL 断连/短暂不可用执行有界退避重试，语法/结构错误继续上抛。"""
    try:
        return _scheduled_tick(path, after, state)
    except db_backend.OperationalError as exc:
        if isinstance(exc, sqlite3.OperationalError):
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
        logging.getLogger("guanshi").warning("定时调度遇到数据库锁竞争或短暂断连，60秒后自动重试：%s", exc)
        state["last_lock_error"] = str(exc)
        return 60


def scheduled(path, after):
    state = {"research_checked": None, "research_retry_at": 0.0, "calendar_retry_at": 0.0, "pending_missed": []}
    while True:
        wait = _run_tick_with_lock_guard(path, after, state)
        time.sleep(wait)


def _hithink_coverage(value):
    return value if value == "hs300" else int(value)


def cli():
    parser = argparse.ArgumentParser(description="观市免费个人研究版")
    parser.add_argument("--db", default=None)
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve", help="启动本机网页和每晚的自动采集")
    server.add_argument("--host", default=os.environ.get("GUANSHI_HOST", "127.0.0.1"), help="监听地址（容器内可设为 0.0.0.0 并由宿主机绑定 127.0.0.1）")
    server.add_argument("--port", type=int, default=8765)
    server.add_argument("--public-origin", default=os.environ.get("GUANSHI_PUBLIC_ORIGIN"), help="反向代理公开来源，如 https://stock.wangjinkun333.me")
    server.add_argument("--after", default="20:30", help="开始尝试采集的上海时间")
    server.add_argument("--no-schedule", action="store_true", help="关闭后台归档、行情预热、提醒巡检、收盘冻结与策略同步；手动请求仍可联网和写入")
    server.add_argument("--hithink-dir", type=Path, help="从独立本机观测目录读取财报与行业资料")
    server.add_argument("--hithink-shared", action="store_true", help="PostgreSQL 盘后资料，默认仅已登录管理员读取")
    server.add_argument("--hithink-readers", help="已确认有权共享资料时，额外允许读取的用户编号，英文逗号分隔")
    server.add_argument("--hithink-coverage", type=_hithink_coverage, choices=(30,60,100,300,"hs300"), help="公共资料覆盖上限，默认固定 30 只")
    server.add_argument("--hithink-limit", type=int, help="盘后任务每日请求上限，默认 60 次")
    server.add_argument("--hithink-auto", action="store_true", help="交易日 17:15 后更新盘后资料，20:30 后留存二筛对照")
    server.add_argument("--hithink-follow", help="明确查询公告的 1 至 10 只股票，逗号分隔")
    server.add_argument("--local-model", metavar="MODEL", help="用本机已安装且支持工具调用的 Ollama 模型查研究证据")
    for name in ("run", "_collect"):
        run = commands.add_parser(name)
        run.add_argument("--date", default=now().date().isoformat())
        run.add_argument("--members", type=Path)
        run.add_argument("--import-snapshot", type=Path, help="仅作为历史回填导入")
    hist = commands.add_parser("backfill", help="按交易日拉取并归档历史")
    hist.add_argument("--start", required=True)
    hist.add_argument("--end", required=True)
    hist.add_argument("--members-dir", type=Path, help="逐日准确名单，文件名 YYYY-MM-DD.xls")
    research = commands.add_parser("research-history", help="采集独立的历史周名单、日线及沪深300ETF")
    research.add_argument("--start", required=True)
    research.add_argument("--end", required=True)
    update = commands.add_parser("research-update", help="追加新收盘至已有历史研究库")
    update.add_argument("--through", required=True)
    commands.add_parser("research-status", help="查看历史库采集进度和版本")
    lock = commands.add_parser("register-holdout", help="在采集之前登记独立历史验证期")
    lock.add_argument("--start", required=True)
    lock.add_argument("--end", required=True)
    for name in ("enable-pool","publish-pool"):
        cfg = commands.add_parser(name)
        cfg.add_argument("--name", required=True)
        cfg.add_argument("--date", required=True)
        cfg.add_argument("--members", required=True, type=Path)
        if name == "publish-pool":
            cfg.add_argument("--extra-quotes", type=Path)
    refresh = commands.add_parser("refresh-pools")
    refresh.add_argument("--date", required=True)
    setting = commands.add_parser("configure-auto", help="在首份前瞻日报前配置每期总资金比例")
    setting.add_argument("--budget", required=True,type=float)
    finance = commands.add_parser("_finance")
    finance.add_argument("--code", required=True)
    finance.add_argument("--date", required=True)
    cal_cmd = commands.add_parser("_sync_calendar")
    cal_cmd.add_argument("--start", required=True)
    cal_cmd.add_argument("--end", required=True)
    commands.add_parser("status")
    hithink = commands.add_parser("hithink-check", help="同花顺个人研究核对，不启动采集或写入账本")
    hithink.add_argument("--codes", help="逗号分隔的 1 至 10 只 A 股，省略使用六只公开样本")
    hithink.add_argument("--report", type=Path, help="可选，保存本机离线 HTML 报告，不覆盖原文件")
    observe = commands.add_parser("hithink-observe", help="固定 30 只公开样本，独立核对收盘数据")
    observe.add_argument("--directory", type=Path, required=True, help="本机私人观测目录")
    daily = commands.add_parser("hithink-update", help="更新独立本机观测、行业指数和指定股票公告")
    target = daily.add_mutually_exclusive_group(required=True)
    target.add_argument("--directory", type=Path)
    target.add_argument("--shared", action="store_true", help="仅在当前 PostgreSQL 库更新已启用的公共资料")
    daily.add_argument("--coverage", type=_hithink_coverage, choices=(30,60,100,300,"hs300"), default=30, help="公共池覆盖上限")
    daily.add_argument("--follow", help="需关注公告的 1 至 10 只股票，逗号分隔")
    daily.add_argument("--limit", type=int, default=60, help="盘后任务每日请求上限，默认 60 次")
    daily.add_argument("--retry", action="store_true", help="重试失败、缺项或版本落后的任务，中断半小时后可恢复")
    observe_flags = observe.add_mutually_exclusive_group()
    observe_flags.add_argument("--status", action="store_true", help="仅查看历史进度，不联网")
    observe_flags.add_argument("--retry", action="store_true", help="当日重试，另存一版，不覆盖前次结果")
    args = parser.parse_args()
    if args.command == "hithink-update":
        import hithink_daily
        try:
            target = db_backend.resolve_db_target(args.db) if args.shared else args.directory
            if args.shared and not db_backend.is_postgres_target(target):
                parser.error("--shared 要求配置 PostgreSQL")
            status = hithink_daily.run(target, args.follow, args.retry, limit=args.limit, coverage=args.coverage)
        except db_backend.psycopg.Error as exc:
            parser.error("公共资料数据库访问失败 " + type(exc).__name__)
        except (ValueError, OSError, EOFError, sqlite3.Error) as exc:
            parser.error(str(exc))
        raise SystemExit(status)
    if args.command == "hithink-observe":
        import hithink_observation
        try:
            status = hithink_observation.run(args.directory, retry=args.retry, status=args.status)
        except (ValueError, OSError, EOFError, sqlite3.Error) as exc:
            parser.error(str(exc))
        raise SystemExit(status)
    if args.command == "hithink-check":
        import provider_hithink
        try:
            status = provider_hithink.run(provider_hithink.SAMPLE if args.codes is None else args.codes, args.report)
        except (ValueError, OSError, EOFError) as exc:
            parser.error(str(exc))
        raise SystemExit(status)
    if args.command == "_finance":
        from provider_baostock import collect_finance
        print(json.dumps(collect_finance(args.code, iso_day(args.date)), ensure_ascii=False))
        return
    path = db_backend.resolve_db_target(args.db, default_db=DEFAULT_DB)
    if db_backend.is_postgres_target(path):
        research_path = path
    else:
        research_path = path.with_name("research.sqlite3")
        if path == research_path:
            parser.error("--db 指向个人账本路径，research.sqlite3 为同目录的独立研究库")
    if args.command in {"research-history", "research-update", "research-status"}:
        import live_research
        import research_history
        if args.command == "research-history":
            result = research_history.build_research(research_path, iso_day(args.start), iso_day(args.end))
        elif args.command == "research-update":
            result = research_history.extend_research(research_path, iso_day(args.through))
        else:
            result = live_research.status(research_path)
        print(json.dumps(result, ensure_ascii=False))
        return
    research_config = None
    if args.command == "serve":
        import hithink_daily
        try:
            research_config = hithink_daily.configure(args, path)
        except (ValueError, OSError, EOFError, sqlite3.Error) as exc:
            parser.error(str(exc))
    initialize(path)
    if args.command == "serve":
        from live_http import serve, parse_public_origin
        from local_planner import configure_model
        after = day_time.fromisoformat(args.after)
        if after < day_time(15):
            parser.error("自动采集时间应在 15:00 收盘以后")
        # 调度线程和请求处理共用经校验的服务来源。退出后还原调用方的部署模式。
        previous = os.environ.get("GUANSHI_PUBLIC_ORIGIN")
        if parse_public_origin(args.public_origin) is not None:
            os.environ["GUANSHI_PUBLIC_ORIGIN"] = args.public_origin
        try:
            model = configure_model(args.local_model) if args.local_model is not None else None
            if not args.no_schedule:
                threading.Thread(target=scheduled, args=(path, after), daemon=True).start()
            serve(path, args.port, model=model, host=args.host, public_origin=args.public_origin,
                  schedule_enabled=not args.no_schedule, hithink=research_config)
        finally:
            if previous is None:
                os.environ.pop("GUANSHI_PUBLIC_ORIGIN", None)
            else:
                os.environ["GUANSHI_PUBLIC_ORIGIN"] = previous
    elif args.command == "_collect":
        with collection_lock(path):
            print(json.dumps(collect(path, args.date, args.members, args.import_snapshot), ensure_ascii=False))
    elif args.command == "_sync_calendar":
        with collection_lock(path):
            print(json.dumps(sync_calendar(path, args.start, args.end), ensure_ascii=False))
    elif args.command == "run":
        print(collect_isolated(path, iso_day(args.date), args.members, args.import_snapshot))
    elif args.command == "configure-auto":
        if not 0 < args.budget <= 1:
            parser.error("资金比例须在 0 到 1 之间")
        with closing(connect(path)) as db, transaction(db):
            if db.execute("SELECT 1 FROM archives WHERE mode='forward' LIMIT 1").fetchone():
                raise ValueError("已有前瞻日报；新预算请用于独立策略数据库")
            db.execute("INSERT INTO strategy_settings VALUES(1,?) ON CONFLICT(id) DO UPDATE SET budget=excluded.budget", (args.budget,))
            print("已设置每期总资金比例",args.budget)
    elif args.command in {"enable-pool", "publish-pool", "refresh-pools"}:
        import live_pools
        day = iso_day(args.date)
        with closing(connect(path)) as db:
            if args.command == "enable-pool":
                result = enable_pool(db,args.name,day,args.members)
            elif args.command == "publish-pool":
                members = live_pools.read_pool_csv(args.members,day)
                result = publish_named(db,args.name,day,members,args.extra_quotes)
            else:
                result = [publish_named(db,name,day,members)["name"] for name,members in pending_pools(db,day)]
            print(json.dumps(result,ensure_ascii=False))
    elif args.command == "backfill":
        from provider_baostock import trading_days
        start, end = iso_day(args.start), iso_day(args.end)
        if end >= now().date().isoformat() or start > end:
            parser.error("历史回填只接受今天之前的有效闭区间")
        for day in trading_days(start, end):
            path_to_members = args.members_dir / (day + ".xls") if args.members_dir else None
            print(collect_isolated(path, day, path_to_members), flush=True)
    else:
        with closing(connect(path)) as db:
            result = status(db) if args.command == "status" else register_holdout(db, args.start, args.end)
            print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    cli()
