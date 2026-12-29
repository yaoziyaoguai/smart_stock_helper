"""观市账户认证、受控邀请码注册与会话安全管理（兼容 PostgreSQL 与 SQLite）。"""

from __future__ import annotations

from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
import json
import math
import os
import re
import secrets
import threading
import time

import db_backend

SESSION_COOKIE = "guanshi_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600
MAX_SESSIONS_PER_USER = 10
PBKDF2_ITERATIONS = 310_000
DEFAULT_AI_QUOTA_USD = 20.0
MAX_AI_QUOTA_USD = 10_000.0
# 单次大模型调用默认保守预扣上限（美元）；实际调用可按模型单价与 maxOutputTokens 传入更精确值。
_IN_FLIGHT_RESERVE_USD = 0.35
_INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# 账号不存在时用于恒定时间校验的占位哈希，避免通过耗时差异枚举邮箱。
_ZERO_SALT = bytes(16)
_DUMMY_HASH = (
    f"pbkdf2_sha256${PBKDF2_ITERATIONS}$"
    f"{'00' * 16}${hashlib.pbkdf2_hmac('sha256', b'dummy', _ZERO_SALT, PBKDF2_ITERATIONS).hex()}"
)
_COOKIE_PREFIX = f"{SESSION_COOKIE}="
_COOKIE_PREFIX_LEN = len(_COOKIE_PREFIX)

_AUTH_SCHEMA_LOCK = threading.Lock()
_AUTH_SCHEMA_READY: set[str] = set()
_ACTIVE_QUOTA_LEASES = threading.local()


class AuthenticationError(PermissionError):
    """邮箱/密码或会话鉴权失败（对应 HTTP 401）。"""


class RateLimitError(RuntimeError):
    """短时间内认证失败次数过多（对应 HTTP 429）。"""


class QuotaExceededError(RuntimeError):
    """用户 AI 美元配额已用尽（对应 HTTP 429）。"""


def invalidate_auth_schema_cache(dsn: str | None = None) -> None:
    with _AUTH_SCHEMA_LOCK:
        if dsn is None:
            _AUTH_SCHEMA_READY.clear()
        else:
            _AUTH_SCHEMA_READY.discard(f"pg:{dsn}")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    target = dt if dt is not None else _utc_now()
    return target.isoformat(timespec="seconds")


def _table_prefix(db) -> str:
    return "public." if db_backend.is_postgres_conn(db) else ""


