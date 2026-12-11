"""服务端性能与正确性回归测试：PostgreSQL 连接池、v2 Schema 缓存、HTTP/1.1 Gzip + ETag/304、单轮并发 Bootstrap。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import gzip
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
from psycopg.pq import TransactionStatus

import auth_service
import db_backend
import guanshi
import live_http
import workbench_v2
from test_postgres_auth import _cookie_pair, _start_test_server
from test_workbench_v2 import FakeMarketFeed

SHANGHAI = ZoneInfo("Asia/Shanghai")


class _FakeConnInfo:
    def __init__(self):
        self.transaction_status = TransactionStatus.IDLE


class _FakePgRawCursor:
    def __init__(self, conn: "_FakePgRawConn"):
        self._conn = conn
        self.description = None
        self.rowcount = 0
        self._rows: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def execute(self, sql: str, params=None) -> None:
        if self._conn.closed or self._conn.broken:
            raise psycopg.OperationalError("connection is closed")
        if self._conn.fail_next_execute:
            self._conn.fail_next_execute = False
            self._conn.broken = True
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        self._conn.executed_sql.append((sql.strip(), params))
        upper = sql.strip().upper()
        if upper == "BEGIN":
            self._conn.info.transaction_status = TransactionStatus.INTRANS
            self.description = None
            return
        if upper == "COMMIT":
            self._conn.info.transaction_status = TransactionStatus.IDLE
            self._conn.local_search_path = None
            self.description = None
            return
        if upper == "ROLLBACK":
            self._conn.info.transaction_status = TransactionStatus.IDLE
            self._conn.local_search_path = None
            self.description = None
            return
        if upper.startswith("SET LOCAL SEARCH_PATH TO "):
            raw_sp = sql.strip()[len("SET LOCAL search_path TO "):]
            self._conn.local_search_path = tuple(s.strip() for s in raw_sp.split(","))
            self.description = None
            return
        if upper.startswith("SET SEARCH_PATH TO "):
            raw_sp = sql.strip()[len("SET search_path TO "):]
            self._conn.search_path = tuple(s.strip() for s in raw_sp.split(","))
            self.description = None
            return
        if upper == "SELECT CURRENT_SCHEMA()":
            active_schema = (
                self._conn.local_search_path[0]
                if self._conn.local_search_path is not None
                else self._conn.search_path[0]
            )
            self.description = (type("Col", (), {"name": "current_schema"})(),)
            self._rows = [(active_schema,)]
            return
        if "FAIL_SQL" in upper:
            if self._conn.info.transaction_status == TransactionStatus.INTRANS:
                self._conn.info.transaction_status = TransactionStatus.INERROR
            raise psycopg.ProgrammingError("syntax error simulated")
        if "FROM PG_TABLES" in upper:
            active_schema = (
                self._conn.local_search_path[0]
                if self._conn.local_search_path is not None
                else self._conn.search_path[0]
            )
            tbl = params[0] if params else ""
            exists = tbl in self._conn.schema_tables.get(active_schema, set())
            self.description = (type("Col", (), {"name": "?column?"})(),)
            self._rows = [(1,)] if exists else []
            return
        if upper.startswith("CREATE TABLE IF NOT EXISTS"):
            active_schema = (
                self._conn.local_search_path[0]
                if self._conn.local_search_path is not None
                else self._conn.search_path[0]
            )
            for name in (
                "v2_account",
                "v2_watchlist",
                "v2_positions",
                "v2_orders",
                "v2_equity_curve",
                "v2_trade_plans",
                "v2_ai_cache",
            ):
                if name in sql:
                    self._conn.schema_tables.setdefault(active_schema, set()).add(name)
            self.description = None
            return
        if "FROM V2_ACCOUNT WHERE ID = 1" in upper:
            active_schema = (
                self._conn.local_search_path[0]
                if self._conn.local_search_path is not None
                else self._conn.search_path[0]
            )
            seeded = active_schema in self._conn.seeded_schemas
            self.description = (
                type("Col", (), {"name": "initial_cash"})(),
                type("Col", (), {"name": "cash"})(),
                type("Col", (), {"name": "seeded_watchlist"})(),
            )
            self._rows = [(1_000_000.0, 1_000_000.0, 1)] if seeded else []
            return
        if upper.startswith("INSERT INTO V2_ACCOUNT"):
            active_schema = (
                self._conn.local_search_path[0]
                if self._conn.local_search_path is not None
                else self._conn.search_path[0]
            )
            self._conn.seeded_schemas.add(active_schema)
            self.description = None
            return
        if "SELECT COUNT(*) FROM V2_WATCHLIST" in upper:
            self.description = (type("Col", (), {"name": "count"})(),)
            self._rows = [(0,)]
            return
        if upper.startswith("INSERT INTO V2_WATCHLIST"):
            self.description = None
            return
        if upper == "SELECT 1":
            self.description = (type("Col", (), {"name": "?column?"})(),)
            self._rows = [(1,)]
            return
        self.description = None
        self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self) -> None:
        pass


class _FakePgRawConn:
    def __init__(self, shared_state: dict):
        self.closed = False
        self.broken = False
        self.fail_next_execute = False
        self.info = _FakeConnInfo()
        self.search_path: tuple[str, ...] = ("public",)
        self.local_search_path: tuple[str, ...] | None = None
        self.executed_sql: list[tuple[str, object]] = []
        self.schema_tables: dict[str, set[str]] = shared_state["schema_tables"]
        self.seeded_schemas: set[str] = shared_state["seeded_schemas"]

    def cursor(self) -> _FakePgRawCursor:
        return _FakePgRawCursor(self)

    def close(self) -> None:
        self.closed = True


class SlowFakeMarketFeed(FakeMarketFeed):
    """带可量化延迟与调用计数的行情桩，验证并发波次与冗余调用消除。"""

    def __init__(self, now_dt: datetime, trade_date: str, *, delay_sec: float = 0.06):
        super().__init__(now_dt, trade_date)
        self.delay_sec = delay_sec
        self._cnt_lock = threading.Lock()
        self._in_chart_tids: set[int] = set()
        self.counts = {
            "market_overview": 0,
            "batch_quotes": 0,
            "benchmark_bars": 0,
            "stock_detail": 0,
            "stock_chart": 0,
        }

    def _bump(self, name: str) -> None:
        with self._cnt_lock:
            self.counts[name] += 1
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)

    def market_overview(self) -> dict:
        self._bump("market_overview")
        return super().market_overview()

    def batch_quotes(self, codes: list[str]) -> dict[str, dict]:
        self._bump("batch_quotes")
        return super().batch_quotes(codes)

    def benchmark_bars(self, limit: int = 160) -> list[dict]:
        self._bump("benchmark_bars")
        return super().benchmark_bars(limit=limit)

    def stock_detail(self, code: str) -> dict:
        tid = threading.get_ident()
        with self._cnt_lock:
            nested = tid in self._in_chart_tids
        if not nested:
            self._bump("stock_detail")
        return super().stock_detail(code)

    def stock_chart(self, code: str, period: str = "day", limit: int = 160) -> dict:
        self._bump("stock_chart")
        tid = threading.get_ident()
        with self._cnt_lock:
            self._in_chart_tids.add(tid)
        try:
            return super().stock_chart(code, period=period, limit=limit)
        finally:
            with self._cnt_lock:
                self._in_chart_tids.discard(tid)


class TestPgConnectionPoolAndSchemaCache(unittest.TestCase):
    def setUp(self):
        self.dsn = "postgresql://guanshi:secret@127.0.0.1:5432/guanshi_pool_test"
        db_backend.clear_pg_pool()
        workbench_v2.invalidate_v2_schema_cache()

    def tearDown(self):
        db_backend.clear_pg_pool()
        workbench_v2.invalidate_v2_schema_cache()

    def test_pg_pool_reuse_rollback_search_path_reset_and_disconnect_recovery(self):
        shared_state = {"schema_tables": {}, "seeded_schemas": set()}
        created_conns: list[_FakePgRawConn] = []

        def fake_connect_pg(_dsn: str):
            raw = _FakePgRawConn(shared_state)
            created_conns.append(raw)
            return raw

        with patch.object(db_backend, "_connect_pg", side_effect=fake_connect_pg):
            # 1. 连续 8 次请求复用同一底层 TCP 连接，且归还时自动把 user_1 重置回 public。
            for idx in range(8):
                schema = f"user_{(idx % 2) + 1}"
                with closing(db_backend.connect(self.dsn, user_schema=schema)) as db:
                    self.assertEqual(db.current_schema, schema)
                    self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
            self.assertEqual(len(created_conns), 1)
            self.assertEqual(db_backend._PG_POOL.idle_count(self.dsn), 1)
            self.assertEqual(created_conns[0].search_path, ("public",))

            # 2. 未提交手工 BEGIN 或事务报错 (INERROR) 在 close() 时自动 ROLLBACK 并健康归还。
            db_uncommitted = db_backend.connect(self.dsn)
            db_uncommitted.execute("BEGIN")
            self.assertEqual(created_conns[0].info.transaction_status, TransactionStatus.INTRANS)
            db_uncommitted.close()
            db_uncommitted.close()  # 幂等二次 close 不会重复入池
            self.assertEqual(created_conns[0].info.transaction_status, TransactionStatus.IDLE)
            self.assertEqual(db_backend._PG_POOL.idle_count(self.dsn), 1)

            db_inerror = db_backend.connect(self.dsn)
            db_inerror.execute("BEGIN")
            with self.assertRaises(psycopg.ProgrammingError):
                db_inerror.execute("FAIL_SQL")
            self.assertEqual(created_conns[0].info.transaction_status, TransactionStatus.INERROR)
            db_inerror.close()
            self.assertEqual(created_conns[0].info.transaction_status, TransactionStatus.IDLE)
            self.assertEqual(db_backend._PG_POOL.idle_count(self.dsn), 1)

            # 3. 模拟服务端断开池中空闲连接：下次 connect() 自动丢弃坏连接并透明新建一次连接。
            created_conns[0].fail_next_execute = True
            with closing(db_backend.connect(self.dsn, user_schema="user_3")) as recovered:
                self.assertEqual(recovered.current_schema, "user_3")
                self.assertEqual(recovered.execute("SELECT 1").fetchone()[0], 1)
            self.assertEqual(len(created_conns), 2)
            self.assertTrue(created_conns[0].closed)
            self.assertFalse(created_conns[1].closed)

            # 4. research=True 连接独立直连直关，不污染常规事务连接池。
            with closing(db_backend.connect(self.dsn, research=True)) as rdb:
                self.assertEqual(rdb.current_schema, "research")
            self.assertEqual(len(created_conns), 3)
            self.assertTrue(created_conns[2].closed)
            self.assertEqual(db_backend._PG_POOL.idle_count(self.dsn), 1)

            # 5. 多线程并发借还压测（16 线程并发，连接池上限 max_idle=12 自动裁剪多余连接）。
            barrier = threading.Barrier(16)
            errors: list[BaseException] = []

            def worker(tid: int):
                try:
                    barrier.wait(timeout=5)
                    with closing(db_backend.connect(self.dsn, user_schema=f"user_{tid + 1}")) as conn:
                        time.sleep(0.01)
                        assert conn.execute("SELECT 1").fetchone()[0] == 1
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(errors, [])
            self.assertLessEqual(db_backend._PG_POOL.idle_count(self.dsn), 12)

    def test_ensure_v2_schema_caches_pg_and_handles_recreated_sqlite_files(self):
        shared_state = {"schema_tables": {}, "seeded_schemas": set()}
        raw = _FakePgRawConn(shared_state)
        with patch.object(db_backend, "_connect_pg", return_value=raw):
            with closing(db_backend.connect(self.dsn, user_schema="user_1")) as db:
                before = len(raw.executed_sql)
                workbench_v2.ensure_v2_schema(db)
                first_queries = len(raw.executed_sql) - before
                self.assertGreater(first_queries, 3)

                before2 = len(raw.executed_sql)
                workbench_v2.ensure_v2_schema(db)
                self.assertEqual(len(raw.executed_sql) - before2, 0)

                # 切换到新用户 Schema user_2 时仍能正确初始化一次，随后命中缓存。
                db.set_search_path("user_2", "public")
                before3 = len(raw.executed_sql)
                workbench_v2.ensure_v2_schema(db)
                self.assertGreater(len(raw.executed_sql) - before3, 3)

                before4 = len(raw.executed_sql)
                workbench_v2.ensure_v2_schema(db)
                self.assertEqual(len(raw.executed_sql) - before4, 0)

        # 验证临时 SQLite 同路径删除重建后不会误命中旧缓存导致缺表报错。
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "recreate.sqlite3"
            with closing(guanshi.connect(db_path)) as db1:
                workbench_v2.ensure_v2_schema(db1)
                cnt1 = db1.execute("SELECT COUNT(*) FROM v2_watchlist").fetchone()[0]
                self.assertEqual(cnt1, 5)

            db_path.unlink()
            with closing(guanshi.connect(db_path)) as db2:
                workbench_v2.ensure_v2_schema(db2)
                cnt2 = db2.execute("SELECT COUNT(*) FROM v2_watchlist").fetchone()[0]
                self.assertEqual(cnt2, 5)


class TestHttpTransportAndStaticCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "http_perf.sqlite3"
        guanshi.initialize(self.db_path)
        self.fake_feed = FakeMarketFeed(datetime(2026, 12, 4, 20, 0, tzinfo=SHANGHAI), "2026-12-04")
        self._feed_patcher = patch("market_feed.default_feed", return_value=self.fake_feed)
        self._feed_patcher.start()
        self.port, self.stop = _start_test_server(self.db_path)

    def tearDown(self):
        self.stop()
        self._feed_patcher.stop()
        self.tmp.cleanup()

    def test_http11_keepalive_static_gzip_etag_304_and_json_gzip(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            host_hdr = f"127.0.0.1:{self.port}"
            # 1. 静态资源 Gzip 压缩 + ETag + Cache-Control: no-cache
            conn.request("GET", "/live.js", headers={"Host": host_hdr, "Accept-Encoding": "gzip, br"})
            r1 = conn.getresponse()
            body1 = r1.read()
            sock_fd = conn.sock.fileno()
            hdrs1 = {k.lower(): v for k, v in r1.getheaders()}
            self.assertEqual(r1.status, 200)
            self.assertEqual(hdrs1.get("content-encoding"), "gzip")
            self.assertEqual(hdrs1.get("cache-control"), "no-cache")
            self.assertIn("accept-encoding", hdrs1.get("vary", "").lower())
            etag = hdrs1.get("etag")
            self.assertTrue(etag and etag.startswith('"'))
            raw_js = (guanshi.ROOT / "live.js").read_bytes()
            self.assertEqual(gzip.decompress(body1), raw_js)
            self.assertLess(len(body1), len(raw_js) // 2)

            # 2. 同一条 HTTP/1.1 TCP Keep-Alive 连接上发送 If-None-Match 命中 304（0 字节传输）
            conn.request(
                "GET",
                "/live.js",
                headers={"Host": host_hdr, "Accept-Encoding": "gzip", "If-None-Match": etag},
            )
            r2 = conn.getresponse()
            body2 = r2.read()
            self.assertEqual(r2.status, 304)
            self.assertEqual(body2, b"")
            self.assertEqual(conn.sock.fileno(), sock_fd)

            # 3. 同一条 Keep-Alive 连接请求 /api/v2/bootstrap?include_stock=1：验证 JSON Gzip 压缩
            conn.request(
                "GET",
                "/api/v2/bootstrap?mode=swing&include_stock=1&code=sh.688256",
                headers={"Host": host_hdr, "Accept-Encoding": "gzip"},
            )
            r3 = conn.getresponse()
            body3 = r3.read()
            hdrs3 = {k.lower(): v for k, v in r3.getheaders()}
            self.assertEqual(r3.status, 200)
            self.assertEqual(hdrs3.get("content-encoding"), "gzip")
            self.assertIn("accept-encoding", hdrs3.get("vary", "").lower())
            self.assertEqual(conn.sock.fileno(), sock_fd)
            boot = json.loads(gzip.decompress(body3))
            self.assertIn("overview", boot)
            self.assertIn("watchlist", boot)
            self.assertIn("account", boot)
            self.assertIn("llm", boot)
            self.assertIn("stock", boot)
            self.assertEqual(boot["stock"]["detail"]["code"], "sh.688256")

            # 4. 小于 512 字节的 JSON（如 /api/livez）不做多余 gzip 压缩
            conn.request("GET", "/api/livez", headers={"Host": host_hdr, "Accept-Encoding": "gzip"})
            r4 = conn.getresponse()
            body4 = r4.read()
            hdrs4 = {k.lower(): v for k, v in r4.getheaders()}
            self.assertEqual(r4.status, 200)
            self.assertIsNone(hdrs4.get("content-encoding"))
            self.assertEqual(json.loads(body4), {"ok": True})
        finally:
            conn.close()

    def test_auth_logout_never_serves_304_on_protected_live_html(self):
        with closing(guanshi.connect(self.db_path)) as db:
            auth_service.ensure_admin_user(
                db, email="sec@example.com", password="SecPassword!123", display_name="安全员"
            )
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            host_hdr = f"127.0.0.1:{self.port}"
            login_body = json.dumps({"email": "sec@example.com", "password": "SecPassword!123"}).encode()
            conn.request(
                "POST",
                "/api/auth/login",
                body=login_body,
                headers={"Host": host_hdr, "Content-Type": "application/json"},
            )
            r_login = conn.getresponse()
            login_data = json.loads(r_login.read())
            cookie = _cookie_pair(r_login.headers.get_all("Set-Cookie") or [])
            csrf = login_data["csrf_token"]

            conn.request("GET", "/live.html", headers={"Host": host_hdr, "Cookie": cookie, "Accept-Encoding": "gzip"})
            r_html = conn.getresponse()
            r_html.read()
            self.assertEqual(r_html.status, 200)
            etag = dict((k.lower(), v) for k, v in r_html.getheaders())["etag"]

            # 携带有效会话 + If-None-Match 返回 304
            conn.request("GET", "/live.html", headers={"Host": host_hdr, "Cookie": cookie, "If-None-Match": etag})
            r_304 = conn.getresponse()
            r_304.read()
            self.assertEqual(r_304.status, 304)

            # 登出后即使客户端仍带 If-None-Match，必须立即 302 跳转至 /auth.html
            conn.request(
                "POST",
                "/api/auth/logout",
                body=b"{}",
                headers={"Host": host_hdr, "Content-Type": "application/json", "Cookie": cookie, "X-CSRF-Token": csrf},
            )
            conn.getresponse().read()

            conn.request("GET", "/live.html", headers={"Host": host_hdr, "Cookie": cookie, "If-None-Match": etag})
            r_after = conn.getresponse()
            r_after.read()
            self.assertEqual(r_after.status, 302)
            self.assertEqual(dict((k.lower(), v) for k, v in r_after.getheaders())["location"], "/auth.html")
        finally:
            conn.close()


class TestParallelBootstrapAndWorkbenchWaterfalls(unittest.TestCase):
    def test_parallel_bootstrap_and_stock_workspace_eliminate_serial_waterfalls(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "parallel.sqlite3"
            guanshi.initialize(db_path)
            slow_feed = SlowFakeMarketFeed(
                datetime(2026, 12, 4, 20, 0, tzinfo=SHANGHAI),
                "2026-12-04",
                delay_sec=0.08,
            )

            with closing(guanshi.connect(db_path)) as db:
                # 1. 首屏单 RTT 并发 bootstrap（含个股）：5 个 80ms 上游任务单波次并行完成（远低于串行 400ms+）。
                t0 = time.perf_counter()
                boot1 = live_http.dispatch(
                    db,
                    "GET",
                    "/api/v2/bootstrap",
                    {"mode": "swing", "include_stock": "1"},
                    {},
                    feed=slow_feed,
                )
                elapsed1 = time.perf_counter() - t0
                self.assertLess(elapsed1, 0.28, f"并发 bootstrap 耗时过高: {elapsed1:.3f}s")
                # 未显式传 code 时默认取自选第一只（sh.600519）
                self.assertEqual(boot1["stock"]["detail"]["code"], "sh.600519")
                self.assertEqual(slow_feed.counts["market_overview"], 1)
                self.assertEqual(slow_feed.counts["batch_quotes"], 1)
                self.assertEqual(slow_feed.counts["benchmark_bars"], 1)
                self.assertEqual(slow_feed.counts["stock_detail"], 1)
                self.assertEqual(slow_feed.counts["stock_chart"], 1)
                self.assertEqual(len(boot1["account"]["equity_curve"]), 2)

                # 2. 同一交易日再次请求 bootstrap：由于当日 benchmark_close 已入库，不再请求 benchmark_bars！
                boot2 = live_http.dispatch(
                    db,
                    "GET",
                    "/api/v2/bootstrap",
                    {"mode": "swing", "include_stock": "1", "code": "sh.688256", "period": "intraday"},
                    {},
                    feed=slow_feed,
                )
                self.assertEqual(slow_feed.counts["benchmark_bars"], 1)
                self.assertEqual(boot2["stock"]["detail"]["code"], "sh.688256")
                self.assertEqual(boot2["stock"]["chart"]["period"], "intraday")
                self.assertEqual(boot2["account"]["equity_curve"], boot1["account"]["equity_curve"])

                # 3. 单独调用 inspect_stock_workspace（含分时 + 回测）：4 个 80ms 上游任务并行完成（远低于串行 320ms+）。
                t1 = time.perf_counter()
                ws = workbench_v2.inspect_stock_workspace(
                    db,
                    "sh.688256",
                    period="intraday",
                    mode="trend",
                    include_backtest=True,
                    feed=slow_feed,
                )
                elapsed_ws = time.perf_counter() - t1
                self.assertLess(elapsed_ws, 0.25, f"并发个股工作区耗时过高: {elapsed_ws:.3f}s")
                self.assertEqual(ws["chart"]["period"], "intraday")
                self.assertTrue(ws["backtest"]["ready"])

                # 4. 不传 include_stock 时严格保持原有返回键契约（不含 stock 键）。
                boot_legacy = live_http.dispatch(
                    db, "GET", "/api/v2/bootstrap", {"mode": "swing"}, {}, feed=slow_feed
                )
                self.assertNotIn("stock", boot_legacy)
                self.assertEqual(
                    set(boot_legacy.keys()),
                    {"overview", "watchlist", "account", "price_alerts", "llm"},
                )


if __name__ == "__main__":
    unittest.main()
