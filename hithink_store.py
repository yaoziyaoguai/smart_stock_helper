"""盘后公共资料的存储、任务抢占和请求计数。此处没有用户、持仓或委托。"""
from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3

import db_backend as backend
import hithink_observation as obs
import provider_hithink as th

DEFAULT_LIMIT = 60
RETRY_MINUTES = (10, 30)
DB_ERRORS = (sqlite3.Error, backend.psycopg.Error)


def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def prefix(db):
    return "public.hithink_" if backend.is_postgres_conn(db) else ""


def exists(db, table):
    if backend.is_postgres_conn(db):
        return db.execute("SELECT 1 FROM pg_tables WHERE schemaname='public' AND tablename=?",
                          ("hithink_" + table,)).fetchone() is not None
    return backend.has_table(db, table)


def connect(target, *, write=False, create=False):
    if backend.is_postgres_target(target):
        return backend.connect(target)
    path = target / obs.FILENAME
    return obs._open(path) if create else obs._checked(path, "rw" if write else "ro")


def _lock(db):
    # 仅在建表和短事务抢占时持有，网络等待期间不占用数据库锁。
    if backend.is_postgres_conn(db):
        db.execute("SELECT pg_advisory_xact_lock(71829003)")


def initialize(db):
    p = prefix(db)
    with backend.transaction(db):
        _lock(db)
        if p:
            db.execute("""CREATE TABLE IF NOT EXISTS public.hithink_observations(
                day TEXT NOT NULL, version INTEGER NOT NULL, observed_at TEXT NOT NULL,
                calendar TEXT NOT NULL, stats TEXT NOT NULL, samples TEXT NOT NULL,
                PRIMARY KEY(day,version))""")
            # 按版本保存扩展行，切换名单或补采不能覆盖首次留存的报告。
            db.execute("""CREATE TABLE IF NOT EXISTS public.hithink_index_reports(
                day TEXT NOT NULL, version INTEGER NOT NULL, updated TEXT NOT NULL,
                status TEXT NOT NULL, note TEXT NOT NULL, members TEXT NOT NULL,
                extra TEXT NOT NULL, sectors TEXT NOT NULL, PRIMARY KEY(day,version),
                FOREIGN KEY(day,version) REFERENCES public.hithink_observations(day,version))""")
            db.execute("""CREATE TABLE IF NOT EXISTS public.hithink_fundamentals(
                code TEXT NOT NULL, kind TEXT NOT NULL, checked TEXT NOT NULL, value TEXT,
                PRIMARY KEY(code,kind))""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS {p}daily_research(
            day TEXT PRIMARY KEY, updated TEXT NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL,
            version INTEGER, extra TEXT, notices TEXT, sectors TEXT)""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS {p}daily_updates(
            day TEXT PRIMARY KEY, updated TEXT NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL)""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS {p}daily_usage(
            day TEXT PRIMARY KEY, attempts INTEGER NOT NULL, calls INTEGER NOT NULL,
            ceiling INTEGER NOT NULL, by_kind TEXT NOT NULL, changed TEXT NOT NULL, retry_at TEXT,
            refresh INTEGER NOT NULL, failures INTEGER NOT NULL)""")


def reserve(target, stamp, retry=False, *, automatic=False, limit=DEFAULT_LIMIT, hs300=False):
    """返回当天尝试序号。重启和多个进程共用同一份计数和重试时间。"""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("每日请求上限应在 1 至 1000 之间")
    if hs300 and limit > 60:
        raise ValueError("沪深300每日最多 60 次")
    day = stamp[:10]
    with closing(connect(target, create=True)) as db:
        if not exists(db, "daily_usage") or (hs300 and not exists(db, "index_reports")):
            initialize(db)
        p = prefix(db)
        with backend.transaction(db):
            _lock(db)
            current = db.execute(f"SELECT day,status,updated FROM {p}daily_updates ORDER BY day DESC LIMIT 1").fetchone()
            if not current:
                current = db.execute(f"SELECT day,status,updated FROM {p}daily_research ORDER BY day DESC LIMIT 1").fetchone()
            if current and current[0] > day:
                raise ValueError("已有观测记录晚于当前日期")
            increment = 1
            if current and current[0] == day:
                if not (retry or automatic):
                    return False
                if not hs300 and p and exists(db, "index_reports") and db.execute(
                        "SELECT 1 FROM public.hithink_index_reports WHERE day=?", (day,)).fetchone():
                    return False
                table = "index_reports" if hs300 else "daily_research"
                if current[1] == "ready" and db.execute(f"""SELECT 1 FROM {p}{table} WHERE day=?
                        AND version=(SELECT max(version) FROM {p}observations WHERE day=?)""",(day,day)).fetchone():
                    return False
                usage = db.execute(f"""SELECT attempts,retry_at,changed,calls,ceiling FROM {p}daily_usage
                                       WHERE day=?""",(day,)).fetchone()
                if current[1] == "running":
                    last = usage[2] if usage else current[2]
                    if (datetime.fromisoformat(stamp)-datetime.fromisoformat(last)).total_seconds() < 1800:
                        if automatic:
                            return False
                        raise ValueError("当日任务仍在执行，半小时后才能手动恢复")
                elif automatic and not (hs300 and current[1] == "ready") and (
                        not usage or not usage[1] or stamp < usage[1]):
                    return False
                if usage:
                    # 重启或手动恢复不能放宽当天已经设置的上限。
                    limit = min(limit, usage[4])
                    # 等待名单时不发供应商请求。首轮取数仍保留两次故障重试机会。
                    if hs300 and current[1] == "waiting" and not usage[3]:
                        increment = 0
                if hs300 and usage and usage[3] >= limit:
                    return False
                if automatic and usage and (usage[0] > len(RETRY_MINUTES) or usage[3] >= limit):
                    return False
            db.execute(f"""INSERT INTO {p}daily_updates(day,updated,status,note) VALUES(?,?,'running','正在更新')
                ON CONFLICT(day) DO UPDATE SET updated=excluded.updated,status='running',note=excluded.note""",
                       (day, stamp))
            db.execute(f"""INSERT INTO {p}daily_usage AS u(day,attempts,calls,ceiling,by_kind,changed,refresh,failures)
                VALUES(?,1,0,?,'{{}}',?,0,0) ON CONFLICT(day) DO UPDATE SET attempts=u.attempts+?,
                changed=excluded.changed,ceiling=excluded.ceiling,retry_at=NULL""", (day,limit,stamp,increment))
            return db.execute(f"SELECT attempts FROM {p}daily_usage WHERE day=?", (day,)).fetchone()[0]


