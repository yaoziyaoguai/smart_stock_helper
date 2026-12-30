"""观市 2.0 全 A 股准实时行情、复权 K 线、板块冷热与拼音搜索网关（东方财富主源 + 腾讯财经双源容灾）。"""
from __future__ import annotations

import base64
from collections import deque
from concurrent.futures import CancelledError
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import date, datetime, time as day_time, timedelta
from decimal import Decimal, ROUND_HALF_UP
import functools
import gzip
from http.client import BadStatusLine, HTTPConnection, HTTPException, HTTPSConnection, RemoteDisconnected
import io
import itertools
import json
import logging
import math
import os
from pathlib import Path
from queue import SimpleQueue
import re
import socket
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit
import urllib.request as _urllib_request
from urllib.request import getproxies, proxy_bypass
import zlib
from zoneinfo import ZoneInfo

import quant_v2

SHANGHAI = ZoneInfo("Asia/Shanghai")

CANONICAL_RE = re.compile(r"^(sh|sz|bj)\.([0-9]{6})$")
PREFIXED_RE = re.compile(r"^(sh|sz|bj)([0-9]{6})$", re.IGNORECASE)
BARE_RE = re.compile(r"^[0-9]{6}$")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}

_POOL_HEADERS = {
    **HEADERS,
    "Accept-Encoding": "gzip",
    "Connection": "keep-alive",
}

CORE_INDICES = (
    ("sh.000001", "1.000001", "sh000001", "上证指数"),
    ("sz.399001", "0.399001", "sz399001", "深证成指"),
    ("sz.399006", "0.399006", "sz399006", "创业板指"),
    ("sh.000688", "1.000688", "sh000688", "科创50"),
)

_POOL_REV_SEQ = itertools.count(1)


class PoolSnapshot(list):
    """覆盖范围随同一份行情传递，避免并发切池读到另一个请求的状态。"""

    def __init__(self, rows, *, expected=None, sample=False, snapshot_rev=None):
        super().__init__(rows)
        self.expected = expected
        self.sample = sample
        self._snapshot_rev = next(_POOL_REV_SEQ) if snapshot_rev is None else snapshot_rev


POOL_DEFS = {
    "hs300": {"label": "沪深 300", "fs": "b:BK0500+f:!50", "pages": 3},
    "zz500": {"label": "中证 500", "fs": "b:BK0701+f:!50", "pages": 5},
    "csi800": {"label": "中证 800", "fs": "", "pages": 0},
    "cyb": {"label": "创业板", "fs": "m:0+t:80+f:!50", "pages": 2},
    "kccy": {"label": "科创创业活跃", "fs": "m:0+t:80+f:!50,m:1+t:23+f:!50", "pages": 2},
    "active": {"label": "全 A 领涨活跃", "fs": "m:0+t:6+f:!50,m:0+t:80+f:!50,m:1+t:2+f:!50,m:1+t:23+f:!50", "pages": 2},
    "watchlist": {"label": "我的自选", "fs": "", "pages": 0},
}

SECTOR_BOARD_RE = re.compile(r"^BK[0-9]{4}$")

EM_COOLDOWN_SECONDS = 180.0

CSINDEX_URLS = {
    "000300": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/000300cons.xls",
    "000905": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/000905cons.xls",
    "000688": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/000688cons.xls",
    "931643": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/931643cons.xls",
}

# 东财行业接口不可达时，通过腾讯单次批量拉取 12 个核心一级行业 ETF 与对应龙头股实时涨跌计算板块冷热
_QQ_SECTOR_PROXIES = (
    ("BK1036", "半导体", "sh512480", "sh.688981", "sh688981", "中芯国际"),
    ("BK0475", "银行", "sh512800", "sh.600036", "sh600036", "招商银行"),
    ("BK0473", "证券", "sh512880", "sh.600030", "sh600030", "中信证券"),
    ("BK0477", "酿酒食品", "sh512690", "sh.600519", "sh600519", "贵州茅台"),
    ("BK0465", "医药生物", "sh512010", "sh.600276", "sh600276", "恒瑞医药"),
    ("BK1031", "光伏设备", "sh515790", "sh.601012", "sh601012", "隆基绿能"),
    ("BK0910", "新能源车", "sh515030", "sz.002594", "sz002594", "比亚迪"),
    ("BK0480", "国防军工", "sh512660", "sh.600893", "sh600893", "航发动力"),
    ("BK0478", "有色金属", "sh512400", "sh.601899", "sh601899", "紫金矿业"),
    ("BK0437", "煤炭能源", "sh515220", "sh.601088", "sh601088", "中国神华"),
    ("BK0451", "房地产", "sh512200", "sh.600048", "sh600048", "保利发展"),
    ("BK0448", "通信算力", "sh515880", "sz.300308", "sz300308", "中际旭创"),
)

_QQ_SECTOR_NAME_MAP: dict[str, str] = {bcode: sname for bcode, sname, *_ in _QQ_SECTOR_PROXIES}


def normalize_pool_key(pool: str) -> tuple[str, str | None]:
    """校验并标准化选股池标识：支持常规股票池与 sector:BKxxxx / BKxxxx 行业板块穿透。"""
    raw = str(pool or "").strip()
    if raw in POOL_DEFS:
        return raw, None
    upper = raw.upper()
    bcode = upper[7:].strip() if upper.startswith("SECTOR:") else upper
    if SECTOR_BOARD_RE.fullmatch(bcode):
        return f"sector:{bcode}", bcode
    raise ValueError(f"不支持的股票池：{pool}")


def pool_display_label(pool: str, sector_name: str | None = None) -> str:
    norm_pool, bcode = normalize_pool_key(pool)
    if bcode is None:
        return POOL_DEFS[norm_pool]["label"]
    resolved_name = (sector_name or "").strip() or _QQ_SECTOR_NAME_MAP.get(bcode) or bcode
    return f"行业穿透 · {resolved_name}"

# 科创创业官方成分文件异常时的 80 只高流动性双创龙头兜底名单
_KCCY_FALLBACK_CODES = (
    "sh.688981", "sh.688256", "sh.688041", "sh.688111", "sh.688012", "sh.688008", "sh.688036", "sh.688271",
    "sh.688169", "sh.688223", "sh.688599", "sh.688303", "sh.688187", "sh.688396", "sh.688009", "sh.688126",
    "sh.688082", "sh.688072", "sh.688521", "sh.688469", "sh.688099", "sh.688180", "sh.688235", "sh.688506",
    "sh.688363", "sh.688561", "sh.688002", "sh.688065", "sh.688188", "sh.688249", "sh.688389", "sh.688472",
    "sh.688516", "sh.688536", "sh.688578", "sh.688608", "sh.688728", "sh.688772", "sh.688777", "sh.688819",
    "sz.300750", "sz.300059", "sz.300760", "sz.300308", "sz.300274", "sz.300124", "sz.300502", "sz.300394",
    "sz.300015", "sz.300014", "sz.300122", "sz.300498", "sz.300433", "sz.300408", "sz.300782", "sz.300661",
    "sz.300628", "sz.300418", "sz.300450", "sz.300454", "sz.300474", "sz.300033", "sz.300347", "sz.300207",
    "sz.300223", "sz.300316", "sz.300364", "sz.300442", "sz.300496", "sz.300601", "sz.300676", "sz.300677",
    "sz.300751", "sz.300759", "sz.300832", "sz.300866", "sz.300896", "sz.300919", "sz.300957", "sz.300979",
)


class MarketDataError(RuntimeError):
    """上游实时或历史行情服务暂不可用。"""


_VALID_MARKETS = frozenset({"sh", "sz", "bj"})
_ETF_PREFIXES_5 = frozenset({"sh.51", "sh.56", "sh.58", "sz.15", "sz.16"})
_ETF_20PCT_PREFIXES_6 = frozenset({"sh.588", "sh.589"})
_STAR_PREFIXES_6 = frozenset({"sh.688", "sh.689"})
_CHINEXT_PREFIXES_6 = frozenset({"sz.300", "sz.301"})
_ETF_20PCT_CODES = frozenset({
    "sz.159915", "sz.159949", "sz.159952", "sz.159977",
    "sz.159781", "sz.159782", "sz.159783", "sz.159967",
})
_MAIN_BOARD_ST_10PCT_START = "2026-07-06"
_CHINEXT_20PCT_START = "2020-08-24"
_TICK_STOCK = Decimal("0.01")
_TICK_ETF = Decimal("0.001")
_LIMIT_FACTORS: dict[float, tuple[Decimal, Decimal]] = {
    0.05: (Decimal("0.95"), Decimal("1.05")),
    0.10: (Decimal("0.90"), Decimal("1.10")),
    0.20: (Decimal("0.80"), Decimal("1.20")),
    0.30: (Decimal("0.70"), Decimal("1.30")),
}


def is_etf_code(code: str) -> bool:
    """判断标准代码是否属于 A 股场内 ETF（沪市 51/56/58、深市 15/16 开头），O(1) 哈希前缀匹配。"""
    return len(code) >= 5 and code[:5] in _ETF_PREFIXES_5


def is_20pct_etf_code(code: str) -> bool:
    """判断场内 ETF 是否执行 ±20% 涨跌幅（科创板 588/589 系列及创业板/双创核心 ETF）。"""
    return (len(code) >= 6 and code[:6] in _ETF_20PCT_PREFIXES_6) or code in _ETF_20PCT_CODES


def price_limit_ratio(code: str, *, is_st: bool = False, day: str | None = None) -> float:
    """统一返回各板块与 ETF 的有效涨跌幅比例（严格对齐 2026-07-06 主板 ST 10% 与双创 20% 规则）。"""
    if len(code) >= 5 and code[:5] in _ETF_PREFIXES_5:
        return 0.20 if ((len(code) >= 6 and code[:6] in _ETF_20PCT_PREFIXES_6) or code in _ETF_20PCT_CODES) else 0.10
    if code[:3] == "bj.":
        return 0.30
    p6 = code[:6]
    if p6 in _STAR_PREFIXES_6:
        return 0.20
    if p6 in _CHINEXT_PREFIXES_6:
        if day is None or day >= _CHINEXT_20PCT_START:
            return 0.20
        return 0.05 if is_st else 0.10
    if is_st and (day is None or day < _MAIN_BOARD_ST_10PCT_START):
        return 0.05
    return 0.10


@functools.lru_cache(maxsize=16384)
def _calc_limits_cached(prev_close: float, ratio_f: float, etf: bool) -> tuple[float, float]:
    """预置 Decimal 乘子 + 有界 LRU 缓存，消除热循环中重复的 Decimal(str(...)) 构造与四舍五入量化开销。"""
    factors = _LIMIT_FACTORS.get(ratio_f)
    if factors is not None:
        dn_mul, up_mul = factors
    else:
        r_dec = Decimal(str(ratio_f))
        dn_mul = Decimal("1") - r_dec
        up_mul = Decimal("1") + r_dec
    tick = _TICK_ETF if etf else _TICK_STOCK
    prev = Decimal(str(prev_close))
    lim_dn = float((prev * dn_mul).quantize(tick, rounding=ROUND_HALF_UP))
    lim_up = float((prev * up_mul).quantize(tick, rounding=ROUND_HALF_UP))
    return lim_dn, lim_up


def calc_price_limits(
    code: str,
    prev_close: float | None,
    *,
    is_st: bool = False,
    day: str | None = None,
) -> tuple[float | None, float | None]:
    """按交易所四舍五入（ROUND_HALF_UP）与最小报价单位（ETF 0.001 / 股票 0.01）计算涨跌停价。"""
    if prev_close is None or isinstance(prev_close, bool) or not 0 < prev_close <= 1e7:
        return None, None
    return _calc_limits_cached(
        prev_close,
        price_limit_ratio(code, is_st=is_st, day=day),
        len(code) >= 5 and code[:5] in _ETF_PREFIXES_5,
    )


def _em_code_from_mkt(mkt, c6: str) -> str:
    if mkt == 1:
        return f"sh.{c6}"
    if c6 and c6[0] in ("4", "8", "9"):
        return f"bj.{c6}"
    return f"sz.{c6}"


def normalize_symbol(raw: str) -> str:
    """将各种股票或 ETF 代码输入标准化为 sh.600519 / sz.002594 / sh.510300 格式（9字符规范码零正则零分配直返）。"""
    if type(raw) is not str and not isinstance(raw, str):
        raise ValueError("股票代码须为字符串")
    n = len(raw)
    if n == 9 and raw[2] == ".":
        mkt = raw[:2]
        d6 = raw[3:]
        if mkt in _VALID_MARKETS and d6.isascii() and d6.isdigit():
            return raw
    if n == 6 and raw.isascii() and raw.isdigit():
        c0 = raw[0]
        if c0 in ("6", "5"):
            return "sh." + raw
        if c0 in ("0", "3", "1"):
            return "sz." + raw
        if c0 in ("4", "8", "9"):
            return "bj." + raw
        raise ValueError(f"无效的 A 股代码：{raw}")

    text = raw.strip().lower()
    tn = len(text)
    if tn == 9 and text[2] == ".":
        mkt = text[:2]
        d6 = text[3:]
        if mkt in _VALID_MARKETS and d6.isascii() and d6.isdigit():
            return text
    elif tn == 8:
        mkt = text[:2]
        d6 = text[2:]
        if mkt in _VALID_MARKETS and d6.isascii() and d6.isdigit():
            return f"{mkt}.{d6}"
    elif tn == 6 and text.isascii() and text.isdigit():
        c0 = text[0]
        if c0 in ("6", "5"):
            return "sh." + text
        if c0 in ("0", "3", "1"):
            return "sz." + text
        if c0 in ("4", "8", "9"):
            return "bj." + text
    raise ValueError(f"无效的 A 股代码：{raw}")


def board_name(code: str) -> str:
    """基于固定偏移切片 O(1) 判定证券板块（非规范码自动走 normalize_symbol 校验标准化）。"""
    if not (
        type(code) is str
        and len(code) == 9
        and code[2] == "."
        and code[:2] in _VALID_MARKETS
        and code[3:].isascii()
        and code[3:].isdigit()
    ):
        code = normalize_symbol(code)
    if code[:5] in _ETF_PREFIXES_5:
        return "ETF"
    p6 = code[:6]
    if p6 in _STAR_PREFIXES_6:
        return "科创板"
    if p6 in _CHINEXT_PREFIXES_6:
        return "创业板"
    m2 = code[:2]
    if m2 == "bj":
        return "北交所"
    if m2 == "sh":
        return "沪主板"
    return "深主板"


def _to_em_secid(code: str, *, is_index: bool = False) -> str:
    if len(code) == 9 and code[2] == ".":
        return ("1." if code[:2] == "sh" else "0.") + code[3:]
    market, digits = code.split(".")
    return f"{'1' if market == 'sh' else '0'}.{digits}"


def _to_qq_symbol(code: str) -> str:
    if len(code) == 9 and code[2] == ".":
        return code[:2] + code[3:]
    market, digits = code.split(".")
    return f"{market}{digits}"


def _to_em_secucode(code: str) -> str:
    market, digits = code.split(".")
    suffix = "SH" if market == "sh" else ("SZ" if market == "sz" else "BJ")
    return f"{digits}.{suffix}"


def _from_em_secucode(secucode: str) -> str | None:
    parts = str(secucode).strip().upper().split(".")
    if len(parts) != 2 or not BARE_RE.fullmatch(parts[0]):
        return None
    mkt = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(parts[1])
    return f"{mkt}.{parts[0]}" if mkt is not None else None


def _num(val) -> float | None:
    if val is None or isinstance(val, bool) or val == "" or val == "-":
        return None
    if isinstance(val, (int, float)):
        try:
            f = float(val)
        except OverflowError:
            return None
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(val, str):
        s = val.strip()
        if not s or s == "-":
            return None
        try:
            f = float(s)
        except ValueError:
            return None
        return None if (math.isnan(f) or math.isinf(f)) else f
    return None


def _num_or(val, default: float) -> float:
    parsed = _num(val)
    return default if parsed is None else parsed


def _dict_node(obj: dict, key: str) -> dict:
    val = obj.get(key)
    return val if isinstance(val, dict) else {}


def _list_node(obj: dict, key: str) -> list:
    val = obj.get(key)
    return val if isinstance(val, list) else []


_FUT_PENDING = 0
_FUT_RUNNING = 1
_FUT_FINISHED = 2
_FUT_CANCELLED = 3
_BG_LOGGER = logging.getLogger("guanshi.market_feed")


class _DaemonFuture:
    """线程安全状态机轻量 __slots__ Future：严格遵循 concurrent.futures 取消与异常契约。"""

    __slots__ = ("_lock", "_event", "_state", "_result", "_exc")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._state = _FUT_PENDING
        self._result: object = None
        self._exc: BaseException | None = None

    def _try_start(self) -> bool:
        with self._lock:
            if self._state != _FUT_PENDING:
                return False
            self._state = _FUT_RUNNING
            return True

    def _set_result(self, value: object) -> None:
        with self._lock:
            self._result = value
            self._state = _FUT_FINISHED
            self._event.set()

    def _set_exception(self, exc: BaseException) -> None:
        with self._lock:
            self._exc = exc
            self._state = _FUT_FINISHED
            self._event.set()

    def cancel(self) -> bool:
        with self._lock:
            if self._state != _FUT_PENDING:
                return False
            self._state = _FUT_CANCELLED
            self._event.set()
            return True

    def cancelled(self) -> bool:
        return self._state == _FUT_CANCELLED

    def done(self) -> bool:
        return self._event.is_set()

    def result(self, timeout: float | None = None):
        if not self._event.wait(timeout):
            raise TimeoutError("后台任务等待超时")
        if self._state == _FUT_CANCELLED:
            raise CancelledError("任务已取消")
        if self._exc is not None:
            raise self._exc
        return self._result


_FLIGHT_LOCAL = threading.local()
_EXEC_LOCAL = threading.local()


class _InlineFuture:
    """在当前线程惰性执行的轻量 Future，用于避免同线程池嵌套提交触发线程饥饿死锁。"""

    __slots__ = ("_fn", "_args", "_kwargs", "_state", "_result", "_exc")

    def __init__(self, fn, args: tuple, kwargs: dict) -> None:
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self._state = _FUT_PENDING
        self._result: object = None
        self._exc: BaseException | None = None

    def cancel(self) -> bool:
        if self._state != _FUT_PENDING:
            return False
        self._state = _FUT_CANCELLED
        return True

    def cancelled(self) -> bool:
        return self._state == _FUT_CANCELLED

    def done(self) -> bool:
        return self._state in (_FUT_FINISHED, _FUT_CANCELLED)

    def result(self, timeout: float | None = None):
        if self._state == _FUT_CANCELLED:
            raise CancelledError("任务已取消")
        if self._state == _FUT_PENDING:
            self._state = _FUT_RUNNING
            try:
                self._result = self._fn(*self._args, **self._kwargs)
            except BaseException as exc:
                self._exc = exc
                self._state = _FUT_FINISHED
                raise
            self._state = _FUT_FINISHED
        if self._exc is not None:
            raise self._exc
        return self._result


class _DaemonThreadPoolExecutor:
    """基于 SimpleQueue 的守护线程有界工作池：异常自愈保活 + 持锁关闭协调，兼容 Python 3.12–3.14+。"""

    def __init__(self, max_workers: int = 8, thread_name_prefix: str = "guanshi-swr"):
        self._max_workers = max(1, int(max_workers))
        self._thread_name_prefix = thread_name_prefix
        self._queue: SimpleQueue = SimpleQueue()
        self._threads: set[threading.Thread] = set()
        self._num_threads = 0
        self._active_tasks = 0
        self._worker_seq = 0
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(self._max_workers * 16)
        self._closed = False

    def in_worker(self) -> bool:
        active = getattr(_EXEC_LOCAL, "active", None)
        return active is not None and id(self) in active

    def _spawn_worker_locked(self) -> None:
        self._num_threads += 1
        self._worker_seq += 1
        t = threading.Thread(
            name=f"{self._thread_name_prefix}_{self._worker_seq}",
            target=self._daemon_worker,
            daemon=True,
        )
        self._threads.add(t)
        t.start()

    def _daemon_worker(self) -> None:
        work_q = self._queue
        bg_sem = self._sem
        cur_thread = threading.current_thread()
        active = getattr(_EXEC_LOCAL, "active", None)
        if active is None:
            active = set()
            _EXEC_LOCAL.active = active
        exec_id = id(self)
        active.add(exec_id)
        try:
            while True:
                item = work_q.get()
                if item is None:
                    work_q.put(None)
                    return
                fut, is_bg, fn, args, kwargs = item
                try:
                    if is_bg:
                        try:
                            fn()
                        except Exception:
                            _BG_LOGGER.debug("后台异步任务执行异常", exc_info=True)
                        finally:
                            bg_sem.release()
                    elif fut is not None and fut._try_start():
                        try:
                            res = fn(*args, **kwargs)
                        except BaseException as exc:
                            fut._set_exception(exc)
                        else:
                            fut._set_result(res)
                finally:
                    del item, fut, fn, args, kwargs
                    with self._lock:
                        self._active_tasks -= 1
        finally:
            active.discard(exec_id)
            with self._lock:
                self._num_threads -= 1
                self._threads.discard(cur_thread)
                if not self._closed and self._active_tasks > 0 and self._num_threads < self._max_workers:
                    self._spawn_worker_locked()

    def submit(self, fn, /, *args, **kwargs) -> _DaemonFuture:
        fut = _DaemonFuture()
        with self._lock:
            if self._closed:
                raise RuntimeError("线程池已关闭")
            self._active_tasks += 1
            if self._num_threads < self._max_workers and self._num_threads < self._active_tasks:
                self._spawn_worker_locked()
            self._queue.put((fut, False, fn, args, kwargs))
        return fut

    def submit_bg(self, fn) -> bool:
        if not self._sem.acquire(blocking=False):
            return False
        with self._lock:
            if self._closed:
                self._sem.release()
                return False
            self._active_tasks += 1
            if self._num_threads < self._max_workers and self._num_threads < self._active_tasks:
                self._spawn_worker_locked()
            self._queue.put((None, True, fn, (), {}))
        return True

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._queue.put(None)
            threads = list(self._threads)
        if wait:
            cur = threading.current_thread()
            for t in threads:
                if t is not cur:
                    t.join(timeout=2.0)


_SWR_EXECUTOR = _DaemonThreadPoolExecutor(max_workers=8, thread_name_prefix="guanshi-swr")
_IO_EXECUTOR = _DaemonThreadPoolExecutor(max_workers=24, thread_name_prefix="guanshi-io")
_POOL_COORD_EXECUTOR = _DaemonThreadPoolExecutor(max_workers=8, thread_name_prefix="guanshi-pool-coord")


