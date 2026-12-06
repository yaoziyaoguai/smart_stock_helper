"""仅从个人数据库提供页面和 JSON 数据。"""
import hmac
import json
import re
import signal
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import auth_service
import db_backend
import guanshi as app
import live_ledger
import live_model
import live_pools
import live_research
import llm_provider
import local_planner
import market_feed
import workbench_v2

SYMBOL = re.compile(r"(?:sh|sz)\.[0-9]{6}")
ASSETS = frozenset("""index.html app.css app.js challenger.js data.css data.js discover-chart.js lab.css lab.js paper.css paper.js quant.js research.css research.js watch.css watch.js live.html live.css live.js auth.html auth.css auth.js""".split())
MIME = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8"}


def horizon_value(value):
    if str(value) not in {"5", "20", "120"}:
        raise ValueError("观察期应为 5、20 或 120 个交易日")
    return int(value)


def string_field(body, key):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"请提供有效的 {key}")
    return value.strip()


def find_stock(snapshot, code):
    result = next((s for s in snapshot["stocks"] if s["code"] == code), None)
    if result is None:
        raise app.NotFound("该股票不在这一天的名单内")
    return result


def _require_admin(user):
    if user is not None and user["role"] != "admin":
        raise PermissionError("仅管理员可执行此全局配置操作")