class Meter:
    """发请求前先持久扣减。进程中断时宁可多计一次，也不能绕过上限。"""

    def __init__(self, db, day, attempt, request, clock):
        self.db, self.day, self.attempt = db, day, attempt
        self.request, self.clock = request, clock
        self.transient = self.blocked = False
        self.failures = 0
        row = db.execute(f"SELECT by_kind,refresh,ceiling FROM {prefix(db)}daily_usage WHERE day=? AND attempts=?",
                         (day,attempt)).fetchone()
        if not row:
            raise ValueError("当日任务已由其他进程接管")
        self.counts, self.refresh, self.limit = json.loads(row[0]), bool(row[1]), row[2]

    def __call__(self, path, params):
        kind = path.split("/")[-1] if "financials/" in path else path
        return self.counted(kind, lambda: self.request(path, params))

    @property
    def remaining(self):
        return self.limit - sum(self.counts.values())

    def counted(self, kind, send):
        stamp = self.clock().strftime("%F %T")
        if stamp[:10] != self.day:
            raise ValueError("采集跨日")
        self.counts[kind] = self.counts.get(kind,0)+1
        with backend.transaction(self.db):
            changed = self.db.execute(f"""UPDATE {prefix(self.db)}daily_usage
                SET calls=calls+1, changed=?, by_kind=? WHERE day=? AND attempts=? AND calls<ceiling""",
                (stamp,dump(self.counts),self.day,self.attempt)).rowcount
        if not changed:
            self.blocked = True
            raise th.StopCollection("已达到观市当日请求上限或任务已交接，停止更新")
        try:
            return send()
        except (th.StopCollection, th.MissingPermission):
            self.blocked = True
            self.failures += 1
            raise
        except (th.SourceError,OSError) as exc:
            self.failures += 1
            if isinstance(exc,(OSError,th.TemporarySourceError)):
                self.transient = True
            raise

    def finish(self, stamp, status, note, version=None, extra=None, notices=None, sectors=None,
               *, members=None, defer_until=None):
        p = prefix(self.db)
        retry_at = defer_until
        if (self.transient and not self.blocked and self.attempt <= len(RETRY_MINUTES)
                and status in ("failed","partial")):
            later = datetime.fromisoformat(stamp)+timedelta(minutes=RETRY_MINUTES[self.attempt-1])
            if later.date().isoformat() == self.day:
                retry_at = later.strftime("%F %T")
        with backend.transaction(self.db):
            changed = self.db.execute(f"""UPDATE {p}daily_usage SET changed=?, failures=failures+?,
                retry_at=CASE WHEN calls<ceiling THEN ? ELSE NULL END,refresh=? WHERE day=? AND attempts=?""",
                (stamp,self.failures,retry_at,int(self.refresh),self.day,self.attempt)).rowcount
            if not changed:
                raise ValueError("当日任务已由其他进程接管")
            self.db.execute(f"UPDATE {p}daily_updates SET updated=?,status=?,note=? WHERE day=?",
                            (stamp,status,note,self.day))
            if members is not None:
                self.db.execute("""INSERT INTO public.hithink_index_reports
                    (day,version,updated,status,note,members,extra,sectors) VALUES(?,?,?,?,?,?,?,?)""",
                    (self.day,version,stamp,status,note,dump(members),dump(extra),dump(sectors)))
            elif status in ("ready","partial"):
                self.db.execute(f"""INSERT INTO {p}daily_research VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(day) DO UPDATE SET updated=excluded.updated,status=excluded.status,
                    note=excluded.note,version=excluded.version,extra=excluded.extra,
                    notices=excluded.notices,sectors=excluded.sectors""",
                    (self.day,stamp,status,note,version,dump(extra),dump(notices),dump(sectors)))


