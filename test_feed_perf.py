"""观市 2.0 行情网关与量化指标极速优化专项测试：Keep-Alive+Gzip 连接池、SWR+Singleflight 缓存、并行去瀑布流与 O(N) 指标等价性验证。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import random
import select
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import market_feed
import quant_v2
import test_workbench_v2


def _reference_enrich_bars(raw_bars: list[dict]) -> list[dict]:
    """原始逐根切片参考实现，用于逐字段精确校验 O(N) 优化版输出零偏差。"""
    if not raw_bars:
        return []
    out: list[dict] = []
    closes: list[float] = []
    ema12 = 0.0
    ema26 = 0.0
    dea = 0.0
    k_val = 50.0
    d_val = 50.0
    avg_gain = 0.0
    avg_loss = 0.0
    atr = 0.0

    def _r2(v: float | None) -> float | None:
        if v is None or math.isnan(v) or math.isinf(v):
            return None
        return round(float(v), 2)

    for idx, bar in enumerate(raw_bars):
        close = float(bar["close"])
        high = float(bar["high"])
        low = float(bar["low"])
        open_p = float(bar["open"])
        prev_c = closes[-1] if closes else close
        closes.append(close)

        ma5 = sum(closes[-5:]) / 5.0 if len(closes) >= 5 else None
        ma10 = sum(closes[-10:]) / 10.0 if len(closes) >= 10 else None
        ma20 = sum(closes[-20:]) / 20.0 if len(closes) >= 20 else None
        ma60 = sum(closes[-60:]) / 60.0 if len(closes) >= 60 else None

        if idx == 0:
            ema12 = close
            ema26 = close
            dif = 0.0
            dea = 0.0
        else:
            ema12 = ema12 * (11.0 / 13.0) + close * (2.0 / 13.0)
            ema26 = ema26 * (25.0 / 27.0) + close * (2.0 / 27.0)
            dif = ema12 - ema26
            dea = dea * (8.0 / 10.0) + dif * (2.0 / 10.0)
        macd_hist = (dif - dea) * 2.0

        win_start = max(0, idx - 8)
        low9 = min(float(raw_bars[j]["low"]) for j in range(win_start, idx + 1))
        high9 = max(float(raw_bars[j]["high"]) for j in range(win_start, idx + 1))
        rsv = 50.0 if high9 <= low9 else (close - low9) / (high9 - low9) * 100.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
        j_val = 3.0 * k_val - 2.0 * d_val

        delta = close - prev_c
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        if idx == 0:
            rsi14 = 50.0
        elif idx < 14:
            avg_gain = (avg_gain * (idx - 1) + gain) / idx
            avg_loss = (avg_loss * (idx - 1) + loss) / idx
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsi14 = 100.0 - (100.0 / (1.0 + rs))
        else:
            avg_gain = (avg_gain * 13.0 + gain) / 14.0
            avg_loss = (avg_loss * 13.0 + loss) / 14.0
            rs = avg_gain / avg_loss if avg_loss > 1e-9 else 99.0
            rsi14 = 100.0 - (100.0 / (1.0 + rs))

        tr = max(high - low, abs(high - prev_c), abs(low - prev_c))
        if idx == 0:
            atr = tr
        elif idx < 14:
            atr = (atr * idx + tr) / (idx + 1)
        else:
            atr = (atr * 13.0 + tr) / 14.0

        enriched = dict(bar)
        enriched.update(
            {
                "open": _r2(open_p),
                "close": _r2(close),
                "high": _r2(high),
                "low": _r2(low),
                "ma5": _r2(ma5),
                "ma10": _r2(ma10),
                "ma20": _r2(ma20),
                "ma60": _r2(ma60),
                "macd_dif": round(dif, 3),
                "macd_dea": round(dea, 3),
                "macd_hist": round(macd_hist, 3),
                "kdj_k": round(k_val, 2),
                "kdj_d": round(d_val, 2),
                "kdj_j": round(j_val, 2),
                "rsi14": round(rsi14, 2),
                "atr14": round(atr, 3),
            }
        )
        out.append(enriched)
    return out


class _CountingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls):
        super().__init__(server_address, handler_cls)
        self.lock = threading.Lock()
        self.accepted_connections = 0
        self.request_count = 0
        self.drop_next_reused = False

    def get_request(self):
        conn, addr = super().get_request()
        with self.lock:
            self.accepted_connections += 1
        return conn, addr


class _KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        srv: _CountingHTTPServer = self.server  # type: ignore[assignment]
        with srv.lock:
            srv.request_count += 1
            req_no = srv.request_count
            should_drop = srv.drop_next_reused
            if should_drop:
                srv.drop_next_reused = False

        if should_drop:
            # 模拟服务端主动回收空闲长连接，客户端读取响应行时触发 RemoteDisconnected
            self.close_connection = True
            return

        if self.path == "/error502":
            body = b"bad gateway"
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/bad-gzip":
            raw = b"not-valid-gzip-stream"
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if self.path == "/slow":
            time.sleep(0.25)

        accept_enc = self.headers.get("Accept-Encoding", "")
        payload = json.dumps({"ok": True, "req_no": req_no, "accept_enc": accept_enc}).encode("utf-8")
        if "gzip" in accept_enc:
            compressed = gzip.compress(payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(compressed)))
            self.end_headers()
            self.wfile.write(compressed)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)


class FeedPerfTests(unittest.TestCase):
    def test_breadth_requires_complete_same_day_markets_and_preserves_zero(self):
        feed = market_feed.MarketFeed()
        sh = dict(f12="000001", f104=0, f105=400, f106=0, f124=1764831600, f3=1.02)
        sz = dict(sh, f12="399001", f104=270, f105=0)
        for rows, ok in [([sh, sz], True), ([sh], False), ([sh, dict(sz, f106=None)], False),
                         ([sh, dict(sz, f124=1764745200)], False), ([sh, sh, sz], False)]:
            def load(url, **kwargs):
                return {"data": {"diff": rows if "ulist" in url else []}}
            with self.subTest(rows=rows), mock.patch.object(feed, "_get_em_json", side_effect=load), \
                    mock.patch.object(feed, "_fetch_qq_sectors", return_value=([], [])):
                breadth = feed._load_overview()["breadth"]
                if ok:
                    self.assertEqual([breadth[k] for k in ("up_count","down_count","flat_count")], [270,400,0])
                    self.assertIsNotNone(breadth["temperature"])
                else:
                    for key in ("up_count","down_count","flat_count","temperature","suggested_pos_cap_pct"):
                        self.assertIsNone(breadth[key])
        leading, lagging = market_feed._build_qq_sectors({"sh515880": "~".join([""]*32+["2.93"])})
        self.assertEqual(len(leading)+len(lagging),1)
        self.assertFalse((leading+lagging)[0].get("leader_name"))

    def test_keepalive_pool_reuses_socket_decompresses_gzip_and_retries_stale(self):
        srv = _CountingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        pool = market_feed._KeepAliveHTTPPool(max_per_host=8)
        try:
            base = f"http://127.0.0.1:{port}"
            for i in range(6):
                raw = pool.get(f"{base}/quote?i={i}", timeout=2.0)
                doc = json.loads(raw.decode("utf-8"))
                self.assertTrue(doc["ok"])
                self.assertIn("gzip", doc["accept_enc"])

            # 6 次串行请求应完全复用同一条 TCP 连接
            self.assertEqual(srv.accepted_connections, 1)
            self.assertEqual(srv.request_count, 6)

            # 检验空闲池中的套接字已开启 TCP_NODELAY
            bucket = pool._idle[("http", "127.0.0.1", port, "")]
            self.assertEqual(len(bucket), 1)
            sock = bucket[0].sock
            self.assertIsNotNone(sock)
            assert sock is not None
            self.assertNotEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 0)

            # 模拟对端断开陈旧 keep-alive 连接，连接池须透明新建连接自动重试 1 次成功
            srv.drop_next_reused = True
            recovered = json.loads(pool.get(f"{base}/quote?retry=1", timeout=2.0).decode("utf-8"))
            self.assertTrue(recovered["ok"])
            self.assertEqual(srv.accepted_connections, 2)

            # 非 2xx、损坏的 gzip 与超时须显式抛出 MarketDataError，零静默吞错
            with self.assertRaises(market_feed.MarketDataError):
                pool.get(f"{base}/error502", timeout=2.0)
            with self.assertRaises(market_feed.MarketDataError):
                pool.get(f"{base}/bad-gzip", timeout=2.0)
            with self.assertRaises(market_feed.MarketDataError):
                pool.get(f"{base}/slow", timeout=0.05)
        finally:
            pool.close_all()
            srv.shutdown()
            srv.server_close()

    def test_keepalive_pool_proxy_tunnel_and_no_proxy_bypass(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert_path = Path(tmp) / "cert.pem"
            key_path = Path(tmp) / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-keyout",
                    str(key_path),
                    "-out",
                    str(cert_path),
                    "-days",
                    "1",
                    "-nodes",
                    "-subj",
                    "/CN=external.quote.test",
                    "-addext",
                    "subjectAltName=DNS:external.quote.test",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            http_origin = _CountingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
            http_origin_port = http_origin.server_address[1]
            threading.Thread(target=http_origin.serve_forever, daemon=True).start()

            tls_origin = _CountingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
            tls_origin_port = tls_origin.server_address[1]
            srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            tls_origin.socket = srv_ctx.wrap_socket(tls_origin.socket, server_side=True)
            threading.Thread(target=tls_origin.serve_forever, daemon=True).start()

            proxy_stats = {"connects": 0, "http_forwards": 0, "targets": [], "auths": []}
            proxy_lock = threading.Lock()

            class _TunnelProxyHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args) -> None:
                    return

                def do_CONNECT(self) -> None:
                    with proxy_lock:
                        proxy_stats["connects"] += 1
                        proxy_stats["targets"].append(self.path)
                        proxy_stats["auths"].append(self.headers.get("Proxy-Authorization", ""))
                    upstream = socket.create_connection(("127.0.0.1", tls_origin_port), timeout=3.0)
                    self.send_response(200, "Connection Established")
                    self.end_headers()
                    self.close_connection = True
                    socks = [self.connection, upstream]
                    try:
                        while socks:
                            readable, _, _ = select.select(socks, [], [], 3.0)
                            if not readable:
                                break
                            closed = False
                            for r_sock in readable:
                                data = r_sock.recv(16384)
                                if not data:
                                    closed = True
                                    break
                                dst = upstream if r_sock is self.connection else self.connection
                                dst.sendall(data)
                            if closed:
                                break
                    finally:
                        upstream.close()

                def do_GET(self) -> None:
                    with proxy_lock:
                        proxy_stats["http_forwards"] += 1
                        proxy_stats["targets"].append(self.path)
                        proxy_stats["auths"].append(self.headers.get("Proxy-Authorization", ""))
                    payload = json.dumps(
                        {
                            "proxied_http": True,
                            "target": self.path,
                            "host_hdr": self.headers.get("Host", ""),
                        }
                    ).encode("utf-8")
                    body = gzip.compress(payload)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            proxy_srv = _CountingHTTPServer(("127.0.0.1", 0), _TunnelProxyHandler)
            proxy_port = proxy_srv.server_address[1]
            threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()

            client_ctx = ssl.create_default_context(cafile=str(cert_path))
            pool = market_feed._KeepAliveHTTPPool(max_per_host=8, ssl_context=client_ctx)
            proxy_url = f"http://u1:p1@127.0.0.1:{proxy_port}"
            env_patch = {
                "HTTP_PROXY": proxy_url,
                "HTTPS_PROXY": proxy_url,
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            }
            try:
                with mock.patch.dict(os.environ, env_patch, clear=False):
                    # 1. 127.0.0.1 命中 NO_PROXY 直连，完全不经过代理
                    for i in range(3):
                        direct_doc = json.loads(pool.get(f"http://127.0.0.1:{http_origin_port}/quote?i={i}", timeout=2.0).decode("utf-8"))
                        self.assertTrue(direct_doc["ok"])
                    self.assertEqual(http_origin.accepted_connections, 1)
                    self.assertEqual(proxy_stats["connects"], 0)
                    self.assertEqual(proxy_stats["http_forwards"], 0)

                    # 2. 外部域名 HTTPS 走 CONNECT 隧道 + TLS SNI 校验，且 4 次请求复用同一条隧道长连接
                    for i in range(4):
                        tls_doc = json.loads(pool.get(f"https://external.quote.test:8443/quote?i={i}", timeout=3.0).decode("utf-8"))
                        self.assertTrue(tls_doc["ok"])
                    self.assertEqual(proxy_stats["connects"], 1)
                    self.assertEqual(tls_origin.accepted_connections, 1)
                    self.assertEqual(tls_origin.request_count, 4)
                    self.assertIn("external.quote.test:8443", proxy_stats["targets"])
                    self.assertTrue(all(a.startswith("Basic ") for a in proxy_stats["auths"]))

                    # 3. 外部域名 HTTP 走绝对路径代理转发并复用代理长连接
                    for i in range(3):
                        p_doc = json.loads(pool.get(f"http://external.quote.test:8080/api?x={i}", timeout=3.0).decode("utf-8"))
                        self.assertTrue(p_doc["proxied_http"])
                        self.assertEqual(p_doc["host_hdr"], "external.quote.test:8080")
                        self.assertTrue(p_doc["target"].startswith("http://external.quote.test:8080/api"))
                    self.assertEqual(proxy_stats["http_forwards"], 3)
                    # 1 条 HTTPS CONNECT 隧道连接 + 1 条 HTTP 转发长连接 = 代理总共仅受理 2 条 TCP 连接
                    self.assertEqual(proxy_srv.accepted_connections, 2)
            finally:
                pool.close_all()
                proxy_srv.shutdown()
                proxy_srv.server_close()
                tls_origin.shutdown()
                tls_origin.server_close()
                http_origin.shutdown()
                http_origin.server_close()

    def test_ttl_cache_swr_zero_block_and_singleflight_coalescing(self):
        clock_val = [100.0]
        cache = market_feed._TTLCache(time_fn=lambda: clock_val[0])

        calls = 0
        call_lock = threading.Lock()
        bg_done = threading.Event()

        def loader() -> dict:
            nonlocal calls
            time.sleep(0.05)
            with call_lock:
                calls += 1
                seq = calls
            if seq >= 2:
                bg_done.set()
            return {"version": seq}

        # 1. 冷未命中高并发访问：16 个并发线程应合并为唯一 1 次上游调用
        with ThreadPoolExecutor(max_workers=16) as ex:
            futs = [ex.submit(cache.get_or_load, "ov", loader, 5.0, 30.0) for _ in range(16)]
            vals = [f.result() for f in futs]
        self.assertEqual(calls, 1)
        self.assertTrue(all(v == {"version": 1} for v in vals))

        # 2. Fresh 窗口内 (<0.05ms 内存直返)
        clock_val[0] = 103.0
        t0 = time.perf_counter()
        v_fresh = cache.get_or_load("ov", loader, 5.0, 30.0)
        fresh_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(v_fresh, {"version": 1})
        self.assertEqual(calls, 1)
        self.assertLess(fresh_ms, 1.0)

        # 3. Stale 窗口内 (fresh_exp <= now < stale_exp)：立即返回旧值 (0ms 阻塞)，后台单飞刷新且去重
        clock_val[0] = 110.0
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=12) as ex:
            stale_vals = [ex.submit(cache.get_or_load, "ov", loader, 5.0, 30.0).result() for _ in range(12)]
        stale_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(all(v == {"version": 1} for v in stale_vals))
        self.assertLess(stale_ms, 20.0)  # 远小于 loader 的 50ms 延迟，证明零阻塞返回

        self.assertTrue(bg_done.wait(timeout=2.0))
        time.sleep(0.01)
        self.assertEqual(calls, 2)
        self.assertEqual(cache.get_or_load("ov", loader, 5.0, 30.0), {"version": 2})

        # 校验后台线程池的工作线程均为 daemon
        self.assertTrue(all(t.daemon for t in market_feed._SWR_EXECUTOR._threads))

    def test_parallel_market_overview_and_stock_detail_and_chart(self):
        call_urls: list[str] = []
        url_lock = threading.Lock()

        kline_rows = [
            f"2026-11-{(i % 28) + 1:02d},580.00,{582.0 + i * 0.5:.2f},{586.0 + i * 0.5:.2f},{578.0 + i * 0.5:.2f},90000,5200000000,1.4,0.8,4.2,2.1"
            for i in range(80)
        ]

        def stub_60ms(url: str, timeout: float = 6.5) -> bytes:
            with url_lock:
                call_urls.append(url)
            time.sleep(0.060)
            if "ulist.np/get" in url:
                return json.dumps(
                    {
                        "data": {
                            "diff": [
                                {"f12": "000001", "f13": 1, "f14": "上证指数", "f2": 3620.5, "f3": 0.51, "f4": 18.2, "f6": 8.2e11, "f104": 1800, "f105": 500, "f106": 60, "f124": 1764831600},
                                {"f12": "399001", "f13": 0, "f14": "深证成指", "f2": 10820.0, "f3": 0.89, "f4": 95.0, "f6": 9.6e11, "f104": 1620, "f105": 1060, "f106": 60, "f124": 1764831600},
                            ]
                        }
                    }
                ).encode("utf-8")
            if "clist/get" in url and "m:90+s:4" in url:
                sectors = [
                    {"f12": f"BK{1000 + i}", "f14": f"行业{i}", "f2": 100 + i, "f3": round(4.5 - i * 0.5, 2), "f128": "寒武纪", "f140": "688256", "f141": 1, "f136": 5.2}
                    for i in range(15)
                ]
                sectors.append({"f12": "BK9999", "f14": "停牌板块", "f2": "-", "f3": "-", "f128": "-", "f140": "", "f141": 0, "f136": "-"})
                return json.dumps({"data": {"diff": sectors}}).encode("utf-8")
            if "qt/stock/get" in url:
                return json.dumps(
                    {
                        "data": {
                            "f58": "寒武纪",
                            "f43": 600.0,
                            "f60": 588.0,
                            "f46": 592.0,
                            "f44": 612.0,
                            "f45": 586.0,
                            "f47": 95000,
                            "f48": 5.7e9,
                            "f50": 1.42,
                            "f51": 705.6,
                            "f52": 470.4,
                            "f86": 1764831600,
                            "f116": 2.5e11,
                            "f117": 2.5e11,
                            "f127": "半导体",
                            "f162": 85.0,
                            "f167": 26.0,
                            "f168": 2.8,
                            "f169": 12.0,
                            "f170": 2.04,
                            "f173": 22.4,
                            "f183": 4.52e9,
                            "f184": 96.0,
                            "f185": 115.0,
                            "f186": 58.2,
                        }
                    }
                ).encode("utf-8")
            if "stock/kline/get" in url:
                return json.dumps({"data": {"klines": kline_rows}}).encode("utf-8")
            raise AssertionError(f"未预期 URL: {url}")

        feed = market_feed.MarketFeed(
            http_get=stub_60ms,
            clock=lambda: datetime(2026, 12, 4, 14, 0, tzinfo=market_feed.SHANGHAI),
        )

        # Cold market_overview: 2 个请求并行 1-RTT (<115ms，远小于旧版 3 串行 180ms+)
        t0 = time.perf_counter()
        ov = feed.market_overview()
        cold_ov_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(cold_ov_ms, 125.0)
        self.assertEqual(len(call_urls), 2)
        self.assertEqual(len(ov["leading_sectors"]), 6)
        self.assertEqual(ov["leading_sectors"][0]["board_code"], "BK1000")
        self.assertEqual(len(ov["lagging_sectors"]), 4)
        # 最弱行业排第一，且已剔除 f3="-" 的无效板块
        self.assertEqual([s["board_code"] for s in ov["lagging_sectors"]], ["BK1014", "BK1013", "BK1012", "BK1011"])

        # Cold stock_detail_and_chart (period="week"): detail + day K + week K 三路并行 1-RTT (<125ms，远小于串行 180ms+)
        call_urls.clear()
        t0 = time.perf_counter()
        detail, day_chart, week_chart = feed.stock_detail_and_chart("688256", period="week", limit=80)
        cold_sdc_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(cold_sdc_ms, 130.0)
        self.assertEqual(len(call_urls), 3)
        self.assertEqual(detail["code"], "sh.688256")
        self.assertEqual(day_chart["period"], "day")
        self.assertEqual(week_chart["period"], "week")
        self.assertEqual(len(day_chart["bars"]), 80)

        # FakeMarketFeed 子类兼容性校验
        fake = test_workbench_v2.FakeMarketFeed(datetime(2026, 12, 4, 20, 0, tzinfo=market_feed.SHANGHAI), "2026-12-04")
        f_det, f_day, f_intra = fake.stock_detail_and_chart("sh.688256", period="intraday", limit=160)
        self.assertEqual(f_det["name"], "寒武纪")
        self.assertEqual(f_day["period"], "day")
        self.assertEqual(f_intra["period"], "intraday")

    def test_quant_v2_enrich_bars_exact_equivalence_and_edge_cases(self):
        self.assertEqual(quant_v2.enrich_bars([]), [])

        for length in (1, 4, 5, 9, 10, 14, 15, 20, 60, 160):
            bars = test_workbench_v2._make_bars(100.0, length, 0.65)
            self.assertEqual(quant_v2.enrich_bars(bars), _reference_enrich_bars(bars))

        # 平盘一字板序列 (high == low)
        flat_bars = [
            {"date": f"2026-10-{i + 1:02d}", "open": 25.50, "close": 25.50, "high": 25.50, "low": 25.50, "volume": 1000.0}
            for i in range(25)
        ]
        self.assertEqual(quant_v2.enrich_bars(flat_bars), _reference_enrich_bars(flat_bars))

        # 含 NaN/Inf 的非有限边界输入保持完全一致
        nan_bars = test_workbench_v2._make_bars(50.0, 15, 0.4)
        nan_bars[3]["open"] = float("nan")
        self.assertEqual(quant_v2.enrich_bars(nan_bars), _reference_enrich_bars(nan_bars))

        # 100 组随机波动序列（含 .xx5 半分位边界）逐根逐字段完全一致
        rng = random.Random(20261206)
        for _ in range(100):
            n = rng.randint(2, 200)
            series = test_workbench_v2._make_bars(rng.uniform(2.5, 1800.0), n, rng.uniform(-1.8, 1.8))
            for item in series:
                c = round(item["close"] + rng.choice((-0.005, 0.0, 0.005, rng.uniform(-2.0, 2.0))), 3)
                c = max(1.0, c)
                o = max(1.0, round(item["open"] + rng.uniform(-1.0, 1.0), 3))
                h = round(max(o, c) + rng.uniform(0.0, 3.0), 3)
                l = max(0.5, round(min(o, c) - rng.uniform(0.0, 3.0), 3))
                item["open"], item["close"], item["high"], item["low"] = o, c, h, l
            self.assertEqual(quant_v2.enrich_bars(series), _reference_enrich_bars(series))

    def test_eastmoney_circuit_breaker_skips_em_and_populates_qq_sectors(self):
        mono = [1000.0]
        em_healthy = [False]
        em_calls: list[str] = []
        qq_calls: list[str] = []
        lock = threading.Lock()

        def _qq_quote_line(qq_sym: str, name: str, price: float, pct: float, amt_yuan: float = 5.6e9) -> str:
            prev_c = round(price / (1.0 + pct / 100.0), 2)
            chg = round(price - prev_c, 2)
            high_p = round(max(price, prev_c) * 1.015, 2)
            low_p = round(min(price, prev_c) * 0.985, 2)
            code6 = qq_sym[2:]
            return (
                f'v_{qq_sym}="1~{name}~{code6}~{price:.2f}~{prev_c:.2f}~{prev_c:.2f}~120000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~~'
                f'20261204150000~{chg:.2f}~{pct:.2f}~{high_p:.2f}~{low_p:.2f}~{price:.2f}/120000/{amt_yuan:.0f}~120000~{amt_yuan / 10000:.0f}~2.35~24.5~~{high_p:.2f}~{low_p:.2f}~3.1~820.0~820.0~3.2~{round(prev_c * 1.1, 2):.2f}~{round(prev_c * 0.9, 2):.2f}~1.38";'
            )

        def stub_http(url: str, timeout: float = 6.5) -> bytes:
            if "eastmoney.com" in url:
                with lock:
                    em_calls.append(url)
                if not em_healthy[0]:
                    raise market_feed.MarketDataError("Remote end closed connection without response")
                if "qt/stock/get" in url:
                    return json.dumps(
                        {
                            "data": {
                                "f58": "贵州茅台",
                                "f43": 1520.0,
                                "f60": 1500.0,
                                "f46": 1505.0,
                                "f44": 1530.0,
                                "f45": 1498.0,
                                "f47": 35000,
                                "f48": 5.3e9,
                                "f50": 1.25,
                                "f51": 1650.0,
                                "f52": 1350.0,
                                "f86": 1764831600,
                                "f116": 1.9e12,
                                "f117": 1.9e12,
                                "f127": "酿酒行业",
                                "f162": 22.0,
                                "f167": 7.5,
                                "f168": 0.35,
                                "f169": 20.0,
                                "f170": 1.33,
                                "f173": 30.2,
                            }
                        }
                    ).encode("utf-8")
                raise AssertionError(f"未预期东财 URL: {url}")

            with lock:
                qq_calls.append(url)
            if "qt.gtimg.cn/q=" in url:
                q_syms = url.split("q=", 1)[1].split(",")
                lines = []
                for idx, sym in enumerate(q_syms):
                    pct = round(3.8 - idx * 0.45, 2)
                    lines.append(_qq_quote_line(sym, f"标的{sym}", 100.0 + idx, pct, (300 - idx) * 1e8))
                return "\n".join(lines).encode("gbk")
            if "web.ifzq.gtimg.cn/appstock/app/fqkline/get" in url:
                rows = [
                    [f"2026-11-{(i % 28) + 1:02d}", "1480.0", f"{1485.0 + i:.2f}", f"{1492.0 + i:.2f}", f"{1475.0 + i:.2f}", "32000"]
                    for i in range(40)
                ]
                return json.dumps({"data": {"sh600519": {"qfqday": rows}}}).encode("utf-8")
            if "web.ifzq.gtimg.cn/appstock/app/minute/query" in url:
                return json.dumps(
                    {
                        "data": {
                            "sh600519": {
                                "qt": {"sh600519": ["1", "贵州茅台", "600519", "1510.0", "1500.0"]},
                                "data": {"data": ["0930 1502.0 1200 180240000", "0931 1510.0 2600 391640000"]},
                            }
                        }
                    }
                ).encode("utf-8")
            if "smartbox.gtimg.cn" in url:
                return b'v_hint="sh~600519~\\u8d35\\u5dde\\u8305\\u53f0~gzmt~GP-A^sz~000858~\\u4e94\\u7cae\\u6db2~wly~GP-A"'
            if "000300cons.xls" in url:
                return b"XLS_300"
            raise AssertionError(f"未预期备用 URL: {url}")

        sheet_300 = mock.Mock(nrows=6)
        sheet_300.row_values.return_value = ["日期Date", "成份券代码Constituent Code", "交易所Exchange"]
        sheet_300.cell_value.side_effect = lambda r, c: [
            "20261204",
            f"{600000 + r:06d}",
            "上海证券交易所",
        ][c]

        feed = market_feed.MarketFeed(
            http_get=stub_http,
            clock=lambda: datetime(2026, 12, 4, 14, 30, tzinfo=market_feed.SHANGHAI),
            time_fn=lambda: mono[0],
            em_cooldown_seconds=180.0,
        )

        with mock.patch("xlrd.open_workbook") as mock_xlrd:
            mock_xlrd.return_value.sheet_by_index.return_value = sheet_300

            # 1. 首次 stock_detail 触发东财异常并立即开启 180s 熔断，回退 batch_quotes 时已不再二次请求东财
            det = feed.stock_detail("sh.600519")
            self.assertEqual(det["code"], "sh.600519")
            self.assertTrue(feed._is_em_in_cooldown())
            em_count_after_trip = len(em_calls)
            self.assertEqual(em_count_after_trip, 1)

            # 2. 熔断冷却期内，overview / stock_chart(day+intraday) / batch_quotes / search_stocks / pool_snapshot 零东财请求
            mono[0] = 1050.0
            qq_before_ov = len(qq_calls)
            ov = feed.market_overview()
            self.assertEqual(len(em_calls), em_count_after_trip)
            # 熔断期内 overview 单次批量请求同时拉回 4 大指数 + 领涨/领跌行业
            self.assertEqual(len(qq_calls) - qq_before_ov, 1)
            self.assertEqual(len(ov["indices"]), 4)
            self.assertEqual(len(ov["leading_sectors"]), 6)
            self.assertEqual(len(ov["lagging_sectors"]), 4)
            self.assertGreater(ov["leading_sectors"][0]["pct_change"], ov["lagging_sectors"][0]["pct_change"])
            self.assertTrue(all(s["leader_code"] is None and s["proxy"] for s in ov["leading_sectors"]))
            self.assertFalse(ov["breadth"]["available"])
            self.assertIsNone(ov["breadth"]["suggested_pos_cap_pct"])

            day_chart = feed.stock_chart("sh.600519", period="day", limit=40)
            self.assertEqual(len(day_chart["bars"]), 40)
            intra_chart = feed.stock_chart("sh.600519", period="intraday")
            self.assertEqual(len(intra_chart["points"]), 2)
            bq = feed.batch_quotes(["sh.600036", "sz.002594"])
            self.assertEqual(set(bq.keys()), {"sh.600036", "sz.002594"})
            found = feed.search_stocks("600519", limit=5)
            self.assertEqual(found[0]["code"], "sh.600519")
            self.assertEqual(found[0]["name"], "贵州茅台")
            pool_rows = feed.pool_snapshot("hs300")
            self.assertEqual(len(pool_rows), 5)
            # 全程 0 次额外东财请求
            self.assertEqual(len(em_calls), em_count_after_trip)

            # 3. 超过 180s 熔断窗口后东财恢复，自动切回主源
            mono[0] = 1200.0
            em_healthy[0] = True
            self.assertFalse(feed._is_em_in_cooldown())
            det_recovered = feed.stock_detail("sh.600519")
            self.assertEqual(det_recovered["industry"], "酿酒行业")
            self.assertGreater(len(em_calls), em_count_after_trip)

    def test_pool_snapshot_csindex_and_tencent_failover_all_pools(self):
        qq_batches: list[int] = []
        lock = threading.Lock()

        def stub_failover(url: str, timeout: float = 6.5) -> bytes:
            if "eastmoney.com" in url:
                raise market_feed.MarketDataError("Eastmoney connection reset")
            if "000300cons.xls" in url:
                return b"CONS_300"
            if "000905cons.xls" in url:
                return b"CONS_500"
            if "000688cons.xls" in url:
                return b"CONS_688"
            if "931643cons.xls" in url:
                raise market_feed.MarketDataError("931643 CDN temporary 404")
            if "qt.gtimg.cn/q=" in url:
                syms = url.split("q=", 1)[1].split(",")
                with lock:
                    qq_batches.append(len(syms))
                lines = []
                for sym in syms:
                    c6 = sym[2:]
                    rank_num = int(c6[-3:])
                    price = 20.0 + (rank_num % 80) * 0.5
                    prev_c = round(price / 1.02, 2)
                    amt = float((1000 - rank_num) * 10_000_000)
                    lines.append(
                        f'v_{sym}="1~样本{c6}~{c6}~{price:.2f}~{prev_c:.2f}~{prev_c:.2f}~80000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~~'
                        f'20261204150000~{price - prev_c:.2f}~2.00~{price * 1.01:.2f}~{prev_c * 0.99:.2f}~{price:.2f}/80000/{amt:.0f}~80000~{amt / 10000:.0f}~2.5~18.5~~0~0~2.0~320.0~320.0~2.1~{prev_c * 1.1:.2f}~{prev_c * 0.9:.2f}~1.45";'
                    )
                return "\n".join(lines).encode("gbk")
            raise AssertionError(f"未预期 URL: {url}")

        def _make_sheet(prefix_num: int, count: int, exch: str):
            sh = mock.Mock(nrows=count + 1)
            sh.row_values.return_value = ["日期Date", "成份券代码Constituent Code", "交易所Exchange"]
            sh.cell_value.side_effect = lambda r, c: ["20261204", f"{prefix_num + r:06d}", exch][c]
            return sh

        sheets = {
            b"CONS_300": _make_sheet(600000, 130, "上海证券交易所"),
            b"CONS_500": _make_sheet(500, 120, "深圳证券交易所"),
            b"CONS_688": _make_sheet(688000, 50, "上海证券交易所"),
        }

        def fake_open_wb(*, file_contents: bytes):
            wb = mock.Mock()
            wb.sheet_by_index.return_value = sheets[file_contents]
            return wb

        feed = market_feed.MarketFeed(
            http_get=stub_failover,
            clock=lambda: datetime(2026, 12, 4, 15, 5, tzinfo=market_feed.SHANGHAI),
        )
        import db_backend
        import workbench_v2

        mem_db = db_backend.connect_sqlite(":memory:")
        try:
            with mock.patch("xlrd.open_workbook", side_effect=fake_open_wb):
                hs = workbench_v2.screen_pool(mem_db, pool="hs300", mode="swing", feed=feed)
                self.assertEqual(hs["total_count"], 130)
                self.assertEqual(len(hs["rows"]), 120)
                # 130 只股票按 55 股/批切分为 [55, 55, 20] 并发请求
                self.assertTrue(all(sz <= 55 for sz in qq_batches))

                zz = workbench_v2.screen_pool(mem_db, pool="zz500", mode="trend", feed=feed)
                self.assertEqual(zz["total_count"], 120)

                # kccy 在 931643 异常时合并 000688(50只) + 双创龙头兜底名单
                kc = workbench_v2.screen_pool(mem_db, pool="kccy", mode="swing", feed=feed)
                self.assertGreaterEqual(kc["total_count"], 75)

                # active 合并 000300 + 000688 并按成交额降序截取前 150 只
                ac = workbench_v2.screen_pool(mem_db, pool="active", mode="swing", feed=feed)
                self.assertEqual(ac["total_count"], 150)

                # 热缓存二次 screen_pool 复用已打分快照 (<1ms)
                t0 = time.perf_counter()
                hs_warm = workbench_v2.screen_pool(mem_db, pool="hs300", mode="swing", feed=feed)
                warm_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(hs_warm["total_count"], 130)
                self.assertLess(warm_ms, 2.0)
        finally:
            mem_db.close()

    def test_datacenter_fundamentals_and_qq_pe52_during_em_cooldown(self):
        em_push2_calls: list[str] = []
        dc_calls: list[str] = []

        def stub_http(url: str, timeout: float = 6.5) -> bytes:
            if "push2.eastmoney.com" in url or "push2his.eastmoney.com" in url:
                em_push2_calls.append(url)
                raise market_feed.MarketDataError("push2 reset")
            if "datacenter-web.eastmoney.com" in url:
                dc_calls.append(url)
                return json.dumps(
                    {
                        "result": {
                            "data": [
                                {
                                    "SECUCODE": "688256.SH",
                                    "BOARD_NAME": "半导体",
                                    "WEIGHTAVG_ROE": 27.73,
                                    "XSMLL": 56.53,
                                    "YSTZ": 106.76,
                                    "SJLTZ": 131.49,
                                }
                            ]
                        }
                    }
                ).encode("utf-8")
            if "qt.gtimg.cn/q=sh688256" in url:
                fields = ["1", "寒武纪", "688256", "1010.99", "1035.90", "1045.00", "11686817"]
                fields.extend(["0"] * 23)
                fields.extend([
                    "20261204161453", "-24.91", "-2.40", "1060.00", "1009.01",
                    "1010.99/11686817/12052417419", "11686817", "1205242", "1.86", "152.49",
                    "", "1060.00", "1009.01", "4.92", "6357.65", "6357.65", "42.04",
                    "1243.08", "828.72", "0.79", "-497", "1031.28", "128.37",
                ])
                return f'v_sh688256="{"~".join(fields)}";'.encode("gbk")
            if "web.ifzq.gtimg.cn/appstock/app/fqkline/get" in url:
                bars = [[f"2026-09-{i:02d}", "900.0", f"{900.0 + i * 2:.2f}", "960.0", "890.0", "1000"] for i in range(1, 10)]
                return json.dumps({"code": 0, "data": {"sh688256": {"qfqday": bars}}}).encode("utf-8")
            raise AssertionError(f"未预期 URL: {url}")

        feed = market_feed.MarketFeed(
            http_get=stub_http,
            clock=lambda: datetime(2026, 12, 4, 15, 5, tzinfo=market_feed.SHANGHAI),
            enable_datacenter_funda=True,
        )
        det = feed.stock_detail("sh.688256")
        self.assertTrue(feed._is_em_in_cooldown())
        self.assertAlmostEqual(det["pe_dynamic"], 128.37)
        self.assertEqual(det["industry"], "半导体")
        self.assertAlmostEqual(det["roe"], 27.73)
        self.assertAlmostEqual(det["gross_margin"], 56.53)
        self.assertAlmostEqual(det["revenue_yoy"], 106.76)
        self.assertAlmostEqual(det["net_profit_yoy"], 131.49)
        self.assertEqual(len(em_push2_calls), 1)
        self.assertEqual(len(dc_calls), 1)

        # 日线拉取后自动写入多日涨幅缓存，供同实例报价复用
        feed.stock_chart("sh.688256", "day", 60)
        cached_item = {"code": "sh.688256"}
        feed._enrich_items_meta([cached_item], fetch_funda=True)
        self.assertIn("chg_5d", cached_item)
        self.assertEqual(len(dc_calls), 1)

    def test_ifzq_waf_501_fails_over_to_proxy_finance_qq(self):
        calls: list[str] = []

        def stub_http(url: str, timeout: float = 6.5) -> bytes:
            calls.append(url)
            if "push2his.eastmoney.com" in url:
                raise market_feed.MarketDataError("push2his unavailable")
            if "web.ifzq.gtimg.cn" in url:
                raise market_feed.MarketDataError("行情接口请求失败：HTTP 501 Not Implemented")
            if "proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get" in url:
                bars = [[f"2026-09-{i:02d}", "100.0", f"{100.0 + i:.2f}", "110.0", "98.0", "5000"] for i in range(1, 15)]
                key = "sh000300" if "sh000300" in url else "sh688256"
                return json.dumps({"code": 0, "data": {key: {"day" if key == "sh000300" else "qfqday": bars}}}).encode("utf-8")
            if "proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query" in url:
                return json.dumps(
                    {
                        "code": 0,
                        "data": {
                            "sh688256": {
                                "qt": {"sh688256": ["1", "寒武纪", "688256", "1010.0", "1000.0"]},
                                "data": {"data": ["0930 1005.0 100 10050000", "0931 1010.0 200 20150000"]},
                            }
                        },
                    }
                ).encode("utf-8")
            raise AssertionError(f"未预期 URL: {url}")

        feed = market_feed.MarketFeed(
            http_get=stub_http,
            clock=lambda: datetime(2026, 12, 4, 15, 5, tzinfo=market_feed.SHANGHAI),
        )
        chart = feed.stock_chart("sh.688256", "day", 30)
        self.assertEqual(len(chart["bars"]), 14)
        self.assertTrue(feed._is_ifzq_in_cooldown())
        web_calls_before = sum(1 for u in calls if "web.ifzq.gtimg.cn" in u)
        intra = feed.stock_chart("sh.688256", "intraday")
        self.assertEqual(len(intra["points"]), 2)
        bench = feed.benchmark_bars(30)
        self.assertEqual(len(bench), 14)
        # 触发 WAF 501 熔断后，后续分时与基准K线直接走 proxy.finance.qq.com，不再重试已受限节点
        self.assertEqual(sum(1 for u in calls if "web.ifzq.gtimg.cn" in u), web_calls_before)

    def test_overview_sectors_reuse_ttl_clear_cooldown_and_conservative_validation(self):
        def _valid_rows(n: int = 90) -> list[dict]:
            return [
                {
                    "f12": f"BK{1000 + i}",
                    "f14": f"行业{i:02d}",
                    "f2": 1000 + i,
                    "f3": 0.0 if i == 0 else round(5.0 - i * 0.1, 2),
                    "f128": "领涨股",
                    "f140": "600519",
                    "f141": 1,
                    "f136": 2.5,
                }
                for i in range(n)
            ]

        idx_payload = json.dumps({
            "data": {
                "diff": [
                    {"f12": "000001", "f13": 1, "f14": "上证指数", "f2": 3600.0, "f3": 0.5, "f4": 18.0, "f6": 8e11, "f104": 1800, "f105": 800, "f106": 50, "f124": 1764831600},
                ]
            }
        }).encode("utf-8")

        def _make_feed(data_ref: dict, mono: list[float], calls: list[str]) -> market_feed.MarketFeed:
            def stub_http(url: str, timeout: float = 5.0) -> bytes:
                calls.append(url)
                if "ulist.np/get" in url:
                    return idx_payload
                if "clist/get" in url and "m:90+s:4" in url:
                    payload = data_ref["pz86"] if ("pz=86" in url and "pz86" in data_ref) else data_ref["overview"]
                    return json.dumps({"data": payload}).encode("utf-8")
                if "qt.gtimg.cn/q=" in url:
                    return b'v_sh688256="1~\\xba\\xae\\xce\\xe4\\xbc\\xcd~688256~600~588~592~1000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261204150000~12~2.04~612~586~600/1000/600000";'
                raise AssertionError(f"未预期 URL: {url}")

            return market_feed.MarketFeed(
                http_get=stub_http,
                clock=lambda: datetime(2026, 12, 4, 14, 0, tzinfo=market_feed.SHANGHAI),
                time_fn=lambda: mono[0],
                em_cooldown_seconds=180.0,
            )

        # 1. 有效复用（8 秒内零二次 clist 请求、返回克隆、严格扣减 30s/300s 寿命且受 _cache.clear() 管理）
        mono = [100.0]
        calls: list[str] = []
        rows90 = _valid_rows(90)
        data_ref = {"overview": {"total": 90, "diff": rows90}}
        feed = _make_feed(data_ref, mono, calls)

        feed.market_overview()
        self.assertEqual(sum("clist/get" in u for u in calls), 1)
        mono[0] = 105.0
        secs = feed.list_sectors()
        self.assertEqual(sum("clist/get" in u for u in calls), 1)
        self.assertEqual(len(secs), 86)
        self.assertEqual(secs[0]["board_code"], "BK1000")
        self.assertEqual(secs[0]["pct_change"], 0.0)
        secs[0]["name"] = "被修改"
        self.assertEqual(feed.list_sectors(1)[0]["name"], "行业00")

        mono[0] = 129.9
        self.assertEqual(feed._cache.inspect("sectors:list")[0], "fresh")
        mono[0] = 130.0
        self.assertEqual(feed._cache.inspect("sectors:list")[0], "stale")
        mono[0] = 400.0
        self.assertEqual(feed._cache.inspect("sectors:list")[0], "miss")

        # _cache.clear() 同步清除短存复用键
        mono[0] = 500.0
        calls.clear()
        feed.market_overview()
        feed._cache.clear()
        feed.list_sectors()
        self.assertEqual(sum("pz=86" in u for u in calls), 1)

        # 2. 超过 8 秒复用窗口必须回退原 pz=86 请求；熔断后不得复用旧东财短存，维持腾讯路径
        mono[0] = 600.0
        calls.clear()
        feed._cache.clear()
        feed.market_overview()
        mono[0] = 608.0
        feed.list_sectors()
        self.assertEqual(sum("pz=86" in u for u in calls), 1)

        mono[0] = 700.0
        calls.clear()
        feed._cache.clear()
        feed.market_overview()
        feed._trip_em_cooldown()
        mono[0] = 701.0
        qq_secs = feed.list_sectors()
        self.assertEqual(sum("pz=86" in u for u in calls), 0)
        self.assertTrue(any("qt.gtimg.cn" in u for u in calls))
        self.assertTrue(len(qq_secs) > 0)

        # 3. 较旧采集时刻不得覆盖更新结果
        mono[0] = 1000.0
        feed._cache.clear()
        for captured_at in (1000.0, 999.0):
            feed._cache.set(
                market_feed._EM_SECTOR_REUSE_KEY,
                (captured_at, tuple(rows90[:86])),
                8.0,
                should_replace=lambda prev: captured_at > prev[0],
            )
        self.assertEqual(feed._cache.get(market_feed._EM_SECTOR_REUSE_KEY)[0], 1000.0)

        # 4. 保守校验：缺 total、total<86、行数不足、重复/非法代码、缺名、涨跌幅无效均不影响大盘且回退原 pz=86
        bad_dup = _valid_rows(86)
        bad_dup[1]["f12"] = "bk1000"
        bad_code = _valid_rows(86)
        bad_code[2]["f12"] = "INVALID"
        bad_name = _valid_rows(86)
        bad_name[3]["f14"] = "  "
        bad_pct = _valid_rows(86)
        bad_pct[4]["f3"] = "-"
        missing_leader = _valid_rows(86)
        del missing_leader[4]["f128"]
        bad_leader = _valid_rows(86)
        bad_leader[2]["f141"] = None
        invalid_cases = {
            "missing_total": {"diff": _valid_rows(86)},
            "total_lt_86": {"total": 85, "diff": _valid_rows(86)},
            "rows_lt_86": {"total": 86, "diff": _valid_rows(85)},
            "dup_code": {"total": 86, "diff": bad_dup},
            "invalid_code": {"total": 86, "diff": bad_code},
            "missing_name": {"total": 86, "diff": bad_name},
            "invalid_pct": {"total": 86, "diff": bad_pct},
            "no_leader": {"total": 86, "diff": missing_leader},
            "bad_leader_market": {"total": 86, "diff": bad_leader},
        }
        fallback_ok = {"total": 86, "diff": _valid_rows(86)}
        for case_name, bad_payload in invalid_cases.items():
            with self.subTest(case=case_name):
                c_mono = [100.0]
                c_calls: list[str] = []
                c_feed = _make_feed({"overview": bad_payload, "pz86": fallback_ok}, c_mono, c_calls)
                ov = c_feed.market_overview()
                self.assertEqual(len(ov["leading_sectors"]), 6)
                self.assertIsNone(c_feed._cache.get(market_feed._EM_SECTOR_REUSE_KEY))
                c_mono[0] = 101.0
                got = c_feed.list_sectors()
                self.assertEqual(len(got), 86)
                self.assertEqual(sum("pz=86" in u for u in c_calls), 1)

    def test_csi800_and_nested_io_executor_never_deadlock_under_saturation(self):
        """Fix-4 P0：小规模 _IO_EXECUTOR 饱和 + 并发 pool_snapshot('csi800') 与同池嵌套调用零死锁，且 singleflight 合并。"""
        from urllib.parse import parse_qs, urlsplit

        page_calls: list[str] = []
        call_lock = threading.Lock()
        now_ts = int(datetime(2026, 12, 4, 14, 0, tzinfo=market_feed.SHANGHAI).timestamp())

        def stub_http(url: str, timeout: float = 6.5) -> bytes:
            with call_lock:
                page_calls.append(url)
            time.sleep(0.015)
            if "qt/clist/get" in url:
                q = parse_qs(urlsplit(url).query)
                pn = int(q["pn"][0])
                is_zz = "BK0701" in q.get("fs", [""])[0]
                code6 = f"{(500 + pn) if is_zz else (600000 + pn):06d}"
                mkt = 0 if is_zz else 1
                row = {
                    "f12": code6, "f13": mkt, "f14": f"标的{code6}", "f2": 10.5, "f3": 1.2, "f4": 0.12,
                    "f5": 5000, "f6": 5e7, "f8": 1.5, "f9": 15.0, "f10": 1.2, "f15": 10.8, "f16": 10.2,
                    "f17": 10.4, "f18": 10.38, "f20": 1e10, "f21": 1e10, "f23": 1.5, "f24": 3.0, "f25": 5.0,
                    "f37": 12.0, "f100": "测试行业", "f109": 1.0, "f115": 15.0, "f124": now_ts - 5,
                }
                return json.dumps({"data": {"diff": [row], "total": 5 if is_zz else 3}}).encode("utf-8")
            if "ulist.np/get" in url:
                return json.dumps({
                    "data": {
                        "diff": [
                            {"f12": "000001", "f13": 1, "f14": "上证指数", "f2": 3600.0, "f3": 0.5, "f4": 18.0, "f6": 8e11,
                             "f104": 1000, "f105": 500, "f106": 20, "f124": now_ts - 5},
                            {"f12": "399001", "f13": 0, "f14": "深证成指", "f2": 10800.0, "f3": 0.6, "f4": 60.0, "f6": 9e11,
                             "f104": 900, "f105": 400, "f106": 10, "f124": now_ts - 5},
                        ]
                    }
                }).encode("utf-8")
            if "RPT_LICO_FN_CPD" in url:
                return json.dumps({"result": {"data": []}}).encode("utf-8")
            if "oss-ch.csindex.com.cn" in url:
                raise market_feed.MarketDataError("backup unavailable in unit test")
            raise AssertionError(f"未预期 URL: {url}")

        tiny_io = market_feed._DaemonThreadPoolExecutor(max_workers=2, thread_name_prefix="test-tiny-io")
        tiny_coord = market_feed._DaemonThreadPoolExecutor(max_workers=2, thread_name_prefix="test-tiny-coord")
        try:
            with (
                mock.patch.object(market_feed, "_IO_EXECUTOR", tiny_io),
                mock.patch.object(market_feed, "_POOL_COORD_EXECUTOR", tiny_coord),
            ):
                feed = market_feed.MarketFeed(
                    http_get=stub_http,
                    clock=lambda: datetime(2026, 12, 4, 14, 0, tzinfo=market_feed.SHANGHAI),
                    enable_datacenter_funda=False,
                )
                # 1. 8 个线程并发冷拉 csi800（大于 tiny_io.max_workers=2），须无死锁完成且合并为唯一一轮 3+5=8 页请求
                with ThreadPoolExecutor(max_workers=8) as ex:
                    futs = [ex.submit(feed.pool_snapshot, "csi800") for _ in range(8)]
                    snaps = [f.result(timeout=5.0) for f in futs]
                self.assertEqual(sum("qt/clist/get" in u for u in page_calls), 8)
                self.assertTrue(all(len(s) == 8 for s in snaps))
                self.assertEqual(len({s._snapshot_rev for s in snaps}), 1)
                self.assertIsInstance(snaps[0]._snapshot_rev, tuple)
                # 并发等待者彼此持有独立 dict 克隆
                snaps[0][0]["name"] = "mutated"
                self.assertNotEqual(snaps[1][0]["name"], "mutated")

                # 2. 直接在饱和的 _IO_EXECUTOR worker 内嵌套调用 pool_snapshot("csi800") 与 batch_fundamentals，零死锁
                feed._cache.clear()
                nested_futs = [
                    tiny_io.submit(feed.pool_snapshot, "csi800"),
                    tiny_io.submit(feed.batch_fundamentals, [f"sh.{600000 + i:06d}" for i in range(170)]),
                ]
                res_csi = nested_futs[0].result(timeout=5.0)
                res_funda = nested_futs[1].result(timeout=5.0)
                self.assertEqual(len(res_csi), 8)
                self.assertEqual(res_funda, {})
        finally:
            tiny_coord.shutdown(wait=True)
            tiny_io.shutdown(wait=True)

    def test_keepalive_http_pool_ipv6_tunnel_3xx_without_location_and_body_limits(self):
        """Fix-4 P2：IPv6 set_tunnel 加方括号、无 Location 的 3xx 抛错、响应体与 gzip 解压上限防护。"""
        pool = market_feed._KeepAliveHTTPPool(max_per_host=4)
        try:
            # 1. IPv6 HTTPS 代理隧道须输出带方括号的 RFC CONNECT 与 Host 头，且 TLS server_hostname 自动去方括号
            proxy_info = ("http", "127.0.0.1", 8080, {}, "http://127.0.0.1:8080")
            conn = pool._make_conn("https", "2001:db8::1", 443, 3.0, proxy_info)
            self.assertEqual(conn._tunnel_headers.get("Host"), "[2001:db8::1]:443")
            self.assertEqual(conn._tunnel_port, 443)

            captured_sni: list[str] = []
            sent_bytes: list[bytes] = []
            fake_sock = mock.Mock()
            fake_sock.sendall.side_effect = lambda data: sent_bytes.append(bytes(data))
            fake_sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 Connection established\r\n\r\n")
            fake_ctx = mock.Mock()
            fake_ctx.wrap_socket.side_effect = lambda s, server_hostname=None: (captured_sni.append(server_hostname) or s)
            conn._context = fake_ctx
            conn._create_connection = mock.Mock(return_value=fake_sock)
            conn.connect()
            wire = b"".join(sent_bytes)
            self.assertIn(b"CONNECT [2001:db8::1]:443 HTTP/1.1\r\n", wire)
            self.assertIn(b"Host: [2001:db8::1]:443\r\n", wire)
            self.assertEqual(captured_sni, ["2001:db8::1"])
            self.assertEqual(conn._tunnel_host, "2001:db8::1")
            sent_bytes.clear()
            conn.putrequest("GET", "/ping")
            conn.endheaders()
            inner_wire = b"".join(sent_bytes)
            self.assertIn(b"Host: [2001:db8::1]\r\n", inner_wire)
            self.assertNotIn(b"[[2001:db8::1]]", inner_wire)

            # 2. 无 Location 的 3xx、超限响应体、超限 gzip 解压炸弹均须抛 MarketDataError
            class _EdgeHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args) -> None:
                    return

                def do_GET(self) -> None:
                    if self.path == "/302-no-loc":
                        self.send_response(302)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if self.path == "/304":
                        self.send_response(304)
                        self.end_headers()
                        return
                    if self.path == "/too-large":
                        body = b"x" * 2048
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if self.path == "/gzip-bomb":
                        # 明文 4096 字节压缩后仅几十字节，能绕过原始字节限制但须被流式解压上限拦截
                        compressed = gzip.compress(b"\x00" * 4096)
                        self.send_response(200)
                        self.send_header("Content-Encoding", "gzip")
                        self.send_header("Content-Length", str(len(compressed)))
                        self.end_headers()
                        self.wfile.write(compressed)
                        return
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = _CountingHTTPServer(("127.0.0.1", 0), _EdgeHandler)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"
            try:
                with mock.patch.object(market_feed, "_MAX_HTTP_BODY_BYTES", 1024):
                    with self.assertRaisesRegex(market_feed.MarketDataError, "HTTP 302"):
                        pool.get(f"{base}/302-no-loc", timeout=2.0)
                    with self.assertRaisesRegex(market_feed.MarketDataError, "HTTP 304"):
                        pool.get(f"{base}/304", timeout=2.0)
                    with self.assertRaisesRegex(market_feed.MarketDataError, "超过上限"):
                        pool.get(f"{base}/too-large", timeout=2.0)
                    # 超限连接不得归还池中，后续正常请求新建连接成功
                    self.assertEqual(len(pool._idle.get(("http", "127.0.0.1", port, ""), ())), 0)
                    with self.assertRaisesRegex(market_feed.MarketDataError, "gzip 解压超过上限"):
                        pool.get(f"{base}/gzip-bomb", timeout=2.0)
                    ok_raw = pool.get(f"{base}/ok", timeout=2.0)
                    self.assertEqual(json.loads(ok_raw.decode("utf-8")), {"ok": True})
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            pool.close_all()


if __name__ == "__main__":
    unittest.main()