def _submit_io(fn, /, *args, **kwargs):
    """向 _IO_EXECUTOR 提交子任务；若已在 _IO_EXECUTOR 工作线程中则当前线程顺序执行，杜绝嵌套死锁。"""
    if _IO_EXECUTOR.in_worker():
        return _InlineFuture(fn, args, kwargs)
    return _IO_EXECUTOR.submit(fn, *args, **kwargs)


class _SingleFlight:
    __slots__ = ("event", "value", "error", "started", "loader", "ttl_resolver", "start_epoch")

    def __init__(self, loader=None, ttl_resolver=None, *, start_epoch: int, started: bool = False) -> None:
        self.event = threading.Event()
        self.value: object = None
        self.error: BaseException | None = None
        self.started = started
        self.loader = loader
        self.ttl_resolver = ttl_resolver
        self.start_epoch = start_epoch


class _TTLCache:
    """支持 Stale-While-Revalidate (SWR) 零阻塞后台重验与冷未命中 Singleflight 并发合并的线程安全缓存。"""

    def __init__(self, *, time_fn=time.monotonic, bg_executor: _DaemonThreadPoolExecutor | None = None, max_entries: int = 2048):
        self._lock = threading.Lock()
        self._time = time_fn
        self._bg = bg_executor if bg_executor is not None else _SWR_EXECUTOR
        self._max_entries = max_entries
        self._data: dict[str, tuple[float, float, object]] = {}
        self._inflight: dict[str, _SingleFlight] = {}
        self._gen = 0
        self._pending_gen: dict[str, int] = {}
        self._epoch: int = 0
        self._clear_epoch: int = 0
        self._key_inv_epoch: dict[str, int] = {}
        self._prefix_inv_epoch: dict[str, int] = {}
        self._on_invalidate = None

    def get(self, key: str):
        now_t = self._time()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None
            fresh_exp, stale_exp, value = hit
            if now_t < fresh_exp:
                return value
            if now_t >= stale_exp:
                self._data.pop(key, None)
            return None

    def inspect(self, key: str) -> tuple[str, object]:
        now_t = self._time()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return "miss", None
            fresh_exp, stale_exp, value = hit
            if now_t < fresh_exp:
                return "fresh", value
            if now_t < stale_exp:
                return "stale", value
            self._data.pop(key, None)
            return "miss", None

    def _put_locked(self, key: str, value: object, ttl: float, now: float, stale_ttl: float | None = None) -> None:
        if self._max_entries <= 0:
            return
        window = max(ttl, stale_ttl) if stale_ttl is not None and stale_ttl > 0.0 else ttl
        entry = (now + ttl, now + window, value)
        if len(self._data) >= self._max_entries and key not in self._data:
            expired = [k for k, v in self._data.items() if now >= v[1]]
            for k in expired:
                self._data.pop(k)
            while len(self._data) >= self._max_entries:
                oldest = next(iter(self._data))
                self._data.pop(oldest)
                self._pending_gen.pop(oldest, None)
        self._data[key] = entry

    def snapshot_epoch(self) -> int:
        with self._lock:
            return self._epoch

    def _flight_epoch(self) -> int | None:
        # 行情与收益缓存各有独立的代次，不能跨缓存比较。
        if getattr(_FLIGHT_LOCAL, "cache", None) is self:
            return _FLIGHT_LOCAL.start_epoch
        return None

    def _is_invalidated_since(self, key: str, start_epoch: int) -> bool:
        # 调用方持锁，判断和登记写权或回写必须原子完成。
        if self._epoch == start_epoch:
            return False
        return (
            self._clear_epoch > start_epoch
            or self._key_inv_epoch.get(key, 0) > start_epoch
            or any(epoch > start_epoch and key.startswith(prefix)
                   for prefix, epoch in self._prefix_inv_epoch.items())
        )

    def _invalidate_key_locked(self, key: str) -> None:
        self._gen += 1
        self._epoch += 1
        self._key_inv_epoch.pop(key, None)
        self._key_inv_epoch[key] = self._epoch
        if len(self._key_inv_epoch) > 4096:
            # 丢弃历史后，无法再证明更早的任务有效，保守拒绝其回写。
            oldest = next(iter(self._key_inv_epoch))
            self._clear_epoch = max(self._clear_epoch, self._key_inv_epoch.pop(oldest))
        self._pending_gen.pop(key, None)
        self._inflight.pop(key, None)
        if key.startswith("q:"):
            symbol = key[2:]
            for batch in tuple(self._inflight):
                if batch.startswith("bq:") and symbol in batch[3:].split(","):
                    del self._inflight[batch]

    def set(self, key: str, value: object, ttl: float, stale_ttl: float | None = None, *, should_replace=None) -> None:
        now_t = self._time()
        with self._lock:
            if should_replace is not None:
                hit = self._data.get(key)
                if hit is not None and now_t < hit[0] and not should_replace(hit[2]):
                    return
            self._invalidate_key_locked(key)
            self._put_locked(key, value, ttl, now_t, stale_ttl)

    def capture_gen(self, key: str, *, start_epoch: int | None = None) -> int:
        # 新请求取得该键的写权，显式写入或驱逐会撤销它，即使键还没有缓存值。
        if start_epoch is None:
            start_epoch = self._flight_epoch()
        with self._lock:
            self._gen += 1
            # 失效任务仍可向旧等待者返回结果，但不能抢走新请求的写权。
            if start_epoch is None or not self._is_invalidated_since(key, start_epoch):
                self._pending_gen[key] = self._gen
            return self._gen

    @contextmanager
    def pending_writes(self, keys, *, start_epoch: int | None = None):
        # 只保留在途请求的代次。缺报、加载异常或驱逐后也不积累历史键。
        versions = {key: self.capture_gen(key, start_epoch=start_epoch) for key in keys}
        try:
            yield versions
        finally:
            with self._lock:
                for key, version in versions.items():
                    if self._pending_gen.get(key) == version:
                        del self._pending_gen[key]

    def set_if_gen(self, key: str, value: object, ttl: float, expected_gen: int, stale_ttl: float | None = None) -> bool:
        return self.set_since_epoch(key, value, ttl, self._flight_epoch(), stale_ttl, expected_gen=expected_gen)

    def set_since_epoch(self, key: str, value: object, ttl: float, start_epoch: int | None,
                        stale_ttl: float | None = None, *, expected_gen: int | None = None) -> bool:
        now = self._time()
        with self._lock:
            if self._max_entries <= 0 or (expected_gen is not None and self._pending_gen.get(key) != expected_gen):
                return False
            if start_epoch is not None and self._is_invalidated_since(key, start_epoch):
                return False
            # 同一批可能重复返回同一标的，写权由 pending_writes 退出时统一释放。
            self._put_locked(key, value, ttl, now, stale_ttl)
            return True

    def delete(self, key: str) -> None:
        with self._lock:
            self._invalidate_key_locked(key)
            self._data.pop(key, None)
            if self._on_invalidate is not None:
                self._on_invalidate((key,))

    def delete_prefixes(self, prefixes: tuple[str, ...]) -> None:
        with self._lock:
            self._gen += 1
            self._epoch += 1
            for prefix in prefixes:
                self._prefix_inv_epoch.pop(prefix, None)
                self._prefix_inv_epoch[prefix] = self._epoch
                if len(self._prefix_inv_epoch) > 4096:
                    oldest_p = next(iter(self._prefix_inv_epoch))
                    self._clear_epoch = max(self._clear_epoch, self._prefix_inv_epoch.pop(oldest_p))
            if any("q:".startswith(p) or p.startswith("q:") for p in prefixes):
                for batch in tuple(self._inflight):
                    if batch.startswith("bq:"):
                        del self._inflight[batch]
            for mapping in (self._data, self._inflight, self._pending_gen):
                for key in tuple(mapping):
                    if key.startswith(prefixes):
                        mapping.pop(key)
            if self._on_invalidate is not None:
                self._on_invalidate(prefixes)

    def clear(self) -> None:
        with self._lock:
            self._gen += 1
            self._epoch += 1
            self._clear_epoch = self._epoch
            self._key_inv_epoch.clear()
            self._prefix_inv_epoch.clear()
            self._pending_gen.clear()
            self._data.clear()
            self._inflight.clear()
            if self._on_invalidate is not None:
                self._on_invalidate(("",))

    def _finish_flight(self, key: str, flight: _SingleFlight, *, value=None, error=None, entry=None) -> None:
        with self._lock:
            # 驱逐前的等待者仍需收到结果，但旧任务不能回写缓存或移除同键的新任务。
            if self._inflight.get(key) is flight:
                if entry is not None and not self._is_invalidated_since(key, flight.start_epoch):
                    self._pending_gen.pop(key, None)
                    self._put_locked(key, value, *entry)
                del self._inflight[key]
            flight.value = value
            flight.error = error
            flight.event.set()

    def _run_flight(self, key: str, flight: _SingleFlight, loader, ttl_resolver=None):
        previous_cache = getattr(_FLIGHT_LOCAL, "cache", None)
        previous_epoch = getattr(_FLIGHT_LOCAL, "start_epoch", None)
        try:
            _FLIGHT_LOCAL.cache = self
            _FLIGHT_LOCAL.start_epoch = flight.start_epoch
            try:
                loaded = loader()
            finally:
                _FLIGHT_LOCAL.cache = previous_cache
                _FLIGHT_LOCAL.start_epoch = previous_epoch
            entry = None
            if ttl_resolver is not None:
                write_t = self._time()
                f_ttl, s_ttl = ttl_resolver(loaded)
                entry = (f_ttl, write_t, s_ttl)
            self._finish_flight(key, flight, value=loaded, entry=entry)
        except BaseException as exc:
            self._finish_flight(key, flight, error=exc)
            raise
        return loaded

    def _claim_flight(self, flight: _SingleFlight) -> bool:
        with self._lock:
            if flight.started:
                return False
            flight.started = True
            return True

    def _wait_flight(self, key: str, flight: _SingleFlight):
        # 任一等待者均可接管排队任务，避免 SWR 与 IO 两个满载的池互等。
        if self._claim_flight(flight):
            return self._run_flight(key, flight, flight.loader, flight.ttl_resolver)
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        return flight.value

    def _submit_refresh(self, key: str, flight: _SingleFlight, loader, ttl_resolver=None) -> None:
        def _bg_task() -> None:
            if not self._claim_flight(flight):
                return
            try:
                self._run_flight(key, flight, loader, ttl_resolver)
            except (MarketDataError, HTTPError, URLError, TimeoutError, OSError, HTTPException, ValueError, json.JSONDecodeError):
                # 异常已传给同批等待者，后台失败时保留原有缓存。
                return

        try:
            submitted = self._bg.submit_bg(_bg_task)
        except BaseException as exc:
            if self._claim_flight(flight):
                self._finish_flight(key, flight, error=exc)
            raise
        if not submitted and self._claim_flight(flight):
            message = "后台重验队列繁忙" if ttl_resolver is not None else "后台刷新队列繁忙"
            self._finish_flight(key, flight, error=MarketDataError(message))

    def singleflight(self, key: str, loader, *, executor=None):
        with self._lock:
            flight = self._inflight.get(key)
            is_leader = flight is None
            if flight is None:
                flight = _SingleFlight(loader, start_epoch=self._epoch, started=executor is None)
                self._inflight[key] = flight

        # 冷请求的尾批也先登记再排入 IO 池，排队期间可被驱逐或接管。
        if executor is not None:
            try:
                return executor.submit(self._wait_flight, key, flight)
            except BaseException as exc:
                if is_leader and self._claim_flight(flight):
                    self._finish_flight(key, flight, error=exc)
                raise
        if not is_leader:
            return self._wait_flight(key, flight)

        return self._run_flight(key, flight, loader)

    def refresh_async(self, key: str, loader) -> None:
        with self._lock:
            if key in self._inflight:
                return
            flight = _SingleFlight(loader, start_epoch=self._epoch)
            self._inflight[key] = flight

        self._submit_refresh(key, flight, loader)

    def get_or_load_with_state(
        self,
        key: str,
        loader,
        fresh_ttl: float,
        stale_ttl: float | None = None,
        *,
        ttl_resolver=None,
    ) -> tuple[object, bool]:
        """单锁返回 (value, is_stale)，消除 inspect() 与 get_or_load() 间的 TOCTOU 竞态。"""
        eff_stale = stale_ttl if stale_ttl is not None else max(fresh_ttl * 6.0, 30.0)
        resolve = ttl_resolver if ttl_resolver is not None else lambda _: (fresh_ttl, eff_stale)
        now_t = self._time()
        bg_flight: _SingleFlight | None = None
        sync_flight: _SingleFlight | None = None
        is_leader = False
        stale_value: object = None
        has_stale = False

        parent_epoch = self._flight_epoch()
        with self._lock:
            # 外层图表排队期间若日线已被驱逐，旧调用只能读取结果，不能重新登记日线刷新。
            invalidated = parent_epoch is not None and self._is_invalidated_since(key, parent_epoch)
            hit = self._data.get(key)
            if hit is not None:
                fresh_exp, stale_exp, cached_val = hit
                if now_t < fresh_exp:
                    return cached_val, False
                if now_t < stale_exp:
                    stale_value = cached_val
                    has_stale = True
                    if not invalidated and key not in self._inflight:
                        bg_flight = _SingleFlight(loader, resolve, start_epoch=self._epoch)
                        self._inflight[key] = bg_flight
                else:
                    self._data.pop(key, None)

            if not has_stale:
                existing = self._inflight.get(key)
                if existing is not None:
                    sync_flight = existing
                    is_leader = False
                elif not invalidated:
                    sync_flight = _SingleFlight(loader, resolve, start_epoch=self._epoch, started=True)
                    self._inflight[key] = sync_flight
                    is_leader = True

        if has_stale:
            if bg_flight is not None:
                self._submit_refresh(key, bg_flight, loader, resolve)
            return stale_value, True

        if sync_flight is None:
            return loader(), False
        if not is_leader:
            return self._wait_flight(key, sync_flight), False

        return self._run_flight(key, sync_flight, loader, resolve), False

    def get_or_load(
        self,
        key: str,
        loader,
        fresh_ttl: float,
        stale_ttl: float | None = None,
        *,
        ttl_resolver=None,
    ):
        val, _ = self.get_or_load_with_state(key, loader, fresh_ttl, stale_ttl, ttl_resolver=ttl_resolver)
        return val


_SSL_LOCK = threading.Lock()
_SSL_CONTEXTS: dict[tuple[str | None, str | None], ssl.SSLContext] = {}


