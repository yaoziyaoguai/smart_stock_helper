"""同花顺个人研究样本。只取用户明确指定的公开标的，不访问账户和交易数据库。"""
from datetime import date, datetime, timedelta
import getpass
import http.client
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import market_feed


SHANGHAI = ZoneInfo("Asia/Shanghai")


def now():
    return datetime.now(SHANGHAI)
SAMPLE = "600519,000858,600036,000001,688256,688041"
STATEMENTS = {
    "income-statements": ("operating_income", "net_profit", "parent_holder_net_profit"),
    "balance-sheets": ("accounts_receivable", "assets_total", "total_debt"),
    "cash-flow-statements": ("act_cash_flow_net",),
}
# 应收账款对部分行业不适用，缺失保留为空。其余六项用来判断三表核心字段是否齐全。
CORE_FIELDS = ("operating_income", "net_profit", "parent_holder_net_profit",
               "assets_total", "total_debt", "act_cash_flow_net")
LABELS = {
    "quotes": "行情", "industry": "行业", "valuations": "估值", "income-statements": "利润表",
    "balance-sheets": "资产负债表", "cash-flow-statements": "现金流量表", "notices": "公告",
}
_ALL_STATEMENT_FIELDS = tuple(field for fields in STATEMENTS.values() for field in fields)
INDUSTRY_TTL_DAYS = 7
YEARS_TTL_SEASON_DAYS = 3
YEARS_TTL_OTHER_DAYS = 30


class SourceError(ValueError):
    """只保留可向用户展示的固定说明，不转发上游正文。"""


class TemporarySourceError(SourceError):
    """可在本交易日内有限重试的上游故障。"""


class MissingPermission(SourceError):
    """同一端点无权限时不再重复请求。"""


class StopCollection(SourceError):
    """限流或鉴权失败时结束本次采集。"""


def codes_for(raw, *, limit=10):
    values = raw.replace("，", ",").split(",")
    if not 1 <= len(values) <= limit:
        raise ValueError(f"本次只核对 1 至 {limit} 个股票代码")
    codes = []
    for value in values:
        raw_code = value.strip().lower()
        if re.fullmatch(r"\d{6}\.(sh|sz|bj)", raw_code):
            raw_code = raw_code[7:] + "." + raw_code[:6]
        code = market_feed.normalize_symbol(raw_code)
        if not re.fullmatch(r"(sh\.6|sz\.[03]|bj\.[489])[0-9]{5}", code):
            raise ValueError("请使用沪深北 A 股股票代码，不含基金和指数")
        codes.append(code[3:] + "." + code[:2].upper())
    return list(dict.fromkeys(codes))


def _response(status, raw):
    if status == 429:
        raise StopCollection("触发同花顺限流，请稍后手动重试")
    if status in (401, 403):
        raise StopCollection("同花顺鉴权或权限检查未通过")
    if 500 <= status < 600:
        raise TemporarySourceError(f"HTTP {status}")
    if status != 200:
        raise SourceError(f"HTTP {status}")
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        raise SourceError("响应不是有效的 JSON") from None
    if not isinstance(result, dict) or type(result.get("code")) is not int:
        raise SourceError("缺少业务状态")
    code = result["code"]
    if code in (2001, 4001):
        raise StopCollection("API Key 未通过验证" if code == 2001 else "触发同花顺限流，请稍后手动重试")
    if code in (2003, 2004):
        raise MissingPermission("账号缺少该接口权限")
    if 5000 <= code < 6000:
        raise TemporarySourceError(f"业务错误 {code}")
    if code != 0:
        raise SourceError(f"业务错误 {code}")
    if not isinstance(result.get("data"), dict):
        raise SourceError("缺少数据")
    return result["data"]


def client(key):
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("请在本机配置有效的 HITHINK_FINANCE_API_KEY")
    last = None

    def request(path, params):
        nonlocal last
        if last is not None:
            time.sleep(max(0, 0.6 - (time.monotonic() - last)))
        last = time.monotonic()
        conn = http.client.HTTPSConnection("fuyao.aicubes.cn", timeout=10)
        try:
            conn.request("GET", "/api/" + path + "?" + urlencode(params, safe=","),
                         headers={"X-api-key": key, "Accept": "application/json"})
            response = conn.getresponse()
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000 or key.encode() in raw:
                raise SourceError("响应异常，已丢弃")
            return _response(response.status, raw)
        except (http.client.HTTPException, OSError):
            raise TemporarySourceError("请求失败或超时") from None
        finally:
            conn.close()

    return request


