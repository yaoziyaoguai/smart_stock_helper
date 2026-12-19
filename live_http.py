"""仅从个人数据库提供页面和 JSON 数据。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import zlib
import hmac
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import auth_service
import action_center
import plan_reminders
import personal_records
import db_backend
import guanshi as app
import live_ledger
import live_model
import live_pools
import live_research
import llm_provider
import local_planner
import market_feed
import quant_auto
import scheduler_health
import screener
import workbench_v2

SYMBOL = re.compile(r"(?:sh|sz)\.[0-9]{6}")
_RE_LLM_PROVIDER_DEL = re.compile(r"/api/llm-config/providers/[a-z0-9][a-z0-9_-]{0,39}")
_RE_DECISION_ACK = re.compile(r"/api/decisions/[0-9]+/ack")
_RE_WATCHLIST_DEL = re.compile(r"/api/watchlist/(?:sh|sz)\.[0-9]{6}")
_RE_ORDER_CANCEL = re.compile(r"/api/orders/[0-9]+/cancel")
ASSETS = frozenset("""index.html app.css app.js challenger.js data.css data.js discover-chart.js lab.css lab.js paper.css paper.js quant.js research.css research.js watch.css watch.js live.html live.css live.js guide.js onboarding.js actions.js personal.js periodic.js hithink_view.js hithink_portfolio.js hithink_portfolio.css hithink_research.js hithink_research.css selection.js navigation.js workspace.css auth.html auth.css auth.js""".split())
MIME = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8"}
GZIP_MIN_BYTES = 512
_TIMED_READS = frozenset({"/api/v2/bootstrap", "/api/v2/stock", "/api/v2/screener", "/api/v2/review"})

_ASSET_CACHE_LOCK = threading.Lock()
_ASSET_CACHE: dict[str, tuple[int, int, bytes, bytes, str]] = {}

_LLM_SUMMARY_LOCK = threading.Lock()
_LLM_FILE_SUMMARY_CACHE: dict[tuple[str, str | None], tuple[bool, int, int, str, str | None]] = {}
_LLM_PG_SUMMARY_CACHE: dict[tuple[str, str | None], tuple[float, str, str | None]] = {}


def _accepts_gzip(accept_encoding: str | None) -> bool:
    if not accept_encoding:
        return False
    # 热路径：标准浏览器/客户端头（如 "gzip, deflate, br" 或 "gzip"，无分号权重参数）零分配 C 层匹配
    if ";" not in accept_encoding:
        if (
            accept_encoding == "gzip"
            or accept_encoding.startswith("gzip,")
            or ", gzip," in accept_encoding
            or accept_encoding.endswith(", gzip")
        ):
            return True
    for part in accept_encoding.split(","):
        tokens = [t.strip() for t in part.lower().split(";") if t.strip()]
        if not tokens or tokens[0] not in ("gzip", "x-gzip"):
            continue
        q_zero = False
        for param in tokens[1:]:
            if param.startswith("q="):
                try:
                    if float(param[2:]) <= 0.0:
                        q_zero = True
                except ValueError:
                    pass
        if not q_zero:
            return True
    return False


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    stripped = if_none_match.strip()
    if stripped == "*":
        return True
    for raw_tag in stripped.split(","):
        tag = raw_tag.strip()
        if tag.startswith("W/"):
            tag = tag[2:].strip()
        if tag == etag:
            return True
    return False


def _get_static_asset(filename: str) -> tuple[bytes, bytes, str]:
    """按文件 (mtime_ns, size) 在内存中缓存静态资源的原始字节、预压缩 gzip 字节与强 ETag。"""
    file_path = app.ROOT / filename
    st = file_path.stat()
    mtime_ns = st.st_mtime_ns
    size = st.st_size
    with _ASSET_CACHE_LOCK:
        cached = _ASSET_CACHE.get(filename)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2], cached[3], cached[4]
    raw_bytes = file_path.read_bytes()
    gzipped_bytes = gzip.compress(raw_bytes, compresslevel=6)
    digest = hashlib.blake2b(raw_bytes, digest_size=8).hexdigest()
    etag = f'"{mtime_ns:x}-{len(raw_bytes):x}-{digest}"'
    with _ASSET_CACHE_LOCK:
        _ASSET_CACHE[filename] = (mtime_ns, len(raw_bytes), raw_bytes, gzipped_bytes, etag)
    return raw_bytes, gzipped_bytes, etag


def _invalidate_llm_summary_cache() -> None:
    with _LLM_SUMMARY_LOCK:
        _LLM_FILE_SUMMARY_CACHE.clear()
        _LLM_PG_SUMMARY_CACHE.clear()


def _fast_llm_active_summary(db, *, cli_model: str | None = None) -> tuple[str, str | None]:
    """快速读取当前激活模型摘要，避免每次 bootstrap 重复解析配置文件或重复打开 PG 连接。"""
    cfg_target = llm_provider.db_config_path(db)
    if isinstance(cfg_target, Path):
        resolved = str(cfg_target.resolve())
        key = (resolved, cli_model)
        try:
            st = cfg_target.stat()
            sig = (True, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (False, 0, 0)
        with _LLM_SUMMARY_LOCK:
            hit = _LLM_FILE_SUMMARY_CACHE.get(key)
            if hit is not None and (hit[0], hit[1], hit[2]) == sig:
                return hit[3], hit[4]
        info = llm_provider.public_config(cfg_target, cli_model=cli_model)
        with _LLM_SUMMARY_LOCK:
            _LLM_FILE_SUMMARY_CACHE[key] = (sig[0], sig[1], sig[2], info["active_mode"], info["active_id"])
        return info["active_mode"], info["active_id"]
    if isinstance(cfg_target, llm_provider.PgConfigStore):
        key_pg = (cfg_target.dsn, cli_model)
        now_m = time.monotonic()
        with _LLM_SUMMARY_LOCK:
            hit_pg = _LLM_PG_SUMMARY_CACHE.get(key_pg)
            if hit_pg is not None and now_m < hit_pg[0]:
                return hit_pg[1], hit_pg[2]
        info = llm_provider.public_config(cfg_target, cli_model=cli_model)
        with _LLM_SUMMARY_LOCK:
            _LLM_PG_SUMMARY_CACHE[key_pg] = (now_m + 3.0, info["active_mode"], info["active_id"])
        return info["active_mode"], info["active_id"]
    info = llm_provider.public_config(cfg_target, cli_model=cli_model)
    return info["active_mode"], info["active_id"]


class _SessionAuthCache:
    """短 TTL 线程安全有界会话与认证开启态缓存，登出/登录/注册/管理变更时立即失效。"""

    def __init__(self, *, ttl_seconds: float = 5.0, force_auth_required: bool = False, max_sessions: int = 4096):
        self.ttl_seconds = ttl_seconds
        self.force_auth_required = force_auth_required
        self.max_sessions = max_sessions
        self._lock = threading.Lock()
        self._active_entry: tuple[float, str, bool] | None = None
        self._sessions: dict[str, tuple[float, dict]] = {}
        self._settings_entry: tuple[float, dict] | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._active_entry = None
            self._sessions.clear()
            self._settings_entry = None

    def resolve_get(self, cookie_header: str | None) -> tuple[bool, dict | None] | None:
        env_flag = os.environ.get("GUANSHI_AUTH_REQUIRED", "").strip()
        now_m = time.monotonic()
        active_entry = self._active_entry
        if active_entry is None or now_m >= active_entry[0] or active_entry[1] != env_flag:
            return None
        token = auth_service.extract_session_token(cookie_header) if cookie_header else None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest() if token is not None else None
        with self._lock:
            if self._active_entry is None or now_m >= self._active_entry[0] or self._active_entry[1] != env_flag:
                return None
            active = True if self.force_auth_required else self._active_entry[2]
            if token_hash is None:
                return active, None
            sess_hit = self._sessions.get(token_hash)
            if sess_hit is None or now_m >= sess_hit[0]:
                self._sessions.pop(token_hash, None)
                return None
            return active, dict(sess_hit[1])

    def query_and_store(self, db, cookie_header: str | None) -> tuple[bool, dict | None]:
        env_flag = os.environ.get("GUANSHI_AUTH_REQUIRED", "").strip()
        active = True if self.force_auth_required else auth_service.is_auth_active(db)
        token = auth_service.extract_session_token(cookie_header) if cookie_header else None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest() if token is not None else None
        session_user = (
            auth_service.authenticate_cookie(db, cookie_header, _token=token, _token_hash=token_hash)
            if token is not None
            else None
        )
        now_m = time.monotonic()
        exp = now_m + self.ttl_seconds
        with self._lock:
            self._active_entry = (exp, env_flag, active)
            if token_hash is not None and session_user is not None:
                if len(self._sessions) >= self.max_sessions:
                    expired = [k for k, v in self._sessions.items() if now_m >= v[0]]
                    for k in expired:
                        self._sessions.pop(k, None)
                    while len(self._sessions) >= self.max_sessions:
                        self._sessions.pop(next(iter(self._sessions)), None)
                self._sessions[token_hash] = (exp, dict(session_user))
        return active, session_user

    def get_settings(self, db) -> dict:
        now_m = time.monotonic()
        with self._lock:
            if self._settings_entry is not None and now_m < self._settings_entry[0]:
                return dict(self._settings_entry[1])
        settings = auth_service.get_auth_settings(db)
        with self._lock:
            self._settings_entry = (now_m + self.ttl_seconds, dict(settings))
        return settings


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


def _require_admin(user, *, require_signed_in: bool = False):
    if require_signed_in and user is None:
        raise PermissionError("公网部署禁止匿名执行管理配置操作，请先登录管理员账户")
    if user is not None and user["role"] != "admin":
        raise PermissionError("仅管理员可执行此全局配置操作")


def _reject_nonfinite_json(token: str):
    raise ValueError(f"JSON 不支持非有限数值：{token}")


def _opt_float_q(query: dict, key: str) -> float | None:
    raw = query.get(key)
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    try:
        val = float(txt)
    except ValueError as exc:
        raise ValueError(f"参数 {key} 须为有效数字") from exc
    if not math.isfinite(val):
        raise ValueError(f"参数 {key} 须为有限数字")
    return val


def _bool_q(query: dict, key: str) -> bool:
    return str(query.get(key, "")).strip().lower() in {"1", "true", "yes", "on"}


def _is_trusted_proxy_peer(peer: str, *, allow_private_bridge: bool) -> bool:
    if peer in {"127.0.0.1", "::1"}:
        return True
    if not allow_private_bridge:
        return False
    try:
        ip_obj = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return ip_obj.is_loopback or ip_obj.is_private


def _market_gaps(path, data):
    """只记录服务环节，不写入持仓、筛选词、名单标识或上游返回的原文。"""
    gaps = []
    if path in ("/api/v2/bootstrap", "/api/v2/stock"):
        if data.get("overview", {}).get("unavailable"):
            gaps.append("overview")
        stock = data if path == "/api/v2/stock" else data.get("stock")
        if stock and stock.get("unavailable") in ("quote", "day", "period"):
            gaps.append("stock_" + stock["unavailable"])
    elif path == "/api/v2/screener":
        scan = data.get("scan", {})
        if scan.get("paused") or (not scan.get("pending") and scan.get("unavailable")):
            gaps.append("scan_day")
        if data.get("expected_count") and data["expected_count"] != data.get("total_count") and not data.get("sample_pool"):
            gaps.append("pool_incomplete")
    elif path == "/api/v2/quant/overview":
        for asset in ("etf", "stock"):
            if any(s["asset_class"] == asset and not s["available"] for s in data["strategies"]):
                gaps.append(asset + "_history")
        if any(b["valuation_degraded"] for b in data["bots"]):
            gaps.append("bot_quote")
    return gaps


def _screen_owner(db, user):
    if db_backend.is_postgres_conn(db):
        scope = (hash(db.dsn), db.current_schema)
    else:
        path = db.execute('PRAGMA database_list').fetchone()[2]
        scope = path or id(db)
    return scope, user["id"] if user else None


def _screen_request(db, query, user):
    token = query["scan_id"]
    scan = screener.recall(token, _screen_owner(db, user))
    rating = query.get("rating", "all")
    sort = query.get("sort_by", "total_score")
    direction = query.get("sort_dir", "desc")
    screener.validate_view(rating, sort, direction)
    try:
        cursor = int(query["advance"]) if "advance" in query else None
        limit = max(1, min(500, int(query.get("limit", "120"))))
        offset = max(0, int(query.get("offset", "0")))
    except ValueError as exc:
        raise ValueError("选股分页和核验位置须为整数") from exc
    watch = {r["code"] for r in db.execute("SELECT code FROM v2_watchlist")}
    return scan, cursor, dict(rating=rating, sort=sort, direction=direction, offset=offset,
                              limit=limit, watch=watch, token=token)


def _dispatch_v2(db, method, path, query, body, *, model=None, user=None, feed=None, external=False):
    if path == "/api/v2/patrol/health" and method == "GET":
        return scheduler_health.read(db)
    feed = market_feed.default_feed() if feed is None else feed
    if path == '/api/v2/simulation/review' and method == 'GET':
        import periodic_review
        return periodic_review.simulation(db, query.get('period', 'week'), workbench_v2._now_iso(feed))
    if path == '/api/v2/personal/review' and method == 'GET':
        import periodic_review
        return periodic_review.report(db, query, workbench_v2._now_iso(feed), user, feed)
    if path == '/api/v2/personal/review/ask' and method == 'POST':
        import periodic_review
        return periodic_review.answer(db, body, workbench_v2._now_iso(feed), user, feed)
    if path == '/api/v2/experiments/workday' and method == 'GET':
        import periodic_review
        import workday_experiment
        now = workbench_v2._now_iso(feed)
        day, horizon, mode = periodic_review.parameters(query, now)
        return workday_experiment.report(db, as_of=min(day + ' 23:59:59', now), mode=mode, horizon=horizon)
    if path.startswith('/api/v2/personal/'):
        return personal_records.dispatch(db, method, path.removeprefix('/api/v2/personal/'),
                                         query if method == 'GET' else body, workbench_v2._now_iso(feed), user)
    if path == '/api/v2/actions' and method == 'GET':
        return action_center.read(db, query, workbench_v2._now_iso(feed), action_center.workspace(db, user))
    if path in ('/api/v2/actions/decision', '/api/v2/actions/settings', '/api/v2/plans/rule') and method == 'POST':
        workbench_v2.ensure_v2_schema(db, feed=feed)
        owner = action_center.workspace(db, user)
        if path == '/api/v2/plans/rule':
            return plan_reminders.change(db, body, feed=feed, owner=owner)
        if path == '/api/v2/actions/settings':
            return action_center.configure(db, body, workbench_v2._now_iso(feed), owner)
        return action_center.decide(db, body, workbench_v2._now_iso(feed), owner)
    if path == "/api/v2/bootstrap" and method == "GET":
        mode = query.get("mode", "swing")
        include_stock = query.get("include_stock") == "1"
        boot = workbench_v2.bootstrap_workspace(
            db,
            mode=mode,
            include_stock=include_stock,
            code=query.get("code"),
            period=query.get("period", "day"),
            include_backtest=query.get("backtest") == "1",
            user=user,
            feed=feed,
        )
        active_mode, active_id = _fast_llm_active_summary(db, cli_model=model)
        boot["llm"] = {
            "active_mode": active_mode,
            "active_id": active_id,
            "can_manage": user is None or user["role"] == "admin",
            "ai_quota": auth_service.get_user_ai_quota(db, int(user["id"])) if user is not None else None,
        }
        return boot
    if path == "/api/v2/overview" and method == "GET":
        return feed.market_overview()
    if path == "/api/v2/sectors" and method == "GET":
        sectors = feed.list_sectors()
        return {"items": sectors, "sectors": sectors}
    if path == "/api/v2/search" and method == "GET":
        q = query.get("q", "").strip()
        return {"items": feed.search_stocks(q, limit=12) if q else []}
    if path == "/api/v2/stock" and method == "GET":
        code = string_field(query, "code")
        period = query.get("period", "day")
        mode = query.get("mode", "swing")
        inc_bt = query.get("backtest") == "1"
        return workbench_v2.inspect_stock_workspace(
            db, code, period=period, mode=mode, include_backtest=inc_bt, user=user, feed=feed, allow_partial=True
        )
    if path == "/api/v2/stock/events" and method == "GET":
        code = market_feed.normalize_symbol(string_field(query, "code"))
        return feed.stock_events(code)
    if path == "/api/v2/watchlist" and method == "GET":
        return {"items": workbench_v2.get_watchlist(db, mode=query.get("mode", "swing"), feed=feed)}
    if path == "/api/v2/watchlist" and method == "POST":
        return workbench_v2.add_watchlist(
            db, string_field(body, "code"), note=str(body.get("note") or ""), feed=feed
        )
    if path == "/api/v2/watchlist" and method == "DELETE":
        return workbench_v2.remove_watchlist(db, string_field(query, "code"), feed=feed)
    if path == "/api/v2/screener" and method == "GET":
        if "scan_id" in query:
            return workbench_v2.resume_screen(*_screen_request(db, query, user), feed)
        raw_limit = query.get("limit", "120")
        raw_offset = query.get("offset", "0")
        try:
            limit_val = int(raw_limit)
            offset_val = int(raw_offset)
        except ValueError as exc:
            raise ValueError("limit 和 offset 须为整数") from exc
        return workbench_v2.screen_pool(
            db,
            pool=query.get("pool", "hs300"),
            mode=query.get("mode", "swing"),
            rating_filter=query.get("rating", "all"),
            scan_owner=_screen_owner(db, user) if query.get("interactive") == "1" else None,
            q=query.get("q", ""),
            limit=limit_val,
            offset=offset_val,
            sort_by=query.get("sort_by", "total_score"),
            sort_dir=query.get("sort_dir", "desc"),
            industry=query.get("industry", ""),
            min_score=_opt_float_q(query, "min_score"),
            min_roe=_opt_float_q(query, "min_roe"),
            max_pe=_opt_float_q(query, "max_pe"),
            min_mv=_opt_float_q(query, "min_mv"),
            max_mv=_opt_float_q(query, "max_mv"),
            min_turnover=_opt_float_q(query, "min_turnover"),
            max_turnover=_opt_float_q(query, "max_turnover"),
            min_vol_ratio=_opt_float_q(query, "min_vol_ratio"),
            above_ma20=_bool_q(query, "above_ma20"),
            exclude_st=_bool_q(query, "exclude_st"),
            exclude_bse=_bool_q(query, "exclude_bse"),
            exclude_event_risk=_bool_q(query, "exclude_event_risk"),
            enrich_bars=_bool_q(query, "enrich_bars"),
            feed=feed,
        )
    if path == "/api/v2/account" and method == "GET":
        return quant_auto.get_manual_performance(db, feed=feed, maintain=query.get("view") != "history")
    if path == "/api/v2/account/import" and method == "POST":
        return workbench_v2.import_broker_positions(
            db, body, feed=feed, actor=(user["id"] if user is not None else "local") if external else None,
        )
    if path == "/api/v2/account/adjust-position" and method == "POST":
        try:
            return workbench_v2.adjust_position_manual(db, body, feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/price-alerts" and method == "GET":
        return {"items": workbench_v2.list_price_alerts(db, code=query.get("code") or None, feed=feed)}
    if path == "/api/v2/price-alerts" and method == "POST":
        return workbench_v2.create_price_alert(db, body, feed=feed, owner=action_center.workspace(db,user))
    if path == "/api/v2/price-alerts" and method == "DELETE":
        raw_aid = query.get("id", "")
        if not raw_aid.isdigit():
            raise ValueError("请提供有效的提醒编号")
        aid = int(raw_aid)
        if aid <= 0 or aid > 2**62:
            raise ValueError("请提供有效的提醒编号")
        try:
            return workbench_v2.delete_price_alert(db, aid, feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/analytics" and method == "GET":
        return workbench_v2.get_trading_analytics(db, feed=feed)
    if path == "/api/v2/orders" and method == "GET":
        raw_id = query.get("order_id", "")
        if len(raw_id) > 19 or not raw_id.isascii() or not raw_id.isdigit():
            raise ValueError("请提供有效的委托编号")
        order_id = int(raw_id)
        if not 0 < order_id < 2**63:
            raise ValueError("请提供有效的委托编号")
        order = workbench_v2.get_paper_order(db, order_id, feed=feed)
        if order is None:
            raise app.NotFound(f"未找到订单 #{order_id}")
        return {"order": order}
    if path == "/api/v2/orders" and method == "POST":
        return workbench_v2.submit_order(db, body, feed=feed)
    if path == "/api/v2/orders/preview" and method == "POST":
        return workbench_v2.preview_order_impact(db, body, feed=feed)
    if path == "/api/v2/orders/cancel" and method == "POST":
        raw_id = body.get("order_id")
        if type(raw_id) is not int or raw_id <= 0:
            raise ValueError("请提供有效的委托编号")
        try:
            return workbench_v2.cancel_order(db, raw_id, feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/conditional-orders" and method == "GET":
        return {"items": workbench_v2.list_conditional_orders(db, status_filter=query.get("status", "all"))}
    if path == "/api/v2/conditional-orders" and method == "POST":
        return workbench_v2.create_conditional_order(db, body, feed=feed)
    if path == "/api/v2/conditional-orders/cancel" and method == "POST":
        raw_cid = body.get("cond_id", body.get("id"))
        if type(raw_cid) is not int or raw_cid <= 0:
            raise ValueError("请提供有效的条件单编号")
        try:
            return workbench_v2.cancel_conditional_order(
                db,
                raw_cid,
                cancel_oco_group=bool(body.get("cancel_oco_group")),
                feed=feed,
            )
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/alerts/settings" and method == "GET":
        return workbench_v2.get_alert_settings(db, feed=feed)
    if path == "/api/v2/alerts/settings" and method == "POST":
        return workbench_v2.save_alert_settings(db, body, feed=feed)
    if path == "/api/v2/alerts/ack" and method == "POST":
        return workbench_v2.acknowledge_alert(db, body, feed=feed)
    if path == "/api/v2/alerts/test" and method == "POST":
        return workbench_v2.send_test_alert(db, body, feed=feed)
    if path == "/api/v2/account/reset" and method == "POST":
        return workbench_v2.reset_account(
            db, initial_cash=body.get("initial_cash", workbench_v2.DEFAULT_INITIAL_CASH), feed=feed,
            actor=(user["id"] if user is not None else "local") if external else None, confirmation=body,
        )
    if path == "/api/v2/review" and method == "GET":
        return workbench_v2.get_daily_review(
            db,
            mode=query.get("mode", "swing"),
            date_str=query.get("date") or None,
            user=user,
            feed=feed,
        )
    if path == "/api/v2/candidates/closing" and method == "GET":
        return workbench_v2.get_closing_candidates_report(
            db,
            date_str=query.get("date") or None,
            mode=query.get("mode", "swing"),
            code=query.get("code") or query.get("stock") or None,
            auto_freeze=False,
            feed=feed,
        )
    if path == "/api/v2/candidates/freeze" and method == "POST":
        raw_top = body.get("top_n", 8)
        if isinstance(raw_top, bool) or type(raw_top) is not int:
            raise ValueError("top_n 须为正整数")
        prov = str(body.get("provenance") or "live_frozen").strip().lower()
        if prov == "backfill":
            raw_dates = body.get("snapshot_dates")
            if isinstance(raw_dates, list):
                dates_in = [str(x) for x in raw_dates]
            elif body.get("snapshot_date"):
                dates_in = [str(body["snapshot_date"])]
            else:
                raise ValueError("历史回填请指定 snapshot_date 或 snapshot_dates")
            bf_res = workbench_v2.backfill_closing_candidates(
                db,
                dates_in,
                mode=str(body.get("mode") or "swing"),
                pool=str(body.get("pool") or "hs300"),
                top_n=raw_top,
                feed=feed,
            )
            return bf_res
        items = workbench_v2.freeze_closing_candidates(
            db,
            mode=str(body.get("mode") or "swing"),
            pool=str(body.get("pool") or "hs300"),
            top_n=raw_top,
            snapshot_date=body.get("snapshot_date"),
            provenance="live_frozen",
            feed=feed,
        )
        return {"ok": True, "provenance": "live_frozen", "items": items}
    if path == "/api/v2/candidates/backfill" and method == "POST":
        raw_top = body.get("top_n", 8)
        if isinstance(raw_top, bool) or type(raw_top) is not int:
            raise ValueError("top_n 须为正整数")
        raw_dates = body.get("snapshot_dates")
        if isinstance(raw_dates, list):
            dates_in = [str(x) for x in raw_dates]
        elif body.get("snapshot_date"):
            dates_in = [str(body["snapshot_date"])]
        else:
            raise ValueError("历史回填请指定 snapshot_date 或 snapshot_dates")
        return workbench_v2.backfill_closing_candidates(
            db,
            dates_in,
            mode=str(body.get("mode") or "swing"),
            pool=str(body.get("pool") or "hs300"),
            top_n=raw_top,
            feed=feed,
        )
    if path == "/api/v2/candidates/stance" and method == "POST":
        try:
            return workbench_v2.set_candidate_stance(db, body, feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/candidates/scorecard" and method == "GET":
        return workbench_v2.get_candidate_maturity_scorecard(
            db,
            mode=query.get("mode", "swing"),
            cutoff_date=query.get("date") or query.get("cutoff_date") or None,
            benchmark_code=query.get("benchmark") or None,
            feed=feed,
        )
    if path == "/api/v2/plans" and method == "POST":
        return workbench_v2.save_trade_plan(db, body, feed=feed, owner=action_center.workspace(db,user))
    if path == "/api/v2/plans" and method == "DELETE":
        raw_id = query.get("id", "")
        if not raw_id.isdigit():
            raise ValueError("请提供有效的计划编号")
        return workbench_v2.delete_trade_plan(db, int(raw_id), feed=feed, owner=action_center.workspace(db,user))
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
            user=user,
            feed=feed,
        )
    if path == "/api/v2/ai/review" and method == "POST":
        return workbench_v2.generate_review_ai(db, mode=body.get("mode", "swing"),
                                              force=bool(body.get("force")), user=user, feed=feed)
    if path == "/api/v2/ai/chat" and method == "POST":
        return workbench_v2.chat_stock_ai(db, body, user=user, feed=feed)
    if path == "/api/v2/quant/tonight" and method == "GET":
        import selection_lab
        return selection_lab.tonight(db, workbench_v2._now_iso(feed),
                                     owner=action_center.workspace(db, user))
    if path == "/api/v2/quant/selection" and method == "POST":
        import selection_lab
        return selection_lab.compare(db, body, feed)
    if path == "/api/v2/quant/overview" and method == "GET":
        return quant_auto.get_quant_overview(db, feed=feed)
    if path == "/api/v2/quant/backtest" and method == "POST":
        raw_lb = body.get("lookback_days")
        if raw_lb is not None and (type(raw_lb) is not int or raw_lb < 40):
            raise ValueError("回测区间 lookback_days 须为不小于 40 的整数")
        raw_end = body.get("end_date", body.get("as_of"))
        return quant_auto.run_portfolio_backtest(
            db,
            string_field(body, "strategy_id"),
            pool=body.get("pool"),
            params=body.get("params"),
            initial_cash=body.get("initial_cash", workbench_v2.DEFAULT_INITIAL_CASH),
            universe_mode=body.get("universe_mode"),
            lookback_days=raw_lb,
            end_date=str(raw_end) if raw_end not in (None, "") else None,
            feed=feed,
        )
    if path == "/api/v2/quant/bots" and method == "GET":
        raw_id = query.get("id", "")
        if not raw_id.isdigit():
            raise ValueError("请提供有效的策略舱编号")
        try:
            return quant_auto.get_bot_detail(db, int(raw_id), feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
    if path == "/api/v2/quant/bots" and method == "POST":
        return quant_auto.create_bot(db, body, feed=feed)
    if path == "/api/v2/quant/bots/action" and method == "POST":
        action = string_field(body, "action")
        if action == "sync_all":
            synced = quant_auto.sync_all_active_bots_for_db(db, feed=feed)
            return dict(quant_auto.get_quant_overview(db, feed=feed), synced_count=synced)
        raw_id = body.get("bot_id")
        if type(raw_id) is not int or raw_id <= 0:
            raise ValueError("请提供有效的策略舱编号")
        try:
            if action == 'restart':
                return quant_auto.restart_bot(db, raw_id, feed=feed)
            if action == 'cancel_signals':
                return quant_auto.update_bot_status(db, raw_id, action, feed=feed)
            if action == "sync":
                return quant_auto.sync_bot(db, raw_id, force_rebalance=False, feed=feed)
            if action == "rebalance":
                return quant_auto.sync_bot(db, raw_id, force_rebalance=True, feed=feed)
            if action == "pause":
                return quant_auto.update_bot_status(db, raw_id, "paused", feed=feed)
            if action == "resume":
                return quant_auto.update_bot_status(db, raw_id, "active", feed=feed)
            if action == "delete":
                return quant_auto.delete_bot(db, raw_id, feed=feed)
        except KeyError as exc:
            raise app.NotFound(str(exc)) from exc
        raise ValueError("action 仅支持 sync / rebalance / pause / resume / delete / restart / cancel_signals / sync_all")
    if path == "/api/v2/quant/copy-order/preview" and method == "POST":
        return quant_auto.preview_copy_signal_to_manual(
            db, body, feed=feed, owner=action_center.workspace(db, user)
        )
    if path == "/api/v2/quant/copy-order" and method == "POST":
        return quant_auto.copy_signal_to_manual(
            db, body, feed=feed, owner=action_center.workspace(db, user)
        )
    raise app.NotFound("没有这个 v2 接口")


def dispatch(db, method, path, query, body, *, model=None, user=None, feed=None, external=False):
    if path.startswith("/api/v2/"):
        return _dispatch_v2(db, method, path, query, body, model=model, user=user, feed=feed, external=external)
    if path == "/api/status" and method == "GET":
        cfg_info = llm_provider.public_config(llm_provider.db_config_path(db), cli_model=model)
        return dict(app.status(db), assistant_mode=cfg_info["active_mode"], active_provider_id=cfg_info["active_id"])
    if path == "/api/llm-config" and method == "GET":
        cfg = llm_provider.public_config(llm_provider.db_config_path(db), cli_model=model)
        ai_quota = auth_service.get_user_ai_quota(db, int(user["id"])) if user is not None else None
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
                "ai_quota": ai_quota,
                "privacy_note": "当前研究助手模型由管理员统一维护；问答时仅发送当前问题与工具只读摘要。",
            }
        return dict(cfg, can_manage=True, ai_quota=ai_quota)
    if path == "/api/llm-config/providers" and method == "POST":
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        if cfg_path is None:
            raise ValueError("内存数据库不支持持久化模型配置")
        res = dict(llm_provider.upsert_provider(cfg_path, body, cli_model=model), can_manage=True)
        _invalidate_llm_summary_cache()
        return res
    if path == "/api/llm-config/active" and method == "POST":
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        if cfg_path is None:
            raise ValueError("内存数据库不支持持久化模型配置")
        raw_id = body.get("id")
        if raw_id is not None and (not isinstance(raw_id, str) or not raw_id.strip()):
            raise ValueError("请提供有效的模型配置标识，或传 null 切回内置离线研究工具")
        pid = raw_id.strip().lower() if isinstance(raw_id, str) else None
        res = dict(llm_provider.set_active_provider(cfg_path, pid, cli_model=model), can_manage=True)
        _invalidate_llm_summary_cache()
        return res
    if path == "/api/llm-config/test" and method == "POST":
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        test_cfg = llm_provider.resolve_test_config(cfg_path, body)
        return llm_provider.build_adapter(test_cfg).test_connection()
    if method == "DELETE" and _RE_LLM_PROVIDER_DEL.fullmatch(path):
        _require_admin(user)
        cfg_path = llm_provider.db_config_path(db)
        if cfg_path is None:
            raise ValueError("内存数据库不支持持久化模型配置")
        pid = path.rsplit("/", 1)[1]
        try:
            res = dict(llm_provider.delete_provider(cfg_path, pid, cli_model=model), can_manage=True)
            _invalidate_llm_summary_cache()
            return res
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
    if method == "POST" and _RE_DECISION_ACK.fullmatch(path):
        with app.transaction(db):
            return app.ack_decision_note(db, int(path.split("/")[3]))
    if method == "DELETE" and _RE_WATCHLIST_DEL.fullmatch(path):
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
    if method == "POST" and _RE_ORDER_CANCEL.fullmatch(path):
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
            return local_planner.model_answer(
                db, model, report, term, question, body.get("code"), body.get("context"), user=user
            )
        active_provider = llm_provider.get_active_provider(llm_provider.db_config_path(db))
        if active_provider is not None:
            return local_planner.provider_answer(
                db, active_provider, report, term, question, body.get("code"), body.get("context"), user=user
            )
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


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """限制 HTTP 并发处理线程数并扩大监听队列，防止高并发慢请求耗尽线程与 PostgreSQL 连接池。"""

    request_queue_size = 128

    def __init__(self, server_address, RequestHandlerClass, *, max_workers: int = 48):
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="guanshi-http")
        self._worker = threading.local()
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        accepted = time.perf_counter()

        def run_connection():
            self._worker.queue_ms = round((time.perf_counter() - accepted) * 1000)
            self.process_request_thread(request, client_address)

        self._executor.submit(run_connection)

    def take_queue_ms(self) -> int:
        # 同一连接上的后续请求不经过线程池排队，不能把空闲时间算进去。
        elapsed = self._worker.queue_ms
        self._worker.queue_ms = 0
        return elapsed

    def server_close(self):
        try:
            super().server_close()
        finally:
            self._executor.shutdown(wait=False, cancel_futures=False)


def serve(path, port, model=None, *, host="127.0.0.1", public_origin=None, schedule_enabled=True, hithink=None):
    if hithink:
        hithink.check_server(path, host, public_origin, schedule_enabled)

    def local_reader(user):
        return hithink is not None and hithink.can_read(user)

    parsed_origin = parse_public_origin(public_origin)
    if hithink and hithink.shared:
        hithink.prepare()
    rate_limiter = auth_service.RateLimiter(max_attempts=10, window_seconds=300)
    alert_test_limiter = auth_service.RateLimiter(max_attempts=6, window_seconds=60)
    # 反向代理公开部署（public_origin 非空）强制开启全站鉴权，杜绝空库或未设环境变量时 fail-open 匿名管理员。
    session_cache = _SessionAuthCache(ttl_seconds=5.0, force_auth_required=parsed_origin is not None)
    host_origin_cache: dict[int, dict[str, set[str]]] = {}
    log = logging.getLogger("guanshi.http")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True
        timeout = 15

        def log_request(self, code="-", size="-"):
            if getattr(self, "path", "").startswith("/api/"):
                self.log_message('"%s %s %s" %s %s', self.command, self.path.partition("?")[0],
                                 self.request_version, code, size)
            else:
                super().log_request(code, size)

        def _allowed_map(self) -> dict[str, set[str]]:
            srv_port = self.server.server_port
            cached_map = host_origin_cache.get(srv_port)
            if cached_map is None:
                cached_map = allowed_host_origins(srv_port, public_origin)
                host_origin_cache[srv_port] = cached_map
            return cached_map

        def _client_ip(self):
            peer = self.client_address[0] if self.client_address else "unknown"
            if _is_trusted_proxy_peer(peer, allow_private_bridge=parsed_origin is not None):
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

        def reply(self, status, content, mime, *, download=None, extra_headers=None, cache_control="no-store"):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            if extra_headers:
                for k, v in extra_headers:
                    self.send_header(k, v)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def serve_asset(self, filename: str) -> None:
            raw_bytes, gzipped_bytes, etag = _get_static_asset(filename)
            # 含会话态的入口 HTML 必须禁止浏览器缓存与 bfcache 留存，防止退出登录后按后退泄露页面快照。
            no_store_html = filename in {"live.html", "auth.html"}
            cache_ctrl = "no-store" if no_store_html else "no-cache"
            if _etag_matches(self.headers.get("If-None-Match"), etag):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache_ctrl)
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                return
            use_gzip = _accepts_gzip(self.headers.get("Accept-Encoding"))
            payload = gzipped_bytes if use_gzip else raw_bytes
            extra = [("ETag", etag), ("Vary", "Accept-Encoding")]
            if use_gzip:
                extra.append(("Content-Encoding", "gzip"))
            self.reply(
                200,
                payload,
                MIME[filename.rsplit(".", 1)[1]],
                cache_control=cache_ctrl,
                extra_headers=extra,
            )

        def redirect(self, location):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def as_json(self, status, data, *, extra_headers=None, timings=None):
            if timings is not None:
                encode_started = time.perf_counter()
            raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
            hdrs = list(extra_headers) if extra_headers is not None else []
            if len(raw) >= GZIP_MIN_BYTES:
                hdrs.append(("Vary", "Accept-Encoding"))
                if _accepts_gzip(self.headers.get("Accept-Encoding")):
                    # 日 K 和选股行有大量重复字段。只对四个首屏读取提高压缩率。
                    level = 5 if timings is not None else 1
                    if hasattr(zlib, "ZLIB_RUNTIME_VERSION") and tuple(int(x) for x in os.sys.version_info[:2]) >= (3, 11):
                        raw = zlib.compress(raw, level=level, wbits=31)
                    else:
                        c_obj = zlib.compressobj(level, zlib.DEFLATED, 31)
                        raw = c_obj.compress(raw) + c_obj.flush()
                    hdrs.append(("Content-Encoding", "gzip"))
            if timings is not None:
                # 仅成功的工作台读取返回整数毫秒，不带身份、证券、查询参数或数据源。
                queue_ms, db_started, auth_started, app_started = timings
                db_ms = round((auth_started - db_started) * 1000)
                auth_ms = round((app_started - auth_started) * 1000)
                app_ms = round((encode_started - app_started) * 1000)
                encode_ms = round((time.perf_counter() - encode_started) * 1000)
                hdrs.append(("Server-Timing", f"app;dur={app_ms}, encode;dur={encode_ms}, "
                             f"queue;dur={queue_ms}, db;dur={db_ms}, auth;dur={auth_ms}"))
            self.reply(
                status,
                raw,
                "application/json; charset=utf-8",
                extra_headers=hdrs,
            )

        def _handle_auth_api(self, db, url_path, body):
            cookie = self.headers.get("Cookie")
            if url_path == "/api/auth/session" and self.command == "GET":
                resolved = session_cache.resolve_get(cookie)
                if resolved is not None:
                    active, session_user = resolved
                else:
                    active, session_user = session_cache.query_and_store(db, cookie)
                settings = session_cache.get_settings(db)
                if session_user is not None:
                    self.as_json(
                        200,
                        {
                            "authenticated": True,
                            "auth_required": active,
                            **({"hithink_local": True} if local_reader(session_user) else {}),
                            "registration_open": settings["registration_open"],
                            "onboarding": auth_service.onboarding_progress(db, session_user["id"]),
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
                        **({"hithink_local": True} if not active and local_reader(None) else {}),
                        "registration_open": settings["registration_open"],
                        "user": None,
                    },
                )
                return

            if url_path == "/api/auth/login" and self.command == "POST":
                ip = self._client_ip()
                raw_email = body.get("email")
                email_key = raw_email.strip().lower()[:120] if isinstance(raw_email, str) else ""
                ip_bucket = f"login_ip:{ip}"
                acct_bucket = f"login_acct:{ip}:{email_key}"
                # IP 维度的总失败桶永不因登录自身账号而清空，阻断「错 9 次后登自己重置」撞库绕过。
                rate_limiter.check_allowed(ip_bucket, max_attempts=25)
                rate_limiter.check_allowed(acct_bucket, max_attempts=10)
                try:
                    user = auth_service.authenticate_password(
                        db, email=raw_email, password=body.get("password")
                    )
                except auth_service.AuthenticationError:
                    rate_limiter.record_failure(ip_bucket)
                    rate_limiter.record_failure(acct_bucket)
                    raise
                rate_limiter.reset(acct_bucket)
                token, meta = auth_service.create_session(
                    db, user["id"], user_agent=self.headers.get("User-Agent", "")
                )
                session_cache.invalidate()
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
                reg_bucket = f"register_ip:{ip}"
                rate_limiter.check_allowed(reg_bucket, max_attempts=10)
                try:
                    user = auth_service.register_user(
                        db,
                        email=body.get("email"),
                        display_name=body.get("display_name"),
                        password=body.get("password"),
                        invite_code=body.get("invite_code"),
                    )
                except (PermissionError, ValueError):
                    rate_limiter.record_failure(reg_bucket)
                    raise
                token, meta = auth_service.create_session(
                    db, user["id"], user_agent=self.headers.get("User-Agent", "")
                )
                session_cache.invalidate()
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

            if url_path == "/api/auth/onboarding" and self.command == "POST":
                session_user = auth_service.authenticate_cookie(db, cookie)
                if session_user is None:
                    raise auth_service.AuthenticationError("请先登录观市账户")
                self._verify_csrf(session_user)
                self.as_json(200, auth_service.update_onboarding(db, session_user["id"], body))
                return

            if url_path == "/api/auth/logout" and self.command == "POST":
                session_user = auth_service.authenticate_cookie(db, cookie)
                if session_user is not None:
                    self._verify_csrf(session_user)
                    auth_service.revoke_session(db, cookie)
                session_cache.invalidate()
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
                raw_disable_global = body.get("disable_global_invite", False)
                if type(raw_disable_global) is not bool:
                    raise ValueError("disable_global_invite 须为布尔值")
                raw_mode = body.get("registration_mode")
                updated = auth_service.admin_update(
                    db,
                    registration_mode=raw_mode,
                    rotate_invite=raw_rotate,
                    disable_global_invite=raw_disable_global,
                )
                session_cache.invalidate()
                self.as_json(200, updated)
                return

            if url_path == "/api/auth/admin/user-quota" and self.command == "POST":
                session_user = auth_service.authenticate_cookie(db, cookie)
                if session_user is None:
                    raise auth_service.AuthenticationError("请先登录观市账户")
                self._verify_csrf(session_user)
                if session_user["role"] != "admin":
                    raise PermissionError("仅管理员可调整成员 AI 配额与权限")
                try:
                    updated = auth_service.admin_update_user_quota(
                        db,
                        user_id=body.get("user_id"),
                        ai_quota_usd=body.get("ai_quota_usd"),
                        ai_enabled=body.get("ai_enabled"),
                        reset_spent=body.get("reset_spent", False),
                    )
                except KeyError as exc:
                    raise app.NotFound(str(exc)) from exc
                session_cache.invalidate()
                self.as_json(200, updated)
                return

            if url_path == "/api/auth/admin/invites" and self.command == "POST":
                session_user = auth_service.authenticate_cookie(db, cookie)
                if session_user is None:
                    raise auth_service.AuthenticationError("请先登录观市账户")
                self._verify_csrf(session_user)
                if session_user["role"] != "admin":
                    raise PermissionError("仅管理员可管理成员邀请码")
                action = body.get("action")
                if action == "create":
                    created, overview = auth_service.create_invite_codes(
                        db,
                        count=body.get("count", 1),
                        max_uses=body.get("max_uses", 1),
                        quota_usd=body.get("quota_usd", auth_service.DEFAULT_AI_QUOTA_USD),
                        label=body.get("label", ""),
                    )
                    session_cache.invalidate()
                    self.as_json(200, dict(overview, created_codes=created))
                    return
                if action == "revoke":
                    try:
                        overview = auth_service.revoke_invite_code(db, body.get("id"))
                    except KeyError as exc:
                        raise app.NotFound(str(exc)) from exc
                    session_cache.invalidate()
                    self.as_json(200, overview)
                    return
                raise ValueError("action 仅支持 create 或 revoke")

            raise app.NotFound("没有这个接口")

        def handle_request(self):
            queue_ms = self.server.take_queue_ms()
            url = urlsplit(self.path)
            req_host = self.headers.get("Host", "").strip().lower()
            allowed_map = self._allowed_map()
            body_consumed = self.command != "POST"
            # 非 POST 请求若异常携带请求体或分块头，关闭 keep-alive 防止 HTTP/1.1 管线脱同步。
            if self.command != "POST" and (
                self.headers.get("Content-Length") not in (None, "0")
                or self.headers.get("Transfer-Encoding") is not None
            ):
                self.close_connection = True
            if req_host not in allowed_map:
                if not body_consumed:
                    self.close_connection = True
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
                cookie_hdr = self.headers.get("Cookie")
                resolved_dl = session_cache.resolve_get(cookie_hdr)
                if resolved_dl is not None:
                    active_dl, user_dl = resolved_dl
                else:
                    with closing(app.connect(path)) as db:
                        active_dl, user_dl = session_cache.query_and_store(db, cookie_hdr)
                if active_dl and user_dl is None:
                    self.redirect("/auth.html")
                    return
                filename = url.path[1:]
                target_file = app.ROOT / filename
                if not target_file.is_file():
                    self.as_json(404, {"error": "文件不存在"})
                    return
                raw = target_file.read_bytes()
                self.reply(200, raw, "application/octet-stream", download=filename)
                return
            if not url.path.startswith("/api/"):
                filename = "live.html" if url.path == "/" else url.path.lstrip("/")
                if self.command != "GET" or filename not in ASSETS:
                    if not body_consumed:
                        self.close_connection = True
                    self.as_json(404, {"error":"页面不存在"})
                    return
                if filename in {"live.html", "auth.html"}:
                    cookie_hdr = self.headers.get("Cookie")
                    resolved_page = session_cache.resolve_get(cookie_hdr)
                    if resolved_page is not None:
                        active, sess_u = resolved_page
                        signed_in = sess_u is not None
                    else:
                        with closing(app.connect(path)) as db:
                            active, sess_u = session_cache.query_and_store(db, cookie_hdr)
                            signed_in = sess_u is not None
                    if filename == "live.html" and active and not signed_in:
                        if url.query:
                            next_target = quote(f"/live.html?{url.query}", safe="")
                            self.redirect(f"/auth.html?next={next_target}")
                        else:
                            self.redirect("/auth.html")
                        return
                    if filename == "auth.html" and signed_in:
                        self.redirect("/live.html")
                        return
                self.serve_asset(filename)
                return
            body = {}
            session_user = None
            try:
                if self.command in {"POST","DELETE"}:
                    origin = self.headers.get("Origin")
                    if origin is not None and origin.strip().lower() not in allowed_map[req_host]:
                        if not body_consumed:
                            self.close_connection = True
                        self.as_json(403, {"error":"请求来源与工作台不一致"})
                        return
                    if self.command == "POST":
                        if self.headers.get("Transfer-Encoding") is not None:
                            self.close_connection = True
                            raise ValueError("不支持分块传输请求体")
                        if self.headers.get_content_type() != "application/json":
                            raise ValueError("提交内容须为 JSON")
                        size = int(self.headers.get("Content-Length", "0"))
                        max_bytes = {
                            "/api/model": 512_000,
                            "/api/pools": 512_000,
                            "/api/research/model": 4_000_000,
                            "/api/v2/ai/chat": 32_768,
                            "/api/v2/account/import": 655_360,
                            "/api/v2/personal/preview": 655_360,
                            "/api/v2/personal/confirm": 655_360,
                        }.get(url.path, 8192)
                        if not 0 < size <= max_bytes:
                            raise ValueError("提交内容长度无效")
                        raw_body = self.rfile.read(size)
                        body_consumed = True
                        body = json.loads(raw_body, parse_constant=_reject_nonfinite_json)
                        if not isinstance(body, dict):
                            raise ValueError("提交内容应为 JSON 对象")
                query = {k: v[-1] for k,v in parse_qs(url.query).items()}
                timed = self.command == "GET" and url.path in _TIMED_READS
                db_started = time.perf_counter() if timed else None
                with closing(app.connect(path)) as db:
                    auth_started = time.perf_counter() if timed else None
                    if url.path.startswith("/api/auth/"):
                        self._handle_auth_api(db, url.path, body)
                        return
                    cookie_hdr = self.headers.get("Cookie")
                    if self.command == "GET":
                        resolved_api = session_cache.resolve_get(cookie_hdr)
                        if resolved_api is not None:
                            active, session_user = resolved_api
                        else:
                            active, session_user = session_cache.query_and_store(db, cookie_hdr)
                    else:
                        active, session_user = session_cache.query_and_store(db, cookie_hdr)
                    if active:
                        if session_user is None:
                            raise auth_service.AuthenticationError("请先登录观市账户")
                        if self.command in {"POST", "DELETE"}:
                            self._verify_csrf(session_user)
                    alert_detached_schema: str | None = None
                    run_detached_alert_test = False
                    if session_user is not None and db_backend.is_postgres_conn(db):
                        schema_name = session_user.get("schema_name")
                        if not schema_name:
                            raise db_backend.TenantWorkspaceError("用户独立工作空间尚未就绪，请联系管理员")
                        db.set_search_path(schema_name, "public")
                        if db.current_schema != schema_name:
                            raise db_backend.TenantWorkspaceError("用户独立工作空间尚未初始化，请联系管理员")
                        alert_detached_schema = schema_name
                    if url.path == "/api/v2/hithink/brief" and self.command == "GET":
                        if not local_reader(session_user):
                            self.as_json(404, {"error": "未启用盘后资料"})
                            return
                        try:
                            is_admin = session_user is None or session_user.get("role") == "admin"
                            brief = hithink.brief(db, include_index=is_admin)
                        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error, db_backend.psycopg.Error) as exc:
                            log.warning("个人资料暂不可读 %s", type(exc).__name__)
                            self.as_json(503, {"error": "盘后资料暂不可读，请检查观测库"})
                            return
                        brief["owner"] = session_user["id"] if session_user else None
                        self.as_json(200, brief)
                        return
                    if url.path == "/api/v2/alerts/test" and self.command == "POST":
                        uid_tag = int(session_user["id"]) if session_user is not None else "anon"
                        alert_bucket = f"alert_test:{self._client_ip()}:{uid_tag}"
                        alert_test_limiter.check_allowed(alert_bucket, max_attempts=6)
                        alert_test_limiter.record_failure(alert_bucket)
                        if str(path) != ":memory:":
                            run_detached_alert_test = True
                    timings = (queue_ms, db_started, auth_started, time.perf_counter()) if timed else None
                    scan_request = None
                    if self.command == "GET" and url.path == "/api/v2/screener" and "scan_id" in query:
                        # 先在当前账户中核对所有者，释放连接后再执行慢行情请求。
                        scan_request = _screen_request(db, query, session_user)
                    elif not run_detached_alert_test:
                        data = dispatch(db, self.command, url.path, query, body, model=model, user=session_user, external=True)
                        if url.path == "/api/v2/patrol/health" and self.command == "GET" and local_reader(session_user):
                            try:
                                data["hithink"] = hithink.patrol(db)
                            except (ValueError,OSError,sqlite3.Error,db_backend.psycopg.Error) as exc:
                                log.warning("盘后资料状态不可读 %s",type(exc).__name__)
                                data["hithink"] = dict(status="unknown",note="暂时无法读取采集状态")
                if scan_request is not None:
                    data = workbench_v2.resume_screen(*scan_request, market_feed.default_feed())
                if run_detached_alert_test:
                    data = workbench_v2.send_test_alert_detached(
                        path, body, schema_name=alert_detached_schema
                    )
                if url.path == "/api/research/model-bundle":
                    self.reply(200, data, "application/zip", download="guanshi-research-model.zip")
                elif isinstance(data, bytes):
                    self.reply(200, data, "text/csv; charset=utf-8", download="guanshi-training.csv" if url.path == "/api/training" else "guanshi-prices.csv")
                else:
                    if isinstance(data, dict):
                        gaps = _market_gaps(url.path, data)
                        if gaps:
                            log.warning("market_partial path=%s missing=%s", url.path, ",".join(gaps))
                    self.as_json(200, data, timings=timings)
            except (auth_service.RateLimitError, auth_service.QuotaExceededError) as exc:
                if not body_consumed:
                    self.close_connection = True
                err_payload: dict[str, object] = {"error": str(exc)}
                if isinstance(exc, auth_service.QuotaExceededError) and session_user is not None:
                    try:
                        with closing(app.connect(path)) as qdb:
                            err_payload["ai_quota"] = auth_service.get_user_ai_quota(qdb, int(session_user["id"]))
                    except db_backend.OperationalError:
                        pass
                self.as_json(429, err_payload)
            except auth_service.AuthenticationError as exc:
                if not body_consumed:
                    self.close_connection = True
                self.as_json(401, {"error": str(exc)})
            except PermissionError as exc:
                if not body_consumed:
                    self.close_connection = True
                err_payload = {"error": str(exc)}
                if url.path.startswith("/api/v2/ai/") and session_user is not None:
                    try:
                        with closing(app.connect(path)) as qdb:
                            err_payload["ai_quota"] = auth_service.get_user_ai_quota(qdb, int(session_user["id"]))
                    except db_backend.OperationalError:
                        pass
                self.as_json(403, err_payload)
            except app.NotFound as exc:
                if not body_consumed:
                    self.close_connection = True
                self.as_json(404, {"error": str(exc)})
            except db_backend.IntegrityError as exc:
                if not body_consumed:
                    self.close_connection = True
                self.as_json(409, {"error": str(exc) or "数据状态冲突，请刷新后重试"})
            except (local_planner.LocalModelError, llm_provider.ProviderError, market_feed.MarketDataError, db_backend.TenantWorkspaceError) as exc:
                if not body_consumed:
                    self.close_connection = True
                if isinstance(exc, market_feed.MarketDataError):
                    log.warning("market_unavailable path=%s", url.path)
                if isinstance(exc, llm_provider.ProviderError) and session_user is not None and session_user["role"] != "admin":
                    log.warning("外部 AI 服务错误 (%s): %s", url.path, exc)
                    self.as_json(503, {"error": exc.public_message})
                else:
                    self.as_json(503, {"error": str(exc)})
            except screener.ScanExpired:
                # 交互榜可恢复状态。过期与不属于当前账号的标识返回相同响应。
                self.as_json(200, {"scan_expired": True})
            except quant_auto.CopyOrderStaleError as exc:
                if not body_consumed:
                    self.close_connection = True
                self.as_json(400, {"error": str(exc), "reason_code": exc.reason_code})
            except ValueError as exc:
                if not body_consumed:
                    self.close_connection = True
                self.as_json(400, {"error": str(exc)})
            except db_backend.OperationalError:
                if not body_consumed:
                    self.close_connection = True
                self.log_error("数据库操作失败")
                self.as_json(503, {"error": "归档暂时不可用，请稍后重试"})
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        do_GET = handle_request
        do_POST = handle_request
        do_DELETE = handle_request

    with _BoundedThreadingHTTPServer((host, port), Handler) as server:
        server.block_on_close = False
        bg_stop = threading.Event()
        bg_threads: list[threading.Thread] = []
        main_thread = threading.current_thread() is threading.main_thread()
        if main_thread:
            def _graceful_stop(_signum, _frame):
                bg_stop.set()
                threading.Thread(target=server.shutdown, daemon=True).start()
            signal.signal(signal.SIGTERM, _graceful_stop)
            signal.signal(signal.SIGINT, _graceful_stop)
        if main_thread and schedule_enabled:
            if parsed_origin is not None:
                market_feed.default_feed().warm_background()

            def _quant_bg_worker() -> None:
                import briefings
                # 公开部署启动后预热 7 套策略体检卡缓存；交易日盘中每 3 分钟自动巡检挂单/条件单/OCO 并推送提醒，收盘后自动记录日终净值与推进量化策略舱。
                if parsed_origin is not None:
                    try:
                        with closing(app.connect(path)) as warm_db:
                            quant_auto._strategy_showcase_metrics(warm_db, feed=market_feed.default_feed())
                    except (*db_backend.OperationalError, market_feed.MarketDataError, ValueError) as exc:
                        log.warning("启动预热量化策略体检缓存失败：%s", exc)
                last_patrol_m = 0.0
                last_eod_day = ""
                last_auto_day = last_selection_day = ""
                last_selection_try = -9999.0
                last_eod_try_m = -9999.0
                last_auto_try_m = -9999.0
                while not bg_stop.wait(60.0):
                    now_cn = app.now()
                    if now_cn.weekday() >= 5:
                        continue
                    day_str = now_cn.strftime("%Y-%m-%d")
                    hm = (now_cn.hour, now_cn.minute)
                    now_m = time.monotonic()
                    in_session = ((9, 28) <= hm <= (11, 32)) or ((12, 58) <= hm <= (15, 6))
                    if in_session and (now_m - last_patrol_m) >= 180.0:
                        try:
                            workbench_v2.run_scheduled_patrol_all_users(path)
                            last_patrol_m = now_m
                        except (*db_backend.OperationalError, market_feed.MarketDataError, ValueError, RuntimeError):
                            log.exception("盘中模拟挂单与条件单巡检异常，将在下个周期重试")
                    if (15, 5) <= hm < (17, 0) and last_eod_day != day_str and (now_m - last_eod_try_m) >= 600.0:
                        last_eod_try_m = now_m
                        try:
                            p_stats = workbench_v2.run_scheduled_patrol_all_users(path, snapshot_eod=True)
                            if p_stats["failed"] == 0:
                                last_eod_day = day_str
                        except (*db_backend.OperationalError, market_feed.MarketDataError, ValueError, RuntimeError):
                            log.exception("15:05 模拟账户收盘巡检与日终净值固化异常，将在下个周期重试")
                    if (15, 10) <= hm < (17, 0) and last_auto_day != day_str and (now_m - last_auto_try_m) >= 600.0:
                        last_auto_try_m = now_m
                        try:
                            stats = quant_auto.run_scheduled_sync_all_users(path)
                            if stats["failed"] == 0:
                                last_auto_day = day_str
                        except (*db_backend.OperationalError, market_feed.MarketDataError, ValueError, RuntimeError):
                            log.exception("15:10 自动量化模拟盘同步异常，将在下个周期重试")
                    if hm >= (20, 30) and last_selection_day != day_str and now_m - last_selection_try >= 600:
                        last_selection_try = now_m
                        try:
                            import selection_lab
                            with closing(app.connect(path)) as study_db:
                                if selection_lab.freeze(study_db, app.now):
                                    last_selection_day = day_str
                        except (*db_backend.OperationalError, ValueError, RuntimeError):
                            log.exception("当晚选股观察未保存，将在当天重试")
                    try:
                        briefings.run_scheduled(path)
                    except (*db_backend.OperationalError, market_feed.MarketDataError, ValueError, RuntimeError):
                        log.warning('行动摘要调度不可用，下轮按窗口恢复')

            qt = threading.Thread(target=_quant_bg_worker, name="guanshi-quant-sched", daemon=True)
            qt.start()
            bg_threads.append(qt)
            if hithink and hithink.request:
                worker = threading.Thread(target=hithink.scheduled, args=(path, bg_stop),
                                          name="guanshi-hithink", daemon=True)
                worker.start()
                bg_threads.append(worker)
        origin_hint = f"（公开来源 {parsed_origin[0]}://{parsed_origin[1]}）" if parsed_origin is not None else ""
        print(f"观市个人工作台 http://{host}:{server.server_port}/{origin_hint}", flush=True)
        try:
            server.serve_forever()
        finally:
            bg_stop.set()
            for t in bg_threads:
                t.join(timeout=3.0)
            if main_thread:
                db_backend.clear_pg_pool()