def previous_rows(db, day):
    """只取上一个已存截面，不回看未来日期，不按用户或股票逐行查库。"""
    p = prefix(db)
    reports = f"SELECT day,version,extra FROM {p}daily_research"
    if p and exists(db, "index_reports"):
        reports += " UNION ALL SELECT day,version,extra FROM public.hithink_index_reports"
    last = db.execute(f"""SELECT o.day,o.samples,d.extra FROM {p}observations o
        LEFT JOIN ({reports}) d ON d.day=o.day AND d.version=o.version
        WHERE o.day<? ORDER BY o.day DESC,o.version DESC LIMIT 1""",(day,)).fetchone()
    if not last:
        return {}
    rows = json.loads(last[1]) + (json.loads(last[2]) if last[2] else [])
    return {r["code"]:dict(r,day=last[0]) for r in rows}


def save_public(db, result, attempt):
    day = result["calendar"][-1]
    if result["observed_at"][:10] != day or [r["code"] for r in result["rows"]] != obs.CODES:
        raise ValueError("观测日期或名单不符")
    with backend.transaction(db):
        lock = db.execute("""SELECT attempts FROM public.hithink_daily_usage
                             WHERE day=? FOR UPDATE""",(day,)).fetchone()
        if not lock or lock[0] != attempt:
            raise ValueError("当日任务已由其他进程接管")
        latest = db.execute("""SELECT day,version,calendar FROM public.hithink_observations
                               ORDER BY day DESC,version DESC LIMIT 1""").fetchone()
        if latest and (latest[0] > day or sorted(set(json.loads(latest[2])) | set(result["calendar"]))[-obs.DAYS:]
                       != result["calendar"]):
            raise ValueError("交易日历与此前的观测冲突")
        version = latest[1]+1 if latest and latest[0] == day else 1
        db.execute("INSERT INTO public.hithink_observations VALUES(?,?,?,?,?,?)", (
            day,version,result["observed_at"],dump(result["calendar"]),
            dump(obs._stats(result["rows"])),dump(result["rows"])))
        return version



def health(db, info, stamp, limit):
    """区分今天的调用、报告的实际日期和观测窗口内已证实的缺口。"""
    p, day = prefix(db), stamp[:10]
    report = info.get("report") or {}
    observed = report.get("observed_at","")[:10]
    rows = report.get("rows",[])
    if info.get("coverage"):
        members = set(info["coverage"]["members"])
        rows = [r for r in rows if r["code"][7:].lower()+"."+r["code"][:6] in members]
    stats = dict(day=day, calls=0, limit=limit, attempts=0, failures=0, retry_at=None,
                 by_kind={}, gaps=[], last_close=observed or None)
    if exists(db,"daily_usage"):
        usage = db.execute(f"""SELECT calls,ceiling,attempts,failures,retry_at,by_kind FROM {p}daily_usage
                               WHERE day=? AND changed<=?""",(day,stamp)).fetchone()
        if usage:
            stats.update(calls=usage[0],limit=usage[1],attempts=usage[2],failures=usage[3],
                         retry_at=usage[4],by_kind=json.loads(usage[5]))
    for kind in ("industry","years"):
        dates = [r[kind+"_as_of"] for r in rows if r.get(kind+"_as_of")]
        stats[kind+"_reused"] = sum(d < observed for d in dates)
        stats[kind+"_oldest"] = min(dates,default=None)
    if observed:
        calendar = db.execute(f"SELECT calendar FROM {p}observations WHERE day=? AND version=?",
                              (observed,info["version"])).fetchone()
        seen = {r[0] for r in db.execute(f"""SELECT DISTINCT day FROM {p}observations
                 WHERE observed_at<=? ORDER BY day DESC LIMIT ?""",(stamp,obs.DAYS))}
        stats["gaps"] = [d for d in json.loads(calendar[0]) if min(seen) <= d and d not in seen]
    return stats


def next_attempt(target, stamp):
    """下次只检查任务时间。成功、权限失败和明确限流均等到下一个交易日。"""
    if not backend.is_postgres_target(target) and not (target / obs.FILENAME).is_file():
        return None
    with closing(connect(target)) as db:
        p = prefix(db)
        if not exists(db,"daily_usage"):
            return None
        row = db.execute(f"""SELECT d.status,u.changed,u.retry_at,u.attempts,u.calls,u.ceiling
               FROM {p}daily_usage u JOIN {p}daily_updates d ON u.day=d.day WHERE u.day=?""",
                         (stamp[:10],)).fetchone()
        if not row or row[3] > len(RETRY_MINUTES) or row[4] >= row[5]:
            return None
        if row[0] == "running":
            return (datetime.fromisoformat(row[1])+timedelta(minutes=30)).strftime("%F %T")
        return row[2]
