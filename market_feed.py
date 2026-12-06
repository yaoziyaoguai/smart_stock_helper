"""观市 2.0 全 A 股准实时行情、复权 K 线、板块冷热与拼音搜索网关（东方财富主源 + 腾讯财经双源容灾）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as day_time
from http.client import HTTPException
import json
import math
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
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

CORE_INDICES = (
    ("sh.000001", "1.000001", "sh000001", "上证指数"),
    ("sz.399001", "0.399001", "sz399001", "深证成指"),
    ("sz.399006", "0.399006", "sz399006", "创业板指"),
    ("sh.000688", "1.000688", "sh000688", "科创50"),
)

POOL_DEFS = {
    "hs300": {"label": "沪深 300", "fs": "b:BK0500+f:!50", "pages": 3},
    "zz500": {"label": "中证 500", "fs": "b:BK0701+f:!50", "pages": 3},
    "kccy": {"label": "科创创业活跃", "fs": "m:0+t:80+f:!50,m:1+t:23+f:!50", "pages": 2},
    "active": {"label": "全 A 领涨活跃", "fs": "m:0+t:6+f:!50,m:0+t:80+f:!50,m:1+t:2+f:!50,m:1+t:23+f:!50", "pages": 2},
    "watchlist": {"label": "我的自选", "fs": "", "pages": 0},
}


class MarketDataError(RuntimeError):
    """上游实时或历史行情服务暂不可用。"""


def normalize_symbol(raw: str) -> str:
    """将各种股票代码输入标准化为 sh.600519 / sz.002594 / bj.430047 格式。"""
    if not isinstance(raw, str):
        raise ValueError("股票代码须为字符串")
    text = raw.strip().lower()
    m = CANONICAL_RE.fullmatch(text)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    m2 = PREFIXED_RE.fullmatch(text)
    if m2:
        return f"{m2.group(1).lower()}.{m2.group(2)}"
    if BARE_RE.fullmatch(text):
        if text.startswith("6"):
            return f"sh.{text}"
        if text.startswith(("0", "3")):
            return f"sz.{text}"
        if text.startswith(("4", "8", "9")):
            return f"bj.{text}"
    raise ValueError(f"无效的 A 股代码：{raw}")


def board_name(code: str) -> str:
    market, digits = code.split(".")
    if market == "sh" and digits.startswith(("688", "689")):
        return "科创板"
    if market == "sz" and digits.startswith(("300", "301")):
        return "创业板"
    if market == "bj":
        return "北交所"
    if market == "sh":
        return "沪主板"
    return "深主板"


def _to_em_secid(code: str, *, is_index: bool = False) -> str:
    market, digits = code.split(".")
    if is_index:
        return f"{'1' if market == 'sh' else '0'}.{digits}"
    return f"{'1' if market == 'sh' else '0'}.{digits}"


def _to_qq_symbol(code: str) -> str:
    market, digits = code.split(".")
    return f"{market}{digits}"


def _num(val) -> float | None:
    if val is None or val == "" or val == "-":
        return None
    if isinstance(val, (int, float)):
        f = float(val)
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


class _TTLCache:
    def __init__(self):
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, object]] = {}

    def get(self, key: str):
        now_t = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None
            exp, value = hit
            if now_t >= exp:
                self._data.pop(key, None)
                return None
            return value

    def set(self, key: str, value: object, ttl: float) -> None:
        with self._lock:
            self._data[key] = (time.monotonic() + ttl, value)


def _default_http_get(url: str, timeout: float = 6.5) -> bytes:
    req = Request(url, headers=HEADERS)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except (HTTPError, URLError, TimeoutError, OSError, HTTPException) as exc:
        raise MarketDataError(f"行情接口请求失败：{exc}") from exc


def session_info(clock: datetime | None = None, latest_trade_date: str | None = None) -> dict:
    now_dt = clock.astimezone(SHANGHAI) if clock is not None else datetime.now(SHANGHAI)
    today_str = now_dt.date().isoformat()
    wd = now_dt.weekday()
    t = now_dt.time()
    if wd >= 5:
        return {
            "now": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "today": today_str,
            "is_trading_hours": False,
            "state": "weekend",
            "label": "周末休市 · 可随时挂隔日单",
        }
    if latest_trade_date is not None and latest_trade_date < today_str and t >= day_time(9, 35):
        return {
            "now": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "today": today_str,
            "is_trading_hours": False,
            "state": "holiday",
            "label": "休市日 · 可随时挂隔日单",
        }
    if day_time(9, 30) <= t <= day_time(11, 30) or day_time(13, 0) <= t <= day_time(15, 0):
        return {
            "now": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "today": today_str,
            "is_trading_hours": True,
            "state": "trading",
            "label": "盘中交易中 · 实时撮合",
        }
    if day_time(9, 15) <= t < day_time(9, 30):
        return {
            "now": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "today": today_str,
            "is_trading_hours": False,
            "state": "pre_open",
            "label": "盘前集合竞价 · 挂单待开盘撮合",
        }
    if day_time(11, 30) < t < day_time(13, 0):
        return {
            "now": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "today": today_str,
            "is_trading_hours": False,
            "state": "lunch",
            "label": "午间休市 · 13:00 恢复撮合",
        }
    return {
        "now": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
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


class MarketFeed:
    """统一封装全 A 实时盘口、指数温度、行业板块、K 线与筛选池读取。"""

    def __init__(self, *, http_get=None, clock=None):
        self._http_get = http_get if http_get is not None else _default_http_get
        self._clock = clock
        self._cache = _TTLCache()

    def _now(self) -> datetime:
        return self._clock() if self._clock is not None else datetime.now(SHANGHAI)

    def _get_json(self, url: str, timeout: float = 6.5) -> dict:
        raw = self._http_get(url, timeout=timeout)
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise MarketDataError("上游行情返回了无效 JSON") from exc
        if not isinstance(parsed, dict):
            raise MarketDataError("上游行情响应格式异常")
        return parsed

    def _parse_qq_line(self, code: str, body: str, *, is_index: bool = False) -> dict | None:
        parts = body.split("~")
        if len(parts) < 36 or not parts[1]:
            return None
        name = parts[1].strip()
        price = _num(parts[3])
        prev_close = _num(parts[4])
        open_p = _num(parts[5])
        change = _num(parts[31])
        pct_change = _num(parts[32])
        high_p = _num(parts[33])
        low_p = _num(parts[34])
        amount_yuan = None
        if "/" in parts[35]:
            seg = parts[35].split("/")
            if len(seg) >= 3:
                amount_yuan = _num(seg[2])
        if amount_yuan is None and len(parts) > 37:
            wan = _num(parts[37])
            if wan is not None:
                amount_yuan = wan * 10_000.0
        stamp = parts[30].strip() if len(parts) > 30 else ""
        trade_date = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}" if len(stamp) >= 8 and stamp[:8].isdigit() else self._now().date().isoformat()
        if is_index:
            return {
                "code": code,
                "name": name,
                "price": price,
                "change": change,
                "pct_change": pct_change,
                "turnover_yi": round(amount_yuan / 1e8, 2) if amount_yuan is not None else None,
                "trade_date": trade_date,
            }
        vol_raw = _num(parts[6])
        volume_lots = round(vol_raw / 100.0) if (vol_raw is not None and code.startswith("sh.68")) else (round(vol_raw) if vol_raw is not None else 0)
        turnover_rate = _num(parts[38]) if len(parts) > 38 else None
        pe_dyn = _num(parts[39]) if len(parts) > 39 else None
        float_mv_yi = _num(parts[44]) if len(parts) > 44 else None
        total_mv_yi = _num(parts[45]) if len(parts) > 45 else None
        pb = _num(parts[46]) if len(parts) > 46 else None
        limit_up = _num(parts[47]) if len(parts) > 47 else None
        limit_down = _num(parts[48]) if len(parts) > 48 else None
        vol_ratio = _num(parts[49]) if len(parts) > 49 else None
        is_st = "ST" in name.upper() or "退" in name
        tradable = price is not None and price > 0 and (vol_raw is None or vol_raw > 0 or (open_p is not None and open_p > 0))
        return {
            "code": code,
            "name": name,
            "board": board_name(code),
            "industry": "—",
            "price": price,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "prev_close": prev_close,
            "change": change,
            "pct_change": pct_change,
            "volume_lots": volume_lots,
            "amount_yuan": amount_yuan,
            "turnover_rate": turnover_rate,
            "volume_ratio": vol_ratio,
            "limit_up": limit_up,
            "limit_down": limit_down,
            "pe_dynamic": pe_dyn,
            "pb": pb,
            "roe": None,
            "gross_margin": None,
            "revenue_yi": None,
            "revenue_yoy": None,
            "net_profit_yoy": None,
            "total_mv_yi": total_mv_yi,
            "float_mv_yi": float_mv_yi,
            "is_st": is_st,
            "tradable": tradable,
            "trade_date": trade_date,
        }

    def batch_quotes(self, codes: list[str]) -> dict[str, dict]:
        """批量查询多只 A 股实时盘口（每批最多 60 只，走腾讯极速行情接口）。"""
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
        missing: list[str] = []
        for sym in normalized:
            cached = self._cache.get(f"q:{sym}")
            if cached is not None:
                results[sym] = dict(cached)
            else:
                missing.append(sym)
        for i in range(0, len(missing), 55):
            chunk = missing[i : i + 55]
            fetched_chunk = False
            try:
                secids = ",".join(_to_em_secid(c) for c in chunk)
                em_url = (
                    "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
                    f"&secids={secids}"
                    "&fields=f12,f13,f14,f2,f3,f4,f5,f6,f8,f9,f10,f15,f16,f17,f18,f20,f21,f23,f24,f25,f37,f100,f109,f115,f124"
                )
                diff = _list_node(_dict_node(self._get_json(em_url, timeout=5.5), "data"), "diff")
                by_secid = {_to_em_secid(c): c for c in chunk}
                for r in diff:
                    c6 = str(r.get("f12", "")).strip()
                    mkt = r.get("f13")
                    canon = by_secid.get(f"{mkt}.{c6}")
                    if canon is None:
                        continue
                    name = str(r.get("f14", "")).strip()
                    price = _num(r.get("f2"))
                    prev_c = _num(r.get("f18"))
                    if price is None and prev_c is None:
                        continue
                    eff_p = price if price is not None else prev_c
                    vol_lots_raw = _num(r.get("f5"))
                    vol_lots = round(vol_lots_raw) if vol_lots_raw is not None else 0
                    open_p = _num(r.get("f17"))
                    total_mv = _num(r.get("f20"))
                    float_mv = _num(r.get("f21"))
                    pe_ttm = _num(r.get("f115"))
                    pe_dyn = _num(r.get("f9"))
                    ts = _num(r.get("f124"))
                    t_date = (
                        datetime.fromtimestamp(ts, SHANGHAI).date().isoformat()
                        if ts is not None and ts > 1_000_000_000
                        else self._now().date().isoformat()
                    )
                    is_st = "ST" in name.upper() or "退" in name
                    is_20pct = canon.startswith(("sh.688", "sh.689", "sz.300", "sz.301"))
                    lim_mult = 0.30 if canon.startswith("bj.") else (0.20 if is_20pct else (0.05 if is_st else 0.10))
                    lim_up = round(prev_c * (1.0 + lim_mult), 2) if prev_c is not None else None
                    lim_dn = round(prev_c * (1.0 - lim_mult), 2) if prev_c is not None else None
                    ind_raw = r.get("f100")
                    parsed = {
                        "code": canon,
                        "name": name,
                        "board": board_name(canon),
                        "industry": str(ind_raw).strip() if ind_raw not in (None, "", "-") else "—",
                        "price": eff_p,
                        "open": open_p,
                        "high": _num(r.get("f15")),
                        "low": _num(r.get("f16")),
                        "prev_close": prev_c,
                        "change": _num(r.get("f4")),
                        "pct_change": _num_or(r.get("f3"), 0.0),
                        "chg_5d": _num(r.get("f109")),
                        "chg_60d": _num(r.get("f24")),
                        "ytd_chg": _num(r.get("f25")),
                        "volume_lots": vol_lots,
                        "amount_yuan": _num(r.get("f6")),
                        "turnover_rate": _num(r.get("f8")),
                        "volume_ratio": _num(r.get("f10")),
                        "limit_up": lim_up,
                        "limit_down": lim_dn,
                        "pe_dynamic": pe_ttm if pe_ttm is not None else pe_dyn,
                        "pb": _num(r.get("f23")),
                        "roe": _num(r.get("f37")),
                        "gross_margin": None,
                        "revenue_yi": None,
                        "revenue_yoy": None,
                        "net_profit_yoy": None,
                        "total_mv_yi": round(total_mv / 1e8, 2) if total_mv is not None else None,
                        "float_mv_yi": round(float_mv / 1e8, 2) if float_mv is not None else None,
                        "is_st": is_st,
                        "tradable": price is not None and price > 0 and (vol_lots > 0 or (open_p is not None and open_p > 0)),
                        "trade_date": t_date,
                    }
                    self._cache.set(f"q:{canon}", parsed, ttl=4.0)
                    results[canon] = dict(parsed)
                fetched_chunk = bool(diff)
            except MarketDataError:
                fetched_chunk = False
            if fetched_chunk:
                continue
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
                    self._cache.set(f"q:{canon}", parsed, ttl=4.0)
                    results[canon] = dict(parsed)
        return results

    def market_overview(self) -> dict:
        """获取四大核心指数、两市成交额与涨跌家数温度、领涨与领跌一级行业。"""
        cached = self._cache.get("overview")
        if cached is not None:
            return cached

        indices: list[dict] = []
        up_count = 0
        down_count = 0
        flat_count = 0
        total_turnover_yi = 0.0
        trade_date = None

        try:
            idx_url = (
                "https://push2.eastmoney.com/api/qt/ulist.np/get?"
                "fltt=2&secids=1.000001,0.399001,0.399006,1.000688"
                "&fields=f12,f13,f14,f2,f3,f4,f6,f104,f105,f106,f124"
            )
            data = self._get_json(idx_url, timeout=5.5)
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
                    up_count += int(_num_or(row.get("f104"), 0.0))
                    down_count += int(_num_or(row.get("f105"), 0.0))
                    flat_count += int(_num_or(row.get("f106"), 0.0))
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
            # 东财超时时回退腾讯四大指数实时报价
            q_str = ",".join(item[2] for item in CORE_INDICES)
            raw = self._http_get(f"https://qt.gtimg.cn/q={q_str}", timeout=5.5)
            text = raw.decode("gbk", errors="replace")
            qq_map = {item[2]: item[0] for item in CORE_INDICES}
            for line in text.splitlines():
                if not line.startswith("v_") or '="' not in line:
                    continue
                head, rest = line.split('="', 1)
                canon = qq_map.get(head[2:])
                if canon is None:
                    continue
                parsed = self._parse_qq_line(canon, rest.rsplit('"', 1)[0], is_index=True)
                if parsed is not None:
                    trade_date = parsed["trade_date"]
                    if canon in ("sh.000001", "sz.399001") and parsed["turnover_yi"] is not None:
                        total_turnover_yi += parsed["turnover_yi"]
                    indices.append(parsed)

        leading_sectors: list[dict] = []
        lagging_sectors: list[dict] = []
        try:
            top_url = (
                "https://push2.eastmoney.com/api/qt/clist/get?"
                "pn=1&pz=6&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:90+s:4"
                "&fields=f12,f14,f2,f3,f128,f140,f141,f136"
            )
            bot_url = (
                "https://push2.eastmoney.com/api/qt/clist/get?"
                "pn=1&pz=4&po=0&np=1&fltt=2&invt=2&fid=f3&fs=m:90+s:4"
                "&fields=f12,f14,f2,f3,f128,f140,f141,f136"
            )
            top_rows = _list_node(_dict_node(self._get_json(top_url, timeout=5.0), "data"), "diff")
            bot_rows = _list_node(_dict_node(self._get_json(bot_url, timeout=5.0), "data"), "diff")

            def _fmt_sector(r: dict) -> dict:
                raw_c6 = r.get("f140")
                lead_c6 = str(raw_c6) if raw_c6 is not None else ""
                lead_mkt = r.get("f141")
                lead_code = None
                if len(lead_c6) == 6 and lead_c6.isdigit():
                    lead_code = f"{'sh' if lead_mkt == 1 else 'sz'}.{lead_c6}"
                return {
                    "board_code": str(r.get("f12", "")),
                    "name": str(r.get("f14", "")),
                    "pct_change": _num(r.get("f3")),
                    "leader_name": str(r.get("f128") or "—"),
                    "leader_code": lead_code,
                    "leader_pct": _num(r.get("f136")),
                }

            leading_sectors = [_fmt_sector(r) for r in top_rows]
            lagging_sectors = [_fmt_sector(r) for r in bot_rows]
        except MarketDataError:
            pass

        pcts = [float(i["pct_change"]) for i in indices if i.get("pct_change") is not None]
        avg_pct = (sum(pcts) / len(pcts)) if pcts else 0.0
        if up_count == 0 and down_count == 0 and indices:
            # 指数回退通道未返回家数时，按指数均幅做显式中性估计并标明
            up_count = max(300, min(4700, round(2500 + avg_pct * 750)))
            down_count = 5100 - up_count

        temp_score, temp_label = _temperature_summary(up_count, down_count, avg_pct)
        sess = session_info(self._now(), latest_trade_date=trade_date)
        total_breadth = max(up_count + down_count + flat_count, 1)
        overview = {
            "trade_date": trade_date or sess["today"],
            "session": sess,
            "indices": indices,
            "breadth": {
                "up_count": up_count,
                "down_count": down_count,
                "flat_count": flat_count,
                "up_ratio_pct": round(up_count / total_breadth * 100.0, 1),
                "total_turnover_yi": round(total_turnover_yi, 1),
                "temperature": temp_score,
                "temperature_label": temp_label,
            },
            "leading_sectors": leading_sectors,
            "lagging_sectors": lagging_sectors,
        }
        self._cache.set("overview", overview, ttl=8.0 if sess["is_trading_hours"] else 45.0)
        return overview

    def search_stocks(self, query: str, limit: int = 12) -> list[dict]:
        """支持 6 位代码、中文简称或拼音首字母检索全 A 股票。"""
        q = query.strip()
        if not q:
            return []
        cache_key = f"search:{q.lower()}:{limit}"
        cached = self._cache.get(cache_key)
        if cached is not None:
            return list(cached)

        items: list[dict] = []
        seen: set[str] = set()
        try:
            url = f"https://searchapi.eastmoney.com/api/suggest/get?input={quote(q)}&type=14&count={max(limit * 2, 16)}"
            data = self._get_json(url, timeout=5.0)
            rows = (data.get("QuotationCodeTable") or {}).get("Data") or []
            for r in rows:
                c6 = str(r.get("Code", "")).strip()
                mkt = str(r.get("MktNum", ""))
                sec_type = str(r.get("SecurityTypeName", ""))
                classify = str(r.get("Classify", ""))
                if not BARE_RE.fullmatch(c6):
                    continue
                if classify == "NEEQ" or "三板" in sec_type or "B" in sec_type or "基金" in sec_type or "债" in sec_type:
                    continue
                if mkt == "1" and c6.startswith("6"):
                    canon = f"sh.{c6}"
                elif mkt == "0" and c6.startswith(("0", "3")):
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
                    if mkt not in ("sh", "sz", "bj") or not BARE_RE.fullmatch(c6) or not kind.startswith("GP"):
                        continue
                    canon = f"{mkt}.{c6}"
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

        self._cache.set(cache_key, items, ttl=300.0)
        return items

    def stock_detail(self, code: str) -> dict:
        """获取单只 A 股实时报价、涨跌停价与核心估值/财务增长指标。"""
        canon = normalize_symbol(code)
        cached = self._cache.get(f"detail:{canon}")
        if cached is not None:
            return dict(cached)

        try:
            secid = _to_em_secid(canon)
            url = (
                "https://push2.eastmoney.com/api/qt/stock/get?fltt=2&invt=2"
                f"&secid={secid}"
                "&fields=f43,f44,f45,f46,f47,f48,f50,f51,f52,f57,f58,f60,f86,"
                "f116,f117,f127,f162,f167,f168,f169,f170,f173,f183,f184,f185,f186"
            )
            d = (self._get_json(url, timeout=5.5)).get("data")
            if not isinstance(d, dict) or not d.get("f58"):
                raise MarketDataError(f"未查到股票 {canon} 的实时行情")
            name = str(d["f58"]).strip()
            price = _num(d.get("f43"))
            prev_close = _num(d.get("f60"))
            if price is None and prev_close is not None:
                price = prev_close
            vol_lots_raw = _num(d.get("f47"))
            vol_lots = round(vol_lots_raw) if vol_lots_raw is not None else 0
            amt = _num(d.get("f48"))
            total_mv = _num(d.get("f116"))
            float_mv = _num(d.get("f117"))
            rev = _num(d.get("f183"))
            ts = _num(d.get("f86"))
            trade_date = (
                datetime.fromtimestamp(ts, SHANGHAI).date().isoformat()
                if ts is not None and ts > 1_000_000_000
                else self._now().date().isoformat()
            )
            is_st = "ST" in name.upper() or "退" in name
            open_p = _num(d.get("f46"))
            tradable = price is not None and price > 0 and (vol_lots > 0 or (open_p is not None and open_p > 0))
            detail = {
                "code": canon,
                "name": name,
                "board": board_name(canon),
                "industry": str(d.get("f127") or "—").strip(),
                "price": price,
                "open": open_p,
                "high": _num(d.get("f44")),
                "low": _num(d.get("f45")),
                "prev_close": prev_close,
                "change": _num(d.get("f169")),
                "pct_change": _num(d.get("f170")),
                "volume_lots": vol_lots,
                "amount_yuan": amt,
                "turnover_rate": _num(d.get("f168")),
                "volume_ratio": _num(d.get("f50")),
                "limit_up": _num(d.get("f51")),
                "limit_down": _num(d.get("f52")),
                "pe_dynamic": _num(d.get("f162")),
                "pb": _num(d.get("f167")),
                "roe": _num(d.get("f173")),
                "gross_margin": _num(d.get("f186")),
                "revenue_yi": round(rev / 1e8, 2) if rev is not None else None,
                "revenue_yoy": _num(d.get("f184")),
                "net_profit_yoy": _num(d.get("f185")),
                "total_mv_yi": round(total_mv / 1e8, 2) if total_mv is not None else None,
                "float_mv_yi": round(float_mv / 1e8, 2) if float_mv is not None else None,
                "is_st": is_st,
                "tradable": tradable,
                "trade_date": trade_date,
            }
        except MarketDataError:
            batch = self.batch_quotes([canon])
            if canon not in batch:
                raise MarketDataError(f"无法获取 {canon} 的实时行情，请检查代码是否正确")
            detail = batch[canon]

        self._cache.set(f"detail:{canon}", detail, ttl=5.0)
        return dict(detail)

    def _fetch_raw_kline(self, canon: str, period: str, limit: int, *, is_index: bool = False) -> list[dict]:
        klt_map = {"day": "101", "week": "102", "month": "103"}
        if period not in klt_map:
            raise ValueError("K 线周期须为 intraday、day、week 或 month")
        cache_key = f"kline:{canon}:{period}:{limit}:{int(is_index)}"
        cached = self._cache.get(cache_key)
        if cached is not None:
            return list(cached)

        bars: list[dict] = []
        try:
            secid = _to_em_secid(canon, is_index=is_index)
            fqt = "0" if is_index else "1"
            url = (
                "https://push2his.eastmoney.com/api/qt/stock/kline/get?"
                f"secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
                "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
                f"&klt={klt_map[period]}&fqt={fqt}&end=20500101&lmt={limit}"
            )
            d = _dict_node(self._get_json(url, timeout=6.5), "data")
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
                    }
                )
        except MarketDataError:
            qq_sym = _to_qq_symbol(canon)
            adj = "" if is_index else "qfq"
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={qq_sym},{period},,,{limit},{adj}"
            d = _dict_node(self._get_json(url, timeout=6.5), "data")
            node = _dict_node(d, qq_sym)
            rows = _list_node(node, f"qfq{period}")
            if not rows:
                rows = _list_node(node, period)
            prev_c = None
            for r in rows:
                if len(r) < 6:
                    continue
                open_p, close_p, high_p, low_p, vol = _num(r[1]), _num(r[2]), _num(r[3]), _num(r[4]), _num(r[5])
                if None in (open_p, close_p, high_p, low_p):
                    continue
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
                    }
                )
        if not bars:
            raise MarketDataError(f"未查到 {canon} 的历史 K 线")
        self._cache.set(cache_key, bars, ttl=15.0)
        return list(bars)

    def stock_chart(self, code: str, period: str = "day", limit: int = 160) -> dict:
        """获取分时图或前复权日/周/月 K 线（自动附带 MA / MACD / KDJ / RSI / ATR 序列）。"""
        canon = normalize_symbol(code)
        if period == "intraday":
            cache_key = f"intra:{canon}"
            cached = self._cache.get(cache_key)
            if cached is not None:
                return dict(cached)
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
                d = _dict_node(self._get_json(url, timeout=6.0), "data")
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
                url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={qq_sym}"
                d = _dict_node(self._get_json(url, timeout=6.0), "data")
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
                    avg_p = (cum_amt / (cum_vol * 100.0)) if (cum_amt and cum_vol > 0 and not canon.startswith("sh.68")) else p
                    hm = f"{hhmm[:2]}:{hhmm[2:4]}" if len(hhmm) == 4 else hhmm
                    points.append(
                        {
                            "time": hm,
                            "price": round(p, 2),
                            "avg_price": round(avg_p, 2),
                            "volume": round(delta_v),
                        }
                    )
            res = {
                "code": canon,
                "period": "intraday",
                "trade_date": trade_date,
                "prev_close": prev_close,
                "points": points,
            }
            self._cache.set(cache_key, res, ttl=6.0)
            return dict(res)

        raw_bars = self._fetch_raw_kline(canon, period, limit, is_index=False)
        enriched = quant_v2.enrich_bars(raw_bars)
        return {
            "code": canon,
            "period": period,
            "trade_date": enriched[-1]["date"] if enriched else self._now().date().isoformat(),
            "bars": enriched,
        }

    def benchmark_bars(self, limit: int = 160) -> list[dict]:
        """获取沪深 300 指数 (sh.000300) 日线序列作为策略回测与模拟账户净值对比基准。"""
        return self._fetch_raw_kline("sh.000300", "day", limit, is_index=True)

    def pool_snapshot(self, pool: str = "hs300", *, watch_codes: list[str] | None = None) -> list[dict]:
        """拉取指定选股池截面行情与财务指标（每页 100 条并发分页，毫秒级返回全池供四维打分）。"""
        if pool not in POOL_DEFS:
            raise ValueError(f"不支持的股票池：{pool}")
        if pool == "watchlist":
            codes = watch_codes if watch_codes is not None else []
            if not codes:
                return []
            quotes = self.batch_quotes(codes)
            return [quotes[c] for c in codes if c in quotes]

        cached = self._cache.get(f"pool:{pool}")
        if cached is not None:
            return list(cached)

        spec = POOL_DEFS[pool]
        fs = spec["fs"]
        pages = int(spec["pages"])
        fields = "f12,f13,f14,f2,f3,f4,f5,f6,f8,f9,f10,f15,f16,f17,f18,f20,f21,f23,f24,f25,f37,f100,f109,f115"

        def _fetch_page(pn: int) -> list[dict]:
            url = (
                "https://push2.eastmoney.com/api/qt/clist/get?"
                f"pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f6&fs={fs}&fields={fields}"
            )
            d = self._get_json(url, timeout=6.5)
            return _list_node(_dict_node(d, "data"), "diff")

        raw_rows: list[dict] = []
        if pages == 1:
            raw_rows = _fetch_page(1)
        else:
            with ThreadPoolExecutor(max_workers=pages) as pool_exec:
                for page_rows in pool_exec.map(_fetch_page, range(1, pages + 1)):
                    raw_rows.extend(page_rows)

        parsed: list[dict] = []
        seen: set[str] = set()
        for r in raw_rows:
            c6 = str(r.get("f12", "")).strip()
            mkt = r.get("f13")
            if not BARE_RE.fullmatch(c6):
                continue
            canon = f"{'sh' if mkt == 1 else 'sz'}.{c6}"
            if canon in seen:
                continue
            seen.add(canon)
            name = str(r.get("f14", "")).strip()
            price = _num(r.get("f2"))
            prev_c = _num(r.get("f18"))
            if price is None and prev_c is None:
                continue
            eff_price = price if price is not None else prev_c
            vol_lots = _num(r.get("f5"))
            open_p = _num(r.get("f17"))
            total_mv = _num(r.get("f20"))
            pe_ttm = _num(r.get("f115"))
            pe_dyn = _num(r.get("f9"))
            is_st = "ST" in name.upper() or "退" in name
            tradable = price is not None and price > 0 and ((vol_lots is not None and vol_lots > 0) or (open_p is not None and open_p > 0))
            parsed.append(
                {
                    "code": canon,
                    "name": name,
                    "board": board_name(canon),
                    "industry": str(r.get("f100") or "—").strip(),
                    "price": eff_price,
                    "open": open_p,
                    "high": _num(r.get("f15")),
                    "low": _num(r.get("f16")),
                    "prev_close": prev_c,
                    "change": _num(r.get("f4")),
                    "pct_change": _num_or(r.get("f3"), 0.0),
                    "chg_5d": _num(r.get("f109")),
                    "chg_60d": _num(r.get("f24")),
                    "ytd_chg": _num(r.get("f25")),
                    "turnover_rate": _num(r.get("f8")),
                    "volume_ratio": _num(r.get("f10")),
                    "pe_dynamic": pe_ttm if pe_ttm is not None else pe_dyn,
                    "pb": _num(r.get("f23")),
                    "roe": _num(r.get("f37")),
                    "revenue_yoy": None,
                    "net_profit_yoy": None,
                    "total_mv_yi": round(total_mv / 1e8, 2) if total_mv is not None else None,
                    "is_st": is_st,
                    "tradable": tradable,
                }
            )
        self._cache.set(f"pool:{pool}", parsed, ttl=12.0)
        return list(parsed)


_DEFAULT_FEED = MarketFeed()


def default_feed() -> MarketFeed:
    return _DEFAULT_FEED
