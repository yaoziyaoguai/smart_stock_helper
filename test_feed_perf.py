"""观市 2.0 行情网关与量化指标极速优化专项测试：Keep-Alive+Gzip 连接池、SWR+Singleflight 缓存、并行去瀑布流与 O(N) 指标等价性验证。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


if __name__ == "__main__":
    unittest.main()