def _shared_ssl_context() -> ssl.SSLContext:
    # 按当前证书环境变量缓存 SSLContext，既避免每次建连重载根证书，又感知运行时 SSL_CERT_FILE 变更
    env_key = (os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR"))
    with _SSL_LOCK:
        ctx = _SSL_CONTEXTS.get(env_key)
        if ctx is None:
            ctx = ssl.create_default_context()
            _SSL_CONTEXTS[env_key] = ctx
        return ctx


_STDLIB_GETPROXIES = getproxies
_STDLIB_PROXY_BYPASS = proxy_bypass


def _compute_proxy_info(
    scheme: str,
    host: str,
    bypass_fn,
    proxies_fn,
) -> tuple[str, str, int, tuple[tuple[str, str], ...], str] | None:
    if bypass_fn(host):
        return None
    proxies = proxies_fn()
    raw_proxy = proxies.get(scheme)
    from_scheme = True
    if raw_proxy is None or not raw_proxy.strip():
        raw_proxy = proxies.get("all")
        from_scheme = False
    if raw_proxy is None or not raw_proxy.strip():
        return None

    candidate = raw_proxy.strip()
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    p_parts = urlsplit(candidate)
    p_scheme = p_parts.scheme.lower()
    p_host = p_parts.hostname
    if p_scheme not in ("http", "https") or p_host is None or not p_host:
        if from_scheme:
            raise MarketDataError(f"无效的代理配置：{raw_proxy}")
        return None
    try:
        raw_p_port = p_parts.port
    except ValueError as exc:
        raise MarketDataError(f"代理端口无效：{exc}") from exc
    p_port = raw_p_port if raw_p_port is not None else (443 if p_scheme == "https" else 80)

    auth_pairs: tuple[tuple[str, str], ...] = ()
    auth_tag = ""
    if p_parts.username is not None:
        user = unquote(p_parts.username)
        pwd = unquote(p_parts.password) if p_parts.password is not None else ""
        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        auth_pairs = (("Proxy-Authorization", f"Basic {token}"),)
        auth_tag = f"{user}@"
    proxy_key = f"{p_scheme}://{auth_tag}{p_host}:{p_port}"
    return p_scheme, p_host, p_port, auth_pairs, proxy_key


@functools.lru_cache(maxsize=512)
def _resolve_proxy_cached(
    scheme: str,
    host: str,
    env_snap: tuple[tuple[str, str], ...],
    _sys_tick: int,
) -> tuple[str, str, int, tuple[tuple[str, str], ...], str] | None:
    """按大小写无关代理环境变量快照 + 短周期系统代理窗口缓存解析结果，兼顾高频连接复用与系统代理热切换。"""
    return _compute_proxy_info(scheme, host, _STDLIB_PROXY_BYPASS, _STDLIB_GETPROXIES)


def _resolve_proxy(scheme: str, host: str) -> tuple[str, str, int, dict[str, str], str] | None:
    eff_bypass = proxy_bypass if proxy_bypass is not _STDLIB_PROXY_BYPASS else _urllib_request.proxy_bypass
    eff_getproxies = getproxies if getproxies is not _STDLIB_GETPROXIES else _urllib_request.getproxies
    if eff_bypass is not _STDLIB_PROXY_BYPASS or eff_getproxies is not _STDLIB_GETPROXIES:
        hit = _compute_proxy_info(scheme, host, eff_bypass, eff_getproxies)
    else:
        env_snap = tuple(
            sorted(
                (k, v)
                for k, v in os.environ.items()
                if k.lower().endswith("_proxy") or k.lower() == "request_method"
            )
        )
        sys_tick = int(time.monotonic() // 3.0)
        hit = _resolve_proxy_cached(scheme, host, env_snap, sys_tick)
    if hit is None:
        return None
    p_scheme, p_host, p_port, auth_pairs, proxy_key = hit
    return p_scheme, p_host, p_port, (dict(auth_pairs) if auth_pairs else {}), proxy_key


class _FastHTTPConnection(HTTPConnection):
    def connect(self) -> None:
        super().connect()
        if self.sock is not None:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class _FastHTTPSConnection(HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: float = 6.5,
        context: ssl.SSLContext,
        proxy_tls_host: str | None = None,
    ):
        super().__init__(host, port, timeout=timeout, context=context)
        self._proxy_tls_host = proxy_tls_host

    def connect(self) -> None:
        # 在代理 CONNECT 隧道及 TLS 握手前启用 TCP_NODELAY，异常时立即关闭底层套接字防泄漏
        try:
            self.sock = self._create_connection((self.host, self.port), self.timeout, self.source_address)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self._proxy_tls_host is not None:
                self.sock = self._context.wrap_socket(self.sock, server_hostname=self._proxy_tls_host)
            if self._tunnel_host:
                orig_th = (
                    self._tunnel_host[1:-1]
                    if self._tunnel_host.startswith("[") and self._tunnel_host.endswith("]")
                    else self._tunnel_host
                )
                # Python 3.12.3+ 的 _get_hostport 会剥离 IPv6 方括号但 _tunnel() 未补回，
                # 隧道建立期间临时包方括号以符合 RFC 7231，结束后恢复无括号供 SNI 与 putrequest 单层加括号。
                if ":" in orig_th and not hasattr(self, "_wrap_ipv6"):
                    self._tunnel_host = f"[{orig_th}]"
                try:
                    self._tunnel()
                finally:
                    self._tunnel_host = orig_th
            raw_hostname = self._tunnel_host if self._tunnel_host else self.host
            server_hostname = (
                raw_hostname[1:-1]
                if raw_hostname.startswith("[") and raw_hostname.endswith("]")
                else raw_hostname
            )
            self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)
        except (OSError, TimeoutError, HTTPException):
            if self.sock is not None:
                self.sock.close()
                self.sock = None
            raise


_PoolKey = tuple[str, str, int, str]
_MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024


def _decompress_gzip_bounded(raw: bytes, max_bytes: int = _MAX_HTTP_BODY_BYTES) -> bytes:
    """流式解压 gzip 响应体并严格限制明文上限，防止恶意解压炸弹耗尽内存。"""
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
        while True:
            remaining = max_bytes - total + 1
            chunk = gz.read(min(65536, remaining))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MarketDataError(f"行情响应 gzip 解压超过上限（>{max_bytes} 字节）")
            chunks.append(chunk)
    return b"".join(chunks)


class _KeepAliveHTTPPool:
    """按 (scheme, host, port, proxy) 维护线程安全的 HTTP/1.1 Keep-Alive + Gzip 连接池（兼容代理隧道与 NO_PROXY）。"""

    def __init__(self, *, max_per_host: int = 16, ssl_context: ssl.SSLContext | None = None):
        self._lock = threading.Lock()
        self._max_per_host = max_per_host
        self._ssl_context = ssl_context
        self._idle: dict[_PoolKey, deque[HTTPConnection]] = {}

    def _active_ssl_context(self) -> ssl.SSLContext:
        return self._ssl_context if self._ssl_context is not None else _shared_ssl_context()

    def _make_conn(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        proxy_info: tuple[str, str, int, dict[str, str], str] | None,
    ) -> HTTPConnection:
        ctx = self._active_ssl_context()
        if proxy_info is None:
            if scheme == "https":
                return _FastHTTPSConnection(host, port, timeout=timeout, context=ctx)
            return _FastHTTPConnection(host, port, timeout=timeout)

        p_scheme, p_host, p_port, auth_headers, _ = proxy_info
        if scheme == "https":
            conn = _FastHTTPSConnection(
                p_host,
                p_port,
                timeout=timeout,
                context=ctx,
                proxy_tls_host=p_host if p_scheme == "https" else None,
            )
            bare_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
            tunnel_headers = dict(auth_headers) if auth_headers else {}
            if ":" in bare_host and not any(k.lower() == "host" for k in tunnel_headers):
                tunnel_headers["Host"] = f"[{bare_host}]:{port}"
            conn.set_tunnel(bare_host, port, headers=tunnel_headers if tunnel_headers else None)
            return conn

        if p_scheme == "https":
            return _FastHTTPSConnection(p_host, p_port, timeout=timeout, context=ctx)
        return _FastHTTPConnection(p_host, p_port, timeout=timeout)

    def _borrow(
        self,
        key: _PoolKey,
        timeout: float,
        proxy_info: tuple[str, str, int, dict[str, str], str] | None,
    ) -> tuple[HTTPConnection, bool]:
        scheme, host, port, _ = key
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn = bucket.pop()
                sock = conn.sock
                if sock is None or sock.fileno() < 0:
                    conn.close()
                    continue
                try:
                    conn.timeout = timeout
                    sock.settimeout(timeout)
                except OSError:
                    conn.close()
                    continue
                return conn, True
        return self._make_conn(scheme, host, port, timeout, proxy_info), False

    def _release(self, key: _PoolKey, conn: HTTPConnection) -> None:
        if conn.sock is None:
            conn.close()
            return
        evicted: HTTPConnection | None = None
        with self._lock:
            bucket = self._idle.get(key)
            if bucket is None:
                bucket = deque()
                self._idle[key] = bucket
            if len(bucket) >= self._max_per_host:
                evicted = bucket.popleft()
            bucket.append(conn)
        if evicted is not None:
            evicted.close()

    def close_all(self) -> None:
        conns: list[HTTPConnection] = []
        with self._lock:
            for bucket in self._idle.values():
                conns.extend(bucket)
            self._idle.clear()
        for conn in conns:
            conn.close()

    def get(self, url: str, timeout: float = 6.5) -> bytes:
        cur_url = url
        for _ in range(4):
            parts = urlsplit(cur_url)
            scheme = parts.scheme.lower()
            host = parts.hostname
            if scheme not in ("http", "https") or host is None or not host:
                raise MarketDataError(f"无效的行情请求地址：{cur_url}")
            try:
                raw_port = parts.port
            except ValueError as exc:
                raise MarketDataError(f"行情请求端口无效：{exc}") from exc
            port = raw_port if raw_port is not None else (443 if scheme == "https" else 80)
            path = parts.path if parts.path else "/"
            target = f"{path}?{parts.query}" if parts.query else path

            proxy_info = _resolve_proxy(scheme, host)
            proxy_key = proxy_info[4] if proxy_info is not None else ""
            pool_key: _PoolKey = (scheme, host, port, proxy_key)

            if proxy_info is not None and scheme == "http":
                host_hdr = f"[{host}]" if ":" in host else host
                if port != 80:
                    host_hdr = f"{host_hdr}:{port}"
                req_target = f"http://{host_hdr}{target}"
                auth_hdrs = proxy_info[3]
                req_headers = {**_POOL_HEADERS, **auth_hdrs} if auth_hdrs else _POOL_HEADERS
            else:
                req_target = target
                req_headers = _POOL_HEADERS

            conn, reused = self._borrow(pool_key, timeout, proxy_info)
            while True:
                try:
                    conn.request("GET", req_target, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read(_MAX_HTTP_BODY_BYTES + 1)
                    if len(raw) > _MAX_HTTP_BODY_BYTES:
                        conn.close()
                        raise MarketDataError(f"行情响应体超过上限（>{_MAX_HTTP_BODY_BYTES} 字节）")
                    break
                except (RemoteDisconnected, BadStatusLine, ConnectionError, TimeoutError, OSError, HTTPException) as exc:
                    conn.close()
                    if reused:
                        # 长连接空闲期间被对端或代理回收时，透明新建连接重试一次
                        conn = self._make_conn(scheme, host, port, timeout, proxy_info)
                        reused = False
                        continue
                    raise MarketDataError(f"行情接口请求失败：{exc}") from exc

            if not resp.will_close and conn.sock is not None:
                self._release(pool_key, conn)
            else:
                conn.close()

            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                if loc is not None and loc.strip():
                    cur_url = urljoin(cur_url, loc.strip())
                    continue

            if resp.status < 200 or resp.status >= 300:
                raise MarketDataError(f"行情接口请求失败：HTTP {resp.status} {resp.reason}")

            enc_hdr = resp.getheader("Content-Encoding")
            if enc_hdr is not None and "gzip" in enc_hdr.lower() and raw:
                try:
                    return _decompress_gzip_bounded(raw, _MAX_HTTP_BODY_BYTES)
                except (OSError, EOFError, zlib.error) as exc:
                    raise MarketDataError(f"行情响应 gzip 解压失败：{exc}") from exc
            return raw

        raise MarketDataError("行情接口重定向次数过多")


_HTTP_POOL = _KeepAliveHTTPPool(max_per_host=16)


def _default_http_get(url: str, timeout: float = 6.5) -> bytes:
    return _HTTP_POOL.get(url, timeout=timeout)


_T_0915 = day_time(9, 15)
_T_0930 = day_time(9, 30)
_T_0935 = day_time(9, 35)
_T_1130 = day_time(11, 30)
_T_1300 = day_time(13, 0)
_T_1500 = day_time(15, 0)


def _shanghai_stamp(moment: datetime) -> str:
    if moment.tzinfo is not None:
        moment = moment.astimezone(SHANGHAI)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _em_quote_stamp(value) -> str | None:
    seconds = _num(value)
    if seconds is None or not 1_000_000_000 <= seconds < 10_000_000_000 or not seconds.is_integer():
        return None
    return _shanghai_stamp(datetime.fromtimestamp(seconds, SHANGHAI))


def _open_tradable(raw_open: float | None, quote_at: str | None) -> bool | None:
    # 双源均直接提供未复权今开；有开盘记录才可核算。缺值不证明停牌，日累计量也不证明开盘可交易。
    if quote_at and quote_at[11:] >= '09:30:00' and raw_open is not None and raw_open > 0:
        return True
    return None


def _validate_open_price(
    raw_open: object, prev_close: float | None, lim_dn: float | None, lim_up: float | None,
    quote_at: str | None, *, require_prev_close: bool = True,
) -> tuple[float | None, bool | None]:
    # 今开只能用开盘时已有的价格边界核验，不能依赖随后产生的盘口和成交量。
    open_p = _num(raw_open)
    if open_p is None or not 0 < open_p <= 1e7:
        return None, None
    if require_prev_close and (prev_close is None or not 0 < prev_close <= 1e7):
        return None, None
    if lim_dn is not None and lim_up is not None and 0 < lim_dn <= lim_up:
        if not lim_dn - 1e-6 <= open_p <= lim_up + 1e-6:
            return None, None
    return open_p, _open_tradable(open_p, quote_at)


def _quote_limits(
    code: str, prev_close: float | None, is_st: bool, day: str,
    lim_dn: float | None, lim_up: float | None,
) -> tuple[float | None, float | None]:
    if lim_dn is not None and lim_up is not None and 0 < lim_dn <= lim_up:
        return lim_dn, lim_up
    calc_dn, calc_up = calc_price_limits(code, prev_close, is_st=is_st, day=day)
    if lim_dn is None or lim_dn <= 0:
        lim_dn = calc_dn
    if lim_up is None or lim_up <= 0:
        lim_up = calc_up
    if lim_dn is not None and lim_up is not None and lim_dn > lim_up:
        return calc_dn, calc_up
    return lim_dn, lim_up


def _validate_parsed_quote(
    raw_price: object, prev_close: float | None, high_p: float | None, low_p: float | None,
    lim_dn: float | None, lim_up: float | None, *, has_trades: bool, require_prev_close: bool = True,
    volume_unknown: bool = False,
) -> dict:
    # _num 会将非有限数也转为 None，只有源端明确缺报时才允许用昨收展示。
    missing = raw_price is None or (isinstance(raw_price, str) and raw_price.strip() in ("", "-"))
    price = _num(raw_price)
    lower, upper = 0.0, 1e7
    if lim_dn is not None and lim_up is not None and 0 < lim_dn <= lim_up:
        lower, upper = lim_dn - 1e-6, lim_up + 1e-6

    def _valid(p: float | None) -> bool:
        return p is not None and 0 < p <= 1e7 and lower <= p <= upper

    # 清洗越界极值前先保留原始报价中的矛盾，避免丢失倒置或倒挂证据。
    inverted_hl = high_p is not None and low_p is not None and high_p < low_p - 1e-6
    price_outside_hl = (
        (high_p is not None and price is not None and high_p < price - 1e-6)
        or (low_p is not None and price is not None and low_p > price + 1e-6)
    )
    if inverted_hl or not _valid(high_p):
        high_p = None
    if inverted_hl or not _valid(low_p):
        low_p = None

    valid_prev = prev_close is not None and 0 < prev_close <= 1e7
    bad_prev = require_prev_close and not valid_prev
    if price is None:
        corrupt = inverted_hl or not missing or (prev_close is not None and not valid_prev)
    else:
        zero_vol_mismatch = not has_trades and not volume_unknown and (
            prev_close is None or abs(price - prev_close) > 1e-6
        )
        corrupt = bad_prev or inverted_hl or price_outside_hl or zero_vol_mismatch or not _valid(price)
    return {
        "price": (prev_close if valid_prev else None) if missing else price,
        "price_backfilled": missing and valid_prev,
        "corrupt_quote": corrupt,
        "high": high_p,
        "low": low_p,
        "tradable": price is not None and not corrupt and has_trades,
    }


def _parse_quote_fields(
    raw_price: object, prev_close: float | None, raw_high: object, raw_low: object,
    lim_dn: float | None, lim_up: float | None, *, raw_open: object, quote_at: str | None,
    raw_volume: object, volume_divisor: int = 1, require_prev_close: bool = True, preserve_zero_open: bool = False,
) -> dict:
    open_p, open_tradable = _validate_open_price(
        raw_open, prev_close, lim_dn, lim_up, quote_at, require_prev_close=require_prev_close,
    )
    volume = _num(raw_volume)
    unknown = raw_volume is None or (isinstance(raw_volume, str) and raw_volume.strip() in ("", "-"))
    prices = _validate_parsed_quote(
        raw_price, prev_close, _num(raw_high), _num(raw_low), lim_dn, lim_up,
        has_trades=volume is not None and volume > 0, volume_unknown=unknown,
        require_prev_close=require_prev_close,
    )
    volume_lots = None
    if volume is not None and volume >= 0:
        lots = volume / volume_divisor
        # 腾讯科创板按股上报，正成交量不足半手时不能舍入成确认零量。
        volume_lots = lots if 0 < lots <= 0.5 else round(lots)
    elif not unknown:
        prices["corrupt_quote"] = True
    if (preserve_zero_open and open_p is None and prev_close is not None
            and 0 < prev_close <= 1e7 and _num(raw_open) == 0):
        prices["_zero_open"] = True
    return {
        **prices,
        "open": open_p,
        "open_tradable": open_tradable,
        "volume_lots": volume_lots,
        "volume_unknown": unknown,
        "stale_quote": False,
        "raw_tradable": prices["tradable"],
    }


def quote_is_fresh(q: dict, now: datetime, *, max_age_seconds: int = 180) -> bool:
    """检验行情自身的交易时段和时序；当前能否盘中触发由调用方另判。"""
    price = _num(q.get("price"))
    if q.get("tradable") is not True or price is None or price <= 0 or isinstance(q["price"], bool):
        return False
    if now.tzinfo is not None:
        now = now.astimezone(SHANGHAI).replace(tzinfo=None)
    if q.get("trade_date") != now.date().isoformat() or now.weekday() >= 5:
        return False
    try:
        quoted = datetime.strptime(q.get("quote_at"), "%Y-%m-%d %H:%M:%S")
        if "fetched_at" in q:
            fetched = datetime.strptime(q["fetched_at"], "%Y-%m-%d %H:%M:%S")
            if not quoted <= fetched <= now:
                return False
    except (TypeError, ValueError):
        return False
    t = quoted.time()
    return (quoted.date() == now.date() and (_T_0930 <= t <= _T_1130 or _T_1300 <= t <= _T_1500)
            and 0 <= (now - quoted).total_seconds() <= max_age_seconds)


def session_info(clock: datetime | None = None, latest_trade_date: str | None = None) -> dict:
    if clock is None:
        now_dt = datetime.now(SHANGHAI)
    elif clock.tzinfo is None:
        now_dt = clock.replace(tzinfo=SHANGHAI)
    else:
        now_dt = clock.astimezone(SHANGHAI)
    today_str = now_dt.date().isoformat()
    now_str = f"{today_str} {now_dt.hour:02d}:{now_dt.minute:02d}:{now_dt.second:02d}"
    wd = now_dt.weekday()
    t = now_dt.time()
    if wd >= 5:
        return {
            "now": now_str,
            "today": today_str,
            "is_trading_hours": False,
            "state": "weekend",
            "label": "周末休市 · 可随时挂隔日单",
        }
    if latest_trade_date is not None and latest_trade_date < today_str and t >= _T_0935:
        return {
            "now": now_str,
            "today": today_str,
            "is_trading_hours": False,
            "state": "holiday",
            "label": "休市日 · 可随时挂隔日单",
        }
    if _T_0930 <= t <= _T_1130 or _T_1300 <= t <= _T_1500:
        return {
            "now": now_str,
            "today": today_str,
            "is_trading_hours": True,
            "state": "trading",
            "label": "盘中交易中 · 实时撮合",
        }
    if _T_0915 <= t < _T_0930:
        return {
            "now": now_str,
            "today": today_str,
            "is_trading_hours": False,
            "state": "pre_open",
            "label": "盘前集合竞价 · 挂单待开盘撮合",
        }
    if _T_1130 < t < _T_1300:
        return {
            "now": now_str,
            "today": today_str,
            "is_trading_hours": False,
            "state": "lunch",
            "label": "午间休市 · 13:00 恢复撮合",
        }
    return {
        "now": now_str,
        "today": today_str,
        "is_trading_hours": False,
        "state": "closed",
        "label": "已收盘 · 挂单进入下一交易日队列",
    }


def _temperature_summary(up_count: int, down_count: int, avg_idx_pct: float) -> tuple[int, str]:
    total = up_count + down_count
    up_ratio = (up_count / total * 100.0) if total > 0 else 50.0
    raw = up_ratio * 0.78 + (avg_idx_pct + 2.5) * 4.4
    score = max(5, min(96, round(raw)))
    if score >= 75:
        return score, "普涨高热"
    if score >= 58:
        return score, "偏暖活跃"
    if score >= 42:
        return score, "震荡分化"
    if score >= 26:
        return score, "偏冷谨慎"
    return score, "冰点防御"


def _temperature_guidance(score: int) -> tuple[str, int]:
    if score >= 75:
        return "赚钱效应高热，主线顺势持仓为主，忌缩量高位盲目接力", 80
    if score >= 58:
        return "涨多跌少情绪偏暖，适合围绕领涨主线回踩低吸或放量突破试仓", 70
    if score >= 42:
        return "盘面强弱分化，建议去弱留强、严守计划触发价与止损纪律", 50
    if score >= 26:
        return "亏钱效应偏重，建议控制仓位多看少动，仅盯核心支撑不追涨", 30
    return "市场情绪冰点防守期，严控总仓位保护本金，耐心等企稳右侧信号", 15


_EM_SECTOR_REUSE_LIMIT = 86
_EM_SECTOR_REUSE_TTL = 8.0
_EM_SECTOR_REUSE_KEY = "sectors:em_raw"
# 看盘和选股只相差第一页的行数，查询字段和排序必须始终一致。
_EM_SECTORS_URL = (
    "https://push2.eastmoney.com/api/qt/clist/get?"
    "pn=1&pz={size}&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:90+s:4"
    "&fields=f12,f14,f2,f3,f128,f140,f141,f136"
)


def _extract_reusable_em_sectors(data_node: dict, rows: list) -> tuple[dict, ...] | None:
    """保守校验东财行业前 86 行完整性与有效性；任一字段缺失或异常即返回 None 回退原路径。"""
    total = data_node.get("total")
    if type(total) is not int or not _EM_SECTOR_REUSE_LIMIT <= len(rows) <= total:
        return None
    seen_codes: set[str] = set()
    cloned: list[dict] = []
    for r in rows[:_EM_SECTOR_REUSE_LIMIT]:
        if not isinstance(r, dict):
            return None
        raw_code = r.get("f12")
        bcode = raw_code.upper() if isinstance(raw_code, str) else ""
        if not SECTOR_BOARD_RE.fullmatch(bcode) or bcode in seen_codes:
            return None
        for name in (r.get("f14"), r.get("f128")):
            if not isinstance(name, str) or name.strip() in ("", "-", "—"):
                return None
        # 缺少市场标识时 _fmt_sector 会把沪市领涨股误作深市，不复用此类响应。
        leader = str(r.get("f140", ""))
        market = r.get("f141")
        if not re.fullmatch(r"[0-9]{6}", leader) or type(market) is not int or market not in (0, 1):
            return None
        for pct in (r.get("f3"), r.get("f136")):
            if isinstance(pct, bool) or _num(pct) is None:
                return None
        seen_codes.add(bcode)
        cloned.append(dict(r))
    return tuple(cloned)


def _fmt_sector(r: dict) -> dict:
    raw_c6 = r.get("f140")
    lead_c6 = str(raw_c6) if raw_c6 is not None else ""
    lead_mkt = r.get("f141")
    lead_code = None
    if len(lead_c6) == 6 and lead_c6.isdigit():
        lead_code = _em_code_from_mkt(lead_mkt, lead_c6)
    raw_leader = r.get("f128")
    leader_name = str(raw_leader).strip() if raw_leader not in (None, "", "-") else "—"
    return {
        "board_code": str(r.get("f12", "")),
        "name": str(r.get("f14", "")),
        "pct_change": _num(r.get("f3")),
        "leader_name": leader_name,
        "leader_code": lead_code,
        "leader_pct": _num(r.get("f136")),
    }


def _parse_csindex_xls(raw: bytes) -> list[str]:
    """解析中证指数官方 .xls 成份股列表，返回去重保序的标准化股票代码。"""
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=raw)
        sheet = book.sheet_by_index(0)
        if sheet.nrows < 2:
            raise MarketDataError("中证指数成份股文件为空")
        headers = [str(name).replace(" ", "") for name in sheet.row_values(0)]
        headers = [re.split(r"[^\u4e00-\u9fff]", field, maxsplit=1)[0] for field in headers]
        code_matches = [i for i, field in enumerate(headers) if field == "成份券代码"]
        exch_matches = [i for i, field in enumerate(headers) if field == "交易所"]
        if len(code_matches) != 1 or len(exch_matches) != 1:
            raise MarketDataError("中证指数成份股文件表头缺失")
        code_col, exch_col = code_matches[0], exch_matches[0]
        codes: list[str] = []
        seen: set[str] = set()
        for idx in range(1, sheet.nrows):
            raw_ticker = sheet.cell_value(idx, code_col)
            if isinstance(raw_ticker, (int, float)):
                c6 = f"{int(raw_ticker):06d}"
            else:
                c6 = str(raw_ticker).strip().split(".")[0].zfill(6)
            if not BARE_RE.fullmatch(c6):
                continue
            exch = str(sheet.cell_value(idx, exch_col)).strip()
            exch_up = exch.upper()
            if "上海" in exch or exch_up in ("SH", "SSE", "SHH"):
                canon = f"sh.{c6}"
            elif "深圳" in exch or exch_up in ("SZ", "SZSE", "SZH"):
                canon = f"sz.{c6}"
            elif "北京" in exch or exch_up in ("BJ", "BSE"):
                canon = f"bj.{c6}"
            else:
                canon = normalize_symbol(c6)
            if canon not in seen:
                seen.add(canon)
                codes.append(canon)
    except MarketDataError:
        raise
    except (xlrd.biffh.XLRDError, ValueError, IndexError) as exc:
        raise MarketDataError(f"中证指数成份股文件解析失败：{exc}") from exc

    if not codes:
        raise MarketDataError("中证指数成份股文件未解析出有效股票代码")
    return codes


def _build_qq_sectors(qq_lines: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """板块备用报价仅说明 ETF 表现，不推断个股排名。"""
    sectors = []
    for board_code, sec_name, etf_qq, *_ in _QQ_SECTOR_PROXIES:
        parts = qq_lines.get(etf_qq, "").split("~")
        pct = _num(parts[32]) if len(parts) > 32 else None
        if pct is None:
            continue
        sectors.append({
            "board_code": board_code, "name": sec_name, "pct_change": pct,
            "proxy": etf_qq, "leader_name": None, "leader_code": None, "leader_pct": None,
        })
    sectors.sort(key=lambda s: s["pct_change"], reverse=True)
    return sectors[:6], list(reversed(sectors[6:]))[:4]


_EM_CB_LOCK = threading.Lock()
_DEFAULT_EM_COOLDOWN_UNTIL: float = 0.0
_IFZQ_CB_LOCK = threading.Lock()
_DEFAULT_IFZQ_COOLDOWN_UNTIL: float = 0.0
_SHARED_CONS_CACHE = _TTLCache()
_SHARED_FUNDA_CACHE = _TTLCache()
_SHARED_RET_CACHE = _TTLCache()
_RESEARCH_FALLBACK_LOCK = threading.Lock()
_RESEARCH_FALLBACK_TARGET: object = None
_RESEARCH_PIT_CACHE: dict[tuple[str, str], tuple[dict[str, dict], dict[str, tuple[str, ...]]]] = {}


def set_research_fallback_target(db_or_research_target: object) -> None:
    """注册生产/本机研究库路径或 DSN，供东财数据中心或中证列表限流时提供无前视 PIT 基本面与成分股容灾。"""
    global _RESEARCH_FALLBACK_TARGET
    with _RESEARCH_FALLBACK_LOCK:
        _RESEARCH_FALLBACK_TARGET = db_or_research_target


def _load_research_pit_snapshot(as_of_day: str, target_override: object = None) -> tuple[dict[str, dict], dict[str, tuple[str, ...]]]:
    import db_backend
    import live_research
    import research_history

    with _RESEARCH_FALLBACK_LOCK:
        raw_target = target_override if target_override is not None else _RESEARCH_FALLBACK_TARGET
    if raw_target is None:
        return {}, {}
    res_target = (
        raw_target
        if db_backend.is_postgres_target(raw_target)
        else (Path(raw_target) if str(raw_target).endswith("research.sqlite3") else Path(str(raw_target)).with_name("research.sqlite3"))
    )
    try:
        if not live_research.has_research_store(res_target):
            return {}, {}
        info = live_research.status(res_target)
    except (*db_backend.OperationalError, OSError, ValueError):
        return {}, {}
    if info.get("status") != "ready" or not info.get("revision"):
        return {}, {}
    ckey = (f"{res_target}:{info['revision']}", as_of_day)
    with _RESEARCH_FALLBACK_LOCK:
        hit = _RESEARCH_PIT_CACHE.get(ckey)
        if hit is not None:
            return hit
    funda_map: dict[str, dict] = {}
    cons_map: dict[str, tuple[str, ...]] = {}
    try:
        with closing(research_history.open_research(res_target)) as rdb:
            ind_by_code: dict[str, str] = {}
            if db_backend.has_table(rdb, "industries"):
                for code, eff_d, ind in rdb.execute(
                    "SELECT code, effective_date, industry FROM industries WHERE effective_date <= ? ORDER BY code, effective_date ASC",
                    (as_of_day,),
                ).fetchall():
                    if ind:
                        ind_by_code[str(code)] = str(ind).strip()
            if db_backend.has_table(rdb, "financials"):
                for row in rdb.execute(
                    """SELECT code, stat_date, pub_date, roe_ytd_pct, gp_margin_pct, ocf_per_share,
                              cfo_to_or_pct, revenue_yoy_pct, net_profit_yoy_pct
                       FROM financials
                       WHERE pub_date <= ? AND pub_date >= stat_date
                       ORDER BY code ASC, stat_date ASC, pub_date ASC""",
                    (as_of_day,),
                ).fetchall():
                    c = str(row[0])
                    funda_map[c] = {
                        "industry": ind_by_code.get(c),
                        "fin_stat_date": str(row[1]),
                        "fin_pub_date": str(row[2]),
                        "roe": float(row[3]) if row[3] is not None else None,
                        "gross_margin": float(row[4]) if row[4] is not None else None,
                        "gp_margin": float(row[4]) if row[4] is not None else None,
                        "ocf_per_share": float(row[5]) if row[5] is not None else None,
                        "cfo_to_or": float(row[6]) if row[6] is not None else None,
                        "revenue_yoy": float(row[7]) if row[7] is not None else None,
                        "net_profit_yoy": float(row[8]) if row[8] is not None else None,
                        "funda_source": "research_pit_fallback",
                    }
            for c, ind_v in ind_by_code.items():
                if c not in funda_map:
                    funda_map[c] = {"industry": ind_v, "funda_source": "research_pit_fallback"}
            w_row = rdb.execute("SELECT stamp FROM weeks WHERE anchor <= ? ORDER BY week DESC LIMIT 1", (as_of_day,)).fetchone()
            if w_row is not None:
                m_codes = tuple(str(r[0]) for r in rdb.execute("SELECT code FROM members WHERE stamp = ? ORDER BY code", (w_row[0],)).fetchall())
                if m_codes:
                    cons_map["000300"] = m_codes
            if db_backend.has_table(rdb, "zz500_weeks") and db_backend.has_table(rdb, "zz500_members"):
                zw_row = rdb.execute("SELECT stamp FROM zz500_weeks WHERE anchor <= ? ORDER BY week DESC LIMIT 1", (as_of_day,)).fetchone()
                if zw_row is not None:
                    zm_codes = tuple(str(r[0]) for r in rdb.execute("SELECT code FROM zz500_members WHERE stamp = ? ORDER BY code", (zw_row[0],)).fetchall())
                    if zm_codes:
                        cons_map["000905"] = zm_codes
    except (*db_backend.OperationalError, OSError, ValueError):
        return {}, {}
    entry = (funda_map, cons_map)
    with _RESEARCH_FALLBACK_LOCK:
        if len(_RESEARCH_PIT_CACHE) >= 6 and ckey not in _RESEARCH_PIT_CACHE:
            _RESEARCH_PIT_CACHE.clear()
        _RESEARCH_PIT_CACHE[ckey] = entry
    return entry

_FUNDA_FIELDS = ("roe", "gross_margin", "revenue_yoy", "net_profit_yoy", "fin_stat_date", "fin_pub_date")
_FUNDA_EXTRA_FIELDS = ("gp_margin", "ocf_per_share", "cfo_to_or")


def _invalidate_returns(ret_cache: _TTLCache, prefixes: tuple[str, ...]) -> None:
    # 同一证券各个日线窗口共享一份收益，原始键可能已过期或尚未首次写入。
    affected = set()
    for prefix in prefixes:
        for kind in ("chart:", "kline:"):
            if kind.startswith(prefix):
                ret_cache.delete_prefixes(("ret:",))
                return
            if prefix.startswith(kind):
                code, _, period = prefix[len(kind):].partition(":")
                if "day:".startswith(period) or period.startswith("day:"):
                    affected.add(f"ret:{code}")
    if affected:
        ret_cache.delete_prefixes(tuple(affected))


def _snapshot_roe(raw_f37: object) -> dict:
    roe = _num(raw_f37)
    return {"roe": roe, "roe_undated": roe is not None, "fin_stat_date": None, "fin_pub_date": None}


def _compute_bar_returns(bars: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    n = len(bars)
    if n < 2:
        return out
    last_c = bars[-1].get("close")
    if last_c is None or last_c <= 0.0:
        return out
    if n >= 6:
        c5 = bars[-6].get("close")
        if c5 is not None and c5 > 0.0:
            out["chg_5d"] = round((float(last_c) / float(c5) - 1.0) * 100.0, 2)
    if n >= 61:
        c60 = bars[-61].get("close")
        if c60 is not None and c60 > 0.0:
            out["chg_60d"] = round((float(last_c) / float(c60) - 1.0) * 100.0, 2)
    return out


class MarketFeed:
    """统一封装全 A 实时盘口、指数温度、行业板块、K 线与筛选池读取。"""

    def __init__(
        self,
        *,
        http_get=None,
        clock=None,
        time_fn=time.monotonic,
        em_cooldown_seconds: float = EM_COOLDOWN_SECONDS,
        enable_datacenter_funda: bool | None = None,
        research_fallback_target: object = None,
    ):
        self._uses_default_http = http_get is None and type(self) is MarketFeed
        self._research_fallback_target = research_fallback_target
        self._http_get = http_get if http_get is not None else _default_http_get
        self._clock = clock
        self._time = time_fn
        self._em_cooldown_seconds = float(em_cooldown_seconds)
        self._em_cooldown_until: float = 0.0
        self._ifzq_cooldown_seconds: float = 300.0
        self._ifzq_cooldown_until: float = 0.0
        self._cache = _TTLCache(time_fn=time_fn)
        self._quote_times: dict[str, str] = {}
        self._quote_sources: dict[str, str] = {}
        self._quote_lock = threading.Lock()
        self._enable_datacenter_funda = self._uses_default_http if enable_datacenter_funda is None else bool(enable_datacenter_funda)
        self._funda_cache = _SHARED_FUNDA_CACHE if self._uses_default_http else _TTLCache(time_fn=time_fn)
        self._ret_cache = _SHARED_RET_CACHE if self._uses_default_http else _TTLCache(time_fn=time_fn)
        self._cache._on_invalidate = functools.partial(_invalidate_returns, self._ret_cache)
        self._sector_name_map = _QQ_SECTOR_NAME_MAP if self._uses_default_http else dict(_QQ_SECTOR_NAME_MAP)

    def _now(self) -> datetime:
        return self._clock() if self._clock is not None else datetime.now(SHANGHAI)

    def _is_em_in_cooldown(self) -> bool:
        now_m = self._time()
        if now_m < self._em_cooldown_until:
            return True
        if self._uses_default_http:
            with _EM_CB_LOCK:
                if now_m < _DEFAULT_EM_COOLDOWN_UNTIL:
                    self._em_cooldown_until = _DEFAULT_EM_COOLDOWN_UNTIL
                    return True
        return False

    def _trip_em_cooldown(self) -> None:
        if self._em_cooldown_seconds <= 0.0:
            return
        until = self._time() + self._em_cooldown_seconds
        self._em_cooldown_until = until
        if self._uses_default_http:
            global _DEFAULT_EM_COOLDOWN_UNTIL
            with _EM_CB_LOCK:
                if until > _DEFAULT_EM_COOLDOWN_UNTIL:
                    _DEFAULT_EM_COOLDOWN_UNTIL = until
            _SWR_EXECUTOR.submit_bg(self._prefetch_all_constituents)

    def _is_ifzq_in_cooldown(self) -> bool:
        now_m = self._time()
        if now_m < self._ifzq_cooldown_until:
            return True
        if self._uses_default_http:
            with _IFZQ_CB_LOCK:
                if now_m < _DEFAULT_IFZQ_COOLDOWN_UNTIL:
                    self._ifzq_cooldown_until = _DEFAULT_IFZQ_COOLDOWN_UNTIL
                    return True
        return False

    def _trip_ifzq_cooldown(self) -> None:
        if self._ifzq_cooldown_seconds <= 0.0:
            return
        until = self._time() + self._ifzq_cooldown_seconds
        self._ifzq_cooldown_until = until
        if self._uses_default_http:
            global _DEFAULT_IFZQ_COOLDOWN_UNTIL
            with _IFZQ_CB_LOCK:
                if until > _DEFAULT_IFZQ_COOLDOWN_UNTIL:
                    _DEFAULT_IFZQ_COOLDOWN_UNTIL = until

    def _get_qq_ifzq_json(self, path_and_query: str, timeout: float = 6.5) -> dict:
        """优先读取腾讯 web.ifzq.gtimg.cn；若触发 WAF/501 或断流则自动熔断并切至 proxy.finance.qq.com。"""
        was_cooled = self._is_ifzq_in_cooldown()
        if not was_cooled:
            try:
                return self._get_json(f"https://web.ifzq.gtimg.cn/{path_and_query}", timeout=timeout)
            except MarketDataError:
                self._trip_ifzq_cooldown()
        try:
            return self._get_json(f"https://proxy.finance.qq.com/ifzqgtimg/{path_and_query}", timeout=timeout)
        except MarketDataError:
            if not self._uses_default_http:
                raise
            time.sleep(0.18)
            if was_cooled:
                try:
                    return self._get_json(f"https://web.ifzq.gtimg.cn/{path_and_query}", timeout=timeout)
                except MarketDataError:
                    pass
            return self._get_json(f"https://proxy.finance.qq.com/ifzqgtimg/{path_and_query}", timeout=timeout)

    def _get_json(self, url: str, timeout: float = 6.5) -> dict:
        raw = self._http_get(url, timeout=timeout)
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise MarketDataError("上游行情返回了无效 JSON") from exc
        if not isinstance(parsed, dict):
            raise MarketDataError("上游行情响应格式异常")
        return parsed

    def _get_em_json(self, url: str, timeout: float = 6.5) -> dict:
        if self._is_em_in_cooldown():
            raise MarketDataError("东方财富主源处于熔断冷却期")
        try:
            raw = self._http_get(url, timeout=timeout)
        except MarketDataError:
            self._trip_em_cooldown()
            raise
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            self._trip_em_cooldown()
            raise MarketDataError("上游行情返回了无效 JSON") from exc
        if not isinstance(parsed, dict):
            raise MarketDataError("上游行情响应格式异常")
        return parsed

    def _parse_qq_line(self, code: str, body: str, *, is_index: bool = False) -> dict | None:
        parts = body.split("~")
        if len(parts) < 36 or not parts[1]:
            return None
        name = parts[1].strip()
        prev_close = _num(parts[4])
        change = _num(parts[31])
        pct_change = _num(parts[32])
        amount_yuan = None
        if "/" in parts[35]:
            seg = parts[35].split("/")
            if len(seg) >= 3:
                amount_yuan = _num(seg[2])
        if amount_yuan is None and len(parts) > 37:
            wan = _num(parts[37])
            if wan is not None:
                amount_yuan = wan * 10_000.0
        stamp = parts[30].strip()
        if len(stamp) != 14 or not stamp.isascii() or not stamp.isdigit():
            return None
        try:
            quoted = datetime.strptime(stamp, "%Y%m%d%H%M%S")
        except ValueError:
            return None
        quote_at = _shanghai_stamp(quoted)
        trade_date = quote_at[:10]
        is_st = "ST" in name.upper() or "退" in name
        limit_down = limit_up = None
        if not is_index:
            limit_down, limit_up = _quote_limits(
                code, prev_close, is_st, trade_date,
                _num(parts[48]) if len(parts) > 48 else None,
                _num(parts[47]) if len(parts) > 47 else None,
            )
        prices = _parse_quote_fields(
            parts[3], prev_close, parts[33], parts[34], limit_down, limit_up,
            raw_open=parts[5], quote_at=quote_at, raw_volume=parts[6],
            volume_divisor=100 if code.startswith("sh.68") else 1, require_prev_close=not is_index,
        )
        if is_index:
            return {
                "code": code,
                "name": name,
                **prices,
                "change": change,
                "pct_change": pct_change,
                "turnover_yi": round(amount_yuan / 1e8, 2) if amount_yuan is not None else None,
                "trade_date": trade_date,
            }
        turnover_rate = _num(parts[38]) if len(parts) > 38 else None
        # 腾讯行情第 52 位为与东财一致的动态市盈率，短格式样本回退第 39 位
        pe_52 = _num(parts[52]) if len(parts) > 52 else None
        pe_dyn = pe_52 if pe_52 is not None else (_num(parts[39]) if len(parts) > 39 else None)
        float_mv_yi = _num(parts[44]) if len(parts) > 44 else None
        total_mv_yi = _num(parts[45]) if len(parts) > 45 else None
        pb = _num(parts[46]) if len(parts) > 46 else None
        vol_ratio = _num(parts[49]) if len(parts) > 49 else None
        return {
            "code": code,
            "name": name,
            "board": board_name(code),
            "industry": "—",
            **prices,
            "prev_close": prev_close,
            "change": change,
            "pct_change": pct_change,
            "amount_yuan": amount_yuan,
            "turnover_rate": turnover_rate,
            "volume_ratio": vol_ratio,
            "limit_up": limit_up,
            "limit_down": limit_down,
            "pe_dynamic": pe_dyn,
            "pb": pb,
            "roe": None,
            "fin_stat_date": None,
            "fin_pub_date": None,
            "gross_margin": None,
            "revenue_yi": None,
            "revenue_yoy": None,
            "net_profit_yoy": None,
            "total_mv_yi": total_mv_yi,
            "float_mv_yi": float_mv_yi,
            "is_st": is_st,
            "trade_date": trade_date,
            "quote_at": quote_at,
            "fetched_at": _shanghai_stamp(self._now()),
            "source": "tencent",
        }

    def _quote_view(self, quote: dict, *, stale: bool = False) -> dict:
        # 返回副本而非改写缓存：历史价仍可查看，逆序或过期报价不能用于触发。
        view = dict(quote)
        # 东财批量与详情接口沿用 0 表示尚无开盘记录，仅在对外视图保留该标记。
        if view.pop("_zero_open", False):
            view["open"] = 0.0
        code = quote["code"]
        stamp = quote.get("quote_at")
        view["stale_quote"] = stale or bool(quote.get("stale_quote"))
        view.setdefault("raw_tradable", bool(quote.get("tradable", False)))
        if view["stale_quote"] or stamp is None or ("fetched_at" in quote and stamp > quote["fetched_at"]):
            view["tradable"] = False
            view["open_tradable"] = None
            return view
        with self._quote_lock:
            prev_stamp = self._quote_times.get(code)
            prev_src = self._quote_sources.get(code)
            cur_src = str(quote.get("source") or "")
            # 收盘后腾讯批量快照使用网关批次时钟（约 16:14），东财使用交易所结算时钟（深市 15:34 / 沪市 16:11）；
            # 同交易日 15:05 收盘后跨源恢复不得误判为盘口时间倒序，同源、跨日或盘中倒序仍严格拦截。
            same_settled_close = (
                prev_stamp is not None
                and bool(cur_src)
                and bool(prev_src)
                and cur_src != prev_src
                and len(stamp) >= 19
                and len(prev_stamp) >= 19
                and stamp[:10] == prev_stamp[:10]
                and stamp[11:] >= "15:05:00"
                and prev_stamp[11:] >= "15:05:00"
            )
            if prev_stamp is not None and stamp < prev_stamp and not same_settled_close:
                view["tradable"] = False
                view["open_tradable"] = None
                view["out_of_order"] = True
            elif prev_stamp is None or stamp >= prev_stamp:
                self._quote_times[code] = stamp
                self._quote_sources[code] = cur_src
        return view

    def _fetch_quote_chunk(self, chunk: list[str]) -> dict[str, dict]:
        with self._cache.pending_writes(f"q:{c}" for c in chunk) as versions:
            return self._fetch_quote_sources(chunk, versions)

    def _fetch_quote_sources(self, chunk: list[str], versions: dict[str, int]) -> dict[str, dict]:
        chunk_out: dict[str, dict] = {}
        try:
            secids = ",".join(_to_em_secid(c) for c in chunk)
            em_url = (
                "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
                f"&secids={secids}"
                "&fields=f12,f13,f14,f2,f3,f4,f5,f6,f8,f9,f10,f15,f16,f17,f18,f20,f21,f23,f24,f25,f37,f100,f109,f115,f124"
            )
            diff = _list_node(_dict_node(self._get_em_json(em_url, timeout=5.5), "data"), "diff")
            by_secid = {_to_em_secid(c): c for c in chunk}
            for r in diff:
                c6 = str(r.get("f12", "")).strip()
                mkt = r.get("f13")
                canon = by_secid.get(f"{mkt}.{c6}")
                if canon is None:
                    continue
                name = str(r.get("f14", "")).strip()
                prev_c = _num(r.get("f18"))
                total_mv = _num(r.get("f20"))
                float_mv = _num(r.get("f21"))
                pe_ttm = _num(r.get("f115"))
                pe_dyn = _num(r.get("f9"))
                quote_at = _em_quote_stamp(r.get("f124"))
                if quote_at is None:
                    continue
                t_date = quote_at[:10]
                is_st = "ST" in name.upper() or "退" in name
                lim_dn, lim_up = calc_price_limits(canon, prev_c, is_st=is_st, day=t_date)
                prices = _parse_quote_fields(
                    r.get("f2"), prev_c, r.get("f15"), r.get("f16"), lim_dn, lim_up,
                    raw_open=r.get("f17"), quote_at=quote_at, raw_volume=r.get("f5"), preserve_zero_open=True,
                )
                if prices["price"] is None and not prices["corrupt_quote"]:
                    continue
                ind_raw = r.get("f100")
                parsed = {
                    "code": canon,
                    "name": name,
                    "board": board_name(canon),
                    "industry": str(ind_raw).strip() if ind_raw not in (None, "", "-") else "—",
                    **prices,
                    "prev_close": prev_c,
                    "change": _num(r.get("f4")),
                    "pct_change": _num_or(r.get("f3"), 0.0),
                    "chg_5d": _num(r.get("f109")),
                    "chg_60d": _num(r.get("f24")),
                    "ytd_chg": _num(r.get("f25")),
                    "amount_yuan": _num(r.get("f6")),
                    "turnover_rate": _num(r.get("f8")),
                    "volume_ratio": _num(r.get("f10")),
                    "limit_up": lim_up,
                    "limit_down": lim_dn,
                    "pe_dynamic": pe_dyn if pe_dyn is not None else pe_ttm,
                    "pb": _num(r.get("f23")),
                    **_snapshot_roe(r.get("f37")),
                    "gross_margin": None,
                    "revenue_yi": None,
                    "revenue_yoy": None,
                    "net_profit_yoy": None,
                    "total_mv_yi": round(total_mv / 1e8, 2) if total_mv is not None else None,
                    "float_mv_yi": round(float_mv / 1e8, 2) if float_mv is not None else None,
                    "is_st": is_st,
                    "trade_date": t_date,
                    "quote_at": quote_at,
                    "fetched_at": _shanghai_stamp(self._now()),
                    "source": "eastmoney",
                }
                key = f"q:{canon}"
                self._cache.set_if_gen(key, parsed, ttl=4.0, expected_gen=versions[key], stale_ttl=30.0)
                chunk_out[canon] = parsed
        except MarketDataError:
            return self._fetch_tencent_chunk(chunk, versions=versions)
        missing = [c for c in chunk if c not in chunk_out]
        if missing:
            try:
                chunk_out.update(self._fetch_tencent_chunk(missing, versions=versions))
            except MarketDataError:
                if not chunk_out:
                    raise
                # 一个分支失败只标记它缺报的代码，其他代码仍有可用的主源证据。
        return chunk_out

    def _fetch_tencent_chunk(self, chunk: list[str], *, versions: dict[str, int] | None = None) -> dict[str, dict]:
        # 主源请求期间如已发生驱逐，切换到备用源时仍须使用原批次的代次。
        guard = nullcontext(versions) if versions is not None else self._cache.pending_writes(f"q:{c}" for c in chunk)
        with guard as generations:
            quotes = self._load_tencent_quotes(chunk)
            for canon, parsed in quotes.items():
                key = f"q:{canon}"
                self._cache.set_if_gen(key, parsed, ttl=4.0, expected_gen=generations[key], stale_ttl=30.0)
            return quotes

    def _load_tencent_quotes(self, chunk: list[str]) -> dict[str, dict]:
        chunk_out: dict[str, dict] = {}
        q_str = ",".join(_to_qq_symbol(c) for c in chunk)
        raw = self._http_get(f"https://qt.gtimg.cn/q={q_str}", timeout=6.0)
        text = raw.decode("gbk", errors="replace")
        by_qq = {_to_qq_symbol(c): c for c in chunk}
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("v_") or '="' not in line:
                continue
            head, rest = line.split('="', 1)
            qq_sym = head[2:]
            body = rest.rsplit('"', 1)[0]
            canon = by_qq.get(qq_sym)
            if canon is None:
                continue
            parsed = self._parse_qq_line(canon, body, is_index=False)
            if parsed is not None:
                chunk_out[canon] = parsed
        if chunk_out:
            self._enrich_items_meta(list(chunk_out.values()), fetch_funda=self._enable_datacenter_funda)
        return chunk_out

    def cached_quotes(self, codes):
        # 未授权查询的个人标的不得触发后台刷新。
        result = {}
        for code in codes:
            state, row = self._cache.inspect(f"q:{code}")
            if state=="fresh":
                result[code]=self._quote_view(row)
        return result

    def invalidate_research_caches(self) -> None:
        """历史研究库原子切换发布后清理进程内 PIT 回退快照、基本面与指数成分派生缓存。"""
        with _RESEARCH_FALLBACK_LOCK:
            _RESEARCH_PIT_CACHE.clear()
        self._funda_cache.delete_prefixes(("funda:",))
        self._cache.delete_prefixes(("cons:", "pool:"))

    def batch_quotes(self, codes: list[str]) -> dict[str, dict]:
        """批量查询多只 A 股实时盘口（支持 SWR 零阻塞返回与分批 Singleflight 合并）。"""
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in codes:
            sym = normalize_symbol(raw)
            if sym not in seen:
                seen.add(sym)
                normalized.append(sym)
        if not normalized:
            return {}
        results: dict[str, dict] = {}
        stale_syms: list[str] = []
        missing: list[str] = []
        for sym in normalized:
            state, cached = self._cache.inspect(f"q:{sym}")
            if state == "fresh":
                results[sym] = self._quote_view(cached)
            elif state == "stale":
                results[sym] = self._quote_view(cached, stale=True)
                stale_syms.append(sym)
            else:
                missing.append(sym)

        for i in range(0, len(stale_syms), 55):
            st_chunk = stale_syms[i : i + 55]
            self._cache.refresh_async(f"bq:{','.join(st_chunk)}", lambda ch=st_chunk: self._fetch_quote_chunk(ch))

        if not missing:
            return results

        chunks = [missing[i : i + 55] for i in range(0, len(missing), 55)]
        def fetch(chunk, *, executor=None):
            return self._cache.singleflight(f"bq:{','.join(chunk)}", lambda: self._fetch_quote_chunk(chunk),
                                            executor=executor)

        failure = None
        if _IO_EXECUTOR.in_worker():
            for ch in chunks:
                try:
                    fetched = fetch(ch)
                except MarketDataError as exc:
                    failure = exc
                    continue
                for canon, parsed in fetched.items():
                    results[canon] = self._quote_view(parsed)
        else:
            tail_futs = [fetch(ch, executor=_IO_EXECUTOR) for ch in chunks[1:]]
            for future in [None, *tail_futs]:
                try:
                    fetched = fetch(chunks[0]) if future is None else future.result()
                except MarketDataError as exc:
                    failure = exc
                    continue
                for canon, parsed in fetched.items():
                    results[canon] = self._quote_view(parsed)
        if failure is not None and not results:
            raise failure
        return results

    def _parse_qq_raw_map(self, raw: bytes) -> dict[str, str]:
        text = raw.decode("gbk", errors="replace")
        out: dict[str, str] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("v_") or '="' not in line:
                continue
            head, rest = line.split('="', 1)
            out[head[2:]] = rest.rsplit('"', 1)[0]
        return out

    def _fetch_qq_sectors(self) -> tuple[list[dict], list[dict]]:
        syms: list[str] = []
        syms.extend(row[2] for row in _QQ_SECTOR_PROXIES)
        try:
            raw = self._http_get(f"https://qt.gtimg.cn/q={','.join(syms)}", timeout=5.5)
        except MarketDataError:
            return [], []
        return _build_qq_sectors(self._parse_qq_raw_map(raw))

    def _fetch_qq_overview_bundle(self) -> tuple[list[dict], float, str | None, list[dict], list[dict]]:
        """东财熔断期内单次请求拉取腾讯四大核心指数 + 行业 ETF。"""
        syms = [item[2] for item in CORE_INDICES]
        syms.extend(row[2] for row in _QQ_SECTOR_PROXIES)
        raw = self._http_get(f"https://qt.gtimg.cn/q={','.join(syms)}", timeout=5.5)
        qq_lines = self._parse_qq_raw_map(raw)

        indices: list[dict] = []
        total_turnover_yi = 0.0
        trade_date: str | None = None
        for canon, _, qq_sym, _ in CORE_INDICES:
            body = qq_lines.get(qq_sym)
            if body is None:
                continue
            parsed = self._parse_qq_line(canon, body, is_index=True)
            if parsed is not None:
                trade_date = parsed["trade_date"]
                if canon in ("sh.000001", "sz.399001") and parsed["turnover_yi"] is not None:
                    total_turnover_yi += parsed["turnover_yi"]
                indices.append(parsed)

        leading_sectors, lagging_sectors = _build_qq_sectors(qq_lines)
        return indices, total_turnover_yi, trade_date, leading_sectors, lagging_sectors

    def _load_overview(self) -> dict:
        indices: list[dict] = []
        counts = {}
        invalid_counts = False
        total_turnover_yi = 0.0
        trade_date: str | None = None

        if self._is_em_in_cooldown():
            indices, total_turnover_yi, trade_date, leading_sectors, lagging_sectors = self._fetch_qq_overview_bundle()
        else:
            def _fetch_sectors() -> tuple[list[dict], list[dict]]:
                try:
                    # 一次拉取全部一级行业（按涨跌幅降序），前 6 为领涨行业，末 4 逆序为领跌行业
                    sectors_url = _EM_SECTORS_URL.format(size=128)
                    captured_at = self._time()
                    data_node = _dict_node(self._get_em_json(sectors_url, timeout=5.0), "data")
                    rows = _list_node(data_node, "diff")
                    valid = [r for r in rows if isinstance(r, dict) and _num(r.get("f3")) is not None]
                    ordered = valid if valid else [r for r in rows if isinstance(r, dict)]
                    leading = [_fmt_sector(r) for r in ordered[:6]]
                    lagging = [_fmt_sector(r) for r in reversed(ordered[-4:])] if ordered else []
                    if leading or lagging:
                        reusable = _extract_reusable_em_sectors(data_node, rows)
                        if reusable is not None:
                            rem_ttl = _EM_SECTOR_REUSE_TTL - max(0.0, self._time() - captured_at)
                            if rem_ttl > 0.0:
                                self._cache.set(
                                    _EM_SECTOR_REUSE_KEY,
                                    (captured_at, reusable),
                                    rem_ttl,
                                    should_replace=lambda prev: captured_at > prev[0],
                                )
                        return leading, lagging
                except MarketDataError:
                    pass
                return self._fetch_qq_sectors()

            sec_fut = _submit_io(_fetch_sectors)

            try:
                try:
                    idx_url = (
                        "https://push2.eastmoney.com/api/qt/ulist.np/get?"
                        "fltt=2&secids=1.000001,0.399001,0.399006,1.000688"
                        "&fields=f12,f13,f14,f2,f3,f4,f6,f104,f105,f106,f124"
                    )
                    data = self._get_em_json(idx_url, timeout=5.5)
                    diff = _list_node(_dict_node(data, "data"), "diff")
                    code_map = {"000001": "sh.000001", "399001": "sz.399001", "399006": "sz.399006", "000688": "sh.000688"}
                    for row in diff:
                        c6 = str(row.get("f12", ""))
                        canon = code_map.get(c6)
                        if canon is None:
                            continue
                        amt = _num(row.get("f6"))
                        amt_yi = round(amt / 1e8, 2) if amt is not None else 0.0
                        if c6 in ("000001", "399001"):
                            values = [_num(row.get(key)) for key in ("f104", "f105", "f106")]
                            stamp = _num(row.get("f124"))
                            if (c6 in counts or not stamp or stamp <= 1_000_000_000
                                    or any(v is None or v < 0 or not v.is_integer() for v in values)
                                    or not sum(values)):
                                invalid_counts = True
                            else:
                                counts[c6] = (datetime.fromtimestamp(stamp, SHANGHAI).date().isoformat(), values)
                            total_turnover_yi += amt_yi
                        ts = _num(row.get("f124"))
                        if ts is not None and ts > 1_000_000_000:
                            trade_date = datetime.fromtimestamp(ts, SHANGHAI).date().isoformat()
                        indices.append(
                            {
                                "code": canon,
                                "name": str(row.get("f14", canon)),
                                "price": _num(row.get("f2")),
                                "change": _num(row.get("f4")),
                                "pct_change": _num(row.get("f3")),
                                "turnover_yi": amt_yi,
                            }
                        )
                except MarketDataError:
                    # 东财异常时回退腾讯四大指数实时报价
                    q_str = ",".join(item[2] for item in CORE_INDICES)
                    raw = self._http_get(f"https://qt.gtimg.cn/q={q_str}", timeout=5.5)
                    qq_lines = self._parse_qq_raw_map(raw)
                    for canon, _, qq_sym, _ in CORE_INDICES:
                        body = qq_lines.get(qq_sym)
                        if body is None:
                            continue
                        parsed = self._parse_qq_line(canon, body, is_index=True)
                        if parsed is not None:
                            trade_date = parsed["trade_date"]
                            if canon in ("sh.000001", "sz.399001") and parsed["turnover_yi"] is not None:
                                total_turnover_yi += parsed["turnover_yi"]
                            indices.append(parsed)

                leading_sectors, lagging_sectors = sec_fut.result()
            except BaseException:
                sec_fut.cancel()
                raise

        pcts = [float(i["pct_change"]) for i in indices if i.get("pct_change") is not None]
        avg_pct = (sum(pcts) / len(pcts)) if pcts else 0.0
        # 两市都返回同日完整家数才可计算广度，保留每个分项的合法零值。
        available = (not invalid_counts and len(counts) == 2
                     and all(day == trade_date for day, _ in counts.values()))
        if available:
            up_count, down_count, flat_count = (int(sum(col)) for col in zip(*(v for _, v in counts.values())))
            temp_score, temp_label = _temperature_summary(up_count, down_count, avg_pct)
            action_hint, pos_cap_pct = _temperature_guidance(temp_score)
            up_ratio = round(up_count / (up_count + down_count + flat_count) * 100, 1)
        else:
            up_count = down_count = flat_count = up_ratio = temp_score = pos_cap_pct = None
            temp_label = "数据暂缺"
            action_hint = "沪深涨跌家数不全，暂不计算温度和参考仓位"
        sess = session_info(self._now(), latest_trade_date=trade_date)
        return {
            "trade_date": trade_date if trade_date is not None else sess["today"],
            "session": sess,
            "indices": indices,
            "breadth": {
                "up_count": up_count,
                "down_count": down_count,
                "flat_count": flat_count,
                "available": available,
                "up_ratio_pct": up_ratio,
                "total_turnover_yi": round(total_turnover_yi, 1),
                "temperature": temp_score,
                "temperature_label": temp_label,
                "action_hint": action_hint,
                "suggested_pos_cap_pct": pos_cap_pct,
            },
            "leading_sectors": leading_sectors,
            "lagging_sectors": lagging_sectors,
        }

    @staticmethod
    def _clone_overview(ov: dict) -> dict:
        out = dict(ov)
        if isinstance(ov.get("session"), dict):
            out["session"] = dict(ov["session"])
        if isinstance(ov.get("breadth"), dict):
            out["breadth"] = dict(ov["breadth"])
        for list_key in ("indices", "leading_sectors", "lagging_sectors"):
            seq = ov.get(list_key)
            if isinstance(seq, list):
                out[list_key] = [dict(item) if isinstance(item, dict) else item for item in seq]
        return out

    @staticmethod
    def _clone_chart(chart: dict) -> dict:
        out = dict(chart)
        if isinstance(chart.get("bars"), list):
            out["bars"] = [dict(b) for b in chart["bars"]]
        if isinstance(chart.get("points"), list):
            out["points"] = [dict(p) for p in chart["points"]]
        return out

    def market_overview(self) -> dict:
        """获取四大核心指数、两市成交额与涨跌家数温度、领涨与领跌一级行业（并行 1-RTT + SWR 缓存）。"""
        ov = self._cache.get_or_load(
            "overview",
            self._load_overview,
            fresh_ttl=8.0,
            stale_ttl=60.0,
            ttl_resolver=lambda ov: (8.0, 60.0) if ov["session"]["is_trading_hours"] else (45.0, 300.0),
        )
        return self._clone_overview(ov)

    def search_stocks(self, query: str, limit: int = 12) -> list[dict]:
        """支持 6 位代码、中文简称或拼音首字母检索全 A 股票。"""
        q = query.strip()
        if not q:
            return []
        cache_key = f"search:{q.lower()}:{limit}"

        def _load() -> list[dict]:
            items: list[dict] = []
            seen: set[str] = set()
            try:
                url = f"https://searchapi.eastmoney.com/api/suggest/get?input={quote(q)}&type=14&count={max(limit * 2, 16)}"
                data = self._get_em_json(url, timeout=5.0)
                rows = _list_node(_dict_node(data, "QuotationCodeTable"), "Data")
                for r in rows:
                    c6 = str(r.get("Code", "")).strip()
                    mkt = str(r.get("MktNum", ""))
                    sec_type = str(r.get("SecurityTypeName", ""))
                    classify = str(r.get("Classify", ""))
                    if not BARE_RE.fullmatch(c6):
                        continue
                    if classify == "NEEQ" or "三板" in sec_type or "B" in sec_type or "债" in sec_type:
                        continue
                    is_etf_hit = "ETF" in sec_type.upper() or classify == "Fund"
                    if "基金" in sec_type and not is_etf_hit:
                        continue
                    if mkt == "1" and c6.startswith("6"):
                        canon = f"sh.{c6}"
                    elif mkt == "0" and c6.startswith(("0", "3")):
                        canon = f"sz.{c6}"
                    elif mkt == "1" and c6.startswith(("51", "56", "58")) and is_etf_hit:
                        canon = f"sh.{c6}"
                    elif mkt == "0" and c6.startswith(("15", "16")) and is_etf_hit:
                        canon = f"sz.{c6}"
                    elif c6.startswith(("4", "8", "9")) and "北" in sec_type:
                        canon = f"bj.{c6}"
                    else:
                        continue
                    if canon in seen:
                        continue
                    seen.add(canon)
                    items.append(
                        {
                            "code": canon,
                            "name": str(r.get("Name", "")).strip(),
                            "pinyin": str(r.get("PinYin", "")).strip(),
                            "board": board_name(canon),
                        }
                    )
                    if len(items) >= limit:
                        break
            except MarketDataError:
                raw = self._http_get(f"https://smartbox.gtimg.cn/s3/?v=2&q={quote(q)}&t=gp", timeout=5.0)
                text = raw.decode("utf-8", errors="replace")
                if '="' in text:
                    body = text.split('="', 1)[1].rsplit('"', 1)[0]
                    for entry in body.split("^"):
                        seg = entry.split("~")
                        if len(seg) < 5:
                            continue
                        mkt, c6, raw_name, py, kind = seg[0], seg[1], seg[2], seg[3], seg[4]
                        canon_cand = f"{mkt}.{c6}"
                        if mkt not in ("sh", "sz", "bj") or not BARE_RE.fullmatch(c6):
                            continue
                        if not kind.startswith("GP") and not (kind.startswith(("JJ", "ETF")) and is_etf_code(canon_cand)):
                            continue
                        canon = canon_cand
                        if canon in seen:
                            continue
                        try:
                            decoded_name = raw_name.encode("utf-8").decode("unicode_escape") if "\\u" in raw_name else raw_name
                        except UnicodeDecodeError:
                            decoded_name = raw_name
                        seen.add(canon)
                        items.append({"code": canon, "name": decoded_name, "pinyin": py.upper(), "board": board_name(canon)})
                        if len(items) >= limit:
                            break
            return items

        res = self._cache.get_or_load(cache_key, _load, fresh_ttl=300.0, stale_ttl=1800.0)
        return [dict(x) for x in res]

    def _fetch_funda_chunk(self, chunk: list[str]) -> dict[str, dict]:
        if not chunk:
            return {}
        in_list = ",".join(f'"{_to_em_secucode(c)}"' for c in chunk)
        filter_expr = f'(SECUCODE in ({in_list}))(ISNEW="1")'
        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get?"
            "reportName=RPT_LICO_FN_CPD"
            "&columns=SECUCODE,WEIGHTAVG_ROE,XSMLL,MGJYXJJE,YSTZ,SJLTZ,BOARD_NAME,REPORTDATE,NOTICE_DATE,UPDATE_DATE"
            f"&filter={quote(filter_expr, safe='()=')}"
            f"&pageSize={max(80, len(chunk) + 10)}"
        )
        as_of_day = self._now().strftime("%Y-%m-%d")
        allow_pit_fb = self._uses_default_http or self._research_fallback_target is not None
        pit_funda_map = _load_research_pit_snapshot(as_of_day, self._research_fallback_target)[0] if allow_pit_fb else {}
        try:
            payload = self._get_json(url, timeout=5.5)
        except MarketDataError:
            if not pit_funda_map:
                return {}
            fb_out: dict[str, dict] = {}
            for canon in chunk:
                pit_rec = pit_funda_map.get(canon)
                if pit_rec:
                    fb_out[canon] = dict(pit_rec)
                    self._funda_cache.set(f"funda:{canon}:{as_of_day}", dict(pit_rec), ttl=900.0, stale_ttl=3600.0)
            return fb_out
        rows = _list_node(_dict_node(payload, "result"), "data")
        out: dict[str, dict] = {}
        best_sort_key: dict[str, tuple[str, str]] = {}
        future_only_industry: dict[str, str] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            canon = _from_em_secucode(r.get("SECUCODE", ""))
            if canon is None:
                continue
            raw_b = r.get("BOARD_NAME")
            stat_date = _first_iso_date(r, "REPORTDATE")
            pub_date = _first_iso_date(r, "NOTICE_DATE", "UPDATE_DATE")
            pit_rec = pit_funda_map.get(canon) if pit_funda_map else None
            ind_val = str(raw_b).strip() if raw_b not in (None, "", "-") else (pit_rec.get("industry") if pit_rec else None)
            # 严禁未来披露日（pub_date > as_of_day）或披露早于报告期的异常财报污染当日在线评分与缓存
            if pub_date is not None and (pub_date > as_of_day or (stat_date is not None and pub_date < stat_date)):
                if ind_val and canon not in future_only_industry:
                    future_only_industry[canon] = ind_val
                continue
            if stat_date is not None and stat_date > as_of_day:
                if ind_val and canon not in future_only_industry:
                    future_only_industry[canon] = ind_val
                continue
            sort_k = (stat_date or "", pub_date or "")
            if canon in best_sort_key and sort_k < best_sort_key[canon]:
                continue
            roe_val = _num(r.get("WEIGHTAVG_ROE"))
            gp_val = _num(r.get("XSMLL"))
            ocf_ps = _num(r.get("MGJYXJJE"))
            cfo_or = _num(r.get("CFO_TO_OR")) if "CFO_TO_OR" in r else None
            if cfo_or is None and pit_rec and pit_rec.get("fin_stat_date") == stat_date:
                cfo_or = pit_rec.get("cfo_to_or")
            # 保留 REPORTDATE 元数据供上层披露日核对；当 WEIGHTAVG_ROE 缺失回退隐含/快照 ROE 时，合并层标记 roe_undated=True 防止误年化。
            rec = {
                "industry": ind_val,
                "fin_stat_date": stat_date,
                "fin_pub_date": pub_date,
                "roe": roe_val,
                "gross_margin": gp_val,
                "gp_margin": gp_val,
                "ocf_per_share": ocf_ps,
                "cfo_to_or": cfo_or,
                "revenue_yoy": _num(r.get("YSTZ")),
                "net_profit_yoy": _num(r.get("SJLTZ")),
            }
            best_sort_key[canon] = sort_k
            out[canon] = dict(rec)
            self._funda_cache.set(f"funda:{canon}:{as_of_day}", dict(rec), ttl=21600.0, stale_ttl=86400.0)
        for canon in chunk:
            if canon not in out:
                pit_rec = pit_funda_map.get(canon) if pit_funda_map else None
                if pit_rec:
                    merged_pit = dict(pit_rec)
                    if not merged_pit.get("industry") and canon in future_only_industry:
                        merged_pit["industry"] = future_only_industry[canon]
                    out[canon] = merged_pit
                    self._funda_cache.set(f"funda:{canon}:{as_of_day}", dict(merged_pit), ttl=900.0, stale_ttl=3600.0)
                else:
                    empty_rec = {"industry": future_only_industry[canon]} if canon in future_only_industry else {}
                    if empty_rec:
                        out[canon] = dict(empty_rec)
                    self._funda_cache.set(f"funda:{canon}:{as_of_day}", dict(empty_rec), ttl=3600.0, stale_ttl=7200.0)
        return out

    def batch_fundamentals(self, codes: list[str]) -> dict[str, dict]:
        """从东财数据中心批量拉取所属行业与核心盈利/增速指标（按当日可见截止日隔离缓存，独立于 push2 熔断）。"""
        if not self._enable_datacenter_funda:
            return {}
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in codes:
            sym = normalize_symbol(raw)
            if sym not in seen:
                seen.add(sym)
                normalized.append(sym)
        if not normalized:
            return {}

        as_of_day = self._now().strftime("%Y-%m-%d")
        results: dict[str, dict] = {}
        missing: list[str] = []
        for sym in normalized:
            state, cached = self._funda_cache.inspect(f"funda:{sym}:{as_of_day}")
            if state in ("fresh", "stale"):
                assert isinstance(cached, dict)
                results[sym] = dict(cached)
            else:
                missing.append(sym)
        if not missing:
            return results

        chunks = [missing[i : i + 80] for i in range(0, len(missing), 80)]
        if len(chunks) == 1:
            results.update(self._fetch_funda_chunk(chunks[0]))
            return results

        futs = [_submit_io(self._fetch_funda_chunk, ch) for ch in chunks[1:]]
        try:
            results.update(self._fetch_funda_chunk(chunks[0]))
            for fut in futs:
                results.update(fut.result())
        except BaseException:
            for fut in futs:
                fut.cancel()
            raise
        return results

    def _enrich_items_meta(self, items: list[dict], *, fetch_funda: bool = True) -> None:
        if not items:
            return
        for item in items:
            canon = item.get("code")
            if not canon:
                continue
            ret_hit = self._ret_cache.get(f"ret:{canon}")
            if isinstance(ret_hit, dict):
                if item.get("chg_5d") is None and ret_hit.get("chg_5d") is not None:
                    item["chg_5d"] = ret_hit["chg_5d"]
                if item.get("chg_60d") is None and ret_hit.get("chg_60d") is not None:
                    item["chg_60d"] = ret_hit["chg_60d"]

        if not (fetch_funda and self._enable_datacenter_funda):
            return
        need_codes = [
            str(it["code"])
            for it in items
            if it.get("code")
            and (
                it.get("industry") in (None, "", "—")
                or any(it.get(k) is None for k in _FUNDA_FIELDS)
            )
        ]
        if not need_codes:
            return
        as_of_day = self._now().strftime("%Y-%m-%d")
        funda_map = self.batch_fundamentals(need_codes)
        for item in items:
            funda = funda_map.get(str(item.get("code", "")))
            if not funda:
                continue
            if item.get("industry") in (None, "", "—") and funda.get("industry"):
                item["industry"] = funda["industry"]
            f_pub = str(funda.get("fin_pub_date") or "").strip() or None
            it_td = str(item.get("trade_date") or "").strip()
            eff_cutoff = as_of_day
            if len(it_td) == 10 and it_td < as_of_day:
                try:
                    if (date.fromisoformat(as_of_day) - date.fromisoformat(it_td)).days > 12:
                        eff_cutoff = it_td
                except ValueError:
                    pass
            if f_pub is not None:
                if f_pub > eff_cutoff:
                    continue
                # 详情快照中的增速、毛利率没有披露日，不能填补这份财报的空项。
                for key in (*_FUNDA_FIELDS, *_FUNDA_EXTRA_FIELDS):
                    if key != "roe":
                        item[key] = funda.get(key)
                if funda.get("roe") is not None:
                    item["roe"] = funda["roe"]
                    item.pop("roe_undated", None)
                elif item.get("roe") is not None:
                    item["roe_undated"] = True
            elif item.get("fin_pub_date") is None:
                has_any_metric = False
                for key in (*_FUNDA_FIELDS, *_FUNDA_EXTRA_FIELDS):
                    if item.get(key) is None and funda.get(key) is not None:
                        item[key] = funda[key]
                        has_any_metric = True
                if has_any_metric and item.get("roe") is not None:
                    item["roe_undated"] = True

    def cached_day_chart(self, code: str, limit: int = 160) -> dict | None:
        canon = normalize_symbol(code)
        state, cached = self._cache.inspect(f"chart:{canon}:day:{limit}")
        if state in ("fresh", "stale"):
            assert isinstance(cached, dict)
            return self._clone_chart(cached)
        return None

    def _current_events(self, canon: str, day: str) -> dict | None:
        key = f"events:{canon}"
        state, cached = self._funda_cache.inspect(key)
        if state == "miss":
            return None
        # 事件会参与止损判断，过期、跨日、旧版缺少子源证据都必须同步重查。
        if (state != "fresh" or cached.get("updated_date") != day or "_all_ok" not in cached
                or "sources" not in cached or any(f"_{k}_ok" not in cached or k not in cached["sources"]
                                                  for k in _EVENT_SOURCES)):
            self._funda_cache.delete(key)
            return None
        return cached

    def cached_stock_events(self, code: str, *, require_bonus_only: bool = False) -> dict | None:
        canon = normalize_symbol(code)
        day = self._now().date().isoformat()
        if is_etf_code(canon) or not self._enable_datacenter_funda:
            return empty_stock_events(canon, day, fetch_status="not_applicable")
        cached = self._current_events(canon, day)
        if cached is None:
            return None
        if not cached["_bonus_ok"]:
            self._funda_cache.delete(f"events:{canon}")
            return None
        if require_bonus_only or cached["_all_ok"]:
            return _clone_stock_events(cached)
        return None

    def stock_detail(self, code: str) -> dict:
        """获取单只 A 股实时报价、涨跌停价与核心估值/财务增长指标。"""
        canon = normalize_symbol(code)

        def _load() -> dict:
            try:
                secid = _to_em_secid(canon)
                url = (
                    "https://push2.eastmoney.com/api/qt/stock/get?fltt=2&invt=2"
                    f"&secid={secid}"
                    "&fields=f43,f44,f45,f46,f47,f48,f50,f51,f52,f57,f58,f60,f86,"
                    "f116,f117,f127,f162,f167,f168,f169,f170,f173,f183,f184,f185,f186"
                )
                d = (self._get_em_json(url, timeout=5.5)).get("data")
                if not isinstance(d, dict) or not d.get("f58"):
                    raise MarketDataError(f"未查到股票 {canon} 的实时行情")
                name = str(d["f58"]).strip()
                prev_close = _num(d.get("f60"))
                amt = _num(d.get("f48"))
                total_mv = _num(d.get("f116"))
                float_mv = _num(d.get("f117"))
                rev = _num(d.get("f183"))
                quote_at = _em_quote_stamp(d.get("f86"))
                if quote_at is None:
                    raise MarketDataError("东财详情缺少行情时点")
                trade_date = quote_at[:10]
                is_st = "ST" in name.upper() or "退" in name
                lim_dn, lim_up = _quote_limits(canon, prev_close, is_st, trade_date, _num(d.get("f52")), _num(d.get("f51")))
                prices = _parse_quote_fields(
                    d.get("f43"), prev_close, d.get("f44"), d.get("f45"), lim_dn, lim_up,
                    raw_open=d.get("f46"), quote_at=quote_at, raw_volume=d.get("f47"), preserve_zero_open=True,
                )
                raw_ind = d.get("f127")
                return {
                    "code": canon,
                    "name": name,
                    "board": board_name(canon),
                    "industry": str(raw_ind).strip() if raw_ind not in (None, "", "-") else "—",
                    "quote_at": quote_at,
                    "fetched_at": _shanghai_stamp(self._now()),
                    "source": "eastmoney",
                    **prices,
                    "prev_close": prev_close,
                    "change": _num(d.get("f169")),
                    "pct_change": _num(d.get("f170")),
                    "amount_yuan": amt,
                    "turnover_rate": _num(d.get("f168")),
                    "volume_ratio": _num(d.get("f50")),
                    "limit_up": lim_up,
                    "limit_down": lim_dn,
                    "pe_dynamic": _num(d.get("f162")),
                    "pb": _num(d.get("f167")),
                    **_snapshot_roe(d.get("f173")),
                    "gross_margin": _num(d.get("f186")),
                    "revenue_yi": round(rev / 1e8, 2) if rev is not None else None,
                    "revenue_yoy": _num(d.get("f184")),
                    "net_profit_yoy": _num(d.get("f185")),
                    "total_mv_yi": round(total_mv / 1e8, 2) if total_mv is not None else None,
                    "float_mv_yi": round(float_mv / 1e8, 2) if float_mv is not None else None,
                    "is_st": is_st,
                    "trade_date": trade_date,
                }
            except MarketDataError:
                batch = self.batch_quotes([canon])
                if canon not in batch:
                    raise MarketDataError(f"无法获取 {canon} 的实时行情，请检查代码是否正确")
                return dict(batch[canon])

        def _load_and_enrich() -> dict:
            detail = _load()
            self._enrich_items_meta([detail], fetch_funda=self._enable_datacenter_funda)
            return detail

        key = f"detail:{canon}"
        res, is_stale = self._cache.get_or_load_with_state(key, _load_and_enrich, fresh_ttl=5.0, stale_ttl=45.0)
        return self._quote_view(res, stale=is_stale)

    def _fetch_raw_kline(
        self, canon: str, period: str, limit: int, *, is_index: bool = False, unadjusted: bool = False,
        ret_epoch: int | None = None,
    ) -> list[dict]:
        klt_map = {"day": "101", "week": "102", "month": "103"}
        if period not in klt_map:
            raise ValueError("K 线周期须为 intraday、day、week 或 month")
        basis = "index_close" if is_index else "raw" if unadjusted else "qfq"
        cache_key = f"kline:{canon}:{period}:{limit}:{basis}"
        # 收益由多个日线窗口共享，须在日线入队前记录收益缓存自己的失效代次。
        if period != "day" or basis != "qfq":
            ret_epoch = None
        elif ret_epoch is None:
            ret_epoch = self._ret_cache.snapshot_epoch()

        def _fetch_bars() -> list[dict]:
            bars: list[dict] = []
            try:
                secid = _to_em_secid(canon, is_index=is_index)
                fqt = "1" if basis == "qfq" else "0"
                url = (
                    "https://push2his.eastmoney.com/api/qt/stock/kline/get?"
                    f"secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
                    "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
                    f"&klt={klt_map[period]}&fqt={fqt}&end=20500101&lmt={limit}"
                )
                d = _dict_node(self._get_em_json(url, timeout=6.5), "data")
                lines = _list_node(d, "klines")
                if not lines:
                    raise MarketDataError(f"未查到 {canon} 的 K 线记录")
                for row in lines:
                    seg = str(row).split(",")
                    if len(seg) < 11:
                        continue
                    open_p, close_p, high_p, low_p = _num(seg[1]), _num(seg[2]), _num(seg[3]), _num(seg[4])
                    if None in (open_p, close_p, high_p, low_p):
                        continue
                    bars.append(
                        {
                            "date": seg[0],
                            "open": open_p,
                            "close": close_p,
                            "high": high_p,
                            "low": low_p,
                            "volume": _num_or(seg[5], 0.0),
                            "amount": _num_or(seg[6], 0.0),
                            "amplitude": _num(seg[7]),
                            "pct_change": _num(seg[8]),
                            "change": _num(seg[9]),
                            "turnover_rate": _num(seg[10]),
                            "price_basis": basis,
                            "price_source": "eastmoney",
                        }
                    )
            except MarketDataError:
                qq_err: MarketDataError | None = None
                try:
                    qq_sym = _to_qq_symbol(canon)
                    adj = "qfq" if basis == "qfq" else ""
                    d = _dict_node(
                        self._get_qq_ifzq_json(f"appstock/app/fqkline/get?param={qq_sym},{period},,,{limit},{adj}", timeout=6.5),
                        "data",
                    )
                    node = _dict_node(d, qq_sym)
                    rows = _list_node(node, f"qfq{period}") if adj else []
                    returned_basis = basis
                    if not rows:
                        rows = _list_node(node, period)
                        returned_basis = "index_close" if is_index else "raw"
                    prev_c: float | None = None
                    for r in rows:
                        if len(r) < 6:
                            continue
                        open_p, close_p, high_p, low_p, vol = _num(r[1]), _num(r[2]), _num(r[3]), _num(r[4]), _num(r[5])
                        if None in (open_p, close_p, high_p, low_p):
                            continue
                        assert open_p is not None and close_p is not None and high_p is not None and low_p is not None
                        pct = ((close_p / prev_c - 1.0) * 100.0) if (prev_c is not None and prev_c > 0) else 0.0
                        chg = (close_p - prev_c) if prev_c is not None else 0.0
                        prev_c = close_p
                        bars.append(
                            {
                                "date": str(r[0]),
                                "open": open_p,
                                "close": close_p,
                                "high": high_p,
                                "low": low_p,
                                "volume": 0.0 if vol is None else vol,
                                "amount": 0.0,
                                "amplitude": round((high_p - low_p) / max(prev_c, 0.01) * 100.0, 2),
                                "pct_change": round(pct, 2),
                                "change": round(chg, 2),
                                "turnover_rate": None,
                                "price_basis": returned_basis,
                                "price_source": "tencent",
                            }
                        )
                except MarketDataError as exc_qq:
                    qq_err = exc_qq
                if not bars and period == "day" and not is_index and (
                    self._uses_default_http or self._research_fallback_target is not None
                ):
                    bars = self._load_research_day_kline_fallback(canon, limit, basis=basis)
                if not bars and qq_err is not None:
                    if self._uses_default_http and "HTTP 5" in str(qq_err):
                        raise MarketDataError(f"上游历史日K接口暂忙（{canon}），请稍后重试") from qq_err
                    raise qq_err
            if not bars:
                raise MarketDataError(f"未查到 {canon} 的历史 K 线")
            return bars

        def _load() -> list[dict]:
            if ret_epoch is None:
                return _fetch_bars()
            ret_key = f"ret:{canon}"
            # 图表正常刷新不撤销日线写权，显式驱逐图表由 _invalidate_returns 联动。
            with self._cache.pending_writes((cache_key,)) as sources, ExitStack() as writes:
                # 先锁行情再登记收益，已失效的日线不能撤销其他窗口正在使用的写权。
                returns = None
                with self._cache._lock:
                    if self._cache._pending_gen.get(cache_key) == sources[cache_key]:
                        returns = writes.enter_context(self._ret_cache.pending_writes((ret_key,), start_epoch=ret_epoch))
                bars = _fetch_bars()
                if returns is None:
                    return bars
                rets = _compute_bar_returns(bars)
                if rets:
                    with self._cache._lock:
                        if self._cache._pending_gen.get(cache_key) == sources[cache_key]:
                            self._ret_cache.set_since_epoch(
                                ret_key, rets, ttl=1800.0, start_epoch=ret_epoch,
                                expected_gen=returns[ret_key], stale_ttl=21600.0,
                            )
                return bars

        res = self._cache.get_or_load(cache_key, _load, fresh_ttl=15.0, stale_ttl=120.0)
        return [dict(b) for b in res]

    def _load_research_day_kline_fallback(self, canon: str, limit: int, *, basis: str) -> list[dict]:
        """当东财 push2his 与腾讯 ifzq 均限流或夜间 WAF 501 时，从就绪的 research.bars 无前视回退日 K。"""
        import db_backend
        import live_research
        import research_history

        with _RESEARCH_FALLBACK_LOCK:
            raw_target = self._research_fallback_target if self._research_fallback_target is not None else _RESEARCH_FALLBACK_TARGET
        if raw_target is None:
            return []
        res_target = (
            raw_target
            if db_backend.is_postgres_target(raw_target)
            else (Path(raw_target) if str(raw_target).endswith("research.sqlite3") else Path(str(raw_target)).with_name("research.sqlite3"))
        )
        try:
            if not live_research.has_research_store(res_target):
                return []
            info = live_research.status(res_target)
            if info.get("status") != "ready" or not info.get("revision"):
                return []
            with closing(research_history.open_research(res_target)) as rdb:
                rows_desc = rdb.execute(
                    """SELECT date, open, high, low, close, previous_close, adjusted_close,
                              amount, volume, turnover, tradable
                       FROM bars
                       WHERE code = ?
                       ORDER BY date DESC
                       LIMIT ?""",
                    (canon, max(int(limit), 1)),
                ).fetchall()
        except (*db_backend.OperationalError, OSError, ValueError):
            return []
        if not rows_desc:
            return []
        rows_asc = list(reversed(rows_desc))
        last_d = str(rows_asc[-1][0])
        try:
            if (self._now().date() - date.fromisoformat(last_d)).days > 14:
                return []
        except ValueError:
            return []

        last_cl = _num(rows_asc[-1][4])
        last_ac = _num(rows_asc[-1][6])
        if last_cl is None or last_cl <= 0.0:
            return []

        quote: dict | None = None
        if basis == "qfq":
            try:
                quote = self.batch_quotes([canon]).get(canon)
            except MarketDataError:
                quote = None

        q_day = str(quote.get("trade_date") or "") if isinstance(quote, dict) else ""
        q_usable = (
            isinstance(quote, dict)
            and not quote.get("corrupt_quote")
            and not quote.get("out_of_order")
            and _num(quote.get("price")) is not None
            and float(quote["price"]) > 0.0
        )
        append_live = basis == "qfq" and q_usable and q_day > last_d
        if basis == "qfq" and last_ac is not None and last_ac > 0.0:
            pc_live = _num(quote.get("prev_close")) if (append_live and isinstance(quote, dict)) else None
            k_qfq = (pc_live / last_ac) if (pc_live is not None and pc_live > 0.0) else (last_cl / last_ac)
        else:
            k_qfq = 1.0

        px_dec = 3 if is_etf_code(canon) else 2
        out: list[dict] = []
        prev_c: float | None = None
        for r in rows_asc:
            d_str = str(r[0])
            op, hi, lo, cl, pc_raw, ac = _num(r[1]), _num(r[2]), _num(r[3]), _num(r[4]), _num(r[5]), _num(r[6])
            if None in (op, hi, lo, cl) or cl <= 0.0:
                continue
            assert op is not None and hi is not None and lo is not None and cl is not None
            if basis == "qfq" and ac is not None and ac > 0.0 and last_ac is not None and last_ac > 0.0:
                scale = (ac / cl) * k_qfq
            else:
                scale = 1.0
            op_s = round(op * scale, px_dec)
            hi_s = round(hi * scale, px_dec)
            lo_s = round(lo * scale, px_dec)
            cl_s = round(cl * scale, px_dec)
            ref_prev = prev_c if prev_c is not None else (round(pc_raw * scale, px_dec) if (pc_raw and pc_raw > 0) else None)
            pct = ((cl_s / ref_prev - 1.0) * 100.0) if (ref_prev is not None and ref_prev > 0) else 0.0
            chg = (cl_s - ref_prev) if ref_prev is not None else 0.0
            prev_c = cl_s
            vol_shares = _num_or(r[8], 0.0)
            out.append(
                {
                    "date": d_str,
                    "open": op_s,
                    "close": cl_s,
                    "high": hi_s,
                    "low": lo_s,
                    "volume": round(vol_shares / 100.0, 2),
                    "amount": _num_or(r[7], 0.0),
                    "amplitude": round((hi_s - lo_s) / max(ref_prev or cl_s, 0.01) * 100.0, 2),
                    "pct_change": round(pct, 2),
                    "change": round(chg, px_dec),
                    "turnover_rate": _num(r[9]),
                    "tradable": bool(r[10]),
                    "price_basis": basis,
                    "price_source": "research_fallback",
                }
            )
        if append_live and isinstance(quote, dict):
            px_l = float(quote["price"])
            op_l = _num(quote.get("open")) or px_l
            hi_l = _num(quote.get("high")) or max(op_l, px_l)
            lo_l = _num(quote.get("low")) or min(op_l, px_l)
            vol_l = _num_or(quote.get("volume_lots"), 0.0)
            ref_prev = prev_c or _num(quote.get("prev_close")) or px_l
            pct_l = ((px_l / ref_prev - 1.0) * 100.0) if ref_prev > 0 else 0.0
            out.append(
                {
                    "date": q_day,
                    "open": round(op_l, px_dec),
                    "close": round(px_l, px_dec),
                    "high": round(max(hi_l, op_l, px_l), px_dec),
                    "low": round(min(lo_l, op_l, px_l), px_dec),
                    "volume": vol_l,
                    "amount": _num_or(quote.get("amount_yuan"), 0.0),
                    "amplitude": round((max(hi_l, op_l, px_l) - min(lo_l, op_l, px_l)) / max(ref_prev, 0.01) * 100.0, 2),
                    "pct_change": round(pct_l, 2),
                    "change": round(px_l - ref_prev, px_dec),
                    "turnover_rate": _num(quote.get("turnover_rate")),
                    "tradable": bool(quote.get("raw_tradable", quote.get("tradable", True))),
                    "price_basis": "qfq",
                    "price_source": "research_fallback",
                }
            )
        return out[-limit:] if limit > 0 else out

    def stock_raw_day_bars(self, code: str, limit: int = 160) -> list[dict]:
        """历史持仓按当日股数计价，直接读取未复权日线。"""
        return self._fetch_raw_kline(normalize_symbol(code), "day", limit, unadjusted=True)

    def stock_chart(self, code: str, period: str = "day", limit: int = 160) -> dict:
        """获取分时图或前复权日/周/月 K 线（自动附带 MA / MACD / KDJ / RSI / ATR 序列并缓存计算结果）。"""
        canon = normalize_symbol(code)
        if period == "intraday":
            cache_key = f"intra:{canon}"

            def _load_intra() -> dict:
                points: list[dict] = []
                prev_close = None
                trade_date = self._now().date().isoformat()
                try:
                    secid = _to_em_secid(canon)
                    url = (
                        "https://push2his.eastmoney.com/api/qt/stock/trends2/get?"
                        f"secid={secid}&fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13"
                        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58&iscr=0&ndays=1"
                    )
                    d = _dict_node(self._get_em_json(url, timeout=6.0), "data")
                    prev_close = _num(d.get("prePrice"))
                    for row in _list_node(d, "trends"):
                        seg = str(row).split(",")
                        if len(seg) < 8:
                            continue
                        dt_part = seg[0].strip()
                        if " " in dt_part:
                            trade_date, hm = dt_part.split(" ", 1)
                        else:
                            hm = dt_part
                        p = _num(seg[2])
                        avg_p = _num(seg[7])
                        vol = _num(seg[5])
                        if p is None:
                            continue
                        points.append(
                            {
                                "time": hm[:5],
                                "price": round(p, 2),
                                "avg_price": round(avg_p, 2) if avg_p is not None else round(p, 2),
                                "volume": round(vol) if vol is not None else 0,
                            }
                        )
                except MarketDataError:
                    qq_sym = _to_qq_symbol(canon)
                    d = _dict_node(
                        self._get_qq_ifzq_json(f"appstock/app/minute/query?code={qq_sym}", timeout=6.0),
                        "data",
                    )
                    node = _dict_node(d, qq_sym)
                    qt_node = _list_node(_dict_node(node, "qt"), qq_sym)
                    if len(qt_node) > 4:
                        prev_close = _num(qt_node[4])
                    m_rows = _list_node(_dict_node(node, "data"), "data")
                    prev_cum_vol = 0.0
                    for raw_line in m_rows:
                        seg = str(raw_line).split()
                        if len(seg) < 3:
                            continue
                        hhmm, p, cum_vol = seg[0], _num(seg[1]), _num_or(seg[2], 0.0)
                        cum_amt = _num(seg[3]) if len(seg) > 3 else None
                        if p is None:
                            continue
                        delta_v = max(0.0, cum_vol - prev_cum_vol)
                        prev_cum_vol = cum_vol
                        avg_p = (
                            (cum_amt / (cum_vol * 100.0))
                            if (cum_amt is not None and cum_amt > 0.0 and cum_vol > 0.0 and not canon.startswith("sh.68"))
                            else p
                        )
                        hm = f"{hhmm[:2]}:{hhmm[2:4]}" if len(hhmm) == 4 else hhmm
                        points.append(
                            {
                                "time": hm,
                                "price": round(p, 2),
                                "avg_price": round(avg_p, 2),
                                "volume": round(delta_v),
                            }
                        )
                return {
                    "code": canon,
                    "period": "intraday",
                    "trade_date": trade_date,
                    "prev_close": prev_close,
                    "points": points,
                }

            intra = self._cache.get_or_load(cache_key, _load_intra, fresh_ttl=6.0, stale_ttl=45.0)
            return self._clone_chart(intra)

        if period not in ("day", "week", "month"):
            raise ValueError("K 线周期须为 intraday、day、week 或 month")

        chart_key = f"chart:{canon}:{period}:{limit}"
        ret_epoch = self._ret_cache.snapshot_epoch() if period == "day" else None

        def _load_chart() -> dict:
            raw_bars = self._fetch_raw_kline(canon, period, limit, ret_epoch=ret_epoch)
            enriched = quant_v2.enrich_bars(raw_bars)
            return {
                "code": canon,
                "period": period,
                "trade_date": enriched[-1]["date"] if enriched else self._now().date().isoformat(),
                "bars": enriched,
            }

        chart = self._cache.get_or_load(chart_key, _load_chart, fresh_ttl=15.0, stale_ttl=120.0)
        return self._clone_chart(chart)

    def stock_detail_and_chart(self, code: str, period: str = "day", limit: int = 160) -> tuple[dict, dict, dict]:
        """并行拉取单股实时盘口、日 K 线及目标周期图表，将串行多轮请求压缩至单次 RTT。"""
        canon = normalize_symbol(code)
        if period not in ("intraday", "day", "week", "month"):
            raise ValueError("K 线周期须为 intraday、day、week 或 month")
        if period == "day":
            day_fut = _submit_io(self.stock_chart, canon, "day", limit)
            try:
                detail = self.stock_detail(canon)
                day_chart = day_fut.result()
            except BaseException:
                day_fut.cancel()
                raise
            return detail, day_chart, self._clone_chart(day_chart)

        day_fut = _submit_io(self.stock_chart, canon, "day", limit)
        target_fut = _submit_io(self.stock_chart, canon, period, limit)
        try:
            detail = self.stock_detail(canon)
            return detail, day_fut.result(), target_fut.result()
        except BaseException:
            day_fut.cancel()
            target_fut.cancel()
            raise

    def index_bars(self, code: str, limit: int = 160) -> list[dict]:
        """获取指定大盘指数（如 sh.000001 / sz.399001 / sz.399006 / sh.000688 / sh.000300）日线序列（带 SWR 缓存）。"""
        canon = normalize_symbol(code)
        res = self._cache.get_or_load(
            f"idx_kline:{canon}:{limit}",
            lambda: self._fetch_raw_kline(canon, "day", limit, is_index=True),
            fresh_ttl=30.0,
            stale_ttl=300.0,
        )
        return [dict(b) for b in res]

    def benchmark_bars(self, limit: int = 160) -> list[dict]:
        """获取沪深 300 指数 (sh.000300) 日线序列作为策略回测与模拟账户净值对比基准。"""
        return self._fetch_raw_kline("sh.000300", "day", limit, is_index=True)

    def _get_csindex_codes(self, index_code: str) -> list[str]:
        url = CSINDEX_URLS[index_code]
        cache_store = _SHARED_CONS_CACHE if self._uses_default_http else self._cache
        allow_pit_fb = self._uses_default_http or self._research_fallback_target is not None

        def _load_cons() -> tuple[str, ...]:
            try:
                raw = self._http_get(url, timeout=8.0)
                return tuple(_parse_csindex_xls(raw))
            except MarketDataError:
                if allow_pit_fb:
                    as_of_day = self._now().strftime("%Y-%m-%d")
                    _, cons_map = _load_research_pit_snapshot(as_of_day, self._research_fallback_target)
                    fb_codes = cons_map.get(index_code)
                    if fb_codes:
                        return fb_codes
                raise

        res = cache_store.get_or_load(f"cons:{index_code}", _load_cons, fresh_ttl=43200.0, stale_ttl=86400.0)
        return list(res)

    def _prefetch_all_constituents(self) -> None:
        futs = [_submit_io(self._get_csindex_codes, idx_code) for idx_code in CSINDEX_URLS]
        for fut in futs:
            try:
                fut.result()
            except MarketDataError:
                pass

    def warm_background(self) -> None:
        """后台守护预热：探测东财连通性/触发熔断、预载中证成份股名单及默认自选日K线缓存。"""
        def _task() -> None:
            try:
                self.market_overview()
            except MarketDataError:
                pass
            default_watch = ("sh.600519", "sh.688256", "sz.300750", "sz.002594", "sh.600036")
            futs = [_submit_io(self.stock_chart, c, "day", 160) for c in default_watch]
            for fut in futs:
                try:
                    fut.result()
                except MarketDataError:
                    pass
            if self._is_em_in_cooldown():
                self._prefetch_all_constituents()
                for p in ("hs300", "kccy", "zz500"):
                    try:
                        self.pool_snapshot(p)
                    except MarketDataError:
                        pass

        _SWR_EXECUTOR.submit_bg(_task)

    def list_sectors(self, limit: int | None = None) -> list[dict]:
        """返回可穿透选股的一级行业板块列表（含板块代码 BKxxxx、涨跌幅与领涨股）。"""
        reused_at: float | None = None

        def _load_sectors() -> list[dict]:
            nonlocal reused_at
            rows_out: list[dict] = []
            seen_codes: set[str] = set()
            if not self._is_em_in_cooldown():
                raw_rows: list[dict] | tuple[dict, ...] | None = None
                snap = self._cache.get(_EM_SECTOR_REUSE_KEY)
                if snap is not None:
                    cap_t, snap_rows = snap
                    age = self._time() - cap_t
                    if 0.0 <= age < _EM_SECTOR_REUSE_TTL:
                        raw_rows = snap_rows
                        reused_at = cap_t
                try:
                    if raw_rows is None:
                        sectors_url = _EM_SECTORS_URL.format(size=_EM_SECTOR_REUSE_LIMIT)
                        raw_rows = _list_node(_dict_node(self._get_em_json(sectors_url, timeout=5.0), "data"), "diff")
                    for r in raw_rows:
                        if not isinstance(r, dict):
                            continue
                        fmt = _fmt_sector(r)
                        bcode = fmt["board_code"].upper()
                        if SECTOR_BOARD_RE.fullmatch(bcode) and bcode not in seen_codes:
                            seen_codes.add(bcode)
                            fmt["board_code"] = bcode
                            if fmt["name"]:
                                self._sector_name_map.setdefault(bcode, fmt["name"])
                            rows_out.append(fmt)
                except MarketDataError:
                    rows_out = []
            if not rows_out:
                reused_at = None
                leading, lagging = self._fetch_qq_sectors()
                for s in (*leading, *lagging):
                    bcode = str(s.get("board_code", "")).upper()
                    if SECTOR_BOARD_RE.fullmatch(bcode) and bcode not in seen_codes:
                        seen_codes.add(bcode)
                        rows_out.append(dict(s, board_code=bcode))
                for bcode, sname, *_ in _QQ_SECTOR_PROXIES:
                    if bcode not in seen_codes:
                        seen_codes.add(bcode)
                        rows_out.append(
                            {
                                "board_code": bcode,
                                "name": sname,
                                "pct_change": None,
                                "leader_name": None,
                                "leader_code": None,
                                "leader_pct": None,
                            }
                        )
            return rows_out

        def _ttl_resolver(_loaded: list[dict]) -> tuple[float, float]:
            if reused_at is None:
                return (30.0, 300.0)
            elapsed = max(0.0, self._time() - reused_at)
            rem_fresh = max(0.0, 30.0 - elapsed)
            rem_stale = max(rem_fresh, 300.0 - elapsed)
            return (rem_fresh, rem_stale)

        res = self._cache.get_or_load(
            "sectors:list",
            _load_sectors,
            fresh_ttl=30.0,
            stale_ttl=300.0,
            ttl_resolver=_ttl_resolver,
        )
        src = res[:limit] if (limit is not None and limit >= 0) else res
        return [dict(item) for item in src]

    def _ready_stock_events(self, canon: str, day: str) -> dict | None:
        """只读 stock_events 可立即返回的结果，保留有效期内的部分失败证据。"""
        if is_etf_code(canon) or not self._enable_datacenter_funda:
            return empty_stock_events(canon, day, fetch_status="not_applicable")
        cached = self._current_events(canon, day)
        return _clone_stock_events(cached) if cached is not None else None

    def stock_events(self, code: str) -> dict:
        """读取个股最新公告、分红送转除权、限售解禁与财报预约披露，并生成 K 线事件锚点与风险标签。"""
        canon = normalize_symbol(code)
        today_str = self._now().date().isoformat()
        ready = self._ready_stock_events(canon, today_str)
        if ready is not None:
            return ready

        def _load_events() -> dict:
            today_d = date.fromisoformat(today_str)
            digits = canon.split(".")[1]
            secucode = _to_em_secucode(canon)
            lift_start = (today_d - timedelta(days=60)).isoformat()
            lift_end = (today_d + timedelta(days=180)).isoformat()

            def _rows(url: str, *, announcements: bool = False, timeout: float = 5.0) -> list[dict]:
                try:
                    payload = self._get_json(url, timeout=timeout)
                except MarketDataError as exc:
                    # 底层异常可包含连接参数，不将原文写入对外证据。
                    raise MarketDataError("请求或解码失败") from exc
                if payload.get("success") is False:
                    raise MarketDataError("上游拒绝请求")
                node, field = ("data", "list") if announcements else ("result", "data")
                container = payload.get(node)
                if not isinstance(container, dict) or not isinstance(container.get(field), list):
                    raise MarketDataError("缺少结果列表")
                rows = container[field]
                if any(not isinstance(row, dict) for row in rows):
                    raise MarketDataError("记录格式错误")
                return rows

            def _fetch_ann() -> list[dict]:
                url = (
                    "https://np-anotice-stock.eastmoney.com/api/security/ann?"
                    f"sr=-1&page_size=10&page_index=1&ann_type=A&client_source=web&stock_list={digits}"
                )
                anns: list[dict] = []
                for item in _rows(url, announcements=True):
                    title = item.get("title") or item.get("title_ch")
                    ndate = _valid_iso_date(item.get("notice_date") or item.get("display_time"))
                    if not isinstance(title, str) or not title.strip() or ndate is None:
                        raise MarketDataError("公告缺少标题或日期")
                    title = title.strip()
                    art_code = str(item.get("art_code") or "").strip()
                    safe_url = (
                        f"https://data.eastmoney.com/notices/detail/{digits}/{art_code}.html"
                        if _ART_CODE_RE.fullmatch(art_code)
                        else None
                    )
                    cols = item.get("columns")
                    col_txt = " ".join(
                        str(c.get("column_name", "")) for c in cols if isinstance(c, dict)
                    ) if isinstance(cols, list) else ""
                    cat, tone, m_kind = _classify_announcement(title, col_txt)
                    published_at = None
                    for key in ('display_time', 'notice_date'):
                        value = item.get(key)
                        if isinstance(value, str) and re.fullmatch(r'\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d', value):
                            try:
                                published_at = datetime.fromisoformat(value).isoformat(sep=' ')
                            except ValueError as exc:
                                raise MarketDataError('公告发布时间无效') from exc
                            break
                    anns.append(
                        {
                            "date": ndate, "published_at": published_at,
                            "title": title,
                            "category": cat,
                            "tone": tone,
                            "marker_kind": m_kind,
                            "url": safe_url,
                        }
                    )
                return anns

            def _fetch_bonus() -> list[dict]:
                flt = quote(f'(SECUCODE="{secucode}")', safe="()=")
                url = (
                    "https://datacenter-web.eastmoney.com/api/data/v1/get?"
                    f"reportName=RPT_SHAREBONUS_DET&columns=ALL&filter={flt}&pageSize=6&sortColumns=EX_DIVIDEND_DATE&sortTypes=-1"
                )
                actions: list[dict] = []
                for r in _rows(url):
                    ex_date = _valid_iso_date(r.get("EX_DIVIDEND_DATE"))
                    rep_date = _valid_iso_date(r.get("REPORT_DATE"))
                    bonus_10 = _num(r.get("BONUS_IT_RATIO"))
                    if r.get("BONUS_IT_RATIO") is None:
                        b_part = _num(r.get("BONUS_RATIO"))
                        it_part = _num(r.get("IT_RATIO"))
                        if b_part is not None and it_part is not None and min(b_part, it_part) >= 0:
                            bonus_10 = round(b_part + it_part, 6)
                    cash_10 = _num(r.get("PRETAX_BONUS_RMB"))
                    if bonus_10 is None or cash_10 is None or min(bonus_10, cash_10) < 0:
                        raise MarketDataError("送转比例或派息金额不完整")
                    if bonus_10 == cash_10 == 0:
                        continue
                    if ex_date is None:
                        raise MarketDataError("除权生效日期未核实")
                    plan_txt = str(r.get("IMPL_PLAN_PROFILE") or "").strip()
                    if not plan_txt:
                        bits = ["10"]
                        if bonus_10 > 0:
                            bits.append(f"送转{bonus_10:g}股")
                        if cash_10 > 0:
                            bits.append(f"派{cash_10:g}元")
                        plan_txt = "".join(bits)
                    actions.append(
                        {
                            "ex_date": ex_date,
                            "record_date": _valid_iso_date(r.get("EQUITY_RECORD_DATE")),
                            "pay_date": _first_iso_date(
                                r, "PAY_CASH_DATE", "BONUS_PAY_DATE", "CASH_PAY_DATE", "DIVIDEND_PAY_DATE", "PAY_DATE",
                            ),
                            "share_listing_date": _first_iso_date(
                                r, "BONUS_LISTING_DATE", "SHARE_LISTING_DATE", "BONUS_SHARE_LISTING_DATE",
                                "BONUS_IT_LISTING_DATE", "LISTING_DATE",
                            ),
                            "report_date": rep_date,
                            "bonus_share_per_10": round(float(bonus_10), 6),
                            "cash_div_per_10": round(float(cash_10), 6),
                            "plan_text": plan_txt,
                            "progress": str(r.get("ASSIGN_PROGRESS") or "").strip(),
                        }
                    )
                return actions

            def _fetch_unlocks() -> list[dict]:
                flt = quote(
                    f'(SECUCODE="{secucode}")(FREE_DATE>=\'{lift_start}\')(FREE_DATE<=\'{lift_end}\')',
                    safe="()='",
                )
                url = (
                    "https://datacenter-web.eastmoney.com/api/data/v1/get?"
                    f"reportName=RPT_LIFT_STAGE&columns=ALL&filter={flt}&pageSize=20&sortColumns=FREE_DATE&sortTypes=1"
                )
                unlocks: list[dict] = []
                for r in _rows(url):
                    parsed_u = _parse_em_lift_row(r, today_d=today_d)
                    if parsed_u is None or parsed_u["code"] not in (None, canon):
                        raise MarketDataError("解禁日期或证券代码错误")
                    days_to = int(parsed_u["days_until"])
                    if days_to < -60 or days_to > 180:
                        continue
                    unlocks.append(parsed_u)
                unlocks.sort(key=lambda u: u["free_date"])
                return unlocks

            def _fetch_earnings() -> list[dict]:
                flt = quote(f'(SECUCODE="{secucode}")', safe="()=")
                url = (
                    "https://datacenter-web.eastmoney.com/api/data/v1/get?"
                    f"reportName=RPT_PUBLIC_OP_NEWPREDICT&filter={flt}&pageSize=4&sortColumns=APPOINT_PUBLISH_DATE&sortTypes=-1"
                )
                earnings: list[dict] = []
                for r in _rows(url, timeout=4.5):
                    ap_d = _valid_iso_date(r.get("APPOINT_PUBLISH_DATE"))
                    ac_d = _valid_iso_date(r.get("ACTUAL_PUBLISH_DATE"))
                    rname = str(r.get("REPORT_TYPE_NAME") or r.get("REPORT_DATE") or "定期报告").strip()[:20]
                    pub_d = ac_d if ac_d is not None else ap_d
                    if not pub_d:
                        raise MarketDataError("缺少财报披露日期")
                    earnings.append(
                        {
                            "report_name": rname,
                            "publish_date": pub_d,
                            "is_actual": ac_d is not None,
                        }
                    )
                return earnings

            def _observe(load) -> tuple[list[dict], dict]:
                try:
                    rows = load()
                except MarketDataError as exc:
                    rows, error = [], str(exc)
                else:
                    error = None
                return rows, dict(ok=error is None, as_of=today_str, error=error,
                                  fetched_at=self._now().isoformat(timespec="seconds"),
                                  from_date=None, through_date=today_str if error is None else None)

            f_bonus = _submit_io(_observe, _fetch_bonus)
            f_unlock = _submit_io(_observe, _fetch_unlocks)
            f_earn = _submit_io(_observe, _fetch_earnings)
            sources = {}
            try:
                anns, sources["announcements"] = _observe(_fetch_ann)
                actions, sources["bonus"] = f_bonus.result()
                unlocks, sources["unlocks"] = f_unlock.result()
                earnings, sources["earnings"] = f_earn.result()
            except BaseException:
                f_bonus.cancel()
                f_unlock.cancel()
                f_earn.cancel()
                raise
            # 有限页只证明实际覆盖区间，不能把更早的公司行动当作已排除。
            if len(actions) == 6:
                sources["bonus"]["from_date"] = min(a["ex_date"] for a in actions)
            if len(anns) == 10:
                sources["announcements"]["from_date"] = min(a["date"] for a in anns)
            if len(earnings) == 4:
                sources["earnings"]["from_date"] = min(e["publish_date"] for e in earnings)
            if sources["unlocks"]["ok"]:
                sources["unlocks"].update(from_date=lift_start, through_date=unlocks[-1]["free_date"] if len(unlocks) == 20 else lift_end)
            assembled = _assemble_stock_events(canon, today_d=today_d, announcements=anns,
                                               corporate_actions=actions, unlocks=unlocks, earnings=earnings)
            sources["unlocks"]["flags"] = assembled.pop("unlock_flags")
            sources["announcements"]["flags"] = assembled.pop("announcement_flags")
            assembled.update(_event_status(sources))
            # 单独留存完整快照，不能用它覆盖当前失败状态或冒充新取得的记录。
            verified_key = f"events:complete:{canon}"
            if assembled["_all_ok"]:
                self._funda_cache.set(verified_key, assembled, ttl=21600.0)
            else:
                previous = self._funda_cache.get(verified_key)
                if previous is not None:
                    assembled["last_complete"] = previous
            return assembled

        res = self._funda_cache.get_or_load(
            f"events:{canon}", _load_events, fresh_ttl=1800.0,
            ttl_resolver=lambda ev: (1800.0, 1800.0) if ev["_all_ok"] else (20.0, 20.0),
        )
        return _clone_stock_events(res)

    def _lift_pages(self, codes: list[str] | None, start: str, end: str) -> list[dict]:
        full_window = codes is None
        if not full_window and not codes:
            return []
        date_flt = f"(FREE_DATE>='{start}')(FREE_DATE<='{end}')"
        if full_window:
            flt = quote(date_flt, safe="()='")
            sort_q = "sortColumns=FREE_DATE,SECURITY_CODE&sortTypes=1,1"
            max_pages = 10
        else:
            in_list = ",".join(f'"{_to_em_secucode(c)}"' for c in codes)
            flt = quote(f"(SECUCODE in ({in_list})){date_flt}", safe="()='")
            sort_q = "sortColumns=FREE_DATE&sortTypes=1"
            max_pages = 5
        rows: list[dict] = []
        pages = count = None
        prev_order: tuple[str, str] | None = None
        seen_keys: set[tuple[str, str, str]] = set()
        for page in range(1, max_pages + 1):
            url = (
                "https://datacenter-web.eastmoney.com/api/data/v1/get?"
                f"reportName=RPT_LIFT_STAGE&columns=ALL&filter={flt}&pageSize=200&pageNumber={page}&{sort_q}"
            )
            try:
                payload = self._get_json(url, timeout=5.5)
            except MarketDataError as exc:
                raise MarketDataError(f"解禁查询第 {page} 页请求失败") from exc
            if not isinstance(payload, dict) or payload.get("success") is not True:
                raise MarketDataError(f"解禁查询第 {page} 页业务未成功")
            result = payload.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                raise MarketDataError(f"解禁查询第 {page} 页缺少结果列表")
            batch = result["data"]
            page_num = result.get("pageNumber", page)
            if len(batch) > 200 or type(page_num) is not int or page_num != page:
                raise MarketDataError("解禁查询页码或页长错误")
            for key, previous in (("pages", pages), ("count", count)):
                if key not in result:
                    if full_window:
                        raise MarketDataError("解禁整窗查询缺少分页总数")
                    continue
                value = result[key]
                min_val = 1 if full_window else 0
                if type(value) is not int or value < min_val or (previous is not None and value != previous):
                    raise MarketDataError("解禁查询分页信息错误")
            pages = result.get("pages", pages)
            count = result.get("count", count)
            if pages is not None and (pages > max_pages or (pages == 0 and batch)):
                raise MarketDataError("解禁查询页数越界")
            if full_window:
                # 整窗查询须同时验证页数、每页条数、窗内日期、代码、排序与去重，收齐前绝不写入缓存。
                if pages != (count + 199) // 200:
                    raise MarketDataError("解禁整窗查询页数与总数不符")
                expected_len = 200 if page < pages else count - (pages - 1) * 200
                if not batch or len(batch) != expected_len:
                    raise MarketDataError("解禁整窗查询每页数量与总数不符")
                for row in batch:
                    if not isinstance(row, dict):
                        raise MarketDataError("解禁记录格式错误")
                    sym = _from_em_secucode(row.get("SECUCODE"))
                    if sym is None:
                        raise MarketDataError("解禁记录缺少有效证券代码")
                    sec_code = sym.split(".")[1]
                    raw_code = row.get("SECURITY_CODE")
                    if raw_code is not None and (not isinstance(raw_code, str) or raw_code.strip() != sec_code):
                        raise MarketDataError("解禁记录证券代码不一致")
                    fdate = _valid_iso_date(row.get("FREE_DATE"))
                    if fdate is None or not (start <= fdate <= end):
                        raise MarketDataError("解禁记录日期无效或超出查询窗口")
                    order_key = (fdate, sec_code)
                    if prev_order is not None and order_key < prev_order:
                        raise MarketDataError("解禁查询排序不稳定")
                    prev_order = order_key
                    share_type = str(row.get("FREE_SHARES_TYPE") or row.get("SHARES_TYPE") or "").strip()
                    row_key = (sym, fdate, share_type)
                    if row_key in seen_keys:
                        raise MarketDataError("解禁查询存在重复记录")
                    seen_keys.add(row_key)
            rows.extend(batch)
            last = page >= pages if pages is not None else len(batch) < 200
            if last:
                if count is not None and len(rows) != count:
                    raise MarketDataError("解禁查询返回数量与总数不符")
                if full_window and not rows:
                    raise MarketDataError("解禁整窗查询结果为空")
                return rows
            if not batch:
                raise MarketDataError("解禁查询中途缺页")
        raise MarketDataError("解禁查询页数过多，覆盖不完整" if full_window else "解禁查询超过五页，覆盖不完整")

    def batch_event_risks(self, codes: list[str]) -> dict:
        """解禁覆盖决定可核验名单，公告仅补充当前有证据的风险。"""
        today = self._now().date()
        start, end = today.isoformat(), (today + timedelta(days=45)).isoformat()
        unique = dict.fromkeys(normalize_symbol(raw) for raw in codes)
        excluded = [s for s in unique if is_etf_code(s)]
        stocks = [s for s in unique if not is_etf_code(s)]
        pending = []
        unknown = {}
        unlocks = {}
        acquired = {}
        cached = []
        ann_times, ann_flags, ann_unknown = {}, {}, {}
        for sym in stocks:
            if not self._enable_datacenter_funda:
                unknown[sym] = "解禁来源未启用"
                ann_unknown[sym] = "公告来源未启用"
                continue
            event = self._current_events(sym, start)
            if event is None:
                ann_unknown[sym] = "无有效的当日公告缓存"
            else:
                ann = event["sources"]["announcements"]
                if event["_announcements_ok"] and ann["fetched_at"] is not None:
                    ann_times[sym] = ann["fetched_at"]
                    if ann["flags"]:
                        ann_flags[sym] = list(ann["flags"])
                else:
                    ann_unknown[sym] = ann["error"] if ann["error"] is not None else "公告缓存缺少取得时间"
                lift = event["sources"]["unlocks"]
                if (event["_unlocks_ok"] and lift["fetched_at"] is not None and lift["from_date"] <= start
                        and lift["through_date"] >= end):
                    cached.append(sym)
                    acquired[sym] = lift["fetched_at"]
                    if lift["flags"]:
                        unlocks[sym] = list(lift["flags"])
                    continue
            entry = self._funda_cache.get(f"lift45:{sym}")
            if (isinstance(entry, dict) and entry.get("from_date") == start and entry.get("through_date") == end
                    and entry.get("fetched_at") is not None and "flags" in entry):
                cached.append(sym)
                acquired[sym] = entry["fetched_at"]
                if entry["flags"]:
                    unlocks[sym] = list(entry["flags"])
            else:
                pending.append(sym)

        # 超过两个分组时直接核对整窗，避免长查询或某个无匹配分组被上游拒绝。
        full_window = len(stocks) > 150
        batch_size = len(stocks) if full_window else 75
        for offset in range(0, len(pending), batch_size):
            chunk = pending[offset:offset + batch_size]
            try:
                rows = self._lift_pages(None if full_window else chunk, start, end)
            except MarketDataError as exc:
                unknown.update(dict.fromkeys(chunk, str(exc)))
                continue
            hits = {sym: [] for sym in chunk}
            for row in rows:
                sym = _from_em_secucode(row.get("SECUCODE")) if isinstance(row, dict) else None
                if sym is None:
                    unknown.update(dict.fromkeys(chunk, "解禁记录缺少有效证券代码"))
                    break
                if sym not in hits:
                    continue
                parsed = _parse_em_lift_row(row, today_d=today)
                if parsed is None:
                    unknown[sym] = "解禁日期、比例或市值无效"
                    continue
                tag = parsed["risk_tag"]
                if tag is not None and tag not in hits[sym]:
                    hits[sym].append(tag)
            stamp = self._now().isoformat(timespec="seconds")
            for sym, tags in hits.items():
                if sym in unknown:
                    continue
                acquired[sym] = stamp
                self._funda_cache.set(f"lift45:{sym}", dict(from_date=start, through_date=end,
                                      fetched_at=stamp, flags=tuple(tags)), ttl=21600.0)
                if tags:
                    unlocks[sym] = tags

        checked = [s for s in stocks if s in acquired]
        status = "verified" if not unknown else "partial" if checked else "unavailable"
        sources = {
            "unlocks": dict(from_date=start, through_date=end, checked=checked,
                            unknown=unknown, cached=cached, flags=unlocks, fetched_at=acquired),
            "announcements": dict(as_of=start, checked=list(ann_times), unknown=ann_unknown,
                                  flags=ann_flags, fetched_at=ann_times),
        }
        flags = {sym: list(tags) for sym, tags in unlocks.items()}
        for sym, tags in ann_flags.items():
            flags.setdefault(sym, []).extend(tags)
        return dict(status=status, checked=checked, unknown=unknown, excluded=excluded, flags=flags,
                    cached_announcements=list(ann_times), rule="45 日内大额解禁，比例 ≥3% 或市值 ≥8 亿元",
                    version="lift45-v1", fetched_at=self._now().isoformat(timespec="seconds"), sources=sources)

    def _load_pool_tencent(self, pool: str) -> list[dict]:
        """东财不可达时，通过中证官方成份股名单 + 腾讯 55 股并发分片批量盘口完成选股池容灾。"""
        norm_pool, bcode = normalize_pool_key(pool)
        codes: list[str] = []
        seen: set[str] = set()

        def _extend_unique(seq) -> None:
            for c in seq:
                if c not in seen:
                    seen.add(c)
                    codes.append(c)

        if norm_pool == "hs300":
            _extend_unique(self._get_csindex_codes("000300"))
        elif norm_pool == "zz500":
            _extend_unique(self._get_csindex_codes("000905"))
        elif norm_pool == "csi800":
            fut_500 = _submit_io(self._get_csindex_codes, "000905")
            try:
                _extend_unique(self._get_csindex_codes("000300"))
                _extend_unique(fut_500.result())
            except BaseException:
                fut_500.cancel()
                raise
        elif norm_pool == "cyb":
            try:
                _extend_unique(c for c in self._get_csindex_codes("931643") if c.startswith("sz.30"))
            except MarketDataError:
                pass
            _extend_unique(c for c in _KCCY_FALLBACK_CODES if c.startswith("sz.30"))
        elif norm_pool == "kccy":
            fut_931 = _submit_io(self._get_csindex_codes, "931643")
            got_any = False
            try:
                _extend_unique(self._get_csindex_codes("000688"))
                got_any = True
            except MarketDataError:
                pass
            try:
                _extend_unique(fut_931.result())
                got_any = True
            except MarketDataError:
                if not got_any:
                    _extend_unique(_KCCY_FALLBACK_CODES)
                else:
                    _extend_unique(_KCCY_FALLBACK_CODES[:40])
        elif bcode is not None:
            raise MarketDataError("暂时无法核实该板块成分，请稍后重试或切换股票池")
        elif norm_pool == "active":
            fut_688 = _submit_io(self._get_csindex_codes, "000688")
            try:
                _extend_unique(self._get_csindex_codes("000300"))
            except MarketDataError:
                _extend_unique(_KCCY_FALLBACK_CODES)
            try:
                _extend_unique(fut_688.result())
            except MarketDataError:
                pass
        else:
            raise ValueError(f"不支持的股票池：{pool}")

        quotes = self.batch_quotes(codes)
        items: list[dict] = []
        for c in codes:
            q = quotes.get(c)
            if q is None:
                continue
            price = q["price"]
            prev_c = q["prev_close"]
            if (price is None or price <= 0.0) and (prev_c is None or prev_c <= 0.0):
                continue
            if price is None and not q.get("corrupt_quote") and prev_c is not None and prev_c > 0.0:
                q = dict(q)
                q["price"] = prev_c
                q["price_backfilled"] = True
                q["tradable"] = False
            items.append(q)

        if not items:
            raise MarketDataError(f"无法获取股票池 {pool} 的实时行情")

        if norm_pool == "active":
            items.sort(key=lambda x: float(x["amount_yuan"] or 0), reverse=True)
            items = items[:150]
        expected = {"hs300": 300, "zz500": 500, "csi800": 800}.get(norm_pool)
        return PoolSnapshot(items, expected=expected, sample=expected is None)

    def pool_snapshot(self, pool: str = "hs300", *, watch_codes: list[str] | None = None) -> list[dict]:
        """拉取指定选股池或行业板块 BKxxxx 截面行情与财务指标（每页 100 条并发分页，东财熔断时自动切中证+腾讯容灾）。"""
        norm_pool, bcode = normalize_pool_key(pool)
        if norm_pool == "watchlist":
            codes = watch_codes if watch_codes is not None else []
            if not codes:
                return []
            quotes = self.batch_quotes(codes)
            rows = [quotes[c] for c in codes if c in quotes]
            self._enrich_items_meta(rows, fetch_funda=self._enable_datacenter_funda)
            return PoolSnapshot(rows, expected=len(codes))

        if norm_pool == "csi800":
            def _load_csi800() -> PoolSnapshot:
                # 独立外层协调池并行拉取 zz500，避免占用 _IO_EXECUTOR 与内层分页/批量行情互等死锁。
                hs_warm = self._cache.inspect("pool:hs300")[0] in ("fresh", "stale")
                zz_warm = self._cache.inspect("pool:zz500")[0] in ("fresh", "stale")
                if (hs_warm and zz_warm) or _POOL_COORD_EXECUTOR.in_worker() or _IO_EXECUTOR.in_worker():
                    rows_300 = self.pool_snapshot("hs300")
                    rows_500 = self.pool_snapshot("zz500")
                else:
                    fut_500 = _POOL_COORD_EXECUTOR.submit(self.pool_snapshot, "zz500")
                    try:
                        rows_300 = self.pool_snapshot("hs300")
                        rows_500 = fut_500.result()
                    except BaseException:
                        fut_500.cancel()
                        raise
                merged: list[dict] = []
                seen: set[str] = set()
                for row in (*rows_300, *rows_500):
                    code = row.get("code")
                    if code and code not in seen:
                        seen.add(code)
                        merged.append(row)
                rev = (getattr(rows_300, "_snapshot_rev", None), getattr(rows_500, "_snapshot_rev", None))
                return PoolSnapshot(merged, expected=800, snapshot_rev=rev)

            res = self._cache.singleflight("pool:csi800", _load_csi800)
            return PoolSnapshot(
                [dict(x) for x in res],
                expected=res.expected,
                sample=res.sample,
                snapshot_rev=getattr(res, "_snapshot_rev", None),
            )

        def _load_pool() -> list[dict]:
            if self._is_em_in_cooldown():
                return self._load_pool_tencent(norm_pool)

            if bcode is not None:
                fs = f"b:{bcode}+f:!50"
                pages = 2
            else:
                spec = POOL_DEFS[norm_pool]
                fs = spec["fs"]
                pages = int(spec["pages"])
            fields = "f12,f13,f14,f2,f3,f4,f5,f6,f8,f9,f10,f15,f16,f17,f18,f20,f21,f23,f24,f25,f37,f100,f109,f115,f124"

            page_size = 100
            def _fetch_page(pn: int) -> tuple[list[dict], int | None]:
                url = (
                    "https://push2.eastmoney.com/api/qt/clist/get?"
                    f"pn={pn}&pz={page_size}&po=1&np=1&fltt=2&invt=2&fid=f6&fs={fs}&fields={fields}"
                )
                d = self._get_em_json(url, timeout=6.5)
                node = _dict_node(d, "data")
                total = _num(node.get("total"))
                return _list_node(node, "diff"), int(total) if total and total > 0 else None

            tail = [_submit_io(_fetch_page, pn) for pn in range(2, pages + 1)]
            try:
                batches = [_fetch_page(1), *(f.result() for f in tail)]
            except MarketDataError:
                for f in tail:
                    f.cancel()
                return self._load_pool_tencent(norm_pool)
            except BaseException:
                for f in tail:
                    f.cancel()
                raise
            raw_rows = [row for rows, _ in batches for row in rows]
            expected = {"hs300": 300, "zz500": 500}.get(norm_pool)
            declared = max((n for _, n in batches if n), default=None)
            if expected and declared:
                expected = max(expected, declared)

            parsed: list[dict] = []
            seen: set[str] = set()
            snapshot_day = self._now().date().isoformat()
            for r in raw_rows:
                c6 = str(r.get("f12", "")).strip()
                mkt = r.get("f13")
                if not BARE_RE.fullmatch(c6):
                    continue
                canon = _em_code_from_mkt(mkt, c6)
                if canon in seen:
                    continue
                seen.add(canon)
                name = str(r.get("f14", "")).strip()
                prev_c = _num(r.get("f18"))
                total_mv = _num(r.get("f20"))
                pe_ttm = _num(r.get("f115"))
                pe_dyn = _num(r.get("f9"))
                is_st = "ST" in name.upper() or "退" in name
                quote_at = _em_quote_stamp(r.get("f124"))
                lim_dn, lim_up = calc_price_limits(canon, prev_c, is_st=is_st, day=quote_at[:10] if quote_at else snapshot_day)
                prices = _parse_quote_fields(
                    r.get("f2"), prev_c, r.get("f15"), r.get("f16"), lim_dn, lim_up,
                    raw_open=r.get("f17"), quote_at=quote_at, raw_volume=r.get("f5"),
                )
                if prices["price"] is None and not prices["corrupt_quote"]:
                    continue
                raw_ind = r.get("f100")
                ind_name = str(raw_ind).strip() if raw_ind not in (None, "", "-") else "—"
                if bcode is not None and ind_name != "—":
                    self._sector_name_map.setdefault(bcode, ind_name)
                parsed.append(
                    {
                        "code": canon,
                        "name": name,
                        "board": board_name(canon),
                        "industry": ind_name,
                        **prices,
                        "prev_close": prev_c,
                        "change": _num(r.get("f4")),
                        "pct_change": _num_or(r.get("f3"), 0.0),
                        "chg_5d": _num(r.get("f109")),
                        "chg_60d": _num(r.get("f24")),
                        "ytd_chg": _num(r.get("f25")),
                        "amount_yuan": _num(r.get("f6")),
                        "turnover_rate": _num(r.get("f8")),
                        "volume_ratio": _num(r.get("f10")),
                        "pe_dynamic": pe_dyn if pe_dyn is not None else pe_ttm,
                        "pb": _num(r.get("f23")),
                        **_snapshot_roe(r.get("f37")),
                        "revenue_yoy": None,
                        "net_profit_yoy": None,
                        "total_mv_yi": round(total_mv / 1e8, 2) if total_mv is not None else None,
                        "is_st": is_st,
                    }
                )
            if not parsed:
                return self._load_pool_tencent(norm_pool)
            if expected and len(parsed) != expected:
                # 主源翻页期间的换位会产生重复或漏股。只整批换源，不拼接不同时点的两份行情。
                try:
                    backup = self._load_pool_tencent(norm_pool)
                except MarketDataError:
                    return PoolSnapshot(parsed, expected=expected)
                if len(backup) > len(parsed):
                    return backup
            # 活跃榜和板块有取样上限。全市场规模不等于本次应该取得的样本数。
            if expected is None:
                capacity = pages * page_size
                return PoolSnapshot(parsed, expected=min(declared, capacity) if declared else None,
                                    sample=declared is None or declared > capacity)
            return PoolSnapshot(parsed, expected=expected)

        def _load_pool_enriched() -> list[dict]:
            pool_rows = _load_pool()
            self._enrich_items_meta(pool_rows, fetch_funda=self._enable_datacenter_funda)
            return pool_rows

        res = self._cache.get_or_load(f"pool:{norm_pool}", _load_pool_enriched, fresh_ttl=12.0, stale_ttl=90.0)
        if isinstance(res, PoolSnapshot):
            return PoolSnapshot(
                [dict(x) for x in res],
                expected=res.expected,
                sample=res.sample,
                snapshot_rev=getattr(res, "_snapshot_rev", None),
            )
        return [dict(x) for x in res]


_ART_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,80}$")


def _valid_iso_date(raw: object) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()[:10]
    if len(s) != 10:
        return None
    try:
        d = date.fromisoformat(s)
    except ValueError:
        return None
    return s if d.isoformat() == s else None


def _first_iso_date(row: dict, *keys: str) -> str | None:
    # 东财也返回带时分秒的日期，不能只截取前十位而接受损坏的后缀。
    for key in keys:
        raw = row.get(key)
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if len(value) > 10:
            if value[10] not in (" ", "T"):
                continue
            try:
                datetime.fromisoformat(value)
            except ValueError:
                continue
        day = _valid_iso_date(value)
        if day is not None:
            return day
    return None


def _parse_em_lift_row(r: object, *, today_d: date) -> dict | None:
    """统一解析东财 RPT_LIFT_STAGE 单行记录（比例固定为占总股本小数口径 0..1，市值优先按万股×最新价换算亿元，单列回退元/1e8）。"""
    if not isinstance(r, dict):
        return None
    fdate = _valid_iso_date(r.get("FREE_DATE"))
    if fdate is None:
        return None
    days_to = (date.fromisoformat(fdate) - today_d).days
    raw_ratio = next((r[key] for key in ("TOTAL_RATIO", "TOTALSHARES_RATIO", "FREE_SHARES_RATIO")
                      if r.get(key) is not None), None)
    ratio = _num(raw_ratio)
    if raw_ratio is not None and (isinstance(raw_ratio, bool) or ratio is None or not 0 <= ratio <= 1):
        return None
    # 阈值按原始单位比较，不能先把 2.9999% 或 7.9999 亿四舍五入为命中。
    ratio_pct = ratio * 100 if ratio is not None else None
    shares_wan = _num(r.get("CURRENT_FREE_SHARES"))
    px_new = _num(r.get("NEW"))
    if shares_wan is not None and shares_wan >= 0 and px_new is not None and px_new > 0:
        cap_yi = (shares_wan * px_new) / 1e4
    else:
        raw_cap = _num(r.get("LIFT_MARKET_CAP"))
        if raw_cap is None:
            raw_cap = _num(r.get("FREE_MARKET_CAP"))
        cap_yi = raw_cap / 1e8 if raw_cap is not None and raw_cap >= 0 else None

    tag = None
    if 0 <= days_to <= 45:
        if ratio_pct is not None and ratio_pct >= 3:
            tag = f"{fdate} 限售解禁({ratio_pct:.2f}%)"
        elif cap_yi is not None and cap_yi >= 8:
            tag = f"{fdate} 解禁约{cap_yi:.2f}亿"
        elif ratio_pct is None or cap_yi is None:
            # 任一维度足以确认命中；要证明未达门槛则必须同时具备两项。
            return None
    return {
        "code": _from_em_secucode(r.get("SECUCODE", "")),
        "risk_tag": tag,
        "free_date": fdate,
        "days_until": days_to,
        "ratio_pct": ratio_pct,
        "market_cap_yi": cap_yi,
        "share_type": str(r.get("FREE_SHARES_TYPE") or r.get("SHARES_TYPE") or "限售股解禁").strip(),
    }


_EVENT_SOURCES = ("announcements", "bonus", "unlocks", "earnings")


def _event_status(sources: dict) -> dict:
    flags = {f"_{name}_ok": sources[name]["ok"] for name in _EVENT_SOURCES}
    complete = all(flags.values())
    status = "ok" if complete else "partial" if any(flags.values()) else "failed"
    return {**flags, "_all_ok": complete, "sources": sources, "fetch_status": status,
            "fetch_error": "；".join(f"{k}: {v['error']}" for k, v in sources.items() if not v['ok'])}


def _clone_stock_events(ev: dict) -> dict:
    result = dict(ev)
    for key in ("announcements", "corporate_actions", "unlocks", "earnings", "chart_markers"):
        result[key] = [dict(x) for x in ev[key]]
    result["risk_flags"] = list(ev["risk_flags"])
    result["sources"] = {name: dict(source) for name, source in ev["sources"].items()}
    if "last_complete" in ev:
        result["last_complete"] = _clone_stock_events(ev["last_complete"])
    return result


def empty_stock_events(
    code: str,
    updated_date: str | None = None,
    *,
    fetch_status: str = "ok",
    fetch_error: str = "",
) -> dict:
    canon = normalize_symbol(code)
    ok = fetch_status == "ok"
    error = None if ok else fetch_error[:240] if fetch_error else "来源未启用或未核实"
    sources = {name: dict(ok=ok, as_of=updated_date, fetched_at=None, error=error,
                          from_date=None, through_date=updated_date if ok else None)
               for name in _EVENT_SOURCES}
    return {
        **_event_status(sources),
        "code": canon,
        "updated_date": updated_date,
        "fetch_status": fetch_status,
        "fetch_error": fetch_error[:240],
        "announcements": [],
        "corporate_actions": [],
        "unlocks": [],
        "earnings": [],
        "chart_markers": [],
        "risk_flags": [],
        "has_event_risk": False,
    }


def failed_stock_events(code: str, updated_date: str | None = None, *, fetch_error: str = "") -> dict:
    return empty_stock_events(code, updated_date, fetch_status="failed", fetch_error=fetch_error)


_ANN_RISK_WORDS = ("减持", "立案", "警示函", "监管函", "行政处罚", "退市", "违规", "冻结", "司法拍卖", "大额预亏", "业绩预亏")
_ANN_BULL_WORDS = ("增持", "回购", "中标", "重大合同", "业绩预增", "大幅增长", "扭亏为盈", "战略合作")
_ANN_DIV_WORDS = ("权益分派", "利润分配", "分红派息", "除权除息", "高送转")
_ANN_EARN_WORDS = ("年度报告", "半年度报告", "一季度报告", "三季度报告", "业绩快报", "业绩预告")


def _classify_announcement(title: str, col_txt: str = "") -> tuple[str, str, str]:
    merged = f"{title} {col_txt}"
    if "限售" in merged and ("解禁" in merged or "上市流通" in merged):
        return "限售解禁", "bear", "U"
    if any(w in merged for w in _ANN_RISK_WORDS):
        return "风险/减持", "bear", "R"
    if any(w in merged for w in _ANN_DIV_WORDS):
        return "分红除权", "bull", "D"
    if any(w in merged for w in _ANN_EARN_WORDS):
        return "财报业绩", "watch", "E"
    if any(w in merged for w in _ANN_BULL_WORDS):
        return "利好催化", "bull", "N"
    return "公司公告", "neutral", ""


def _assemble_stock_events(
    canon: str,
    *,
    today_d: date,
    announcements: list[dict],
    corporate_actions: list[dict],
    unlocks: list[dict],
    earnings: list[dict],
) -> dict:
    markers_by_day: dict[str, dict] = {}
    risk_flags: list[str] = []

    def _put_marker(day_s: str | None, kind: str, label: str, tone: str, detail: str, priority: int) -> None:
        valid_day = _valid_iso_date(day_s)
        if valid_day is None:
            return
        prev = markers_by_day.get(valid_day)
        if prev is not None and int(prev["_prio"]) >= priority:
            return
        markers_by_day[valid_day] = {
            "date": valid_day,
            "kind": kind,
            "label": label,
            "tone": tone,
            "detail": detail,
            "_prio": priority,
        }

    for act in corporate_actions:
        ex_d = act.get("ex_date")
        if ex_d:
            _put_marker(ex_d, "D", "除权除息", "bull", f"{ex_d} 除权除息：{act['plan_text']}", 4)

    clean_unlocks: list[dict] = []
    for u in unlocks:
        u_clean = {k: v for k, v in u.items() if k != "code"}
        clean_unlocks.append(u_clean)
        fd = u_clean.get("free_date")
        tag = u_clean.pop("risk_tag")
        ratio = u_clean.get("ratio_pct")
        cap_yi = u_clean.get("market_cap_yi")
        desc = f"{fd} {u_clean.get('share_type', '限售解禁')}"
        if ratio is not None:
            desc += f"（占股本 {ratio:.2f}%）"
        elif cap_yi is not None:
            desc += f"（约 {cap_yi:.2f} 亿元）"
        _put_marker(fd, "U", "限售解禁", "bear", desc, 5)
        if tag is not None and tag not in risk_flags:
            risk_flags.append(tag)

    unlock_count = len(risk_flags)
    for e in earnings:
        pd = e.get("publish_date")
        tag_lbl = "财报披露" if e.get("is_actual") else "预约财报"
        _put_marker(pd, "E", tag_lbl, "watch", f"{pd} {e.get('report_name', '定期报告')}{tag_lbl}", 3)

    for ann in announcements:
        nd = _valid_iso_date(ann.get("date"))
        mk = ann.get("marker_kind")
        title = str(ann.get("title", ""))
        if mk and nd:
            _put_marker(nd, mk, str(ann.get("category", "公告")), str(ann.get("tone", "neutral")), title[:72], 2)
        if ann.get("category") == "风险/减持" and nd:
            age = (today_d - date.fromisoformat(nd)).days
            if -2 <= age <= 30:
                short_flag = "近期减持计划" if "减持" in title else "近期监管/风险公告"
                if short_flag not in risk_flags:
                    risk_flags.append(short_flag)

    chart_markers = [
        {k: v for k, v in item.items() if k != "_prio"}
        for item in sorted(markers_by_day.values(), key=lambda x: x["date"])
    ]
    return {
        "code": canon,
        "updated_date": today_d.isoformat(),
        "announcements": announcements[:8],
        "corporate_actions": corporate_actions[:6],
        "unlocks": clean_unlocks[:6],
        "earnings": earnings[:4],
        "chart_markers": chart_markers,
        "unlock_flags": tuple(risk_flags[:unlock_count]),
        "announcement_flags": tuple(risk_flags[unlock_count:]),
        "risk_flags": risk_flags,
        "has_event_risk": bool(risk_flags),
    }


_DEFAULT_FEED = MarketFeed()


def reset_em_circuit_breaker() -> None:
    """重置全局及默认实例的东方财富与腾讯 WAF 熔断状态（供测试隔离使用）。"""
    global _DEFAULT_EM_COOLDOWN_UNTIL, _DEFAULT_IFZQ_COOLDOWN_UNTIL
    with _EM_CB_LOCK:
        _DEFAULT_EM_COOLDOWN_UNTIL = 0.0
    with _IFZQ_CB_LOCK:
        _DEFAULT_IFZQ_COOLDOWN_UNTIL = 0.0
    _DEFAULT_FEED._em_cooldown_until = 0.0
    _DEFAULT_FEED._ifzq_cooldown_until = 0.0
    _resolve_proxy_cached.cache_clear()


def default_feed() -> MarketFeed:
    return _DEFAULT_FEED
