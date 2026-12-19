"""固定公开样本的盘后观测。独立于个人账户，单次运行只记录真实当日。"""
from collections import Counter
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
import os
import sqlite3

import market_feed
import provider_hithink as th


# 白酒、银行、半导体等样本仅用来测试覆盖和一致性。更改名单须重新开一组观测。
CODES = [
    "600519.SH", "000858.SZ", "600036.SH", "000001.SZ", "688256.SH", "688041.SH",
    "601318.SH", "601398.SH", "600030.SH", "600900.SH", "600276.SH", "300760.SZ",
    "300750.SZ", "002594.SZ", "600309.SH", "600019.SH", "000333.SZ", "002415.SZ",
    "601857.SH", "601088.SH", "600028.SH", "000651.SZ", "002475.SZ", "600887.SH",
    "000725.SZ", "300059.SZ", "600050.SH", "601668.SH", "688981.SH", "300015.SZ",
]
DAYS = 10
FILENAME = "hithink-observations.sqlite3"


def _now():
    return datetime.now(th.SHANGHAI)


def _calendar(request, today):
    days = th.recent_trading_days(request, today)
    if days[-1] != today.isoformat():
        raise th.SourceError("交易日历未确认今天开市，未新增观测")
    if len(days) < DAYS:
        raise th.SourceError("交易日历不足十天，无法核对漏跑")
    return days[-DAYS:]


def _fen(raw):
    if type(raw) not in (int, float):
        return None
    v = Decimal(str(raw)) * 100
    if not v.is_finite() or not 0 < v <= 1_000_000_000 or v != v.to_integral_value():
        return None
    return int(v)


def _daily_rows(data, codes, day):
    if data.get("interval") != "1d" or data.get("adjust") != "none":
        raise th.SourceError("返回日线周期或复权口径不符")
    values = {}
    for group in th._items(data):
        code = group.get("thscode")
        if code not in codes or code in values:
            raise th.SourceError("日线标的重复或不在请求内")
        bars = th._items(group)
        if len(bars) != 1 or th._timestamp(bars[0].get("date_ms"))[:10] != day:
            values[code] = {"reason": "日线缺失或日期不符"}
            continue
        bar = bars[0]
        amount = th._number(bar.get("volume"))
        values[code] = {"daily_fen": _fen(bar.get("close_price"))}
        if amount is None or amount <= 0:
            values[code]["reason"] = "成交量缺失或为零，交易状态待核"
    return values


def _valid_stamp(stamp, cutoff, end):
    if not isinstance(stamp, str) or len(stamp) != 19 or not cutoff <= stamp <= end:
        return False
    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S") == stamp
    except ValueError:
        return False


def _compare(stock, daily, ref, finished):
    day = finished.date().isoformat()
    now_stamp = finished.strftime("%Y-%m-%d %H:%M:%S")
    cutoff = day + " 15:00:00"
    quote = stock.get("quotes", {})
    info = dict(state="missing", daily_fen=daily.get("daily_fen"), reference_fen=_fen(ref.get("price")),
                snapshot_fen=_fen(quote.get("last_price")), source=ref.get("source"), at=ref.get("quote_at"))
    # 独立行情对日线、快照对日线是两次核对。即使快照有误，也不能删掉可比的价差。
    info["snapshot_state"] = "missing"
    if not daily.get("reason") and info["daily_fen"] is not None:
        if (info["snapshot_fen"] is not None and _valid_stamp(quote.get("timestamp"), cutoff, now_stamp)
                and (quote.get("volume") or 0) > 0):
            info["snapshot_state"] = "same" if info["snapshot_fen"] == info["daily_fen"] else "conflict"
    if daily.get("reason"):
        info["reason"] = daily["reason"]
    elif info["daily_fen"] is None:
        info["reason"] = "未取得可核对的当日未复权收盘价"
    elif not ref or info["source"] not in ("eastmoney", "tencent"):
        info["reason"] = "独立行情缺失或来源未识别"
    elif ref.get("code") != stock["code"][7:].lower() + "." + stock["code"][:6]:
        info["reason"] = "独立行情代码不符"
    elif (not _valid_stamp(info["at"], cutoff, now_stamp) or ref.get("trade_date") != day
          or ref.get("out_of_order")):
        info["reason"] = "独立行情非当日收盘后有效报价"
    elif ref.get("tradable") is not True or info["reference_fen"] is None:
        info["reason"] = "无独立有效成交，停牌情况待核实"
    else:
        delta = info["daily_fen"] - info["reference_fen"]
        info["delta_fen"] = delta
        info["state"] = "within" if abs(delta) <= 1 else "different"
    return info


