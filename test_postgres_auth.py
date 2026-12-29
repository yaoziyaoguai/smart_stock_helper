"""认证会话、受控邀请码注册、权限隔离与 PostgreSQL 双后端/迁移回归测试。"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4
from urllib.parse import quote

import auth_service
import db_backend
import guanshi as app
import live_http
import live_ledger
import live_research
import llm_provider
import research_history
import workbench_v2
from scripts import migrate_sqlite_to_pg
from test_guanshi import snapshot as make_snapshot


def _start_test_server(db_target, *, public_origin=None, hithink=None):
    """启动 live_http.serve，返回本机端口（禁止监听时返回进程内服务）和停止函数。"""
    holder = {}
    ready = threading.Event()
    done = threading.Event()

    class TestServer(live_http._BoundedThreadingHTTPServer):
        def server_bind(self):
            try:
                super().server_bind()
            except PermissionError:
                # 禁止监听时由 socketpair 直接交给原线程池和 Handler，跳过 TCP 专属选项。
                self.server_port = 0
                self.RequestHandlerClass.disable_nagle_algorithm = False
                self.server_activate = lambda: None
                self.shutdown = done.set

        def serve_forever(self):
            holder["server"] = self
            ready.set()
            if self.server_port:
                super().serve_forever()
            else:
                done.wait()

    def run():
        live_http.serve(db_target, 0, host="127.0.0.1", public_origin=public_origin, hithink=hithink)

    t = threading.Thread(target=run, daemon=True)
    with patch.object(live_http, "_BoundedThreadingHTTPServer", TestServer):
        t.start()
        assert ready.wait(timeout=5), "测试 HTTP 服务启动超时"
    server = holder["server"]

    def stop():
        server.shutdown()
        t.join(timeout=3)

    return server.server_port or server, stop


def _http_connection(port):
    if isinstance(port, int):
        return HTTPConnection("127.0.0.1", port, timeout=10)
    server = port
    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    conn.sock, peer = socket.socketpair()
    conn.sock.settimeout(conn.timeout)
    server.process_request(peer, ("127.0.0.1", 0))
    return conn


def _http(port, method, path, *, body=None, headers=None):
    conn = _http_connection(port)
    req_headers = {"Host": f"127.0.0.1:{conn.port}"}
    if headers:
        req_headers.update(headers)
    payload = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=req_headers)
    resp = conn.getresponse()
    raw = resp.read()
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    set_cookies = resp.headers.get_all("Set-Cookie") or []
    conn.close()
    parsed = json.loads(raw) if "application/json" in resp_headers.get("content-type", "") else raw
    return resp.status, resp_headers, set_cookies, parsed


def _cookie_pair(set_cookies):
    assert set_cookies, "未返回 Set-Cookie"
    return set_cookies[0].split(";", 1)[0]


def temporary_workspace(test, dsn):
    """只清理由本次测试独占创建的 schema，同一专用测试库重跑不共享旧记录。"""
    schema = f"user_{uuid4().int}"

    def cleanup():
        with closing(app.connect(dsn)) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')

    with closing(app.connect(dsn)) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        test.addCleanup(cleanup)
        db_backend.init_pg_user_schema(conn, schema)
    return schema


def _seed_sync_source(path):
    """发布一个交易日，便于在同步中修改单个值而不影响行数。"""
    with closing(sqlite3.connect(path)) as db, db:
        research_history._setup(db)
        db.execute("INSERT INTO span VALUES('2026-12-03','2026-12-03','2026-12-03')")
        db.execute("INSERT INTO calendar VALUES('2026-12-03','2026-12-02','2026-11-30')")
        db.execute("INSERT INTO weeks VALUES('2026-11-30','2026-12-03','2026-11-30')")
        db.execute("INSERT INTO members VALUES('2026-11-30','sh.600000','浦发银行')")
        for code in ("sh.510300", "sh.600000"):
            db.execute("INSERT INTO symbols VALUES(?,1)", (code,))
            db.execute(research_history.INSERT_BAR,
                       ("2026-12-03", code, 10, 10.5, 9.8, 10.2, 10, 10.2, 1, 1e8, 1e7, 1.2, 12, 1.1, 1, 0))
        research_history._publish(db)
        return research_history.coverage(db)


def _seed_preserved_ledger(db, *, source):
    """两边的手动持仓不同，自动舱同号且同日持有同一证券的权益。"""
    workbench_v2.ensure_v2_schema(db)
    name, code, cash, sequence = (
        ("源舱", "sh.600036", 810000, 3) if source else ("目标舱", "sz.000001", 920000, 7)
    )
    stamp = "2026-12-03 10:00:00"
    with db_backend.transaction(db):
        db.execute("UPDATE v2_account SET cash=?, fill_sequence=? WHERE id=1", (cash, sequence))
        db.execute(
            """INSERT INTO v2_positions(code, name, quantity, locked_date, corp_baseline_date, avg_cost, updated_at)
               VALUES(?, '手动持仓', 100, '2026-12-02', '2026-12-02', 10, ?)""", (code, stamp),
        )
        db.execute(
            """INSERT INTO v2_orders(id, code, name, side, order_type, quantity, status, submitted_at, submitted_trade_date)
               VALUES(?, ?, '手动委托', 'sell', 'market', 100, 'pending', ?, '2026-12-03')""", (sequence, code, stamp),
        )
        db.execute(
            """INSERT INTO v2_corp_actions_applied(scope_key, code, ex_date, pre_qty, post_qty, applied_at)
               VALUES('manual', ?, '2026-12-03', 100, 120, ?)""", (code, stamp),
        )
        db.execute(
            """INSERT INTO v2_quant_bots(id, name, strategy_id, status, pool, initial_cash, cash, params_json,
                       started_date, last_synced_at, peak_equity, created_at, execution_version)
               VALUES(1, ?, 'etf_rotation', 'active', 'etf_core', 1000000, ?, '{}',
                      '2026-11-16', ?, 1000000, '2026-11-16 09:30:00', 'open-v2')""", (name, cash, stamp),
        )
        if not source:
            db.execute(
                """INSERT INTO v2_corp_actions_applied(scope_key, code, ex_date, pre_qty, post_qty, applied_at)
                   VALUES('bot:1', 'sh.600000', '2026-12-03', 500, 550, ?)""", (stamp,),
            )
            return
        # 第一笔仍待上市、未付现，第二笔已过账，两笔合起来覆盖全部 28 列。
        columns = workbench_v2.CORP_ACTIONS_APPLIED_COLUMNS
        db.executemany(
            f"INSERT INTO v2_corp_actions_applied({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
            [
                ("bot:1", "sh.600000", "浦发银行", "2026-12-03", 2, 1.25, 100, 100, 0, "10送2派1.25", stamp,
                 "2026-12-02", "2026-12-07", 100, "stock_events", stamp, None, None, None,
                 "2026-12-08", "2026-12-02", 20, "scheduled", None, 205.25, 12.75, 9.5, "2026-11-16"),
                ("bot:1", "sh.600519", "贵州茅台", "2026-12-01", 1, 3, 200, 220, 60, "10送1派3",
                 "2026-12-01 10:00:00", "2026-11-30", "2026-12-02", 200, "stock_events", "2026-12-01 10:00:00",
                 "2026-12-02 11:00:00", 2, 6000, "2026-12-02", "2026-11-30", 20, "credited",
                 "2026-12-02 09:30:00", None, None, None, None),
            ],
        )


def _check_preserved_migration(test, dst, schema, migrate):
    path = Path(test.enterContext(tempfile.TemporaryDirectory())) / "personal.sqlite3"
    with patch.object(auth_service, "bootstrap_from_env"):
        app.initialize(path)
    with closing(app.connect(path)) as src:
        _seed_preserved_ledger(src, source=True)
        incoming = [dict(r) for r in src.execute("SELECT * FROM v2_corp_actions_applied WHERE scope_key='bot:1'")]
    test.assertEqual([len(r) for r in incoming], [28, 28])
    _seed_preserved_ledger(dst, source=False)

    def rows(table):
        return [dict(r) for r in dst.execute(f"SELECT * FROM {table}")]

    manual = {table: rows(table) for table in ("v2_account", "v2_positions", "v2_orders")}
    original = rows("v2_corp_actions_applied")
    mapped_id = None
    for attempt in (1, 2):
        with test.subTest(attempt=attempt):
            report = migrate(path)
            test.assertEqual(report["user_schema"], schema)
            test.assertEqual(report["v2_account_ledger"], "target_preserved")
            test.assertEqual(report["personal"]["v2_corp_actions_applied"], 4)
            for table, before in manual.items():
                test.assertEqual(rows(table), before, table)
            bots = rows("v2_quant_bots")
            test.assertEqual(len(bots), 2)
            ids = {r["name"]: r["id"] for r in bots}
            test.assertEqual(ids["目标舱"], 1)
            if attempt == 1:
                mapped_id = ids["源舱"]
                test.assertNotEqual(mapped_id, 1)
            test.assertEqual(ids["源舱"], mapped_id)
            expected = [dict(r, scope_key=f"bot:{mapped_id}") for r in incoming]
            test.assertCountEqual(rows("v2_corp_actions_applied"), original + expected)
            test.assertEqual(workbench_v2.quant_bot_unlisted_shares(dst, mapped_id, "2026-12-03"), {"sh.600000": 20})
            test.assertEqual(workbench_v2.quant_bot_receivable_dividend(dst, mapped_id, "2026-12-03"), 12.5)


class TestDbBackendHelpers(unittest.TestCase):
    def test_translate_sql_handles_literals_and_percent(self):
        sql = "SELECT * FROM t WHERE a = ? AND b LIKE '%?%' AND c = 'it''s ? %' AND d = ?"
        translated = db_backend._translate_sql(sql)
        self.assertEqual(
            translated,
            "SELECT * FROM t WHERE a = %s AND b LIKE '%%?%%' AND c = 'it''s ? %%' AND d = %s",
        )

    def test_fix5_translate_sql_dollar_nested_comments_escape_strings_and_jsonb(self):
        # 1. 美元引用 $tag$...$tag$ 与 $$...$$：保留 ?、转义 %，且不把 $1 误判为美元引用。
        s_dollar = "SELECT $tag$literal ? 50%$tag$, $$another ? 100%$$, $1 WHERE x = ?"
        self.assertEqual(
            db_backend._translate_sql(s_dollar),
            "SELECT $tag$literal ? 50%%$tag$, $$another ? 100%%$$, $1 WHERE x = %s",
        )
        # 2. 嵌套块注释 /* /* ? % */ ? % */：外层结束前不提前退出注释。
        s_comment = "SELECT /* outer /* inner ? % */ still ? % */ a FROM t WHERE b = ?"
        self.assertEqual(
            db_backend._translate_sql(s_comment),
            "SELECT /* outer /* inner ? %% */ still ? %% */ a FROM t WHERE b = %s",
        )
        # 3. E'...\'' 转义字符串：\' 与 \\ 不提前闭合字面量，内部 ? 保留、% 转义。
        s_escape = r"SELECT E'it\'s ? % \\', e'x\'?' WHERE c = ?"
        self.assertEqual(
            db_backend._translate_sql(s_escape),
            r"SELECT E'it\'s ? %% \\', e'x\'?' WHERE c = %s",
        )
        # 4. JSONB ?| 与 ?& 运算符不被误转为 %s。
        s_jsonb = "SELECT 1 FROM t WHERE doc ?| ? AND doc ?& ? AND k = ?"
        self.assertEqual(
            db_backend._translate_sql(s_jsonb),
            "SELECT 1 FROM t WHERE doc ?| %s AND doc ?& %s AND k = %s",
        )

    def test_fix5_pg_connection_tx_inerror_savepoint_and_semicolon_begin(self):
        from psycopg.pq import TransactionStatus
        import psycopg

        class _TxInfo:
            def __init__(self):
                self.transaction_status = TransactionStatus.IDLE

        class _TxCur:
            def __init__(self, conn):
                self._conn = conn
                self.description = None
                self.rowcount = 0
                self._rows = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, sql, params=None):
                s = sql.strip()
                u = s.upper()
                self._conn.sqls.append(s)
                if u == "BEGIN":
                    self._conn.info.transaction_status = TransactionStatus.INTRANS
                elif u in ("COMMIT", "ROLLBACK"):
                    self._conn.info.transaction_status = TransactionStatus.IDLE
                elif u.startswith("SAVEPOINT "):
                    if self._conn.fail_savepoint:
                        raise psycopg.OperationalError("savepoint failed")
                    self._conn.savepoints.append(s.split()[1])
                elif u.startswith("ROLLBACK TO SAVEPOINT "):
                    self._conn.info.transaction_status = TransactionStatus.INTRANS
                elif u.startswith("RELEASE SAVEPOINT "):
                    if self._conn.info.transaction_status == TransactionStatus.INERROR:
                        raise psycopg.errors.InFailedSqlTransaction("aborted")
                    if self._conn.savepoints:
                        self._conn.savepoints.pop()
                elif u.startswith("SET SEARCH_PATH TO "):
                    self._conn.sp = tuple(x.strip() for x in s[len("SET search_path TO "):].split(","))
                elif u == "SELECT CURRENT_SCHEMA()":
                    self.description = (type("Col", (), {"name": "current_schema"})(),)
                    self._rows = [(self._conn.sp[0],)]
                elif "BOOM" in u:
                    self._conn.info.transaction_status = TransactionStatus.INERROR
                    raise psycopg.ProgrammingError("boom")

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def close(self):
                pass

        class _TxRaw:
            def __init__(self):
                self.closed = False
                self.broken = False
                self.fail_savepoint = False
                self.info = _TxInfo()
                self.sp = ("public",)
                self.sqls: list[str] = []
                self.savepoints: list[str] = []

            def cursor(self):
                return _TxCur(self)

            def close(self):
                self.closed = True

        raw = _TxRaw()
        conn = db_backend.PgConnection("postgresql://u:p@127.0.0.1:5432/d", search_path=("public",), _raw_conn=raw)
        try:
            # 1. BEGIN; / ROLLBACK; 带分号正确跟踪事务与恢复 search_path。
            conn.execute("BEGIN;")
            self.assertTrue(conn._manual_begin)
            conn.set_search_path("user_1", "public")
            self.assertEqual(conn.search_path, ("user_1", "public"))
            conn.execute("ROLLBACK;")
            self.assertFalse(conn._manual_begin)
            self.assertEqual(conn.search_path, ("public",))

            # 2. 内部 SQL 失败进入 INERROR 且异常被业务吞掉时，__exit__ 显式 ROLLBACK 并恢复 search_path。
            with conn:
                conn.set_search_path("user_2", "public")
                try:
                    conn.execute("SELECT BOOM")
                except psycopg.ProgrammingError:
                    pass
            self.assertEqual(raw.sqls[-1], "ROLLBACK")
            self.assertEqual(conn.search_path, ("public",))
            self.assertEqual(conn._tx_depth, 0)
            self.assertEqual(conn._tx_search_paths, [])

            # 3. SAVEPOINT 失败时不污染 _tx_depth 与 _tx_search_paths；嵌套 INERROR 时执行 ROLLBACK TO SAVEPOINT 并恢复 search_path。
            with conn:
                conn.set_search_path("user_1", "public")
                raw.fail_savepoint = True
                with self.assertRaises(psycopg.OperationalError):
                    with conn:
                        pass
                raw.fail_savepoint = False
                self.assertEqual(conn._tx_depth, 1)
                self.assertEqual(len(conn._tx_search_paths), 1)
                with conn:
                    conn.set_search_path("user_3", "public")
                    try:
                        conn.execute("SELECT BOOM")
                    except psycopg.ProgrammingError:
                        pass
                self.assertEqual(conn.search_path, ("user_1", "public"))
                self.assertIn("ROLLBACK TO SAVEPOINT guanshi_sp_2", raw.sqls)
            self.assertEqual(conn.search_path, ("user_1", "public"))
        finally:
            conn.close()

    def test_pg_row_supports_index_name_unpack_and_dict(self):
        row = db_backend.PgRow(("id", "blob", "name"), (7, memoryview(b"abc"), "观市"))
        self.assertEqual(row[0], 7)
        self.assertEqual(row["id"], 7)
        self.assertEqual(row["blob"], b"abc")
        self.assertEqual(tuple(row), (7, b"abc", "观市"))
        self.assertEqual(dict(row), {"id": 7, "blob": b"abc", "name": "观市"})

    def test_cli_db_arg_never_leaks_dsn_password(self):
        dsn = "postgresql://guanshi_app:SuperSecret123@postgres_prod:5432/guanshi_prod"
        self.assertEqual(db_backend.cli_db_arg(dsn), "postgres")
        self.assertEqual(db_backend.cli_db_arg(Path("/tmp/personal.sqlite3")), "/tmp/personal.sqlite3")

    def test_validate_schema_name_blocks_injection(self):
        self.assertEqual(db_backend.validate_schema_name("user_1", user_only=True), "user_1")
        for bad in ("user_1; DROP TABLE archives", "public", "user_abc", "pg_catalog"):
            with self.assertRaises(ValueError):
                db_backend.validate_schema_name(bad, user_only=True)

    def test_corp_actions_applied_migration_columns(self):
        """P1-R3-03 / R3-P1-14：迁移清单与工作台的 28 列同名、同序。"""
        tables = {table: cols for table, cols, _ in migrate_sqlite_to_pg.PERSONAL_TABLES}
        columns = tables["v2_corp_actions_applied"]
        self.assertEqual(columns, workbench_v2.CORP_ACTIONS_APPLIED_COLUMNS)
        self.assertEqual(len(columns), 28)
        self.assertEqual(columns[-4:], (
            "bonus_cost_basis", "bonus_highest_price", "bonus_stop_price", "bonus_opened_date",
        ))

    def test_waveh_target_preserved_remaps_bot_actions_sqlite(self):
        """G3 #3.1：用 SQLite 执行 migrate 的账本判断、迁移顺序、舱号映射和冲突处理。"""
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "target.sqlite3"
        with patch.object(auth_service, "bootstrap_from_env"):
            app.initialize(target)

        class SqliteTarget(sqlite3.Connection):
            def execute(self, sql, params=()):
                if sql.startswith("LOCK TABLE "):
                    return None
                return super().execute(sql, params)

        def migrate(path):
            # 单连接事务代替 PG 表锁，目标库挂在 public，跳过无关的共享表和 PG 序列。
            adapter = sqlite3.connect(":memory:", factory=SqliteTarget, isolation_level=None)
            adapter.execute("ATTACH DATABASE ? AS public", (str(target),))
            with (
                patch.object(db_backend, "connect", return_value=adapter),
                patch.object(db_backend, "init_pg_core"),
                patch.object(auth_service, "ensure_auth_schema"),
                patch.object(migrate_sqlite_to_pg, "PUBLIC_SHARED_TABLES", ()),
                patch.object(migrate_sqlite_to_pg, "_reset_sequence"),
            ):
                return migrate_sqlite_to_pg.migrate("sqlite-adapter", personal_db=path)

        with closing(app.connect(target)) as dst:
            _check_preserved_migration(self, dst, "public", migrate)

    def test_wavej_migrate_remaps_existing_bots_without_manual_ledger_and_survives_deleted_id1(self):
        """J2 P1 #2/#3：未动手动账本但目标已有自动舱时仍须重映射防串账，删除原 id=1 后重跑保持幂等不撞唯一键。"""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src_path, dst_path = tmp / "src.sqlite3", tmp / "dst.sqlite3"
        with patch.object(auth_service, "bootstrap_from_env"):
            app.initialize(src_path)
            app.initialize(dst_path)

        stamp = "2026-12-03 10:00:00"
        for db_path, name, code in ((src_path, "源舱", "sh.600519"), (dst_path, "目标舱", "sh.510300")):
            with closing(app.connect(db_path)) as conn:
                workbench_v2.ensure_v2_schema(conn)
                with db_backend.transaction(conn):
                    conn.execute(
                        """INSERT INTO v2_quant_bots(id, name, strategy_id, status, pool, initial_cash, cash, params_json,
                                   started_date, last_synced_at, peak_equity, created_at, execution_version)
                           VALUES(1, ?, 'etf_rotation', 'active', 'etf_core', 1000000, 900000, '{}',
                                  '2026-11-16', ?, 1000000, '2026-11-16 09:30:00', 'open-v2')""",
                        (name, stamp),
                    )
                    conn.execute(
                        """INSERT INTO v2_quant_positions(bot_id, code, name, quantity, avg_cost, opened_date, last_buy_date, highest_price)
                           VALUES(1, ?, ?, 100, 10.0, '2026-11-16', '2026-11-16', 10.0)""",
                        (code, name),
                    )
                    conn.execute(
                        """INSERT INTO v2_quant_signals(id, bot_id, version, signal_date, available_at, code, name, side,
                                   seq, weight, params_json, reason, status)
                           VALUES(1, 1, 'open-v2', '2026-12-03', ?, ?, ?, 'buy', 1, 0.5, '{}', 'test', 'pending')""",
                        (stamp, code, name),
                    )

        class SqliteTarget(sqlite3.Connection):
            def execute(self, sql, params=()):
                if sql.startswith("LOCK TABLE "):
                    return None
                return super().execute(sql, params)

        def run_migrate():
            adapter = sqlite3.connect(":memory:", factory=SqliteTarget, isolation_level=None)
            adapter.execute("ATTACH DATABASE ? AS public", (str(dst_path),))
            with (
                patch.object(db_backend, "connect", return_value=adapter),
                patch.object(db_backend, "init_pg_core"),
                patch.object(auth_service, "ensure_auth_schema"),
                patch.object(migrate_sqlite_to_pg, "PUBLIC_SHARED_TABLES", ()),
                patch.object(migrate_sqlite_to_pg, "_reset_sequence"),
            ):
                return migrate_sqlite_to_pg.migrate("sqlite-adapter", personal_db=src_path)

        run_migrate()
        with closing(app.connect(dst_path)) as dst:
            bots = {r["name"]: r["id"] for r in dst.execute("SELECT id, name FROM v2_quant_bots")}
            self.assertEqual(set(bots), {"目标舱", "源舱"})
            self.assertNotEqual(bots["目标舱"], bots["源舱"])
            pos_by_bot = {r["bot_id"]: r["code"] for r in dst.execute("SELECT bot_id, code FROM v2_quant_positions")}
            self.assertEqual(pos_by_bot, {bots["目标舱"]: "sh.510300", bots["源舱"]: "sh.600519"})
            # 删除目标原 id=1 信号后再次重跑迁移，源舱已迁入信号须匹配异号原记录而不重复插 id=1 撞唯一约束。
            with db_backend.transaction(dst):
                dst.execute("DELETE FROM v2_quant_signals WHERE id = 1")
        run_migrate()
        with closing(app.connect(dst_path)) as dst:
            sigs = [dict(r) for r in dst.execute("SELECT id, bot_id, code FROM v2_quant_signals ORDER BY id")]
            self.assertEqual(len(sigs), 1)
            self.assertEqual(sigs[0]["code"], "sh.600519")

    def test_sync_sqlite_research_reads_one_read_only_snapshot(self):
        """R3-P1-15：查完覆盖率后另一个连接发布新版，复制仍须读取原快照。"""
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "research.sqlite3"
        original = _seed_sync_source(path)
        coverage = research_history.coverage

        def publish_after_coverage(src):
            self.assertTrue(src.in_transaction)
            cov = coverage(src)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                src.execute("UPDATE bars SET close=close WHERE 0")
            with closing(sqlite3.connect(path)) as writer, writer:
                writer.execute("UPDATE bars SET close=10.4")
                research_history._publish(writer)
                self.assertNotEqual(coverage(writer)["revision"], original["revision"])
            return cov

        # 只替代目标端，检查 SQLite 实际交给 COPY 和批量插入的数据。
        pg = MagicMock(spec=db_backend.PgConnection)
        pg._conn = MagicMock()
        with (
            patch.object(research_history, "coverage", side_effect=publish_after_coverage) as read,
            patch.object(db_backend, "advisory_lock"),
            patch.object(db_backend, "connect", return_value=pg),
            patch.object(research_history, "_verify_research_sync", side_effect=lambda dst, cov: cov),
        ):
            research_history.sync_sqlite_research_to_pg(path, "postgresql:///test")
        read.assert_called_once()
        cursor = pg._conn.cursor.return_value.__enter__.return_value
        copy = cursor.copy.return_value.__enter__.return_value
        closes = [call.args[0][research_history.COLUMNS.index("close")] for call in copy.write_row.call_args_list]
        self.assertEqual(closes, [10.2, 10.2])
        states = [rows for (sql, rows), _ in pg.executemany.call_args_list if "research.build_state" in sql]
        self.assertEqual(states, [[(1, None, "ready", None, original["revision"])]])

    def test_verify_research_sync_rejects_tampering_with_unchanged_metadata(self):
        """R3-P1-15：行数和复制来的版本都匹配，也必须独立校验目标内容。"""
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "research.sqlite3"
        source = _seed_sync_source(path)
        with closing(sqlite3.connect(path)) as target:
            research_history._verify_research_sync(target, source)
            target.execute("UPDATE bars SET close=10.4 WHERE code='sh.600000'")
            self.assertEqual(research_history.coverage(target), source)
            changed = research_history._revision(target)
            self.assertNotEqual(changed, source["revision"])
            with self.assertRaisesRegex(RuntimeError, f"recomputed={changed}"):
                research_history._verify_research_sync(target, source)

    def test_research_sync_tables_and_pg_ddl_cover_zz500_and_new_financial_cols(self):
        sync_map = {t: cols for t, cols, _ in research_history.RESEARCH_SYNC_TABLES}
        mig_map = {t: cols for t, cols, _ in migrate_sqlite_to_pg.RESEARCH_TABLES}
        for table_map in (sync_map, mig_map):
            self.assertEqual(table_map["zz500_weeks"], ("week", "anchor", "stamp"))
            self.assertEqual(table_map["zz500_members"], ("stamp", "code", "name"))
            self.assertTrue({"ocf_per_share", "cfo_to_or_pct", "debt_ratio_pct"}.issubset(set(table_map["financials"])))

        # 用轻量 mock 验证 init_pg_research DDL 与 _copy_sqlite_research_table 对新/旧 SQLite 库的兼容性
        executed_sql: list[str] = []
        copied_batches: list[tuple[str, list[tuple]]] = []

        class FakePgConn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def execute(self, sql, params=None):
                executed_sql.append(sql)

            def executemany(self, sql, rows):
                copied_batches.append((sql, list(rows)))

        fake_pg = FakePgConn()
        db_backend.init_pg_research(fake_pg)  # type: ignore[arg-type]
        ddl_text = "\n".join(executed_sql)
        self.assertIn("research.zz500_weeks", ddl_text)
        self.assertIn("research.zz500_members", ddl_text)
        for col in ("ocf_per_share", "cfo_to_or_pct", "debt_ratio_pct"):
            self.assertIn(f"ADD COLUMN IF NOT EXISTS {col} DOUBLE PRECISION", ddl_text)

        with tempfile.TemporaryDirectory() as tmp:
            sq = Path(tmp) / "r.sqlite3"
            with closing(sqlite3.connect(sq)) as conn:
                research_history._setup(conn)
                conn.execute("INSERT INTO zz500_weeks VALUES('2024-12-09','2024-12-09','2024-12-09')")
                conn.execute("INSERT INTO zz500_members VALUES('2024-12-09','sz.002001','新和成')")
                conn.execute(
                    f"INSERT INTO financials({','.join(research_history.FINANCIAL_COLUMNS)}) "
                    f"VALUES({','.join('?' for _ in research_history.FINANCIAL_COLUMNS)})",
                    ("sz.002001", "2024-09-30", "2024-10-29", 15.0, 40.0, 20.0, 1e9, 5e9, 12.0, 10.0, 11.0, 10.0, 8.0, 1.85, 22.5, 45.0),
                )
                conn.commit()
                c_w = research_history._copy_sqlite_research_table(conn, fake_pg, "zz500_weeks", ("week", "anchor", "stamp"))  # type: ignore[arg-type]
                c_m = research_history._copy_sqlite_research_table(conn, fake_pg, "zz500_members", ("stamp", "code", "name"))  # type: ignore[arg-type]
                c_f = research_history._copy_sqlite_research_table(conn, fake_pg, "financials", research_history.FINANCIAL_COLUMNS)  # type: ignore[arg-type]
                self.assertEqual((c_w, c_m, c_f), (1, 1, 1))
                self.assertIn("ocf_per_share", copied_batches[-1][0])
                self.assertIn("cfo_to_or_pct", copied_batches[-1][0])
                self.assertIn("debt_ratio_pct", copied_batches[-1][0])
                self.assertEqual(copied_batches[-1][1][0][-3:], (1.85, 22.5, 45.0))