def _dispatch_v2(db, method, path, query, body, *, model=None, user=None, feed=None):
    feed = feed or market_feed.default_feed()
    if path == "/api/v2/bootstrap" and method == "GET":
        mode = query.get("mode", "swing")
        cfg_info = llm_provider.public_config(llm_provider.db_config_path(db), cli_model=model)
        overview = feed.market_overview()
        watch = workbench_v2.get_watchlist(db, mode=mode, feed=feed)
        acc = workbench_v2.get_account_overview(db, feed=feed)
        return {
            "overview": overview,
            "watchlist": watch,
            "account": acc,
            "llm": {
                "active_mode": cfg_info["active_mode"],
                "active_id": cfg_info["active_id"],
                "can_manage": user is None or user["role"] == "admin",
            },
        }
    if path == "/api/v2/overview" and method == "GET":
        return feed.market_overview()
    if path == "/api/v2/search" and method == "GET":
        q = query.get("q", "").strip()
        return {"items": feed.search_stocks(q, limit=12) if q else []}
    if path == "/api/v2/stock" and method == "GET":
        code = string_field(query, "code")
        period = query.get("period", "day")
        mode = query.get("mode", "swing")
        inc_bt = query.get("backtest") == "1"
        return workbench_v2.inspect_stock_workspace(
            db, code, period=period, mode=mode, include_backtest=inc_bt, feed=feed
        )
    if path == "/api/v2/watchlist" and method == "GET":
        return {"items": workbench_v2.get_watchlist(db, mode=query.get("mode", "swing"), feed=feed)}
    if path == "/api/v2/watchlist" and method == "POST":
        return workbench_v2.add_watchlist(
            db, string_field(body, "code"), note=str(body.get("note") or ""), feed=feed
        )
    if path == "/api/v2/watchlist" and method == "DELETE":
        return workbench_v2.remove_watchlist(db, string_field(query, "code"), feed=feed)
    if path == "/api/v2/screener" and method == "GET":
        return workbench_v2.screen_pool(
            db,
            pool=query.get("pool", "hs300"),
            mode=query.get("mode", "swing"),
            rating_filter=query.get("rating", "all"),
            feed=feed,
        )
    if path == "/api/v2/account" and method == "GET":
        return workbench_v2.get_account_overview(db, feed=feed)
    if path == "/api/v2/orders" and method == "POST":
        return workbench_v2.submit_order(db, body, feed=feed)
    if path == "/api/v2/orders/cancel" and method == "POST":
        raw_id = body.get("order_id")
        if type(raw_id) is not int or raw_id <= 0:
            raise ValueError("请提供有效的委托编号")
        try:
            return workbench_v2.cancel_order(db, raw_id, feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/account/reset" and method == "POST":
        return workbench_v2.reset_account(
            db, initial_cash=body.get("initial_cash", workbench_v2.DEFAULT_INITIAL_CASH), feed=feed
        )
    if path == "/api/v2/review" and method == "GET":
        return workbench_v2.get_daily_review(db, mode=query.get("mode", "swing"), feed=feed)
    if path == "/api/v2/plans" and method == "POST":
        return workbench_v2.save_trade_plan(db, body, feed=feed)
    if path == "/api/v2/plans" and method == "DELETE":
        raw_id = query.get("id", "")
        if not raw_id.isdigit():
            raise ValueError("请提供有效的计划编号")
        return workbench_v2.delete_trade_plan(db, int(raw_id), feed=feed)
    if path == "/api/v2/plans/order" and method == "POST":
        raw_id = body.get("plan_id")
        if type(raw_id) is not int or raw_id <= 0:
            raise ValueError("请提供有效的计划编号")
        try:
            return workbench_v2.convert_plan_to_order(db, raw_id, body, feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/ai/stock" and method == "POST":
        return workbench_v2.diagnose_stock_ai(
            db,
            string_field(body, "code"),
            mode=str(body.get("mode") or "swing"),
            force=bool(body.get("force")),
            feed=feed,
        )
    if path == "/api/v2/ai/review" and method == "POST":
        return workbench_v2.generate_review_ai(db, force=bool(body.get("force")), feed=feed)
    if path == "/api/v2/ai/chat" and method == "POST":
        return workbench_v2.chat_stock_ai(db, body, feed=feed)
    raise app.NotFound("没有这个 v2 接口")


def dispatch(db, method, path, query, body, *, model=None, user=None, feed=None):
    if path.startswith("/api/v2/"):
        return _dispatch_v2(db, method, path, query, body, model=model, user=user, feed=feed)
    if path == "/api/status" and method == "GET":
        cfg_info = llm_provider.public_config(llm_provider.db_config_path(db), cli_model=model)
        return dict(app.status(db), assistant_mode=cfg_info["active_mode"], active_provider_id=cfg_info["active_id"])
    if path == "/api/llm-config" and method == "GET":
        cfg = llm_provider.public_config(llm_provider.db_config_path(db), cli_model=model)
        if user is not None and user["role"] != "admin":
            return {
                "can_manage": False,
                "active_id": cfg["active_id"],
                "active_mode": cfg["active_mode"],
                "cli_override": cfg["cli_override"],
                "config_file": None,
                "providers": [],
                "presets": [],
                "provider_types": [],
                "privacy_note": "当前研究助手模型由管理员统一维护；问答时仅发送当前问题与工具只读摘要。",
            }
        return dict(cfg, can_manage=True)
    if path == "/api/llm-config/providers" and method == "POST":
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        if cfg_path is None:
            raise ValueError("内存数据库不支持持久化模型配置")
        return dict(llm_provider.upsert_provider(cfg_path, body, cli_model=model), can_manage=True)
    if path == "/api/llm-config/active" and method == "POST":
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        if cfg_path is None:
            raise ValueError("内存数据库不支持持久化模型配置")
        raw_id = body.get("id")
        if raw_id is not None and (not isinstance(raw_id, str) or not raw_id.strip()):
            raise ValueError("请提供有效的模型配置标识，或传 null 切回内置离线研究工具")
        pid = raw_id.strip().lower() if isinstance(raw_id, str) else None
        return dict(llm_provider.set_active_provider(cfg_path, pid, cli_model=model), can_manage=True)
    if path == "/api/llm-config/test" and method == "POST":
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        test_cfg = llm_provider.resolve_test_config(cfg_path, body)
        return llm_provider.build_adapter(test_cfg).test_connection()
    if method == "DELETE" and re.fullmatch(r"/api/llm-config/providers/[a-z0-9][a-z0-9_-]{0,39}", path):
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        if cfg_path is None:
            raise ValueError("内存数据库不支持持久化模型配置")
        pid = path.rsplit("/", 1)[1]
        try:
            return dict(llm_provider.delete_provider(cfg_path, pid, cli_model=model), can_manage=True)
        except KeyError as exc:
            raise app.NotFound(f"未找到模型配置 {pid}") from exc
    if path == "/api/health" and method == "GET":
        day = query["date"] if "date" in query and query["date"] else None
        return app.daily_health(db, day)
    if path == "/api/research/status" and method == "GET":
        return live_research.status(live_research.research_path(db))
    if path == "/api/research/model" and method == "POST":
        _require_admin(user)
        return live_research.record_scores(db, body)
    if path in {"/api/research/model", "/api/research/model-bundle", "/api/research/walk-forward", "/api/research/scorecard"} and method == "GET":
        day = app.iso_day(query.get("date"))
        horizon = horizon_value(query.get("horizon", "20"))
        if path.endswith("-bundle"):
            return live_research.model_bundle(db, day, horizon)
        if path.endswith("/walk-forward"):
            return live_research.walk_forward(db, day, horizon)
        if path.endswith("/scorecard"):
            start = app.iso_day(query["start"]) if "start" in query and query["start"] else None
            return live_research.scorecard(db, day, horizon, start=start)
        return live_research.model_result(db, day, horizon, query.get("id"))
    latest = app.latest(db)
    if path == "/api/subscriptions" and method in {"GET","POST"}:
        if method == "POST":
            name = string_field(body,"name")
            enabled = body.get("enabled")
            if not isinstance(enabled,bool):
                raise ValueError("请指定开启或关闭订阅")
            if enabled:
                known = name == "沪深300" or db.execute("SELECT 1 FROM list_versions WHERE name=? UNION SELECT 1 FROM pool_archives WHERE name=? LIMIT 1",(name,name)).fetchone()
                if not known:
                    raise ValueError("未找到所选名单")
                db.execute("INSERT INTO subscriptions(name) VALUES(?) ON CONFLICT(name) DO NOTHING",(name,))
            else:
                db.execute("DELETE FROM subscriptions WHERE name=?",(name,))
        return {"names":[r[0] for r in db.execute("SELECT name FROM subscriptions ORDER BY name")]}
    if path == "/api/pools" and method == "GET":
        day = query.get("date", latest)
        result = live_pools.pool_summary(db, app.iso_day(day)) if day is not None else {"pools":[]}
        result["configured"] = [dict(r) for r in db.execute("SELECT name,MAX(starts) AS effective_date FROM list_versions GROUP BY name ORDER BY name")]
        return result
    if path == "/api/pools" and method == "POST":
        _require_admin(user)
        return app.enable_pool(db,string_field(body,"name"),string_field(body,"effective_date"),string_field(body,"csv"))
    if path == "/api/changes" and method == "GET":
        day = query.get("date", latest)
        if day is None:
            return {"date":None,"prior_date":None,"items":[],"description":"等待首份归档"}
        return app.personal_changes(db, app.iso_day(day))
    if path == "/api/watchlist" and method == "GET":
        return {"items": [dict(r) for r in db.execute("SELECT * FROM watchlist ORDER BY added_date DESC,code")]}
    if path == "/api/decisions" and method == "GET":
        day = app.iso_day(query["date"]) if "date" in query and query["date"] else None
        return app.decision_journal(db, as_of=day)
    if path == "/api/decisions" and method == "POST":
        if latest is None:
            raise app.NotFound("还没有已归档的真实日报")
        day = app.iso_day(body["report_date"] if "report_date" in body and body["report_date"] else latest)
        code = string_field(body, "code")
        horizon = horizon_value(body["horizon"] if "horizon" in body else 20)
        stance = string_field(body, "stance")
        reason_tag = string_field(body, "reason_tag")
        note = body["note"] if "note" in body and body["note"] is not None else ""
        with app.transaction(db):
            return app.save_decision_note(
                db, report_date=day, code=code, horizon=horizon,
                stance=stance, reason_tag=reason_tag, note=note,
            )
    if re.fullmatch(r"/api/decisions/[0-9]+/ack", path) and method == "POST":
        with app.transaction(db):
            return app.ack_decision_note(db, int(path.split("/")[3]))
    if method == "DELETE" and re.fullmatch(r"/api/watchlist/(?:sh|sz)\.[0-9]{6}", path):
        db.execute("DELETE FROM watchlist WHERE code=?", (path.rsplit("/", 1)[1],))
        return {"removed": True}
    if path == "/api/allocation" and method == "GET":
        return app.allocation(db, horizon_value(query.get("horizon","20")), through=query.get("date"))
    if path == "/api/model" and method == "GET" and latest is not None:
        return live_model.get_challenger(db, app.iso_day(query.get("date", latest)), horizon_value(query.get("horizon","20")))
    if path == "/api/model" and method == "POST":
        _require_admin(user)
        with app.transaction(db):
            return live_model.import_challenger(db, body)
    if path == "/api/training" and method == "GET" and latest is not None:
        return live_model.training_csv(db, app.iso_day(query.get("date", latest)))
    if path == "/api/account" and method == "GET":
        if "date" in query and query["date"]:
            req_day = app.iso_day(query["date"])
            if latest is None or req_day != latest:
                raise ValueError(f"手动模拟账户仅提供最新日状态（当前最新归档为 {latest}），不支持按历史日期 {req_day} 查询以免混入后续委托")
        return live_ledger.account(db, app.get_blob(db, latest, "snapshot") if latest else None)
    if path == "/api/corporate-actions" and method == "GET":
        return {"items": live_ledger.list_corporate_actions(db)}
    if path == "/api/corporate-actions" and method == "POST":
        snap = app.get_blob(db, latest, "snapshot") if latest else None
        with app.transaction(db):
            return live_ledger.record_corporate_action(db, body, snap)
    if path in {"/api/backtest","/api/auto"} and method == "GET":
        horizon = horizon_value(query.get("horizon", "20"))
        if path.endswith("backtest"):
            return app.summary(db, horizon, through=query.get("date"),
                               method=query.get("method", "momentum"), start=query.get("start"))
        return live_ledger.auto_summary(db, horizon)
    if re.fullmatch(r"/api/orders/[0-9]+/cancel", path) and method == "POST":
        with app.transaction(db):
            return live_ledger.cancel_order(db, int(path.split("/")[3]))
    if path.startswith("/api/reports/") and method == "GET":
        return app.get_blob(db, app.iso_day(path.rsplit("/", 1)[1]), "report")
    if latest is None:
        raise app.NotFound("还没有已归档的真实日报")
    if path == "/api/digest" and method == "GET":
        day = app.iso_day(query.get("date", latest))
        horizon = horizon_value(query.get("horizon", "20"))
        return app.report_digest(db, day, horizon)
    if path == "/api/portfolio-preview" and method == "GET":
        day = app.iso_day(query.get("date", latest))
        horizon = horizon_value(query.get("horizon", "20"))
        code = query["code"].strip() if "code" in query and query["code"].strip() else None
        if code is not None and not SYMBOL.fullmatch(code):
            raise ValueError("请提供有效的证券代码")
        qty = None
        if "quantity" in query and query["quantity"].strip():
            raw_qty = query["quantity"].strip()
            if not raw_qty.isdigit() or int(raw_qty) <= 0:
                raise ValueError("预演股数须为正整数")
            qty = int(raw_qty)
        return app.portfolio_preview(db, day, horizon, code=code, quantity=qty)
    if path.startswith("/api/finance/") and method == "GET":
        day = app.iso_day(query.get("date", latest))
        code = path.rsplit("/", 1)[1]
        find_stock(app.get_blob(db, day, "snapshot"), code)
        return app.finance_info(db, code, day)
    if path.startswith("/api/stocks/") and method == "GET":
        day = app.iso_day(query.get("date", latest))
        snapshot = app.get_blob(db, day, "snapshot")
        stock = find_stock(snapshot, path.rsplit("/", 1)[1])
        return dict(stock, date=day, market_dates=snapshot["market_dates"])
    if path == "/api/export" and method == "GET":
        return app.export_csv(app.get_blob(db, app.iso_day(query.get("date", latest)), "snapshot"))
    if path == "/api/ask" and method == "POST":
        question = string_field(body, "question")
        if len(question) > 500:
            raise ValueError("研究问题最多 500 个字符")
        day = app.iso_day(body.get("date", latest))
        from live_agent import research_answer
        report = app.get_blob(db, day, "report")
        term = horizon_value(body.get("horizon", 20))
        if model is not None:
            return local_planner.model_answer(db, model, report, term, question, body.get("code"), body.get("context"))
        active_provider = llm_provider.get_active_provider(llm_provider.db_config_path(db))
        if active_provider is not None:
            return local_planner.provider_answer(db, active_provider, report, term, question, body.get("code"), body.get("context"))
        return research_answer(db, report, term, question, body.get("code"), body.get("context"))
    if path == "/api/watchlist" and method == "POST":
        code = string_field(body, "code")
        day = app.iso_day(body.get("date", latest))
        horizon = horizon_value(body.get("horizon", 20))
        report = app.get_blob(db, day, "report")
        row = next((r for r in report["rankings"][str(horizon)] if r["code"] == code), None)
        if row is None:
            raise ValueError("该股在所选报告与期限下没有可保存的判断")
        db.execute("INSERT INTO watchlist VALUES(?,?,?,?,?) ON CONFLICT(code) DO NOTHING",
                   (code, row["name"], day, horizon, row["reason"]))
        return dict(db.execute("SELECT * FROM watchlist WHERE code=?", (code,)).fetchone())
    if path == "/api/orders" and method == "POST":
        code, side, day = (string_field(body, key) for key in ("code","side","report_date"))
        quantity = body.get("quantity")
        if not SYMBOL.fullmatch(code) or side not in {"buy","sell"} or type(quantity) is not int or quantity <= 0:
            raise ValueError("请核对股票、委托方向和股数")
        with app.transaction(db):
            stamp = app.now()
            current = app.latest(db)
            if day != current or app.get_blob(db, day, "report")["mode"] != "forward":
                raise ValueError("模拟委托需基于最新实时归档，在下一交易日开盘前提交；历史回放仅可研究")
            if app.next_trade_date(db, day) is None:
                raise ValueError("下一交易日历待确认，暂未开放模拟委托")
            if not app.order_window(day, stamp, db=db):
                raise ValueError("模拟委托需基于最新实时归档，在下一交易日开盘前提交；历史回放仅可研究")
            return live_ledger.place_order(db, app.get_blob(db, day, "snapshot"), code, side, quantity, submitted_at=stamp.isoformat())
    raise app.NotFound("没有这个接口")


def parse_public_origin(raw):
    """校验反向代理公开访问来源（如 https://stock.wangjinkun333.me），返回 (scheme, netloc)。"""
    if raw is None:
        return None
    text = str(raw).strip().rstrip("/")
    if not text:
        return None
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError("公开访问来源须为合法的 http:// 或 https:// 域名，例如 https://stock.wangjinkun333.me")
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("公开访问来源不应包含路径、账号或查询参数")
    return parsed.scheme.lower(), parsed.netloc.lower()


def allowed_host_origins(server_port, public_origin=None):
    """返回允许的 Host -> 允许 Origin 集合映射，确保反代域名与本机回环各自严格匹配来源。"""
    mapping = {
        f"localhost:{server_port}": {f"http://localhost:{server_port}"},
        f"127.0.0.1:{server_port}": {f"http://127.0.0.1:{server_port}"},
    }
    parsed = parse_public_origin(public_origin)
    if parsed is not None:
        scheme, netloc = parsed
        mapping.setdefault(netloc, set()).add(f"{scheme}://{netloc}")
    return mapping


def serve(path, port, model=None, *, host="127.0.0.1", public_origin=None):
    parsed_origin = parse_public_origin(public_origin)
    rate_limiter = auth_service.RateLimiter(max_attempts=10, window_seconds=300)

    class Handler(BaseHTTPRequestHandler):
        def _client_ip(self):
            peer = self.client_address[0] if self.client_address else "unknown"
            if peer in {"127.0.0.1", "::1"}:
                real_ip = self.headers.get("X-Real-IP", "").strip()
                if real_ip:
                    return real_ip
            return peer

        def _is_secure_cookie(self):
            if parsed_origin is not None and parsed_origin[0] == "https":
                return True
            return self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"

        def _verify_csrf(self, session_user):
            expected = session_user["csrf_token"]
            provided = self.headers.get("X-CSRF-Token", "").strip()
            if not provided or not hmac.compare_digest(provided, expected):
                raise PermissionError("会话安全校验失败，请刷新页面后重试")

        def reply(self, status, content, mime, *, download=None, extra_headers=None):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            if extra_headers:
                for k, v in extra_headers:
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(content)

        def redirect(self, location):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def as_json(self, status, data, *, extra_headers=None):
            self.reply(
                status,
                json.dumps(data, ensure_ascii=False, allow_nan=False).encode(),
                "application/json; charset=utf-8",
                extra_headers=extra_headers,
            )

        def _handle_auth_api(self, db, url_path, body):
            cookie = self.headers.get("Cookie")
            active = auth_service.is_auth_active(db)
            if url_path == "/api/auth/session" and self.command == "GET":
                session_user = auth_service.authenticate_cookie(db, cookie)
                settings = auth_service.get_auth_settings(db)
                if session_user is not None:
                    self.as_json(
                        200,
                        {
                            "authenticated": True,
                            "auth_required": active,
                            "registration_open": settings["registration_open"],
                            "user": {
                                "id": session_user["id"],
                                "email": session_user["email"],
                                "display_name": session_user["display_name"],
                                "role": session_user["role"],
                            },
                            "csrf_token": session_user["csrf_token"],
                        },
                    )
                    return
                self.as_json(
                    200,
                    {
                        "authenticated": False,
                        "auth_required": active,
                        "registration_open": settings["registration_open"],
                        "user": None,
                    },
                )
                return

            if url_path == "/api/auth/login" and self.command == "POST":
                ip = self._client_ip()
                rate_limiter.check_allowed(ip)
                try:
                    user = auth_service.authenticate_password(
                        db, email=body.get("email"), password=body.get("password")
                    )
                except auth_service.AuthenticationError:
                    rate_limiter.record_failure(ip)
                    raise
                rate_limiter.reset(ip)
                token, meta = auth_service.create_session(
                    db, user["id"], user_agent=self.headers.get("User-Agent", "")
                )
                cookie_val = auth_service.format_session_cookie(token, secure=self._is_secure_cookie())
                self.as_json(
                    200,
                    {
                        "authenticated": True,
                        "user": {
                            "id": user["id"],
                            "email": user["email"],
                            "display_name": user["display_name"],
                            "role": user["role"],
                        },
                        "csrf_token": meta["csrf_token"],
                    },
                    extra_headers=[("Set-Cookie", cookie_val)],
                )
                return

            if url_path == "/api/auth/register" and self.command == "POST":
                ip = self._client_ip()
                rate_limiter.check_allowed(ip)
                try:
                    user = auth_service.register_user(
                        db,
                        email=body.get("email"),
                        display_name=body.get("display_name"),
                        password=body.get("password"),
                        invite_code=body.get("invite_code"),
                    )
                except PermissionError:
                    rate_limiter.record_failure(ip)
                    raise
                rate_limiter.reset(ip)
                token, meta = auth_service.create_session(
                    db, user["id"], user_agent=self.headers.get("User-Agent", "")
                )
                cookie_val = auth_service.format_session_cookie(token, secure=self._is_secure_cookie())
                self.as_json(
                    201,
                    {
                        "authenticated": True,
                        "user": {
                            "id": user["id"],
                            "email": user["email"],
                            "display_name": user["display_name"],
                            "role": user["role"],
                        },
                        "csrf_token": meta["csrf_token"],
                    },
                    extra_headers=[("Set-Cookie", cookie_val)],
                )
                return

            if url_path == "/api/auth/logout" and self.command == "POST":
                session_user = auth_service.authenticate_cookie(db, cookie)
                if session_user is not None:
                    self._verify_csrf(session_user)
                    auth_service.revoke_session(db, cookie)
                cookie_val = auth_service.format_session_cookie(None, secure=self._is_secure_cookie())
                self.as_json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie_val)])
                return

            if url_path == "/api/auth/admin" and self.command in {"GET", "POST"}:
                session_user = auth_service.authenticate_cookie(db, cookie)
                if session_user is None:
                    raise auth_service.AuthenticationError("请先登录观市账户")
                if self.command == "POST":
                    self._verify_csrf(session_user)
                if session_user["role"] != "admin":
                    raise PermissionError("仅管理员可访问成员与邀请码设置")
                if self.command == "GET":
                    self.as_json(200, auth_service.admin_overview(db))
                    return
                raw_rotate = body.get("rotate_invite", False)
                if type(raw_rotate) is not bool:
                    raise ValueError("rotate_invite 须为布尔值")
                raw_mode = body.get("registration_mode")
                self.as_json(
                    200,
                    auth_service.admin_update(db, registration_mode=raw_mode, rotate_invite=raw_rotate),
                )
                return

            raise app.NotFound("没有这个接口")

        def handle_request(self):
            url = urlsplit(self.path)
            req_host = self.headers.get("Host", "").strip().lower()
            allowed_map = allowed_host_origins(self.server.server_port, public_origin)
            if req_host not in allowed_map:
                self.as_json(403, {"error": "此服务仅供授权域名或本机个人使用"})
                return
            if url.path == "/api/livez" and self.command == "GET":
                try:
                    with closing(app.connect(path)) as db:
                        db.execute("SELECT 1").fetchone()
                    self.as_json(200, {"ok": True})
                except db_backend.OperationalError:
                    self.log_error("数据库连通性检查失败")
                    self.as_json(503, {"ok": False, "error": "数据库暂不可用"})
                return
            if url.path in {"/live_colab.ipynb", "/live_model.py"} and self.command == "GET":
                with closing(app.connect(path)) as db:
                    if auth_service.is_auth_active(db) and auth_service.authenticate_cookie(db, self.headers.get("Cookie")) is None:
                        self.redirect("/auth.html")
                        return
                filename = url.path[1:]
                self.send_response(200)
                raw = (app.ROOT / filename).read_bytes()
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if not url.path.startswith("/api/"):
                filename = "live.html" if url.path == "/" else url.path.lstrip("/")
                if self.command != "GET" or filename not in ASSETS:
                    self.as_json(404, {"error":"页面不存在"})
                    return
                if filename in {"live.html", "auth.html"}:
                    with closing(app.connect(path)) as db:
                        active = auth_service.is_auth_active(db)
                        signed_in = auth_service.authenticate_cookie(db, self.headers.get("Cookie")) is not None
                    if filename == "live.html" and active and not signed_in:
                        self.redirect("/auth.html")
                        return
                    if filename == "auth.html" and signed_in:
                        self.redirect("/live.html")
                        return
                self.reply(200, (app.ROOT / filename).read_bytes(), MIME[filename.rsplit(".", 1)[1]])
                return
            body = {}
            try:
                if self.command in {"POST","DELETE"}:
                    origin = self.headers.get("Origin")
                    if origin is not None and origin.strip().lower() not in allowed_map[req_host]:
                        self.as_json(403, {"error":"请求来源与工作台不一致"})
                        return
                    if self.command == "POST":
                        if self.headers.get_content_type() != "application/json":
                            raise ValueError("提交内容须为 JSON")
                        size = int(self.headers.get("Content-Length", "0"))
                        max_bytes = {"/api/model": 512_000, "/api/pools": 512_000,
                                     "/api/research/model": 4_000_000, "/api/v2/ai/chat": 32_768}.get(url.path, 8192)
                        if not 0 < size <= max_bytes:
                            raise ValueError("提交内容长度无效")
                        body = json.loads(self.rfile.read(size))
                        if not isinstance(body, dict):
                            raise ValueError("提交内容应为 JSON 对象")
                query = {k: v[-1] for k,v in parse_qs(url.query).items()}
                with closing(app.connect(path)) as db:
                    if url.path.startswith("/api/auth/"):
                        self._handle_auth_api(db, url.path, body)
                        return
                    active = auth_service.is_auth_active(db)
                    session_user = auth_service.authenticate_cookie(db, self.headers.get("Cookie"))
                    if active:
                        if session_user is None:
                            raise auth_service.AuthenticationError("请先登录观市账户")
                        if self.command in {"POST", "DELETE"}:
                            self._verify_csrf(session_user)
                    if session_user is not None and db_backend.is_postgres_conn(db) and session_user["schema_name"]:
                        db.set_search_path(session_user["schema_name"], "public")
                    data = dispatch(db, self.command, url.path, query, body, model=model, user=session_user)
                if url.path == "/api/research/model-bundle":
                    self.reply(200, data, "application/zip", download="guanshi-research-model.zip")
                elif isinstance(data, bytes):
                    self.reply(200, data, "text/csv; charset=utf-8", download="guanshi-training.csv" if url.path == "/api/training" else "guanshi-prices.csv")
                else:
                    self.as_json(200, data)
            except auth_service.RateLimitError as exc:
                self.as_json(429, {"error": str(exc)})
            except auth_service.AuthenticationError as exc:
                self.as_json(401, {"error": str(exc)})
            except PermissionError as exc:
                self.as_json(403, {"error": str(exc)})
            except app.NotFound as exc:
                self.as_json(404, {"error": str(exc)})
            except (local_planner.LocalModelError, llm_provider.ProviderError, market_feed.MarketDataError) as exc:
                self.as_json(503, {"error": str(exc)})
            except ValueError as exc:
                self.as_json(400, {"error": str(exc)})
            except db_backend.OperationalError:
                self.log_error("数据库操作失败")
                self.as_json(503, {"error": "归档暂时不可用，请稍后重试"})

        do_GET = handle_request
        do_POST = handle_request
        do_DELETE = handle_request

    with ThreadingHTTPServer((host, port), Handler) as server:
        if threading.current_thread() is threading.main_thread():
            def _graceful_stop(_signum, _frame):
                threading.Thread(target=server.shutdown, daemon=True).start()
            signal.signal(signal.SIGTERM, _graceful_stop)
            signal.signal(signal.SIGINT, _graceful_stop)
        origin_hint = f"（公开来源 {parsed_origin[0]}://{parsed_origin[1]}）" if parsed_origin is not None else ""
        print(f"观市个人工作台 http://{host}:{server.server_port}/{origin_hint}", flush=True)
        server.serve_forever()
