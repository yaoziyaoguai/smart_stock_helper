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
from scripts import migrate_sqlite_to_pg
from test_guanshi import snapshot as make_snapshot


def _start_test_server(db_target, *, public_origin=None, hithink=None):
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
            live_http.serve(db_target, 0, host="127.0.0.1", public_origin=public_origin, hithink=hithink)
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

        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "POST",
                "/api/v2/quant/backtest",
                body=b'{"strategy_id":"etf_rotation","initial_cash":NaN}',
                headers={
                    "Host": f"127.0.0.1:{self.port}",
                    "Origin": f"http://127.0.0.1:{self.port}",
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
                self.assertEqual(etf_bt["period_start"], start_d)

                aa_bt = quant_auto.run_portfolio_backtest(
                    pg_db, "adaptive_alpha", pool="hs300", params={"industry_cap_pct": 45.0}, initial_cash=500_000.0
                )
                self.assertEqual(aa_bt["data_source"], "research_pg")
                self.assertTrue(aa_bt["industry_cap_historical_covered"])
                self.assertGreater(aa_bt["industry_cap_applied_count"], 0)


if __name__ == "__main__":
    unittest.main()