class TestAuthHttpFlowSqlite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "personal.sqlite3"
        app.initialize(self.db_path)
        with closing(app.connect(self.db_path)) as db:
            auth_service.ensure_admin_user(
                db, email="admin@example.com", password="AdminPassword!123", display_name="主理人"
            )
            self.invite_code = auth_service.get_auth_settings(db)["invite_code"]
        self.port, self.stop = _start_test_server(self.db_path)

    def tearDown(self):
        self.stop()
        self.tmp.cleanup()

    def test_full_auth_csrf_invite_role_and_ratelimit(self):
        # 1. /api/livez 与 /api/auth/session 放行，未登录主页 302 跳转 /auth.html，数据 API 401。
        st, _, _, data = _http(self.port, "GET", "/api/livez")
        self.assertEqual(st, 200)
        self.assertEqual(data, {"ok": True})

        st, hdrs, _, _ = _http(self.port, "GET", "/")
        self.assertEqual(st, 302)
        self.assertEqual(hdrs["location"], "/auth.html")

        st, hdrs, _, _ = _http(self.port, "GET", "/live.html")
        self.assertEqual(st, 302)
        self.assertEqual(hdrs["location"], "/auth.html")

        st, _, _, data = _http(self.port, "GET", "/api/status")
        self.assertEqual(st, 401)

        st, _, _, data = _http(self.port, "GET", "/api/auth/session")
        self.assertEqual(st, 200)
        self.assertFalse(data["authenticated"])
        self.assertTrue(data["auth_required"])
        self.assertTrue(data["registration_open"])

        # 2. 登录失败 401 与滑窗限流 429（用独立 X-Real-IP 避免影响后续正常登录用例）。
        for _ in range(10):
            st, _, _, _ = _http(
                self.port, "POST", "/api/auth/login",
                body={"email": "admin@example.com", "password": "wrong-password"},
                headers={"X-Real-IP": "198.51.100.9"},
            )
            self.assertEqual(st, 401)
        st, _, _, data = _http(
            self.port, "POST", "/api/auth/login",
            body={"email": "admin@example.com", "password": "wrong-password"},
            headers={"X-Real-IP": "198.51.100.9"},
        )
        self.assertEqual(st, 429)
        self.assertIn("频繁", data["error"])

        # 3. 管理员正常登录，校验 HttpOnly Cookie、/auth.html 反向跳转与 CSRF 防护。
        st, _, cookies, data = _http(
            self.port, "POST", "/api/auth/login",
            body={"email": "admin@example.com", "password": "AdminPassword!123"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(data["authenticated"])
        self.assertEqual(data["user"]["role"], "admin")
        self.assertIn("HttpOnly", cookies[0])
        self.assertIn("SameSite=Lax", cookies[0])
        admin_cookie = _cookie_pair(cookies)
        admin_csrf = data["csrf_token"]

        st, hdrs, _, _ = _http(self.port, "GET", "/auth.html", headers={"Cookie": admin_cookie})
        self.assertEqual(st, 302)
        self.assertEqual(hdrs["location"], "/live.html")

        st, _, _, data = _http(self.port, "GET", "/api/status", headers={"Cookie": admin_cookie})
        self.assertEqual(st, 200)

        # 缺少 CSRF 令牌的写接口必须 403 拒绝。
        st, _, _, _ = _http(
            self.port, "POST", "/api/auth/admin",
            body={"rotate_invite": True},
            headers={"Cookie": admin_cookie},
        )
        self.assertEqual(st, 403)

        # 4. 错误邀请码被拒，正确邀请码注册普通成员。
        st, _, _, _ = _http(
            self.port, "POST", "/api/auth/register",
            body={
                "email": "member1@example.com",
                "display_name": "研究员甲",
                "password": "MemberPass!123",
                "invite_code": "WRONG-CODE-0000",
            },
        )
        self.assertEqual(st, 403)

        st, _, m_cookies, m_data = _http(
            self.port, "POST", "/api/auth/register",
            body={
                "email": "member1@example.com",
                "display_name": "研究员甲",
                "password": "MemberPass!123",
                "invite_code": self.invite_code.lower().replace("-", ""),
            },
        )
        self.assertEqual(st, 201)
        self.assertEqual(m_data["user"]["role"], "member")
        member_cookie = _cookie_pair(m_cookies)
        member_csrf = m_data["csrf_token"]

        # 5. 普通成员不可操作管理员接口与模型配置，/api/llm-config 返回只读脱敏视图。
        st, _, _, _ = _http(self.port, "GET", "/api/auth/admin", headers={"Cookie": member_cookie})
        self.assertEqual(st, 403)

        st, _, _, cfg = _http(self.port, "GET", "/api/llm-config", headers={"Cookie": member_cookie})
        self.assertEqual(st, 200)
        self.assertFalse(cfg["can_manage"])
        self.assertEqual(cfg["providers"], [])

        st, _, _, _ = _http(
            self.port, "POST", "/api/llm-config/active",
            body={"id": None},
            headers={"Cookie": member_cookie, "X-CSRF-Token": member_csrf},
        )
        self.assertEqual(st, 403)

        # 6. 管理员更换邀请码后旧码失效，关闭注册后新码亦被拒绝。
        st, _, _, adm = _http(
            self.port, "POST", "/api/auth/admin",
            body={"rotate_invite": True},
            headers={"Cookie": admin_cookie, "X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(st, 200)
        new_code = adm["invite_code"]
        self.assertNotEqual(new_code, self.invite_code)
        self.assertEqual(len(adm["users"]), 2)

        st, _, _, _ = _http(
            self.port, "POST", "/api/auth/register",
            body={
                "email": "member2@example.com",
                "display_name": "研究员乙",
                "password": "MemberPass!456",
                "invite_code": self.invite_code,
            },
        )
        self.assertEqual(st, 403)

        st, _, _, adm = _http(
            self.port, "POST", "/api/auth/admin",
            body={"registration_mode": "closed"},
            headers={"Cookie": admin_cookie, "X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(st, 200)
        self.assertFalse(adm["registration_open"])

        st, _, _, _ = _http(
            self.port, "POST", "/api/auth/register",
            body={
                "email": "member2@example.com",
                "display_name": "研究员乙",
                "password": "MemberPass!456",
                "invite_code": new_code,
            },
        )
        self.assertEqual(st, 403)

        # 7. 退出登录后原 Cookie 立即失效。
        st, _, _, _ = _http(
            self.port, "POST", "/api/auth/logout",
            body={},
            headers={"Cookie": member_cookie, "X-CSRF-Token": member_csrf},
        )
        self.assertEqual(st, 200)
        st, _, _, _ = _http(self.port, "GET", "/api/status", headers={"Cookie": member_cookie})
        self.assertEqual(st, 401)

    def test_ai_quota_permissions_and_batch_invite_codes(self):
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        from test_workbench_v2 import FakeMarketFeed

        # 管理员登录
        st, _, cookies, data = _http(
            self.port,
            "POST",
            "/api/auth/login",
            body={"email": "admin@example.com", "password": "AdminPassword!123"},
        )
        self.assertEqual(st, 200)
        admin_cookie = _cookie_pair(cookies)
        admin_csrf = data["csrf_token"]

        # 批量生成 3 个同事单次试用邀请码（默认 20 美元配额）。
        st, _, _, inv_resp = _http(
            self.port,
            "POST",
            "/api/auth/admin/invites",
            body={"action": "create", "count": 3, "max_uses": 1, "quota_usd": 20.0, "label": "同事试用"},
            headers={"Cookie": admin_cookie, "X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(st, 200)
        created = inv_resp["created_codes"]
        self.assertEqual(len(created), 3)
        self.assertEqual(len({c["code"] for c in created}), 3)

        # 同事 1 用第 1 个单次邀请码注册成功，同一码二次注册必须被拒。
        st, _, m1_cookies, m1_data = _http(
            self.port,
            "POST",
            "/api/auth/register",
            body={
                "email": "colleague1@example.com",
                "display_name": "同事甲",
                "password": "Colleague!123",
                "invite_code": created[0]["code"],
            },
        )
        self.assertEqual(st, 201)
        m1_cookie = _cookie_pair(m1_cookies)
        m1_csrf = m1_data["csrf_token"]
        m1_id = m1_data["user"]["id"]

        st, _, _, err = _http(
            self.port,
            "POST",
            "/api/auth/register",
            body={
                "email": "colleague2@example.com",
                "display_name": "同事乙",
                "password": "Colleague!456",
                "invite_code": created[0]["code"],
            },
        )
        self.assertEqual(st, 403)
        self.assertIn("已", err["error"])

        # 管理员作废第 2 个邀请码后不可注册。
        st, _, _, _ = _http(
            self.port,
            "POST",
            "/api/auth/admin/invites",
            body={"action": "revoke", "id": created[1]["id"]},
            headers={"Cookie": admin_cookie, "X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(st, 200)
        st, _, _, _ = _http(
            self.port,
            "POST",
            "/api/auth/register",
            body={
                "email": "colleague2@example.com",
                "display_name": "同事乙",
                "password": "Colleague!456",
                "invite_code": created[1]["code"],
            },
        )
        self.assertEqual(st, 403)

        # 普通成员不可调用邀请码管理、配额管理或模型测联接口。
        for ep, payload in (
            ("/api/auth/admin/invites", {"action": "create", "count": 1}),
            ("/api/auth/admin/user-quota", {"user_id": m1_id, "ai_quota_usd": 999}),
            ("/api/llm-config/test", {"type": "gemini", "model": "gemini-4-neon", "api_key": "AIzaFakeKey123456"}),
        ):
            st, _, _, _ = _http(
                self.port,
                "POST",
                ep,
                body=payload,
                headers={"Cookie": m1_cookie, "X-CSRF-Token": m1_csrf},
            )
            self.assertEqual(st, 403, f"普通成员应无法调用 {ep}")

        # 管理员配置激活 Gemini 4 Neon (high)。
        st, _, _, _ = _http(
            self.port,
            "POST",
            "/api/llm-config/providers",
            body={
                "id": "gemini-ultra",
                "label": "Gemini 4 Neon",
                "type": "gemini",
                "model": "gemini-4-neon",
                "thinking_level": "high",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "api_key": "AIzaQuotaTestKey12345678",
                "activate": True,
            },
            headers={"Cookie": admin_cookie, "X-CSRF-Token": admin_csrf},
        )
        self.assertEqual(st, 200)

        # 普通成员可在 /api/llm-config 查看自己的 20 美元配额。
        st, _, _, cfg = _http(self.port, "GET", "/api/llm-config", headers={"Cookie": m1_cookie})
        self.assertEqual(st, 200)
        self.assertEqual(cfg["ai_quota"]["ai_quota_usd"], 20.0)
        self.assertEqual(cfg["ai_quota"]["ai_spent_usd"], 0.0)
        self.assertTrue(cfg["ai_quota"]["ai_enabled"])

        # 模拟 Gemini 4 Neon 响应，核验扣费、日缓存免费、20 美元硬拦截与停用开关。
        fake_feed = FakeMarketFeed(datetime(2026, 12, 4, 15, 30, tzinfo=ZoneInfo("Asia/Shanghai")), "2026-12-04")
        gemini_calls = []

        def fake_gemini(url, payload, headers, timeout=90):
            gemini_calls.append(payload)
            return {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "### 1. 核心结论\n模拟研判通过。"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 2000,
                    "candidatesTokenCount": 500,
                    "thoughtsTokenCount": 1500,
                },
            }

        with (
            patch("market_feed.default_feed", return_value=fake_feed),
            patch.object(llm_provider, "_http_json", side_effect=fake_gemini),
        ):
            # 第 1 次个股 AI 诊断：走模型并扣费。
            st, _, _, r1 = _http(
                self.port,
                "POST",
                "/api/v2/ai/stock",
                body={"code": "sh.688256", "mode": "swing", "force": False},
                headers={"Cookie": m1_cookie, "X-CSRF-Token": m1_csrf},
            )
            self.assertEqual(st, 200)
            self.assertFalse(r1["cached"])
            self.assertEqual(len(gemini_calls), 1)
            self.assertEqual(gemini_calls[0]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "HIGH"})
            spent_1 = r1["ai_quota"]["ai_spent_usd"]
            # (2000*3 + 2000*15)/1e6 = 0.036
            self.assertAlmostEqual(spent_1, 0.036, places=5)
            self.assertEqual(r1["ai_quota"]["call_count"], 1)

            # 同日非强制二次读取走缓存，不调用 Gemini 且不扣费。
            st, _, _, r1_cached = _http(
                self.port,
                "POST",
                "/api/v2/ai/stock",
                body={"code": "sh.688256", "mode": "swing", "force": False},
                headers={"Cookie": m1_cookie, "X-CSRF-Token": m1_csrf},
            )
            self.assertEqual(st, 200)
            self.assertTrue(r1_cached["cached"])
            self.assertEqual(len(gemini_calls), 1)
            self.assertAlmostEqual(r1_cached["ai_quota"]["ai_spent_usd"], spent_1, places=6)

            # 将同事甲消耗推满至 20.0 美元，验证后续所有 AI 写调用被 429 拦截且不再发请求到 Gemini。
            with closing(app.connect(self.db_path)) as db:
                auth_service.record_user_ai_usage(
                    db,
                    m1_id,
                    provider_type="gemini",
                    model="gemini-4-neon",
                    endpoint="chat",
                    prompt_tokens=100,
                    output_tokens=100,
                    thought_tokens=0,
                    cached_tokens=0,
                    cost_usd=20.0,
                )

            for ep, payload in (
                ("/api/v2/ai/chat", {"code": "sh.688256", "mode": "swing", "question": "还能买吗？"}),
                ("/api/v2/ai/stock", {"code": "sh.688256", "mode": "swing", "force": True}),
                ("/api/v2/ai/review", {"force": True}),
            ):
                st, _, _, blocked = _http(
                    self.port,
                    "POST",
                    ep,
                    body=payload,
                    headers={"Cookie": m1_cookie, "X-CSRF-Token": m1_csrf},
                )
                self.assertEqual(st, 429, f"{ep} 超出 20 美元配额应返回 429")
                self.assertIn("配额已用完", blocked["error"])
            self.assertEqual(len(gemini_calls), 1)

            # 已缓存的当日诊断在额度用完后仍可只读查看。
            st, _, _, still_cached = _http(
                self.port,
                "POST",
                "/api/v2/ai/stock",
                body={"code": "sh.688256", "mode": "swing", "force": False},
                headers={"Cookie": m1_cookie, "X-CSRF-Token": m1_csrf},
            )
            self.assertEqual(st, 200)
            self.assertTrue(still_cached["cached"])

            # 管理员暂停 AI 权限 -> 403；重新开启并清零已用/调整上限 -> 恢复 200。
            st, _, _, adm = _http(
                self.port,
                "POST",
                "/api/auth/admin/user-quota",
                body={"user_id": m1_id, "ai_enabled": False},
                headers={"Cookie": admin_cookie, "X-CSRF-Token": admin_csrf},
            )
            self.assertEqual(st, 200)
            m1_row = next(u for u in adm["users"] if u["id"] == m1_id)
            self.assertFalse(m1_row["ai_enabled"])

            st, _, _, paused = _http(
                self.port,
                "POST",
                "/api/v2/ai/chat",
                body={"code": "sh.688256", "mode": "swing", "question": "继续追问"},
                headers={"Cookie": m1_cookie, "X-CSRF-Token": m1_csrf},
            )
            self.assertEqual(st, 403)
            self.assertIn("暂停", paused["error"])

            st, _, _, _ = _http(
                self.port,
                "POST",
                "/api/auth/admin/user-quota",
                body={"user_id": m1_id, "ai_enabled": True, "ai_quota_usd": 25.0, "reset_spent": True},
                headers={"Cookie": admin_cookie, "X-CSRF-Token": admin_csrf},
            )
            self.assertEqual(st, 200)

            st, _, _, resumed = _http(
                self.port,
                "POST",
                "/api/v2/ai/chat",
                body={"code": "sh.688256", "mode": "swing", "question": "恢复后再问一次"},
                headers={"Cookie": m1_cookie, "X-CSRF-Token": m1_csrf},
            )
            self.assertEqual(st, 200)
            self.assertEqual(len(gemini_calls), 2)
            self.assertEqual(resumed["ai_quota"]["ai_quota_usd"], 25.0)
            self.assertAlmostEqual(resumed["ai_quota"]["ai_spent_usd"], 0.036, places=5)

    def test_carbon_audit_fail_closed_public_origin_no_store_nan_json_and_quota_reserve(self):
        # 1. 空库（0 用户）在设置 public_origin 公开部署时必须强制 fail-closed，绝不降级匿名管理员。
        with tempfile.TemporaryDirectory() as tmp:
            empty_db = Path(tmp) / "empty.sqlite3"
            app.initialize(empty_db)
            port, stop = _start_test_server(empty_db, public_origin="https://stock.example.com")
            try:
                st_sess, _, _, sess_data = _http(port, "GET", "/api/auth/session")
                self.assertEqual(st_sess, 200)
                self.assertTrue(sess_data["auth_required"])
                self.assertFalse(sess_data["authenticated"])

                st_llm, _, _, _ = _http(port, "GET", "/api/llm-config")
                self.assertEqual(st_llm, 401)

                st_root, hdrs_root, _, _ = _http(port, "GET", "/")
                self.assertEqual(st_root, 302)
                self.assertEqual(hdrs_root.get("location"), "/auth.html")

                st_auth, hdrs_auth, _, _ = _http(port, "GET", "/auth.html")
                self.assertEqual(st_auth, 200)
                self.assertEqual(hdrs_auth.get("cache-control"), "no-store")
            finally:
                stop()

        # 2. 登录页与主工作台 HTML 严格返回 Cache-Control: no-store，且 JSON 拒绝 NaN/Infinity。
        st_l, hdrs_l, c_l, d_l = _http(
            self.port, "POST", "/api/auth/login",
            body={"email": "admin@example.com", "password": "AdminPassword!123"},
        )
        self.assertEqual(st_l, 200)
        cookie = _cookie_pair(c_l)
        csrf = d_l["csrf_token"]

        st_html, hdrs_html, _, _ = _http(self.port, "GET", "/live.html", headers={"Cookie": cookie})
        self.assertEqual(st_html, 200)
        self.assertEqual(hdrs_html.get("cache-control"), "no-store")

        conn = _http_connection(self.port)
        try:
            conn.request(
                "POST",
                "/api/v2/quant/backtest",
                body=b'{"strategy_id":"etf_rotation","initial_cash":NaN}',
                headers={
                    "Host": f"127.0.0.1:{conn.port}",
                    "Origin": f"http://127.0.0.1:{conn.port}",
                    "Content-Type": "application/json",
                    "Cookie": cookie,
                    "X-CSRF-Token": csrf,
                },
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)
        finally:
            conn.close()

        # 3. 原子预扣额度：预算剩余 $0.20 时，第 1 个预留 $0.15 期间第 2 个请求不得透支，且异常回退全额退还预扣。
        with closing(app.connect(self.db_path)) as db:
            uid = d_l["user"]["id"]
            auth_service.admin_update_user_quota(db, user_id=uid, ai_quota_usd=0.20, reset_spent=True)
            try:
                with auth_service.ai_quota_guard(db, uid, reserve_usd=0.15):
                    # 预扣期间数据库中剩余额度应已降为 $0.05
                    mid_q = auth_service.get_user_ai_quota(db, uid)
                    self.assertAlmostEqual(mid_q["ai_remaining_usd"], 0.05, places=4)
                    raise RuntimeError("模拟模型调用失败")
            except RuntimeError:
                pass
            after_fail = auth_service.get_user_ai_quota(db, uid)
            self.assertAlmostEqual(after_fail["ai_spent_usd"], 0.0, places=5)
            self.assertAlmostEqual(after_fail["ai_remaining_usd"], 0.20, places=5)

            # 修改管理员密码必须吊销数据库中现有全部旧会话，且旧密码无法再登录。
            self.assertIsNotNone(auth_service.authenticate_cookie(db, cookie))
            auth_service.ensure_admin_user(
                db, email="admin@example.com", password="NewAdminPassword!456", update_password=True
            )
            self.assertIsNone(auth_service.authenticate_cookie(db, cookie))
        st_old_pw, _, _, _ = _http(
            self.port, "POST", "/api/auth/login",
            body={"email": "admin@example.com", "password": "AdminPassword!123"},
        )
        self.assertEqual(st_old_pw, 401)
        st_new_pw, _, _, _ = _http(
            self.port, "POST", "/api/auth/login",
            body={"email": "admin@example.com", "password": "NewAdminPassword!456"},
        )
        self.assertEqual(st_new_pw, 200)

    def test_fix5_integrity_error_sanitized_409_and_backfill_dates_cap(self):
        st, _, cookies, data = _http(
            self.port,
            "POST",
            "/api/auth/login",
            body={"email": "admin@example.com", "password": "AdminPassword!123"},
        )
        self.assertEqual(st, 200)
        cookie = _cookie_pair(cookies)
        csrf = data["csrf_token"]
        headers = {"Cookie": cookie, "X-CSRF-Token": csrf}

        # 1. IntegrityError 返回脱敏 409，绝不向客户端暴露表名/约束名/行详情，同时写入服务端日志。
        pg_leak = sqlite3.IntegrityError(
            'duplicate key value violates unique constraint "user_1_v2_orders_pkey" DETAIL: Key (id)=(99) already exists.'
        )
        with (
            patch.object(live_http, "dispatch", side_effect=pg_leak),
            self.assertLogs("guanshi.http", level="WARNING") as logs,
        ):
            st_409, _, _, body_409 = _http(
                self.port, "POST", "/api/v2/watchlist", body={"code": "sh.600519"}, headers=headers
            )
        self.assertEqual(st_409, 409)
        self.assertEqual(body_409, {"error": "数据状态冲突，请刷新后重试"})
        self.assertNotIn("user_1_v2_orders_pkey", json.dumps(body_409, ensure_ascii=False))
        self.assertTrue(any("user_1_v2_orders_pkey" in rec for rec in logs.output))

        # 2. backfill 与 freeze(provenance=backfill) 超过 30 个 snapshot_dates 必须返回 400。
        too_many_dates = [f"2026-10-{d:02d}" for d in range(1, 32)]
        with patch.object(workbench_v2, "backfill_closing_candidates", side_effect=AssertionError("超限不应调用回填")):
            st_bf, _, _, body_bf = _http(
                self.port,
                "POST",
                "/api/v2/candidates/backfill",
                body={"snapshot_dates": too_many_dates},
                headers=headers,
            )
            self.assertEqual(st_bf, 400)
            self.assertIn("30", body_bf["error"])

            st_fr, _, _, body_fr = _http(
                self.port,
                "POST",
                "/api/v2/candidates/freeze",
                body={"provenance": "backfill", "snapshot_dates": too_many_dates},
                headers=headers,
            )
            self.assertEqual(st_fr, 400)
            self.assertIn("30", body_fr["error"])



def _reset_pg_test_db(dsn: str) -> None:
    """清空测试 PostgreSQL 实例中的所有用户 Schema、research Schema 及 public 对象。"""
    with db_backend._connect_pg(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT nspname FROM pg_namespace
                WHERE nspname = 'research' OR nspname LIKE 'user_%'
                """
            )
            for (nsp,) in cur.fetchall():
                cur.execute(f"DROP SCHEMA IF EXISTS {nsp} CASCADE")
            cur.execute("DROP SCHEMA IF EXISTS public CASCADE")
            cur.execute("CREATE SCHEMA public")


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "未配置 TEST_DATABASE_URL，跳过 PostgreSQL 实库集成测试")
class TestPostgresMultiUserAndMigration(unittest.TestCase):
    def setUp(self):
        self.dsn = os.environ["TEST_DATABASE_URL"]
        _reset_pg_test_db(self.dsn)
        app.initialize(self.dsn)

    def test_tonight_uses_current_schema_for_each_user(self):
        import workbench_v2
        from test_workbench_v2 import FakeMarketFeed
        from test_workday_experiment import CODES, seed_signals
        feed = FakeMarketFeed(datetime.fromisoformat("2026-12-09T10:00:00+08:00"), "2026-12-09")
        with closing(app.connect(self.dsn)) as db:
            owner = auth_service.ensure_admin_user(
                db, email="owner@example.invalid", password="OwnerPassword!123", display_name="管理员")
            member = auth_service.register_user(
                db, email="member@example.invalid", password="MemberPass!123", display_name="成员",
                invite_code=auth_service.get_auth_settings(db)["invite_code"])
        for index, user in enumerate((owner, member)):
            with closing(app.connect(self.dsn, user_schema=user["schema_name"])) as db:
                workbench_v2.ensure_v2_schema(db, feed=feed)
                with db_backend.transaction(db):
                    seed_signals(db, "2026-12-08", {CODES[index]: 28})
        for index, user in enumerate((owner, member)):
            with closing(app.connect(self.dsn, user_schema=user["schema_name"])) as db:
                data = live_http.dispatch(db, "GET", "/api/v2/quant/tonight", {}, {}, user=user, feed=feed)
                self.assertEqual([row["code"] for row in data["sources"][0]["rows"]], [CODES[index]])

    def test_pg_immutability_triggers_and_multiuser_isolation(self):
        snap1 = make_snapshot("2026-12-03", previous="2026-12-02")
        snap2 = make_snapshot("2026-12-04", previous="2026-12-03")
        at1 = datetime.fromisoformat("2026-12-03T20:30:00+08:00")
        at2 = datetime.fromisoformat("2026-12-04T20:30:00+08:00")

        with closing(app.connect(self.dsn)) as db:
            app.save_calendar(
                db,
                {"2026-12-02": True, "2026-12-03": True, "2026-12-04": True, "2026-12-07": True},
                overwrite=True,
            )
            admin = auth_service.ensure_admin_user(
                db, email="owner@example.com", password="OwnerPassword!123", display_name="管理员"
            )
            invite = auth_service.get_auth_settings(db)["invite_code"]
            # 先归档 Day 1 前瞻日报，再注册第 2 位成员，验证新成员自动继承 ledger_days 连续性。
            app.persist(db, snap1, mode="forward", membership={"source": "test"}, at=at1)
            member = auth_service.register_user(
                db, email="friend@example.com", display_name="好友", password="FriendPassword!123", invite_code=invite
            )
            self.assertEqual(admin["schema_name"], "user_1")
            self.assertEqual(member["schema_name"], "user_2")

            # 校验不可变触发器在 PostgreSQL 下抛出 IntegrityError 与一致中文提示。
            with self.assertRaises(db_backend.IntegrityError) as ctx:
                db.execute("DELETE FROM public.archives WHERE day = ?", ("2026-12-03",))
            self.assertIn("日报已封存", str(ctx.exception))

            with self.assertRaises(db_backend.IntegrityError) as ctx:
                db.execute("DELETE FROM user_1.ledger_days WHERE day = ?", ("2026-12-03",))
            self.assertIn("不可删除", str(ctx.exception))

        # 通过真实 HTTP 服务验证两位用户的数据完全隔离，并在 Day 2 盘后同时原子撮合。
        port, stop = _start_test_server(self.dsn)
        try:
            st, _, c1, d1 = _http(
                port, "POST", "/api/auth/login",
                body={"email": "owner@example.com", "password": "OwnerPassword!123"},
            )
            self.assertEqual(st, 200)
            u1_cookie, u1_csrf = _cookie_pair(c1), d1["csrf_token"]

            st, _, c2, d2 = _http(
                port, "POST", "/api/auth/login",
                body={"email": "friend@example.com", "password": "FriendPassword!123"},
            )
            self.assertEqual(st, 200)
            u2_cookie, u2_csrf = _cookie_pair(c2), d2["csrf_token"]

            code_a = snap1["stocks"][0]["code"]
            code_b = snap1["stocks"][1]["code"]

            # 两位用户分别通过真实 HTTP 接口在各自 Schema 创建独立个人账户并验证互不可见。
            st, _, _, _ = _http(
                port, "POST", "/api/v2/personal/accounts",
                body={"alias": "管理员实盘"},
                headers={"Cookie": u1_cookie, "X-CSRF-Token": u1_csrf},
            )
            self.assertEqual(st, 200)
            st, _, _, _ = _http(
                port, "POST", "/api/v2/personal/accounts",
                body={"alias": "好友实盘"},
                headers={"Cookie": u2_cookie, "X-CSRF-Token": u2_csrf},
            )
            self.assertEqual(st, 200)

            _, _, _, pa1 = _http(port, "GET", "/api/v2/personal/accounts", headers={"Cookie": u1_cookie})
            _, _, _, pa2 = _http(port, "GET", "/api/v2/personal/accounts", headers={"Cookie": u2_cookie})
            self.assertEqual([i["alias"] for i in pa1["accounts"]], ["管理员实盘"])
            self.assertEqual([i["alias"] for i in pa2["accounts"]], ["好友实盘"])

            # 两位用户在各自空间下提交不同的手动买单（模拟 12-03 晚 21:00），Day 2 归档原子推进各自手动账本。
            import live_ledger
            sub_ts = "2026-12-03T21:00:00+08:00"
            with closing(app.connect(self.dsn, user_schema="user_1")) as u1_db, app.transaction(u1_db):
                live_ledger.place_order(u1_db, app.get_blob(u1_db, "2026-12-03", "snapshot"), code_a, "buy", 100, submitted_at=sub_ts)
            with closing(app.connect(self.dsn, user_schema="user_2")) as u2_db, app.transaction(u2_db):
                live_ledger.place_order(u2_db, app.get_blob(u2_db, "2026-12-03", "snapshot"), code_b, "buy", 200, submitted_at=sub_ts)

            # Day 2 归档：同一事务原子推进 public 自动账本 + user_1 / user_2 独立手动账本。
            with closing(app.connect(self.dsn)) as db:
                app.persist(db, snap2, mode="forward", membership={"source": "test"}, at=at2)

            with closing(app.connect(self.dsn, user_schema="user_1")) as u1_db:
                acc1 = live_ledger.account(u1_db, app.get_blob(u1_db, "2026-12-04", "snapshot"))
            with closing(app.connect(self.dsn, user_schema="user_2")) as u2_db:
                acc2 = live_ledger.account(u2_db, app.get_blob(u2_db, "2026-12-04", "snapshot"))
            self.assertEqual([(h["code"], h["quantity"]) for h in acc1["positions"]], [(code_a, 100)])
            self.assertEqual([(h["code"], h["quantity"]) for h in acc2["positions"]], [(code_b, 200)])
            self.assertLess(acc1["cash"], 100_000.0)
            self.assertLess(acc2["cash"], 100_000.0)

            # 管理员在 PostgreSQL public.llm_settings 保存模型配置并验证普通成员只读脱敏。
            st, _, _, saved_cfg = _http(
                port, "POST", "/api/llm-config/providers",
                body={
                    "id": "gemini-pg",
                    "label": "Gemini PG",
                    "type": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta",
                    "api_key": "AIzaSyPGSecretTestKey9999",
                    "activate": True,
                },
                headers={"Cookie": u1_cookie, "X-CSRF-Token": u1_csrf},
            )
            self.assertEqual(st, 200)
            self.assertEqual(saved_cfg["active_id"], "gemini-pg")
            self.assertEqual(saved_cfg["config_file"], "postgresql:public.llm_settings")
            self.assertNotIn("AIzaSyPGSecretTestKey9999", json.dumps(saved_cfg))

            st, _, _, member_cfg = _http(port, "GET", "/api/llm-config", headers={"Cookie": u2_cookie})
            self.assertEqual(st, 200)
            self.assertFalse(member_cfg["can_manage"])
            self.assertEqual(member_cfg["providers"], [])
            self.assertIn("Gemini PG", member_cfg["active_mode"])
        finally:
            stop()

    def test_workbench_order_lookup_is_limited_to_the_authenticated_schema(self):
        from test_workbench_v2 import FakeMarketFeed
        import workbench_v2

        with closing(app.connect(self.dsn)) as db:
            owner = auth_service.ensure_admin_user(
                db, email="owner@example.invalid", password="OwnerPassword!123", display_name="管理员",
            )
            member = auth_service.register_user(
                db, email="member@example.invalid", password="MemberPass!123", display_name="成员",
                invite_code=auth_service.get_auth_settings(db)["invite_code"],
            )
            owner_token, _ = auth_service.create_session(db, owner["id"])
            member_token, _ = auth_service.create_session(db, member["id"])

        feed = FakeMarketFeed(datetime.fromisoformat("2026-12-03T10:10:00+08:00"), "2026-12-03")
        with closing(app.connect(self.dsn, user_schema=owner["schema_name"])) as db:
            result = workbench_v2.submit_order(db, {
                "code": "sh.688256", "side": "buy", "order_type": "limit", "limit_price": 600.0, "quantity": 200,
            }, feed=feed)
        order = result["order"]
        self.assertEqual(order["status"], "filled")
        port, stop = _start_test_server(self.dsn)
        try:
            path = f"/api/v2/orders?order_id={order['id']}"
            status, _, _, payload = _http(port, "GET", path, headers={"Cookie": f"guanshi_session={owner_token}"})
            self.assertEqual(status, 200)
            self.assertEqual(payload["order"], order)
            status, _, _, payload = _http(port, "GET", path, headers={"Cookie": f"guanshi_session={member_token}"})
            self.assertEqual(status, 404)
            self.assertNotIn("order", payload)
            status, _, _, _ = _http(port, "GET", path)
            self.assertEqual(status, 401)
        finally:
            stop()

    def test_waveh_target_preserved_remaps_bot_actions_pg(self):
        """G3 #3.1：管理员已有手动账本时，重复迁移只给源舱重映射权益。"""
        email, password = "preserved@example.invalid", "MigratePassword!123"
        with closing(app.connect(self.dsn)) as db:
            owner = auth_service.ensure_admin_user(db, email=email, password=password)

        def migrate(path):
            return migrate_sqlite_to_pg.migrate(
                self.dsn, personal_db=path, admin_email=email, admin_password=password,
            )

        with closing(app.connect(self.dsn, user_schema=owner["schema_name"])) as dst:
            _check_preserved_migration(self, dst, owner["schema_name"], migrate)

    def test_migrate_sqlite_to_pg_preserves_bonus_fields(self):
        """P1-R3-03 / R3-P1-14：迁入个人空间后仍能恢复待上市送股的成本与风控信息。"""
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "personal.sqlite3"
        app.initialize(path)
        bonus = (205.25, 12.75, 9.5, "2026-11-16")
        with closing(app.connect(path)) as src:
            workbench_v2.ensure_v2_schema(src)
            src.execute(
                """INSERT INTO v2_corp_actions_applied(
                       scope_key, code, name, ex_date, bonus_per_10, pre_qty, post_qty, applied_at,
                       share_listing_date, bonus_entitled_qty, bonus_status,
                       bonus_cost_basis, bonus_highest_price, bonus_stop_price, bonus_opened_date)
                   VALUES('bot:1', 'sh.600000', '浦发银行', '2026-12-03', 2, 100, 100, '2026-12-03T10:00:00+08:00',
                          '2026-12-04', 20, 'scheduled', ?, ?, ?, ?)""",
                bonus,
            )
        result = migrate_sqlite_to_pg.migrate(
            self.dsn, personal_db=path, admin_email="bonus@example.invalid", admin_password="MigratePassword!123",
        )
        self.assertEqual(result["personal"]["v2_corp_actions_applied"], 1)
        with closing(app.connect(self.dsn, user_schema=result["user_schema"])) as dst:
            row = dst.execute(
                """SELECT bonus_cost_basis, bonus_highest_price, bonus_stop_price, bonus_opened_date
                   FROM v2_corp_actions_applied
                   WHERE scope_key='bot:1' AND code='sh.600000' AND ex_date='2026-12-03'"""
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(tuple(row), bonus)

    def test_migrate_sqlite_to_pg_roundtrip_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            p_db = tdir / "personal.sqlite3"
            r_db = tdir / "research.sqlite3"
            llm_path = tdir / "llm_providers.json"

            app.initialize(p_db)
            snap1 = make_snapshot("2026-12-03", previous="2026-12-02")
            with closing(app.connect(p_db)) as db:
                app.persist(db, snap1, mode="backfill", membership=None, at=datetime.fromisoformat("2026-12-03T20:30:00+08:00"))
                code0 = snap1["stocks"][0]["code"]
                db.execute(
                    "INSERT INTO watchlist(code, name, added_date, horizon, reason) VALUES(?,?,?,?,?)",
                    (code0, snap1["stocks"][0]["name"], "2026-12-03", 20, "迁移回归"),
                )

            # 构造最小完整 research.sqlite3（含 span/calendar/weeks/members/symbols/bars/build_state/quality）。
            with closing(sqlite3.connect(r_db)) as rconn:
                research_history._setup(rconn)
                with rconn:
                    rconn.execute("INSERT INTO span VALUES('2026-12-02','2026-12-03','2026-12-02')")
                    rconn.execute("INSERT INTO calendar VALUES('2026-12-02','2026-12-01','2026-11-30')")
                    rconn.execute("INSERT INTO calendar VALUES('2026-12-03','2026-12-02','2026-11-30')")
                    rconn.execute("INSERT INTO weeks VALUES('2026-11-30','2026-12-02','2026-11-30')")
                    rconn.execute("INSERT INTO members VALUES('2026-11-30','sh.600000','浦发银行')")
                    rconn.execute("INSERT INTO symbols VALUES('sh.510300',1)")
                    rconn.execute("INSERT INTO symbols VALUES('sh.600000',1)")
                    rconn.execute("INSERT INTO securities VALUES('sh.600000','浦发银行','1999-11-10','','1','1')")
                    for day in ("2026-12-02", "2026-12-03"):
                        for code in ("sh.510300", "sh.600000"):
                            rconn.execute(
                                research_history.INSERT_BAR,
                                (day, code, 10.0, 10.5, 9.8, 10.2, 10.0, 10.2, 1.0, 1e8, 1e7, 1.2, 12.0, 1.1, 1, 0),
                            )
                    research_history._publish(rconn)

            llm_provider.upsert_provider(
                llm_path,
                {
                    "id": "gemini-ultra",
                    "label": "Google Gemini",
                    "type": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta",
                    "api_key": "AIzaSyMigrateKeyTest1234",
                    "activate": True,
                },
            )

            res1 = migrate_sqlite_to_pg.migrate(
                self.dsn,
                personal_db=p_db,
                research_db=r_db,
                llm_config=llm_path,
                admin_email="migrate@example.com",
                admin_password="MigratePassword!123",
                admin_name="迁移主理人",
            )
            self.assertEqual(res1["public"]["archives"], 1)
            self.assertEqual(res1["personal"]["watchlist"], 1)
            self.assertEqual(res1["research"]["bars"], 4)
            self.assertEqual(res1["research_coverage"]["status"], "ready")
            self.assertTrue(res1["llm_migrated"])

            # 二次执行必须幂等成功。
            res2 = migrate_sqlite_to_pg.migrate(
                self.dsn,
                personal_db=p_db,
                research_db=r_db,
                llm_config=llm_path,
                admin_email="migrate@example.com",
                admin_password="MigratePassword!123",
                admin_name="迁移主理人",
            )
            self.assertEqual(res2["public"]["archives"], 1)
            self.assertEqual(res2["research"]["bars"], 4)

            # 验证通过 user_1 Schema 可读到迁移后的自选股与研究库就绪状态。
            with closing(app.connect(self.dsn, user_schema="user_1")) as u1:
                items = u1.execute("SELECT code FROM watchlist").fetchall()
                self.assertEqual([r["code"] for r in items], [snap1["stocks"][0]["code"]])
                rstatus = live_research.status(live_research.research_path(u1))
                self.assertEqual(rstatus["status"], "ready")
                self.assertEqual(rstatus["rows"], 4)
                from test_workbench_v2 import FakeMarketFeed
                import workbench_v2
                from zoneinfo import ZoneInfo
                feed = FakeMarketFeed(datetime(2026, 12, 4, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai")), "2026-12-04")
                plan_res = workbench_v2.save_trade_plan(
                    u1,
                    {"code": "sh.688256", "direction": "buy_dip", "target_date": "2026-12-07", "trigger_price": 590.0, "quantity": 200},
                    feed=feed,
                )
                ord_res = workbench_v2.convert_plan_to_order(u1, plan_res["plan_id"], {}, feed=feed)
                self.assertEqual(ord_res["order"]["status"], "pending")
                self.assertEqual(ord_res["account"]["summary"]["pending_count"], 1)

                # 验证 PostgreSQL 下批量单次邀请码、20 美元默认配额及跨 Schema 扣费落账正常。
                codes, _ = auth_service.create_invite_codes(u1, count=2, max_uses=1, quota_usd=20.0, label="PG同事试用")
                self.assertEqual(len(codes), 2)
                pg_member = auth_service.register_user(
                    u1,
                    email="pg_colleague@example.com",
                    display_name="PG同事",
                    password="PgColleague!123",
                    invite_code=codes[0]["code"],
                )
                with self.assertRaises(PermissionError):
                    auth_service.register_user(
                        u1,
                        email="pg_colleague2@example.com",
                        display_name="PG同事2",
                        password="PgColleague!456",
                        invite_code=codes[0]["code"],
                    )
                with closing(app.connect(self.dsn, user_schema=pg_member["schema_name"])) as um:
                    q0 = auth_service.get_user_ai_quota(um, pg_member["id"])
                    self.assertEqual(q0["ai_quota_usd"], 20.0)
                    with auth_service.ai_quota_guard(um, pg_member["id"]):
                        q1 = auth_service.record_user_ai_usage(
                            um,
                            pg_member["id"],
                            provider_type="gemini",
                            model="gemini-4-neon",
                            endpoint="chat",
                            prompt_tokens=1000,
                            output_tokens=1000,
                            thought_tokens=0,
                            cached_tokens=0,
                            cost_usd=20.0,
                        )
                    self.assertAlmostEqual(q1["ai_spent_usd"], 20.0, places=4)
                    with self.assertRaises(auth_service.QuotaExceededError):
                        with auth_service.ai_quota_guard(um, pg_member["id"]):
                            pass

                    # 验证 PostgreSQL 多用户 Schema 下自动量化策略舱严格隔离。
                    import quant_auto
                    from test_quant_auto import QuantFakeFeed

                    qfeed = QuantFakeFeed()
                    quant_auto.invalidate_quant_caches()
                    u1_bot = quant_auto.create_bot(u1, {"strategy_id": "etf_rotation", "initial_cash": 1_000_000.0}, feed=qfeed)
                    self.assertEqual(u1_bot["position_count"], 0)
                    self.assertTrue(u1_bot['pending_signals'])
                    u1_bot = quant_auto.sync_bot(u1, u1_bot['id'], feed=QuantFakeFeed(extra_day=True))
                    self.assertGreater(u1_bot["position_count"], 0)
                    u1_bots = u1.execute("SELECT COUNT(*) FROM v2_quant_bots").fetchone()[0]
                    um_bots = um.execute("SELECT COUNT(*) FROM v2_quant_bots").fetchone()[0]
                    self.assertEqual(int(u1_bots), 1)
                    self.assertEqual(int(um_bots), 0)
            with closing(research_history.open_research(self.dsn)) as pg_res:
                sessions = list(research_history.iter_sessions(pg_res))
                self.assertEqual(len(sessions), 2)
                # 回归验证：_price_tuple 产出的 tradable/is_st 必须为 int(0/1)，可直接写入 PG research.bars。
                raw_bar = {
                    "date": "2026-12-04",
                    "code": "sh.600000",
                    "open": "10.2",
                    "high": "10.6",
                    "low": "10.1",
                    "close": "10.4",
                    "preclose": "10.2",
                    "volume": "1000000",
                    "adjustflag": "3",
                    "tradestatus": "1",
                    "isST": "0",
                    "amount": "10400000",
                    "turn": "1.1",
                    "peTTM": "12.2",
                    "pbMRQ": "1.12",
                }
                with pg_res:
                    pg_res.execute(research_history.INSERT_BAR, research_history._price_tuple(raw_bar, 1.0))
                chk = pg_res.execute(
                    "SELECT tradable, is_st FROM bars WHERE date = '2026-12-04' AND code = 'sh.600000'"
                ).fetchone()
                self.assertEqual((int(chk[0]), int(chk[1])), (1, 0))

    def test_sync_sqlite_research_to_pg_rolls_back_tampered_data(self):
        """R3-P1-15：目标行数和版本元数据未变，内容被篡改时仍须回滚到上一版。"""
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "research.sqlite3"
        original = _seed_sync_source(path)
        research_history.sync_sqlite_research_to_pg(path, self.dsn)
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("UPDATE bars SET close=10.4 WHERE code='sh.600000'")
            research_history._publish(writer)
            updated = research_history.coverage(writer)
        self.assertNotEqual(updated["revision"], original["revision"])
        copy_table = research_history._copy_sqlite_research_table

        def tamper_after_copy(src, dst, table, columns):
            self.assertTrue(src.in_transaction)
            count = copy_table(src, dst, table, columns)
            if table == "members":
                dst.execute("UPDATE research.members SET name='篡改' WHERE code='sh.600000'")
            return count

        with (
            patch.object(research_history, "_copy_sqlite_research_table", side_effect=tamper_after_copy),
            self.assertRaisesRegex(RuntimeError, "recomputed=") as error,
        ):
            research_history.sync_sqlite_research_to_pg(path, self.dsn)
        self.assertIn(updated["revision"], str(error.exception))
        with closing(research_history.open_research(self.dsn)) as target:
            self.assertEqual(research_history.coverage(target)["revision"], original["revision"])
            self.assertEqual(research_history._revision(target), original["revision"])
            self.assertEqual(target.execute("SELECT name FROM members").fetchone()[0], "浦发银行")
            self.assertEqual(target.execute("SELECT close FROM bars WHERE code='sh.600000'").fetchone()[0], 10.2)

    def test_sync_sqlite_research_to_pg_with_enrichment_and_etf_backtest(self) -> None:
        """验证 SQLite 研究库（含 6 核心 ETF + PIT 行业 + PIT 季报）原子替换同步至 PG 且驱动 ETF/行业上限回测。"""
        from datetime import date, timedelta
        import quant_auto

        with tempfile.TemporaryDirectory() as tmp:
            sq_path = Path(tmp) / "research.sqlite3"
            days: list[str] = []
            d = date(2024, 1, 2)
            while len(days) < 100:
                if d.weekday() < 5:
                    days.append(d.isoformat())
                d += timedelta(days=1)

            with closing(sqlite3.connect(sq_path)) as sdb:
                research_history._setup(sdb)
                start_d, end_d = days[30], days[-1]
                sdb.execute("INSERT INTO span VALUES(?,?,?)", (start_d, end_d, days[0]))
                for idx, day in enumerate(days):
                    dt = date.fromisoformat(day)
                    wk = (dt - timedelta(days=dt.weekday())).isoformat()
                    prev_d = days[idx - 1] if idx > 0 else None
                    sdb.execute("INSERT INTO calendar VALUES(?,?,?)", (day, prev_d, wk))
                    if day >= start_d:
                        sdb.execute("INSERT INTO weeks(week,anchor,stamp) VALUES(?,?,?) ON CONFLICT(week) DO NOTHING", (wk, day, day))
                        sdb.execute("INSERT INTO zz500_weeks(week,anchor,stamp) VALUES(?,?,?) ON CONFLICT(week) DO NOTHING", (wk, day, day))
                for wk, stamp in sdb.execute("SELECT week, stamp FROM weeks").fetchall():
                    for c, nm in (("sh.600036", "招商银行"), ("sh.600519", "贵州茅台")):
                        sdb.execute("INSERT INTO members VALUES(?,?,?)", (stamp, c, nm))
                    sdb.execute("INSERT INTO zz500_members VALUES(?,?,?)", (stamp, "sz.002001", "新和成"))
                all_codes = [*research_history.CORE_ETF_CODES, "sh.600036", "sh.600519", "sz.002001"]
                sdb.executemany("INSERT INTO symbols VALUES(?, 1)", [(c,) for c in all_codes])
                bar_rows = []
                for idx, day in enumerate(days):
                    for c_idx, c in enumerate(all_codes):
                        px = round(10.0 + c_idx * 2.0 + idx * (0.04 + c_idx * 0.01), 3)
                        bar_rows.append((day, c, px, px + 0.1, px - 0.1, px, px, px, 1.0, 1e7, 1e5, 1.5, 12.0, 1.5, 1, 0))
                sdb.executemany(research_history.INSERT_BAR, bar_rows)
                sdb.executemany(
                    "INSERT INTO industries VALUES(?,?,?,?,?)",
                    [
                        ("sh.600036", days[0], "J66货币金融服务", "证监会行业分类", "test"),
                        ("sh.600519", days[0], "J66货币金融服务", "证监会行业分类", "test"),
                    ],
                )
                sdb.executemany(
                    f"INSERT INTO financials({','.join(research_history.FINANCIAL_COLUMNS)}) "
                    f"VALUES({','.join('?' for _ in research_history.FINANCIAL_COLUMNS)})",
                    [
                        ("sh.600036", "2023-12-31", days[5], 12.0, 50.0, 30.0, 1e9, 3e9, 10.0, 12.0, 12.5, 12.0, 8.0, 2.1, 28.0, 88.5),
                        ("sh.600519", "2023-12-31", days[5], 24.0, 90.0, 50.0, 2e9, 4e9, 15.0, 18.0, 18.5, 18.0, 12.0, 35.3, 62.0, 19.0),
                    ],
                )
                research_history._publish(sdb)
                sdb.commit()
                sdb.row_factory = sqlite3.Row
                src_cov = research_history.coverage(sdb)

            # 首次同步与二次幂等原子替换
            res1 = research_history.sync_sqlite_research_to_pg(sq_path, self.dsn)
            res2 = research_history.sync_sqlite_research_to_pg(sq_path, self.dsn)
            self.assertEqual(res1["revision"], src_cov["revision"])
            self.assertEqual(res2["revision"], src_cov["revision"])
            self.assertEqual(res2["core_etfs_ready"], 6)
            self.assertEqual(res2["industry_symbols"], 2)
            self.assertEqual(res2["financial_symbols"], 2)
            self.assertTrue(res2["has_zz500"])
            self.assertEqual(res2["zz500_weeks_done"], src_cov["zz500_weeks_done"])
            with closing(research_history.open_research(self.dsn)) as pg_res:
                zz_cnt = pg_res.execute("SELECT COUNT(*) FROM zz500_members").fetchone()[0]
                self.assertEqual(int(zz_cnt), src_cov["zz500_weeks_done"])
                fin_new = pg_res.execute(
                    "SELECT ocf_per_share, cfo_to_or_pct, debt_ratio_pct FROM financials WHERE code='sh.600519'"
                ).fetchone()
                self.assertEqual((float(fin_new[0]), float(fin_new[1]), float(fin_new[2])), (35.3, 62.0, 19.0))

            quant_auto.invalidate_quant_caches()
            with closing(db_backend.connect(self.dsn)) as pg_db:
                etf_bt = quant_auto.run_portfolio_backtest(
                    pg_db, "etf_rotation", initial_cash=500_000.0
                )
                self.assertEqual(etf_bt["data_source"], "research_pg")
                self.assertEqual(etf_bt["universe_mode"], "etf_fixed")
                self.assertFalse(etf_bt["has_survivorship_bias"])
                self.assertEqual(etf_bt["covered_symbol_count"], 6)
                # ETF 按 6 只核心基金共同日历 + 预热期独立起算，不受沪深 300 成分启用日 start_d 拖延。
                self.assertEqual(etf_bt["period_start"], days[len(days) // 4])

                aa_bt = quant_auto.run_portfolio_backtest(
                    pg_db, "adaptive_alpha", pool="hs300", params={"industry_cap_pct": 45.0}, initial_cash=500_000.0
                )
                self.assertEqual(aa_bt["data_source"], "research_pg")
                self.assertTrue(aa_bt["industry_cap_historical_covered"])
                self.assertGreater(aa_bt["industry_cap_applied_count"], 0)

    def test_fix5_pg15_inerror_search_path_sync_and_no_nested_connect(self) -> None:
        """实库验证 PG15 INERROR 自动回滚恢复 search_path、BEGIN; 分号识别及 llm_provider 复用主连接。"""
        import psycopg

        with closing(app.connect(self.dsn)) as db:
            owner = auth_service.ensure_admin_user(
                db, email="fix5@example.invalid", password="Fix5Password!123", display_name="Fix5管理员"
            )
        with closing(app.connect(self.dsn)) as conn:
            # 1. BEGIN; / ROLLBACK; 正确识别并恢复 search_path。
            conn.execute("BEGIN;")
            self.assertTrue(conn.in_transaction)
            conn.set_search_path(owner["schema_name"], "public")
            conn.execute("ROLLBACK;")
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.search_path, ("public",))

            # 2. with conn 内部触发 SQL 报错进入 INERROR 后被捕获，退出时显式 ROLLBACK 并恢复 search_path。
            with conn:
                conn.set_search_path(owner["schema_name"], "public")
                try:
                    conn.execute("SELECT * FROM nonexistent_table_fix5_check")
                except psycopg.Error:
                    pass
            self.assertEqual(conn.search_path, ("public",))
            actual = conn.execute("SELECT current_schema()").fetchone()[0]
            self.assertEqual(actual, "public")

        # 3. 持有租户连接时读写 llm_provider 配置不触发嵌套 db_backend.connect()。
        with closing(app.connect(self.dsn, user_schema=owner["schema_name"])) as udb:
            with patch.object(db_backend, "connect", side_effect=AssertionError("禁止嵌套借用 PG 连接")):
                cfg_target = llm_provider.db_config_path(udb)
                saved = llm_provider.upsert_provider(
                    cfg_target,
                    {
                        "id": "pg15-reuse",
                        "label": "PG15 Reuse",
                        "type": "openai_compat",
                        "model": "deepseek-chat",
                        "base_url": "https://api.deepseek.com/v1",
                        "api_key": "sk-pg15-reuse-12345678",
                        "activate": True,
                    },
                    db=udb,
                )
                self.assertEqual(saved["active_id"], "pg15-reuse")
                self.assertEqual(
                    llm_provider.public_config(cfg_target, db=udb)["active_id"], "pg15-reuse"
                )

    def test_step_auto_backfill_publishes_to_postgres_research_atomically(self) -> None:
        """实库验证 step_auto_backfill 将影子 SQLite csi800 研究库原子同步至 PostgreSQL research.* 并清理暂存文件。"""
        from contextlib import nullcontext
        from datetime import date, timedelta
        import provider_baostock as source
        from test_provider_baostock import Result
        from test_research_history import A, B, FRI, THU, Vendor, quote, trading

        zz_code = "sz.002001"

        class PgBackfillVendor(Vendor):
            def query_stock_basic(self, code):
                return Result([dict(code=code, code_name=code, ipoDate="2010-01-01", outDate="", type="1", status="1")])

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                return Result([quote(code, day) for day in trading(start_date, end_date)])

            def query_adjust_factor(self, code, start_date, end_date):
                return Result([])

            def query_stock_industry(self, code=None, date=""):
                codes = [A, zz_code] if code is None else [code]
                return Result([
                    dict(updateDate="2020-01-02", code=c, code_name=c, industry="C39计算机通信", industryClassification="证监会行业分类")
                    for c in codes
                ])

            def query_profit_data(self, code, year, quarter):
                stat_d = research_history._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=20)).isoformat()
                return Result([
                    dict(code=code, statDate=stat_d, pubDate=pub_d, roeAvg="0.15", gpMargin="0.40", npMargin="0.20", netProfit="2000000", MBRevenue="8000000")
                ])

            def query_growth_data(self, code, year, quarter):
                stat_d = research_history._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=20)).isoformat()
                return Result([
                    dict(code=code, statDate=stat_d, pubDate=pub_d, YOYNI="0.12", YOYPNI="0.12", YOYEPSBasic="0.11", YOYEquity="0.09")
                ])

            def query_cash_flow_data(self, code, year, quarter):
                stat_d = research_history._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=20)).isoformat()
                return Result([dict(code=code, statDate=stat_d, pubDate=pub_d, CFOToOR="0.25")])

            def query_balance_data(self, code, year, quarter):
                stat_d = research_history._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=20)).isoformat()
                return Result([dict(code=code, statDate=stat_d, pubDate=pub_d, liabilityToAsset="0.35")])

        v = PgBackfillVendor()
        with (
            tempfile.TemporaryDirectory() as tmp_sdir,
            patch.object(source, "_session", side_effect=lambda **kw: nullcontext(v)),
            patch.object(source, "_members", return_value=({A: "浦发银行"}, "2024-12-09")),
            patch.object(source, "_zz500_members", return_value=({zz_code: "新和成"}, "2024-12-09")),
            patch.object(research_history, "AUTO_BACKFILL_STAGE1_START", THU),
            patch.object(research_history, "_AUTO_BACKFILL_STAGE2_DONE_FLOOR", THU),
        ):
            sdir = Path(tmp_sdir)
            last = {}
            for _ in range(20):
                last = research_history.step_auto_backfill(
                    self.dsn,
                    anchor_day=FRI,
                    state_dir=sdir,
                    build_batch_size=5,
                    industry_batch_size=5,
                    financial_baostock_batch_size=5,
                )
                if last["action"] == "published":
                    break
            self.assertEqual(last.get("action"), "published")
            self.assertFalse((sdir / "staging_csi800_3y.sqlite3").exists())
            with closing(research_history.open_research(self.dsn)) as pg_res:
                pg_cov = research_history.coverage(pg_res)
                self.assertEqual((pg_cov["status"], pg_cov["start"], pg_cov["end"]), ("ready", THU, FRI))
                self.assertTrue(pg_cov["has_zz500"])
                self.assertEqual(pg_cov["core_etfs_ready"], 6)
                self.assertEqual(pg_cov["industry_symbols"], 2)
                self.assertEqual(pg_cov["financial_symbols"], 2)
            done = research_history.step_auto_backfill(self.dsn, anchor_day=FRI, state_dir=sdir)
            self.assertEqual((done["stage"], done["action"]), ("completed", "noop_completed"))


if __name__ == "__main__":
    unittest.main()
