"""服务端性能与正确性回归测试：PostgreSQL 连接池、v2 Schema 缓存、HTTP/1.1 Gzip + ETag/304、单轮并发 Bootstrap。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import gzip
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
from psycopg.pq import TransactionStatus

import ai_facts
import auth_service
import db_backend
import guanshi
import live_http
import market_feed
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

    def test_fix5_research_slot_isolation_and_deploy_hardening(self):
        # 1. 主连接池槽位打满（max_active=1）时，同线程打开 research=True 连接走独立槽位不自死锁。
        shared_state = {"schema_tables": {}, "seeded_schemas": set()}
        tiny_main = db_backend._PgConnectionPool(max_idle=1, max_active=1)
        tiny_research = db_backend._PgConnectionPool(max_idle=0, max_active=2)
        with (
            patch.object(db_backend, "_PG_POOL", tiny_main),
            patch.object(db_backend, "_PG_RESEARCH_SLOTS", tiny_research),
            patch.object(db_backend, "_connect_pg", side_effect=lambda _d: _FakePgRawConn(shared_state)),
        ):
            with closing(db_backend.connect(self.dsn, user_schema="user_1")) as main_db:
                self.assertEqual(main_db.current_schema, "user_1")
                with closing(db_backend.connect(self.dsn, research=True)) as res_db:
                    self.assertEqual(res_db.current_schema, "research")
                    self.assertIs(res_db._slot_pool, tiny_research)

        # 2. HTTP /api/research/status 先释放主连接后再调用 live_research.status。
        import live_research
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rs.sqlite3"
            guanshi.initialize(db_path)
            port, stop = _start_test_server(db_path)
            try:
                active_conns: list[object] = []
                orig_connect = guanshi.connect

                class _TrackedConn:
                    def __init__(self, inner):
                        self._inner = inner
                        self.closed = False

                    def close(self):
                        self.closed = True
                        self._inner.close()

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                def tracked_connect(target, *args, **kwargs):
                    c = _TrackedConn(orig_connect(target, *args, **kwargs))
                    active_conns.append(c)
                    return c

                def assert_main_closed(res_target):
                    self.assertTrue(active_conns, "预期已打开过主连接")
                    self.assertTrue(all(c.closed for c in active_conns), "查询研究库状态前必须先释放主连接")
                    return {"status": "missing", "start": None, "end": None, "revision": None}

                with (
                    patch.object(guanshi, "connect", side_effect=tracked_connect),
                    patch.object(live_research, "status", side_effect=assert_main_closed),
                ):
                    conn = HTTPConnection("127.0.0.1", port, timeout=10)
                    try:
                        conn.request("GET", "/api/research/status", headers={"Host": f"127.0.0.1:{port}"})
                        resp = conn.getresponse()
                        body = json.loads(resp.read())
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(body["status"], "missing")
                    finally:
                        conn.close()
            finally:
                stop()

        # 3. 核验 Nginx 固定域名 301 + keepalive_timeout 与 deploy-guanshi.sh 参数校验及 grep -Fvx。
        root = Path(__file__).resolve().parent
        nginx_conf = (root / "deploy" / "nginx-stock.wangjinkun333.me.conf").read_text(encoding="utf-8")
        self.assertIn("keepalive_timeout 10s;", nginx_conf)
        self.assertIn("return 301 https://stock.wangjinkun333.me$request_uri;", nginx_conf)
        self.assertNotIn("https://$host$request_uri", nginx_conf)

        deploy_sh = (root / "scripts" / "deploy-guanshi.sh").read_text(encoding="utf-8")
        self.assertIn('[[ "$RELEASE_SHA" =~ ^[a-zA-Z0-9._-]+$ ]]', deploy_sh)
        self.assertIn("grep -Fvx", deploy_sh)
        self.assertNotIn("grep -Ev", deploy_sh)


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

    def test_page_timings_are_anonymous_and_confined_to_successful_reads(self):
        # 同一条长连接上的失败、会话和静态响应都不应继承上一条行情的计时。
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            for path, status, timed in (
                ("/api/v2/bootstrap?include_stock=1", 200, True),
                ("/api/v2/stock?code=sh.600519", 200, True),
                ("/api/v2/stock", 400, False),
                ("/api/v2/screener", 200, True),
                ("/api/auth/session", 200, False),
                ("/api/v2/review", 200, True),
                ("/api/livez", 200, False),
                ("/live.js", 200, False),
            ):
                with self.subTest(path=path):
                    conn.request("GET", path, headers={"Accept-Encoding": "gzip"})
                    response = conn.getresponse()
                    response.read()
                    self.assertEqual(response.status, status)
                    timing = response.getheader("Server-Timing")
                    if timed:
                        self.assertRegex(
                            timing or "",
                            r"^app;dur=\d+, encode;dur=\d+, queue;dur=\d+, db;dur=\d+, auth;dur=\d+$",
                        )
                        self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    else:
                        self.assertIsNone(timing)

    def test_worker_queue_is_one_shot_and_connection_and_auth_are_timed_separately(self):
        submit = ThreadPoolExecutor.submit
        connect = guanshi.connect
        resolve = live_http._SessionAuthCache.resolve_get

        def delayed_submit(pool, fn, *args, **kwargs):
            def delayed():
                time.sleep(0.055)
                return fn(*args, **kwargs)
            return submit(pool, delayed)

        def delayed_connect(*args, **kwargs):
            time.sleep(0.045)
            return connect(*args, **kwargs)

        def delayed_resolve(cache, cookie):
            time.sleep(0.035)
            return resolve(cache, cookie)

        def timings(conn):
            conn.request("GET", "/api/v2/stock?code=sh.600519")
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 200)
            return {k: int(v) for k, v in re.findall(r"(\w+);dur=(\d+)", res.getheader("Server-Timing", ""))}

        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            with patch.object(ThreadPoolExecutor, "submit", delayed_submit), \
                    patch.object(guanshi, "connect", delayed_connect), \
                    patch.object(live_http._SessionAuthCache, "resolve_get", delayed_resolve):
                first = timings(conn)
            self.assertGreaterEqual(first["queue"], 50)
            self.assertGreaterEqual(first["db"], 40)
            self.assertGreaterEqual(first["auth"], 30)
            sock = conn.sock
            again = timings(conn)
            self.assertIs(sock, conn.sock)
            self.assertEqual(again["queue"], 0)

    def test_cold_screener_reads_independent_sector_and_pool_together(self):
        feed = market_feed.MarketFeed()
        entered = threading.Event()
        sectors = self.fake_feed.list_sectors()
        items = self.fake_feed.pool_snapshot()

        def sector_call(limit):
            self.assertEqual(limit, 24)
            entered.set()
            return sectors

        def pool_call(*args, **kwargs):
            self.assertTrue(entered.wait(1), "板块请求在股票列表返回前尚未启动")
            return items

        with closing(guanshi.connect(self.db_path)) as db, \
                patch.object(feed, "pool_snapshot", side_effect=pool_call), \
                patch.object(feed, "list_sectors", side_effect=sector_call) as sector:
            cold = workbench_v2.screen_pool(db, feed=feed)
            self.assertEqual(cold["sectors"], sectors[:24])
            self.assertEqual(cold["total_count"], len(items))
            sector.assert_called_once()
            feed._cache.get_or_load("sectors:list", lambda: sectors, fresh_ttl=30, stale_ttl=300)
            with patch.object(workbench_v2._EXEC, "submit", side_effect=AssertionError("已有板块缓存不应排队")):
                warm = workbench_v2.screen_pool(db, feed=feed)
            self.assertEqual(cold, warm)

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
            raw_boot = gzip.decompress(body3)
            # 同一份日 K 和盘口快照与原先的快速压缩逐字节对照，避免计入行情变化。
            fast = gzip.compress(raw_boot, compresslevel=1, mtime=0)
            self.assertLess(len(body3), len(fast))
            boot = json.loads(raw_boot)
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


class TestLatencyCriticalPathRegressions(unittest.TestCase):
    day = "2026-12-09"
    now = datetime(2026, 12, 9, 15, 30, tzinfo=SHANGHAI)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def database(self, codes, name="review.db"):
        db = self.enterContext(closing(guanshi.connect(self.root / name)))
        workbench_v2.ensure_v2_schema(db)
        with db_backend.transaction(db):
            db.execute("DELETE FROM v2_watchlist")
            for i, code in enumerate(codes):
                db.execute(
                    "INSERT INTO v2_watchlist(code,name,note,added_price,added_at,sort_order) VALUES(?,?,'',100,?,?)",
                    (code, f"样本{i}", f"{self.day} 10:00:00", i),
                )
        return db

    def test_review_events_global_cap_four_and_max_ten_across_concurrent_requests(self):
        codes = [f"sh.6001{i:02d}" for i in range(12)]
        pool = workbench_v2._REVIEW_EVENTS_EXEC
        self.assertIsNot(pool, workbench_v2._EXEC)
        self.assertEqual(pool._max_workers, 4)
        lock = threading.Lock()
        running, queued, release = threading.Event(), threading.Event(), threading.Event()
        called, submitted = [], []
        active = peak = 0
        submit = pool.submit

        def count_submit(*args, **kwargs):
            fut = submit(*args, **kwargs)
            with lock:
                submitted.append(fut)
                if len(submitted) == 20:
                    queued.set()
            return fut

        class Probe(FakeMarketFeed):
            def stock_events(self, code):
                nonlocal active, peak
                with lock:
                    called.append(code)
                    active += 1
                    peak = max(peak, active)
                    if active == 4:
                        running.set()
                try:
                    if not release.wait(5):
                        raise AssertionError("未能并发启动两份复盘")
                    return super().stock_events(code)
                finally:
                    with lock:
                        active -= 1

        feed = Probe(self.now, self.day)
        for code in codes:
            feed.quotes[code] = dict(feed.quotes["sh.600519"], code=code)

        def review(name):
            with closing(guanshi.connect(self.root / name)) as db:
                return workbench_v2.get_daily_review(db, feed=feed)

        names = ["one.db", "two.db"]
        for name in names:
            self.database(codes, name)
        with patch.object(pool, "submit", side_effect=count_submit), ThreadPoolExecutor(2) as clients:
            requests = [clients.submit(review, name) for name in names]
            try:
                self.assertTrue(running.wait(5))
                self.assertTrue(queued.wait(5))
                self.assertEqual(active, 4)
            finally:
                release.set()
            reviews = [r.result(5) for r in requests]
        self.assertEqual(peak, 4)
        expected = []
        for rev in reviews:
            self.assertEqual(len(rev["checkup"]), 12)
            top = [item["code"] for item in rev["checkup"][:10]]
            self.assertEqual(list(rev["event_summary"]), top)
            expected.extend(top)
        self.assertCountEqual(called, expected)

    def test_holdings_load_in_parallel_and_warm_review_skips_saturated_pool(self):
        cold = [f"sh.60000{i}" for i in range(4)]
        warm, partial, etf = "sh.600519", "sh.688256", "sh.510300"
        blocked, release = threading.Event(), threading.Event()
        calls, waiting, lock = [], set(), threading.Lock()

        def http(url, **kwargs):
            with lock:
                calls.append(url)
            if "stock_list=" in url:
                code = "sh." + url.split("stock_list=")[1].split("&")[0]
                if code in cold:
                    with lock:
                        waiting.add(code)
                        if waiting == set(cold):
                            blocked.set()
                    if not release.wait(5):
                        raise AssertionError("持仓公告被串行加载，或缓存命中请求在排队")
                return json.dumps({"data": {"list": [{"title": "公告证据", "notice_date": self.day}]}}).encode()
            if "RPT_SHAREBONUS_DET" in url and "688256.SH" in url:
                raise market_feed.MarketDataError("分红来源缺失")
            if "datacenter-web.eastmoney.com" in url:
                return b'{"result":{"data":[]}}'
            raise AssertionError(url)

        # 保留真实 stock_events、缓存和四个事件来源，隔离无关的报价与图表网络。
        feed = market_feed.MarketFeed(http_get=http, clock=lambda: self.now, enable_datacenter_funda=True)
        fake = FakeMarketFeed(self.now, self.day)
        for code in cold + [etf]:
            fake.quotes[code] = dict(fake.quotes[warm], code=code)
        for method in ("market_overview", "batch_quotes", "stock_chart", "stock_raw_day_bars", "benchmark_bars"):
            setattr(feed, method, getattr(fake, method))
        self.assertEqual(feed.stock_events(warm)["fetch_status"], "ok")
        self.assertEqual(feed.stock_events(partial)["fetch_status"], "partial")
        warm_db = self.database([warm, partial, etf])
        cold_db = self.database(cold, "cold.db")
        raw = "\n".join(f"{code[3:]} 100 95.0" for code in cold)
        workbench_v2.import_broker_positions(cold_db, {"raw_text": raw}, feed=fake)

        def cold_review():
            with closing(guanshi.connect(self.root / "cold.db")) as db:
                return workbench_v2.get_daily_review(db, feed=feed)

        with ThreadPoolExecutor(1) as client:
            pending = client.submit(cold_review)
            try:
                self.assertTrue(blocked.wait(5))
                with patch.object(workbench_v2._REVIEW_EVENTS_EXEC, "submit", side_effect=AssertionError("热请求排队")):
                    events = workbench_v2.get_daily_review(warm_db, feed=feed)["event_summary"]
                self.assertFalse(pending.done())
                self.assertIn("公告证据", events[warm]["announcements"])
                self.assertIn("公告证据", events[partial]["announcements"])
                self.assertIn("未核验", events[partial]["bonus"])
                self.assertIn("来源未启用或不适用", events[etf]["announcements"])
            finally:
                release.set()
            result = pending.result(5)
        self.assertEqual(sum(row["is_holding"] for row in result["checkup"]), 4)
        self.assertCountEqual(result["event_summary"], cold)
        self.assertEqual(len(calls), 4 * (len(cold) + 2))
        self.assertEqual(len(calls), len(set(calls)))

    def test_scorecard_shares_review_date_across_market_rollover(self):
        feed = FakeMarketFeed(self.now, self.day)
        first = feed.market_overview()
        second = dict(first, trade_date="2026-12-10")
        db = self.database(["sh.600519"])
        for requested in (None, self.day, "2026-12-08"):
            with self.subTest(requested=requested), patch.object(feed, "market_overview", side_effect=[first, second]) as read:
                review = workbench_v2.get_daily_review(db, date_str=requested, feed=feed)
                self.assertEqual(review["trade_date"], requested or self.day)
                self.assertEqual(review["maturity_scorecard"]["cutoff_date"], review["trade_date"])
                read.assert_called_once_with()

    def test_review_events_order_market_error_fallback_ai_digest_and_unexpected_error(self):
        trade_date = self.day
        codes = [f"sh.6002{i:02d}" for i in range(1, 7)]
        later_finished = threading.Event()
        fail_code = codes[1]
        ann_code = codes[2]
        slow_first_code = codes[0]
        trigger_code = codes[3]
        raise_unexpected = False

        class _OrderAndErrorFeed(FakeMarketFeed):
            def stock_events(self, code: str) -> dict:
                c = market_feed.normalize_symbol(code)
                if raise_unexpected and c == fail_code:
                    raise RuntimeError("unexpected parser crash")
                if c == slow_first_code and not later_finished.wait(5):
                    raise AssertionError("未能在首只股票等待时并发取得后续证据")
                if c == fail_code:
                    raise market_feed.MarketDataError("上游事件超时")
                ev = super().stock_events(c)
                if c == trigger_code:
                    later_finished.set()
                return ev

        feed = _OrderAndErrorFeed(self.now, self.day)
        for code in codes:
            feed.quotes[code] = dict(feed.quotes["sh.600519"], code=code)
        feed.events_by_code[ann_code] = {
            "announcements": [{"date": trade_date, "category": "风险", "title": "并发保序公告证据"}],
        }

        class _EchoModel:
            def __init__(self):
                self.config = SimpleNamespace(model="fixture-review")
                self.calls = 0

            def generate_text_with_usage(self, system, messages, temperature):
                self.calls += 1
                return "复盘 AI 摘要内容", None

        model = _EchoModel()
        db = self.database(codes)
        # 只读自选，等价行情保持插入顺序，避免持仓核验的独立取数干扰并发测试。
        with patch.object(workbench_v2, "_active_llm_adapter", return_value=model):
            rev = workbench_v2.get_daily_review(db, feed=feed)
            expected_order = [item["code"] for item in rev["checkup"][:10]]
            self.assertEqual(expected_order[0], slow_first_code)
            self.assertEqual(list(rev["event_summary"].keys()), expected_order)
            self.assertEqual(
                rev["event_summary"][fail_code],
                ai_facts.event_lines(market_feed.failed_stock_events(fail_code, trade_date), trade_date),
            )
            self.assertIn("并发保序公告证据", rev["event_summary"][ann_code]["announcements"])

            # AI 摘要指纹与缓存契约保持不变
            later_finished.clear()
            gen = workbench_v2.generate_review_ai(db, feed=feed)
            self.assertEqual(gen["ai_digest"], rev["ai_digest"])
            later_finished.clear()
            rev_cached = workbench_v2.get_daily_review(db, feed=feed)
            self.assertEqual(rev_cached["market_wrap_source"], "ai")
            self.assertFalse(rev_cached["ai_stale"])
            self.assertEqual(model.calls, 1)

        # 未预期异常必须原样向上传播，不得被吞为 failed_stock_events
        later_finished.set()
        raise_unexpected = True
        with self.assertRaisesRegex(RuntimeError, "unexpected parser crash"):
            workbench_v2.get_daily_review(db, feed=feed)

    def test_review_historical_never_fetches_or_mixes_new_announcements(self):
        live_date = self.day
        hist_date = "2026-11-10"
        event_calls: list[str] = []

        class _NoHistEventsFeed(FakeMarketFeed):
            def stock_events(self, code: str) -> dict:
                event_calls.append(code)
                raise AssertionError("历史复盘分支绝不得调用 stock_events")

        feed = _NoHistEventsFeed(self.now, self.day)
        feed.events_by_code["sh.600519"] = {
            "announcements": [{"date": live_date, "category": "风险", "title": "今日突发绝不混入历史公告"}],
        }

        db = self.database(["sh.600519", "sh.688256"])
        hist = workbench_v2.get_daily_review(db, date_str=hist_date, feed=feed)

        self.assertTrue(hist["is_historical_view"])
        self.assertEqual(event_calls, [])
        self.assertEqual(hist["event_summary"], {})
        self.assertNotIn("今日突发绝不混入历史公告", json.dumps(hist, ensure_ascii=False))

    def test_watchlist_and_review_leaf_only_exec_no_pool_exhaustion_or_extra_queries(self):
        codes = ["sh.600519", "sh.688256", "sz.002594"]
        feed = FakeMarketFeed(self.now, self.day)
        original_chart = feed.stock_chart
        overview = self.enterContext(patch.object(feed, "market_overview", wraps=feed.market_overview))
        quotes = self.enterContext(patch.object(feed, "batch_quotes", wraps=feed.batch_quotes))
        charts = self.enterContext(patch.object(feed, "stock_chart", wraps=original_chart))

        def check_calls(*expected):
            self.assertEqual((overview.call_count, quotes.call_count, charts.call_count), expected)
            for method in (overview, quotes, charts):
                method.reset_mock()

        db = self.database(codes)
        caller = threading.current_thread()

        class LeafPool(ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                # 回归时直接报告嵌套调用，避免单线程池互等而挂住整套 CI。
                if threading.current_thread() != caller:
                    raise AssertionError("行情任务向自身线程池提交子任务")
                return super().submit(*args, **kwargs)

        with LeafPool(max_workers=1) as single_exec, patch.object(workbench_v2, "_EXEC", single_exec):
            wl = workbench_v2.get_watchlist(db, feed=feed)
            self.assertEqual(len(wl), 3)
            self.assertTrue(all(item["bar_scored"] for item in wl))
            check_calls(0, 1, 3)

            rev = workbench_v2.get_daily_review(db, feed=feed)
            self.assertEqual(len(rev["checkup"]), 3)
            check_calls(1, 1, 3)

            # 自选传入预取行情且 allow_chart_fetch=False 时零行情/日K调用
            prefetched_q = {c: dict(feed.quotes[c]) for c in codes}
            wl_cached = workbench_v2.get_watchlist(
                db,
                feed=feed,
                prefetched_quotes=prefetched_q,
                allow_chart_fetch=False,
            )
            self.assertEqual(len(wl_cached), 3)
            check_calls(0, 0, 0)

            # 单股日K触发 MarketDataError 保持降级语义，不中断整页
            def missing_chart(code, *args, **kwargs):
                if code == "sh.688256":
                    raise market_feed.MarketDataError("日K暂缺")
                return original_chart(code, *args, **kwargs)

            charts.side_effect = missing_chart
            wl_deg = {item["code"]: item for item in workbench_v2.get_watchlist(db, feed=feed)}
            self.assertFalse(wl_deg["sh.688256"]["bar_scored"])
            self.assertTrue(wl_deg["sh.600519"]["bar_scored"])
            rev_deg = workbench_v2.get_daily_review(db, feed=feed)
            self.assertEqual(len(rev_deg["checkup"]), 3)

            # 自选 batch_quotes 触发 MarketDataError 仍降级返回基础条目
            charts.side_effect = None
            quotes.side_effect = market_feed.MarketDataError("行情接口抖动")
            wl_no_q = workbench_v2.get_watchlist(db, feed=feed)
            self.assertEqual(len(wl_no_q), 3)
            self.assertTrue(all(item["score"] is None for item in wl_no_q))

            # 未预期异常必须原样传播（自选与复盘均不吞异常）
            quotes.side_effect = None
            charts.side_effect = RuntimeError("unexpected chart boom")
            with self.assertRaisesRegex(RuntimeError, "unexpected chart boom"):
                workbench_v2.get_watchlist(db, feed=feed)
            with self.assertRaisesRegex(RuntimeError, "unexpected chart boom"):
                workbench_v2.get_daily_review(db, feed=feed)

    def test_quote_finishing_before_daily_chart_returns_the_same_detail(self):
        code = "sh.688256"
        feed = FakeMarketFeed(self.now, self.day)
        db = self.database([code])
        quote = dict(feed.quotes[code])
        del quote["chg_5d"], quote["chg_60d"]
        daily = feed.stock_chart(code, "day")
        weekly = feed.stock_chart(code, "week")
        bars = daily["bars"]
        changes = {
            f"chg_{n}d": round(100 * (bars[-1]["close"] / bars[-n-1]["close"] - 1), 2)
            for n in (5, 60)
        }

        def inspect(detail, chart):
            return workbench_v2.inspect_stock_workspace(
                db, code, period="week", feed=feed, prefetched=(detail, chart, weekly), include_events=False,
            )

        with patch.object(feed, "stock_chart", side_effect=AssertionError("重复请求日线")):
            first = inspect(quote, daily)
            self.assertEqual(first, inspect({**quote, **changes}, daily))
            self.assertNotIn("chg_5d", quote)
            explicit = dict(quote, chg_5d=0, chg_60d=None)
            self.assertEqual(inspect(explicit, daily)["detail"], explicit)
            for other in (dict(daily, code="sh.600519"), dict(daily, trade_date="2026-12-10"),
                          dict(daily, bars=bars[:-1]), weekly):
                self.assertEqual(inspect(quote, other)["detail"], quote)
            short = inspect(quote, dict(daily, bars=bars[-30:]))["detail"]
            self.assertEqual(short["chg_5d"], changes["chg_5d"])
            self.assertNotIn("chg_60d", short)

    def test_live_html_boot_script_precedes_blocking_stylesheets_without_private_prefetch(self):
        head = Path(__file__).with_name("live.html").read_text(encoding="utf-8").split("</head>")[0]
        self.assertEqual(head.count("window.__guanshiBoot"), 1)
        boot = head.index("window.__guanshiBoot")
        first_sheet = head.index('rel="stylesheet"')
        self.assertLess(boot, first_sheet)
        self.assertIn("data-theme", head[:boot])
        sheets = re.findall(r'<link rel="stylesheet" href="([^"]+)"', head)
        self.assertEqual(sheets, ["app.css", "live.css", "workspace.css"])
        self.assertGreater(head.index('src="live.js"'), head.rindex('rel="stylesheet"'))
        self.assertEqual(
            set(re.findall(r"""['"](/api/[^'"]+)['"]""", head[:first_sheet])),
            {"/api/auth/session", "/api/v2/bootstrap?", "/api/v2/screener?", "/api/v2/review?"},
        )


if __name__ == "__main__":
    unittest.main()
