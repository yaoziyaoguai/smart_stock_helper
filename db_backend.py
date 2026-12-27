"""观市双后端数据访问层：生产支持 PostgreSQL（分 Schema 多用户隔离），本地离线测试保留 SQLite。"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import functools
import os
from pathlib import Path
import re
import sqlite3
import threading

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus

POSTGRES_SENTINEL = "postgres"
DEFAULT_DB = Path.home() / ".guanshi" / "personal.sqlite3"

IntegrityError = (sqlite3.IntegrityError, psycopg.IntegrityError)
InterfaceError = (sqlite3.InterfaceError, psycopg.InterfaceError)
OperationalError = (sqlite3.OperationalError, psycopg.OperationalError, psycopg.InterfaceError)


class TenantWorkspaceError(RuntimeError):
    """多租户独立 Schema 尚未初始化或切换校验失败（安全向前端返回 503 提示，避免捕获裸 RuntimeError）。"""

_USER_SCHEMA_RE = re.compile(r"^user_[0-9]+$")
_VALID_SCHEMA_RE = re.compile(r"^(?:public|research|user_[0-9]+)$")
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")

# PostgreSQL 进程间咨询锁键，替代本地文件 flock，避免容器间或非文件目标冲突。
COLLECT_LOCK_KEY = 71829001
RESEARCH_LOCK_KEY = 71829002


def is_postgres_conn(db) -> bool:
    return isinstance(db, PgConnection)


def is_postgres_target(target) -> bool:
    if isinstance(target, PgConnection):
        return True
    if not isinstance(target, str):
        return False
    text = target.strip()
    return text == POSTGRES_SENTINEL or text.startswith(("postgresql://", "postgres://"))


def resolve_db_target(cli_db, *, default_db: Path | None = None):
    """解析数据库目标：显式 --db 优先；未显式指定时若配置 DATABASE_URL 则自动使用 PostgreSQL。"""
    if cli_db is not None:
        raw = str(cli_db).strip()
        if is_postgres_target(raw):
            return raw
        return Path(raw).expanduser().resolve()
    if os.environ.get("DATABASE_URL", "").strip():
        return POSTGRES_SENTINEL
    env_default = os.environ.get("GUANSHI_DEFAULT_DB", "").strip()
    if env_default:
        return Path(env_default).expanduser().resolve()
    fallback_path = default_db if default_db is not None else DEFAULT_DB
    return fallback_path.expanduser().resolve()


def dsn_for(target) -> str:
    if isinstance(target, PgConnection):
        return target.dsn
    if not isinstance(target, str):
        raise ValueError("非 PostgreSQL 目标没有连接串")
    text = target.strip()
    if text == POSTGRES_SENTINEL:
        env_dsn = os.environ.get("DATABASE_URL", "").strip()
        if not env_dsn:
            raise RuntimeError("未配置 DATABASE_URL 环境变量，无法连接 PostgreSQL")
        return env_dsn
    if text.startswith(("postgresql://", "postgres://")):
        return text
    raise ValueError("无效的 PostgreSQL 目标")


def cli_db_arg(target) -> str:
    """生成传递给子进程的 --db 参数；PostgreSQL 模式固定传 postgres，绝不将含密码 DSN 暴露在 argv。"""
    if is_postgres_target(target):
        return POSTGRES_SENTINEL
    return str(target)


def validate_schema_name(name: str, *, user_only: bool = False) -> str:
    if not isinstance(name, str):
        raise ValueError("Schema 名称须为字符串")
    if not user_only and (name == "public" or name == "research"):
        return name
    if len(name) > 5 and name.startswith("user_") and name[5:].isascii() and name[5:].isdigit():
        return name
    pattern = _USER_SCHEMA_RE if user_only else _VALID_SCHEMA_RE
    if not pattern.fullmatch(name):
        raise ValueError(f"非法的 Schema 标识：{name}")
    return name


@functools.lru_cache(maxsize=2048)
def _translate_sql(sql: str) -> str:
    """将 SQLite 风格的 ? 参数占位符转换为 psycopg 的 %s，并转义字面量百分号，跳过引号、美元引用与注释。

    性能优化：应用内 SQL 均为静态模板字符串，结合无占位符 O(1) 快速通道与 LRU 缓存将重复词法扫描降为 ~35ns C 字典命中。
    """
    if "?" not in sql and "%" not in sql:
        return sql
    out: list[str] = []
    in_single = False
    in_escape_single = False
    in_double = False
    in_line_comment = False
    block_comment_depth = 0
    dollar_tag: str | None = None
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_line_comment:
            out.append("%%" if ch == "%" else ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if block_comment_depth > 0:
            if ch == "/" and nxt == "*":
                out.append("/*")
                block_comment_depth += 1
                i += 2
                continue
            if ch == "*" and nxt == "/":
                out.append("*/")
                block_comment_depth -= 1
                i += 2
                continue
            out.append("%%" if ch == "%" else ch)
            i += 1
            continue
        if dollar_tag is not None:
            if sql.startswith(dollar_tag, i):
                out.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                continue
            out.append("%%" if ch == "%" else ch)
            i += 1
            continue
        if in_single:
            if in_escape_single and ch == "\\":
                if i + 1 < n:
                    out.append("\\")
                    out.append("%%" if nxt == "%" else nxt)
                    i += 2
                else:
                    out.append("\\")
                    i += 1
                continue
            if ch == "'":
                out.append("'")
                if nxt == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
                in_escape_single = False
                i += 1
                continue
            out.append("%%" if ch == "%" else ch)
            i += 1
            continue
        if in_double:
            if ch == '"':
                out.append('"')
                if nxt == '"':
                    out.append('"')
                    i += 2
                    continue
                in_double = False
                i += 1
                continue
            out.append("%%" if ch == "%" else ch)
            i += 1
            continue
        if ch == "-" and nxt == "-":
            out.append("--")
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            out.append("/*")
            block_comment_depth = 1
            i += 2
            continue
        if ch == "$":
            m = _DOLLAR_TAG_RE.match(sql, i)
            if m is not None:
                tag = m.group(0)
                out.append(tag)
                dollar_tag = tag
                i += len(tag)
                continue
        if ch in ("E", "e") and nxt == "'":
            prev = sql[i - 1] if i > 0 else ""
            if not (prev.isalnum() or prev in ("_", "$")):
                out.append(ch)
                out.append("'")
                in_single = True
                in_escape_single = True
                i += 2
                continue
        if ch == "'":
            out.append("'")
            in_single = True
            in_escape_single = False
            i += 1
            continue
        if ch == '"':
            out.append('"')
            in_double = True
            i += 1
            continue
        if ch == "%":
            out.append("%%")
            i += 1
            continue
        if ch == "?":
            if nxt in ("|", "&"):
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            out.append("%s")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


@functools.lru_cache(maxsize=512)
def _build_col_index(columns: tuple[str, ...]) -> dict[str, int]:
    """按列名元组签名缓存列下标映射，使同游标/同查询的数十万 PgRow 共享同一字典（零重复哈希表分配）。"""
    return {col: idx for idx, col in enumerate(columns)}


def _normalize_row_values(values: tuple) -> tuple:
    """仅当行内实际含有 BYTEA memoryview 时才拷贝转换，纯标量行零拷贝直通（memoryview 为不可继承 C final 类型）。"""
    mv = memoryview
    if type(values) is tuple:
        for v in values:
            if type(v) is mv:
                return tuple(bytes(x) if type(x) is mv else x for x in values)
        return values
    return tuple(bytes(x) if type(x) is mv else x for x in values)


class PgRow:
    """兼容 sqlite3.Row 的行对象：同时支持下标访问、列名访问、解包与 dict(row)。"""

    __slots__ = ("_columns", "_values", "_index")

    def __init__(
        self,
        columns: tuple[str, ...],
        values: tuple,
        index: dict[str, int] | None = None,
    ):
        self._columns = columns
        self._values = _normalize_row_values(values)
        self._index = _build_col_index(columns) if index is None else index

    @classmethod
    def _from_trusted(cls, columns: tuple[str, ...], values: tuple, index: dict[str, int]) -> "PgRow":
        obj = cls.__new__(cls)
        obj._columns = columns
        obj._values = values
        obj._index = index
        return obj

    def keys(self) -> tuple[str, ...]:
        return self._columns

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self):
        return iter(self._values)

    def __getitem__(self, key):
        if type(key) is int:
            return self._values[key]
        if type(key) is str:
            return self._values[self._index[key]]
        if isinstance(key, slice):
            return self._values[key]
        if isinstance(key, int):
            return self._values[key]
        if isinstance(key, str):
            return self._values[self._index[key]]
        raise TypeError(f"不支持的行索引类型：{type(key).__name__}")

    def __eq__(self, other) -> bool:
        if isinstance(other, PgRow):
            return self._values == other._values
        if isinstance(other, tuple):
            return self._values == other
        return NotImplemented

    def __repr__(self) -> str:
        pairs = ", ".join(f"{k}={v!r}" for k, v in zip(self._columns, self._values, strict=True))
        return f"PgRow({pairs})"


class PgCursor:
    """包装 psycopg Cursor，使 fetchone/fetchall/迭代均返回共享列索引的零冗余 PgRow。"""

    __slots__ = ("_raw", "_columns", "_index", "_may_have_bytea")

    def __init__(self, raw_cursor):
        self._raw = raw_cursor
        desc = raw_cursor.description if raw_cursor is not None else None
        if desc:
            cols = tuple(d.name for d in desc)
            self._columns: tuple[str, ...] = cols
            self._index: dict[str, int] = _build_col_index(cols)
            # PostgreSQL BYTEA OID=17, BYTEA[] OID=1001；若测试桩未提供整型 type_code 则保守开启逐行快速探测
            self._may_have_bytea = any(
                not isinstance(getattr(d, "type_code", None), int) or d.type_code in (17, 1001)
                for d in desc
            )
        else:
            self._columns = ()
            self._index = {}
            self._may_have_bytea = False

    @property
    def rowcount(self) -> int:
        return self._raw.rowcount if self._raw is not None else 0

    def _wrap(self, row):
        if row is None:
            return None
        if not self._may_have_bytea and type(row) is tuple:
            return PgRow._from_trusted(self._columns, row, self._index)
        return PgRow._from_trusted(self._columns, _normalize_row_values(row), self._index)

    def fetchone(self):
        if self._raw is None or not self._columns:
            return None
        return self._wrap(self._raw.fetchone())

    def fetchall(self) -> list[PgRow]:
        if self._raw is None or not self._columns:
            return []
        rows = self._raw.fetchall()
        if not rows:
            return []
        cols = self._columns
        idx = self._index
        mk = PgRow._from_trusted
        if not self._may_have_bytea:
            return [mk(cols, r if type(r) is tuple else tuple(r), idx) for r in rows]
        norm = _normalize_row_values
        return [mk(cols, norm(r), idx) for r in rows]

    def __iter__(self):
        if self._raw is None or not self._columns:
            return iter(())
        cols = self._columns
        idx = self._index
        mk = PgRow._from_trusted
        if not self._may_have_bytea:
            return (mk(cols, r if type(r) is tuple else tuple(r), idx) for r in self._raw)
        norm = _normalize_row_values
        return (mk(cols, norm(r), idx) for r in self._raw)

    def close(self) -> None:
        if self._raw is not None:
            self._raw.close()


def _connect_pg(dsn: str):
    """建立 autocommit PostgreSQL 连接；未显式指定时关闭 GSSAPI 探测并设 10s 连接超时，避免本机 libpq 卡顿。"""
    parsed = conninfo_to_dict(dsn)
    kwargs: dict[str, object] = {"autocommit": True}
    if "gssencmode" not in parsed:
        kwargs["gssencmode"] = "disable"
    if "connect_timeout" not in parsed:
        kwargs["connect_timeout"] = 10
    return psycopg.connect(dsn, **kwargs)


class _PgConnectionPool:
    """按 DSN 隔离的线程安全 PostgreSQL 连接池，限制空闲连接数与总并发活跃连接数，防耗尽 max_connections。"""

    def __init__(self, *, max_idle: int = 12, max_active: int = 40):
        self.max_idle = max_idle
        self.max_active = max_active
        self._lock = threading.Lock()
        self._idle: dict[str, deque] = {}
        self._sem = threading.BoundedSemaphore(max_active)

    def acquire_slot(self, timeout: float = 15.0) -> None:
        if not self._sem.acquire(timeout=timeout):
            raise psycopg.OperationalError("数据库连接池并发已满，请稍后重试")

    def release_slot(self) -> None:
        self._sem.release()

    def pop_idle(self, dsn: str):
        stale: list = []
        chosen = None
        with self._lock:
            bucket = self._idle.get(dsn)
            while bucket:
                cand = bucket.pop()
                if cand.closed or cand.broken:
                    stale.append(cand)
                    continue
                chosen = cand
                break
        for c in stale:
            c.close()
        return chosen

    def put_idle(self, dsn: str, raw_conn) -> None:
        if raw_conn.closed or raw_conn.broken:
            raw_conn.close()
            return
        overflow = None
        with self._lock:
            bucket = self._idle.get(dsn)
            if bucket is None:
                bucket = deque()
                self._idle[dsn] = bucket
            if len(bucket) < self.max_idle:
                bucket.append(raw_conn)
            else:
                overflow = raw_conn
        if overflow is not None:
            overflow.close()

    def idle_count(self, dsn: str | None = None) -> int:
        with self._lock:
            if dsn is not None:
                bucket = self._idle.get(dsn)
                return len(bucket) if bucket is not None else 0
            return sum(len(b) for b in self._idle.values())

    def clear(self, dsn: str | None = None) -> None:
        to_close: list = []
        with self._lock:
            if dsn is not None:
                bucket = self._idle.pop(dsn, None)
                if bucket is not None:
                    to_close.extend(bucket)
            else:
                for bucket in self._idle.values():
                    to_close.extend(bucket)
                self._idle.clear()
        for conn in to_close:
            conn.close()


_PG_POOL = _PgConnectionPool(max_idle=12, max_active=40)
# 研究库只读连接使用独立有界槽位，避免同线程持有主池槽位时再争抢 _PG_POOL._sem 引发嵌套借连自死锁。
_PG_RESEARCH_SLOTS = _PgConnectionPool(max_idle=0, max_active=16)


def clear_pg_pool(dsn: str | None = None) -> None:
    """清空指定 DSN 或全部空闲 PostgreSQL 连接池（供测试重置或停机清理使用）。"""
    _PG_POOL.clear(dsn)


class PgConnection:
    """兼容 sqlite3.Connection 常用契约的 PostgreSQL 连接封装。"""

    def __init__(
        self,
        dsn: str,
        *,
        search_path: tuple[str, ...] = ("public",),
        _raw_conn=None,
        _pool: _PgConnectionPool | None = None,
        _slot_pool: _PgConnectionPool | None = None,
        _owns_slot: bool = False,
    ):
        self.dsn = dsn
        self._pool = _pool
        self._slot_pool = _slot_pool if _slot_pool is not None else _pool
        self._owns_slot = _owns_slot
        self._tx_depth = 0
        self._manual_begin = False
        self._closed = False
        self._search_path: tuple[str, ...] = ("public",)
        self._local_search_path: tuple[str, ...] | None = None
        self._tx_search_paths: list[tuple[tuple[str, ...], tuple[str, ...] | None]] = []
        self._manual_saved_search_path: tuple[str, ...] | None = None
        try:
            self._conn = _connect_pg(dsn) if _raw_conn is None else _raw_conn
            self.set_search_path(*search_path)
        except BaseException:
            conn = getattr(self, "_conn", None)
            if conn is not None:
                conn.close()
            if self._owns_slot and self._slot_pool is not None:
                self._owns_slot = False
                self._slot_pool.release_slot()
            raise

    @property
    def search_path(self) -> tuple[str, ...]:
        return self._local_search_path if self._local_search_path is not None else self._search_path

    @property
    def current_schema(self) -> str:
        return self.search_path[0]

    @property
    def in_transaction(self) -> bool:
        return self._tx_depth > 0 or self._manual_begin

    def set_search_path(self, *schemas: str, local: bool = False) -> None:
        validated = tuple(validate_schema_name(s) for s in schemas)
        if not validated:
            raise ValueError("search_path 不能为空")
        scope = "SET LOCAL" if local else "SET"
        clause = ", ".join(validated)
        with self._conn.cursor() as cur:
            cur.execute(f"{scope} search_path TO {clause}")
            if validated[0].startswith("user_"):
                # 严禁不存在的 user_<id> schema 静默回退到 public 共享表，必须立即失败。
                cur.execute("SELECT current_schema()")
                actual = cur.fetchone()
                if actual is None or actual[0] != validated[0]:
                    cur.execute(f"{scope} search_path TO public")
                    if local:
                        self._local_search_path = ("public",)
                    else:
                        self._search_path = ("public",)
                        self._local_search_path = None
                    raise TenantWorkspaceError(f"用户独立空间 {validated[0]} 尚未就绪，已拒绝回退至共享空间")
        if local:
            self._local_search_path = validated
        else:
            self._search_path = validated
            self._local_search_path = None

    def rollback(self) -> None:
        raw = getattr(self, "_conn", None)
        saved_sp = None
        if self._manual_saved_search_path is not None:
            saved_sp = self._manual_saved_search_path
        elif self._tx_search_paths:
            saved_sp = self._tx_search_paths[0][0]
        need_rb = self._manual_begin or self._tx_depth > 0
        try:
            if raw is not None and not raw.closed and not raw.broken:
                tx_status = raw.info.transaction_status
                if need_rb or tx_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
                    with raw.cursor() as cur:
                        cur.execute("ROLLBACK")
        finally:
            self._manual_begin = False
            self._tx_depth = 0
            self._local_search_path = None
            self._tx_search_paths.clear()
            self._manual_saved_search_path = None
            if saved_sp is not None:
                self._search_path = saved_sp

    def execute(self, sql: str, params=None) -> PgCursor:
        no_params = params is None or (isinstance(params, (tuple, list)) and len(params) == 0)
        if no_params:
            stripped = sql.strip()
            if len(stripped) <= 32:
                upper = stripped.rstrip(";").strip().upper()
                if upper in {"BEGIN", "BEGIN IMMEDIATE", "BEGIN DEFERRED", "BEGIN EXCLUSIVE"}:
                    if not self._manual_begin and self._tx_depth == 0:
                        cur = self._conn.cursor()
                        cur.execute("BEGIN")
                        self._manual_begin = True
                        self._manual_saved_search_path = self._search_path
                        return PgCursor(cur)
                    return PgCursor(None)
                if upper == "COMMIT":
                    if self._manual_begin:
                        aborted = (
                            not self._conn.closed
                            and not self._conn.broken
                            and self._conn.info.transaction_status == TransactionStatus.INERROR
                        )
                        cur = self._conn.cursor()
                        cur.execute("ROLLBACK" if aborted else "COMMIT")
                        self._manual_begin = False
                        self._local_search_path = None
                        if aborted and self._manual_saved_search_path is not None:
                            self._search_path = self._manual_saved_search_path
                        self._manual_saved_search_path = None
                        return PgCursor(cur)
                    return PgCursor(None)
                if upper == "ROLLBACK":
                    if self._manual_begin:
                        cur = self._conn.cursor()
                        cur.execute("ROLLBACK")
                        self._manual_begin = False
                        self._local_search_path = None
                        if self._manual_saved_search_path is not None:
                            self._search_path = self._manual_saved_search_path
                            self._manual_saved_search_path = None
                        return PgCursor(cur)
                    return PgCursor(None)

        cur = self._conn.cursor()
        if no_params:
            cur.execute(sql)
        else:
            cur.execute(_translate_sql(sql), params if type(params) is tuple else tuple(params))
        return PgCursor(cur)

    def executemany(self, sql: str, seq_of_params) -> PgCursor:
        rows = [tuple(r) for r in seq_of_params]
        if not rows:
            return PgCursor(None)
        cur = self._conn.cursor()
        cur.executemany(_translate_sql(sql), rows)
        return PgCursor(cur)

    def __enter__(self) -> "PgConnection":
        saved = (self._search_path, self._local_search_path)
        if self._tx_depth == 0 and not self._manual_begin:
            with self._conn.cursor() as cur:
                cur.execute("BEGIN")
        else:
            sp = f"guanshi_sp_{self._tx_depth + 1}"
            with self._conn.cursor() as cur:
                cur.execute(f"SAVEPOINT {sp}")
        self._tx_search_paths.append(saved)
        self._tx_depth += 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._tx_depth <= 0:
            return
        self._tx_depth -= 1
        saved_sp, saved_local = self._tx_search_paths.pop() if self._tx_search_paths else (self._search_path, None)
        raw = getattr(self, "_conn", None)
        aborted = (
            raw is not None
            and not raw.closed
            and not raw.broken
            and raw.info.transaction_status == TransactionStatus.INERROR
        )
        should_rollback = exc_type is not None or aborted
        if self._tx_depth == 0 and not self._manual_begin:
            self._local_search_path = None
            if should_rollback:
                self._search_path = saved_sp
            with self._conn.cursor() as cur:
                cur.execute("ROLLBACK" if should_rollback else "COMMIT")
        else:
            sp = f"guanshi_sp_{self._tx_depth + 1}"
            with self._conn.cursor() as cur:
                if should_rollback:
                    self._search_path = saved_sp
                    self._local_search_path = saved_local
                    cur.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    cur.execute(f"RELEASE SAVEPOINT {sp}")
                else:
                    cur.execute(f"RELEASE SAVEPOINT {sp}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._local_search_path = None
        self._tx_search_paths.clear()
        self._manual_saved_search_path = None
        raw = self._conn
        try:
            if raw.closed or raw.broken:
                self._tx_depth = 0
                self._manual_begin = False
                raw.close()
                return
            tx_status = raw.info.transaction_status
            need_rollback = (
                self._manual_begin
                or self._tx_depth > 0
                or tx_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR)
            )
            self._manual_begin = False
            self._tx_depth = 0
            if need_rollback:
                try:
                    with raw.cursor() as cur:
                        cur.execute("ROLLBACK")
                except (psycopg.Error, OSError):
                    raw.close()
                    return
            if self._pool is None:
                raw.close()
                return
            if raw.closed or raw.broken or raw.info.transaction_status != TransactionStatus.IDLE:
                raw.close()
                return
            try:
                # 归还连接池前无条件重置 search_path，杜绝任何事务回滚导致的跨用户 Schema 残留。
                with raw.cursor() as cur:
                    cur.execute("SET search_path TO public")
                self._search_path = ("public",)
            except (psycopg.Error, OSError):
                raw.close()
                return
            self._pool.put_idle(self.dsn, raw)
        finally:
            if self._owns_slot and self._slot_pool is not None:
                self._owns_slot = False
                self._slot_pool.release_slot()


def connect_sqlite(path: Path | str) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=40, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _acquire_pooled_pg(dsn: str, schemas: tuple[str, ...]) -> PgConnection:
    """从连接池借用有界并发槽位和 PostgreSQL 连接；若空闲连接已断连则丢弃并透明重连一次。"""
    _PG_POOL.acquire_slot()
    raw_conn = _PG_POOL.pop_idle(dsn)
    if raw_conn is not None:
        try:
            return PgConnection(
                dsn, search_path=schemas, _raw_conn=raw_conn, _pool=_PG_POOL, _owns_slot=True
            )
        except (psycopg.OperationalError, psycopg.InterfaceError, OSError):
            # 池中空闲连接已被服务端关闭，清空同 DSN 陈旧连接后重新占用槽位并建连。
            _PG_POOL.clear(dsn)
            _PG_POOL.acquire_slot()
    return PgConnection(dsn, search_path=schemas, _pool=_PG_POOL, _owns_slot=True)


def connect(target, *, user_schema: str | None = None, research: bool = False):
    """按目标类型打开 SQLite 或 PostgreSQL 连接。"""
    if is_postgres_target(target):
        dsn = dsn_for(target)
        if research:
            # 研究库只读连接直连直关（不回池污染常规事务连接），使用独立有界槽位控制并发，防止嵌套借连自死锁。
            _PG_RESEARCH_SLOTS.acquire_slot()
            return PgConnection(
                dsn, search_path=("research",), _pool=None, _slot_pool=_PG_RESEARCH_SLOTS, _owns_slot=True
            )
        schemas = (
            (validate_schema_name(user_schema, user_only=True), "public")
            if user_schema is not None
            else ("public",)
        )
        return _acquire_pooled_pg(dsn, schemas)
    if research:
        db = sqlite3.connect(Path(target).expanduser().resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db
    return connect_sqlite(target)


_SQLITE_SP_SEQ = 0
_SQLITE_SP_LOCK = threading.Lock()


@contextmanager
def transaction(db):
    if is_postgres_conn(db):
        with db:
            yield
        return
    if db.in_transaction:
        global _SQLITE_SP_SEQ
        with _SQLITE_SP_LOCK:
            _SQLITE_SP_SEQ += 1
            sp = f"guanshi_sq_sp_{_SQLITE_SP_SEQ}"
        db.execute(f"SAVEPOINT {sp}")
        try:
            yield
        except BaseException:
            db.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            db.execute(f"RELEASE SAVEPOINT {sp}")
            raise
        db.execute(f"RELEASE SAVEPOINT {sp}")
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


@contextmanager
def read_snapshot(db):
    """在无写锁前提下提供跨多条 SELECT 的一致性读快照（SQLite 用 DEFERRED，PostgreSQL 用 REPEATABLE READ READ ONLY）。"""
    if is_postgres_conn(db):
        if db._tx_depth > 0 or db._manual_begin:
            yield
            return
        with db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield
        return
    if db.in_transaction:
        yield
        return
    db.execute("BEGIN DEFERRED")
    try:
        yield
    finally:
        if db.in_transaction:
            db.rollback()


def has_table(db, name: str, *, current_schema_only: bool = False) -> bool:
    if is_postgres_conn(db):
        if current_schema_only:
            row = db.execute(
                "SELECT 1 FROM pg_tables WHERE schemaname = current_schema() AND tablename = ? LIMIT 1",
                (name,),
            ).fetchone()
            return row is not None
        row = db.execute(
            "SELECT 1 FROM pg_tables WHERE schemaname = ANY(current_schemas(false)) AND tablename = ? LIMIT 1",
            (name,),
        ).fetchone()
        return row is not None
    row = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def list_tables(db) -> set[str]:
    if is_postgres_conn(db):
        rows = db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = ANY(current_schemas(false))"
        ).fetchall()
        return {str(r[0]) for r in rows}
    rows = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r[0]) for r in rows}


@contextmanager
def advisory_lock(target, key_id: int, *, non_blocking: bool = False):
    """使用 PostgreSQL 会话级咨询锁串行化采集或研究库构建任务。"""
    dsn = dsn_for(target)
    conn = _connect_pg(dsn)
    acquired = False
    try:
        with conn.cursor() as cur:
            if non_blocking:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (key_id,))
                acquired = bool(cur.fetchone()[0])
                if not acquired:
                    raise BlockingIOError("另一个研究库任务正在运行")
            else:
                cur.execute("SELECT pg_advisory_lock(%s)", (key_id,))
                acquired = True
        yield
    finally:
        if acquired:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (key_id,))
            except psycopg.Error:
                pass
        conn.close()


def _create_immutable_trigger_fn(db: PgConnection) -> None:
    db.execute(
        """
        CREATE OR REPLACE FUNCTION public.guanshi_abort_immutable()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION '%', TG_ARGV[0] USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$ LANGUAGE plpgsql
        """
    )


def _create_personal_tables_pg(db: PgConnection, schema: str) -> None:
    """在指定 schema（public 兜底或独立 user_<id>）下幂等创建个人私有空间表结构。"""
    s = validate_schema_name(schema)
    statements = (
        f"""
        CREATE TABLE IF NOT EXISTS {s}.subscriptions(
            name TEXT PRIMARY KEY
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.watchlist(
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            added_date TEXT NOT NULL REFERENCES public.archives(day),
            horizon INTEGER NOT NULL,
            reason TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.decision_notes(
            id BIGSERIAL PRIMARY KEY,
            report_date TEXT NOT NULL REFERENCES public.archives(day),
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            horizon INTEGER NOT NULL CHECK (horizon IN (5, 20, 120)),
            stance TEXT NOT NULL CHECK (stance IN ('watch', 'skip', 'simulate')),
            reason_tag TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            report_sha256 TEXT NOT NULL,
            is_retrospective INTEGER NOT NULL CHECK (is_retrospective IN (0, 1)),
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            UNIQUE(report_date, code, horizon)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.ledger_days(
            day TEXT PRIMARY KEY,
            prev_day TEXT NOT NULL,
            forward INTEGER NOT NULL CHECK (forward IN (0, 1)),
            consecutive INTEGER NOT NULL CHECK (consecutive IN (0, 1)),
            recorded_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE OR REPLACE TRIGGER trg_ledger_days_immutable_upd
        BEFORE UPDATE ON {s}.ledger_days
        FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('已归档账本日期记录不可篡改')
        """,
        f"""
        CREATE OR REPLACE TRIGGER trg_ledger_days_immutable_del
        BEFORE DELETE ON {s}.ledger_days
        FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('已归档账本日期记录不可删除')
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.manual_account(
            id INTEGER PRIMARY KEY CHECK (id = 1),
            cash_cents BIGINT NOT NULL CHECK (cash_cents >= 0),
            position_cap_pct INTEGER NOT NULL CHECK (position_cap_pct BETWEEN 1 AND 100)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.manual_lots(
            id BIGSERIAL PRIMARY KEY,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            acquired_date TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            cost_cents BIGINT NOT NULL CHECK (cost_cents >= 0),
            last_date TEXT NOT NULL,
            last_close_cents BIGINT NOT NULL,
            last_adj_factor DOUBLE PRECISION,
            ex_rights_tainted INTEGER NOT NULL DEFAULT 0 CHECK (ex_rights_tainted IN (0, 1))
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.manual_orders(
            id BIGSERIAL PRIMARY KEY,
            submitted_date TEXT NOT NULL,
            submitted_at TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            reserved_cents BIGINT NOT NULL DEFAULT 0 CHECK (reserved_cents >= 0),
            status TEXT NOT NULL CHECK (status IN ('pending', 'filled', 'expired', 'cancelled')),
            settled_date TEXT,
            fill_price_cents BIGINT,
            fee_cents BIGINT,
            message TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.corporate_actions(
            id BIGSERIAL PRIMARY KEY,
            code TEXT NOT NULL,
            announce_date TEXT,
            record_date TEXT,
            ex_date TEXT NOT NULL,
            pay_date TEXT,
            cash_per_10_cents BIGINT NOT NULL DEFAULT 0 CHECK (cash_per_10_cents >= 0),
            bonus_per_10 DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (bonus_per_10 >= 0.0),
            transfer_per_10 DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (transfer_per_10 >= 0.0),
            tax_cents BIGINT CHECK (tax_cents IS NULL OR tax_cents >= 0),
            source_note TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(code, ex_date)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.ledger_events(
            id BIGSERIAL PRIMARY KEY,
            action_id BIGINT NOT NULL REFERENCES {s}.corporate_actions(id),
            lot_id BIGINT NOT NULL,
            code TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            pay_date TEXT,
            old_quantity INTEGER NOT NULL CHECK (old_quantity > 0),
            added_shares INTEGER NOT NULL DEFAULT 0 CHECK (added_shares >= 0),
            gross_dividend_cents BIGINT NOT NULL DEFAULT 0 CHECK (gross_dividend_cents >= 0),
            tax_cents BIGINT CHECK (tax_cents IS NULL OR tax_cents >= 0),
            cash_settled INTEGER NOT NULL DEFAULT 0 CHECK (cash_settled IN (0, 1)),
            created_at TEXT NOT NULL,
            UNIQUE(action_id, lot_id)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.manual_lot_breaks(
            lot_id BIGINT NOT NULL,
            break_date TEXT NOT NULL,
            resolved_action_id BIGINT,
            PRIMARY KEY(lot_id, break_date)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {s}.dividend_settlements(
            action_id BIGINT PRIMARY KEY REFERENCES {s}.corporate_actions(id),
            code TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            pay_date TEXT,
            gross_dividend_cents BIGINT NOT NULL DEFAULT 0 CHECK (gross_dividend_cents >= 0),
            tax_cents BIGINT CHECK (tax_cents IS NULL OR tax_cents >= 0),
            settled_gross_cents BIGINT NOT NULL DEFAULT 0 CHECK (settled_gross_cents >= 0),
            deducted_tax_cents BIGINT NOT NULL DEFAULT 0 CHECK (deducted_tax_cents >= 0),
            cash_settled INTEGER NOT NULL DEFAULT 0 CHECK (cash_settled IN (0, 1)),
            updated_at TEXT NOT NULL
        )
        """,
    )
    for sql in statements:
        db.execute(sql)
    db.execute(
        f"INSERT INTO {s}.manual_account(id, cash_cents, position_cap_pct) VALUES(1, 10000000, 25) ON CONFLICT(id) DO NOTHING"
    )
    import workbench_v2
    for v2_sql in workbench_v2.v2_personal_ddl(s, pg=True):
        db.execute(v2_sql)
    prev_local = db._local_search_path
    prev_session = db._search_path
    use_local = db.in_transaction
    target_sp = (s, "public") if s != "public" else ("public",)
    db.set_search_path(*target_sp, local=use_local)
    try:
        workbench_v2._ensure_v2_columns_locked(db, s, pg=True)
    finally:
        raw_conn = getattr(db, "_conn", None)
        tx_in_error = (
            raw_conn is not None
            and not raw_conn.closed
            and not raw_conn.broken
            and raw_conn.info.transaction_status == TransactionStatus.INERROR
        )
        if not tx_in_error:
            if use_local:
                restore_sp = prev_local if prev_local is not None else prev_session
                db.set_search_path(*restore_sp, local=True)
            else:
                db.set_search_path(*prev_session, local=False)


def init_pg_core(db: PgConnection) -> None:
    """幂等初始化 PostgreSQL public 共享表、自动模拟账本表、认证表与默认个人表。"""
    import workbench_v2
    workbench_v2.invalidate_v2_schema_cache(db.dsn)
    with db:
        _create_immutable_trigger_fn(db)
        shared_statements = (
            """
            CREATE TABLE IF NOT EXISTS public.archives(
                day TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                strategy TEXT NOT NULL,
                created TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                verified INTEGER NOT NULL,
                origin TEXT NOT NULL,
                snapshot BYTEA NOT NULL,
                compact BYTEA NOT NULL,
                report BYTEA NOT NULL
            )
            """,
            """
            CREATE OR REPLACE TRIGGER archive_immutable_update
            BEFORE UPDATE ON public.archives
            FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('日报已封存')
            """,
            """
            CREATE OR REPLACE TRIGGER archive_immutable_delete
            BEFORE DELETE ON public.archives
            FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('日报已封存')
            """,
            """
            CREATE TABLE IF NOT EXISTS public.attempts(
                id BIGSERIAL PRIMARY KEY,
                day TEXT NOT NULL,
                at TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.holdouts(
                id BIGSERIAL PRIMARY KEY,
                starts TEXT NOT NULL,
                ends TEXT NOT NULL,
                registered TEXT NOT NULL,
                fingerprint TEXT NOT NULL
            )
            """,
            """
            CREATE OR REPLACE TRIGGER holdout_immutable_update
            BEFORE UPDATE ON public.holdouts
            FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('验证区间已登记')
            """,
            """
            CREATE OR REPLACE TRIGGER holdout_immutable_delete
            BEFORE DELETE ON public.holdouts
            FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('验证区间已登记')
            """,
            """
            CREATE TABLE IF NOT EXISTS public.fundamentals(
                code TEXT NOT NULL,
                day TEXT NOT NULL,
                fetched TEXT NOT NULL,
                result BYTEA NOT NULL,
                PRIMARY KEY(code, day)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.strategy_settings(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                budget DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.research_experiments(
                id TEXT PRIMARY KEY,
                asof TEXT NOT NULL,
                horizon INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                created TEXT NOT NULL,
                result BYTEA NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.list_versions(
                name TEXT NOT NULL,
                starts TEXT NOT NULL,
                members TEXT NOT NULL,
                PRIMARY KEY(name, starts)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.trading_calendar(
                day TEXT PRIMARY KEY,
                is_open INTEGER NOT NULL CHECK (is_open IN (0, 1)),
                source TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.runtime_state(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                stage TEXT,
                day TEXT,
                status TEXT,
                message TEXT,
                next_retry_at TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.selection_observations(
                day TEXT NOT NULL, version TEXT NOT NULL, recorded_at TEXT NOT NULL,
                revision TEXT NOT NULL, ranking TEXT NOT NULL, PRIMARY KEY(day, version)
            )
            """,
            """
            CREATE OR REPLACE TRIGGER selection_immutable
            BEFORE UPDATE OR DELETE ON public.selection_observations
            FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('前瞻排名已封存')
            """,
            """
            CREATE TABLE IF NOT EXISTS public.industry_classifications(
                code TEXT NOT NULL,
                standard TEXT NOT NULL,
                industry TEXT NOT NULL,
                effective_date TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY(code, standard, effective_date)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.pending_backfill_days(
                day TEXT PRIMARY KEY,
                discovered_at TEXT NOT NULL,
                last_error TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.challengers(
                through TEXT PRIMARY KEY,
                dataset_sha256 TEXT NOT NULL,
                artifact TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.pool_archives(
                id BIGSERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                day TEXT NOT NULL,
                stock_count INTEGER NOT NULL CHECK (stock_count > 0),
                members_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload BYTEA NOT NULL,
                UNIQUE(name, day)
            )
            """,
            """
            CREATE OR REPLACE TRIGGER trg_pool_archives_immutable_upd
            BEFORE UPDATE ON public.pool_archives
            FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('已归档扩展名单快照不可覆盖修改')
            """,
            """
            CREATE OR REPLACE TRIGGER trg_pool_archives_immutable_del
            BEFORE DELETE ON public.pool_archives
            FOR EACH ROW EXECUTE FUNCTION public.guanshi_abort_immutable('已归档扩展名单快照不可删除')
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auto_ledgers(
                horizon INTEGER PRIMARY KEY CHECK (horizon IN (5, 20, 120)),
                cash_cents BIGINT NOT NULL CHECK (cash_cents >= 0),
                peak_equity_cents BIGINT NOT NULL CHECK (peak_equity_cents > 0),
                max_drawdown DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (max_drawdown >= 0.0),
                has_equity_marks INTEGER NOT NULL DEFAULT 0 CHECK (has_equity_marks IN (0, 1)),
                gap_tainted INTEGER NOT NULL DEFAULT 0 CHECK (gap_tainted IN (0, 1))
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auto_periods(
                id BIGSERIAL PRIMARY KEY,
                horizon INTEGER NOT NULL REFERENCES public.auto_ledgers(horizon),
                signal_date TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('entering', 'holding', 'exiting', 'completed', 'unresolved')),
                start_equity_cents BIGINT NOT NULL,
                end_equity_cents BIGINT,
                exit_date TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auto_lots(
                id BIGSERIAL PRIMARY KEY,
                horizon INTEGER NOT NULL REFERENCES public.auto_ledgers(horizon),
                period_id BIGINT NOT NULL REFERENCES public.auto_periods(id),
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                acquired_date TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                held_sessions INTEGER NOT NULL DEFAULT 0 CHECK (held_sessions >= 0),
                last_date TEXT NOT NULL,
                last_close_cents BIGINT NOT NULL,
                last_adj_factor DOUBLE PRECISION
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auto_orders(
                id BIGSERIAL PRIMARY KEY,
                horizon INTEGER NOT NULL REFERENCES public.auto_ledgers(horizon),
                period_id BIGINT NOT NULL REFERENCES public.auto_periods(id),
                submitted_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                status TEXT NOT NULL CHECK (status IN ('pending', 'filled', 'expired')),
                settled_date TEXT,
                fill_price_cents BIGINT,
                fee_cents BIGINT,
                message TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auto_sizing(
                order_id BIGINT PRIMARY KEY REFERENCES public.auto_orders(id),
                budget_cents BIGINT NOT NULL,
                signal_price_cents BIGINT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auto_records(
                id BIGSERIAL PRIMARY KEY,
                horizon INTEGER NOT NULL REFERENCES public.auto_ledgers(horizon),
                day TEXT NOT NULL,
                detail TEXT NOT NULL
            )
            """,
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
            """,
            """
            ALTER TABLE public.auth_users
            ADD COLUMN IF NOT EXISTS ai_enabled INTEGER NOT NULL DEFAULT 1 CHECK (ai_enabled IN (0, 1))
            """,
            """
            ALTER TABLE public.auth_users
            ADD COLUMN IF NOT EXISTS ai_quota_usd DOUBLE PRECISION NOT NULL DEFAULT 20.0 CHECK (ai_quota_usd >= 0.0)
            """,
            """
            ALTER TABLE public.auth_users
            ADD COLUMN IF NOT EXISTS ai_spent_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (ai_spent_usd >= 0.0)
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auth_sessions(
                token_hash TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES public.auth_users(id) ON DELETE CASCADE,
                csrf_token TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                user_agent TEXT NOT NULL DEFAULT ''
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id ON public.auth_sessions(user_id)
            """,
            """
            CREATE TABLE IF NOT EXISTS public.auth_settings(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                registration_mode TEXT NOT NULL CHECK (registration_mode IN ('invite', 'closed')),
                invite_code_hash TEXT NOT NULL,
                invite_code_plain TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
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
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_auth_ai_usage_user_created ON public.auth_ai_usage(user_id, created_at DESC)
            """,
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
            """,
            """
            CREATE TABLE IF NOT EXISTS public.llm_settings(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        )
        for sql in shared_statements:
            db.execute(sql)
        import auth_service
        auth_service.invalidate_auth_schema_cache(db.dsn)
        for horizon in (5, 20, 120):
            db.execute(
                """
                INSERT INTO public.auto_ledgers(horizon, cash_cents, peak_equity_cents, max_drawdown, has_equity_marks, gap_tainted)
                VALUES(?, 10000000, 10000000, 0.0, 0, 0)
                ON CONFLICT(horizon) DO NOTHING
                """,
                (horizon,),
            )
        _create_personal_tables_pg(db, "public")
        existing_schemas = db.execute(
            "SELECT schema_name FROM public.auth_users WHERE schema_name IS NOT NULL"
        ).fetchall()
        for r in existing_schemas:
            u_schema = validate_schema_name(str(r[0]), user_only=True)
            db.execute(f"CREATE SCHEMA IF NOT EXISTS {u_schema}")
            _create_personal_tables_pg(db, u_schema)


def init_pg_user_schema(db: PgConnection, schema_name: str, *, sync_ledger_days: bool = True) -> None:
    """为单个注册用户创建独立个人空间 Schema，并同步既有归档时间线以保证后续手动委托连续撮合。"""
    import workbench_v2
    s = validate_schema_name(schema_name, user_only=True)
    workbench_v2.invalidate_v2_schema_cache(db.dsn, s)
    with db:
        _create_immutable_trigger_fn(db)
        db.execute(f"CREATE SCHEMA IF NOT EXISTS {s}")
        _create_personal_tables_pg(db, s)
        if sync_ledger_days:
            db.execute(
                f"""
                INSERT INTO {s}.ledger_days(day, prev_day, forward, consecutive, recorded_at)
                SELECT day, prev_day, forward, consecutive, recorded_at FROM public.ledger_days
                ON CONFLICT(day) DO NOTHING
                """
            )


def init_pg_research(db: PgConnection) -> None:
    """幂等初始化 PostgreSQL research Schema 下的历史研究库表结构。"""
    with db:
        db.execute("CREATE SCHEMA IF NOT EXISTS research")
        statements = (
            """
            CREATE TABLE IF NOT EXISTS research.build_state(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                pid INTEGER,
                status TEXT,
                error TEXT,
                revision TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.extension(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                pid INTEGER,
                target TEXT,
                status TEXT,
                error TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.quality(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                revision TEXT NOT NULL,
                slots INTEGER,
                priced INTEGER,
                amount INTEGER,
                turnover INTEGER,
                pe INTEGER,
                pb INTEGER,
                missing_etf INTEGER
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.span(
                start TEXT,
                "end" TEXT,
                warmup_start TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.calendar(
                date TEXT PRIMARY KEY,
                previous TEXT,
                week TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.weeks(
                week TEXT PRIMARY KEY,
                anchor TEXT NOT NULL,
                stamp TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.members(
                stamp TEXT,
                code TEXT,
                name TEXT NOT NULL,
                PRIMARY KEY(stamp, code)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.zz500_weeks(
                week TEXT PRIMARY KEY,
                anchor TEXT NOT NULL,
                stamp TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.zz500_members(
                stamp TEXT,
                code TEXT,
                name TEXT NOT NULL,
                PRIMARY KEY(stamp, code)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.symbols(
                code TEXT PRIMARY KEY,
                done INTEGER NOT NULL DEFAULT 0
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.securities(
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                ipo_date TEXT NOT NULL,
                out_date TEXT NOT NULL,
                security_type TEXT NOT NULL,
                status TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.gap_notes(
                date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                reason TEXT NOT NULL,
                evidence TEXT NOT NULL,
                PRIMARY KEY(date, code)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.revision_notes(
                id BIGSERIAL PRIMARY KEY,
                detected_at TEXT NOT NULL,
                date TEXT NOT NULL,
                code TEXT NOT NULL,
                kind TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                source TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.bars(
                date TEXT,
                code TEXT,
                open DOUBLE PRECISION,
                high DOUBLE PRECISION,
                low DOUBLE PRECISION,
                close DOUBLE PRECISION,
                previous_close DOUBLE PRECISION,
                adjusted_close DOUBLE PRECISION,
                back_adjust_factor DOUBLE PRECISION,
                amount DOUBLE PRECISION,
                volume DOUBLE PRECISION,
                turnover DOUBLE PRECISION,
                pe_ttm DOUBLE PRECISION,
                pb DOUBLE PRECISION,
                tradable INTEGER NOT NULL,
                is_st INTEGER NOT NULL,
                PRIMARY KEY(date, code)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_bars_code_date ON research.bars(code, date)
            """,
            """
            CREATE TABLE IF NOT EXISTS research.industries(
                code TEXT NOT NULL,
                effective_date TEXT NOT NULL,
                industry TEXT NOT NULL,
                classification TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY(code, effective_date)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS research.financials(
                code TEXT NOT NULL,
                stat_date TEXT NOT NULL,
                pub_date TEXT NOT NULL,
                roe_ytd_pct DOUBLE PRECISION,
                gp_margin_pct DOUBLE PRECISION,
                np_margin_pct DOUBLE PRECISION,
                net_profit_yuan DOUBLE PRECISION,
                mb_revenue_yuan DOUBLE PRECISION,
                revenue_yoy_pct DOUBLE PRECISION,
                net_profit_yoy_pct DOUBLE PRECISION,
                parent_profit_yoy_pct DOUBLE PRECISION,
                eps_yoy_pct DOUBLE PRECISION,
                equity_yoy_pct DOUBLE PRECISION,
                ocf_per_share DOUBLE PRECISION,
                cfo_to_or_pct DOUBLE PRECISION,
                debt_ratio_pct DOUBLE PRECISION,
                PRIMARY KEY(code, stat_date, pub_date)
            )
            """,
            """
            ALTER TABLE research.financials ADD COLUMN IF NOT EXISTS ocf_per_share DOUBLE PRECISION
            """,
            """
            ALTER TABLE research.financials ADD COLUMN IF NOT EXISTS cfo_to_or_pct DOUBLE PRECISION
            """,
            """
            ALTER TABLE research.financials ADD COLUMN IF NOT EXISTS debt_ratio_pct DOUBLE PRECISION
            """,
            """
            CREATE TABLE IF NOT EXISTS research.enrichment_state(
                code TEXT NOT NULL,
                scope TEXT NOT NULL,
                through_date TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(code, scope)
            )
            """,
        )
        for sql in statements:
            db.execute(sql)