def _text(raw):
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 500:
        raise SourceError("文本字段异常")
    return raw.strip()


def _number(raw):
    if raw is None:
        return None
    if type(raw) not in (int, float) or abs(raw) > 1e30 or not math.isfinite(raw):
        raise SourceError("数值字段异常")
    return raw


def _timestamp(ms):
    if type(ms) is not int or not 100_000_000_000 < ms < 4_102_444_800_000:
        raise SourceError("日期缺失或时间单位不正确")
    return datetime.fromtimestamp(ms / 1000, SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def _items(obj, field="item"):
    if not isinstance(obj, dict) or not isinstance(obj.get(field), list) or not all(
        isinstance(r, dict) for r in obj[field]
    ):
        raise SourceError("缺少有效记录列表")
    return obj[field]


def recent_trading_days(request, today):
    start = today - timedelta(days=45)
    data = request("a-share/calendar/trading-days",
                   dict(start_date=start.strftime("%Y%m%d"), end_date=today.strftime("%Y%m%d")))
    days = []
    for item in _items(data):
        stamp = _timestamp(item.get("date_ms"))
        day = stamp[:10]
        if (day.replace("-", "") != item.get("date") or stamp[11:] != "00:00:00" or
                not start.isoformat() <= day <= today.isoformat() or (days and day <= days[-1])):
            raise SourceError("交易日历日期或顺序不一致，停止观测")
        if datetime.fromisoformat(day).weekday() >= 5:
            raise SourceError("日历含非交易周末，停止观测")
        days.append(day)
    if not days:
        raise SourceError("未取得交易日历")
    return days


def _parse_group(kind, data, row, today):
    if kind in ("quotes", "valuations"):
        stamp = _timestamp(data.get("timestamp"))
        if stamp[:10] > today:
            raise SourceError("数据日期晚于查看日")
        fields = ("last_price", "price_change_ratio_pct", "volume", "turnover") if kind == "quotes" else (
            "pe_ttm", "pb_mrq", "ps_ttm", "pcf_ttm", "pe_mrq")
        values = {k: _number(row.get(k)) for k in fields}
        if kind == "quotes":
            if not values["last_price"] or values["last_price"] < 0:
                raise SourceError("暂无有效成交价")
            values["amount"] = values.pop("turnover")
        elif all(n is None for n in values.values()):
            raise SourceError("暂无可用估值")
        elif row.get("name") is not None:
            values["name"] = _text(row["name"])
        return dict(values, timestamp=stamp)
    if kind == "industry":
        matches = {(_text(entry.get("thscode")), _text(entry.get("name")))
                   for entry in _items(row, "index_list") if entry.get("type") == "industry"}
        if len(matches) != 1:
            raise SourceError("多个行业待确认" if matches else "没有匹配的行业")
        index, name = next(iter(matches))
        return {"code": index, "name": name}
    if kind == "notices":
        notices = []
        for item in _items(data, "items")[:2]:
            day = _text(item.get("date"))
            try:
                valid = date.fromisoformat(day).isoformat() == day and day <= today
            except ValueError:
                valid = False
            if not valid:
                raise SourceError("公告日期异常")
            url = item.get("pc_url")
            link = url if isinstance(url, str) and re.fullmatch(
                r"https?://news\.10jqka\.com\.cn/field/sn/\d{8}/\d+\.shtml", url) else None
            notices.append(dict(date=day, title=_text(item.get("title")), url=link))
        return notices
    years = {}
    for entry in _items(row):
        end = _timestamp(entry.get("period_end_ms"))[:10]
        disclosed = _timestamp(entry.get("report_date_ms"))[:10]
        if (entry.get("thscode") != row["thscode"] or entry.get("currency") != "CNY"
                or entry.get("period") != "annual" or not end.endswith("-12-31")
                or end in years or not end <= disclosed <= today):
            raise SourceError("年报标的、口径或日期待核对")
        years[end] = dict(disclosed=disclosed, **{k: _number(entry.get(k)) for k in STATEMENTS[kind]})
    if not years:
        raise SourceError("无可用年报")
    return years


def _iso_date(raw):
    if type(raw) is not str or len(raw) != 10:
        return None
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == raw else None


def _reuse_source_date(old, as_of_key, today_date, max_age):
    """核验旧字段的原始采集日。旧行缺少 *_as_of 字段时才回退 day，禁止跨年、未来日和滑动续期。"""
    row_day = None
    if "day" in old:
        row_day = _iso_date(old["day"])
        if row_day is None or row_day > today_date:
            return None
    raw = old[as_of_key] if as_of_key in old else old.get("day")
    src = _iso_date(raw)
    if src is None or src > today_date or src.year != today_date.year:
        return None
    if row_day is not None and src > row_day:
        return None
    if (today_date - src).days > max_age:
        return None
    return src


def _reuse_industry(old, errors, today_date):
    if "industry" in errors:
        return None
    src = _reuse_source_date(old, "industry_as_of", today_date, INDUSTRY_TTL_DAYS)
    ind = old.get("industry")
    if src is None or not isinstance(ind, dict) or set(ind) != {"code", "name"}:
        return None
    try:
        cleaned = {"code": _text(ind["code"]), "name": _text(ind["name"])}
    except SourceError:
        return None
    return cleaned, src.isoformat()


def _validate_years_list(raw_years, src_iso):
    if not isinstance(raw_years, list) or len(raw_years) != 3:
        return None
    cleaned = []
    seen = set()
    for item in raw_years:
        if not isinstance(item, dict) or item.get("complete") is not True:
            return None
        period = item.get("period")
        if _iso_date(period) is None or not period.endswith("-12-31") or period > src_iso or period in seen:
            return None
        seen.add(period)
        dates = item.get("dates")
        if not isinstance(dates, list) or len(dates) != 3:
            return None
        if any(_iso_date(d) is None or not period <= d <= src_iso for d in dates):
            return None
        fields = {}
        for k in _ALL_STATEMENT_FIELDS:
            if k not in item:
                return None
            try:
                val = _number(item[k])
            except SourceError:
                return None
            if k in CORE_FIELDS and val is None:
                return None
            fields[k] = val
        cleaned.append(dict(period=period, dates=list(dates), complete=True,
                            mixed_dates=len(set(dates)) > 1, **fields))
    cleaned.sort(key=lambda r: r["period"], reverse=True)
    return cleaned


def _reuse_years_from_tables(old, src_iso):
    if not all(isinstance(old.get(kind), dict) for kind in STATEMENTS):
        return None
    staging = {}
    for kind, stmt_fields in STATEMENTS.items():
        table = {}
        for period, entry in old[kind].items():
            if (_iso_date(period) is None or not period.endswith("-12-31") or period > src_iso
                    or not isinstance(entry, dict)):
                return None
            disclosed = entry.get("disclosed")
            if _iso_date(disclosed) is None or not period <= disclosed <= src_iso:
                return None
            row_vals = {}
            for k in stmt_fields:
                if k not in entry:
                    return None
                try:
                    row_vals[k] = _number(entry[k])
                except SourceError:
                    return None
            table[period] = dict(disclosed=disclosed, **row_vals)
        staging[kind] = table
    return _validate_years_list(_align_years(staging), src_iso)


def _reuse_years(old, errors, today_date):
    if any(k in errors for k in ("years", *STATEMENTS)):
        return None
    max_age = YEARS_TTL_SEASON_DAYS if today_date.month <= 4 else YEARS_TTL_OTHER_DAYS
    src = _reuse_source_date(old, "years_as_of", today_date, max_age)
    if src is None:
        return None
    src_iso = src.isoformat()
    if "years" in old:
        cleaned = _validate_years_list(old["years"], src_iso)
    else:
        cleaned = _reuse_years_from_tables(old, src_iso)
    # 与二筛采用同一个年报窗口。进入五月后不能沿用四月底尚未披露上年报表的旧结果。
    if not current_years(cleaned, today_date):
        return None
    return cleaned, src_iso


def current_years(years, on):
    if not years or len(years) != 3:
        return False
    latest = int(years[0]["period"][:4])
    return (latest >= on.year - (2 if on.month <= 4 else 1)
            and all(y["period"] == f"{latest-i}-12-31" for i,y in enumerate(years)))


def _prepare_reuse(codes, reuse, today_date):
    if not isinstance(reuse, dict):
        return {}, {}
    reused_industry, reused_years = {}, {}
    for code in codes:
        old = reuse.get(code)
        if not isinstance(old, dict) or old.get("code") != code:
            continue
        errors = old.get("errors")
        if not isinstance(errors, dict):
            continue
        ind = _reuse_industry(old, errors, today_date)
        if ind is not None:
            reused_industry[code] = ind
        yrs = _reuse_years(old, errors, today_date)
        if yrs is not None:
            reused_years[code] = yrs
    return reused_industry, reused_years


def batch_rows(data, targets):
    groups = {}
    for row in _items(data):
        code = row.get("thscode")
        if not isinstance(code, str) or code not in targets or code in groups:
            raise SourceError("批次含意外或重复标的")
        groups[code] = row
    return groups


def collect(codes, request, *, observation=False, clock=None, reuse=None):
    """逐批按证券代码核对。请求成功、代码覆盖、字段可用是三种不同状态。"""
    clock = now if clock is None else clock
    started = clock()
    today_date = started.date()
    today = today_date.isoformat()
    if not codes or list(codes) != codes_for(",".join(codes), limit=30 if observation else 10):
        raise ValueError("请传入不重复的标准 A 股代码")
    reused_industry, reused_years = (
        _prepare_reuse(codes, reuse, today_date) if observation and reuse is not None else ({}, {})
    )
    missing_industry = [c for c in codes if c not in reused_industry]
    missing_years = [c for c in codes if c not in reused_years]
    series = {code: {"code": code, "errors": {}} for code in codes}
    batch = ",".join(codes)
    calls = [("quotes", "a-share/prices/snapshot", {"thscodes": batch})]
    if missing_industry:
        calls.append(("industry", "a-share-index/constituents/ths-index-list-by-stock",
                      {"thscode": ",".join(missing_industry)}))
    calls.append(("valuations", "a-share/valuations/snapshot", {"thscodes": batch}))
    # 三表按缺失标的重新分批，每批最多十只。观测模式不查询逐股公告，也不假装已经排查过公告。
    for start in range(0, len(missing_years), 10):
        group = ",".join(missing_years[start:start+10])
        for kind in STATEMENTS:
            calls.append((kind, f"a-share/financials/{kind}-batch", dict(thscodes=group, period="annual", limit=3)))
    if not observation:
        for code in codes:
            calls.append(("notices", "news/notice/list", dict(thscode=code, ctime="0", limit=2)))

    successes = 0
    for kind, path, params in calls:
        targets = (params.get("thscodes") or params["thscode"]).split(",")
        try:
            data = request(path, params)
            groups = {targets[0]: data} if kind == "notices" else batch_rows(data, targets)
        except StopCollection as exc:
            raise StopCollection(f"{LABELS[kind]} · {exc}") from None
        except SourceError as exc:
            if observation and isinstance(exc, MissingPermission):
                raise StopCollection(f"{LABELS[kind]} · {exc}") from None
            for code in targets:
                series[code]["errors"][kind] = str(exc)
            # 同一接口已失败时，不再逐只重复请求。
            if kind == "notices":
                for stock in series.values():
                    if kind not in stock and kind not in stock["errors"]:
                        stock["errors"][kind] = "前次请求失败，停止查询"
                break
            continue
        successes += 1
        for code in targets:
            stock = series[code]
            try:
                if code not in groups:
                    raise SourceError("批次缺少该股")
                stock[kind] = _parse_group(kind, data, groups[code], today)
            except SourceError as exc:
                stock["errors"][kind] = str(exc)
    planned = len(calls)
    market_day = today
    # 节假日仍可查上一交易日的资料。只有批次日期与自然日不同时才多查一次日历。
    if not observation and any(s[k]["timestamp"][:10] != today
                               for s in series.values() for k in ("quotes", "valuations") if k in s):
        planned += 1
        try:
            market_day = recent_trading_days(request, started.date())[-1]
            successes += 1
        except (StopCollection, MissingPermission):
            raise
        except SourceError:
            market_day = None
    finished = clock()
    if finished.date() != started.date():
        raise SourceError("采集跨日，请重新核对")
    for code, stock in series.items():
        for kind in ("quotes", "valuations"):
            if kind not in stock:
                continue
            stamp = stock[kind]["timestamp"]
            if stamp > finished.strftime("%Y-%m-%d %H:%M:%S"):
                del stock[kind]
                stock["errors"][kind] = "批次晚于采集时间"
            elif not market_day:
                stock["errors"][kind] = "未能核对交易日历，请查看数据时间"
            elif stamp[:10] != market_day:
                stock["errors"][kind] = f"批次日期与最近交易日 {market_day} 不同"
        if code in reused_industry:
            stock["industry"], stock["industry_as_of"] = reused_industry[code]
        else:
            stock["industry_as_of"] = today if ("industry" in stock and "industry" not in stock["errors"]) else None
        if code in reused_years:
            stock["years"], stock["years_as_of"] = reused_years[code]
        else:
            stock["years"] = _align_years(stock)
            if len(stock["years"]) != 3 or not all(r["complete"] for r in stock["years"]):
                stock["errors"]["years"] = "三年报表的披露日、收入、利润、资产负债或现金流未齐"
                stock["years_as_of"] = None
            elif any(k in stock["errors"] for k in STATEMENTS):
                stock["years_as_of"] = None
            else:
                stock["years_as_of"] = today
    if observation:
        for stock in series.values():
            stock["errors"]["notices"] = "观测样本不查询逐股公告"
    return dict(observed_at=finished.strftime("%Y-%m-%d %H:%M:%S"), rows=list(series.values()),
                market_day=market_day, succeeded=successes, planned=planned, labels={**LABELS, "years": "跨表核对"})


def _align_years(stock):
    # 同一报告期三表的披露日期可能不同。只展示逐表证据，不生成历史交易信号。
    tables = [stock.pop(k, {}) for k in STATEMENTS]
    periods = sorted(set().union(*tables), reverse=True)
    years = []
    for period in periods:
        entries = [t.get(period, {}) for t in tables]
        dates = [entry.get("disclosed") for entry in entries]
        fields = {k: v for entry in entries for k, v in entry.items() if k != "disclosed"}
        complete = all(dates) and all(fields.get(k) is not None for k in CORE_FIELDS)
        years.append(dict(period=period, dates=dates, complete=complete,
                          mixed_dates=len(set(d for d in dates if d)) > 1, **fields))
    return years


def write_report(result, path):
    path = Path(path).expanduser()
    if path.suffix.lower() != ".html":
        raise ValueError("研究报告只接受新建的 .html 文件")
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    template = Path(__file__).with_name("hithink_report.html").read_text(encoding="utf-8")
    content = template.replace("<!--STUDY_DATA-->", payload)
    with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
        output.write(content)


def local_client():
    key = os.environ.get("HITHINK_FINANCE_API_KEY")
    if not key and sys.stdin.isatty():
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                key = getpass.getpass("同花顺 API Key（仅本次使用，输入不回显） ")
            except getpass.GetPassWarning:
                raise ValueError("终端无法隐藏输入，请在本机设置 HITHINK_FINANCE_API_KEY") from None
    return client(key)


def run(raw_codes, report, *, clock=None):
    codes = codes_for(raw_codes)
    if report and (not report.expanduser().parent.is_dir() or report.suffix.lower() != ".html" or report.expanduser().exists()):
        raise ValueError("请指定尚不存在的 .html 报告路径")
    result = collect(codes, local_client(), clock=clock)
    print(f"同花顺 · 个人研究 · {result['observed_at']} 上海时间 · 请求成功 {result['succeeded']}/{result['planned']}")
    for row in result["rows"]:
        mismatches = sum(r["mixed_dates"] for r in row["years"])
        print(row["code"], row.get("industry", {}).get("name", "行业未知"),
              f"三表可核对 {sum(r['complete'] for r in row['years'])}/3 年 · 披露日不一致 {mismatches} 年",
              " ".join(f"{result['labels'][k]} · {v}" for k, v in row["errors"].items()))
    if report:
        write_report(result, report)
        print("本地研究报告", report.expanduser())
    return 1 if any(r["errors"] for r in result["rows"]) else 0