def normalize_email(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("请输入有效的邮箱地址")
    email = raw.strip().lower()
    if not email or len(email) > 120 or not _EMAIL_RE.fullmatch(email):
        raise ValueError("邮箱格式无效，请输入正确的邮箱地址")
    return email


def normalize_display_name(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("请输入称呼")
    name = raw.strip()
    if not name or len(name) > 32 or any(ord(c) < 32 for c in name):
        raise ValueError("称呼长度须在 1–32 个字符之间")
    return name


def validate_password(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("请输入密码")
    if len(raw) < 8 or len(raw) > 128:
        raise ValueError("密码长度须在 8–128 位之间")
    if any(ord(c) < 32 for c in raw):
        raise ValueError("密码不能包含控制字符")
    return raw


def normalize_invite_code(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("请输入注册邀请码")
    cleaned = re.sub(r"[\s\-]+", "", raw.strip()).upper()
    if not cleaned or len(cleaned) > 32:
        raise ValueError("请输入有效的注册邀请码")
    return cleaned


def generate_invite_code() -> str:
    chars = "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(12))
    return f"{chars[:4]}-{chars[4:8]}-{chars[8:]}"


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    validated = validate_password(password)
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", validated.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not isinstance(password, str) or not isinstance(stored_hash, str):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def ensure_auth_schema(db) -> None:
    """幂等初始化认证表、配额字段、用量台账表、批量邀请码表与默认配置。"""
    prefix = _table_prefix(db)
    if db_backend.is_postgres_conn(db):
        cache_key = f"pg:{db.dsn}"
        with _AUTH_SCHEMA_LOCK:
            if cache_key in _AUTH_SCHEMA_READY:
                return
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS public.auth_users(
                id BIGSERIAL PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'member')),
                schema_name TEXT UNIQUE,
                created_at TEXT NOT NULL,
                last_login_at TEXT,
                ai_enabled INTEGER NOT NULL DEFAULT 1 CHECK (ai_enabled IN (0, 1)),
                ai_quota_usd DOUBLE PRECISION NOT NULL DEFAULT 20.0 CHECK (ai_quota_usd >= 0.0),
                ai_spent_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (ai_spent_usd >= 0.0)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS public.auth_sessions(
                token_hash TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES public.auth_users(id) ON DELETE CASCADE,
                csrf_token TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                user_agent TEXT NOT NULL DEFAULT ''
            )
            """
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id ON public.auth_sessions(user_id)")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS public.auth_settings(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                registration_mode TEXT NOT NULL CHECK (registration_mode IN ('invite', 'closed')),
                invite_code_hash TEXT NOT NULL,
                invite_code_plain TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = {
            str(r[0])
            for r in db.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'auth_users'
                """
            ).fetchall()
        }
        if cols:
            if "ai_enabled" not in cols:
                db.execute(
                    "ALTER TABLE public.auth_users ADD COLUMN IF NOT EXISTS ai_enabled INTEGER NOT NULL DEFAULT 1 CHECK (ai_enabled IN (0, 1))"
                )
            if "ai_quota_usd" not in cols:
                db.execute(
                    "ALTER TABLE public.auth_users ADD COLUMN IF NOT EXISTS ai_quota_usd DOUBLE PRECISION NOT NULL DEFAULT 20.0 CHECK (ai_quota_usd >= 0.0)"
                )
            if "ai_spent_usd" not in cols:
                db.execute(
                    "ALTER TABLE public.auth_users ADD COLUMN IF NOT EXISTS ai_spent_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (ai_spent_usd >= 0.0)"
                )
        tables = {
            str(r[0])
            for r in db.execute(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name IN ('auth_ai_usage', 'auth_invite_codes', 'auth_onboarding')
                """
            ).fetchall()
        }
        if "auth_onboarding" not in tables:
            db.execute("""CREATE TABLE IF NOT EXISTS public.auth_onboarding(
                user_id BIGINT PRIMARY KEY REFERENCES public.auth_users(id) ON DELETE CASCADE,
                progress TEXT NOT NULL)""")
        if "auth_ai_usage" not in tables:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS public.auth_ai_usage(
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES public.auth_users(id) ON DELETE CASCADE,
                    provider_type TEXT NOT NULL,
                    model TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thought_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_auth_ai_usage_user_created ON public.auth_ai_usage(user_id, created_at DESC)"
            )
        if "auth_invite_codes" not in tables:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS public.auth_invite_codes(
                    id BIGSERIAL PRIMARY KEY,
                    code_hash TEXT UNIQUE NOT NULL,
                    code_plain TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    max_uses INTEGER NOT NULL DEFAULT 1 CHECK (max_uses >= 1),
                    used_count INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
                    quota_usd DOUBLE PRECISION NOT NULL DEFAULT 20.0 CHECK (quota_usd >= 0.0),
                    revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
                    created_at TEXT NOT NULL,
                    last_used_at TEXT,
                    used_by_email TEXT
                )
                """
            )
    else:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS auth_users(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'member')),
                schema_name TEXT UNIQUE,
                created_at TEXT NOT NULL,
                last_login_at TEXT,
                ai_enabled INTEGER NOT NULL DEFAULT 1 CHECK (ai_enabled IN (0, 1)),
                ai_quota_usd REAL NOT NULL DEFAULT 20.0 CHECK (ai_quota_usd >= 0.0),
                ai_spent_usd REAL NOT NULL DEFAULT 0.0 CHECK (ai_spent_usd >= 0.0)
            );
            CREATE TABLE IF NOT EXISTS auth_onboarding(
                user_id INTEGER PRIMARY KEY REFERENCES auth_users(id) ON DELETE CASCADE,
                progress TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS auth_sessions(
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
                csrf_token TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                user_agent TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id ON auth_sessions(user_id);
            CREATE TABLE IF NOT EXISTS auth_settings(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                registration_mode TEXT NOT NULL CHECK (registration_mode IN ('invite', 'closed')),
                invite_code_hash TEXT NOT NULL,
                invite_code_plain TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS auth_ai_usage(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
                provider_type TEXT NOT NULL,
                model TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                thought_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_auth_ai_usage_user_created ON auth_ai_usage(user_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS auth_invite_codes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code_hash TEXT UNIQUE NOT NULL,
                code_plain TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                max_uses INTEGER NOT NULL DEFAULT 1 CHECK (max_uses >= 1),
                used_count INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
                quota_usd REAL NOT NULL DEFAULT 20.0 CHECK (quota_usd >= 0.0),
                revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
                created_at TEXT NOT NULL,
                last_used_at TEXT,
                used_by_email TEXT
            );
            """
        )
        existing_cols = {str(r[1]) for r in db.execute("PRAGMA table_info(auth_users)").fetchall()}
        if "ai_enabled" not in existing_cols:
            db.execute("ALTER TABLE auth_users ADD COLUMN ai_enabled INTEGER NOT NULL DEFAULT 1")
        if "ai_quota_usd" not in existing_cols:
            db.execute("ALTER TABLE auth_users ADD COLUMN ai_quota_usd REAL NOT NULL DEFAULT 20.0")
        if "ai_spent_usd" not in existing_cols:
            db.execute("ALTER TABLE auth_users ADD COLUMN ai_spent_usd REAL NOT NULL DEFAULT 0.0")

    row = db.execute(f"SELECT id FROM {prefix}auth_settings WHERE id = 1").fetchone()
    if row is None:
        code = generate_invite_code()
        code_hash = _sha256_hex(normalize_invite_code(code))
        db.execute(
            f"""
            INSERT INTO {prefix}auth_settings(id, registration_mode, invite_code_hash, invite_code_plain, updated_at)
            VALUES(1, 'invite', ?, ?, ?)
            ON CONFLICT(id) DO NOTHING
            """,
            (code_hash, code, _utc_iso()),
        )
    if db_backend.is_postgres_conn(db):
        with _AUTH_SCHEMA_LOCK:
            _AUTH_SCHEMA_READY.add(f"pg:{db.dsn}")


def is_auth_active(db) -> bool:
    """当环境变量强制启用或已存在至少 1 名注册用户时，开启全站会话认证拦截。"""
    if os.environ.get("GUANSHI_AUTH_REQUIRED", "").strip() == "1":
        return True
    if not db_backend.has_table(db, "auth_users"):
        return False
    prefix = _table_prefix(db)
    return db.execute(f"SELECT 1 FROM {prefix}auth_users LIMIT 1").fetchone() is not None


def get_auth_settings(db) -> dict:
    prefix = _table_prefix(db)
    ensure_auth_schema(db)
    row = db.execute(
        f"SELECT registration_mode, invite_code_plain, updated_at FROM {prefix}auth_settings WHERE id = 1"
    ).fetchone()
    return {
        "registration_mode": str(row["registration_mode"]),
        "registration_open": str(row["registration_mode"]) == "invite",
        "invite_code": str(row["invite_code_plain"]),
        "updated_at": str(row["updated_at"]),
    }


def _public_user(row) -> dict:
    return {
        "id": int(row["id"]),
        "email": str(row["email"]),
        "display_name": str(row["display_name"]),
        "role": str(row["role"]),
        "schema_name": str(row["schema_name"]) if row["schema_name"] is not None else None,
    }


def ensure_admin_user(
    db,
    *,
    email: str,
    password: str,
    display_name: str = "管理员",
    update_password: bool = False,
) -> dict:
    """幂等创建或校准管理员账户，并在 PostgreSQL 模式下创建其专属个人空间 Schema。"""
    ensure_auth_schema(db)
    norm_email = normalize_email(email)
    norm_name = normalize_display_name(display_name)
    pwd_hash = hash_password(password)
    prefix = _table_prefix(db)
    is_pg = db_backend.is_postgres_conn(db)

    with db_backend.transaction(db):
        existing = db.execute(
            f"SELECT id, email, display_name, role, schema_name FROM {prefix}auth_users WHERE email = ?",
            (norm_email,),
        ).fetchone()
        if existing is not None:
            uid = int(existing["id"])
            schema_name = existing["schema_name"] if existing["schema_name"] is not None else f"user_{uid}"
            if update_password:
                db.execute(
                    f"UPDATE {prefix}auth_users SET role = 'admin', password_hash = ?, schema_name = ? WHERE id = ?",
                    (pwd_hash, schema_name, uid),
                )
                # 轮换管理员密码时吊销既有全部会话，防止旧 Cookie 继续生效。
                db.execute(f"DELETE FROM {prefix}auth_sessions WHERE user_id = ?", (uid,))
            else:
                db.execute(
                    f"UPDATE {prefix}auth_users SET role = 'admin', schema_name = ? WHERE id = ?",
                    (schema_name, uid),
                )
        else:
            uid = int(
                db.execute(
                    f"""
                    INSERT INTO {prefix}auth_users(email, display_name, password_hash, role, schema_name, created_at)
                    VALUES(?, ?, ?, 'admin', NULL, ?)
                    RETURNING id
                    """,
                    (norm_email, norm_name, pwd_hash, _utc_iso()),
                ).fetchone()[0]
            )
            schema_name = f"user_{uid}"
            db.execute(f"UPDATE {prefix}auth_users SET schema_name = ? WHERE id = ?", (schema_name, uid))

        if is_pg:
            # 在同一事务内原子创建用户独立 Schema 与个人表，防止半初始化回退到 public。
            db_backend.init_pg_user_schema(db, schema_name)

    row = db.execute(
        f"SELECT id, email, display_name, role, schema_name FROM {prefix}auth_users WHERE id = ?",
        (uid,),
    ).fetchone()
    return _public_user(row)


def bootstrap_from_env(target) -> dict | None:
    """如环境变量提供初始管理员凭据，则在启动初始化时幂等创建首位管理员。"""
    email = os.environ.get("GUANSHI_BOOTSTRAP_ADMIN_EMAIL", "").strip()
    password = os.environ.get("GUANSHI_BOOTSTRAP_ADMIN_PASSWORD", "")
    if not email or not password:
        return None
    raw_name = os.environ.get("GUANSHI_BOOTSTRAP_ADMIN_NAME", "").strip()
    display_name = raw_name if raw_name else "管理员"
    with closing(db_backend.connect(target)) as db:
        return ensure_admin_user(db, email=email, password=password, display_name=display_name, update_password=False)


def register_user(db, *, email: str, display_name: str, password: str, invite_code: str) -> dict:
    """凭有效邀请码（单次/多次同事专属码或通用邀请码）注册普通成员账户，并在 PostgreSQL 下立即分配独立个人空间 Schema。"""
    ensure_auth_schema(db)
    norm_email = normalize_email(email)
    norm_name = normalize_display_name(display_name)
    pwd_hash = hash_password(password)
    norm_code = normalize_invite_code(invite_code)
    code_hash = _sha256_hex(norm_code)
    prefix = _table_prefix(db)
    is_pg = db_backend.is_postgres_conn(db)
    if not is_pg and os.environ.get("GUANSHI_PUBLIC_ORIGIN", "").strip():
        raise PermissionError("公开多用户部署须使用 PostgreSQL 隔离个人空间，已禁止 SQLite 多成员注册")

    with db_backend.transaction(db):
        settings = db.execute(
            f"SELECT registration_mode, invite_code_hash FROM {prefix}auth_settings WHERE id = 1"
        ).fetchone()
        if str(settings["registration_mode"]) != "invite":
            raise PermissionError("当前已暂停新用户注册，请联系管理员")

        matched_invite_id: int | None = None
        initial_quota_usd = DEFAULT_AI_QUOTA_USD
        inv_row = db.execute(
            f"SELECT id, max_uses, used_count, quota_usd, revoked FROM {prefix}auth_invite_codes WHERE code_hash = ?",
            (code_hash,),
        ).fetchone()
        global_hash = str(settings["invite_code_hash"])
        if inv_row is not None:
            if int(inv_row["revoked"]) != 0 or int(inv_row["used_count"]) >= int(inv_row["max_uses"]):
                raise PermissionError("该邀请码已被使用或已作废")
            matched_invite_id = int(inv_row["id"])
            initial_quota_usd = float(inv_row["quota_usd"])
        elif not global_hash or not hmac.compare_digest(code_hash, global_hash):
            raise PermissionError("邀请码无效或已过期")

        dup = db.execute(f"SELECT 1 FROM {prefix}auth_users WHERE email = ?", (norm_email,)).fetchone()
        if dup is not None:
            raise ValueError("该邮箱已注册，请直接登录")

        now_iso = _utc_iso()
        try:
            uid = int(
                db.execute(
                    f"""
                    INSERT INTO {prefix}auth_users(
                        email, display_name, password_hash, role, schema_name, created_at,
                        ai_enabled, ai_quota_usd, ai_spent_usd
                    )
                    VALUES(?, ?, ?, 'member', NULL, ?, 1, ?, 0.0)
                    RETURNING id
                    """,
                    (norm_email, norm_name, pwd_hash, now_iso, initial_quota_usd),
                ).fetchone()[0]
            )
        except db_backend.IntegrityError as exc:
            raise ValueError("该邮箱已注册，请直接登录") from exc

        # 旧账户没有这行记录，升级时不自动打开首次引导。
        db.execute(f"INSERT INTO {prefix}auth_onboarding(user_id, progress) VALUES (?, ?)", (uid, "{}"))
        if matched_invite_id is not None:
            # 原子扣减可用次数，避免并发注册抢占同一个单次邀请码。
            consumed = db.execute(
                f"""
                UPDATE {prefix}auth_invite_codes
                SET used_count = used_count + 1, last_used_at = ?, used_by_email = ?
                WHERE id = ? AND revoked = 0 AND used_count < max_uses
                RETURNING id
                """,
                (now_iso, norm_email, matched_invite_id),
            ).fetchone()
            if consumed is None:
                raise PermissionError("该邀请码已被使用或已作废")

        schema_name = f"user_{uid}"
        db.execute(f"UPDATE {prefix}auth_users SET schema_name = ? WHERE id = ?", (schema_name, uid))

        if is_pg:
            # 必须在同一事务内完成用户独立 Schema 初始化，杜绝半提交导致跨租户回退 public。
            db_backend.init_pg_user_schema(db, schema_name)

    row = db.execute(
        f"SELECT id, email, display_name, role, schema_name FROM {prefix}auth_users WHERE id = ?",
        (uid,),
    ).fetchone()
    return _public_user(row)


def authenticate_password(db, *, email: str, password: str) -> dict:
    """校验邮箱与密码，失败统一抛出 AuthenticationError 且保持恒定耗时防止邮箱枚举。"""
    ensure_auth_schema(db)
    try:
        norm_email = normalize_email(email)
    except ValueError as exc:
        verify_password(password if isinstance(password, str) else "", _DUMMY_HASH)
        raise AuthenticationError("邮箱或密码不正确") from exc
    if not isinstance(password, str) or not password:
        verify_password("", _DUMMY_HASH)
        raise AuthenticationError("邮箱或密码不正确")

    prefix = _table_prefix(db)
    row = db.execute(
        f"SELECT id, email, display_name, password_hash, role, schema_name FROM {prefix}auth_users WHERE email = ?",
        (norm_email,),
    ).fetchone()
    if row is None:
        verify_password(password, _DUMMY_HASH)
        raise AuthenticationError("邮箱或密码不正确")
    if not verify_password(password, str(row["password_hash"])):
        raise AuthenticationError("邮箱或密码不正确")

    with db_backend.transaction(db):
        db.execute(
            f"UPDATE {prefix}auth_users SET last_login_at = ? WHERE id = ?",
            (_utc_iso(), int(row["id"])),
        )
    return _public_user(row)


def create_session(db, user_id: int, *, user_agent: str = "") -> tuple[str, dict]:
    """创建 30 天服务端会话；数据库仅存 token SHA-256 哈希，不保存明文 Cookie 值。"""
    prefix = _table_prefix(db)
    now_dt = _utc_now()
    expires_dt = now_dt + timedelta(seconds=SESSION_TTL_SECONDS)
    raw_token = secrets.token_urlsafe(32)
    token_hash = _sha256_hex(raw_token)
    csrf_token = secrets.token_urlsafe(24)
    ua = user_agent.strip()[:240] if isinstance(user_agent, str) else ""
    with db_backend.transaction(db):
        db.execute(f"DELETE FROM {prefix}auth_sessions WHERE expires_at <= ?", (_utc_iso(now_dt),))
        db.execute(
            f"""
            INSERT INTO {prefix}auth_sessions(token_hash, user_id, csrf_token, created_at, expires_at, user_agent)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (token_hash, int(user_id), csrf_token, _utc_iso(now_dt), _utc_iso(expires_dt), ua),
        )
        # 单用户仅保留最近 MAX_SESSIONS_PER_USER 条活跃会话，防止长期登录无限堆积。
        stale_sessions = db.execute(
            f"""
            SELECT token_hash FROM {prefix}auth_sessions
            WHERE user_id = ?
            ORDER BY created_at DESC, token_hash DESC
            OFFSET ?
            """,
            (int(user_id), MAX_SESSIONS_PER_USER),
        ).fetchall() if db_backend.is_postgres_conn(db) else db.execute(
            f"""
            SELECT token_hash FROM {prefix}auth_sessions
            WHERE user_id = ?
            ORDER BY created_at DESC, token_hash DESC
            LIMIT -1 OFFSET ?
            """,
            (int(user_id), MAX_SESSIONS_PER_USER),
        ).fetchall()
        for sr in stale_sessions:
            db.execute(f"DELETE FROM {prefix}auth_sessions WHERE token_hash = ?", (sr["token_hash"],))
    return raw_token, {"csrf_token": csrf_token, "expires_at": _utc_iso(expires_dt)}


def session_cookie_name_for_host(host_header: str | None) -> str:
    """本机多端口同时打开不同试用库时按端口隔离 Cookie 名，线上域名与标准 80/443 端口严格保持 guanshi_session。"""
    if not host_header:
        return SESSION_COOKIE
    h = host_header.strip().lower()
    host_part, sep, port_part = h.rpartition(":")
    if not sep or not port_part.isdigit() or port_part in ("80", "443"):
        return SESSION_COOKIE
    if host_part in ("127.0.0.1", "localhost", "[::1]"):
        return f"{SESSION_COOKIE}_{port_part}"
    return SESSION_COOKIE


def _extract_named_cookie(cookie_header: str | None, cookie_name: str) -> str | None:
    if not cookie_header or cookie_name not in cookie_header:
        return None
    prefix = f"{cookie_name}="
    prefix_len = len(prefix)
    if (
        '"' not in cookie_header
        and "\\" not in cookie_header
        and "," not in cookie_header
        and cookie_header.isascii()
        and cookie_header.isprintable()
    ):
        idx = cookie_header.find(prefix)
        if (
            idx >= 0
            and (idx == 0 or cookie_header[:idx].rstrip(" \t").endswith(";"))
            and cookie_header.find(cookie_name, idx + prefix_len) < 0
        ):
            val_start = idx + prefix_len
            end = cookie_header.find(";", val_start)
            val = (cookie_header[val_start:end] if end >= 0 else cookie_header[val_start:]).strip(" \t")
            if not val:
                return None
            if val.replace("-", "").replace("_", "").replace(".", "").isalnum():
                return val

    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except CookieError:
        return None
    morsel = jar.get(cookie_name)
    if morsel is None or not morsel.value:
        return None
    return morsel.value


def scope_cookie_for_host(cookie_header: str | None, host_header: str | None) -> str | None:
    """将本机非标端口专属 Cookie 归一为标准会话头，线上域名零分配原样直通，保持下游单参契约不变。"""
    if not cookie_header or session_cookie_name_for_host(host_header) == SESSION_COOKIE:
        return cookie_header
    tok = extract_session_token(cookie_header, host_header=host_header)
    return f"{SESSION_COOKIE}={tok}" if tok is not None else None


def extract_session_token(cookie_header: str | None, *, host_header: str | None = None) -> str | None:
    """优先提取当前本机端口专属会话 Token，不存在时无缝兼容通用 guanshi_session（无 host_header 直调时亦兼容单一端口专属键）。"""
    target_name = session_cookie_name_for_host(host_header)
    if target_name != SESSION_COOKIE:
        tok = _extract_named_cookie(cookie_header, target_name)
        if tok is not None:
            return tok
    tok_base = _extract_named_cookie(cookie_header, SESSION_COOKIE)
    if tok_base is not None or host_header is not None or not cookie_header or SESSION_COOKIE not in cookie_header:
        return tok_base
    m_ports = re.findall(rf"\b({SESSION_COOKIE}_\d{{2,5}})=", cookie_header)
    if len(set(m_ports)) == 1:
        return _extract_named_cookie(cookie_header, m_ports[0])
    return None


def authenticate_cookie(
    db,
    cookie_header: str | None,
    *,
    host_header: str | None = None,
    _token: str | None = None,
    _token_hash: str | None = None,
) -> dict | None:
    token = _token if _token is not None else extract_session_token(cookie_header, host_header=host_header)
    if not token or not db_backend.has_table(db, "auth_sessions"):
        return None
    tok_hash = _token_hash if _token_hash is not None else _sha256_hex(token)
    prefix = _table_prefix(db)
    row = db.execute(
        f"""
        SELECT u.id, u.email, u.display_name, u.role, u.schema_name, s.csrf_token, s.expires_at
        FROM {prefix}auth_sessions s
        JOIN {prefix}auth_users u ON u.id = s.user_id
        WHERE s.token_hash = ?
        """,
        (tok_hash,),
    ).fetchone()
    if row is None:
        return None
    if str(row["expires_at"]) <= _utc_iso():
        with db_backend.transaction(db):
            db.execute(f"DELETE FROM {prefix}auth_sessions WHERE token_hash = ?", (tok_hash,))
        return None
    user = _public_user(row)
    user["csrf_token"] = str(row["csrf_token"])
    return user


def onboarding_progress(db, user_id: int) -> dict | None:
    row = db.execute(f"SELECT progress FROM {_table_prefix(db)}auth_onboarding WHERE user_id=?",
                     (user_id,)).fetchone()
    return json.loads(row[0]) if row else None


def update_onboarding(db, user_id: int, change: dict) -> dict:
    options = {
        "goal": ("discover", "risk", "plan", "simulate"),
        "done": ("pick", "analysis", "alert", "plan", "fees", "opening", "records"),
        "mute": ("screener", "review", "trade", "quant", "personal", "periodic", "actions", "watch", "selection", "settings", "analytics", "simulation"),
        "hide": ("yes",),
    }
    if len(change) != 1:
        raise ValueError("每次只能更新一项引导进度")
    key, value = next(iter(change.items()))
    if not isinstance(value, str) or value not in options.get(key, ()):
        raise ValueError("不支持的引导操作")
    table = _table_prefix(db) + "auth_onboarding"
    lock = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        # 多设备只合并这次完成的动作。延迟到达的进度不能重开已关闭的引导。
        db.execute(f"INSERT INTO {table}(user_id,progress) VALUES(?,?) ON CONFLICT(user_id) DO NOTHING",
                   (user_id, '{}'))
        row = db.execute(f"SELECT progress FROM {table} WHERE user_id=?{lock}", (user_id,)).fetchone()
        state = json.loads(row[0])
        if key == "goal":
            state.update(goal=value, hidden=False)
        elif key == "hide":
            state["hidden"] = True
        else:
            state[key] = sorted(set(state.get(key, [])) | {value})
        db.execute(f"UPDATE {table} SET progress=? WHERE user_id=?", (json.dumps(state), user_id))
        return state


def revoke_session(db, cookie_header: str | None, *, host_header: str | None = None) -> None:
    token = extract_session_token(cookie_header, host_header=host_header)
    if not token or not db_backend.has_table(db, "auth_sessions"):
        return
    prefix = _table_prefix(db)
    with db_backend.transaction(db):
        db.execute(f"DELETE FROM {prefix}auth_sessions WHERE token_hash = ?", (_sha256_hex(token),))


def format_session_cookie(token: str | None, *, secure: bool, host_header: str | None = None) -> str:
    cookie_name = session_cookie_name_for_host(host_header)
    token_val = token if token is not None else ""
    parts = [f"{cookie_name}={token_val}", "Path=/", "HttpOnly", "SameSite=Lax"]
    if token:
        parts.append(f"Max-Age={SESSION_TTL_SECONDS}")
    else:
        parts.append("Max-Age=0")
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def _validate_quota_usd(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("配额金额须为数字（美元）")
    val = float(raw)
    if not math.isfinite(val) or val < 0.0 or val > MAX_AI_QUOTA_USD:
        raise ValueError(f"配额金额须在 0–{int(MAX_AI_QUOTA_USD)} 美元之间")
    return round(val, 4)


def get_user_ai_quota(db, user_id: int) -> dict:
    """查询指定用户的 AI 权限状态、20 美元默认配额及累计消耗明细。"""
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    row = db.execute(
        f"SELECT ai_enabled, ai_quota_usd, ai_spent_usd FROM {prefix}auth_users WHERE id = ?",
        (int(user_id),),
    ).fetchone()
    if row is None:
        raise AuthenticationError("账户不存在，请重新登录")
    agg = db.execute(
        f"""
        SELECT COUNT(*) AS call_count,
               COALESCE(SUM(prompt_tokens + output_tokens + thought_tokens), 0) AS total_tokens
        FROM {prefix}auth_ai_usage
        WHERE user_id = ?
        """,
        (int(user_id),),
    ).fetchone()
    quota = float(row["ai_quota_usd"])
    spent = float(row["ai_spent_usd"])
    return {
        "ai_enabled": bool(int(row["ai_enabled"])),
        "ai_quota_usd": round(quota, 4),
        "ai_spent_usd": round(spent, 6),
        "ai_remaining_usd": round(max(0.0, quota - spent), 6),
        "call_count": int(agg["call_count"]),
        "total_tokens": int(agg["total_tokens"]),
    }


class _QuotaLease:
    """数据库原子预扣句柄：调用结束后把预扣额精确结算为真实消耗，异常退出时自动退回未结算预扣。"""

    def __init__(self, db, user_id: int, reserved_usd: float):
        self._db = db
        self.user_id = int(user_id)
        self.reserved_usd = round(max(0.0, float(reserved_usd)), 6)
        self.settled = False

    def record_usage(
        self,
        *,
        provider_type: str,
        model: str,
        endpoint: str,
        prompt_tokens: int,
        output_tokens: int,
        thought_tokens: int,
        cached_tokens: int,
        cost_usd: float,
    ) -> dict:
        quota = record_user_ai_usage(
            self._db,
            self.user_id,
            provider_type=provider_type,
            model=model,
            endpoint=endpoint,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            thought_tokens=thought_tokens,
            cached_tokens=cached_tokens,
            cost_usd=cost_usd,
            release_reserved_usd=0.0 if self.settled else self.reserved_usd,
        )
        self.settled = True
        return quota


@contextmanager
def ai_quota_guard(db, user_id: int, *, metered: bool = True, reserve_usd: float | None = None):
    """在数据库事务内原子校验权限并预扣本次调用保守上限，彻底消除多线程/多进程 TOCTOU 配额穿透。"""
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    uid = int(user_id)
    is_pg = db_backend.is_postgres_conn(db)
    lock_clause = " FOR UPDATE" if is_pg else ""

    if not metered:
        row = db.execute(
            f"SELECT ai_enabled FROM {prefix}auth_users WHERE id = ?",
            (uid,),
        ).fetchone()
        if row is None:
            raise AuthenticationError("账户不存在，请重新登录")
        if int(row["ai_enabled"]) == 0:
            raise PermissionError("管理员已暂停你的 AI 模型调用权限，请联系管理员开启")
        yield _QuotaLease(db, uid, 0.0)
        return

    req_reserve = _IN_FLIGHT_RESERVE_USD if reserve_usd is None else max(0.01, float(reserve_usd))
    actual_reserve = 0.0
    with db_backend.transaction(db):
        row = db.execute(
            f"SELECT ai_enabled, ai_quota_usd, ai_spent_usd FROM {prefix}auth_users WHERE id = ?{lock_clause}",
            (uid,),
        ).fetchone()
        if row is None:
            raise AuthenticationError("账户不存在，请重新登录")
        if int(row["ai_enabled"]) == 0:
            raise PermissionError("管理员已暂停你的 AI 模型调用权限，请联系管理员开启")
        quota = float(row["ai_quota_usd"])
        spent = float(row["ai_spent_usd"])
        remaining = quota - spent
        if quota <= 0.0 or remaining <= 1e-6:
            raise QuotaExceededError(
                f"你的 Gemini AI 配额已用完（已用 ${spent:.2f} / 限额 ${quota:.2f}），请联系管理员调整配额"
            )
        # 余额不足单次预扣上限时锁死全部剩余额度，保证并发下最多只放行最后 1 笔调用。
        actual_reserve = round(min(req_reserve, remaining), 6)
        db.execute(
            f"UPDATE {prefix}auth_users SET ai_spent_usd = ai_spent_usd + ? WHERE id = ?",
            (actual_reserve, uid),
        )

    lease = _QuotaLease(db, uid, actual_reserve)
    stack = getattr(_ACTIVE_QUOTA_LEASES, "stack", None)
    if stack is None:
        stack = []
        _ACTIVE_QUOTA_LEASES.stack = stack
    stack.append(lease)
    try:
        yield lease
    finally:
        if stack and stack[-1] is lease:
            stack.pop()
        if not lease.settled and actual_reserve > 0.0:
            with db_backend.transaction(db):
                db.execute(
                    f"""
                    UPDATE {prefix}auth_users
                    SET ai_spent_usd = CASE
                        WHEN ai_spent_usd > ? THEN ai_spent_usd - ?
                        ELSE 0.0
                    END
                    WHERE id = ?
                    """,
                    (actual_reserve, actual_reserve, uid),
                )


def record_user_ai_usage(
    db,
    user_id: int,
    *,
    provider_type: str,
    model: str,
    endpoint: str,
    prompt_tokens: int,
    output_tokens: int,
    thought_tokens: int,
    cached_tokens: int,
    cost_usd: float,
    release_reserved_usd: float = 0.0,
) -> dict:
    """记录单次 AI 调用明细并原子结算用户美元消耗（同步冲销已预扣额度，确保 ai_spent_usd >= 0）。"""
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    uid = int(user_id)
    safe_cost = max(0.0, round(float(cost_usd), 6))
    safe_release = max(0.0, round(float(release_reserved_usd), 6))
    matched_lease = None
    if safe_release == 0.0:
        stack = getattr(_ACTIVE_QUOTA_LEASES, "stack", None)
        if stack:
            for item in reversed(stack):
                if item.user_id == uid and not item.settled and item.reserved_usd > 0.0:
                    matched_lease = item
                    safe_release = item.reserved_usd
                    break
    delta = round(safe_cost - safe_release, 6)
    with db_backend.transaction(db):
        db.execute(
            f"""
            INSERT INTO {prefix}auth_ai_usage(
                user_id, provider_type, model, endpoint,
                prompt_tokens, output_tokens, thought_tokens, cached_tokens, cost_usd, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                str(provider_type),
                str(model),
                str(endpoint),
                max(0, int(prompt_tokens)),
                max(0, int(output_tokens)),
                max(0, int(thought_tokens)),
                max(0, int(cached_tokens)),
                safe_cost,
                _utc_iso(),
            ),
        )
        db.execute(
            f"""
            UPDATE {prefix}auth_users
            SET ai_spent_usd = CASE
                WHEN ai_spent_usd + ? < 0.0 THEN 0.0
                ELSE ai_spent_usd + ?
            END
            WHERE id = ?
            """,
            (delta, delta, uid),
        )
    if matched_lease is not None:
        matched_lease.settled = True
    return get_user_ai_quota(db, uid)


def list_invite_codes(db) -> list[dict]:
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    rows = db.execute(
        f"""
        SELECT id, code_plain, label, max_uses, used_count, quota_usd, revoked,
               created_at, last_used_at, used_by_email
        FROM {prefix}auth_invite_codes
        ORDER BY id DESC
        LIMIT 100
        """
    ).fetchall()
    items = []
    for r in rows:
        revoked = bool(int(r["revoked"]))
        used_count = int(r["used_count"])
        max_uses = int(r["max_uses"])
        items.append(
            {
                "id": int(r["id"]),
                "code": str(r["code_plain"]),
                "label": str(r["label"]),
                "max_uses": max_uses,
                "used_count": used_count,
                "quota_usd": round(float(r["quota_usd"]), 4),
                "revoked": revoked,
                "active": (not revoked) and used_count < max_uses,
                "created_at": str(r["created_at"]),
                "last_used_at": str(r["last_used_at"]) if r["last_used_at"] is not None else None,
                "used_by_email": str(r["used_by_email"]) if r["used_by_email"] is not None else None,
            }
        )
    return items


def create_invite_codes(
    db,
    *,
    count: int = 1,
    max_uses: int = 1,
    quota_usd: float = DEFAULT_AI_QUOTA_USD,
    label: str = "",
) -> tuple[list[dict], dict]:
    """批量生成可独立追踪与作废的邀请码，并绑定新注册用户的初始美元配额。"""
    ensure_auth_schema(db)
    if type(count) is not int or not (1 <= count <= 20):
        raise ValueError("单次生成数量须为 1–20 个")
    if type(max_uses) is not int or not (1 <= max_uses <= 100):
        raise ValueError("单个邀请码可用次数须为 1–100 次")
    clean_quota = _validate_quota_usd(quota_usd)
    if not isinstance(label, str):
        raise ValueError("邀请码备注须为字符串")
    clean_label = label.strip()
    if len(clean_label) > 40 or any(ord(c) < 32 for c in clean_label):
        raise ValueError("邀请码备注长度须在 0–40 个字符以内且不含控制字符")

    prefix = _table_prefix(db)
    created: list[dict] = []
    now_iso = _utc_iso()
    with db_backend.transaction(db):
        for _ in range(count):
            code = generate_invite_code()
            code_hash = _sha256_hex(normalize_invite_code(code))
            row = db.execute(
                f"""
                INSERT INTO {prefix}auth_invite_codes(
                    code_hash, code_plain, label, max_uses, used_count, quota_usd, revoked, created_at
                )
                VALUES(?, ?, ?, ?, 0, ?, 0, ?)
                RETURNING id
                """,
                (code_hash, code, clean_label, max_uses, clean_quota, now_iso),
            ).fetchone()
            created.append(
                {
                    "id": int(row[0]),
                    "code": code,
                    "label": clean_label,
                    "max_uses": max_uses,
                    "used_count": 0,
                    "quota_usd": clean_quota,
                    "revoked": False,
                    "active": True,
                    "created_at": now_iso,
                    "last_used_at": None,
                    "used_by_email": None,
                }
            )
    return created, admin_overview(db)


def revoke_invite_code(db, invite_id: int) -> dict:
    ensure_auth_schema(db)
    if type(invite_id) is not int or invite_id <= 0:
        raise ValueError("请提供有效的邀请码编号")
    prefix = _table_prefix(db)
    with db_backend.transaction(db):
        row = db.execute(
            f"UPDATE {prefix}auth_invite_codes SET revoked = 1 WHERE id = ? RETURNING id",
            (invite_id,),
        ).fetchone()
        if row is None:
            raise KeyError("未找到该邀请码")
    return admin_overview(db)


def admin_update_user_quota(
    db,
    *,
    user_id: int,
    ai_quota_usd: float | None = None,
    ai_enabled: bool | None = None,
    reset_spent: bool = False,
) -> dict:
    """管理员调整指定用户的 AI 美元配额上限、启停权限或清零已用计数。"""
    ensure_auth_schema(db)
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("请提供有效的用户编号")
    if ai_enabled is not None and type(ai_enabled) is not bool:
        raise ValueError("ai_enabled 须为布尔值")
    if type(reset_spent) is not bool:
        raise ValueError("reset_spent 须为布尔值")
    clean_quota = _validate_quota_usd(ai_quota_usd) if ai_quota_usd is not None else None
    if clean_quota is None and ai_enabled is None and not reset_spent:
        raise ValueError("请至少提供一项要更新的配额或权限参数")

    sets: list[str] = []
    params: list[object] = []
    if clean_quota is not None:
        sets.append("ai_quota_usd = ?")
        params.append(clean_quota)
    if ai_enabled is not None:
        sets.append("ai_enabled = ?")
        params.append(1 if ai_enabled else 0)
    if reset_spent:
        sets.append("ai_spent_usd = 0.0")
    params.append(user_id)

    prefix = _table_prefix(db)
    with db_backend.transaction(db):
        row = db.execute(
            f"UPDATE {prefix}auth_users SET {', '.join(sets)} WHERE id = ? RETURNING id",
            tuple(params),
        ).fetchone()
        if row is None:
            raise KeyError("未找到该成员账户")
    return admin_overview(db)


def admin_overview(db) -> dict:
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    settings = get_auth_settings(db)
    rows = db.execute(
        f"""
        SELECT u.id, u.email, u.display_name, u.role, u.created_at, u.last_login_at,
               u.ai_enabled, u.ai_quota_usd, u.ai_spent_usd,
               COALESCE(a.call_count, 0) AS ai_calls,
               COALESCE(a.total_tokens, 0) AS ai_tokens
        FROM {prefix}auth_users u
        LEFT JOIN (
            SELECT user_id,
                   COUNT(*) AS call_count,
                   COALESCE(SUM(prompt_tokens + output_tokens + thought_tokens), 0) AS total_tokens
            FROM {prefix}auth_ai_usage
            GROUP BY user_id
        ) a ON a.user_id = u.id
        ORDER BY u.id ASC
        """
    ).fetchall()
    return {
        "registration_mode": settings["registration_mode"],
        "registration_open": settings["registration_open"],
        "invite_code": settings["invite_code"],
        "updated_at": settings["updated_at"],
        "default_ai_quota_usd": DEFAULT_AI_QUOTA_USD,
        "invite_codes": list_invite_codes(db),
        "users": [
            {
                "id": int(r["id"]),
                "email": str(r["email"]),
                "display_name": str(r["display_name"]),
                "role": str(r["role"]),
                "created_at": str(r["created_at"]),
                "last_login_at": str(r["last_login_at"]) if r["last_login_at"] is not None else None,
                "ai_enabled": bool(int(r["ai_enabled"])),
                "ai_quota_usd": round(float(r["ai_quota_usd"]), 4),
                "ai_spent_usd": round(float(r["ai_spent_usd"]), 6),
                "ai_remaining_usd": round(max(0.0, float(r["ai_quota_usd"]) - float(r["ai_spent_usd"])), 6),
                "ai_calls": int(r["ai_calls"]),
                "ai_tokens": int(r["ai_tokens"]),
            }
            for r in rows
        ],
    }


def admin_update(
    db,
    *,
    registration_mode: str | None = None,
    rotate_invite: bool = False,
    disable_global_invite: bool = False,
) -> dict:
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    if registration_mode is not None and registration_mode not in {"invite", "closed"}:
        raise ValueError("注册模式仅支持 invite（凭邀请码开放）或 closed（暂停注册）")
    if type(rotate_invite) is not bool:
        raise ValueError("rotate_invite 须为布尔值")
    if type(disable_global_invite) is not bool:
        raise ValueError("disable_global_invite 须为布尔值")
    if registration_mode is None and not rotate_invite and not disable_global_invite:
        raise ValueError("请指定要更新的注册模式或勾选更换邀请码")

    with db_backend.transaction(db):
        current = db.execute(
            f"SELECT registration_mode, invite_code_hash, invite_code_plain FROM {prefix}auth_settings WHERE id = 1"
        ).fetchone()
        mode = registration_mode if registration_mode is not None else str(current["registration_mode"])
        if disable_global_invite:
            plain = ""
            code_hash = ""
        elif rotate_invite:
            plain = generate_invite_code()
            code_hash = _sha256_hex(normalize_invite_code(plain))
        else:
            plain = str(current["invite_code_plain"])
            code_hash = str(current["invite_code_hash"])
        db.execute(
            f"""
            UPDATE {prefix}auth_settings
            SET registration_mode = ?, invite_code_hash = ?, invite_code_plain = ?, updated_at = ?
            WHERE id = 1
            """,
            (mode, code_hash, plain, _utc_iso()),
        )
    return admin_overview(db)


class RateLimiter:
    """按来源键限制认证失败频次的线程安全有界内存滑窗，防撞库、邀请码暴力试探与内存膨胀。"""

    def __init__(self, *, max_attempts: int = 10, window_seconds: int = 300, max_keys: int = 10_000):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._last_sweep: float = 0.0

    def _prune(self, bucket: deque[float], now_ts: float) -> None:
        cutoff = now_ts - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _sweep_locked(self, now_ts: float) -> None:
        if now_ts - self._last_sweep < 60.0 and len(self._failures) < self.max_keys:
            return
        self._last_sweep = now_ts
        expired = []
        for k, b in self._failures.items():
            self._prune(b, now_ts)
            if not b:
                expired.append(k)
        for k in expired:
            self._failures.pop(k, None)
        while len(self._failures) >= self.max_keys:
            oldest_key = next(iter(self._failures))
            self._failures.pop(oldest_key, None)

    def check_allowed(self, key: str, *, max_attempts: int | None = None) -> None:
        limit = self.max_attempts if max_attempts is None else max_attempts
        now_ts = time.monotonic()
        with self._lock:
            bucket = self._failures.get(key)
            if bucket is None:
                return
            self._prune(bucket, now_ts)
            if not bucket:
                self._failures.pop(key, None)
                return
            if len(bucket) >= limit:
                raise RateLimitError("尝试过于频繁，请 5 分钟后再试")

    def record_failure(self, key: str) -> None:
        now_ts = time.monotonic()
        with self._lock:
            self._sweep_locked(now_ts)
            bucket = self._failures.get(key)
            if bucket is None:
                bucket = deque()
                self._failures[key] = bucket
            self._prune(bucket, now_ts)
            bucket.append(now_ts)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
