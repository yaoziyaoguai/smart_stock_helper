"""观市账户认证、受控邀请码注册与会话安全管理（兼容 PostgreSQL 与 SQLite）。"""

from __future__ import annotations

from collections import deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
import os
import re
import secrets
import threading
import time

import db_backend

SESSION_COOKIE = "guanshi_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600
PBKDF2_ITERATIONS = 310_000
_INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# 账号不存在时用于恒定时间校验的占位哈希，避免通过耗时差异枚举邮箱。
_DUMMY_HASH = (
    f"pbkdf2_sha256${PBKDF2_ITERATIONS}$"
    f"{'00' * 16}${hashlib.pbkdf2_hmac('sha256', b'dummy', b'\x00' * 16, PBKDF2_ITERATIONS).hex()}"
)


class AuthenticationError(PermissionError):
    """邮箱/密码或会话鉴权失败（对应 HTTP 401）。"""


class RateLimitError(RuntimeError):
    """短时间内认证失败次数过多（对应 HTTP 429）。"""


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
    """幂等初始化认证表与默认受控邀请码配置。"""
    prefix = _table_prefix(db)
    if not db_backend.is_postgres_conn(db):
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
                last_login_at TEXT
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
            """
        )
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
    """凭有效邀请码注册普通成员账户，并在 PostgreSQL 下立即分配独立个人空间 Schema。"""
    ensure_auth_schema(db)
    norm_email = normalize_email(email)
    norm_name = normalize_display_name(display_name)
    pwd_hash = hash_password(password)
    norm_code = normalize_invite_code(invite_code)
    prefix = _table_prefix(db)
    is_pg = db_backend.is_postgres_conn(db)

    with db_backend.transaction(db):
        settings = db.execute(
            f"SELECT registration_mode, invite_code_hash FROM {prefix}auth_settings WHERE id = 1"
        ).fetchone()
        if str(settings["registration_mode"]) != "invite":
            raise PermissionError("当前已暂停新用户注册，请联系管理员")
        if not hmac.compare_digest(_sha256_hex(norm_code), str(settings["invite_code_hash"])):
            raise PermissionError("邀请码无效或已过期")

        dup = db.execute(f"SELECT 1 FROM {prefix}auth_users WHERE email = ?", (norm_email,)).fetchone()
        if dup is not None:
            raise ValueError("该邮箱已注册，请直接登录")

        try:
            uid = int(
                db.execute(
                    f"""
                    INSERT INTO {prefix}auth_users(email, display_name, password_hash, role, schema_name, created_at)
                    VALUES(?, ?, ?, 'member', NULL, ?)
                    RETURNING id
                    """,
                    (norm_email, norm_name, pwd_hash, _utc_iso()),
                ).fetchone()[0]
            )
        except db_backend.IntegrityError as exc:
            raise ValueError("该邮箱已注册，请直接登录") from exc

        schema_name = f"user_{uid}"
        db.execute(f"UPDATE {prefix}auth_users SET schema_name = ? WHERE id = ?", (schema_name, uid))

    if is_pg:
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
    return raw_token, {"csrf_token": csrf_token, "expires_at": _utc_iso(expires_dt)}


def extract_session_token(cookie_header: str | None) -> str | None:
    if not cookie_header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except CookieError:
        return None
    morsel = jar.get(SESSION_COOKIE)
    if morsel is None or not morsel.value:
        return None
    return morsel.value


def authenticate_cookie(db, cookie_header: str | None) -> dict | None:
    token = extract_session_token(cookie_header)
    if not token or not db_backend.has_table(db, "auth_sessions"):
        return None
    prefix = _table_prefix(db)
    row = db.execute(
        f"""
        SELECT u.id, u.email, u.display_name, u.role, u.schema_name, s.csrf_token, s.expires_at
        FROM {prefix}auth_sessions s
        JOIN {prefix}auth_users u ON u.id = s.user_id
        WHERE s.token_hash = ?
        """,
        (_sha256_hex(token),),
    ).fetchone()
    if row is None:
        return None
    if str(row["expires_at"]) <= _utc_iso():
        with db_backend.transaction(db):
            db.execute(f"DELETE FROM {prefix}auth_sessions WHERE token_hash = ?", (_sha256_hex(token),))
        return None
    user = _public_user(row)
    user["csrf_token"] = str(row["csrf_token"])
    return user


def revoke_session(db, cookie_header: str | None) -> None:
    token = extract_session_token(cookie_header)
    if not token or not db_backend.has_table(db, "auth_sessions"):
        return
    prefix = _table_prefix(db)
    with db_backend.transaction(db):
        db.execute(f"DELETE FROM {prefix}auth_sessions WHERE token_hash = ?", (_sha256_hex(token),))


def format_session_cookie(token: str | None, *, secure: bool) -> str:
    token_val = token if token is not None else ""
    parts = [f"{SESSION_COOKIE}={token_val}", "Path=/", "HttpOnly", "SameSite=Lax"]
    if token:
        parts.append(f"Max-Age={SESSION_TTL_SECONDS}")
    else:
        parts.append("Max-Age=0")
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def admin_overview(db) -> dict:
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    settings = get_auth_settings(db)
    rows = db.execute(
        f"""
        SELECT id, email, display_name, role, created_at, last_login_at
        FROM {prefix}auth_users
        ORDER BY id ASC
        """
    ).fetchall()
    return {
        "registration_mode": settings["registration_mode"],
        "registration_open": settings["registration_open"],
        "invite_code": settings["invite_code"],
        "updated_at": settings["updated_at"],
        "users": [
            {
                "id": int(r["id"]),
                "email": str(r["email"]),
                "display_name": str(r["display_name"]),
                "role": str(r["role"]),
                "created_at": str(r["created_at"]),
                "last_login_at": str(r["last_login_at"]) if r["last_login_at"] is not None else None,
            }
            for r in rows
        ],
    }


def admin_update(db, *, registration_mode: str | None = None, rotate_invite: bool = False) -> dict:
    ensure_auth_schema(db)
    prefix = _table_prefix(db)
    if registration_mode is not None and registration_mode not in {"invite", "closed"}:
        raise ValueError("注册模式仅支持 invite（凭邀请码开放）或 closed（暂停注册）")
    if type(rotate_invite) is not bool:
        raise ValueError("rotate_invite 须为布尔值")
    if registration_mode is None and not rotate_invite:
        raise ValueError("请指定要更新的注册模式或勾选更换邀请码")

    with db_backend.transaction(db):
        current = db.execute(
            f"SELECT registration_mode, invite_code_hash, invite_code_plain FROM {prefix}auth_settings WHERE id = 1"
        ).fetchone()
        mode = registration_mode if registration_mode is not None else str(current["registration_mode"])
        if rotate_invite:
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
    """按来源 IP 限制认证失败频次的线程安全内存滑窗，防撞库与邀请码暴力试探。"""

    def __init__(self, *, max_attempts: int = 10, window_seconds: int = 300):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    def _prune(self, bucket: deque[float], now_ts: float) -> None:
        cutoff = now_ts - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def check_allowed(self, key: str) -> None:
        now_ts = time.monotonic()
        with self._lock:
            bucket = self._failures.get(key)
            if bucket is None:
                return
            self._prune(bucket, now_ts)
            if len(bucket) >= self.max_attempts:
                raise RateLimitError("尝试过于频繁，请 5 分钟后再试")

    def record_failure(self, key: str) -> None:
        now_ts = time.monotonic()
        with self._lock:
            bucket = self._failures.setdefault(key, deque())
            self._prune(bucket, now_ts)
            bucket.append(now_ts)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