def _check_window(started):
    if (started.hour, started.minute) < (15, 5) or started.weekday() >= 5:
        raise ValueError("只在交易日上海时间 15:05 以后记录，不补造历史样本")


def observe(request, reference, *, clock=_now, reuse=None):
    started = clock()
    _check_window(started)
    today = started.date()
    days = _calendar(request, today)
    result = verified_rows(CODES, request, reference, clock=clock, started=started, reuse=reuse)
    result.update(calendar=days)
    result["planned"] += 1
    result["succeeded"] += 1
    return result


def verified_rows(codes, request, reference, *, clock, started, reuse=None):
    today = started.date()
    result = th.collect(codes, request, observation=True, clock=clock, reuse=reuse)
    bars = {}
    start = started.replace(hour=0, minute=0, second=0, microsecond=0)
    for i in range(0, len(codes), 10):
        group = codes[i:i+10]
        result["planned"] += 1
        try:
            data = request("a-share/prices/historical-batch", dict(
                thscodes=",".join(group), interval="1d", adjust="none",
                start=int(start.timestamp()*1000), end=int(started.timestamp()*1000)))
            bars.update(_daily_rows(data, group, today.isoformat()))
            result["succeeded"] += 1
        except (th.StopCollection, th.MissingPermission):
            raise
        except th.SourceError as exc:
            for code in group:
                bars[code] = {"reason": str(exc)}
    symbols = {c: c[7:].lower() + "." + c[:6] for c in codes}
    try:
        other = reference(list(symbols.values()))
    except market_feed.MarketDataError:
        other = {}
    finished = clock()
    if finished.date() != today:
        raise ValueError("采集跨日，放弃本次观测")
    for row in result["rows"]:
        code = row["code"]
        row["verification"] = _compare(row, bars.get(code, {}), other.get(symbols[code], {}), finished)
    result["observed_at"] = finished.strftime("%Y-%m-%d %H:%M:%S")
    return result


def _stats(rows):
    counts = Counter(row["verification"]["state"] for row in rows)
    snapshots = Counter(row["verification"]["snapshot_state"] for row in rows)
    return dict(matched=counts["within"], different=counts["different"], conflict=snapshots["conflict"],
                snapshot_missing=snapshots["missing"],
                missing=counts["missing"], expected=len(rows),
                complete=sum(not (set(row["errors"]) - {"notices"}) for row in rows),
                mixed=sum(any(y["mixed_dates"] for y in row["years"]) for row in rows))


def progress(db):
    """同日只计最新版本。缺跑的交易日也占满样本数，不能隐去。"""
    records = db.execute("""SELECT day, version, calendar, stats, observed_at FROM observations
        WHERE (day,version) IN (SELECT day, MAX(version) FROM observations GROUP BY day)
        ORDER BY day DESC LIMIT ?""", (DAYS,)).fetchall()
    if not records:
        raise ValueError("尚无观测记录")
    latest = records[0]
    days = [d for d in json.loads(latest[2]) if d >= records[-1][0]]
    actual = {day: dict(json.loads(stats), day=day, version=version, at=stamp)
              for day, version, _, stats, stamp in records}
    series = [actual.get(d, dict(day=d, version=0, expected=len(CODES), missing=len(CODES),
                                 snapshot_missing=len(CODES))) for d in days]
    totals = {k: sum(row.get(k, 0) for row in series) for k in
              ("expected", "matched", "different", "conflict", "snapshot_missing", "missing", "mixed", "complete")}
    comparable = totals["matched"] + totals["different"]
    observed = sum(row["version"] > 0 for row in series)
    first, n = db.execute("SELECT min(day), count(distinct day) FROM observations").fetchone()
    return dict(totals, days=series, first=first, lifetime=n, observed=observed, target=DAYS, comparable=comparable,
                agreement=round(totals["matched"] * 100 / comparable, 2) if comparable else None)


SCHEMA_ID = 0x47534F31


def _open(path):
    # 每份观测独立存放。拒绝借用已有数据库或把观测写入符号链接。
    if path.is_symlink():
        raise ValueError("请指定独立的观测目录")
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            raise ValueError("另一个进程正在建立观测库，请稍后重试") from None
        with closing(sqlite3.connect(path)) as db:
            db.executescript(f"""BEGIN;
                PRAGMA application_id={SCHEMA_ID};
                CREATE TABLE observations(
                  day TEXT NOT NULL, version INTEGER NOT NULL, observed_at TEXT NOT NULL,
                  calendar TEXT NOT NULL, stats TEXT NOT NULL, samples TEXT NOT NULL,
                  PRIMARY KEY(day,version));
                COMMIT;""")
    return _checked(path, "rw")


