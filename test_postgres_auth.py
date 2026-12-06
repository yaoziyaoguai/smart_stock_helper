"""认证会话、受控邀请码注册、权限隔离与 PostgreSQL 双后端/迁移回归测试。"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from urllib.parse import quote

import auth_service
import db_backend
import guanshi as app
import live_http
import live_ledger
import live_research
import llm_provider
import research_history
from scripts import migrate_sqlite_to_pg
from test_guanshi import snapshot as make_snapshot


def _start_test_server(db_target, *, public_origin=None):
    """在临时随机本机端口启动 live_http.serve 后台线程并返回 (port, base_stop_fn)。"""
    from http.server import ThreadingHTTPServer

    holder = {}
    ready = threading.Event()
    orig_init = ThreadingHTTPServer.__init__

    def spy_init(self, server_address, RequestHandlerClass, bind_and_activate=True):
        orig_init(self, server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)
        holder["server"] = self
        ready.set()

    def run():
        ThreadingHTTPServer.__init__ = spy_init
        try:
            live_http.serve(db_target, 0, host="127.0.0.1", public_origin=public_origin)
        finally:
            ThreadingHTTPServer.__init__ = orig_init

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert ready.wait(timeout=5), "测试 HTTP 服务启动超时"
    server = holder["server"]
    # 等待 serve_forever 就绪。
    time.sleep(0.05)

    def stop():
        server.shutdown()
        t.join(timeout=3)

    return server.server_port, stop


def _http(port, method, path, *, body=None, headers=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    req_headers = {"Host": f"127.0.0.1:{port}"}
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


class TestDbBackendHelpers(unittest.TestCase):
    def test_translate_sql_handles_literals_and_percent(self):
        sql = "SELECT * FROM t WHERE a = ? AND b LIKE '%?%' AND c = 'it''s ? %' AND d = ?"
        translated = db_backend._translate_sql(sql)
        self.assertEqual(
            translated,
            "SELECT * FROM t WHERE a = %s AND b LIKE '%%?%%' AND c = 'it''s ? %%' AND d = %s",
        )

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

            # 两位用户分别加入不同的自选股。
            st, _, _, _ = _http(
                port, "POST", "/api/watchlist",
                body={"code": code_a, "date": "2026-12-03", "horizon": 20},
                headers={"Cookie": u1_cookie, "X-CSRF-Token": u1_csrf},
            )
            self.assertEqual(st, 200)
            st, _, _, _ = _http(
                port, "POST", "/api/watchlist",
                body={"code": code_b, "date": "2026-12-03", "horizon": 20},
                headers={"Cookie": u2_cookie, "X-CSRF-Token": u2_csrf},
            )
            self.assertEqual(st, 200)

            _, _, _, w1 = _http(port, "GET", "/api/watchlist", headers={"Cookie": u1_cookie})
            _, _, _, w2 = _http(port, "GET", "/api/watchlist", headers={"Cookie": u2_cookie})
            self.assertEqual([i["code"] for i in w1["items"]], [code_a])
            self.assertEqual([i["code"] for i in w2["items"]], [code_b])

            # 两位用户在各自空间下不同的手动买单（模拟 12-03 晚 21:00）。
            orig_now = app.now
            app.now = lambda: datetime.fromisoformat("2026-12-03T21:00:00+08:00")
            try:
                st, _, _, _ = _http(
                    port, "POST", "/api/orders",
                    body={"code": code_a, "side": "buy", "quantity": 100, "report_date": "2026-12-03"},
                    headers={"Cookie": u1_cookie, "X-CSRF-Token": u1_csrf},
                )
                self.assertEqual(st, 200)
                st, _, _, _ = _http(
                    port, "POST", "/api/orders",
                    body={"code": code_b, "side": "buy", "quantity": 200, "report_date": "2026-12-03"},
                    headers={"Cookie": u2_cookie, "X-CSRF-Token": u2_csrf},
                )
                self.assertEqual(st, 200)
            finally:
                app.now = orig_now

            # Day 2 归档：同一事务原子推进 public 自动账本 + user_1 / user_2 独立手动账本。
            with closing(app.connect(self.dsn)) as db:
                app.persist(db, snap2, mode="forward", membership={"source": "test"}, at=at2)

            _, _, _, acc1 = _http(port, "GET", "/api/account", headers={"Cookie": u1_cookie})
            _, _, _, acc2 = _http(port, "GET", "/api/account", headers={"Cookie": u2_cookie})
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
            with closing(research_history.open_research(self.dsn)) as pg_res:
                sessions = list(research_history.iter_sessions(pg_res))
                self.assertEqual(len(sessions), 2)


if __name__ == "__main__":
    unittest.main()
