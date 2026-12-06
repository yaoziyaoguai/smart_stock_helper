#!/usr/bin/env python3
"""观市 2.0 全链路性能基准与配对 A/B 验收工具（60ms 确定性上游桩 + 真实公网交错抽样 + Chromium 双视口交互验证）。"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import gzip
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

CODE_ROOT = Path(os.environ.get("GUANSHI_BENCH_CODE_ROOT", str(Path(__file__).resolve().parent.parent))).resolve()
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

import guanshi
import live_http
import market_feed
import quant_v2

SHANGHAI = ZoneInfo("Asia/Shanghai")
# 固定在交易日 2026-12-04 14:35:00 CST，消除盘前/周末时钟差异对 A/B 对比的干扰
FIXED_DT = datetime(2026, 12, 4, 14, 35, 0, tzinfo=SHANGHAI)
FIXED_TS = int(FIXED_DT.timestamp())
FIXED_TRADE_DATE = "2026-12-04"


def _resolve_pwcli() -> Path:
    npx_cache = Path.home() / ".npm" / "_npx"
    if npx_cache.is_dir():
        candidates = sorted(
            npx_cache.glob("*/node_modules/.bin/playwright-cli"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return candidates[0]
    return Path("/Users/jinkun.wang/.gemini/config/skills/playwright/scripts/playwright_cli.sh")


PWCLI = _resolve_pwcli()

STOCK_NAMES = {
    "688256": ("寒武纪", "半导体", 600.0, 588.0),
    "600519": ("贵州茅台", "白酒", 1520.0, 1500.0),
    "300750": ("宁德时代", "电池", 265.0, 260.0),
    "002594": ("比亚迪", "乘用车", 312.0, 306.0),
    "600036": ("招商银行", "银行", 41.5, 41.1),
}


def _trading_dates(end_iso: str, count: int) -> list[str]:
    cur = date.fromisoformat(end_iso)
    days: list[str] = []
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    days.reverse()
    return days


def build_sample_bars(start_price: float = 520.0, count: int = 160) -> list[dict]:
    dates = _trading_dates(FIXED_TRADE_DATE, count)
    bars: list[str | dict] = []
    out: list[dict] = []
    price = start_price
    for i, d_str in enumerate(dates):
        prev = price
        wave = math.sin(i * 0.27) * 4.2 + (0.48 if i % 3 != 0 else -0.35)
        price = round(max(12.0, prev + wave), 2)
        open_p = round(prev + wave * 0.25, 2)
        high_p = round(max(open_p, price) + 3.4 + (i % 5) * 0.4, 2)
        low_p = round(min(open_p, price) - 2.9 - (i % 4) * 0.3, 2)
        vol = float(88_000 + (i % 11) * 6_500)
        amt = round(vol * price * 100.0, 2)
        out.append(
            {
                "date": d_str,
                "open": open_p,
                "close": price,
                "high": high_p,
                "low": low_p,
                "volume": vol,
                "amount": amt,
                "amplitude": round((high_p - low_p) / max(prev, 0.01) * 100.0, 2),
                "pct_change": round((price / max(prev, 0.01) - 1.0) * 100.0, 2),
                "change": round(price - prev, 2),
                "turnover_rate": round(2.1 + (i % 7) * 0.35, 2),
            }
        )
    del bars
    return out


def _precompute_stub_fixtures() -> dict:
    stock_bars = build_sample_bars(start_price=535.0, count=160)
    stock_bars[-1].update(
        {
            "date": FIXED_TRADE_DATE,
            "open": 592.0,
            "close": 600.0,
            "high": 612.0,
            "low": 586.0,
            "pct_change": 2.04,
            "change": 12.0,
            "turnover_rate": 2.8,
        }
    )
    stock_klines = [
        f"{b['date']},{b['open']},{b['close']},{b['high']},{b['low']},"
        f"{int(b['volume'])},{b['amount']},{b['amplitude']},{b['pct_change']},{b['change']},{b['turnover_rate']}"
        for b in stock_bars
    ]

    idx_bars = build_sample_bars(start_price=3720.0, count=160)
    idx_klines = [
        f"{b['date']},{b['open']},{b['close']},{b['high']},{b['low']},"
        f"{int(b['volume']) * 100},{b['amount'] * 100},{b['amplitude']},{b['pct_change']},{b['change']},{b['turnover_rate']}"
        for b in idx_bars
    ]

    sectors_desc: list[dict] = []
    for i in range(86):
        pct = round(4.30 - i * 0.08, 2)
        sectors_desc.append(
            {
                "f12": f"BK{1001 + i:04d}",
                "f14": "半导体" if i == 0 else ("煤炭行业" if i == 85 else f"行业板块{i + 1:02d}"),
                "f2": round(1500.0 - i * 4.5, 2),
                "f3": pct,
                "f128": "寒武纪" if i == 0 else f"龙头{i + 1:02d}",
                "f140": "688256" if i == 0 else f"60{1000 + i:04d}",
                "f141": 1,
                "f136": round(pct * 1.45, 2),
            }
        )

    pool_pages: dict[int, bytes] = {}
    for pn in (1, 2, 3):
        rows: list[dict] = []
        for offset in range(100):
            idx = (pn - 1) * 100 + offset
            if idx == 0:
                mkt, code6, name, ind = 1, "688256", "寒武纪", "半导体"
                price, prev_c = 600.0, 588.0
            elif idx == 1:
                mkt, code6, name, ind = 1, "600519", "贵州茅台", "白酒"
                price, prev_c = 1520.0, 1500.0
            else:
                mkt = 1 if idx % 2 == 0 else 0
                code6 = f"60{1000 + idx:04d}" if mkt == 1 else f"00{2000 + idx:04d}"
                name = f"样本股{idx + 1:03d}"
                ind = f"行业{(idx % 18) + 1:02d}"
                prev_c = round(25.0 + (idx % 47) * 3.1, 2)
                pct_step = ((idx * 7) % 19 - 8) * 0.42
                price = round(prev_c * (1.0 + pct_step / 100.0), 2)
            chg = round(price - prev_c, 2)
            pct = round((price / prev_c - 1.0) * 100.0, 2)
            rows.append(
                {
                    "f12": code6,
                    "f13": mkt,
                    "f14": name,
                    "f2": price,
                    "f3": pct,
                    "f4": chg,
                    "f5": 68000 + idx * 120,
                    "f6": round((68000 + idx * 120) * price * 100.0, 2),
                    "f8": round(1.8 + (idx % 9) * 0.55, 2),
                    "f9": round(18.0 + (idx % 35) * 1.4, 2),
                    "f10": round(0.85 + (idx % 7) * 0.22, 2),
                    "f15": round(max(price, prev_c) * 1.018, 2),
                    "f16": round(min(price, prev_c) * 0.985, 2),
                    "f17": round(prev_c * 1.002, 2),
                    "f18": prev_c,
                    "f20": float((320 + (idx % 80) * 15) * 100_000_000),
                    "f21": float((260 + (idx % 80) * 12) * 100_000_000),
                    "f23": round(2.1 + (idx % 12) * 0.6, 2),
                    "f24": round(((idx * 5) % 40) - 10.0, 2),
                    "f25": round(((idx * 3) % 50) - 12.0, 2),
                    "f37": round(9.5 + (idx % 20) * 1.1, 2),
                    "f100": ind,
                    "f109": round(((idx * 11) % 24) - 7.5, 2),
                    "f115": round(19.0 + (idx % 32) * 1.3, 2),
                }
            )
        pool_pages[pn] = json.dumps({"data": {"total": 300, "diff": rows}}, ensure_ascii=False).encode("utf-8")

    trends = [
        f"{FIXED_TRADE_DATE} {9 + (m + 30) // 60:02d}:{(m + 30) % 60:02d},592.0,{round(592.0 + m * 0.06, 2)},602.0,590.0,{400 + m * 5},{round((400 + m * 5) * 59600.0, 2)},{round(592.0 + m * 0.03, 2)}"
        for m in range(121)
    ]

    return {
        "stock_bars": stock_bars,
        "stock_klines": stock_klines,
        "idx_klines": idx_klines,
        "sectors_desc": sectors_desc,
        "pool_pages": pool_pages,
        "trends": trends,
    }


FIXTURES = _precompute_stub_fixtures()

SAMPLE_DETAIL = {
    "code": "sh.688256",
    "name": "寒武纪",
    "board": "科创板",
    "industry": "半导体",
    "price": 600.0,
    "open": 592.0,
    "high": 612.0,
    "low": 586.0,
    "prev_close": 588.0,
    "change": 12.0,
    "pct_change": 2.04,
    "volume_lots": 95000,
    "amount_yuan": 5_700_000_000.0,
    "turnover_rate": 2.8,
    "volume_ratio": 1.42,
    "limit_up": 705.6,
    "limit_down": 470.4,
    "pe_dynamic": 85.0,
    "pb": 26.0,
    "roe": 22.4,
    "gross_margin": 58.2,
    "revenue_yi": 45.2,
    "revenue_yoy": 96.0,
    "net_profit_yoy": 115.0,
    "total_mv_yi": 2500.0,
    "float_mv_yi": 2500.0,
    "is_st": False,
    "tradable": True,
    "trade_date": FIXED_TRADE_DATE,
}


class UpstreamStubServer:
    """确定性延迟 HTTP/1.1 上游行情桩，精确统计请求数、新建 TCP 连接数与 gzip 协商次数。"""

    def __init__(self, rtt_seconds: float = 0.060):
        self.rtt_seconds = rtt_seconds
        self._lock = threading.Lock()
        self._requests = 0
        self._connections = 0
        self._gzip_requests = 0
        self._by_endpoint: dict[str, int] = {}

        outer = self

        class StubHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, format: str, *args) -> None:
                return

            def handle(self) -> None:
                with outer._lock:
                    outer._connections += 1
                super().handle()

            def do_GET(self) -> None:
                if outer.rtt_seconds > 0:
                    time.sleep(outer.rtt_seconds)
                parsed = urlsplit(self.path)
                query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
                accept_enc = self.headers.get("Accept-Encoding", "")
                wants_gzip = "gzip" in accept_enc.lower()

                with outer._lock:
                    outer._requests += 1
                    if wants_gzip:
                        outer._gzip_requests += 1
                    outer._by_endpoint[parsed.path] = outer._by_endpoint.get(parsed.path, 0) + 1

                raw = outer._build_payload(parsed.path, query)
                body = gzip.compress(raw, compresslevel=5) if wants_gzip else raw

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                if wants_gzip:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.port = self._httpd.server_port
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def reset_stats(self) -> None:
        with self._lock:
            self._requests = 0
            self._connections = 0
            self._gzip_requests = 0
            self._by_endpoint.clear()

    def stats(self) -> dict:
        with self._lock:
            return {
                "requests": self._requests,
                "connections": self._connections,
                "gzip_requests": self._gzip_requests,
                "by_endpoint": dict(self._by_endpoint),
            }

    def _build_payload(self, path: str, query: dict[str, str]) -> bytes:
        if path.endswith("/api/qt/ulist.np/get"):
            secids = [s for s in query.get("secids", "").split(",") if s]
            fields = query.get("fields", "")
            if "f104" in fields:
                idx_rows = [
                    {"f12": "000001", "f13": 1, "f14": "上证指数", "f2": 3620.50, "f3": 0.51, "f4": 18.20, "f6": 820_000_000_000.0, "f104": 1810, "f105": 720, "f106": 60, "f124": FIXED_TS},
                    {"f12": "399001", "f13": 0, "f14": "深证成指", "f2": 10820.00, "f3": 0.89, "f4": 95.00, "f6": 960_000_000_000.0, "f104": 1610, "f105": 840, "f106": 60, "f124": FIXED_TS},
                    {"f12": "399006", "f13": 0, "f14": "创业板指", "f2": 2380.00, "f3": 1.32, "f4": 31.00, "f6": 450_000_000_000.0, "f104": 0, "f105": 0, "f106": 0, "f124": FIXED_TS},
                    {"f12": "000688", "f13": 1, "f14": "科创50", "f2": 1390.00, "f3": 1.61, "f4": 22.00, "f6": 130_000_000_000.0, "f104": 0, "f105": 0, "f106": 0, "f124": FIXED_TS},
                ]
                return json.dumps({"data": {"diff": idx_rows}}, ensure_ascii=False).encode("utf-8")

            diff = []
            for secid in secids:
                if "." not in secid:
                    continue
                mkt_s, code6 = secid.split(".", 1)
                name, ind, price, prev_c = STOCK_NAMES.get(code6, (f"样本{code6}", "半导体", 120.0, 118.0))
                chg = round(price - prev_c, 2)
                pct = round((price / prev_c - 1.0) * 100.0, 2)
                diff.append(
                    {
                        "f12": code6,
                        "f13": int(mkt_s),
                        "f14": name,
                        "f2": price,
                        "f3": pct,
                        "f4": chg,
                        "f5": 95000,
                        "f6": 5_700_000_000.0,
                        "f8": 2.8,
                        "f9": 42.0,
                        "f10": 1.42,
                        "f15": round(price * 1.02, 2),
                        "f16": round(prev_c * 0.995, 2),
                        "f17": round(prev_c * 1.006, 2),
                        "f18": prev_c,
                        "f20": 250_000_000_000.0,
                        "f21": 210_000_000_000.0,
                        "f23": 8.6,
                        "f24": 22.4,
                        "f25": 28.1,
                        "f37": 22.4,
                        "f100": ind,
                        "f109": 6.4,
                        "f115": 45.0,
                        "f124": FIXED_TS,
                    }
                )
            return json.dumps({"data": {"diff": diff}}, ensure_ascii=False).encode("utf-8")

        if path.endswith("/api/qt/clist/get"):
            fs = query.get("fs", "").replace(" ", "+")
            if "m:90+s:4" in fs:
                po = query.get("po", "1")
                pz = int(query.get("pz", "20"))
                rows = list(reversed(FIXTURES["sectors_desc"])) if po == "0" else FIXTURES["sectors_desc"]
                return json.dumps({"data": {"total": len(rows), "diff": rows[:pz]}}, ensure_ascii=False).encode("utf-8")
            pn = int(query.get("pn", "1"))
            return FIXTURES["pool_pages"].get(pn, FIXTURES["pool_pages"][1])

        if path.endswith("/api/qt/stock/get"):
            secid = query.get("secid", "1.688256")
            _, code6 = secid.split(".", 1) if "." in secid else ("1", "688256")
            name, ind, price, prev_c = STOCK_NAMES.get(code6, (f"样本{code6}", "半导体", 600.0, 588.0))
            is_20pct = code6.startswith(("688", "689", "300", "301"))
            mult = 0.20 if is_20pct else 0.10
            data = {
                "f43": price,
                "f44": round(price * 1.02, 2),
                "f45": round(prev_c * 0.996, 2),
                "f46": round(prev_c * 1.007, 2),
                "f47": 95000,
                "f48": 5_700_000_000.0,
                "f50": 1.42,
                "f51": round(prev_c * (1.0 + mult), 2),
                "f52": round(prev_c * (1.0 - mult), 2),
                "f57": code6,
                "f58": name,
                "f60": prev_c,
                "f86": FIXED_TS,
                "f116": 250_000_000_000.0,
                "f117": 250_000_000_000.0,
                "f127": ind,
                "f162": 85.0,
                "f167": 26.0,
                "f168": 2.8,
                "f169": round(price - prev_c, 2),
                "f170": round((price / prev_c - 1.0) * 100.0, 2),
                "f173": 22.4,
                "f183": 4_520_000_000.0,
                "f184": 96.0,
                "f185": 115.0,
                "f186": 58.2,
            }
            return json.dumps({"data": data}, ensure_ascii=False).encode("utf-8")

        if path.endswith("/api/qt/stock/kline/get"):
            lmt = int(query.get("lmt", "160"))
            fqt = query.get("fqt", "1")
            lines = FIXTURES["idx_klines"][-lmt:] if fqt == "0" else FIXTURES["stock_klines"][-lmt:]
            return json.dumps({"data": {"klines": lines}}, ensure_ascii=False).encode("utf-8")

        if path.endswith("/api/qt/stock/trends2/get"):
            return json.dumps({"data": {"prePrice": 588.0, "trends": FIXTURES["trends"]}}, ensure_ascii=False).encode("utf-8")

        if path.endswith("/api/suggest/get"):
            rows = [
                {"Code": "688256", "MktNum": "1", "Name": "寒武纪", "PinYin": "HWJ", "SecurityTypeName": "科创板", "Classify": "AStock"},
                {"Code": "002594", "MktNum": "0", "Name": "比亚迪", "PinYin": "BYD", "SecurityTypeName": "深A", "Classify": "AStock"},
            ]
            return json.dumps({"QuotationCodeTable": {"Data": rows}}, ensure_ascii=False).encode("utf-8")

        return json.dumps({"data": {}}).encode("utf-8")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _percentiles(samples_ms: list[float]) -> dict[str, float]:
    ordered = sorted(samples_ms)
    n = len(ordered)
    if n == 0:
        return {"p50": 0.0, "p75": 0.0, "p95": 0.0, "mean": 0.0, "min": 0.0, "max": 0.0}

    def _pick(q: float) -> float:
        pos = (n - 1) * q
        lo = int(math.floor(pos))
        hi = int(math.ceil(pos))
        if lo == hi:
            return round(ordered[lo], 2)
        frac = pos - lo
        return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 2)

    return {
        "p50": _pick(0.50),
        "p75": _pick(0.75),
        "p95": _pick(0.95),
        "mean": round(sum(ordered) / n, 2),
        "min": round(ordered[0], 2),
        "max": round(ordered[-1], 2),
    }


class HttpBenchClient:
    """复用单条 HTTPConnection 发起本机基准请求，隔离客户端建连噪声并精确读取原始传输字节。"""

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self._conn: HTTPConnection | None = None

    def request(self, method: str, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes, float]:
        req_headers = {"Host": f"{self.host}:{self.port}", "Connection": "keep-alive"}
        if headers:
            req_headers.update(headers)
        t0 = time.perf_counter()
        for attempt in range(2):
            if self._conn is None:
                self._conn = HTTPConnection(self.host, self.port, timeout=20.0)
            try:
                self._conn.request(method, path, headers=req_headers)
                resp = self._conn.getresponse()
                raw_body = resp.read()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                if resp_headers.get("connection", "").lower() == "close" or resp.version == 10:
                    self._conn.close()
                    self._conn = None
                return resp.status, resp_headers, raw_body, elapsed_ms
            except (OSError, HTTPException):
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def _decode_json_body(raw_body: bytes, resp_headers: dict[str, str]) -> dict:
    if resp_headers.get("content-encoding", "").lower() == "gzip":
        raw_body = gzip.decompress(raw_body)
    return json.loads(raw_body.decode("utf-8"))


def _wait_server_ready(port: int, timeout_s: float = 8.0) -> None:
    deadline = time.monotonic() + timeout_s
    client = HttpBenchClient("127.0.0.1", port)
    try:
        while time.monotonic() < deadline:
            try:
                status, _, _, _ = client.request("GET", "/api/livez")
                if status == 200:
                    return
            except (OSError, HTTPException):
                time.sleep(0.03)
        raise RuntimeError(f"Guanshi benchmark server on port {port} failed to start within {timeout_s}s")
    finally:
        client.close()


def _cpu_single_round(iterations: int = 1000) -> tuple[float, float, dict]:
    raw_bars = FIXTURES["stock_bars"]
    enriched_once = quant_v2.enrich_bars(raw_bars)
    scored_once = quant_v2.score_stock_with_bars(SAMPLE_DETAIL, enriched_once, mode="swing")
    last_bar = enriched_once[-1]

    t0 = time.perf_counter()
    for _ in range(iterations):
        quant_v2.enrich_bars(raw_bars)
    enrich_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    for _ in range(iterations):
        eb = quant_v2.enrich_bars(raw_bars)
        quant_v2.score_stock_with_bars(SAMPLE_DETAIL, eb, mode="swing")
    combined_ms = (time.perf_counter() - t1) * 1000.0

    checksum = {
        "total_score": scored_once["total_score"],
        "rating": scored_once["rating"],
        "levels": scored_once["levels"],
        "last_ma5": last_bar["ma5"],
        "last_ma20": last_bar["ma20"],
        "last_ma60": last_bar["ma60"],
        "last_macd_dif": last_bar["macd_dif"],
        "last_kdj_k": last_bar["kdj_k"],
        "last_kdj_d": last_bar["kdj_d"],
        "last_rsi14": last_bar["rsi14"],
        "last_atr14": last_bar["atr14"],
    }
    return enrich_ms, combined_ms, checksum


def run_cpu_microbench(iterations: int = 1000, rounds: int = 3) -> dict:
    enrich_rounds: list[float] = []
    combined_rounds: list[float] = []
    checksum: dict = {}
    for _ in range(rounds):
        e_ms, c_ms, checksum = _cpu_single_round(iterations)
        enrich_rounds.append(e_ms)
        combined_rounds.append(c_ms)
    enrich_ms = min(enrich_rounds)
    combined_ms = min(combined_rounds)
    return {
        "iterations": iterations,
        "bar_count": len(FIXTURES["stock_bars"]),
        "enrich_bars_1000_ms": round(enrich_ms, 2),
        "enrich_plus_score_1000_ms": round(combined_ms, 2),
        "per_iter_ms": round(combined_ms / iterations, 4),
        "checksum": checksum,
    }


def _parse_pw_json(raw_out: str) -> dict:
    parsed = json.loads(raw_out)
    if isinstance(parsed, str):
        parsed = json.loads(parsed)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Unexpected playwright-cli output payload: {raw_out[:200]!r}")
    return parsed


def _run_pwcli(session: str, args: list[str], timeout: float = 45.0) -> str:
    cmd = [str(PWCLI), f"--session={session}", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        err_msg = proc.stderr.strip()
        detail_msg = err_msg if err_msg else proc.stdout.strip()
        raise RuntimeError(f"playwright_cli failed ({proc.returncode}): {detail_msg}")
    return proc.stdout.strip()


def _render_cold_js(base_url: str, width: int, height: int) -> str:
    cfg_json = json.dumps({"baseUrl": base_url, "width": width, "height": height})
    return (
        f"async (page) => {{\n  const cfg = {cfg_json};\n"
        + """  const browser = page.context().browser();
  const context = await browser.newContext({ viewport: { width: cfg.width, height: cfg.height } });
  await context.addInitScript(() => {
    window.__guanshiReadyMs = null;
    const check = () => {
      const s = document.getElementById('screen');
      const c = document.querySelector('#kline-stage canvas');
      if (s && s.getAttribute('aria-busy') === 'false' && c && c.width > 0 && window.__guanshiReadyMs === null) {
        window.__guanshiReadyMs = performance.now();
      }
    };
    const obs = new MutationObserver(check);
    window.addEventListener('DOMContentLoaded', () => {
      obs.observe(document.documentElement, { subtree: true, childList: true, attributes: true });
      check();
    });
  });
  const p = await context.newPage();
  const consoleErrors = [];
  const apiUrls = [];
  p.on('console', msg => { if (msg.type() === 'error') consoleErrors.push(msg.text()); });
  p.on('pageerror', err => { consoleErrors.push(String(err)); });
  p.on('request', req => { if (req.url().includes('/api/')) apiUrls.push(req.url()); });

  const t0 = Date.now();
  await p.goto(cfg.baseUrl + '/#watch?code=sh.688256', { waitUntil: 'commit' });
  await p.waitForFunction(() => {
    const s = document.getElementById('screen');
    const c = document.querySelector('#kline-stage canvas');
    return Boolean(s && s.getAttribute('aria-busy') === 'false' && c && c.width > 0);
  }, { timeout: 15000 });
  const wallMs = Date.now() - t0;
  const diag = await p.evaluate(() => ({
    inPageMs: window.__guanshiReadyMs ?? performance.now(),
    overflowPx: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
  }));
  await context.close();
  return JSON.stringify({
    wallMs,
    inPageMs: diag.inPageMs,
    overflowPx: diag.overflowPx,
    consoleErrorCount: consoleErrors.length,
    consoleErrors,
    apiCount: apiUrls.length,
  });
}
"""
    )


def _render_tab_js(base_url: str, width: int, height: int, rounds: int) -> str:
    cfg_json = json.dumps({"baseUrl": base_url, "width": width, "height": height, "rounds": rounds})
    return (
        f"async (page) => {{\n  const cfg = {cfg_json};\n"
        + """  const consoleErrors = [];
  const onConsole = msg => { if (msg.type() === 'error') consoleErrors.push(msg.text()); };
  const onPageErr = err => { consoleErrors.push(String(err)); };
  page.on('console', onConsole);
  page.on('pageerror', onPageErr);

  try {
    await page.setViewportSize({ width: cfg.width, height: cfg.height });
    await page.goto(cfg.baseUrl + '/#watch?code=sh.688256', { waitUntil: 'networkidle' });
    await page.waitForFunction(() => {
      const s = document.getElementById('screen');
      const c = document.querySelector('#kline-stage canvas');
      return Boolean(s && s.getAttribute('aria-busy') === 'false' && c && c.width > 0);
    }, { timeout: 15000 });

    const measureSwitch = async (routeSelector, readyPredicateSource) => {
      return await page.evaluate(async ({ sel, predSrc }) => {
        const pred = new Function('return (' + predSrc + ')()');
        let skeletonFlashed = false;
        const screen = document.getElementById('screen');
        const obs = new MutationObserver(() => {
          if (screen.querySelector('.v2-loading')) skeletonFlashed = true;
        });
        obs.observe(screen, { childList: true, subtree: true });
        const t0 = performance.now();
        document.querySelector(sel).click();
        await new Promise((resolve, reject) => {
          const deadline = performance.now() + 15000;
          const tick = () => {
            if (pred()) { resolve(); return; }
            if (performance.now() > deadline) { reject(new Error('Tab switch timed out: ' + sel)); return; }
            requestAnimationFrame(tick);
          };
          Promise.resolve().then(() => {
            if (pred()) resolve();
            else tick();
          });
        });
        const elapsed = performance.now() - t0;
        obs.disconnect();
        return {
          ms: Number(elapsed.toFixed(2)),
          skeletonFlashed,
          overflowPx: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
        };
      }, { sel: routeSelector, predSrc: readyPredicateSource });
    };

    const screenerPred = `() => {
      const s = document.getElementById('screen');
      return Boolean(location.hash.startsWith('#screener') && s && s.getAttribute('aria-busy') === 'false' && s.querySelectorAll('[data-watch-toggle]').length > 0);
    }`;
    const watchPred = `() => {
      const s = document.getElementById('screen');
      const c = document.querySelector('#kline-stage canvas');
      return Boolean(location.hash.startsWith('#watch') && s && s.getAttribute('aria-busy') === 'false' && c && c.width > 0);
    }`;

    const coldToScreener = await measureSwitch('a[data-route="screener"]', screenerPred);
    const firstBackToWatch = await measureSwitch('a[data-route="watch"]', watchPred);

    const warmToScreener = [];
    const warmBackToWatch = [];
    let warmSkeletonCount = 0;
    let maxOverflowPx = Math.max(coldToScreener.overflowPx, firstBackToWatch.overflowPx);
    const rounds = cfg.rounds || 6;
    for (let i = 0; i < rounds; i++) {
      const r1 = await measureSwitch('a[data-route="screener"]', screenerPred);
      warmToScreener.push(r1.ms);
      if (r1.skeletonFlashed) warmSkeletonCount++;
      if (r1.overflowPx > maxOverflowPx) maxOverflowPx = r1.overflowPx;
      const r2 = await measureSwitch('a[data-route="watch"]', watchPred);
      warmBackToWatch.push(r2.ms);
      if (r2.skeletonFlashed) warmSkeletonCount++;
      if (r2.overflowPx > maxOverflowPx) maxOverflowPx = r2.overflowPx;
    }

    const hoverBench = await page.evaluate(() => {
      const canvas = document.querySelector('#kline-stage canvas');
      const rect = canvas.getBoundingClientRect();
      const origRaf = window.requestAnimationFrame;
      window.requestAnimationFrame = (cb) => { cb(performance.now()); return 1; };
      const frames = 60;
      const t0 = performance.now();
      try {
        for (let i = 0; i < frames; i++) {
          const clientX = rect.left + 70 + ((rect.width - 150) * (i / frames));
          const clientY = rect.top + rect.height * 0.4;
          canvas.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX, clientY }));
        }
      } finally {
        window.requestAnimationFrame = origRaf;
      }
      const totalMs = performance.now() - t0;
      return {
        frames,
        total_ms: Number(totalMs.toFixed(2)),
        ms_per_frame: Number((totalMs / frames).toFixed(4)),
      };
    });

    return JSON.stringify({
      cold_watch_to_screener_ms: coldToScreener.ms,
      first_screener_to_watch_ms: firstBackToWatch.ms,
      first_back_skeleton_flashed: firstBackToWatch.skeletonFlashed,
      warm_watch_to_screener_samples_ms: warmToScreener,
      warm_screener_to_watch_samples_ms: warmBackToWatch,
      warm_skeleton_flashes: warmSkeletonCount,
      kline_hover_60_frames: hoverBench,
      max_overflow_px: maxOverflowPx,
      console_error_count: consoleErrors.length,
      console_errors: consoleErrors,
    });
  } finally {
    page.off('console', onConsole);
    page.off('pageerror', onPageErr);
  }
}
"""
    )


def run_browser_bench(
    app_port: int,
    reset_cold_fn,
    stub: UpstreamStubServer,
    *,
    runs: int = 5,
    screenshot_path: str | None = None,
    width: int = 1380,
    height: int = 900,
) -> dict:
    session = f"guanshi-bench-{app_port}"
    base_url = f"http://127.0.0.1:{app_port}"
    cold_nav_samples: list[float] = []
    cold_nav_inpage_samples: list[float] = []
    cold_nav_api_counts: list[int] = []
    cold_nav_upstream_counts: list[int] = []
    total_console_errors = 0
    max_overflow_px = 0

    with tempfile.TemporaryDirectory(prefix="guanshi_pw_") as tmpdir:
        tmp_p = Path(tmpdir)
        cold_js = tmp_p / "cold_nav.js"
        tab_js = tmp_p / "tab_switch.js"
        cold_js.write_text(_render_cold_js(base_url, width, height), encoding="utf-8")
        tab_js.write_text(_render_tab_js(base_url, width, height, 6), encoding="utf-8")
        _run_pwcli(session, ["open", "about:blank"], timeout=45.0)
        try:
            for _ in range(runs):
                reset_cold_fn()
                stub.reset_stats()
                raw_out = _run_pwcli(session, ["run-code", f"--filename={cold_js}", "--raw"], timeout=30.0)
                parsed = _parse_pw_json(raw_out)
                st = stub.stats()
                cold_nav_samples.append(float(parsed["wallMs"]))
                cold_nav_inpage_samples.append(float(parsed["inPageMs"]))
                cold_nav_api_counts.append(int(parsed["apiCount"]))
                cold_nav_upstream_counts.append(int(st["requests"]))
                total_console_errors += int(parsed["consoleErrorCount"])
                max_overflow_px = max(max_overflow_px, int(parsed["overflowPx"]))

            reset_cold_fn()
            raw_tab = _run_pwcli(session, ["run-code", f"--filename={tab_js}", "--raw"], timeout=45.0)
            tab_data = _parse_pw_json(raw_tab)
            total_console_errors += int(tab_data["console_error_count"])
            max_overflow_px = max(max_overflow_px, int(tab_data["max_overflow_px"]))

            if screenshot_path is not None:
                out_png = Path(screenshot_path).resolve()
                out_png.parent.mkdir(parents=True, exist_ok=True)
                _run_pwcli(session, ["screenshot", f"--filename={out_png}", "--full-page"], timeout=20.0)
        finally:
            try:
                _run_pwcli(session, ["close"], timeout=15.0)
            except RuntimeError:
                pass

    return {
        "viewport": f"{width}x{height}",
        "runs": runs,
        "cold_nav_to_interactive_wall_ms": _percentiles(cold_nav_samples),
        "cold_nav_to_interactive_inpage_ms": _percentiles(cold_nav_inpage_samples),
        "cold_nav_browser_api_requests": cold_nav_api_counts[0] if cold_nav_api_counts else 0,
        "cold_nav_upstream_http_calls": cold_nav_upstream_counts[0] if cold_nav_upstream_counts else 0,
        "cold_watch_to_screener_ms": tab_data["cold_watch_to_screener_ms"],
        "first_screener_to_watch_ms": tab_data["first_screener_to_watch_ms"],
        "first_back_skeleton_flashed": tab_data["first_back_skeleton_flashed"],
        "warm_watch_to_screener_ms": _percentiles([float(x) for x in tab_data["warm_watch_to_screener_samples_ms"]]),
        "warm_screener_to_watch_ms": _percentiles([float(x) for x in tab_data["warm_screener_to_watch_samples_ms"]]),
        "warm_roundtrip_ms": _percentiles(
            [
                float(a) + float(b)
                for a, b in zip(tab_data["warm_watch_to_screener_samples_ms"], tab_data["warm_screener_to_watch_samples_ms"])
            ]
        ),
        "warm_skeleton_flashes": tab_data["warm_skeleton_flashes"],
        "kline_hover_60_frames": tab_data["kline_hover_60_frames"],
        "console_errors": total_console_errors,
        "max_horizontal_overflow_px": max_overflow_px,
    }


def run_api_and_asset_bench(
    app_port: int,
    reset_cold_fn,
    stub: UpstreamStubServer,
    *,
    runs: int = 15,
) -> dict:
    client = HttpBenchClient("127.0.0.1", app_port)
    try:
        reset_cold_fn()
        client.request("GET", "/api/v2/bootstrap?mode=swing&include_stock=1&code=sh.688256", {"Accept-Encoding": "gzip"})

        def _measure_endpoint(path: str) -> dict:
            cold_ms: list[float] = []
            cold_up_reqs: list[int] = []
            cold_up_conns: list[int] = []
            has_inline_stock = False
            for _ in range(runs):
                reset_cold_fn()
                stub.reset_stats()
                status, hdrs, body, ms = client.request("GET", path, {"Accept-Encoding": "gzip"})
                if status != 200:
                    raise RuntimeError(f"Endpoint {path} failed with status {status}: {body[:200]!r}")
                st = stub.stats()
                cold_ms.append(ms)
                cold_up_reqs.append(st["requests"])
                cold_up_conns.append(st["connections"])
                decoded = _decode_json_body(body, hdrs)
                has_inline_stock = "stock" in decoded and decoded["stock"] is not None

            warm_ms: list[float] = []
            warm_up_reqs: list[int] = []
            for _ in range(runs):
                stub.reset_stats()
                status, hdrs, body, ms = client.request("GET", path, {"Accept-Encoding": "gzip"})
                if status != 200:
                    raise RuntimeError(f"Warm endpoint {path} failed with status {status}")
                st = stub.stats()
                warm_ms.append(ms)
                warm_up_reqs.append(st["requests"])

            _, gz_hdrs, gz_body, _ = client.request("GET", path, {"Accept-Encoding": "gzip"})
            _, _, id_body, _ = client.request("GET", path, {"Accept-Encoding": "identity"})
            return {
                "cold_ms": _percentiles(cold_ms),
                "warm_ms": _percentiles(warm_ms),
                "gzip_bytes": len(gz_body),
                "gzip_encoded": gz_hdrs.get("content-encoding", "identity") == "gzip",
                "identity_bytes": len(id_body),
                "cold_upstream_calls": cold_up_reqs[0] if cold_up_reqs else 0,
                "cold_upstream_new_conns_p50": int(_percentiles([float(x) for x in cold_up_conns])["p50"]),
                "warm_upstream_calls": warm_up_reqs[0] if warm_up_reqs else 0,
                "has_inline_stock": has_inline_stock,
            }

        boot_path = "/api/v2/bootstrap?mode=swing&include_stock=1&code=sh.688256"
        stock_day_path = "/api/v2/stock?code=sh.688256&period=day&mode=swing"
        stock_week_path = "/api/v2/stock?code=sh.688256&period=week&mode=swing"
        screener_path = "/api/v2/screener?pool=hs300&mode=swing"

        boot_metrics = _measure_endpoint(boot_path)
        stock_day_metrics = _measure_endpoint(stock_day_path)
        stock_week_metrics = _measure_endpoint(stock_week_path)
        screener_metrics = _measure_endpoint(screener_path)

        watch_wf_cold_ms: list[float] = []
        watch_wf_up_calls: list[int] = []
        watch_wf_bytes = 0
        for _ in range(runs):
            reset_cold_fn()
            stub.reset_stats()
            t0 = time.perf_counter()
            st1, _, b1, _ = client.request("GET", "/api/auth/session", {"Accept-Encoding": "gzip"})
            if st1 != 200:
                raise RuntimeError(f"/api/auth/session returned {st1}")
            st2, h2, b2, _ = client.request("GET", boot_path, {"Accept-Encoding": "gzip"})
            if st2 != 200:
                raise RuntimeError(f"bootstrap returned {st2}")
            total_b = len(b1) + len(b2)
            boot_json = _decode_json_body(b2, h2)
            if "stock" not in boot_json or boot_json["stock"] is None:
                st3, _, b3, _ = client.request("GET", stock_day_path, {"Accept-Encoding": "gzip"})
                if st3 != 200:
                    raise RuntimeError(f"stock returned {st3}")
                total_b += len(b3)
            watch_wf_cold_ms.append((time.perf_counter() - t0) * 1000.0)
            watch_wf_up_calls.append(stub.stats()["requests"])
            watch_wf_bytes = total_b

        assets_report: dict[str, dict] = {}
        for asset in ("live.js", "live.css"):
            st_id, _, b_id, _ = client.request("GET", f"/{asset}", {"Accept-Encoding": "identity"})
            st_gz, h_gz, b_gz, _ = client.request("GET", f"/{asset}", {"Accept-Encoding": "gzip"})
            if st_id != 200 or st_gz != 200:
                raise RuntimeError(f"Static asset /{asset} failed ({st_id}/{st_gz})")
            etag = h_gz.get("etag")
            probe_tag = etag if etag is not None else '"missing-etag-probe"'
            cond_ms: list[float] = []
            cond_status = 0
            cond_bytes = 0
            for _ in range(runs):
                st_c, _, b_c, ms_c = client.request(
                    "GET",
                    f"/{asset}",
                    {"Accept-Encoding": "gzip", "If-None-Match": probe_tag},
                )
                cond_status = st_c
                cond_bytes = len(b_c)
                cond_ms.append(ms_c)
            assets_report[asset] = {
                "identity_bytes": len(b_id),
                "gzip_transfer_bytes": len(b_gz),
                "content_encoding": h_gz.get("content-encoding", "identity"),
                "etag_present": etag is not None,
                "conditional_status": cond_status,
                "conditional_transfer_bytes": cond_bytes,
                "conditional_ms": _percentiles(cond_ms),
            }

        return {
            "runs": runs,
            "bootstrap_include_stock": boot_metrics,
            "watch_cold_api_waterfall": {
                "cold_ms": _percentiles(watch_wf_cold_ms),
                "upstream_calls": watch_wf_up_calls[0] if watch_wf_up_calls else 0,
                "transfer_bytes": watch_wf_bytes,
            },
            "stock_day": stock_day_metrics,
            "stock_week": stock_week_metrics,
            "screener_hs300": screener_metrics,
            "static_assets": assets_report,
        }
    finally:
        client.close()


def run_real_network_sample(app_port: int, set_feed_fn, orig_http_get) -> dict:
    """对真实公网东方财富/腾讯行情源做小样本冷/热抽样（3 冷 + 5 热）。"""
    client = HttpBenchClient("127.0.0.1", app_port)
    call_counter = {"count": 0}
    counter_lock = threading.Lock()

    def counted_real_get(url: str, timeout: float = 6.5) -> bytes:
        with counter_lock:
            call_counter["count"] += 1
        return orig_http_get(url, timeout=timeout)

    boot_path = "/api/v2/bootstrap?mode=swing&include_stock=1&code=sh.688256"
    stock_path = "/api/v2/stock?code=sh.688256&period=day&mode=swing"
    cold_boot_ms: list[float] = []
    cold_boot_calls: list[int] = []
    warm_boot_ms: list[float] = []
    cold_stock_ms: list[float] = []

    try:
        for _ in range(3):
            set_feed_fn(market_feed.MarketFeed(http_get=counted_real_get))
            with counter_lock:
                call_counter["count"] = 0
            status, _, body, ms = client.request("GET", boot_path, {"Accept-Encoding": "gzip"})
            if status != 200:
                return {"reachable": False, "status": status, "error": body.decode("utf-8", errors="replace")[:200]}
            with counter_lock:
                c = call_counter["count"]
            cold_boot_ms.append(ms)
            cold_boot_calls.append(c)

        for _ in range(5):
            status, _, _, ms = client.request("GET", boot_path, {"Accept-Encoding": "gzip"})
            if status == 200:
                warm_boot_ms.append(ms)

        for _ in range(3):
            set_feed_fn(market_feed.MarketFeed(http_get=counted_real_get))
            status, _, _, ms = client.request("GET", stock_path, {"Accept-Encoding": "gzip"})
            if status == 200:
                cold_stock_ms.append(ms)

        return {
            "reachable": True,
            "cold_samples": len(cold_boot_ms),
            "warm_samples": len(warm_boot_ms),
            "bootstrap_cold_ms": _percentiles(cold_boot_ms),
            "bootstrap_warm_ms": _percentiles(warm_boot_ms),
            "bootstrap_upstream_calls": cold_boot_calls[0] if cold_boot_calls else 0,
            "stock_day_cold_ms": _percentiles(cold_stock_ms),
        }
    except (HTTPError, URLError, TimeoutError, OSError, HTTPException, market_feed.MarketDataError) as exc:
        return {"reachable": False, "error": str(exc)}
    finally:
        client.close()


def _run_internal_worker(app_port: int, ctrl_port: int, stub_port: int) -> None:
    """独立子进程工作台实例：加载 GUANSHI_BENCH_CODE_ROOT 指定版本代码，开放本机控制端口重置冷态或切换真网。"""
    probe_feed = market_feed.MarketFeed()
    probe_vars = vars(probe_feed)
    orig_http_get = (
        probe_vars["_http_get"]
        if "_http_get" in probe_vars and callable(probe_vars["_http_get"])
        else market_feed._default_http_get
    )
    live_counter_lock = threading.Lock()
    live_counter = {"calls": 0}

    def rewrite_to_stub(url: str) -> str:
        parsed = urlsplit(url)
        q = f"?{parsed.query}" if parsed.query else ""
        return f"http://127.0.0.1:{stub_port}/{parsed.netloc}{parsed.path}{q}"

    def stub_http_get(url: str, timeout: float = 6.5) -> bytes:
        return orig_http_get(rewrite_to_stub(url), timeout=timeout)

    def counted_live_get(url: str, timeout: float = 6.5) -> bytes:
        with live_counter_lock:
            live_counter["calls"] += 1
        return orig_http_get(url, timeout=timeout)

    holder = {"feed": market_feed.MarketFeed(http_get=stub_http_get, clock=lambda: FIXED_DT)}
    market_feed.default_feed = lambda: holder["feed"]
    market_feed._DEFAULT_FEED = holder["feed"]

    class CtrlHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args) -> None:
            return

        def _send(self, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            if self.path == "/reset_stub":
                f = market_feed.MarketFeed(http_get=stub_http_get, clock=lambda: FIXED_DT)
                holder["feed"] = f
                market_feed._DEFAULT_FEED = f
                self._send({"ok": True})
                return
            if self.path == "/reset_live":
                with live_counter_lock:
                    live_counter["calls"] = 0
                f = market_feed.MarketFeed(http_get=counted_live_get)
                holder["feed"] = f
                market_feed._DEFAULT_FEED = f
                self._send({"ok": True})
                return
            if self.path == "/live_stats":
                with live_counter_lock:
                    c = live_counter["calls"]
                self._send({"calls": c})
                return
            if self.path == "/cpu_round":
                e_ms, c_ms, csum = _cpu_single_round(1000)
                self._send({"enrich_ms": e_ms, "combined_ms": c_ms, "checksum": csum})
                return
            self._send({"ok": False})

    with tempfile.TemporaryDirectory(prefix="guanshi_worker_db_") as db_dir:
        db_path = Path(db_dir) / "worker.db"
        init_conn = guanshi.connect(str(db_path))
        init_conn.close()

        ctrl_srv = ThreadingHTTPServer(("127.0.0.1", ctrl_port), CtrlHandler)
        threading.Thread(target=ctrl_srv.serve_forever, daemon=True).start()

        live_http.serve(str(db_path), app_port, host="127.0.0.1")


def run_paired_ab_benchmark(
    baseline_dir: Path,
    candidate_dir: Path,
    *,
    runs: int = 15,
    browser_runs: int = 12,
    stub_rtt_ms: float = 60.0,
    screenshot_path: str | None = None,
    skip_real_network: bool = False,
) -> dict:
    """同时启动基线 (port A) 与优化分支 (port B)，严格按 A, B, A, B 交错采样消除系统/网络时间漂移。"""
    stub = UpstreamStubServer(rtt_seconds=stub_rtt_ms / 1000.0)
    stub.start()

    port_a, ctrl_a = _find_free_port(), _find_free_port()
    port_b, ctrl_b = _find_free_port(), _find_free_port()

    script_file = str(Path(__file__).resolve())
    env_a = dict(os.environ, GUANSHI_BENCH_CODE_ROOT=str(baseline_dir.resolve()))
    env_b = dict(os.environ, GUANSHI_BENCH_CODE_ROOT=str(candidate_dir.resolve()))

    proc_a = subprocess.Popen(
        [sys.executable, script_file, "--internal-worker", f"--app-port={port_a}", f"--ctrl-port={ctrl_a}", f"--stub-port={stub.port}"],
        cwd=str(baseline_dir.resolve()),
        env=env_a,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc_b = subprocess.Popen(
        [sys.executable, script_file, "--internal-worker", f"--app-port={port_b}", f"--ctrl-port={ctrl_b}", f"--stub-port={stub.port}"],
        cwd=str(candidate_dir.resolve()),
        env=env_b,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    client_a = HttpBenchClient("127.0.0.1", port_a)
    client_b = HttpBenchClient("127.0.0.1", port_b)
    ctl_a = HttpBenchClient("127.0.0.1", ctrl_a)
    ctl_b = HttpBenchClient("127.0.0.1", ctrl_b)

    def _ctrl(ctl: HttpBenchClient, path: str) -> dict:
        st, _, body, _ = ctl.request("POST", path)
        if st != 200:
            raise RuntimeError(f"Control {path} failed with {st}")
        return json.loads(body.decode("utf-8"))

    try:
        _wait_server_ready(port_a)
        _wait_server_ready(port_b)

        # 预热两侧 SQLite 表结构、连接池及当日基准净值行
        _ctrl(ctl_a, "/reset_stub")
        client_a.request("GET", "/api/v2/bootstrap?mode=swing&include_stock=1&code=sh.688256", {"Accept-Encoding": "gzip"})
        _ctrl(ctl_b, "/reset_stub")
        client_b.request("GET", "/api/v2/bootstrap?mode=swing&include_stock=1&code=sh.688256", {"Accept-Encoding": "gzip"})

        # 1. CPU 微基准交错 A/B（6 轮各 1000 次迭代）
        cpu_a_enrich: list[float] = []
        cpu_a_comb: list[float] = []
        cpu_b_enrich: list[float] = []
        cpu_b_comb: list[float] = []
        csum_a: dict = {}
        csum_b: dict = {}
        for _ in range(6):
            ra = _ctrl(ctl_a, "/cpu_round")
            rb = _ctrl(ctl_b, "/cpu_round")
            cpu_a_enrich.append(float(ra["enrich_ms"]))
            cpu_a_comb.append(float(ra["combined_ms"]))
            csum_a = ra["checksum"]
            cpu_b_enrich.append(float(rb["enrich_ms"]))
            cpu_b_comb.append(float(rb["combined_ms"]))
            csum_b = rb["checksum"]

        cpu_paired = {
            "checksum_equal": csum_a == csum_b,
            "checksum": csum_b,
            "baseline_a": {
                "enrich_1000_ms": _percentiles(cpu_a_enrich),
                "enrich_plus_score_1000_ms": _percentiles(cpu_a_comb),
            },
            "optimized_b": {
                "enrich_1000_ms": _percentiles(cpu_b_enrich),
                "enrich_plus_score_1000_ms": _percentiles(cpu_b_comb),
            },
        }

        # 2. 交错 API 冷/热基准
        def _interleaved_endpoint(path: str) -> dict:
            cold_ms = {"a": [], "b": []}
            cold_reqs = {"a": [], "b": []}
            cold_conns = {"a": [], "b": []}
            inline_stock = {"a": False, "b": False}

            for _ in range(runs):
                for tag, cli, ctl in (("a", client_a, ctl_a), ("b", client_b, ctl_b)):
                    _ctrl(ctl, "/reset_stub")
                    stub.reset_stats()
                    st, hdrs, body, ms = cli.request("GET", path, {"Accept-Encoding": "gzip"})
                    if st != 200:
                        raise RuntimeError(f"[{tag}] {path} returned {st}")
                    s_stat = stub.stats()
                    cold_ms[tag].append(ms)
                    cold_reqs[tag].append(s_stat["requests"])
                    cold_conns[tag].append(s_stat["connections"])
                    dec = _decode_json_body(body, hdrs)
                    inline_stock[tag] = "stock" in dec and dec["stock"] is not None

            warm_ms = {"a": [], "b": []}
            warm_reqs = {"a": [], "b": []}
            for _ in range(runs):
                for tag, cli in (("a", client_a), ("b", client_b)):
                    stub.reset_stats()
                    st, _, _, ms = cli.request("GET", path, {"Accept-Encoding": "gzip"})
                    if st != 200:
                        raise RuntimeError(f"Warm [{tag}] {path} returned {st}")
                    warm_ms[tag].append(ms)
                    warm_reqs[tag].append(stub.stats()["requests"])

            out_pair = {}
            for tag, cli in (("a", client_a), ("b", client_b)):
                _, gz_h, gz_b, _ = cli.request("GET", path, {"Accept-Encoding": "gzip"})
                _, _, id_b, _ = cli.request("GET", path, {"Accept-Encoding": "identity"})
                out_pair["baseline_a" if tag == "a" else "optimized_b"] = {
                    "cold_ms": _percentiles(cold_ms[tag]),
                    "warm_ms": _percentiles(warm_ms[tag]),
                    "gzip_bytes": len(gz_b),
                    "gzip_encoded": gz_h.get("content-encoding", "identity") == "gzip",
                    "identity_bytes": len(id_b),
                    "cold_upstream_calls": cold_reqs[tag][0] if cold_reqs[tag] else 0,
                    "cold_upstream_new_conns_p50": int(_percentiles([float(x) for x in cold_conns[tag]])["p50"]),
                    "warm_upstream_calls": warm_reqs[tag][0] if warm_reqs[tag] else 0,
                    "has_inline_stock": inline_stock[tag],
                }
            return out_pair

        boot_path = "/api/v2/bootstrap?mode=swing&include_stock=1&code=sh.688256"
        stock_day_path = "/api/v2/stock?code=sh.688256&period=day&mode=swing"
        stock_week_path = "/api/v2/stock?code=sh.688256&period=week&mode=swing"
        screener_path = "/api/v2/screener?pool=hs300&mode=swing"

        boot_pair = _interleaved_endpoint(boot_path)
        stock_day_pair = _interleaved_endpoint(stock_day_path)
        stock_week_pair = _interleaved_endpoint(stock_week_path)
        screener_pair = _interleaved_endpoint(screener_path)

        # 完整 #watch 首屏 API 瀑布交错 A/B（A 串行 3 段：session -> bootstrap -> stock；B 并发 1 轮：session || bootstrap?include_stock=1）
        wf_ms = {"a": [], "b": []}
        wf_calls = {"a": [], "b": []}
        wf_conns = {"a": [], "b": []}
        wf_bytes = {"a": 0, "b": 0}
        for _ in range(runs):
            # A: baseline 串行瀑布
            _ctrl(ctl_a, "/reset_stub")
            stub.reset_stats()
            t0 = time.perf_counter()
            _, _, ba1, _ = client_a.request("GET", "/api/auth/session", {"Accept-Encoding": "gzip"})
            _, ha2, ba2, _ = client_a.request("GET", boot_path, {"Accept-Encoding": "gzip"})
            ja2 = _decode_json_body(ba2, ha2)
            ba3 = b""
            if "stock" not in ja2 or ja2["stock"] is None:
                _, _, ba3, _ = client_a.request("GET", stock_day_path, {"Accept-Encoding": "gzip"})
            wf_ms["a"].append((time.perf_counter() - t0) * 1000.0)
            sta = stub.stats()
            wf_calls["a"].append(sta["requests"])
            wf_conns["a"].append(sta["connections"])
            wf_bytes["a"] = len(ba1) + len(ba2) + len(ba3)

            # B: optimized 并发 1-RTT
            _ctrl(ctl_b, "/reset_stub")
            stub.reset_stats()
            res_b: dict[str, bytes] = {}

            def _fetch_b_sess() -> None:
                c = HttpBenchClient("127.0.0.1", port_b)
                try:
                    _, _, bb1, _ = c.request("GET", "/api/auth/session", {"Accept-Encoding": "gzip"})
                    res_b["sess"] = bb1
                finally:
                    c.close()

            t1 = time.perf_counter()
            th = threading.Thread(target=_fetch_b_sess)
            th.start()
            _, hb2, bb2, _ = client_b.request("GET", boot_path, {"Accept-Encoding": "gzip"})
            th.join()
            jb2 = _decode_json_body(bb2, hb2)
            bb3 = b""
            if "stock" not in jb2 or jb2["stock"] is None:
                _, _, bb3, _ = client_b.request("GET", stock_day_path, {"Accept-Encoding": "gzip"})
            wf_ms["b"].append((time.perf_counter() - t1) * 1000.0)
            stb = stub.stats()
            wf_calls["b"].append(stb["requests"])
            wf_conns["b"].append(stb["connections"])
            wf_bytes["b"] = len(res_b["sess"]) + len(bb2) + len(bb3)

        watch_waterfall_pair = {
            "baseline_a": {
                "cold_ms": _percentiles(wf_ms["a"]),
                "upstream_calls": wf_calls["a"][0],
                "upstream_new_conns_p50": int(_percentiles([float(x) for x in wf_conns["a"]])["p50"]),
                "transfer_bytes": wf_bytes["a"],
            },
            "optimized_b": {
                "cold_ms": _percentiles(wf_ms["b"]),
                "upstream_calls": wf_calls["b"][0],
                "upstream_new_conns_p50": int(_percentiles([float(x) for x in wf_conns["b"]])["p50"]),
                "transfer_bytes": wf_bytes["b"],
            },
        }

        # 3. 静态资源交错 A/B
        static_pair: dict[str, dict] = {}
        for asset in ("live.js", "live.css"):
            _, ha_id, ba_id, _ = client_a.request("GET", f"/{asset}", {"Accept-Encoding": "identity"})
            _, ha_gz, ba_gz, _ = client_a.request("GET", f"/{asset}", {"Accept-Encoding": "gzip"})
            _, hb_id, bb_id, _ = client_b.request("GET", f"/{asset}", {"Accept-Encoding": "identity"})
            _, hb_gz, bb_gz, _ = client_b.request("GET", f"/{asset}", {"Accept-Encoding": "gzip"})

            tag_a = ha_gz.get("etag") if ha_gz.get("etag") is not None else '"missing-etag"'
            tag_b = hb_gz.get("etag") if hb_gz.get("etag") is not None else '"missing-etag"'
            c_ms_a: list[float] = []
            c_ms_b: list[float] = []
            st_a_code, bytes_a_cond = 0, 0
            st_b_code, bytes_b_cond = 0, 0
            for _ in range(runs):
                sa, _, bca, msa = client_a.request("GET", f"/{asset}", {"Accept-Encoding": "gzip", "If-None-Match": tag_a})
                sb, _, bcb, msb = client_b.request("GET", f"/{asset}", {"Accept-Encoding": "gzip", "If-None-Match": tag_b})
                st_a_code, bytes_a_cond = sa, len(bca)
                st_b_code, bytes_b_cond = sb, len(bcb)
                c_ms_a.append(msa)
                c_ms_b.append(msb)

            static_pair[asset] = {
                "baseline_a": {
                    "identity_bytes": len(ba_id),
                    "gzip_transfer_bytes": len(ba_gz),
                    "content_encoding": ha_gz.get("content-encoding", "identity"),
                    "conditional_status": st_a_code,
                    "conditional_transfer_bytes": bytes_a_cond,
                    "conditional_ms": _percentiles(c_ms_a),
                },
                "optimized_b": {
                    "identity_bytes": len(bb_id),
                    "gzip_transfer_bytes": len(bb_gz),
                    "content_encoding": hb_gz.get("content-encoding", "identity"),
                    "conditional_status": st_b_code,
                    "conditional_transfer_bytes": bytes_b_cond,
                    "conditional_ms": _percentiles(c_ms_b),
                },
            }

        # 4. Headless Chromium 双视口 (1380x900 & 390x844) 交错 A/B
        session = f"guanshi-ab-{port_b}"
        browser_pair: dict[str, dict] = {}
        with tempfile.TemporaryDirectory(prefix="guanshi_pw_ab_") as tmpdir:
            tmp_p = Path(tmpdir)
            cold_js = tmp_p / "cold_nav.js"
            tab_js = tmp_p / "tab_switch.js"
            _run_pwcli(session, ["open", "about:blank"], timeout=45.0)
            try:
                for vp_label, width, height, nav_iters in (
                    ("desktop_1380x900", 1380, 900, browser_runs),
                    ("mobile_390x844", 390, 844, 6),
                ):
                    wall = {"a": [], "b": []}
                    inpage = {"a": [], "b": []}
                    api_cnt = {"a": 0, "b": 0}
                    up_cnt = {"a": 0, "b": 0}
                    errs = {"a": 0, "b": 0}
                    ovf = {"a": 0, "b": 0}

                    for _ in range(nav_iters):
                        for tag, p_port, ctl in (("a", port_a, ctl_a), ("b", port_b, ctl_b)):
                            cold_js.write_text(_render_cold_js(f"http://127.0.0.1:{p_port}", width, height), encoding="utf-8")
                            _ctrl(ctl, "/reset_stub")
                            stub.reset_stats()
                            raw = _run_pwcli(session, ["run-code", f"--filename={cold_js}", "--raw"], timeout=30.0)
                            d = _parse_pw_json(raw)
                            st_u = stub.stats()
                            wall[tag].append(float(d["wallMs"]))
                            inpage[tag].append(float(d["inPageMs"]))
                            api_cnt[tag] = int(d["apiCount"])
                            up_cnt[tag] = int(st_u["requests"])
                            errs[tag] += int(d["consoleErrorCount"])
                            ovf[tag] = max(ovf[tag], int(d["overflowPx"]))

                    tab_res: dict[str, dict] = {}
                    for tag, p_port, ctl in (("a", port_a, ctl_a), ("b", port_b, ctl_b)):
                        tab_js.write_text(_render_tab_js(f"http://127.0.0.1:{p_port}", width, height, browser_runs), encoding="utf-8")
                        _ctrl(ctl, "/reset_stub")
                        raw_t = _run_pwcli(session, ["run-code", f"--filename={tab_js}", "--raw"], timeout=60.0)
                        td = _parse_pw_json(raw_t)
                        errs[tag] += int(td["console_error_count"])
                        ovf[tag] = max(ovf[tag], int(td["max_overflow_px"]))
                        tab_res[tag] = td

                        if tag == "b" and vp_label == "desktop_1380x900" and screenshot_path is not None:
                            out_png = Path(screenshot_path).resolve()
                            out_png.parent.mkdir(parents=True, exist_ok=True)
                            _run_pwcli(session, ["screenshot", f"--filename={out_png}", "--full-page"], timeout=20.0)

                    vp_summary: dict[str, dict] = {}
                    for tag in ("a", "b"):
                        td = tab_res[tag]
                        w_s = [float(x) for x in td["warm_watch_to_screener_samples_ms"]]
                        w_w = [float(x) for x in td["warm_screener_to_watch_samples_ms"]]
                        vp_summary["baseline_a" if tag == "a" else "optimized_b"] = {
                            "runs": nav_iters,
                            "cold_nav_wall_ms": _percentiles(wall[tag]),
                            "cold_nav_inpage_ms": _percentiles(inpage[tag]),
                            "cold_nav_browser_api_requests": api_cnt[tag],
                            "cold_nav_upstream_http_calls": up_cnt[tag],
                            "cold_watch_to_screener_ms": td["cold_watch_to_screener_ms"],
                            "first_screener_to_watch_ms": td["first_screener_to_watch_ms"],
                            "first_back_skeleton_flashed": td["first_back_skeleton_flashed"],
                            "warm_watch_to_screener_ms": _percentiles(w_s),
                            "warm_screener_to_watch_ms": _percentiles(w_w),
                            "warm_roundtrip_ms": _percentiles([a + b for a, b in zip(w_s, w_w)]),
                            "warm_skeleton_flashes": td["warm_skeleton_flashes"],
                            "warm_total_transitions": len(w_s) + len(w_w),
                            "kline_hover_60_frames": td["kline_hover_60_frames"],
                            "console_errors": errs[tag],
                            "max_horizontal_overflow_px": ovf[tag],
                        }
                    browser_pair[vp_label] = vp_summary
            finally:
                try:
                    _run_pwcli(session, ["close"], timeout=15.0)
                except RuntimeError:
                    pass

        # 5. 真实公网东方财富/腾讯交错 A/B 抽样（5 轮交错冷启动 + 5 轮热命中）
        live_pair = None
        if not skip_real_network:
            live_wf_ms: dict[str, list[float]] = {"a": [], "b": []}
            live_boot_ms: dict[str, list[float]] = {"a": [], "b": []}
            live_warm_ms: dict[str, list[float]] = {"a": [], "b": []}
            live_calls: dict[str, list[int]] = {"a": [], "b": []}
            live_err: str | None = None

            # 先各发 1 次预热远端 Keep-Alive TLS 连接池（仅对支持连接池的 B 生效，A 仍按原实现每次新建 TLS）
            _ctrl(ctl_a, "/reset_live")
            client_a.request("GET", "/api/v2/overview", {"Accept-Encoding": "gzip"})
            _ctrl(ctl_b, "/reset_live")
            client_b.request("GET", "/api/v2/overview", {"Accept-Encoding": "gzip"})

            for _ in range(5):
                # A
                _ctrl(ctl_a, "/reset_live")
                t0 = time.perf_counter()
                sa, ha, ba, msa_boot = client_a.request("GET", boot_path, {"Accept-Encoding": "gzip"})
                if sa != 200:
                    live_err = f"baseline live status {sa}"
                    break
                ja = _decode_json_body(ba, ha)
                if "stock" not in ja or ja["stock"] is None:
                    sa2, _, _, _ = client_a.request("GET", stock_day_path, {"Accept-Encoding": "gzip"})
                    if sa2 != 200:
                        live_err = f"baseline stock status {sa2}"
                        break
                live_wf_ms["a"].append((time.perf_counter() - t0) * 1000.0)
                live_boot_ms["a"].append(msa_boot)
                live_calls["a"].append(int(_ctrl(ctl_a, "/live_stats")["calls"]))

                # B
                _ctrl(ctl_b, "/reset_live")
                t1 = time.perf_counter()
                sb, hb, bb, msb_boot = client_b.request("GET", boot_path, {"Accept-Encoding": "gzip"})
                if sb != 200:
                    live_err = f"optimized live status {sb}"
                    break
                jb = _decode_json_body(bb, hb)
                if "stock" not in jb or jb["stock"] is None:
                    sb2, _, _, _ = client_b.request("GET", stock_day_path, {"Accept-Encoding": "gzip"})
                    if sb2 != 200:
                        live_err = f"optimized stock status {sb2}"
                        break
                live_wf_ms["b"].append((time.perf_counter() - t1) * 1000.0)
                live_boot_ms["b"].append(msb_boot)
                live_calls["b"].append(int(_ctrl(ctl_b, "/live_stats")["calls"]))

            for _ in range(5):
                sa_w, _, _, msa_w = client_a.request("GET", boot_path, {"Accept-Encoding": "gzip"})
                sb_w, _, _, msb_w = client_b.request("GET", boot_path, {"Accept-Encoding": "gzip"})
                if sa_w == 200:
                    live_warm_ms["a"].append(msa_w)
                if sb_w == 200:
                    live_warm_ms["b"].append(msb_w)

            live_pair = {
                "reachable": live_err is None and bool(live_wf_ms["a"]) and bool(live_wf_ms["b"]),
                "error": live_err,
                "baseline_a": {
                    "watch_cold_waterfall_ms": _percentiles(live_wf_ms["a"]),
                    "bootstrap_cold_ms": _percentiles(live_boot_ms["a"]),
                    "bootstrap_warm_ms": _percentiles(live_warm_ms["a"]),
                    "watch_upstream_calls": live_calls["a"][0] if live_calls["a"] else 0,
                },
                "optimized_b": {
                    "watch_cold_waterfall_ms": _percentiles(live_wf_ms["b"]),
                    "bootstrap_cold_ms": _percentiles(live_boot_ms["b"]),
                    "bootstrap_warm_ms": _percentiles(live_warm_ms["b"]),
                    "watch_upstream_calls": live_calls["b"][0] if live_calls["b"] else 0,
                },
            }

        sha_a = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=baseline_dir, capture_output=True, text=True, check=True
        ).stdout.strip()
        sha_b = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=candidate_dir, capture_output=True, text=True, check=True
        ).stdout.strip()

        return {
            "mode": "simultaneous_interleaved_paired_ab",
            "baseline_sha": sha_a,
            "optimized_sha": sha_b,
            "timestamp": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "stub_rtt_ms": stub_rtt_ms,
            "interleaved_runs": runs,
            "cpu_microbench": cpu_paired,
            "watch_cold_api_waterfall": watch_waterfall_pair,
            "bootstrap_include_stock": boot_pair,
            "stock_day": stock_day_pair,
            "stock_week": stock_week_pair,
            "screener_hs300": screener_pair,
            "static_assets": static_pair,
            "browser_ui": browser_pair,
            "real_network_interleaved": live_pair,
        }
    finally:
        client_a.close()
        client_b.close()
        ctl_a.close()
        ctl_b.close()
        proc_a.terminate()
        proc_b.terminate()
        try:
            proc_a.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc_a.kill()
        try:
            proc_b.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc_b.kill()
        stub.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Guanshi 2.0 Performance Benchmark & Paired A/B Suite")
    parser.add_argument("--runs", type=int, default=15, help="API cold/warm sample count (default: 15)")
    parser.add_argument("--browser-runs", type=int, default=12, help="Headless Chromium cold navigation / tab runs")
    parser.add_argument("--stub-rtt-ms", type=float, default=60.0, help="Deterministic upstream HTTP RTT in ms (default: 60)")
    parser.add_argument("--skip-browser", action="store_true", help="Skip headless Chromium benchmark")
    parser.add_argument("--skip-real-network", action="store_true", help="Skip live Eastmoney/Tencent sample")
    parser.add_argument("--screenshot", type=str, default=None, help="Optional PNG path for full-page #watch screenshot")
    parser.add_argument("--output", type=str, default=None, help="Optional path to write JSON benchmark report")
    parser.add_argument("--paired-baseline-dir", type=str, default=None, help="Run simultaneous interleaved paired A/B against baseline dir")
    parser.add_argument("--internal-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--app-port", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--ctrl-port", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--stub-port", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.internal_worker:
        _run_internal_worker(args.app_port, args.ctrl_port, args.stub_port)
        return

    if args.paired_baseline_dir:
        report = run_paired_ab_benchmark(
            Path(args.paired_baseline_dir),
            CODE_ROOT,
            runs=args.runs,
            browser_runs=args.browser_runs,
            stub_rtt_ms=args.stub_rtt_ms,
            screenshot_path=args.screenshot,
            skip_real_network=args.skip_real_network,
        )
        if args.output:
            out_file = Path(args.output)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    git_sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=CODE_ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()

    cpu_report = run_cpu_microbench(iterations=1000)

    stub = UpstreamStubServer(rtt_seconds=args.stub_rtt_ms / 1000.0)
    stub.start()

    probe_feed = market_feed.MarketFeed()
    probe_vars = vars(probe_feed)
    orig_http_get = (
        probe_vars["_http_get"]
        if "_http_get" in probe_vars and callable(probe_vars["_http_get"])
        else market_feed._default_http_get
    )

    def rewrite_to_stub(url: str) -> str:
        parsed = urlsplit(url)
        q = f"?{parsed.query}" if parsed.query else ""
        return f"http://127.0.0.1:{stub.port}/{parsed.netloc}{parsed.path}{q}"

    def stub_http_get(url: str, timeout: float = 6.5) -> bytes:
        return orig_http_get(rewrite_to_stub(url), timeout=timeout)

    active_feed_holder = {"feed": market_feed.MarketFeed(http_get=stub_http_get, clock=lambda: FIXED_DT)}
    orig_default_feed_fn = market_feed.default_feed

    def set_active_feed(new_feed: market_feed.MarketFeed) -> None:
        active_feed_holder["feed"] = new_feed
        market_feed._DEFAULT_FEED = new_feed

    def reset_stub_cold() -> None:
        set_active_feed(market_feed.MarketFeed(http_get=stub_http_get, clock=lambda: FIXED_DT))

    market_feed.default_feed = lambda: active_feed_holder["feed"]
    reset_stub_cold()

    try:
        with tempfile.TemporaryDirectory(prefix="guanshi_bench_db_") as db_dir:
            db_path = Path(db_dir) / "bench.db"
            init_conn = guanshi.connect(str(db_path))
            init_conn.close()

            app_port = _find_free_port()
            srv_thread = threading.Thread(
                target=live_http.serve,
                args=(str(db_path), app_port),
                kwargs={"host": "127.0.0.1"},
                daemon=True,
            )
            srv_thread.start()
            _wait_server_ready(app_port)

            api_report = run_api_and_asset_bench(app_port, reset_stub_cold, stub, runs=args.runs)

            browser_report = None
            if not args.skip_browser:
                browser_report = run_browser_bench(
                    app_port,
                    reset_stub_cold,
                    stub,
                    runs=min(args.browser_runs, 5),
                    screenshot_path=args.screenshot,
                )

            real_net_report = None
            if not args.skip_real_network:
                real_net_report = run_real_network_sample(app_port, set_active_feed, orig_http_get)
    finally:
        market_feed.default_feed = orig_default_feed_fn
        stub.close()

    full_report = {
        "git_sha": git_sha,
        "timestamp": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "stub_rtt_ms": args.stub_rtt_ms,
        "cpu_microbench": cpu_report,
        "stub_api_and_assets": api_report,
        "browser_ui": browser_report,
        "real_network_sample": real_net_report,
    }

    if args.output:
        out_file = Path(args.output)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(json.dumps(full_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(full_report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