def _checked(path, mode="ro"):
    if path.is_symlink() or not path.is_file():
        raise ValueError("未找到独立观测库，请先在交易日运行观测")
    db = sqlite3.connect(path.absolute().as_uri()+"?mode="+mode, uri=True)
    try:
        if db.execute("PRAGMA application_id").fetchone()[0] != SCHEMA_ID:
            raise ValueError("该文件不属于观市独立观测库")
        last = db.execute("SELECT samples FROM observations ORDER BY day DESC,version DESC LIMIT 1").fetchone()
        if last and [r["code"] for r in json.loads(last[0])] != CODES:
            raise ValueError("样本名单已经变化，请使用新的观测目录")
    except (ValueError, KeyError, TypeError, sqlite3.Error):
        db.close()
        raise
    return db


def _revision(db, day, retry):
    latest = db.execute("SELECT day,version FROM observations ORDER BY day DESC,version DESC LIMIT 1").fetchone()
    if latest and latest[0] > day:
        raise ValueError("观测库已有更晚的记录，请核实本机日期")
    version = latest[1] if latest and latest[0] == day else 0
    if version and not retry:
        raise ValueError("今天已完成观测。查看用 --status，确需新增版本用 --retry")
    return version + 1


def _filename(directory, day, version):
    return directory / f"guanshi-{day}-v{version}.html"


def save(directory, result, *, retry=False):
    created = None
    try:
        with closing(_open(directory / FILENAME)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            summary, created = save_in_transaction(directory, db, result, retry=retry)
        return summary, created
    except BaseException:
        # 仅在新建报告后提交失败回滚时清理本次新建文件，绝不误删已存在的同名文件。
        if created is not None:
            try:
                os.unlink(created)
            except OSError:
                pass
        raise


def save_in_transaction(directory,db,result,*,retry):
    day = result["calendar"][-1]
    if (result["observed_at"][:10] != day or [r["code"] for r in result["rows"]] != CODES):
        raise ValueError("观测日期或名单不符")
    version = _revision(db, day, retry)
    # 若日历截断或漏掉已登记的近期交易日，不允许无声缩小统计分母。
    previous = db.execute("SELECT calendar FROM observations ORDER BY day DESC,version DESC LIMIT 1").fetchone()
    if previous:
        recent = sorted(set(json.loads(previous[0])) | set(result["calendar"]))[-DAYS:]
        if recent != result["calendar"]:
            raise ValueError("交易日历与此前的观测冲突，请核实后重试")
    db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?)", (
        day, version, result["observed_at"], json.dumps(result["calendar"]),
        json.dumps(_stats(result["rows"])), json.dumps(result["rows"], ensure_ascii=False, allow_nan=False)))
    summary = progress(db)
    path = _filename(directory, day, version)
    th.write_report(dict(result, progress=summary), path)
    return summary, path


def run(directory, *, retry=False, status=False):
    directory = directory.expanduser()
    path = directory / FILENAME
    if status:
        with closing(_checked(path)) as db:
            summary = progress(db)
        latest = summary["days"][-1]
        report = _filename(directory, latest["day"], latest["version"])
    else:
        if path.exists() or path.is_symlink():
            with closing(_checked(path)) as db:
                _revision(db, _now().date().isoformat(), retry)
        _check_window(_now())
        request = th.local_client()
        result = observe(request, market_feed.MarketFeed(enable_datacenter_funda=False).batch_quotes)
        summary, report = save(directory, result, retry=retry)
        latest = summary["days"][-1]
    agreement = str(summary["agreement"]) + "%" if summary["agreement"] is not None else "暂无可比数据"
    print(f"自 {summary['first']} 起累计记录 {summary['lifetime']} 个交易日。以下统计截至 {latest['day']}。")
    print(f"最近十个交易日 · 已记录 {summary['observed']}/{DAYS} 个交易日 · 本窗口 {summary['expected']} 个观察位")
    print(f"可比 {summary['comparable']}，相差不超过一分 {summary['matched']}，一致率 {agreement}，"
          f"价差超限 {summary['different']}，待核 {summary['missing']}")
    print(f"另核同花顺快照与日线 · 价格冲突 {summary['conflict']}，未能比较 {summary['snapshot_missing']}")
    for row in summary["days"]:
        print(row["day"], f"第 {row['version']} 版，三表披露日不一 {row['mixed']} 只" if row["version"] else "漏跑")
    print("本机报告", report if report.is_file() else "未找到原报告文件")
    incomplete = (latest["matched"] != len(CODES) or latest["complete"] != len(CODES)
                  or latest["conflict"] or latest.get("snapshot_missing"))
    return int(not status and bool(incomplete))
