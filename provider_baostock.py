"""个人研究用 BaoStock 盘后数据，交易报价与后复权收盘价分别保存。"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager, redirect_stdout
import contextvars
from datetime import date, datetime, timedelta, timezone
import fcntl
import json
import logging
from math import isfinite
import os
from pathlib import Path
import re
import socket
import sys
import time
import types
from unittest.mock import NonCallableMock
from zoneinfo import ZoneInfo


PRICE_FIELDS = "date,code,open,high,low,close,preclose,volume,tradestatus,isST,adjustflag"
HISTORY_DAYS = 121
UNIVERSE = "沪深300"
TRACKING_ETF = "sh.510300"
COOLDOWN_ERROR_CODE = "10001011"
SESSION_EXPIRED_ERROR_CODE = "10001001"
DEFAULT_COOLDOWN_SECONDS = 1800.0
DEFAULT_QUERY_MIN_INTERVAL_SEC = 0.42
BACKGROUND_QUERY_MIN_INTERVAL_SEC = 1.25
BACKGROUND_COOLDOWN_SECONDS = 21600.0

_ACTIVE_COOLDOWN_PATH: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "baostock_cooldown_path", default=None
)
_ACTIVE_COOLDOWN_SECONDS: contextvars.ContextVar[float] = contextvars.ContextVar(
    "baostock_cooldown_seconds", default=DEFAULT_COOLDOWN_SECONDS
)
_ACTIVE_MIN_INTERVAL_SEC: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "baostock_min_interval_sec", default=None
)


class DataUnavailable(RuntimeError):
    """上游查询失败或当期数据不完整。"""


class BaoStockCooldownError(RuntimeError):
    """BaoStock 触发 10001011 IP 限流/黑名单冷却保护，须立即中止避免继续重试。"""


class NotTradingDay(ValueError):
    """交易日历确认该日休市。"""


def _default_state_dir() -> Path:
    raw = os.environ.get("GUANSHI_STATE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".guanshi"


def _default_cooldown_path() -> Path:
    return _default_state_dir() / "baostock-cooldown.json"


def _resolve_cooldown_path(cooldown_path: Path | str | None = None) -> Path:
    if cooldown_path is not None:
        return Path(cooldown_path).expanduser()
    active = _ACTIVE_COOLDOWN_PATH.get()
    if active is not None:
        return active
    return _default_cooldown_path()


def _record_cooldown(
    reason: str = "",
    *,
    cooldown_path: Path | str | None = None,
    cooldown_seconds: float | None = None,
    error_code: str = COOLDOWN_ERROR_CODE,
    now: float | None = None,
) -> dict:
    path = _resolve_cooldown_path(cooldown_path)
    duration = float(
        _ACTIVE_COOLDOWN_SECONDS.get() if cooldown_seconds is None else cooldown_seconds
    )
    if not isfinite(duration) or duration < 0.0:
        duration = DEFAULT_COOLDOWN_SECONDS
    ts = time.time() if now is None else float(now)
    until = ts + duration
    payload = {
        "error_code": str(error_code),
        "reason": str(reason),
        "triggered_at_epoch": ts,
        "triggered_at": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds"),
        "cooldown_until_epoch": until,
        "cooldown_until": datetime.fromtimestamp(until, tz=timezone.utc).isoformat(timespec="seconds"),
        "cooldown_seconds": duration,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_path = path.with_name(f"{path.name}.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(path)
    except OSError:
        logging.getLogger("guanshi.provider_baostock").warning("写入 BaoStock 冷却状态失败：%s", path, exc_info=True)
    return payload


def get_cooldown_state(
    *,
    cooldown_path: Path | str | None = None,
    now: float | None = None,
) -> dict | None:
    path = _resolve_cooldown_path(cooldown_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    until = data.get("cooldown_until_epoch")
    if isinstance(until, bool) or not isinstance(until, (int, float)) or not isfinite(float(until)):
        return None
    ts = time.time() if now is None else float(now)
    if ts >= float(until):
        return None
    return data


def check_cooldown(
    *,
    cooldown_path: Path | str | None = None,
    now: float | None = None,
) -> None:
    state = get_cooldown_state(cooldown_path=cooldown_path, now=now)
    if state is not None:
        raise BaoStockCooldownError(
            f"BaoStock 处于冷却保护期（截至 {state.get('cooldown_until')}）：{state.get('reason') or state.get('error_code')}"
        )


def clear_cooldown(*, cooldown_path: Path | str | None = None) -> None:
    path = _resolve_cooldown_path(cooldown_path)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_real_baostock(bs) -> bool:
    if isinstance(bs, NonCallableMock):
        return False
    if not isinstance(bs, types.ModuleType):
        return False
    if getattr(bs, "__name__", None) != "baostock":
        return False
    mod_file = getattr(bs, "__file__", None)
    return isinstance(mod_file, str) and bool(mod_file)


def _validate_non_negative_finite(value: float, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(float(value))
        or float(value) < 0.0
    ):
        raise ValueError(f"{name} 须为非负有限数值")
    return float(value)


@contextmanager
def gentle_pacing(
    min_interval_sec: float = BACKGROUND_QUERY_MIN_INTERVAL_SEC,
    *,
    cooldown_seconds: float = BACKGROUND_COOLDOWN_SECONDS,
    cooldown_path: Path | str | None = None,
):
    """为后台静默历史回填注入更宽的串行查询间隔与长冷却退避，绝不挤占主流程或触发高频封禁。"""
    req_int = _validate_non_negative_finite(min_interval_sec, "min_interval_sec")
    req_cd = _validate_non_negative_finite(cooldown_seconds, "cooldown_seconds")
    cur_int = _ACTIVE_MIN_INTERVAL_SEC.get()
    eff_int = req_int if cur_int is None else max(float(cur_int), req_int)
    eff_cd = max(float(_ACTIVE_COOLDOWN_SECONDS.get()), req_cd)
    tok_int = _ACTIVE_MIN_INTERVAL_SEC.set(eff_int)
    tok_cd = _ACTIVE_COOLDOWN_SECONDS.set(eff_cd)
    tok_path = (
        _ACTIVE_COOLDOWN_PATH.set(Path(cooldown_path).expanduser())
        if cooldown_path is not None
        else None
    )
    try:
        yield
    finally:
        if tok_path is not None:
            _ACTIVE_COOLDOWN_PATH.reset(tok_path)
        _ACTIVE_COOLDOWN_SECONDS.reset(tok_cd)
        _ACTIVE_MIN_INTERVAL_SEC.reset(tok_int)


def _resolve_min_interval(bs, min_interval_sec: float | None = None) -> float:
    if min_interval_sec is not None:
        return _validate_non_negative_finite(min_interval_sec, "min_interval_sec")
    if not _is_real_baostock(bs):
        return 0.0
    ctx_int = _ACTIVE_MIN_INTERVAL_SEC.get()
    return max(DEFAULT_QUERY_MIN_INTERVAL_SEC, float(ctx_int) if ctx_int is not None else 0.0)


class _PacedBaoStock:
    """对串行 BaoStock 查询施加速率控制，并在捕获 10001011 时立即熔断写入冷却时间戳。"""

    def __init__(
        self,
        bs,
        *,
        min_interval_sec: float = 0.0,
        cooldown_path: Path | str | None = None,
        cooldown_seconds: float | None = None,
        clock=time.monotonic,
        sleeper=time.sleep,
    ) -> None:
        self._bs = bs
        self.min_interval_sec = float(min_interval_sec)
        self._cooldown_path = cooldown_path
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._sleeper = sleeper
        self._last_query_at: float | None = None

    def _pace(self) -> None:
        if self.min_interval_sec <= 0.0:
            return
        now = self._clock()
        if self._last_query_at is not None:
            remaining = self.min_interval_sec - (now - self._last_query_at)
            if remaining > 0.0:
                self._sleeper(remaining)
                now = self._clock()
        self._last_query_at = now

    def __getattr__(self, name: str):
        attr = getattr(self._bs, name)
        if name.startswith("query_") and callable(attr):
            def _paced_query(*args, **kwargs):
                self._pace()
                res = attr(*args, **kwargs)
                err_code = str(getattr(res, "error_code", "0"))
                if err_code == COOLDOWN_ERROR_CODE:
                    _raise_cooldown(
                        res,
                        name,
                        cooldown_path=self._cooldown_path,
                        cooldown_seconds=self._cooldown_seconds,
                    )
                if err_code == SESSION_EXPIRED_ERROR_CODE and callable(getattr(self._bs, "login", None)):
                    # 长任务会话偶发 10001001 用户未登录时单次节流重登并重放当前查询，避免整批回滚。
                    self._pace()
                    login_res = self._bs.login()
                    _check(
                        login_res,
                        f"{name} 会话自动重登",
                        cooldown_path=self._cooldown_path,
                        cooldown_seconds=self._cooldown_seconds,
                    )
                    self._pace()
                    res = attr(*args, **kwargs)
                    if str(getattr(res, "error_code", "0")) == COOLDOWN_ERROR_CODE:
                        _raise_cooldown(
                            res,
                            name,
                            cooldown_path=self._cooldown_path,
                            cooldown_seconds=self._cooldown_seconds,
                        )
                try:
                    setattr(res, "_guanshi_pacer", self)
                except AttributeError:
                    pass
                return res
            return _paced_query
        return attr


def _raise_cooldown(
    result,
    label: str,
    *,
    cooldown_path: Path | str | None = None,
    cooldown_seconds: float | None = None,
) -> None:
    msg = f"{label}：BaoStock {result.error_code} {getattr(result, 'error_msg', '')}".strip()
    _record_cooldown(
        msg,
        cooldown_path=cooldown_path,
        cooldown_seconds=cooldown_seconds,
        error_code=str(result.error_code),
    )
    raise BaoStockCooldownError(f"{msg}（触发 IP 限流冷却保护，已立即中止）")


def _date(value: str) -> date:
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError(f"日期必须为 YYYY-MM-DD：{value}")
    return result


def _check(
    result,
    label,
    *,
    cooldown_path: Path | str | None = None,
    cooldown_seconds: float | None = None,
):
    code = str(getattr(result, "error_code", ""))
    if code == COOLDOWN_ERROR_CODE:
        _raise_cooldown(
            result,
            label,
            cooldown_path=cooldown_path,
            cooldown_seconds=cooldown_seconds,
        )
    if code != "0":
        raise DataUnavailable(f"{label}：BaoStock {result.error_code} {result.error_msg}")


def _rows(result, label):
    _check(result, label)
    pacer = getattr(result, "_guanshi_pacer", None)
    while True:
        if pacer is not None:
            data_buf = getattr(result, "data", None)
            cur_idx = getattr(result, "cur_row_num", None)
            per_page = getattr(result, "per_page_count", None)
            if isinstance(data_buf, list) and isinstance(cur_idx, int) and len(data_buf) > 0 and cur_idx >= len(data_buf):
                try:
                    page_cap = int(per_page) if per_page is not None else 2000
                except (TypeError, ValueError):
                    page_cap = 2000
                if len(data_buf) == page_cap:
                    pacer._pace()
        if not result.next():
            break
        _check(result, label)
        values = result.get_row_data()
        if len(values) != len(result.fields):
            raise DataUnavailable(f"{label}：字段与返回行不一致")
        yield dict(zip(result.fields, values, strict=True))
    _check(result, label)


def _make_safe_baostock_send_msg(context_mod, cons_mod):
    """修复 BaoStock 0.9.4 socketutil.send_msg 在 TCP EOF (b'') 下无限死循环及吞没传输异常返回 None 导致翻页静默截断的缺陷。"""
    import zlib

    header_len = int(cons_mod.MESSAGE_HEADER_LENGTH)
    split_sep = cons_mod.MESSAGE_SPLIT
    compressed_types = cons_mod.COMPRESSED_MESSAGE_TYPE_TUPLE

    def _safe_send_msg(msg: str) -> str:
        sock_obj = getattr(context_mod, "default_socket", None)
        if sock_obj is None:
            raise DataUnavailable("BaoStock 未建立有效 TCP 连接")
        try:
            sock_obj.sendall((msg + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            tail = b""
            total_bytes = 0
            while True:
                chunk = sock_obj.recv(8192)
                if not chunk:
                    raise DataUnavailable("BaoStock TCP 连接提前关闭（EOF）")
                chunks.append(chunk)
                total_bytes += len(chunk)
                if total_bytes > 64 * 1024 * 1024:
                    raise DataUnavailable("BaoStock 单次响应超过 64 MiB 安全上限")
                tail = (tail + chunk)[-13:]
                if tail == b"<![CDATA[]]>\n":
                    break
            receive = b"".join(chunks)
            if len(receive) < header_len:
                raise DataUnavailable("BaoStock 响应报文头不完整")
            head_str = receive[:header_len].decode("utf-8")
            head_arr = head_str.split(split_sep)
            if len(head_arr) < 3:
                raise DataUnavailable("BaoStock 响应报文头格式异常")
            if head_arr[1] in compressed_types:
                head_inner_len = int(head_arr[2])
                comp_slice = receive[header_len : header_len + head_inner_len]
                if len(comp_slice) < head_inner_len:
                    raise DataUnavailable("BaoStock 压缩响应体被截断")
                body_str = zlib.decompress(comp_slice).decode("utf-8")
                return head_str + body_str
            return receive.decode("utf-8")
        except DataUnavailable:
            raise
        except (OSError, zlib.error, UnicodeDecodeError, ValueError) as exc:
            raise DataUnavailable(f"BaoStock 传输异常：{exc}") from exc

    return _safe_send_msg


@contextmanager
def _baostock_transport_guard(bs):
    if not _is_real_baostock(bs):
        yield
        return
    import baostock.common.contants as bs_cons
    import baostock.common.context as bs_ctx
    import baostock.util.socketutil as bs_sock

    orig_send_msg = bs_sock.send_msg
    bs_sock.send_msg = _make_safe_baostock_send_msg(bs_ctx, bs_cons)
    try:
        yield
    finally:
        bs_sock.send_msg = orig_send_msg


@contextmanager
def _session(
    *,
    min_interval_sec: float | None = None,
    cooldown_path: Path | str | None = None,
    cooldown_seconds: float | None = None,
):
    import baostock as bs

    cd_path = _resolve_cooldown_path(cooldown_path)
    eff_interval = _resolve_min_interval(bs, min_interval_sec)
    eff_cooldown = (
        float(_ACTIVE_COOLDOWN_SECONDS.get())
        if cooldown_seconds is None
        else _validate_non_negative_finite(cooldown_seconds, "cooldown_seconds")
    )

    # 另一进程从同一出口匿名登出会使已有连接报 10001001，按持久化状态目录而非临时容器层串行。
    has_custom_cd = cooldown_path is not None or _ACTIVE_COOLDOWN_PATH.get() is not None
    directory = cd_path.parent if has_custom_cd else _default_state_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "baostock-session.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        check_cooldown(cooldown_path=cd_path)
        tok_path = _ACTIVE_COOLDOWN_PATH.set(cd_path)
        tok_sec = _ACTIVE_COOLDOWN_SECONDS.set(eff_cooldown)
        try:
            with redirect_stdout(sys.stderr), _baostock_transport_guard(bs):
                prev_timeout = socket.getdefaulttimeout()
                socket.setdefaulttimeout(30.0)
                try:
                    _check(
                        bs.login(),
                        "匿名登录",
                        cooldown_path=cd_path,
                        cooldown_seconds=eff_cooldown,
                    )
                    try:
                        yield _PacedBaoStock(
                            bs,
                            min_interval_sec=eff_interval,
                            cooldown_path=cd_path,
                            cooldown_seconds=eff_cooldown,
                        )
                    finally:
                        try:
                            bs.logout()
                        except (OSError, RuntimeError, AttributeError, DataUnavailable):
                            logging.getLogger("guanshi.provider_baostock").warning("BaoStock 登出清理失败", exc_info=True)
                finally:
                    socket.setdefaulttimeout(prev_timeout)
        finally:
            _ACTIVE_COOLDOWN_PATH.reset(tok_path)
            _ACTIVE_COOLDOWN_SECONDS.reset(tok_sec)


def _calendar_map(bs, start, end) -> dict[str, bool]:
    rows = _rows(bs.query_trade_dates(start_date=start, end_date=end), "交易日历")
    result = {}
    for row in rows:
        day = row["calendar_date"]
        if day in result or day < start or day > end or row["is_trading_day"] not in ("0", "1"):
            raise DataUnavailable(f"交易日历无效：{day}")
        result[day] = row["is_trading_day"] == "1"
    expected = (_date(end) - _date(start)).days + 1
    if len(result) != expected:
        raise DataUnavailable(f"交易日历未覆盖 {start} 至 {end}")
    return result


def _calendar(bs, start, end):
    return sorted(day for day, opened in _calendar_map(bs, start, end).items() if opened)


def calendar_map(start: str, end: str) -> dict[str, bool]:
    """含首尾返回逐日开休市映射（True=开市，False=休市），供本地持久化交易所日历。"""
    if _date(start) > _date(end):
        raise ValueError("结束日不能早于开始日")
    with _session() as bs:
        return _calendar_map(bs, start, end)


def trading_days(start: str, end: str) -> list[str]:
    """含首尾。只有上游确认休市的区间才可返回空列表。"""
    if _date(start) > _date(end):
        raise ValueError("结束日不能早于开始日")
    with _session() as bs:
        return _calendar(bs, start, end)


def collect_finance(code: str, asof: str) -> dict:
    """按报告期倒序，选择最近八个完整季度中截至查询日已披露的盈利报告。"""
    if not re.fullmatch(r"(sh|sz)\.[0-9]{6}", code):
        raise ValueError("财报查询需要沪深证券代码")
    day = _date(asof)
    shanghai = ZoneInfo("Asia/Shanghai")
    if day > datetime.now(shanghai).date():
        raise ValueError("财报查询日期不能在未来")
    quarter_ends = ((3, 31), (6, 30), (9, 30), (12, 31))
    this_q = (day.month - 1) // 3
    last_completed = day.year * 4 + this_q
    if day < date(day.year, *quarter_ends[this_q]):
        last_completed -= 1
    report = None
    with _session() as bs:
        for quarter_number in range(last_completed, last_completed - 8, -1):
            year, quarter0 = divmod(quarter_number, 4)
            quarter = quarter0 + 1
            if year < 2007:
                break
            period_end = date(year, *quarter_ends[quarter0])
            candidates = {}
            for row in _rows(bs.query_profit_data(code=code, year=year, quarter=quarter), f"{code} 季频盈利能力"):
                published = _date(row["pubDate"])
                if row["code"] != code or _date(row["statDate"]) != period_end or published < period_end:
                    raise DataUnavailable(f"{code} 财报代码、报告期或披露日异常")
                if published > day:
                    continue
                if published in candidates:
                    raise DataUnavailable(f"{code} 同一报告期和披露日存在多行财报")
                candidates[published] = row
            if candidates:
                published = max(candidates)
                row = candidates[published]
                report = {"period_end": period_end.isoformat(), "publication_date": published.isoformat()}
                for key, field in (("net_profit_yuan", "netProfit"), ("roe_avg_ratio", "roeAvg"),
                                   ("gross_margin_ratio", "gpMargin")):
                    report[key] = None if row[field] == "" else _number(row, field)
                break
    return {"code": code, "asof": asof, "source": "BaoStock 季频盈利能力",
            "fetched_at": datetime.now(shanghai).isoformat(timespec="seconds"),
            "revision_note": "取最近八个完整季度中已披露的最新报告期。供应商返回当前保存的版本，仅提供披露日期，无法还原当时的原始版本及盘中可见时间。",
            "report": report}


def fetch_industry_at(bs, code: str, day: str) -> tuple[str, str, str] | None:
    """在已登录会话内按指定日期查询证券行业归属，严防未来分类回填。"""
    if not re.fullmatch(r"(sh|sz)\.[0-9]{6}", code):
        raise ValueError("行业查询需要沪深证券代码")
    target = _date(day).isoformat()
    if not hasattr(bs, "query_stock_industry"):
        raise DataUnavailable("当前上游未提供 query_stock_industry 接口")
    rows = list(_rows(bs.query_stock_industry(code=code, date=target), f"{code} 行业分类"))
    if not rows:
        return None
    if len(rows) > 1:
        raise DataUnavailable(f"{code} {target} 返回多条行业分类")
    row = rows[0]
    if row["code"] != code:
        raise DataUnavailable(f"{code} 行业分类代码不匹配：{row['code']}")
    eff = _date(row["updateDate"]).isoformat()
    if eff > target:
        raise DataUnavailable(f"{code} 行业分类生效日 {eff} 晚于查询日 {target}")
    ind = str(row["industry"] or "").strip()
    cls_name = str(row.get("industryClassification") or "").strip() or "证监会行业分类"
    return (eff, ind, cls_name)


def _ratio_pct(row, field: str) -> float | None:
    raw = row.get(field)
    if raw is None or raw == "":
        return None
    return round(_number(row, field) * 100.0, 6)


def fetch_quarter_financials(bs, code: str, year: int, quarter: int) -> list[dict]:
    """在已登录会话内拉取单季盈利与成长数据，保留真实 pubDate 并把比例转为百分点。"""
    if not re.fullmatch(r"(sh|sz)\.[0-9]{6}", code):
        raise ValueError("财报查询需要沪深证券代码")
    if quarter not in (1, 2, 3, 4):
        raise ValueError(f"季度须在 1–4 之间：{quarter}")
    if not hasattr(bs, "query_profit_data") or not hasattr(bs, "query_growth_data"):
        raise DataUnavailable("当前上游未提供季频盈利或成长接口")
    quarter_ends = ((3, 31), (6, 30), (9, 30), (12, 31))
    period_end = date(year, *quarter_ends[quarter - 1])
    merged: dict[str, dict] = {}

    def _slot(pub_iso: str) -> dict:
        item = merged.get(pub_iso)
        if item is None:
            item = {
                "code": code,
                "stat_date": period_end.isoformat(),
                "pub_date": pub_iso,
                "roe_ytd_pct": None,
                "gp_margin_pct": None,
                "np_margin_pct": None,
                "net_profit_yuan": None,
                "mb_revenue_yuan": None,
                "net_profit_yoy_pct": None,
                "parent_profit_yoy_pct": None,
                "eps_yoy_pct": None,
                "equity_yoy_pct": None,
                "ocf_per_share": None,
                "cfo_to_or_pct": None,
                "debt_ratio_pct": None,
            }
            merged[pub_iso] = item
        return item

    for row in _rows(bs.query_profit_data(code=code, year=year, quarter=quarter), f"{code} {year}Q{quarter} 季频盈利"):
        published = _date(row["pubDate"])
        if row["code"] != code or _date(row["statDate"]) != period_end or published < period_end:
            raise DataUnavailable(f"{code} {year}Q{quarter} 盈利报表代码、报告期或披露日异常")
        slot = _slot(published.isoformat())
        slot["roe_ytd_pct"] = _ratio_pct(row, "roeAvg")
        slot["gp_margin_pct"] = _ratio_pct(row, "gpMargin")
        slot["np_margin_pct"] = _ratio_pct(row, "npMargin")
        slot["net_profit_yuan"] = None if row["netProfit"] == "" else _number(row, "netProfit")
        slot["mb_revenue_yuan"] = None if row["MBRevenue"] == "" else _number(row, "MBRevenue")

    for row in _rows(bs.query_growth_data(code=code, year=year, quarter=quarter), f"{code} {year}Q{quarter} 季频成长"):
        published = _date(row["pubDate"])
        if row["code"] != code or _date(row["statDate"]) != period_end or published < period_end:
            raise DataUnavailable(f"{code} {year}Q{quarter} 成长报表代码、报告期或披露日异常")
        slot = _slot(published.isoformat())
        slot["net_profit_yoy_pct"] = _ratio_pct(row, "YOYNI")
        slot["parent_profit_yoy_pct"] = _ratio_pct(row, "YOYPNI")
        slot["eps_yoy_pct"] = _ratio_pct(row, "YOYEPSBasic")
        slot["equity_yoy_pct"] = _ratio_pct(row, "YOYEquity")

    if hasattr(bs, "query_cash_flow_data"):
        for row in _rows(bs.query_cash_flow_data(code=code, year=year, quarter=quarter), f"{code} {year}Q{quarter} 季频现金流"):
            published = _date(row["pubDate"])
            if row["code"] != code or _date(row["statDate"]) != period_end or published < period_end:
                raise DataUnavailable(f"{code} {year}Q{quarter} 现金流报表代码、报告期或披露日异常")
            slot = _slot(published.isoformat())
            slot["cfo_to_or_pct"] = _ratio_pct(row, "CFOToOR")

    if hasattr(bs, "query_balance_data"):
        for row in _rows(bs.query_balance_data(code=code, year=year, quarter=quarter), f"{code} {year}Q{quarter} 季频偿债能力"):
            published = _date(row["pubDate"])
            if row["code"] != code or _date(row["statDate"]) != period_end or published < period_end:
                raise DataUnavailable(f"{code} {year}Q{quarter} 资产负债报表代码、报告期或披露日异常")
            slot = _slot(published.isoformat())
            slot["debt_ratio_pct"] = _ratio_pct(row, "liabilityToAsset")

    return [merged[k] for k in sorted(merged)]


def _members(bs, day, market_dates):
    members = {}
    dates = set()
    for row in _rows(bs.query_hs300_stocks(date=day), "沪深300成分"):
        code = row["code"]
        if code in members or not row["code_name"]:
            raise DataUnavailable(f"成分重复或缺简称：{code}")
        members[code] = row["code_name"]
        dates.add(_date(row["updateDate"]).isoformat())
    if len(dates) != 1 or len(members) != 300:
        raise DataUnavailable(f"成分快照不完整：{len(members)} 只，快照日期 {sorted(dates)}")
    snapshot_date = dates.pop()
    # 长假可能跨过一个自然周，只有开市的周一才应当收到新快照。
    if snapshot_date > day or any(snapshot_date < d and _date(d).weekday() == 0 for d in market_dates):
        raise DataUnavailable(f"{day} 成分快照不在有效周内：{snapshot_date}")
    return members, snapshot_date


def _zz500_members(bs, day, market_dates):
    members = {}
    dates = set()
    for row in _rows(bs.query_zz500_stocks(date=day), "中证500成分"):
        code = row["code"]
        if code in members or not row["code_name"]:
            raise DataUnavailable(f"中证500成分重复或缺简称：{code}")
        members[code] = row["code_name"]
        dates.add(_date(row["updateDate"]).isoformat())
    if len(dates) != 1 or not (495 <= len(members) <= 505):
        raise DataUnavailable(f"中证500成分快照不完整：{len(members)} 只，快照日期 {sorted(dates)}")
    snapshot_date = dates.pop()
    # 长假可能跨过一个自然周，只有开市的周一才应当收到新快照。
    if snapshot_date > day or any(snapshot_date < d and _date(d).weekday() == 0 for d in market_dates):
        raise DataUnavailable(f"{day} 中证500成分快照不在有效周内：{snapshot_date}")
    return members, snapshot_date


def _number(row, field):
    try:
        value = float(row[field])
    except ValueError as error:
        raise DataUnavailable(f"{row['code']} {field} 非有效数值") from error
    if not isfinite(value):
        raise DataUnavailable(f"{row['code']} {field} 非有限数值")
    return value


def _bar(row, factor):
    values = {field: _number(row, field) for field in ("open", "high", "low", "close", "preclose")}
    # BaoStock 的停牌历史行可能用空串表示无成交；正常交易的缺量仍是数据错误。
    if row["tradestatus"] == "0" and row["volume"] == "":
        values["volume"] = 0.0
    else:
        values["volume"] = _number(row, "volume")
    if (row["adjustflag"] != "3" or row["tradestatus"] not in ("0", "1")
            or row["isST"] not in ("0", "1") or values["volume"] < 0
            or not 0 < values["low"] <= min(values["open"], values["close"])
            or not max(values["open"], values["close"]) <= values["high"]
            or values["preclose"] < 0):
        raise DataUnavailable(f"{row['code']} {row['date']} 行情或交易状态无效")
    values["previous_close"] = values.pop("preclose")
    return dict(values, date=row["date"], tradable=row["tradestatus"] == "1", is_st=row["isST"] == "1",
                back_adjust_factor=factor, adjusted_close=values["close"] * factor)


def _factor(row):
    factor = _number(row, "backAdjustFactor")
    if factor <= 0:
        raise DataUnavailable(f"{row['code']} 后复权因子无效")
    return factor


def _events(bs, code, end):
    # 上市后首次除权以前因子为 1。抓取窗口前的事件才能保持跨归档的后复权基准。
    events = list(_rows(bs.query_adjust_factor(code, start_date="1990-01-01", end_date=end),
                        f"{code} 后复权因子"))
    event_dates = [e["dividOperateDate"] for e in events]
    if (event_dates != sorted(set(event_dates))
            or any(e["code"] != code or e["dividOperateDate"] > end for e in events)):
        raise DataUnavailable(f"{code} 复权事件异常")
    return events


def _initial_history(bs, code, dates):
    prices = list(_rows(bs.query_history_k_data_plus(
        code, PRICE_FIELDS, start_date=dates[0], end_date=dates[-1], frequency="d", adjustflag="3"
    ), f"{code} 日线"))
    if not prices or prices[-1]["date"] != dates[-1]:
        raise DataUnavailable(f"{code} 缺少 {dates[-1]} 收盘行情")
    expected = dates
    if prices[0]["date"] != dates[0]:
        basic = list(_rows(bs.query_stock_basic(code=code), f"{code} 上市日"))
        if len(basic) != 1 or basic[0]["code"] != code:
            raise DataUnavailable(f"{code} 无法核实上市日")
        expected = [day for day in dates if day >= basic[0]["ipoDate"]]
    if [row["date"] for row in prices] != expected or any(row["code"] != code for row in prices):
        raise DataUnavailable(f"{code} 日线未覆盖全部已上市交易日")

    events = _events(bs, code, dates[-1])
    event_dates = [e["dividOperateDate"] for e in events]
    bars = []
    event_index, factor = 0, 1.0
    for row in prices:
        while event_index < len(events) and event_dates[event_index] <= row["date"]:
            factor = _factor(events[event_index])
            event_index += 1
        bars.append(_bar(row, factor))
    return bars


def _market_update(bs, day, members, tracked, *, allow_missing: bool = False):
    wanted = set(members) | tracked
    daily = {}
    for row in _rows(bs.query_daily_history_k_AStock(date=day), f"{day} 全市场日线"):
        code = row["code"]
        if code in wanted:
            if row["date"] != day or code in daily:
                raise DataUnavailable(f"{code} 当日行情日期异常或重复")
            daily[code] = row
    if not allow_missing and (set(members) - daily.keys()):
        raise DataUnavailable(f"{day} 沪深300行情不齐，缺 {sorted(set(members) - daily.keys())}")
    factors = {}
    for row in _rows(bs.query_daily_adjust_factor(date=day), f"{day} 当日复权事件"):
        code = row["code"]
        if code in wanted:
            if row["dividOperateDate"] != day or code in factors:
                raise DataUnavailable(f"{code} 当日复权事件日期异常或重复")
            factors[code] = _factor(row)
    return daily, factors


def collect_extra_quotes(day: str, members: dict[str, str]) -> list[dict]:
    """按调用方给出的当日扩展名单逐只冷采；任一证券缺数时不返回半张名单。"""
    if not members or any(not re.fullmatch(r"(sh|sz)\.[0-9]{6}", code) or not name.strip()
                          for code, name in members.items()):
        raise ValueError("扩展名单需要有效的沪深证券代码及简称")
    start = (_date(day) - timedelta(days=220)).isoformat()
    with _session() as bs:
        dates = _calendar(bs, start, day)[-HISTORY_DAYS:]
        if day not in dates:
            raise NotTradingDay(f"{day} 休市")
        stocks = []
        for code, name in sorted(members.items()):
            history = _initial_history(bs, code, dates)
            stocks.append(dict(history[-1], code=code, name=name, history=history,
                               closes=[bar["adjusted_close"] for bar in history]))
        return stocks


def collect_day(day: str, *, previous: dict | None = None, members: dict[str, str] | None = None,
                track_codes: Iterable[str] = ()) -> dict:
    """采集 300 只成员。members 可传调用方核验的当日名单，缺省取供应商周快照。

    紧邻交易日的 previous 可复用；更早的缓存触发冷采。track_codes 只为池外持仓及对照基准取价。
    """
    chosen = _date(day)
    start = (chosen - timedelta(days=220)).isoformat()
    with _session() as bs:
        dates = _calendar(bs, start, day)[-HISTORY_DAYS:]
        if day not in dates:
            raise NotTradingDay(f"{day} 休市")
        if len(dates) < 2:
            raise DataUnavailable("缺乏上一交易日日历")
        if members is None:
            members, snapshot_date = _members(bs, day, dates)
            precision, universe_source = "weekly_snapshot", "BaoStock"
        else:
            if len(members) != 300 or any(not re.fullmatch(r"(sh|sz)\.[0-9]{6}", code)
                                          or not name.strip() for code, name in members.items()):
                raise ValueError("指定成分名单需要 300 个沪深证券代码及简称")
            snapshot_date, precision, universe_source = day, "supplied_effective_members", "caller_supplied"
        previous_stocks = {}
        if previous is not None:
            if previous["source"] != "BaoStock" or previous["universe"] != UNIVERSE:
                raise ValueError("不能复用其他数据源或名单的行情")
            if previous["date"] > dates[-2]:
                raise ValueError("不能使用晚于上一交易日的缓存")
            if previous["date"] == dates[-2]:
                previous_stocks = {s["code"]: s for s in previous["stocks"]}
            else:
                # 漏跑后的窗口和复权因子均须重建，旧档不能充当上一交易日。
                previous = None
        tracked = set(track_codes) | (previous_stocks.keys() - members.keys())
        tracked.difference_update(members)
        if any(not re.fullmatch(r"(sh|sz)\.[0-9]{6}", code) for code in tracked):
            raise ValueError("持仓跟踪代码须为沪深证券代码")
        track_etf = TRACKING_ETF in tracked
        tracked.discard(TRACKING_ETF)
        if previous is not None or tracked:
            daily, factors = _market_update(bs, day, members, tracked)
        stocks = []
        for code, name in sorted(members.items()):
            if code in previous_stocks:
                prior = previous_stocks[code]["history"]
                if prior[-1]["date"] != dates[-2]:
                    raise DataUnavailable(f"{code} 上一交易日归档不完整")
                factor = factors[code] if code in factors else prior[-1]["back_adjust_factor"]
                history = [bar for bar in prior if bar["date"] >= dates[0]]
                history.append(_bar(daily[code], factor))
            else:
                history = _initial_history(bs, code, dates)
            stocks.append(dict(history[-1], code=code, name=name, history=history,
                               closes=[bar["adjusted_close"] for bar in history]))
        tracking_quotes, tracking_missing = [], []
        last_quotes = dict(previous_stocks)
        if previous is not None and "tracking_quotes" in previous:
            last_quotes.update((quote["code"], quote) for quote in previous["tracking_quotes"])
        for code in sorted(tracked):
            if code not in daily:
                tracking_missing.append(code)
                continue
            if code in factors:
                factor = factors[code]
            elif code in last_quotes:
                factor = last_quotes[code]["back_adjust_factor"]
            else:
                events = _events(bs, code, day)
                factor = _factor(events[-1]) if events else 1.0
            # 无先前归档的外部持仓只使用证券代码作为显示名，不引入今天的简称到历史。
            name = last_quotes[code]["name"] if code in last_quotes else code
            tracking_quotes.append(dict(_bar(daily[code], factor), code=code, name=name))
        if track_etf:
            # 全 A 日行情不保证包含基金。取价失败只影响对照，不阻塞个股日报。
            try:
                etf, = _initial_history(bs, TRACKING_ETF, [day])
            except (DataUnavailable, OSError) as exc:
                tracking_missing.append(TRACKING_ETF)
                logging.getLogger("guanshi").warning("%s 510300 开盘基准待核验，%s", day, exc)
            else:
                tracking_quotes.append(dict(etf, code=TRACKING_ETF, name="沪深300ETF"))
    return {"date": day, "previous_trading_date": dates[-2], "market_dates": dates,
            "universe": UNIVERSE, "source": "BaoStock", "snapshot_date": snapshot_date,
            "universe_precision": precision, "universe_source": universe_source, "stocks": stocks,
            "tracking_quotes": tracking_quotes, "tracking_missing": tracking_missing}
