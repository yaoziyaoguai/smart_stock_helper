"""观市 2.1 个人工作台核心业务：自选体检、板块穿透与多维选股雷达、7×24 仿真实券商模拟盘（含条件单/OCO/除权校准/券商持仓导入）、行为归因与风险相关性、每日复盘、Webhook 推送及 Tool-Calling AI 投研副驾。"""
from __future__ import annotations

import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from datetime import date, datetime, timedelta
import hashlib
import hmac
import http.client
from http.client import HTTPException
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import auth_service
import db_backend
import llm_provider
import market_feed
import quant_v2

SHANGHAI = ZoneInfo("Asia/Shanghai")

DEFAULT_INITIAL_CASH = 1_000_000.0
MIN_INITIAL_CASH = 10_000.0
MAX_INITIAL_CASH = 100_000_000.0

STARTER_WATCHLIST = (
    ("sh.600519", "贵州茅台", "消费龙头锚定"),
    ("sz.300750", "宁德时代", "锂电景气核心"),
    ("sz.002594", "比亚迪", "新能源整车龙头"),
    ("sh.688256", "寒武纪", "国产算力芯片代表"),
    ("sh.600036", "招商银行", "高股息银行基准"),
)

PLAN_DIRECTIONS = {
    "buy_dip": {"label": "回踩低吸", "side": "buy"},
    "buy_breakout": {"label": "突破追入", "side": "buy"},
    "take_profit": {"label": "冲高止盈", "side": "sell"},
    "stop_loss": {"label": "破位止损", "side": "sell"},
    "watch": {"label": "观察等待", "side": None},
}

COND_ORDER_TYPES = {
    "stop_loss": {"label": "破位止损", "side": "sell"},
    "take_profit": {"label": "目标止盈", "side": "sell"},
    "trailing_stop": {"label": "移动跟踪止盈", "side": "sell"},
    "breakout_buy": {"label": "突破追买", "side": "buy"},
}

ALERT_CHANNELS = {
    "feishu": "飞书群机器人",
    "wecom": "企业微信机器人",
    "dingtalk": "钉钉群机器人",
    "bark": "Bark (iOS 推送)",
    "telegram": "Telegram Bot",
    "webhook": "通用 JSON Webhook",
}

_V2_SCHEMA_LOCK = threading.Lock()
_V2_SCHEMA_READY: set[tuple] = set()
_BENCH_META_LOCK = threading.Lock()
_BENCH_PREV_DAY: dict[str, str] = {}
_PLAN_CONVERT_LOCK = threading.Lock()
_EXEC = ThreadPoolExecutor(max_workers=24, thread_name_prefix="guanshi-v2")
_ALERT_EXEC = market_feed._DaemonThreadPoolExecutor(max_workers=4, thread_name_prefix="guanshi-alert")


def _prev_weekday_str(day_str: str) -> str:
    d = date.fromisoformat(day_str) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def _v2_schema_cache_key(db) -> tuple | None:
    if db_backend.is_postgres_conn(db):
        return ("pg", db.dsn, db.current_schema)
    row = db.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2]:
        return None
    resolved = str(Path(row[2]).resolve())
    try:
        st = os.stat(resolved)
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    return ("sqlite", resolved, st.st_dev, st.st_ino)


def invalidate_v2_schema_cache(dsn_or_path: str | Path | None = None, schema: str | None = None) -> None:
    """清理已缓存的 v2 表初始化标记（用于测试库重建或 Schema 重置）。"""
    with _V2_SCHEMA_LOCK:
        if dsn_or_path is None:
            _V2_SCHEMA_READY.clear()
            return
        if isinstance(dsn_or_path, str) and db_backend.is_postgres_target(dsn_or_path):
            dsn = db_backend.dsn_for(dsn_or_path)
            stale = {
                k for k in _V2_SCHEMA_READY
                if k[0] == "pg" and k[1] == dsn and (schema is None or k[2] == schema)
            }
        else:
            resolved = str(Path(dsn_or_path).expanduser().resolve())
            stale = {k for k in _V2_SCHEMA_READY if k[0] == "sqlite" and k[1] == resolved}
        _V2_SCHEMA_READY.difference_update(stale)


def _now_iso(feed: market_feed.MarketFeed | None = None) -> str:
    dt = feed._now() if feed is not None else datetime.now(SHANGHAI)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _next_weekday_str(day_str: str) -> str:
    d = date.fromisoformat(day_str) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def v2_personal_ddl(schema_prefix: str = "", *, pg: bool = False) -> tuple[str, ...]:
    """生成 PostgreSQL（带 schema 前缀）或 SQLite 兼容的 2.0/2.1 个人业务表 DDL。"""
    p = f"{schema_prefix}." if schema_prefix else ""
    id_col = "BIGSERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    num_t = "DOUBLE PRECISION" if pg else "REAL"
    return (
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_account(
            id INTEGER PRIMARY KEY CHECK (id = 1),
            initial_cash {num_t} NOT NULL CHECK (initial_cash > 0),
            cash {num_t} NOT NULL CHECK (cash >= 0),
            seeded_watchlist INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_watchlist(
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            added_price {num_t},
            added_at TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_positions(
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            locked_today_qty INTEGER NOT NULL DEFAULT 0 CHECK (locked_today_qty >= 0),
            locked_date TEXT NOT NULL,
            corp_baseline_date TEXT NOT NULL DEFAULT '',
            avg_cost {num_t} NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_orders(
            id {id_col},
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
            order_type TEXT NOT NULL CHECK (order_type IN ('market', 'limit')),
            limit_price {num_t},
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            frozen_cash {num_t} NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL CHECK (status IN ('pending', 'filled', 'cancelled', 'rejected')),
            filled_price {num_t},
            filled_amount {num_t},
            fee {num_t},
            realized_pnl {num_t},
            submitted_at TEXT NOT NULL,
            submitted_trade_date TEXT NOT NULL,
            filled_trade_date TEXT,
            corp_basis_date TEXT,
            settled_at TEXT,
            note TEXT NOT NULL DEFAULT ''
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_equity_curve(
            day TEXT PRIMARY KEY,
            total_assets {num_t} NOT NULL,
            cash {num_t} NOT NULL,
            market_value {num_t} NOT NULL,
            nav {num_t} NOT NULL,
            benchmark_close {num_t},
            benchmark_nav {num_t},
            updated_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_trade_plans(
            id {id_col},
            plan_date TEXT NOT NULL,
            target_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('buy_dip', 'buy_breakout', 'take_profit', 'stop_loss', 'watch')),
            trigger_price {num_t},
            stop_price {num_t},
            quantity INTEGER,
            rationale TEXT NOT NULL DEFAULT '',
            linked_order_id BIGINT,
            outcome_status TEXT NOT NULL DEFAULT 'pending',
            outcome_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_ai_cache(
            cache_key TEXT PRIMARY KEY,
            trade_date TEXT NOT NULL,
            model TEXT NOT NULL,
            source TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_quant_bots(
            id {id_col},
            name TEXT NOT NULL,
            strategy_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
            pool TEXT NOT NULL,
            initial_cash {num_t} NOT NULL CHECK (initial_cash > 0),
            cash {num_t} NOT NULL CHECK (cash >= 0),
            params_json TEXT NOT NULL,
            started_date TEXT NOT NULL,
            last_run_date TEXT,
            last_rebalance_date TEXT,
            last_synced_at TEXT NOT NULL,
            regime_state TEXT NOT NULL DEFAULT 'risk_on',
            regime_note TEXT NOT NULL DEFAULT '',
            realized_pnl {num_t} NOT NULL DEFAULT 0.0,
            peak_equity {num_t} NOT NULL CHECK (peak_equity > 0),
            max_drawdown_pct {num_t} NOT NULL DEFAULT 0.0,
            total_trades INTEGER NOT NULL DEFAULT 0,
            win_trades INTEGER NOT NULL DEFAULT 0,
            closed_trades INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_quant_positions(
            bot_id BIGINT NOT NULL REFERENCES {p}v2_quant_bots(id) ON DELETE CASCADE,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            avg_cost {num_t} NOT NULL,
            opened_date TEXT NOT NULL,
            last_buy_date TEXT NOT NULL,
            highest_price {num_t} NOT NULL,
            stop_price {num_t},
            entry_reason TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(bot_id, code)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_quant_orders(
            id {id_col},
            bot_id BIGINT NOT NULL REFERENCES {p}v2_quant_bots(id) ON DELETE CASCADE,
            trade_date TEXT NOT NULL,
            signal_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
            quantity INTEGER NOT NULL CHECK (quantity >= 0),
            exec_price {num_t} NOT NULL,
            amount {num_t} NOT NULL,
            fee {num_t} NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL CHECK (status IN ('filled', 'skipped')),
            realized_pnl {num_t},
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_quant_nav(
            bot_id BIGINT NOT NULL REFERENCES {p}v2_quant_bots(id) ON DELETE CASCADE,
            day TEXT NOT NULL,
            equity {num_t} NOT NULL,
            cash {num_t} NOT NULL,
            market_value {num_t} NOT NULL,
            return_pct {num_t} NOT NULL,
            benchmark_close {num_t},
            benchmark_return_pct {num_t},
            position_count INTEGER NOT NULL DEFAULT 0,
            regime_note TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(bot_id, day)
        )
        """,
        f"CREATE INDEX IF NOT EXISTS idx_v2_quant_orders_bot_id ON {p}v2_quant_orders(bot_id, id DESC)",
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_conditional_orders(
            id {id_col},
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
            cond_type TEXT NOT NULL CHECK (cond_type IN ('stop_loss', 'take_profit', 'trailing_stop', 'breakout_buy')),
            oco_group_id TEXT,
            parent_order_id BIGINT,
            trigger_price {num_t} NOT NULL CHECK (trigger_price > 0),
            trail_pct {num_t},
            extreme_price {num_t},
            last_ratchet_date TEXT,
            attached_stop_price {num_t},
            order_price_mode TEXT NOT NULL DEFAULT 'market' CHECK (order_price_mode IN ('market', 'trigger')),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            linked_plan_id BIGINT,
            triggered_order_id BIGINT,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('waiting_parent', 'active', 'triggered', 'cancelled', 'expired', 'failed')),
            expire_date TEXT,
            note TEXT NOT NULL DEFAULT '',
            trigger_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        f"CREATE INDEX IF NOT EXISTS idx_v2_cond_orders_status ON {p}v2_conditional_orders(status, id DESC)",
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_corp_actions_applied(
            scope_key TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            ex_date TEXT NOT NULL,
            bonus_per_10 {num_t} NOT NULL DEFAULT 0.0,
            cash_per_10 {num_t} NOT NULL DEFAULT 0.0,
            pre_qty INTEGER NOT NULL,
            post_qty INTEGER NOT NULL,
            cash_credited {num_t} NOT NULL DEFAULT 0.0,
            plan_text TEXT NOT NULL DEFAULT '',
            applied_at TEXT NOT NULL,
            PRIMARY KEY(scope_key, code, ex_date)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_alert_settings(
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER NOT NULL DEFAULT 0,
            channel_type TEXT NOT NULL DEFAULT 'feishu' CHECK (channel_type IN ('feishu', 'wecom', 'dingtalk', 'bark', 'telegram', 'webhook')),
            webhook_url TEXT NOT NULL DEFAULT '',
            secret_token TEXT NOT NULL DEFAULT '',
            notify_order_fill INTEGER NOT NULL DEFAULT 1,
            notify_cond_trigger INTEGER NOT NULL DEFAULT 1,
            notify_stop_warning INTEGER NOT NULL DEFAULT 1,
            notify_quant_rebalance INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {p}v2_alert_logs(
            id {id_col},
            dedup_key TEXT NOT NULL UNIQUE,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            status TEXT NOT NULL,
            error_msg TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """,
    )


_REQUIRED_V2_TABLES = (
    "v2_account",
    "v2_ai_cache",
    "v2_quant_bots",
    "v2_quant_nav",
    "v2_conditional_orders",
    "v2_corp_actions_applied",
    "v2_alert_settings",
    "v2_alert_logs",
)


def _ensure_v2_columns_locked(db, schema_prefix: str = "", *, pg: bool = False) -> None:
    """幂等补齐存量库在 2.1 升级中新增的除权基准日、实际成交交易日、移动止盈棘轮日及 waiting_parent 约束。"""
    p_dot = f"{schema_prefix}." if schema_prefix else ""
    if pg:
        target_sch = schema_prefix or getattr(db, "current_schema", "") or "public"
        p_dot = f"{target_sch}."
        db.execute(f"ALTER TABLE {p_dot}v2_positions ADD COLUMN IF NOT EXISTS corp_baseline_date TEXT NOT NULL DEFAULT ''")
        db.execute(f"ALTER TABLE {p_dot}v2_orders ADD COLUMN IF NOT EXISTS filled_trade_date TEXT")
        db.execute(f"ALTER TABLE {p_dot}v2_orders ADD COLUMN IF NOT EXISTS corp_basis_date TEXT")
        db.execute(f"ALTER TABLE {p_dot}v2_conditional_orders ADD COLUMN IF NOT EXISTS parent_order_id BIGINT")
        db.execute(f"ALTER TABLE {p_dot}v2_conditional_orders ADD COLUMN IF NOT EXISTS last_ratchet_date TEXT")
        db.execute(f"ALTER TABLE {p_dot}v2_conditional_orders ADD COLUMN IF NOT EXISTS attached_stop_price DOUBLE PRECISION")
        chk_rows = db.execute(
            """
            SELECT c.conname, pg_get_constraintdef(c.oid)
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = ? AND t.relname = 'v2_conditional_orders' AND c.contype = 'c'
            """,
            (target_sch,),
        ).fetchall()
        dropped_status_chk = False
        has_valid_status_chk = False
        for con_row in chk_rows:
            c_name, c_def = str(con_row[0]), str(con_row[1])
            if "status" in c_def:
                if "waiting_parent" not in c_def:
                    safe_cname = c_name.replace('"', '""')
                    db.execute(f'ALTER TABLE {p_dot}v2_conditional_orders DROP CONSTRAINT "{safe_cname}"')
                    dropped_status_chk = True
                else:
                    has_valid_status_chk = True
        if dropped_status_chk and not has_valid_status_chk:
            db.execute(
                f"ALTER TABLE {p_dot}v2_conditional_orders ADD CONSTRAINT v2_conditional_orders_status_check "
                "CHECK (status IN ('waiting_parent', 'active', 'triggered', 'cancelled', 'expired', 'failed'))"
            )
        db.execute(
            f"""
            UPDATE {p_dot}v2_positions
            SET corp_baseline_date = COALESCE(NULLIF(locked_date, ''), SUBSTR(updated_at, 1, 10))
            WHERE corp_baseline_date = ''
            """
        )
        db.execute(
            f"""
            UPDATE {p_dot}v2_orders
            SET filled_trade_date = CASE
                WHEN settled_at IS NOT NULL AND LENGTH(settled_at) >= 10 AND SUBSTR(settled_at, 1, 10) >= submitted_trade_date
                THEN SUBSTR(settled_at, 1, 10)
                ELSE submitted_trade_date
            END
            WHERE status = 'filled' AND (filled_trade_date IS NULL OR filled_trade_date = '')
            """
        )
        return

    pos_cols = {str(r[1]) for r in db.execute("PRAGMA table_info(v2_positions)").fetchall()}
    if "corp_baseline_date" not in pos_cols:
        db.execute("ALTER TABLE v2_positions ADD COLUMN corp_baseline_date TEXT NOT NULL DEFAULT ''")
    ord_cols = {str(r[1]) for r in db.execute("PRAGMA table_info(v2_orders)").fetchall()}
    if "filled_trade_date" not in ord_cols:
        db.execute("ALTER TABLE v2_orders ADD COLUMN filled_trade_date TEXT")
    if "corp_basis_date" not in ord_cols:
        db.execute("ALTER TABLE v2_orders ADD COLUMN corp_basis_date TEXT")
    cond_cols = {str(r[1]) for r in db.execute("PRAGMA table_info(v2_conditional_orders)").fetchall()}
    if "parent_order_id" not in cond_cols:
        db.execute("ALTER TABLE v2_conditional_orders ADD COLUMN parent_order_id BIGINT")
    if "last_ratchet_date" not in cond_cols:
        db.execute("ALTER TABLE v2_conditional_orders ADD COLUMN last_ratchet_date TEXT")
    if "attached_stop_price" not in cond_cols:
        db.execute("ALTER TABLE v2_conditional_orders ADD COLUMN attached_stop_price REAL")
    cond_sql_row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'v2_conditional_orders'"
    ).fetchone()
    if cond_sql_row is not None and "waiting_parent" not in str(cond_sql_row[0] or ""):
        db.execute(
            """
            CREATE TABLE v2_conditional_orders_v21(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
                cond_type TEXT NOT NULL CHECK (cond_type IN ('stop_loss', 'take_profit', 'trailing_stop', 'breakout_buy')),
                oco_group_id TEXT,
                parent_order_id BIGINT,
                trigger_price REAL NOT NULL CHECK (trigger_price > 0),
                trail_pct REAL,
                extreme_price REAL,
                last_ratchet_date TEXT,
                attached_stop_price REAL,
                order_price_mode TEXT NOT NULL DEFAULT 'market' CHECK (order_price_mode IN ('market', 'trigger')),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                linked_plan_id BIGINT,
                triggered_order_id BIGINT,
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('waiting_parent', 'active', 'triggered', 'cancelled', 'expired', 'failed')),
                expire_date TEXT,
                note TEXT NOT NULL DEFAULT '',
                trigger_note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            INSERT INTO v2_conditional_orders_v21(
                id, code, name, side, cond_type, oco_group_id, parent_order_id, trigger_price, trail_pct,
                extreme_price, last_ratchet_date, attached_stop_price, order_price_mode, quantity, linked_plan_id,
                triggered_order_id, status, expire_date, note, trigger_note, created_at, updated_at
            )
            SELECT
                id, code, name, side, cond_type, oco_group_id, parent_order_id, trigger_price, trail_pct,
                extreme_price, last_ratchet_date, attached_stop_price, order_price_mode, quantity, linked_plan_id,
                triggered_order_id, status, expire_date, note, trigger_note, created_at, updated_at
            FROM v2_conditional_orders
            """
        )
        db.execute("DROP TABLE v2_conditional_orders")
        db.execute("ALTER TABLE v2_conditional_orders_v21 RENAME TO v2_conditional_orders")
        db.execute("CREATE INDEX IF NOT EXISTS idx_v2_cond_orders_status ON v2_conditional_orders(status, id DESC)")
    db.execute(
        """
        UPDATE v2_positions
        SET corp_baseline_date = COALESCE(NULLIF(locked_date, ''), SUBSTR(updated_at, 1, 10))
        WHERE corp_baseline_date = ''
        """
    )
    db.execute(
        """
        UPDATE v2_orders
        SET filled_trade_date = CASE
            WHEN settled_at IS NOT NULL AND LENGTH(settled_at) >= 10 AND SUBSTR(settled_at, 1, 10) >= submitted_trade_date
            THEN SUBSTR(settled_at, 1, 10)
            ELSE submitted_trade_date
        END
        WHERE status = 'filled' AND (filled_trade_date IS NULL OR filled_trade_date = '')
        """
    )


def ensure_v2_schema(db, *, feed: market_feed.MarketFeed | None = None) -> None:
    """幂等确保当前连接可见的个人 v2/v2.1 表结构及初始 100 万账户与默认观察标的已就绪。"""
    cache_key = _v2_schema_cache_key(db)
    if cache_key is not None:
        with _V2_SCHEMA_LOCK:
            if cache_key in _V2_SCHEMA_READY:
                return
    is_pg = db_backend.is_postgres_conn(db)
    schema_prefix = db.current_schema if (is_pg and getattr(db, "current_schema", "")) else ""
    p_dot = f"{schema_prefix}." if schema_prefix else ""
    if any(not db_backend.has_table(db, tbl, current_schema_only=True) for tbl in _REQUIRED_V2_TABLES):
        with db_backend.transaction(db):
            for sql in v2_personal_ddl(schema_prefix, pg=is_pg):
                db.execute(sql)
            _ensure_v2_columns_locked(db, schema_prefix, pg=is_pg)
    else:
        with db_backend.transaction(db):
            _ensure_v2_columns_locked(db, schema_prefix, pg=is_pg)
            db.execute(f"CREATE INDEX IF NOT EXISTS idx_v2_quant_orders_bot_id ON {p_dot}v2_quant_orders(bot_id, id DESC)")
            db.execute(f"CREATE INDEX IF NOT EXISTS idx_v2_cond_orders_status ON {p_dot}v2_conditional_orders(status, id DESC)")
    row = db.execute("SELECT initial_cash, cash, seeded_watchlist FROM v2_account WHERE id = 1").fetchone()
    if row is None:
        stamp = _now_iso(feed)
        with db_backend.transaction(db):
            db.execute(
                """
                INSERT INTO v2_account(id, initial_cash, cash, seeded_watchlist, created_at, updated_at)
                VALUES(1, ?, ?, 1, ?, ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (DEFAULT_INITIAL_CASH, DEFAULT_INITIAL_CASH, stamp, stamp),
            )
            existing_cnt = int(db.execute("SELECT COUNT(*) FROM v2_watchlist").fetchone()[0])
            if existing_cnt == 0:
                for idx, (code, name, note) in enumerate(STARTER_WATCHLIST):
                    db.execute(
                        """
                        INSERT INTO v2_watchlist(code, name, note, added_price, added_at, sort_order)
                        VALUES(?, ?, ?, NULL, ?, ?)
                        ON CONFLICT(code) DO NOTHING
                        """,
                        (code, name, note, stamp, idx + 1),
                    )
    ready_key = _v2_schema_cache_key(db)
    if ready_key is not None:
        with _V2_SCHEMA_LOCK:
            _V2_SCHEMA_READY.add(ready_key)


def _price_decimals(code: str) -> int:
    return 3 if market_feed.is_etf_code(code) else 2


def calc_trade_fee(code: str, side: str, amount: float) -> float:
    """真实 A 股交易税费核算：佣金万2.5（最低5元）；股票另计沪市/北交所过户费十万分之1与卖出印花税万5，场内 ETF 免印花税与过户费。"""
    if amount <= 0:
        return 0.0
    commission = max(round(amount * 0.00025, 2), 5.00)
    if market_feed.is_etf_code(code):
        total_fee = round(commission, 2)
    else:
        transfer = round(amount * 0.00001, 2) if code.startswith(("sh.", "bj.")) else 0.0
        stamp_tax = round(amount * 0.0005, 2) if side == "sell" else 0.0
        total_fee = round(commission + transfer + stamp_tax, 2)
    if side == "sell":
        return round(min(total_fee, round(amount, 2)), 2)
    return total_fee


def validate_order_quantity(code: str, side: str, quantity: int, *, sellable_qty: int = 0) -> None:
    if type(quantity) is not int or quantity <= 0 or quantity > 100_000_000:
        raise ValueError("委托股数须为 1 至 1 亿之间的正整数")
    is_star = code.startswith(("sh.688", "sh.689"))
    is_bse = code.startswith("bj.")
    if side == "buy":
        if is_star:
            if quantity < 200:
                raise ValueError("科创板买入至少 200 股起（超过 200 股可按 1 股递增）")
        elif is_bse:
            if quantity < 100:
                raise ValueError("北交所买入至少 100 股起（超过 100 股可按 1 股递增）")
        elif quantity < 100 or quantity % 100 != 0:
            raise ValueError("主板/创业板买入须为 100 股整数倍")
    elif side == "sell":
        if quantity > sellable_qty:
            raise ValueError(f"超过当前可卖股数（可用 {sellable_qty} 股，T+1 当日买入需下一交易日可卖）")
        if quantity == sellable_qty:
            return
        if is_star:
            if quantity < 200:
                raise ValueError("科创板零股须一次性全部卖出，或至少委托 200 股")
        elif is_bse:
            if quantity < 100:
                raise ValueError("北交所零股须一次性全部卖出，或至少委托 100 股")
        elif quantity % 100 != 0:
            raise ValueError("卖出非清仓委托须为 100 股整数倍")
    else:
        raise ValueError("买卖方向须为 buy 或 sell")


def _unlock_t1_shares(db, current_trade_date: str) -> None:
    db.execute(
        """
        UPDATE v2_positions
        SET locked_today_qty = 0
        WHERE locked_today_qty > 0 AND locked_date < ?
        """,
        (current_trade_date,),
    )


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_WEBHOOK_SSL_CTX = ssl.create_default_context()


def _has_ctrl_char(val: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in val)


def _is_forbidden_ip_obj(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_forbidden_ip_obj(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_forbidden_ip_obj(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            srv_ip, cli_ip = ip_obj.teredo
            if _is_forbidden_ip_obj(srv_ip) or _is_forbidden_ip_obj(cli_ip):
                return True
        if ip_obj in _NAT64_NET or ip_obj in _NAT64_LOCAL_NET:
            emb_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            if _is_forbidden_ip_obj(emb_v4):
                return True
    elif ip_obj in _CGNAT_NET:
        return True
    return (
        (not ip_obj.is_global)
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_forbidden_ip(ip_str: str) -> bool:
    raw = str(ip_str or "").strip()
    if not raw or "%" in raw:
        return True
    try:
        ip_obj = ipaddress.ip_address(raw)
    except ValueError:
        return True
    return _is_forbidden_ip_obj(ip_obj)


_STATIC_WEBHOOK_PATH_TOKENS = frozenset({
    "open-apis",
    "bot",
    "v1",
    "v2",
    "v3",
    "hook",
    "hooks",
    "cgi-bin",
    "webhook",
    "webhooks",
    "send",
    "robot",
    "api",
    "notify",
    "channel",
    "seg",
})


def _resolve_and_validate_webhook_url(
    raw_url: str,
    *,
    resolve_dns: bool = False,
    max_len: int = 512,
) -> tuple[str, str, int, list[str]]:
    url = str(raw_url or "").strip()
    if not url:
        return "", "", 443, []
    if _has_ctrl_char(url) or any(ch.isspace() for ch in url):
        raise ValueError("Webhook 地址包含空白或非法控制字符")
    if len(url) > max_len:
        raise ValueError(f"Webhook URL 长度不能超过 {max_len} 个字符")
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise ValueError("Webhook 地址必须使用 https:// 加密协议")
    if parts.username or parts.password or parts.fragment:
        raise ValueError("Webhook 地址不得包含账号密码或锚点片段")

    netloc_tail = parts.netloc.rsplit("]", 1)[-1]
    if ":" in netloc_tail:
        port_txt = netloc_tail.rsplit(":", 1)[1]
        if not port_txt.isdigit():
            raise ValueError("Webhook 端口格式无效")
        if int(port_txt) != 443:
            raise ValueError("Webhook 仅允许默认 HTTPS 443 端口")
    try:
        parsed_port = parts.port
    except ValueError as exc:
        raise ValueError("Webhook 端口格式无效") from exc
    if parsed_port not in (None, 443):
        raise ValueError("Webhook 仅允许默认 HTTPS 443 端口")

    raw_host = (parts.hostname or "").strip().lower()
    if any(ch in raw_host for ch in ("\u3002", "\uff0e", "\uff61")):
        raise ValueError("Webhook 域名包含非法全角分隔符")
    norm_host = raw_host.rstrip(".")
    if (
        not norm_host
        or "%" in raw_host
        or ".." in raw_host
        or norm_host in ("localhost", "localhost.localdomain")
        or norm_host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
    ):
        raise ValueError("禁止将 Webhook 指向本机或内网域名")

    try:
        ipaddress.ip_address(norm_host)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False
    if is_literal_ip:
        if _is_forbidden_ip(norm_host):
            raise ValueError("禁止将 Webhook 指向内网、回环或保留 IP 地址")
        return url, norm_host, 443, [norm_host]

    host_labels = [lb for lb in norm_host.split(".") if lb]
    if not host_labels or all(lb.isdigit() or lb.startswith("0x") for lb in host_labels):
        raise ValueError("禁止使用非标准进制或整数编码的 IP 地址")

    pinned_ips: list[str] = []
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(norm_host, 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"无法解析 Webhook 域名 {norm_host}") from exc
        if not infos:
            raise ValueError(f"Webhook 域名 {norm_host} 未返回有效地址")
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            if _is_forbidden_ip(addr):
                raise ValueError("Webhook 域名解析命中内网或保留地址，已拒绝连接")
            if addr not in pinned_ips:
                pinned_ips.append(addr)
    return url, norm_host, 443, pinned_ips


def validate_webhook_url(raw_url: str, *, resolve_dns: bool = False) -> str:
    """严格校验 Webhook 目标地址：强制 HTTPS:443 + 禁用内网/回环/链路本地/CGNAT 云元数据及 IPv6 映射地址。"""
    return _resolve_and_validate_webhook_url(raw_url, resolve_dns=resolve_dns, max_len=512)[0]


def _mask_webhook_url(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    host_fmt = f"[{host}]" if ":" in host else host
    segs = [seg for seg in (parts.path or "").split("/") if seg]
    if not segs:
        masked_path = "/"
    else:
        masked_segs: list[str] = []
        for idx, seg in enumerate(segs):
            is_last = idx == len(segs) - 1
            if not is_last and seg.lower() in _STATIC_WEBHOOK_PATH_TOKENS:
                masked_segs.append(seg)
            else:
                masked_segs.append("••••")
        masked_path = "/" + "/".join(masked_segs)
    q_suffix = "?••••" if parts.query else ""
    return f"https://{host_fmt}{masked_path}{q_suffix}"


def _sanitize_webhook_error(exc: BaseException) -> str:
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
        return "连接或响应超时"
    if isinstance(exc, ValueError):
        msg = str(exc)
        if any(k in msg for k in ("Webhook", "Telegram", "协议", "端口", "内网", "控制字符", "推送", "签名密钥")):
            return re.sub(r"https?://\S+", "[URL]", msg)[:120]
        return "推送请求格式或目标地址校验未通过"
    if isinstance(exc, (URLError, OSError, HTTPException)):
        return f"网络连接失败（{type(exc).__name__}）"
    return "推送请求异常"


def _build_channel_request(
    channel_type: str,
    webhook_url: str,
    secret_token: str,
    *,
    category: str,
    title: str,
    body: str,
    stamp: str,
) -> tuple[str, dict, dict[str, str]]:
    if _has_ctrl_char(webhook_url) or _has_ctrl_char(secret_token):
        raise ValueError("Webhook 配置包含非法控制字符")
    headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "Guanshi-Alert/2.1"}
    full_title = f"【观市提醒】{title}"
    if channel_type == "feishu":
        payload: dict = {
            "msg_type": "text",
            "content": {"text": f"{full_title}\n{body}\n时间：{stamp}"},
        }
        if secret_token:
            ts = str(int(time.time()))
            string_to_sign = f"{ts}\n{secret_token}"
            sign = base64.b64encode(hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()).decode("ascii")
            payload["timestamp"] = ts
            payload["sign"] = sign
        return webhook_url, payload, headers
    if channel_type == "wecom":
        return (
            webhook_url,
            {"msgtype": "markdown", "markdown": {"content": f"### {full_title}\n{body}\n> 时间：{stamp}"}},
            headers,
        )
    if channel_type == "dingtalk":
        target_url = webhook_url
        if secret_token:
            ts_ms = str(int(time.time() * 1000))
            str_to_sign = f"{ts_ms}\n{secret_token}"
            raw_hmac = hmac.new(secret_token.encode("utf-8"), str_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
            sign_q = quote(base64.b64encode(raw_hmac).decode("ascii"), safe="")
            sep = "&" if "?" in target_url else "?"
            target_url = f"{target_url}{sep}timestamp={ts_ms}&sign={sign_q}"
        return (
            target_url,
            {
                "msgtype": "markdown",
                "markdown": {"title": full_title, "text": f"### {full_title}\n\n{body}\n\n> {stamp}"},
            },
            headers,
        )
    if channel_type == "bark":
        return (
            webhook_url,
            {"title": full_title, "body": f"{body} ({stamp})", "group": "Guanshi"},
            headers,
        )
    if channel_type == "telegram":
        if not secret_token:
            raise ValueError("Telegram 通道需在密钥/ChatID 栏填写目标 chat_id")
        return (
            webhook_url,
            {"chat_id": secret_token, "text": f"{full_title}\n{body}\n{stamp}"},
            headers,
        )
    if secret_token:
        headers["Authorization"] = f"Bearer {secret_token}"
    return (
        webhook_url,
        {"source": "guanshi", "category": category, "title": title, "body": body, "timestamp": stamp},
        headers,
    )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """直连已校验公网 IP 并以原始域名完成 TLS SNI 与证书校验，彻底阻断 DNS Rebinding 与环境变量代理绕过。"""

    def __init__(self, orig_host: str, pinned_ip: str, port: int, *, timeout: float, ssl_context: ssl.SSLContext):
        super().__init__(orig_host, port=port, timeout=timeout, context=ssl_context)
        self._pinned_ip = pinned_ip
        self._orig_host = orig_host

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            raw_sock.settimeout(self.timeout)
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._orig_host)
            self.sock.settimeout(self.timeout)
        except BaseException:
            raw_sock.close()
            raise


def _post_webhook_json(url: str, payload: dict, headers: dict[str, str], timeout: float = 3.5) -> tuple[int, str]:
    clean_url, orig_host, port, pinned_ips = _resolve_and_validate_webhook_url(url, resolve_dns=True, max_len=640)
    if not pinned_ips:
        raise ValueError("Webhook 域名未解析出可用公网地址")
    for hk, hv in headers.items():
        if _has_ctrl_char(str(hk)) or _has_ctrl_char(str(hv)):
            raise ValueError("Webhook 请求头包含非法控制字符")
    parts = urlsplit(clean_url)
    target_path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    total_timeout = max(0.5, float(timeout))
    deadline = time.monotonic() + total_timeout
    host_hdr = f"[{orig_host}]" if ":" in orig_host else orig_host
    candidates = pinned_ips[:4]
    last_net_err: BaseException | None = None

    for idx, ip_cand in enumerate(candidates):
        rem_total = deadline - time.monotonic()
        if rem_total <= 0:
            raise TimeoutError("Webhook 连接或响应总耗时超时") from last_net_err
        rem_slots = len(candidates) - idx
        connect_budget = max(0.4, rem_total / rem_slots) if rem_slots > 1 else rem_total
        conn = _PinnedHTTPSConnection(
            orig_host,
            ip_cand,
            port,
            timeout=min(rem_total, connect_budget),
            ssl_context=_WEBHOOK_SSL_CTX,
        )
        timed_out_flag = [False]

        def _force_abort(c_ref: _PinnedHTTPSConnection = conn, flag_ref: list[bool] = timed_out_flag) -> None:
            flag_ref[0] = True
            sock_obj = getattr(c_ref, "sock", None)
            if sock_obj is not None:
                try:
                    sock_obj.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock_obj.close()
                except OSError:
                    pass

        watchdog = threading.Timer(rem_total, _force_abort)
        watchdog.daemon = True
        watchdog.start()
        connected = False
        try:
            conn.connect()
            connected = True
            rem = deadline - time.monotonic()
            if rem <= 0 or timed_out_flag[0]:
                raise TimeoutError("Webhook 连接超时")
            sock_obj = conn.sock
            if sock_obj is not None:
                sock_obj.settimeout(rem)
            req_hdrs = dict(headers, Host=host_hdr, Connection="close")
            conn.request("POST", target_path, body=data, headers=req_hdrs)
            rem = deadline - time.monotonic()
            if rem <= 0 or timed_out_flag[0]:
                raise TimeoutError("Webhook 响应超时")
            sock_obj = conn.sock
            if sock_obj is not None:
                sock_obj.settimeout(rem)
            resp = conn.getresponse()
            status_code = int(resp.status)
            if 300 <= status_code < 400:
                raise ValueError(f"禁止 Webhook HTTP 重定向（HTTP {status_code}）")
            chunks: list[bytes] = []
            read_bytes = 0
            read_one = getattr(resp, "read1", None)
            while read_bytes < 2048:
                rem = deadline - time.monotonic()
                if rem <= 0 or timed_out_flag[0]:
                    raise TimeoutError("Webhook 读取响应超时")
                sock_obj = conn.sock
                if sock_obj is not None:
                    sock_obj.settimeout(rem)
                want = min(512, 2048 - read_bytes)
                piece = read_one(want) if callable(read_one) else resp.read(want)
                if not piece:
                    break
                chunks.append(piece)
                read_bytes += len(piece)
            if timed_out_flag[0]:
                raise TimeoutError("Webhook 读取响应超时")
            return status_code, b"".join(chunks).decode("utf-8", errors="replace")
        except (OSError, TimeoutError, HTTPException, ValueError, AttributeError) as exc:
            if isinstance(exc, (ValueError, AttributeError)) and not timed_out_flag[0]:
                raise
            if timed_out_flag[0] and not isinstance(exc, TimeoutError):
                exc = TimeoutError("Webhook 请求总耗时超时")
            last_net_err = exc
            if connected or idx == len(candidates) - 1 or time.monotonic() >= deadline:
                raise exc
        finally:
            watchdog.cancel()
            conn.close()

    assert last_net_err is not None
    raise last_net_err


def get_alert_settings(db, *, feed: market_feed.MarketFeed | None = None) -> dict:
    ensure_v2_schema(db, feed=feed)
    row = db.execute("SELECT * FROM v2_alert_settings WHERE id = 1").fetchone()
    logs = db.execute(
        "SELECT id, category, title, body, status, error_msg, created_at FROM v2_alert_logs ORDER BY id DESC LIMIT 20"
    ).fetchall()
    log_items = [
        {
            "id": int(r["id"]),
            "category": str(r["category"]),
            "title": str(r["title"]),
            "body": str(r["body"]),
            "status": str(r["status"]),
            "error_msg": str(r["error_msg"]),
            "created_at": str(r["created_at"]),
        }
        for r in logs
    ]
    channels_meta = [{"id": k, "label": v} for k, v in ALERT_CHANNELS.items()]
    if row is None:
        return {
            "enabled": False,
            "channel_type": "feishu",
            "channel_label": ALERT_CHANNELS["feishu"],
            "has_webhook": False,
            "webhook_url_masked": "",
            "has_secret": False,
            "secret_masked": "",
            "notify_order_fill": True,
            "notify_cond_trigger": True,
            "notify_stop_warning": True,
            "notify_quant_rebalance": True,
            "channels": channels_meta,
            "recent_logs": log_items,
        }
    ch = str(row["channel_type"])
    w_url = str(row["webhook_url"] or "")
    sec = str(row["secret_token"] or "")
    return {
        "enabled": bool(int(row["enabled"])),
        "channel_type": ch,
        "channel_label": ALERT_CHANNELS.get(ch, ch),
        "has_webhook": bool(w_url),
        "webhook_url_masked": _mask_webhook_url(w_url),
        "has_secret": bool(sec),
        "secret_masked": llm_provider.mask_secret(sec) if sec else "",
        "notify_order_fill": bool(int(row["notify_order_fill"])),
        "notify_cond_trigger": bool(int(row["notify_cond_trigger"])),
        "notify_stop_warning": bool(int(row["notify_stop_warning"])),
        "notify_quant_rebalance": bool(int(row["notify_quant_rebalance"])),
        "updated_at": str(row["updated_at"]),
        "channels": channels_meta,
        "recent_logs": log_items,
    }


def save_alert_settings(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("通知设置参数须为 JSON 对象")
    ensure_v2_schema(db, feed=feed)
    existing = db.execute("SELECT * FROM v2_alert_settings WHERE id = 1").fetchone()
    ch = str(payload.get("channel_type") or (existing["channel_type"] if existing else "feishu")).strip().lower()
    if ch not in ALERT_CHANNELS:
        raise ValueError(f"不支持的推送通道：{ch}")

    clear_url = payload.get("clear_webhook") is True
    raw_url = payload.get("webhook_url")
    if raw_url is not None and not isinstance(raw_url, str):
        raise ValueError("Webhook 地址须为字符串")
    if clear_url:
        webhook_url = ""
    elif isinstance(raw_url, str) and raw_url.strip():
        if _has_ctrl_char(raw_url):
            raise ValueError("Webhook 地址包含非法控制字符")
        webhook_url = validate_webhook_url(raw_url.strip(), resolve_dns=False)
    elif existing is not None:
        webhook_url = str(existing["webhook_url"] or "")
    else:
        webhook_url = ""

    clear_sec = payload.get("clear_secret") is True
    raw_sec = payload.get("secret_token")
    if raw_sec is not None and not isinstance(raw_sec, str):
        raise ValueError("签名密钥/Token 须为字符串")
    if isinstance(raw_sec, str) and _has_ctrl_char(raw_sec):
        raise ValueError("签名密钥/Token 不得包含换行或控制字符")
    if clear_sec:
        secret_token = ""
    elif isinstance(raw_sec, str) and raw_sec.strip():
        secret_token = raw_sec.strip()[:256]
    elif existing is not None and (not isinstance(raw_url, str) or not raw_url.strip() or webhook_url == str(existing["webhook_url"] or "")):
        secret_token = str(existing["secret_token"] or "")
    else:
        secret_token = ""

    enabled = bool(payload.get("enabled", bool(int(existing["enabled"])) if existing else False))
    if enabled and not webhook_url:
        raise ValueError("启用推送前请填写有效的 https:// Webhook 地址")
    if enabled and ch == "telegram" and not secret_token:
        raise ValueError("Telegram 推送需填写目标 chat_id")

    def _flag(key: str, default_v: bool = True) -> int:
        if key in payload:
            return 1 if bool(payload[key]) else 0
        if existing is not None:
            return int(existing[key])
        return 1 if default_v else 0

    stamp = _now_iso(feed)
    with db_backend.transaction(db):
        db.execute(
            """
            INSERT INTO v2_alert_settings(
                id, enabled, channel_type, webhook_url, secret_token,
                notify_order_fill, notify_cond_trigger, notify_stop_warning, notify_quant_rebalance, updated_at
            )
            VALUES(1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                enabled = excluded.enabled,
                channel_type = excluded.channel_type,
                webhook_url = excluded.webhook_url,
                secret_token = excluded.secret_token,
                notify_order_fill = excluded.notify_order_fill,
                notify_cond_trigger = excluded.notify_cond_trigger,
                notify_stop_warning = excluded.notify_stop_warning,
                notify_quant_rebalance = excluded.notify_quant_rebalance,
                updated_at = excluded.updated_at
            """,
            (
                1 if enabled else 0,
                ch,
                webhook_url,
                secret_token,
                _flag("notify_order_fill"),
                _flag("notify_cond_trigger"),
                _flag("notify_stop_warning"),
                _flag("notify_quant_rebalance"),
                stamp,
            ),
        )
    return get_alert_settings(db, feed=feed)


def _alert_db_reconnect_spec(db) -> tuple[str, str, str] | None:
    if db_backend.is_postgres_conn(db):
        return ("pg", str(db.dsn), str(getattr(db, "current_schema", "") or "public"))
    row = db.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2] or str(row[2]) == ":memory:":
        return None
    return ("sqlite", str(Path(row[2]).resolve()), "")


def _finish_bg_alert_delivery(
    db_spec: tuple[str, str, str],
    dedup_key: str,
    req_url: str,
    req_payload: dict,
    req_headers: dict[str, str],
) -> None:
    status_str = "sent"
    err_msg = ""
    try:
        http_code, _ = _post_webhook_json(req_url, req_payload, req_headers, timeout=3.0)
        if http_code >= 400:
            status_str = "failed"
            err_msg = f"HTTP {http_code}"
    except (HTTPError, URLError, TimeoutError, OSError, HTTPException, ValueError) as exc:
        status_str = "failed"
        err_msg = _sanitize_webhook_error(exc)
    kind, target, schema_name = db_spec
    try:
        with closing(db_backend.connect(target)) as bg_db:
            if kind == "pg" and schema_name:
                bg_db.set_search_path(schema_name, "public")
            with db_backend.transaction(bg_db):
                bg_db.execute(
                    "UPDATE v2_alert_logs SET status = ?, error_msg = ? WHERE dedup_key = ?",
                    (status_str, err_msg, dedup_key),
                )
    except (*db_backend.OperationalError, *db_backend.IntegrityError, RuntimeError):
        pass


def dispatch_alert_if_enabled(
    db,
    *,
    category: str,
    dedup_key: str,
    title: str,
    body: str,
    feed: market_feed.MarketFeed | None = None,
    force_send: bool = False,
    http_post_fn=None,
) -> bool:
    """按用户订阅开关与唯一幂等键发送多通道 Webhook 提醒（真实网络提醒异步有界投递，零阻塞 HTTP 与巡检线程）。"""
    ensure_v2_schema(db, feed=feed)
    row = db.execute("SELECT * FROM v2_alert_settings WHERE id = 1").fetchone()
    if row is None:
        if force_send:
            raise ValueError("请先配置并保存 Webhook 推送地址")
        return False
    w_url = str(row["webhook_url"] or "").strip()
    if not w_url:
        if force_send:
            raise ValueError("请先填写有效的 https:// Webhook 地址")
        return False
    if not force_send:
        if not int(row["enabled"]):
            return False
        flag_map = {
            "order_fill": "notify_order_fill",
            "cond_trigger": "notify_cond_trigger",
            "stop_warning": "notify_stop_warning",
            "quant_rebalance": "notify_quant_rebalance",
        }
        col = flag_map.get(category)
        if col is not None and not int(row[col]):
            return False
        already = db.execute("SELECT 1 FROM v2_alert_logs WHERE dedup_key = ?", (dedup_key,)).fetchone()
        if already is not None:
            return False

    stamp = _now_iso(feed)
    ch = str(row["channel_type"])
    sec = str(row["secret_token"] or "")
    req_url, req_payload, req_headers = _build_channel_request(
        ch, w_url, sec, category=category, title=title, body=body, stamp=stamp
    )

    if not force_send and http_post_fn is None:
        db_spec = _alert_db_reconnect_spec(db)
        if db_spec is not None:
            with db_backend.transaction(db):
                cur = db.execute(
                    """
                    INSERT INTO v2_alert_logs(dedup_key, category, title, body, status, error_msg, created_at)
                    VALUES(?, ?, ?, ?, 'sending', '', ?)
                    ON CONFLICT(dedup_key) DO NOTHING
                    """,
                    (dedup_key, category, title[:120], body[:500], stamp),
                )
                inserted = int(getattr(cur, "rowcount", 1) or 0) > 0
            if not inserted:
                return False
            _ALERT_EXEC.submit(_finish_bg_alert_delivery, db_spec, dedup_key, req_url, req_payload, req_headers)
            return True

    sender = http_post_fn if http_post_fn is not None else _post_webhook_json
    status_str = "sent"
    err_msg = ""
    try:
        http_code, _ = sender(req_url, req_payload, req_headers)
        if http_code >= 400:
            status_str = "failed"
            err_msg = f"HTTP {http_code}"
    except (HTTPError, URLError, TimeoutError, OSError, HTTPException, ValueError) as exc:
        status_str = "failed"
        err_msg = _sanitize_webhook_error(exc)
        if force_send:
            with db_backend.transaction(db):
                db.execute(
                    """
                    INSERT INTO v2_alert_logs(dedup_key, category, title, body, status, error_msg, created_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedup_key) DO UPDATE SET status = excluded.status, error_msg = excluded.error_msg, created_at = excluded.created_at
                    """,
                    (dedup_key, category, title[:120], body[:500], status_str, err_msg, stamp),
                )
            raise ValueError(f"测试推送发送失败：{err_msg}") from exc

    with db_backend.transaction(db):
        db.execute(
            """
            INSERT INTO v2_alert_logs(dedup_key, category, title, body, status, error_msg, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dedup_key) DO NOTHING
            """,
            (dedup_key, category, title[:120], body[:500], status_str, err_msg, stamp),
        )
    if force_send and status_str != "sent":
        raise ValueError(f"推送目标返回异常状态：{err_msg}")
    return status_str == "sent"


_ALERT_SAVE_KEYS = (
    "webhook_url",
    "channel_type",
    "secret_token",
    "enabled",
    "clear_webhook",
    "clear_secret",
    "notify_order_fill",
    "notify_cond_trigger",
    "notify_stop_warning",
    "notify_quant_rebalance",
)


def send_test_alert(db, payload: dict | None = None, *, feed: market_feed.MarketFeed | None = None, http_post_fn=None) -> dict:
    if isinstance(payload, dict) and any(k in payload for k in _ALERT_SAVE_KEYS):
        save_alert_settings(db, payload, feed=feed)
    dedup = f"test:{int(time.time() * 1000)}:{secrets.token_hex(3)}"
    dispatch_alert_if_enabled(
        db,
        category="test",
        dedup_key=dedup,
        title="多通道实时盯盘推送连通成功",
        body="当你的挂单成交、条件单/OCO触发、持仓破位止损或自动量化策略舱调仓时，观市将第一时间推送到这里。",
        feed=feed,
        force_send=True,
        http_post_fn=http_post_fn,
    )
    return {"ok": True, "settings": get_alert_settings(db, feed=feed)}


def send_test_alert_detached(
    db_target,
    payload: dict | None = None,
    *,
    schema_name: str | None = None,
    feed: market_feed.MarketFeed | None = None,
    http_post_fn=None,
) -> dict:
    """在释放 HTTP 请求数据库连接后执行测试推送：外网慢速 I/O 期间零占连接池槽位。"""
    is_pg_target = isinstance(db_target, str) and db_backend.is_postgres_target(db_target)
    title = "多通道实时盯盘推送连通成功"
    body = "当你的挂单成交、条件单/OCO触发、持仓破位止损或自动量化策略舱调仓时，观市将第一时间推送到这里。"
    with closing(db_backend.connect(db_target)) as db1:
        if is_pg_target and schema_name:
            db1.set_search_path(schema_name, "public")
        ensure_v2_schema(db1, feed=feed)
        if isinstance(payload, dict) and any(k in payload for k in _ALERT_SAVE_KEYS):
            save_alert_settings(db1, payload, feed=feed)
        row = db1.execute("SELECT * FROM v2_alert_settings WHERE id = 1").fetchone()
        if row is None:
            raise ValueError("请先配置并保存 Webhook 推送地址")
        w_url = str(row["webhook_url"] or "").strip()
        if not w_url:
            raise ValueError("请先填写有效的 https:// Webhook 地址")
        ch = str(row["channel_type"])
        sec = str(row["secret_token"] or "")

    stamp = _now_iso(feed)
    dedup = f"test:{int(time.time() * 1000)}:{secrets.token_hex(3)}"
    req_url, req_payload, req_headers = _build_channel_request(
        ch, w_url, sec, category="test", title=title, body=body, stamp=stamp
    )
    sender = http_post_fn if http_post_fn is not None else _post_webhook_json
    status_str = "sent"
    err_msg = ""
    caught_exc: BaseException | None = None
    try:
        http_code, _ = sender(req_url, req_payload, req_headers)
        if http_code >= 400:
            status_str = "failed"
            err_msg = f"HTTP {http_code}"
    except (HTTPError, URLError, TimeoutError, OSError, HTTPException, ValueError) as exc:
        status_str = "failed"
        err_msg = _sanitize_webhook_error(exc)
        caught_exc = exc

    with closing(db_backend.connect(db_target)) as db2:
        if is_pg_target and schema_name:
            db2.set_search_path(schema_name, "public")
        with db_backend.transaction(db2):
            db2.execute(
                """
                INSERT INTO v2_alert_logs(dedup_key, category, title, body, status, error_msg, created_at)
                VALUES(?, 'test', ?, ?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET status = excluded.status, error_msg = excluded.error_msg, created_at = excluded.created_at
                """,
                (dedup, title[:120], body[:500], status_str, err_msg, stamp),
            )
        if caught_exc is not None:
            raise ValueError(f"测试推送发送失败：{err_msg}") from caught_exc
        if status_str != "sent":
            raise ValueError(f"推送目标返回异常状态：{err_msg}")
        return {"ok": True, "settings": get_alert_settings(db2, feed=feed)}


def notify_quant_bot_trades(
    db,
    bot_id: int,
    bot_name: str,
    trade_date: str,
    trade_lines: list[str],
    *,
    feed: market_feed.MarketFeed | None = None,
) -> None:
    if not trade_lines:
        return
    sig = hashlib.sha1("\n".join(trade_lines).encode("utf-8")).hexdigest()[:10]
    dispatch_alert_if_enabled(
        db,
        category="quant_rebalance",
        dedup_key=f"quant:{bot_id}:{trade_date}:{sig}",
        title=f"量化策略舱「{bot_name}」完成自动调仓",
        body="\n".join(trade_lines[:6]),
        feed=feed,
    )


def _ex_right_price(price: float, bonus_per_10: float, cash_per_10: float, decimals: int) -> float:
    factor = 1.0 + max(0.0, bonus_per_10) / 10.0
    cash_ps = max(0.0, cash_per_10) / 10.0
    return round(max(0.01, (float(price) - cash_ps) / factor), decimals)


def prefetch_corporate_actions(
    codes: list[str],
    *,
    feed: market_feed.MarketFeed | None = None,
) -> dict[str, list[dict]]:
    """在数据库事务外并发预取持仓标的的分红送转事件（分批全量覆盖，不截断 >24 只持仓）。"""
    feed = market_feed.default_feed() if feed is None else feed
    if not codes:
        return {}
    targets = [c for c in dict.fromkeys(codes) if not market_feed.is_etf_code(c)]
    if not targets:
        return {}

    def _one(sym: str) -> list[dict]:
        try:
            ev = feed.stock_events(sym)
        except (market_feed.MarketDataError, ValueError):
            return []
        acts = ev.get("corporate_actions") if isinstance(ev, dict) else None
        if not isinstance(acts, list):
            return []
        valid = [
            a for a in acts
            if isinstance(a, dict)
            and isinstance(a.get("ex_date"), str)
            and len(a["ex_date"]) == 10
            and (float(a.get("bonus_share_per_10") or 0.0) > 0.0 or float(a.get("cash_div_per_10") or 0.0) > 0.0)
        ]
        valid.sort(key=lambda x: str(x["ex_date"]))
        return valid

    if len(targets) == 1:
        res0 = _one(targets[0])
        return {targets[0]: res0} if res0 else {}

    out: dict[str, list[dict]] = {}
    for start_idx in range(0, len(targets), 24):
        batch = targets[start_idx : start_idx + 24]
        futs = {c: _EXEC.submit(_one, c) for c in batch}
        for c, fut in futs.items():
            items = fut.result()
            if items:
                out[c] = items
    return out


def _adjust_pre_ex_conds_and_plans_locked(
    db,
    *,
    code: str,
    ex_date: str,
    bonus_10: float,
    cash_10: float,
    px_dec: int,
    old_pos_qty: int | None,
    new_pos_qty: int | None,
    stamp: str,
    lock_clause: str,
) -> bool:
    touched = False
    active_conds = db.execute(
        f"SELECT id, side, status, trigger_price, extreme_price, attached_stop_price, quantity, created_at FROM v2_conditional_orders WHERE code = ? AND status IN ('active', 'waiting_parent'){lock_clause}",
        (code,),
    ).fetchall()
    for cr in active_conds:
        if str(cr["created_at"])[:10] >= ex_date:
            continue
        new_trig = _ex_right_price(float(cr["trigger_price"]), bonus_10, cash_10, px_dec)
        new_ext = (
            _ex_right_price(float(cr["extreme_price"]), bonus_10, cash_10, px_dec)
            if cr["extreme_price"] is not None
            else None
        )
        new_att_stop = (
            _ex_right_price(float(cr["attached_stop_price"]), bonus_10, cash_10, px_dec)
            if cr["attached_stop_price"] is not None
            else None
        )
        can_scale_qty = (
            old_pos_qty is not None
            and new_pos_qty is not None
            and str(cr["status"]) == "active"
            and str(cr["side"]) == "sell"
            and int(cr["quantity"]) == old_pos_qty
        )
        new_c_qty = new_pos_qty if can_scale_qty else int(cr["quantity"])
        db.execute(
            """
            UPDATE v2_conditional_orders
            SET trigger_price = ?, extreme_price = ?, attached_stop_price = ?, quantity = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_trig, new_ext, new_att_stop, new_c_qty, stamp, int(cr["id"])),
        )
        touched = True

    pend_plans = db.execute(
        f"SELECT id, plan_date, trigger_price, stop_price FROM v2_trade_plans WHERE code = ? AND outcome_status = 'pending'{lock_clause}",
        (code,),
    ).fetchall()
    for pr in pend_plans:
        if str(pr["plan_date"]) >= ex_date:
            continue
        p_trig = _ex_right_price(float(pr["trigger_price"]), bonus_10, cash_10, px_dec) if pr["trigger_price"] is not None else None
        p_stop = _ex_right_price(float(pr["stop_price"]), bonus_10, cash_10, px_dec) if pr["stop_price"] is not None else None
        db.execute(
            "UPDATE v2_trade_plans SET trigger_price = ?, stop_price = ? WHERE id = ?",
            (p_trig, p_stop, int(pr["id"])),
        )
        touched = True
    return touched


def reconcile_corporate_actions(
    db,
    current_trade_date: str,
    *,
    feed: market_feed.MarketFeed | None = None,
    actions_by_code: dict[str, list[dict]] | None = None,
) -> list[dict]:
    """幂等执行手动模拟盘持仓及在途条件单/计划卡的除权除息校准（严格依据成交日与基准日双向核算除权前股数）。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    pos_rows = db.execute("SELECT code FROM v2_positions").fetchall()
    cond_rows = db.execute(
        "SELECT DISTINCT code FROM v2_conditional_orders WHERE status IN ('active', 'waiting_parent')"
    ).fetchall()
    plan_rows = db.execute(
        "SELECT DISTINCT code FROM v2_trade_plans WHERE outcome_status = 'pending'"
    ).fetchall()
    watch_codes = list(
        dict.fromkeys(
            [*(str(r["code"]) for r in pos_rows), *(str(r["code"]) for r in cond_rows), *(str(r["code"]) for r in plan_rows)]
        )
    )
    if not watch_codes:
        return []
    act_map = actions_by_code if actions_by_code is not None else prefetch_corporate_actions(watch_codes, feed=feed)
    if not act_map:
        return []

    applied_events: list[dict] = []
    stamp = _now_iso(feed)
    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        acc = db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        cash = float(acc["cash"])
        applied_rows = db.execute(
            "SELECT scope_key, code, ex_date FROM v2_corp_actions_applied WHERE scope_key IN ('manual', 'manual_cond')"
        ).fetchall()
        done_set = {(str(r["code"]), str(r["ex_date"])) for r in applied_rows if str(r["scope_key"]) == "manual"}
        cond_done_set = {(str(r["code"]), str(r["ex_date"])) for r in applied_rows}

        for code, actions in act_map.items():
            pos = db.execute(
                f"SELECT code, name, quantity, locked_today_qty, locked_date, corp_baseline_date, avg_cost, updated_at FROM v2_positions WHERE code = ?{lock_clause}",
                (code,),
            ).fetchone()
            px_dec = _price_decimals(code)
            if pos is None:
                for act in actions:
                    ex_date = str(act["ex_date"])
                    if ex_date > current_trade_date or (code, ex_date) in cond_done_set:
                        continue
                    bonus_10 = float(act.get("bonus_share_per_10") or 0.0)
                    cash_10 = float(act.get("cash_div_per_10") or 0.0)
                    if bonus_10 <= 0.0 and cash_10 <= 0.0:
                        continue
                    if _adjust_pre_ex_conds_and_plans_locked(
                        db,
                        code=code,
                        ex_date=ex_date,
                        bonus_10=bonus_10,
                        cash_10=cash_10,
                        px_dec=px_dec,
                        old_pos_qty=None,
                        new_pos_qty=None,
                        stamp=stamp,
                        lock_clause=lock_clause,
                    ):
                        plan_txt = str(act.get("plan_text") or "")[:120]
                        db.execute(
                            """
                            INSERT INTO v2_corp_actions_applied(
                                scope_key, code, name, ex_date, bonus_per_10, cash_per_10,
                                pre_qty, post_qty, cash_credited, plan_text, applied_at
                            )
                            VALUES('manual_cond', ?, ?, ?, ?, ?, 0, 0, 0.0, ?, ?)
                            ON CONFLICT(scope_key, code, ex_date) DO NOTHING
                            """,
                            (code, code, ex_date, bonus_10, cash_10, plan_txt, stamp),
                        )
                        cond_done_set.add((code, ex_date))
                continue

            qty = int(pos["quantity"])
            locked_date = str(pos["locked_date"] or "")
            raw_baseline = str(pos["corp_baseline_date"] or "")
            baseline = raw_baseline or locked_date or str(pos["updated_at"] or "")[:10]
            avg_cost = float(pos["avg_cost"])
            name = str(pos["name"])

            for act in actions:
                ex_date = str(act["ex_date"])
                if ex_date > current_trade_date or (code, ex_date) in done_set:
                    continue
                bonus_10 = float(act.get("bonus_share_per_10") or 0.0)
                cash_10 = float(act.get("cash_div_per_10") or 0.0)
                # 建仓或券商持仓导入基准日 >= 除权日：该仓位已是除权后价格与股数，严禁重复送股派息。
                if baseline and ex_date <= baseline:
                    if (code, ex_date) not in cond_done_set and (bonus_10 > 0.0 or cash_10 > 0.0):
                        if _adjust_pre_ex_conds_and_plans_locked(
                            db,
                            code=code,
                            ex_date=ex_date,
                            bonus_10=bonus_10,
                            cash_10=cash_10,
                            px_dec=px_dec,
                            old_pos_qty=None,
                            new_pos_qty=None,
                            stamp=stamp,
                            lock_clause=lock_clause,
                        ):
                            plan_txt_c = str(act.get("plan_text") or "")[:120]
                            db.execute(
                                """
                                INSERT INTO v2_corp_actions_applied(
                                    scope_key, code, name, ex_date, bonus_per_10, cash_per_10,
                                    pre_qty, post_qty, cash_credited, plan_text, applied_at
                                )
                                VALUES('manual_cond', ?, ?, ?, ?, ?, 0, 0, 0.0, ?, ?)
                                ON CONFLICT(scope_key, code, ex_date) DO NOTHING
                                """,
                                (code, name, ex_date, bonus_10, cash_10, plan_txt_c, stamp),
                            )
                            cond_done_set.add((code, ex_date))
                    continue

                post_ex_bought = int(
                    db.execute(
                        """
                        SELECT COALESCE(SUM(quantity), 0)
                        FROM v2_orders
                        WHERE code = ? AND side = 'buy' AND status = 'filled'
                          AND COALESCE(NULLIF(corp_basis_date, ''), NULLIF(filled_trade_date, ''), submitted_trade_date) >= ?
                        """,
                        (code, ex_date),
                    ).fetchone()[0]
                )
                post_ex_sold = int(
                    db.execute(
                        """
                        SELECT COALESCE(SUM(quantity), 0)
                        FROM v2_orders
                        WHERE code = ? AND side = 'sell' AND status = 'filled'
                          AND COALESCE(NULLIF(corp_basis_date, ''), NULLIF(filled_trade_date, ''), submitted_trade_date) >= ?
                        """,
                        (code, ex_date),
                    ).fetchone()[0]
                )
                pre_ex_qty = qty - post_ex_bought + post_ex_sold
                if pre_ex_qty <= 0:
                    continue
                added_shares = int(round(pre_ex_qty * (bonus_10 / 10.0))) if bonus_10 > 0.0 else 0
                cash_div = round(pre_ex_qty * (cash_10 / 10.0), 2) if cash_10 > 0.0 else 0.0
                if added_shares <= 0 and cash_div <= 0.0:
                    continue

                old_qty = qty
                qty = old_qty + added_shares
                avg_cost = round(max(0.0001, (avg_cost * old_qty - cash_div) / qty), 4)
                cash = round(cash + cash_div, 2)
                plan_txt = str(act.get("plan_text") or "")[:120]

                db.execute(
                    "UPDATE v2_positions SET quantity = ?, avg_cost = ?, updated_at = ? WHERE code = ?",
                    (qty, avg_cost, stamp, code),
                )
                db.execute(
                    "UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1",
                    (cash, stamp),
                )

                if (code, ex_date) not in cond_done_set:
                    _adjust_pre_ex_conds_and_plans_locked(
                        db,
                        code=code,
                        ex_date=ex_date,
                        bonus_10=bonus_10,
                        cash_10=cash_10,
                        px_dec=px_dec,
                        old_pos_qty=old_qty,
                        new_pos_qty=qty,
                        stamp=stamp,
                        lock_clause=lock_clause,
                    )
                    cond_done_set.add((code, ex_date))

                db.execute(
                    """
                    INSERT INTO v2_corp_actions_applied(
                        scope_key, code, name, ex_date, bonus_per_10, cash_per_10,
                        pre_qty, post_qty, cash_credited, plan_text, applied_at
                    )
                    VALUES('manual', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scope_key, code, ex_date) DO NOTHING
                    """,
                    (code, name, ex_date, bonus_10, cash_10, old_qty, qty, cash_div, plan_txt, stamp),
                )
                done_set.add((code, ex_date))
                applied_events.append(
                    {
                        "code": code,
                        "name": name,
                        "ex_date": ex_date,
                        "plan_text": plan_txt,
                        "pre_qty": old_qty,
                        "post_qty": qty,
                        "cash_credited": cash_div,
                    }
                )
    return applied_events


def apply_quant_bot_corporate_actions_locked(
    db,
    bot_id: int,
    positions: dict[str, dict],
    cash: float,
    latest_date: str,
    *,
    actions_by_code: dict[str, list[dict]],
    stamp: str,
    quotes: dict[str, dict] | None = None,
) -> float:
    """在自动策略舱写事务锁内，于风控止损检查前完成持仓股数、现金分红、成本价与最高价/止损价的除权校准。"""
    if not positions or not actions_by_code:
        return cash
    scope = f"bot:{int(bot_id)}"
    applied_rows = db.execute(
        "SELECT code, ex_date FROM v2_corp_actions_applied WHERE scope_key = ?",
        (scope,),
    ).fetchall()
    done_set = {(str(r["code"]), str(r["ex_date"])) for r in applied_rows}

    for code, pos in positions.items():
        actions = actions_by_code.get(code)
        if not actions:
            continue
        px_dec = _price_decimals(code)
        q_day = str((quotes.get(code) or {}).get("trade_date") or "") if quotes else ""
        eff_date = q_day or latest_date
        for act in actions:
            ex_date = str(act["ex_date"])
            if ex_date > eff_date or (code, ex_date) in done_set:
                continue
            if str(pos["opened_date"]) >= ex_date:
                continue
            old_qty = int(pos["quantity"])
            bonus_10 = float(act.get("bonus_share_per_10") or 0.0)
            cash_10 = float(act.get("cash_div_per_10") or 0.0)
            added_shares = int(round(old_qty * (bonus_10 / 10.0))) if bonus_10 > 0.0 else 0
            cash_div = round(old_qty * (cash_10 / 10.0), 2) if cash_10 > 0.0 else 0.0
            if added_shares <= 0 and cash_div <= 0.0:
                continue

            new_qty = old_qty + added_shares
            new_avg = max(0.0001, (float(pos["avg_cost"]) * old_qty - cash_div) / new_qty)
            new_high = _ex_right_price(float(pos["highest_price"]), bonus_10, cash_10, px_dec)
            new_stop = (
                _ex_right_price(float(pos["stop_price"]), bonus_10, cash_10, px_dec)
                if pos.get("stop_price") is not None
                else None
            )
            pos["quantity"] = new_qty
            pos["avg_cost"] = new_avg
            pos["highest_price"] = new_high
            pos["stop_price"] = new_stop
            cash = round(cash + cash_div, 2)
            plan_txt = str(act.get("plan_text") or "")[:120]

            db.execute(
                """
                UPDATE v2_quant_positions
                SET quantity = ?, avg_cost = ?, highest_price = ?, stop_price = ?
                WHERE bot_id = ? AND code = ?
                """,
                (new_qty, new_avg, new_high, new_stop, int(bot_id), code),
            )
            db.execute(
                """
                INSERT INTO v2_corp_actions_applied(
                    scope_key, code, name, ex_date, bonus_per_10, cash_per_10,
                    pre_qty, post_qty, cash_credited, plan_text, applied_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, code, ex_date) DO NOTHING
                """,
                (scope, code, str(pos["name"]), ex_date, bonus_10, cash_10, old_qty, new_qty, cash_div, plan_txt, stamp),
            )
            done_set.add((code, ex_date))
    return cash


def _execute_fill(
    db,
    *,
    order_row,
    fill_price: float,
    trade_date: str,
    settled_at: str,
    note_msg: str,
    corp_basis_date: str | None = None,
) -> dict | None:
    eff_corp_basis = corp_basis_date or trade_date
    oid = int(order_row["id"])
    code = str(order_row["code"])
    name = str(order_row["name"])
    side = str(order_row["side"])
    qty = int(order_row["quantity"])
    frozen = float(order_row["frozen_cash"])
    px_dec = _price_decimals(code)
    exec_p = round(float(fill_price), px_dec)
    amount = round(exec_p * qty, 2)
    fee = calc_trade_fee(code, side, amount)

    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    acc = db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
    cash = float(acc["cash"])

    if side == "buy":
        total_cost = round(amount + fee, 2)
        available_with_frozen = round(cash + frozen, 2)
        if total_cost > available_with_frozen + 1e-6:
            db.execute(
                """
                UPDATE v2_orders
                SET status = 'rejected', frozen_cash = 0.0, settled_at = ?, note = ?
                WHERE id = ? AND status = 'pending'
                """,
                (settled_at, f"开盘价跳空高开致资金不足（需 {total_cost:.2f} 元），委托已自动退回", oid),
            )
            db.execute(
                """
                UPDATE v2_conditional_orders
                SET status = 'cancelled', trigger_note = '关联父买单资金不足废单，保护单自动撤销', updated_at = ?
                WHERE parent_order_id = ? AND status IN ('waiting_parent', 'active')
                """,
                (settled_at, oid),
            )
            db.execute("UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1", (available_with_frozen, settled_at))
            return None

        new_cash = max(0.0, round(available_with_frozen - total_cost, 2))
        db.execute("UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1", (new_cash, settled_at))

        pos = db.execute(
            f"SELECT quantity, locked_today_qty, locked_date, corp_baseline_date, avg_cost FROM v2_positions WHERE code = ?{lock_clause}",
            (code,),
        ).fetchone()
        if pos is None:
            new_avg = round(total_cost / qty, 4)
            db.execute(
                """
                INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date, corp_baseline_date, avg_cost, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, name, qty, qty, trade_date, eff_corp_basis, new_avg, settled_at),
            )
        else:
            old_qty = int(pos["quantity"])
            old_locked = int(pos["locked_today_qty"]) if str(pos["locked_date"]) == trade_date else 0
            old_cost = float(pos["avg_cost"])
            old_base = str(pos["corp_baseline_date"] or "") or str(pos["locked_date"])
            merged_qty = old_qty + qty
            merged_avg = round((old_cost * old_qty + total_cost) / merged_qty, 4)
            db.execute(
                """
                UPDATE v2_positions
                SET name = ?, quantity = ?, locked_today_qty = ?, locked_date = ?, corp_baseline_date = ?, avg_cost = ?, updated_at = ?
                WHERE code = ?
                """,
                (name, merged_qty, old_locked + qty, trade_date, old_base, merged_avg, settled_at, code),
            )
        db.execute(
            """
            UPDATE v2_orders
            SET status = 'filled', frozen_cash = 0.0, filled_price = ?, filled_amount = ?, fee = ?, filled_trade_date = ?, corp_basis_date = ?, settled_at = ?, note = ?
            WHERE id = ? AND status = 'pending'
            """,
            (exec_p, amount, fee, trade_date, eff_corp_basis, settled_at, note_msg, oid),
        )
        activated_stamp = f"{eff_corp_basis}{settled_at[10:]}" if len(settled_at) >= 10 else eff_corp_basis
        db.execute(
            """
            UPDATE v2_conditional_orders
            SET status = 'active', created_at = ?, updated_at = ?
            WHERE parent_order_id = ? AND status = 'waiting_parent'
            """,
            (activated_stamp, settled_at, oid),
        )
        return {
            "order_id": oid,
            "code": code,
            "name": name,
            "side": "buy",
            "quantity": qty,
            "filled_price": exec_p,
            "realized_pnl": None,
            "note": note_msg,
        }

    pos = db.execute(
        f"SELECT quantity, locked_today_qty, locked_date, avg_cost FROM v2_positions WHERE code = ?{lock_clause}",
        (code,),
    ).fetchone()
    if pos is None or int(pos["quantity"]) < qty:
        db.execute(
            "UPDATE v2_orders SET status = 'rejected', settled_at = ?, note = '持仓不足，委托已失效' WHERE id = ? AND status = 'pending'",
            (settled_at, oid),
        )
        return None
    old_qty = int(pos["quantity"])
    avg_cost = float(pos["avg_cost"])
    net_proceeds = round(amount - fee, 2)
    realized = round(net_proceeds - avg_cost * qty, 2)
    new_cash = round(cash + net_proceeds, 2)
    db.execute("UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1", (new_cash, settled_at))
    rem_qty = old_qty - qty
    if rem_qty <= 0:
        db.execute("DELETE FROM v2_positions WHERE code = ?", (code,))
        pend_buys_after = int(
            db.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM v2_orders WHERE code = ? AND side = 'buy' AND status = 'pending'",
                (code,),
            ).fetchone()[0]
        )
        if pend_buys_after <= 0:
            db.execute(
                """
                UPDATE v2_conditional_orders
                SET status = 'cancelled', trigger_note = '持仓已全部卖出清仓，关联卖出保护条件单自动撤销', updated_at = ?
                WHERE code = ? AND side = 'sell' AND status IN ('active', 'waiting_parent')
                """,
                (settled_at, code),
            )
    else:
        locked = min(rem_qty, int(pos["locked_today_qty"]) if str(pos["locked_date"]) == trade_date else 0)
        db.execute(
            "UPDATE v2_positions SET quantity = ?, locked_today_qty = ?, updated_at = ? WHERE code = ?",
            (rem_qty, locked, settled_at, code),
        )
    db.execute(
        """
        UPDATE v2_orders
        SET status = 'filled', filled_price = ?, filled_amount = ?, fee = ?, realized_pnl = ?, filled_trade_date = ?, corp_basis_date = ?, settled_at = ?, note = ?
        WHERE id = ? AND status = 'pending'
        """,
        (exec_p, amount, fee, realized, trade_date, eff_corp_basis, settled_at, note_msg, oid),
    )
    return {
        "order_id": oid,
        "code": code,
        "name": name,
        "side": "sell",
        "quantity": qty,
        "filled_price": exec_p,
        "realized_pnl": realized,
        "note": note_msg,
    }


def _eval_bar_fill(
    *,
    code: str,
    side: str,
    otype: str,
    limit_p: float | None,
    day_str: str,
    open_p: float,
    high_p: float,
    low_p: float,
    lim_up: float | None,
    lim_dn: float | None,
) -> tuple[float | None, str]:
    eps = 0.0005 if market_feed.is_etf_code(code) else 0.001
    px_fmt = f".{_price_decimals(code)}f"
    if otype == "market":
        if side == "buy" and (lim_up is None or open_p < float(lim_up) - eps):
            return open_p, f"{day_str} 开盘市价撮合成交"
        if side == "sell" and (lim_dn is None or open_p > float(lim_dn) + eps):
            return open_p, f"{day_str} 开盘市价撮合成交"
        return None, ""
    assert limit_p is not None
    if side == "buy" and low_p <= limit_p and (lim_up is None or low_p < float(lim_up) - eps):
        return min(open_p, limit_p), f"{day_str} 触及限价 {limit_p:{px_fmt}} 元成交"
    if side == "sell" and high_p >= limit_p and (lim_dn is None or high_p > float(lim_dn) + eps):
        return max(open_p, limit_p), f"{day_str} 触及限价 {limit_p:{px_fmt}} 元成交"
    return None, ""


def _match_pending_rows(
    db,
    pending: list,
    quotes: dict[str, dict],
    *,
    feed: market_feed.MarketFeed,
) -> list[dict]:
    if not pending or not quotes:
        return []
    any_quote = next(iter(quotes.values()))
    sess = market_feed.session_info(feed._now(), latest_trade_date=any_quote["trade_date"])
    filled_events: list[dict] = []
    stamp = _now_iso(feed)

    # 在加锁前预拉跨多日离线挂单的历史日 K 线，避免在事务锁内做慢网络 I/O。
    hist_bars_by_code: dict[str, list[dict]] = {}
    for row in pending:
        code = str(row["code"])
        q = quotes.get(code)
        if q is None:
            continue
        q_day = str(q["trade_date"])
        sub_day = str(row["submitted_trade_date"])
        if q_day > sub_day and code not in hist_bars_by_code:
            try:
                gap_days = (date.fromisoformat(q_day) - date.fromisoformat(sub_day)).days
            except ValueError:
                gap_days = 1
            if gap_days > 4:
                try:
                    hist_bars_by_code[code] = feed.stock_chart(code, "day", limit=30)["bars"]
                except market_feed.MarketDataError:
                    hist_bars_by_code[code] = []

    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        # 必须先锁定账户行并重查挂单状态，杜绝并发读取/撤单与撮合竞态造成的双倍成交或凭空造币。
        db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        _unlock_t1_shares(db, any_quote["trade_date"])
        for cand in pending:
            row = db.execute(
                f"SELECT * FROM v2_orders WHERE id = ? AND status = 'pending'{lock_clause}",
                (int(cand["id"]),),
            ).fetchone()
            if row is None:
                continue
            code = str(row["code"])
            q = quotes.get(code)
            if q is None or not q["tradable"] or q["price"] is None:
                continue
            q_day = str(q["trade_date"])
            sub_day = str(row["submitted_trade_date"])
            # 09:15–09:29 集合竞价阶段禁止使用未成交试盘价提前撮合隔夜单或当日单。
            if q_day == sess["today"] and sess["state"] == "pre_open":
                continue
            crossed_session = q_day > sub_day
            if not sess["is_trading_hours"] and not crossed_session:
                continue

            side = str(row["side"])
            otype = str(row["order_type"])
            limit_p = float(row["limit_price"]) if row["limit_price"] is not None else None
            live_p = float(q["price"])
            open_p = float(q["open"]) if q["open"] is not None and q["open"] > 0 else live_p
            high_p = float(q["high"]) if q["high"] is not None and q["high"] > 0 else live_p
            low_p = float(q["low"]) if q["low"] is not None and q["low"] > 0 else live_p
            lim_up = q["limit_up"]
            lim_dn = q["limit_down"]

            fill_price = None
            fill_day = q_day
            filled_via_qfq_hist = False
            reason = ""
            if crossed_session:
                # 跨多日离线单按历史日 K 线从最早可成交交易日顺次撮合，杜绝时间穿越到多日后。
                bars = hist_bars_by_code.get(code, [])
                if bars:
                    prev_close_b: float | None = None
                    for b in bars:
                        b_day = str(b["date"])
                        b_close = float(b["close"])
                        if b_day <= sub_day:
                            prev_close_b = b_close
                            continue
                        if b_day >= q_day:
                            break
                        b_vol = float(b.get("volume", 0.0))
                        if b_vol <= 0.0:
                            prev_close_b = b_close
                            continue
                        b_dn, b_up = market_feed.calc_price_limits(
                            code, prev_close_b, is_st=bool(q.get("is_st")), day=b_day
                        )
                        cand_p, cand_r = _eval_bar_fill(
                            code=code,
                            side=side,
                            otype=otype,
                            limit_p=limit_p,
                            day_str=b_day,
                            open_p=float(b["open"]),
                            high_p=float(b["high"]),
                            low_p=float(b["low"]),
                            lim_up=b_up,
                            lim_dn=b_dn,
                        )
                        prev_close_b = b_close
                        if cand_p is not None:
                            fill_price = cand_p
                            fill_day = b_day
                            filled_via_qfq_hist = True
                            reason = cand_r
                            break
                if fill_price is None:
                    fill_price, reason = _eval_bar_fill(
                        code=code,
                        side=side,
                        otype=otype,
                        limit_p=limit_p,
                        day_str=q_day,
                        open_p=open_p,
                        high_p=high_p,
                        low_p=low_p,
                        lim_up=lim_up,
                        lim_dn=lim_dn,
                    )
            else:
                eps = 0.0005 if market_feed.is_etf_code(code) else 0.001
                px_fmt = f".{_price_decimals(code)}f"
                if otype == "market":
                    if side == "buy" and (lim_up is None or live_p < float(lim_up) - eps):
                        fill_price = live_p
                        reason = "盘中市价即时成交"
                    elif side == "sell" and (lim_dn is None or live_p > float(lim_dn) + eps):
                        fill_price = live_p
                        reason = "盘中市价即时成交"
                else:
                    assert limit_p is not None
                    if side == "buy" and live_p <= limit_p and (lim_up is None or live_p < float(lim_up) - eps):
                        fill_price = live_p
                        reason = f"盘中现价优于限价 {limit_p:{px_fmt}} 元即时成交"
                    elif side == "sell" and live_p >= limit_p and (lim_dn is None or live_p > float(lim_dn) + eps):
                        fill_price = live_p
                        reason = f"盘中现价达到限价 {limit_p:{px_fmt}} 元即时成交"

            if fill_price is not None:
                # stock_chart 日 K 为锚定 q_day 的前复权（qfq）序列；历史前复权成交的除权基准日须锚定 q_day 防止二次除权。
                ev = _execute_fill(
                    db,
                    order_row=row,
                    fill_price=fill_price,
                    trade_date=fill_day,
                    settled_at=stamp,
                    note_msg=reason,
                    corp_basis_date=q_day if filled_via_qfq_hist else fill_day,
                )
                if fill_day < any_quote["trade_date"]:
                    _unlock_t1_shares(db, any_quote["trade_date"])
                if ev is not None:
                    filled_events.append(ev)

    for ev in filled_events:
        side_lbl = "买入" if ev["side"] == "buy" else "卖出"
        pnl_tail = f"，实现盈亏 {ev['realized_pnl']:+.2f} 元" if ev.get("realized_pnl") is not None else ""
        dispatch_alert_if_enabled(
            db,
            category="order_fill",
            dedup_key=f"order_fill:{ev['order_id']}",
            title=f"模拟盘{side_lbl}成交：{ev['name']}({ev['code']})",
            body=f"{side_lbl} {ev['quantity']} 股 @ {ev['filled_price']} 元{pnl_tail}（{ev['note']}）",
            feed=feed,
        )
    return filled_events


def match_pending_orders(
    db,
    feed: market_feed.MarketFeed | None = None,
    *,
    prefetched_quotes: dict[str, dict] | None = None,
) -> int:
    """自动扫描并撮合已满足行情条件的挂单（撮合前先幂等校准除权除息，防止未除权股数或价格误成交）。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    pending = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id ASC").fetchall()
    if not pending:
        return 0
    codes = sorted({str(r["code"]) for r in pending})
    if prefetched_quotes is not None:
        quotes = {c: prefetched_quotes[c] for c in codes if c in prefetched_quotes}
    else:
        try:
            quotes = feed.batch_quotes(codes)
        except market_feed.MarketDataError:
            return 0
    if quotes:
        ref_day = max(str(q.get("trade_date") or "") for q in quotes.values())
        if ref_day:
            reconcile_corporate_actions(db, ref_day, feed=feed)
            pending = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id ASC").fetchall()
    return len(_match_pending_rows(db, pending, quotes, feed=feed))


def _fmt_conditional_order(r) -> dict:
    code = str(r["code"])
    dec = _price_decimals(code)
    ctype = str(r["cond_type"])
    status = str(r["status"])
    r_keys = r.keys()
    parent_oid = r["parent_order_id"] if "parent_order_id" in r_keys else None
    att_stop = r["attached_stop_price"] if "attached_stop_price" in r_keys else None
    return {
        "id": int(r["id"]),
        "code": code,
        "name": str(r["name"]),
        "side": str(r["side"]),
        "side_label": "买入" if str(r["side"]) == "buy" else "卖出",
        "cond_type": ctype,
        "cond_type_label": COND_ORDER_TYPES.get(ctype, {"label": ctype})["label"],
        "oco_group_id": str(r["oco_group_id"]) if r["oco_group_id"] else None,
        "parent_order_id": int(parent_oid) if parent_oid is not None else None,
        "trigger_price": round(float(r["trigger_price"]), dec),
        "trail_pct": round(float(r["trail_pct"]), 2) if r["trail_pct"] is not None else None,
        "extreme_price": round(float(r["extreme_price"]), dec) if r["extreme_price"] is not None else None,
        "attached_stop_price": round(float(att_stop), dec) if att_stop is not None else None,
        "order_price_mode": str(r["order_price_mode"]),
        "quantity": int(r["quantity"]),
        "linked_plan_id": int(r["linked_plan_id"]) if r["linked_plan_id"] is not None else None,
        "triggered_order_id": int(r["triggered_order_id"]) if r["triggered_order_id"] is not None else None,
        "status": status,
        "status_label": {
            "waiting_parent": "待父单成交",
            "active": "监控中",
            "triggered": "已触发",
            "cancelled": "已撤销",
            "expired": "已过期",
            "failed": "触发失败",
        }.get(status, status),
        "expire_date": str(r["expire_date"]) if r["expire_date"] else None,
        "note": str(r["note"]),
        "trigger_note": str(r["trigger_note"]),
        "created_at": str(r["created_at"]),
        "updated_at": str(r["updated_at"]),
    }


def list_conditional_orders(db, *, status_filter: str = "all", limit: int = 80) -> list[dict]:
    ensure_v2_schema(db)
    safe_lim = max(1, min(200, int(limit)))
    if status_filter == "active":
        rows = db.execute(
            "SELECT * FROM v2_conditional_orders WHERE status = 'active' ORDER BY id DESC LIMIT ?",
            (safe_lim,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM v2_conditional_orders ORDER BY CASE WHEN status IN ('active', 'waiting_parent') THEN 0 ELSE 1 END, id DESC LIMIT ?",
            (safe_lim,),
        ).fetchall()
    return [_fmt_conditional_order(r) for r in rows]


def _insert_cond_order_locked(
    db,
    *,
    code: str,
    name: str,
    side: str,
    cond_type: str,
    oco_group_id: str | None,
    parent_order_id: int | None = None,
    initial_status: str = "active",
    trigger_price: float,
    trail_pct: float | None,
    extreme_price: float | None,
    last_ratchet_date: str | None = None,
    attached_stop_price: float | None = None,
    order_price_mode: str,
    quantity: int,
    linked_plan_id: int | None,
    expire_date: str | None,
    note: str,
    stamp: str,
) -> int:
    if db_backend.is_postgres_conn(db):
        cur = db.execute(
            """
            INSERT INTO v2_conditional_orders(
                code, name, side, cond_type, oco_group_id, parent_order_id, trigger_price, trail_pct, extreme_price,
                last_ratchet_date, attached_stop_price, order_price_mode, quantity, linked_plan_id, status,
                expire_date, note, created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                code, name, side, cond_type, oco_group_id, parent_order_id, trigger_price, trail_pct, extreme_price,
                last_ratchet_date, attached_stop_price, order_price_mode, quantity, linked_plan_id, initial_status,
                expire_date, note, stamp, stamp,
            ),
        )
        return int(cur.fetchone()[0])
    cur = db.execute(
        """
        INSERT INTO v2_conditional_orders(
            code, name, side, cond_type, oco_group_id, parent_order_id, trigger_price, trail_pct, extreme_price,
            last_ratchet_date, attached_stop_price, order_price_mode, quantity, linked_plan_id, status,
            expire_date, note, created_at, updated_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            code, name, side, cond_type, oco_group_id, parent_order_id, trigger_price, trail_pct, extreme_price,
            last_ratchet_date, attached_stop_price, order_price_mode, quantity, linked_plan_id, initial_status,
            expire_date, note, stamp, stamp,
        ),
    )
    return int(cur.lastrowid)


def create_conditional_order(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """创建智能条件单（支持破位止损、目标止盈、移动跟踪止盈、突破追买及双边 OCO 止盈止损组）。"""
    if not isinstance(payload, dict):
        raise ValueError("条件单参数须为 JSON 对象")
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(str(payload.get("code", "")))
    detail = feed.stock_detail(canon)
    live_p = float(detail["price"] or 0.0)
    if live_p <= 0.0:
        raise ValueError(f"{detail['name']} 当前无有效参考报价")
    px_dec = _price_decimals(canon)

    raw_qty = payload.get("quantity")
    if isinstance(raw_qty, str) and raw_qty.strip().isdigit():
        raw_qty = int(raw_qty.strip())
    if type(raw_qty) is not int or raw_qty <= 0 or raw_qty > 100_000_000:
        raise ValueError("条件单委托股数须为 1 至 1 亿之间的正整数")
    quantity = raw_qty

    order_price_mode = str(payload.get("order_price_mode") or "market").strip().lower()
    if order_price_mode not in ("market", "trigger"):
        raise ValueError("触发委托方式仅支持 market（市价成交）或 trigger（按触发价限价）")

    expire_raw = str(payload.get("expire_date") or "").strip()
    expire_date: str | None = None
    if expire_raw:
        date.fromisoformat(expire_raw)
        expire_date = expire_raw

    raw_lpid = payload.get("linked_plan_id")
    linked_plan_id: int | None = None
    if raw_lpid is not None and raw_lpid != "":
        if isinstance(raw_lpid, bool) or type(raw_lpid) is not int or raw_lpid <= 0:
            raise ValueError("关联计划编号须为正整数")
        linked_plan_id = raw_lpid
    note = str(payload.get("note") or "").strip()[:120]
    stamp = _now_iso(feed)

    reconcile_corporate_actions(db, str(detail["trade_date"]), feed=feed)

    is_oco_pair = bool(payload.get("oco_pair")) or (
        payload.get("take_profit_price") not in (None, "") and payload.get("stop_loss_price") not in (None, "")
    )

    def _parse_pos_price(val, label: str) -> float:
        if val is None or val == "" or isinstance(val, bool):
            raise ValueError(f"请填写有效的{label}")
        try:
            f = float(val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}须为有效正数") from exc
        if not math.isfinite(f) or f <= 0.0 or f > 1_000_000.0:
            raise ValueError(f"{label}须在 0 至 1,000,000 元之间")
        return round(f, px_dec)

    created_ids: list[int] = []
    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        pos = db.execute(
            f"SELECT quantity FROM v2_positions WHERE code = ?{lock_clause}",
            (canon,),
        ).fetchone()
        held_qty = int(pos["quantity"]) if pos is not None else 0
        pending_buy_qty = int(
            db.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM v2_orders WHERE code = ? AND side = 'buy' AND status = 'pending'",
                (canon,),
            ).fetchone()[0]
        )
        protectable_qty = held_qty + pending_buy_qty

        if is_oco_pair:
            tp_price = _parse_pos_price(payload.get("take_profit_price"), "止盈触发价")
            sl_price = _parse_pos_price(payload.get("stop_loss_price"), "止损触发价")
            if tp_price <= sl_price:
                raise ValueError("OCO 止盈触发价必须高于止损触发价")
            if protectable_qty <= 0:
                raise ValueError("当前未持有该标的且无待成交买单，无法设置 OCO 止盈止损单")
            validate_order_quantity(canon, "sell", quantity, sellable_qty=protectable_qty)
            oco_gid = f"oco_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
            id_tp = _insert_cond_order_locked(
                db,
                code=canon,
                name=detail["name"],
                side="sell",
                cond_type="take_profit",
                oco_group_id=oco_gid,
                trigger_price=tp_price,
                trail_pct=None,
                extreme_price=None,
                order_price_mode=order_price_mode,
                quantity=quantity,
                linked_plan_id=linked_plan_id,
                expire_date=expire_date,
                note=note or "OCO 双边保护 · 目标止盈腿",
                stamp=stamp,
            )
            id_sl = _insert_cond_order_locked(
                db,
                code=canon,
                name=detail["name"],
                side="sell",
                cond_type="stop_loss",
                oco_group_id=oco_gid,
                trigger_price=sl_price,
                trail_pct=None,
                extreme_price=None,
                order_price_mode=order_price_mode,
                quantity=quantity,
                linked_plan_id=linked_plan_id,
                expire_date=expire_date,
                note=note or "OCO 双边保护 · 破位止损腿",
                stamp=stamp,
            )
            created_ids.extend([id_tp, id_sl])
        else:
            ctype = str(payload.get("cond_type") or "").strip().lower()
            if ctype not in COND_ORDER_TYPES:
                raise ValueError("不支持的条件单类型（可选 stop_loss / take_profit / trailing_stop / breakout_buy）")
            side = COND_ORDER_TYPES[ctype]["side"]
            if side == "buy":
                validate_order_quantity(canon, "buy", quantity)
            else:
                if protectable_qty <= 0:
                    raise ValueError("当前未持有该标的且无待成交买单，无法创建卖出保护条件单")
                validate_order_quantity(canon, "sell", quantity, sellable_qty=protectable_qty)

            trail_pct: float | None = None
            extreme_price: float | None = None
            init_ratchet_day: str | None = None
            att_stop_price: float | None = None
            if ctype == "trailing_stop":
                init_ratchet_day = str(detail["trade_date"])
                raw_trail = payload.get("trail_pct")
                if raw_trail not in (None, ""):
                    if isinstance(raw_trail, bool):
                        raise ValueError("回撤比例须为数字")
                    try:
                        tp_f = float(raw_trail)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("移动止盈回撤比例须为数字") from exc
                    if not math.isfinite(tp_f) or not (1.0 <= tp_f <= 35.0):
                        raise ValueError("移动跟踪回撤比例须在 1.0%–35.0% 之间")
                    trail_pct = round(tp_f, 2)
                    extreme_price = round(live_p, px_dec)
                    trigger_price = round(max(0.01, extreme_price * (1.0 - trail_pct / 100.0)), px_dec)
                else:
                    trigger_price = _parse_pos_price(payload.get("trigger_price"), "初始止损触发价")
                    if trigger_price >= live_p:
                        raise ValueError("移动跟踪止盈的初始触发价须低于当前现价")
                    extreme_price = round(live_p, px_dec)
                    trail_pct = round(max(1.0, min(35.0, (1.0 - trigger_price / live_p) * 100.0)), 2)
            else:
                trigger_price = _parse_pos_price(payload.get("trigger_price"), "触发价格")
                if ctype == "breakout_buy" and payload.get("attached_stop_price") not in (None, ""):
                    att_stop_price = _parse_pos_price(payload.get("attached_stop_price"), "联动止损触发价")
                    if att_stop_price >= trigger_price:
                        raise ValueError("突破追买的联动止损触发价须低于突破触发价")

            cid = _insert_cond_order_locked(
                db,
                code=canon,
                name=detail["name"],
                side=side,
                cond_type=ctype,
                oco_group_id=str(payload["oco_group_id"]).strip()[:64] if payload.get("oco_group_id") else None,
                trigger_price=trigger_price,
                trail_pct=trail_pct,
                extreme_price=extreme_price,
                last_ratchet_date=init_ratchet_day,
                attached_stop_price=att_stop_price,
                order_price_mode=order_price_mode,
                quantity=quantity,
                linked_plan_id=linked_plan_id,
                expire_date=expire_date,
                note=note or f"{COND_ORDER_TYPES[ctype]['label']}监控单",
                stamp=stamp,
            )
            created_ids.append(cid)
        if linked_plan_id is not None:
            db.execute(
                "UPDATE v2_trade_plans SET linked_order_id = NULL WHERE id = ? AND linked_order_id = -1",
                (linked_plan_id,),
            )

    overview = get_account_overview(db, feed=feed)
    created_items = [c for c in overview["conditional_orders"] if c["id"] in created_ids]
    return {
        "ok": True,
        "created": created_items,
        "account": overview,
    }


def cancel_conditional_order(db, cond_id: int, *, cancel_oco_group: bool = False, feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    stamp = _now_iso(feed)
    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        row = db.execute(f"SELECT * FROM v2_conditional_orders WHERE id = ?{lock_clause}", (int(cond_id),)).fetchone()
        if row is None:
            raise KeyError("未找到该笔条件单")
        if str(row["status"]) not in ("active", "waiting_parent"):
            raise ValueError("仅监控中或待父单成交的条件单可撤销")
        if cancel_oco_group and row["oco_group_id"]:
            db.execute(
                """
                UPDATE v2_conditional_orders
                SET status = 'cancelled', trigger_note = '用户撤销 OCO 条件单组', updated_at = ?
                WHERE oco_group_id = ? AND status IN ('active', 'waiting_parent')
                """,
                (stamp, str(row["oco_group_id"])),
            )
        else:
            db.execute(
                """
                UPDATE v2_conditional_orders
                SET status = 'cancelled', trigger_note = '用户主动撤销条件单', updated_at = ?
                WHERE id = ? AND status IN ('active', 'waiting_parent')
                """,
                (stamp, int(cond_id)),
            )
    return {"ok": True, "cond_id": int(cond_id), "account": get_account_overview(db, feed=feed)}


def _order_oco_candidates(
    active_rows: list,
    quotes: dict[str, dict],
    hist_bars_by_code: dict[str, list[dict]] | None = None,
) -> list:
    """跨日/跨多日离线同时触及 OCO 止盈与止损时，按最早触发交易日、开盘跳空方向与保守风控优先原则决定评估顺序。"""
    if len(active_rows) < 2:
        return active_rows
    oco_groups: dict[str, list] = {}
    for r in active_rows:
        gid = str(r["oco_group_id"] or "")
        if gid:
            oco_groups.setdefault(gid, []).append(r)
    bars_lookup = hist_bars_by_code or {}

    def _earliest_leg_hit(leg_row, q: dict, bars: list[dict]) -> tuple[str, float] | None:
        code_s = str(leg_row["code"])
        px_d = _price_decimals(code_s)
        q_day_s = str(q["trade_date"])
        created_d = str(leg_row["created_at"])[:10]
        exp_s = str(leg_row["expire_date"] or "")
        ctype_s = str(leg_row["cond_type"])
        cur_trig = float(leg_row["trigger_price"])
        live_v = float(q["price"])
        r_keys = leg_row.keys()
        ratchet_d = str((leg_row["last_ratchet_date"] if "last_ratchet_date" in r_keys else None) or "") or created_d
        start_d = ratchet_d if ctype_s == "trailing_stop" else created_d
        trail_p = float(leg_row["trail_pct"] or 5.0) if ctype_s == "trailing_stop" else 0.0
        prev_ext = float(leg_row["extreme_price"] or live_v) if ctype_s == "trailing_stop" else 0.0
        if q_day_s > created_d and bars:
            for b in bars:
                b_day = str(b["date"])
                if b_day <= start_d:
                    continue
                if b_day >= q_day_s:
                    break
                if exp_s and b_day > exp_s:
                    return None
                if float(b.get("volume", 0.0)) <= 0.0:
                    continue
                b_open = float(b["open"])
                b_high = float(b["high"])
                b_low = float(b["low"])
                b_close = float(b["close"])
                if ctype_s == "trailing_stop":
                    if b_low <= cur_trig + 1e-6:
                        return (b_day, b_open)
                    if b_high > prev_ext + 1e-6:
                        prev_ext = round(b_high, px_d)
                        cur_trig = round(max(cur_trig, prev_ext * (1.0 - trail_p / 100.0)), px_d)
                        ratchet_d = b_day
                    if b_close <= cur_trig + 1e-6:
                        return (b_day, b_close)
                elif ctype_s == "stop_loss" and b_low <= cur_trig + 1e-6:
                    return (b_day, b_open)
                elif ctype_s == "take_profit" and b_high >= cur_trig - 1e-6:
                    return (b_day, b_open)
        if exp_s and q_day_s > exp_s:
            return None
        open_v = float(q["open"]) if q.get("open") is not None and float(q["open"]) > 0 else live_v
        high_v = float(q["high"]) if q.get("high") is not None and float(q["high"]) > 0 else live_v
        low_v = float(q["low"]) if q.get("low") is not None and float(q["low"]) > 0 else live_v
        crossed = q_day_s > created_d
        if ctype_s == "trailing_stop":
            if q_day_s > ratchet_d:
                if low_v <= cur_trig + 1e-6:
                    return (q_day_s, open_v)
                peak_v = max(high_v, live_v)
                if peak_v > prev_ext + 1e-6:
                    cur_trig = round(max(cur_trig, round(peak_v, px_d) * (1.0 - trail_p / 100.0)), px_d)
                if live_v <= cur_trig + 1e-6:
                    return (q_day_s, live_v)
            else:
                peak_v = max(high_v, live_v) if crossed else live_v
                if peak_v > prev_ext + 1e-6:
                    cur_trig = round(max(cur_trig, round(peak_v, px_d) * (1.0 - trail_p / 100.0)), px_d)
                if live_v <= cur_trig + 1e-6:
                    return (q_day_s, live_v)
        elif ctype_s == "stop_loss":
            if (low_v if crossed else live_v) <= cur_trig + 1e-6:
                return (q_day_s, open_v)
        elif ctype_s == "take_profit":
            if (high_v if crossed else live_v) >= cur_trig - 1e-6:
                return (q_day_s, open_v)
        return None

    risk_first_groups: set[str] = set()
    tp_first_groups: set[str] = set()
    for gid, members in oco_groups.items():
        if len(members) < 2:
            continue
        tp_r = next((m for m in members if str(m["cond_type"]) == "take_profit"), None)
        sl_r = next((m for m in members if str(m["cond_type"]) in ("stop_loss", "trailing_stop")), None)
        if tp_r is None or sl_r is None:
            continue
        code_m = str(sl_r["code"])
        q = quotes.get(code_m)
        if q is None or q.get("price") is None:
            continue
        bars_m = bars_lookup.get(code_m, [])
        tp_hit = _earliest_leg_hit(tp_r, q, bars_m)
        sl_hit = _earliest_leg_hit(sl_r, q, bars_m)
        if tp_hit is not None and sl_hit is None:
            tp_first_groups.add(gid)
        elif sl_hit is not None and tp_hit is None:
            risk_first_groups.add(gid)
        elif tp_hit is not None and sl_hit is not None:
            if tp_hit[0] < sl_hit[0]:
                tp_first_groups.add(gid)
            elif sl_hit[0] < tp_hit[0]:
                risk_first_groups.add(gid)
            else:
                tp_trig = float(tp_r["trigger_price"])
                if tp_hit[1] >= tp_trig - 1e-6:
                    tp_first_groups.add(gid)
                else:
                    risk_first_groups.add(gid)
    if not risk_first_groups and not tp_first_groups:
        return active_rows

    def _oco_rank(r) -> tuple[int, int]:
        gid = str(r["oco_group_id"] or "")
        ct = str(r["cond_type"])
        if gid in risk_first_groups:
            return (0 if ct in ("stop_loss", "trailing_stop") else 1, int(r["id"]))
        if gid in tp_first_groups:
            return (0 if ct == "take_profit" else 1, int(r["id"]))
        return (0, int(r["id"]))

    return sorted(active_rows, key=_oco_rank)


def _match_conditional_rows(
    db,
    active_rows: list,
    quotes: dict[str, dict],
    *,
    feed: market_feed.MarketFeed,
) -> list[dict]:
    """扫描监控中的条件单：无前视偏差推进移动止盈棘轮日锚点，支持跨多日离线回放与突破买单联动止损保护。"""
    if not active_rows or not quotes:
        return []
    any_quote = next(iter(quotes.values()))
    sess = market_feed.session_info(feed._now(), latest_trade_date=any_quote["trade_date"])
    stamp = _now_iso(feed)
    triggered_events: list[dict] = []
    is_pg = db_backend.is_postgres_conn(db)
    lock_clause = " FOR UPDATE" if is_pg else ""

    hist_bars_by_code: dict[str, list[dict]] = {}
    for cand_r in active_rows:
        c_code = str(cand_r["code"])
        q_c = quotes.get(c_code)
        if q_c is None or c_code in hist_bars_by_code:
            continue
        q_d = str(q_c["trade_date"])
        r_keys = cand_r.keys()
        base_d = str((cand_r["last_ratchet_date"] if "last_ratchet_date" in r_keys else None) or "") or str(cand_r["created_at"])[:10]
        if q_d > base_d:
            try:
                gap_days = (date.fromisoformat(q_d) - date.fromisoformat(base_d)).days
            except ValueError:
                gap_days = 1
            if gap_days > 4:
                try:
                    hist_bars_by_code[c_code] = feed.stock_chart(c_code, "day", limit=30)["bars"]
                except market_feed.MarketDataError:
                    hist_bars_by_code[c_code] = []

    ordered_candidates = _order_oco_candidates(active_rows, quotes, hist_bars_by_code)

    with db_backend.transaction(db):
        db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        _unlock_t1_shares(db, any_quote["trade_date"])

        for cand in ordered_candidates:
            row = db.execute(
                f"SELECT * FROM v2_conditional_orders WHERE id = ? AND status = 'active'{lock_clause}",
                (int(cand["id"]),),
            ).fetchone()
            if row is None:
                continue
            cid = int(row["id"])
            code = str(row["code"])
            name = str(row["name"])
            side = str(row["side"])
            ctype = str(row["cond_type"])
            trig_p = float(row["trigger_price"])
            qty = int(row["quantity"])
            oco_gid = str(row["oco_group_id"]) if row["oco_group_id"] else None
            exp_d = str(row["expire_date"]) if row["expire_date"] else None
            px_dec = _price_decimals(code)

            q = quotes.get(code)
            if q is None or q["price"] is None:
                continue
            q_day = str(q["trade_date"])
            created_day = str(row["created_at"])[:10]
            r_keys = row.keys()
            ratchet_day = str((row["last_ratchet_date"] if "last_ratchet_date" in r_keys else None) or "") or created_day
            att_stop_val = row["attached_stop_price"] if "attached_stop_price" in r_keys else None

            if not q["tradable"] or (q_day == sess["today"] and sess["state"] == "pre_open"):
                if exp_d and q_day > exp_d:
                    db.execute(
                        "UPDATE v2_conditional_orders SET status = 'expired', trigger_note = ?, updated_at = ? WHERE id = ?",
                        (f"已超过条件单有效期 {exp_d}", stamp, cid),
                    )
                continue

            crossed_session = q_day > created_day
            if not sess["is_trading_hours"] and not crossed_session:
                continue

            live_p = float(q["price"])
            open_p = float(q["open"]) if q["open"] is not None and q["open"] > 0 else live_p
            high_p = float(q["high"]) if q["high"] is not None and q["high"] > 0 else live_p
            low_p = float(q["low"]) if q["low"] is not None and q["low"] > 0 else live_p
            lim_up = q.get("limit_up")
            lim_dn = q.get("limit_down")
            eps = 0.0005 if market_feed.is_etf_code(code) else 0.001

            hit = False
            hit_day = q_day
            hit_via_qfq_hist = False
            hit_lim_up = lim_up
            hit_lim_dn = lim_dn
            candidate_exec_p = live_p
            trig_reason = ""

            bars_hist = hist_bars_by_code.get(code, [])
            if crossed_session and bars_hist:
                prev_close_b: float | None = None
                start_anchor = ratchet_day if ctype == "trailing_stop" else created_day
                trail_pct_h = float(row["trail_pct"] or 5.0) if ctype == "trailing_stop" else 0.0
                prev_ext_h = float(row["extreme_price"] or live_p) if ctype == "trailing_stop" else 0.0
                expired_in_hist = False
                for b in bars_hist:
                    b_day = str(b["date"])
                    b_close = float(b["close"])
                    if b_day <= start_anchor:
                        prev_close_b = b_close
                        continue
                    if b_day >= q_day:
                        break
                    if exp_d and b_day > exp_d:
                        db.execute(
                            "UPDATE v2_conditional_orders SET status = 'expired', trigger_note = ?, updated_at = ? WHERE id = ?",
                            (f"已超过条件单有效期 {exp_d}", stamp, cid),
                        )
                        expired_in_hist = True
                        break
                    if float(b.get("volume", 0.0)) <= 0.0:
                        prev_close_b = b_close
                        continue
                    b_dn, b_up = market_feed.calc_price_limits(
                        code, prev_close_b, is_st=bool(q.get("is_st")), day=b_day
                    )
                    b_open = float(b["open"])
                    b_high = float(b["high"])
                    b_low = float(b["low"])
                    prev_close_b = b_close
                    if ctype == "trailing_stop":
                        if b_low <= trig_p + 1e-6:
                            hit = True
                            hit_day = b_day
                            hit_via_qfq_hist = True
                            hit_lim_up, hit_lim_dn = b_up, b_dn
                            candidate_exec_p = min(b_open, trig_p)
                            trig_reason = f"{COND_ORDER_TYPES[ctype]['label']}触发（{b_day} 触及 {trig_p:.{px_dec}f} 元）"
                            break
                        if b_high > prev_ext_h + 1e-6:
                            prev_ext_h = round(b_high, px_dec)
                            trig_p = round(max(trig_p, prev_ext_h * (1.0 - trail_pct_h / 100.0)), px_dec)
                            ratchet_day = b_day
                            db.execute(
                                """
                                UPDATE v2_conditional_orders
                                SET extreme_price = ?, trigger_price = ?, last_ratchet_date = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (prev_ext_h, trig_p, b_day, stamp, cid),
                            )
                        if b_close <= trig_p + 1e-6:
                            hit = True
                            hit_day = b_day
                            hit_via_qfq_hist = True
                            hit_lim_up, hit_lim_dn = b_up, b_dn
                            candidate_exec_p = b_close
                            trig_reason = f"{COND_ORDER_TYPES[ctype]['label']}触发（{b_day} 冲高回落破 {trig_p:.{px_dec}f} 元）"
                            break
                    elif ctype == "stop_loss" and b_low <= trig_p + 1e-6:
                        hit = True
                        hit_day = b_day
                        hit_via_qfq_hist = True
                        hit_lim_up, hit_lim_dn = b_up, b_dn
                        candidate_exec_p = min(b_open, trig_p)
                        trig_reason = f"{COND_ORDER_TYPES[ctype]['label']}触发（{b_day} 触及 {trig_p:.{px_dec}f} 元）"
                        break
                    elif ctype in ("take_profit", "breakout_buy") and b_high >= trig_p - 1e-6:
                        hit = True
                        hit_day = b_day
                        hit_via_qfq_hist = True
                        hit_lim_up, hit_lim_dn = b_up, b_dn
                        candidate_exec_p = max(b_open, trig_p)
                        lbl_t = "目标止盈触发" if ctype == "take_profit" else "放量突破追买触发"
                        trig_reason = f"{lbl_t}（{b_day} 触及 {trig_p:.{px_dec}f} 元）"
                        break
                if expired_in_hist:
                    continue

            if not hit:
                if exp_d and q_day > exp_d:
                    db.execute(
                        "UPDATE v2_conditional_orders SET status = 'expired', trigger_note = ?, updated_at = ? WHERE id = ?",
                        (f"已超过条件单有效期 {exp_d}", stamp, cid),
                    )
                    continue
                if ctype == "trailing_stop":
                    trail_pct = float(row["trail_pct"] or 5.0)
                    cur_ext_row = db.execute(
                        "SELECT extreme_price, trigger_price, last_ratchet_date FROM v2_conditional_orders WHERE id = ?",
                        (cid,),
                    ).fetchone()
                    prev_ext = float((cur_ext_row["extreme_price"] if cur_ext_row else None) or live_p)
                    trig_p = float((cur_ext_row["trigger_price"] if cur_ext_row else None) or trig_p)
                    ratchet_day = str((cur_ext_row["last_ratchet_date"] if cur_ext_row else None) or "") or ratchet_day
                    if q_day > ratchet_day:
                        # 当日尚未上移棘轮：先用全日最低价核验是否跌穿既有旧触发线；上移棘轮后记录 last_ratchet_date=q_day，防止当日后续巡检拿早盘低点误杀。
                        if low_p <= trig_p + 1e-6:
                            hit = True
                            candidate_exec_p = min(open_p, trig_p)
                            trig_reason = f"{COND_ORDER_TYPES[ctype]['label']}触发（触及 {trig_p:.{px_dec}f} 元）"
                        else:
                            probe_peak = max(high_p, live_p)
                            if probe_peak > prev_ext + 1e-6:
                                new_ext = round(probe_peak, px_dec)
                                new_trig = round(max(trig_p, new_ext * (1.0 - trail_pct / 100.0)), px_dec)
                                trig_p = new_trig
                                db.execute(
                                    """
                                    UPDATE v2_conditional_orders
                                    SET extreme_price = ?, trigger_price = ?, last_ratchet_date = ?, updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (new_ext, new_trig, q_day, stamp, cid),
                                )
                            if live_p <= trig_p + 1e-6:
                                hit = True
                                candidate_exec_p = live_p
                                trig_reason = f"{COND_ORDER_TYPES[ctype]['label']}触发（冲高后回撤破 {trig_p:.{px_dec}f} 元）"
                    else:
                        probe_peak = max(high_p, live_p) if crossed_session else live_p
                        if probe_peak > prev_ext + 1e-6:
                            new_ext = round(probe_peak, px_dec)
                            new_trig = round(max(trig_p, new_ext * (1.0 - trail_pct / 100.0)), px_dec)
                            trig_p = new_trig
                            db.execute(
                                """
                                UPDATE v2_conditional_orders
                                SET extreme_price = ?, trigger_price = ?, last_ratchet_date = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (new_ext, new_trig, q_day, stamp, cid),
                            )
                        if live_p <= trig_p + 1e-6:
                            hit = True
                            candidate_exec_p = live_p
                            trig_reason = f"{COND_ORDER_TYPES[ctype]['label']}触发（触及 {trig_p:.{px_dec}f} 元）"
                elif ctype == "stop_loss":
                    probe_lo = low_p if crossed_session else live_p
                    if probe_lo <= trig_p + 1e-6:
                        hit = True
                        candidate_exec_p = min(open_p, trig_p) if crossed_session else live_p
                        trig_reason = f"{COND_ORDER_TYPES[ctype]['label']}触发（触及 {trig_p:.{px_dec}f} 元）"
                elif ctype == "take_profit":
                    probe_hi = high_p if crossed_session else live_p
                    if probe_hi >= trig_p - 1e-6:
                        hit = True
                        candidate_exec_p = max(open_p, trig_p) if crossed_session else live_p
                        trig_reason = f"目标止盈触发（触及 {trig_p:.{px_dec}f} 元）"
                elif ctype == "breakout_buy":
                    probe_hi = high_p if crossed_session else live_p
                    if probe_hi >= trig_p - 1e-6:
                        hit = True
                        candidate_exec_p = max(open_p, trig_p) if crossed_session else live_p
                        trig_reason = f"放量突破追买触发（站上 {trig_p:.{px_dec}f} 元）"

            if not hit:
                continue

            acc = db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
            avail_cash = float(acc["cash"])
            order_mode = str(row["order_price_mode"])
            sub_otype = "market" if order_mode == "market" else "limit"
            sub_limit = round(trig_p, px_dec) if sub_otype == "limit" else None

            if side == "sell":
                pos = db.execute(
                    f"SELECT quantity, locked_today_qty, locked_date FROM v2_positions WHERE code = ?{lock_clause}",
                    (code,),
                ).fetchone()
                held_qty = int(pos["quantity"]) if pos is not None else 0
                if held_qty <= 0:
                    pend_buys = int(
                        db.execute(
                            "SELECT COALESCE(SUM(quantity), 0) FROM v2_orders WHERE code = ? AND side = 'buy' AND status = 'pending'",
                            (code,),
                        ).fetchone()[0]
                    )
                    if pend_buys <= 0:
                        if oco_gid:
                            db.execute(
                                """
                                UPDATE v2_conditional_orders
                                SET status = 'cancelled', trigger_note = '标的已无持仓，OCO 保护单组自动失效', updated_at = ?
                                WHERE oco_group_id = ? AND status IN ('active', 'waiting_parent')
                                """,
                                (stamp, oco_gid),
                            )
                        else:
                            db.execute(
                                """
                                UPDATE v2_conditional_orders
                                SET status = 'cancelled', trigger_note = '标的已无持仓，保护单自动失效', updated_at = ?
                                WHERE id = ?
                                """,
                                (stamp, cid),
                            )
                    continue
                locked_q = int(pos["locked_today_qty"]) if str(pos["locked_date"]) == hit_day else 0
                frozen_sell = int(
                    db.execute(
                        "SELECT COALESCE(SUM(quantity), 0) FROM v2_orders WHERE code = ? AND side = 'sell' AND status = 'pending'",
                        (code,),
                    ).fetchone()[0]
                )
                sellable = max(0, held_qty - locked_q - frozen_sell)
                if sellable <= 0:
                    db.execute(
                        "UPDATE v2_conditional_orders SET trigger_note = '已触价，但持仓受 T+1 或挂单冻结暂缓触发', updated_at = ? WHERE id = ?",
                        (stamp, cid),
                    )
                    continue
                exec_qty = min(qty, sellable)
                frozen_need = 0.0
            else:
                exec_qty = qty
                ref_p = sub_limit if sub_limit is not None else candidate_exec_p
                est_amt = round(ref_p * exec_qty, 2)
                est_fee = calc_trade_fee(code, "buy", est_amt)
                frozen_need = round(est_amt + est_fee, 2)
                if frozen_need > avail_cash + 1e-6:
                    db.execute(
                        """
                        UPDATE v2_conditional_orders
                        SET status = 'failed', trigger_note = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (f"触发时可用现金不足（需 {frozen_need:,.2f} 元，可用 {avail_cash:,.2f} 元）", stamp, cid),
                    )
                    continue
                db.execute(
                    "UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1",
                    (max(0.0, round(avail_cash - frozen_need, 2)), stamp),
                )

            order_note = f"条件单 #{cid} {trig_reason}"
            if is_pg:
                cur = db.execute(
                    """
                    INSERT INTO v2_orders(
                        code, name, side, order_type, limit_price, quantity, frozen_cash,
                        status, submitted_at, submitted_trade_date, note
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    RETURNING id
                    """,
                    (code, name, side, sub_otype, sub_limit, exec_qty, frozen_need, stamp, hit_day, order_note),
                )
                new_oid = int(cur.fetchone()[0])
            else:
                cur = db.execute(
                    """
                    INSERT INTO v2_orders(
                        code, name, side, order_type, limit_price, quantity, frozen_cash,
                        status, submitted_at, submitted_trade_date, note
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (code, name, side, sub_otype, sub_limit, exec_qty, frozen_need, stamp, hit_day, order_note),
                )
                new_oid = int(cur.lastrowid)

            can_fill_now = True
            if side == "buy" and hit_lim_up is not None and candidate_exec_p >= float(hit_lim_up) - eps:
                can_fill_now = False
            elif side == "sell" and hit_lim_dn is not None and candidate_exec_p <= float(hit_lim_dn) + eps:
                can_fill_now = False
            elif sub_otype == "limit" and sub_limit is not None:
                if side == "buy" and candidate_exec_p > sub_limit + eps:
                    can_fill_now = False
                elif side == "sell" and candidate_exec_p < sub_limit - eps:
                    can_fill_now = False

            eff_corp_basis_day = q_day if hit_via_qfq_hist else hit_day
            fill_ev = None
            if can_fill_now:
                inserted_ord = db.execute("SELECT * FROM v2_orders WHERE id = ?", (new_oid,)).fetchone()
                fill_ev = _execute_fill(
                    db,
                    order_row=inserted_ord,
                    fill_price=candidate_exec_p,
                    trade_date=hit_day,
                    settled_at=stamp,
                    note_msg=order_note,
                    corp_basis_date=eff_corp_basis_day,
                )
                if hit_day < any_quote["trade_date"]:
                    _unlock_t1_shares(db, any_quote["trade_date"])

            if side == "buy" and att_stop_val is not None and float(att_stop_val) > 0:
                ord_st_row = db.execute("SELECT status FROM v2_orders WHERE id = ?", (new_oid,)).fetchone()
                ord_st = str(ord_st_row["status"]) if ord_st_row is not None else "rejected"
                if ord_st in ("filled", "pending"):
                    child_stamp = f"{eff_corp_basis_day}{stamp[10:]}" if len(stamp) >= 10 else stamp
                    _insert_cond_order_locked(
                        db,
                        code=code,
                        name=name,
                        side="sell",
                        cond_type="stop_loss",
                        oco_group_id=None,
                        parent_order_id=new_oid,
                        initial_status="active" if ord_st == "filled" else "waiting_parent",
                        trigger_price=round(float(att_stop_val), px_dec),
                        trail_pct=None,
                        extreme_price=None,
                        order_price_mode="market",
                        quantity=exec_qty,
                        linked_plan_id=int(row["linked_plan_id"]) if row["linked_plan_id"] is not None else None,
                        expire_date=exp_d,
                        note=f"突破追买 #{cid} 联动破位止损保护",
                        stamp=child_stamp,
                    )

            db.execute(
                """
                UPDATE v2_conditional_orders
                SET status = 'triggered', triggered_order_id = ?, trigger_note = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_oid, trig_reason, stamp, cid),
            )
            if oco_gid:
                db.execute(
                    """
                    UPDATE v2_conditional_orders
                    SET status = 'cancelled', trigger_note = ?, updated_at = ?
                    WHERE oco_group_id = ? AND id <> ? AND status IN ('active', 'waiting_parent')
                    """,
                    (f"OCO 另一端 #{cid} 已触发，本单自动撤销", stamp, oco_gid, cid),
                )
            if row["linked_plan_id"] is not None:
                db.execute(
                    "UPDATE v2_trade_plans SET linked_order_id = ? WHERE id = ?",
                    (new_oid, int(row["linked_plan_id"])),
                )
            triggered_events.append(
                {
                    "cond_id": cid,
                    "order_id": new_oid,
                    "code": code,
                    "name": name,
                    "side": side,
                    "cond_type_label": COND_ORDER_TYPES[ctype]["label"],
                    "quantity": exec_qty,
                    "trigger_price": trig_p,
                    "filled_price": fill_ev["filled_price"] if fill_ev else None,
                    "realized_pnl": fill_ev["realized_pnl"] if fill_ev else None,
                    "reason": trig_reason,
                }
            )

    for ev in triggered_events:
        fill_txt = f"，已成交 @ {ev['filled_price']} 元" if ev["filled_price"] is not None else "，已转入挂单队列排队"
        pnl_txt = f"（实现盈亏 {ev['realized_pnl']:+.2f} 元）" if ev.get("realized_pnl") is not None else ""
        dispatch_alert_if_enabled(
            db,
            category="cond_trigger",
            dedup_key=f"cond_trig:{ev['cond_id']}",
            title=f"{ev['cond_type_label']}触发：{ev['name']}({ev['code']})",
            body=f"{ev['reason']}，数量 {ev['quantity']} 股{fill_txt}{pnl_txt}",
            feed=feed,
        )
    return triggered_events


def match_conditional_orders(
    db,
    feed: market_feed.MarketFeed | None = None,
    *,
    prefetched_quotes: dict[str, dict] | None = None,
) -> int:
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    active = db.execute("SELECT * FROM v2_conditional_orders WHERE status = 'active' ORDER BY id ASC").fetchall()
    if not active:
        return 0
    codes = sorted({str(r["code"]) for r in active})
    if prefetched_quotes is not None:
        quotes = {c: prefetched_quotes[c] for c in codes if c in prefetched_quotes}
    else:
        try:
            quotes = feed.batch_quotes(codes)
        except market_feed.MarketDataError:
            return 0
    if quotes:
        ref_day = max(str(q.get("trade_date") or "") for q in quotes.values())
        if ref_day:
            reconcile_corporate_actions(db, ref_day, feed=feed)
            active = db.execute("SELECT * FROM v2_conditional_orders WHERE status = 'active' ORDER BY id ASC").fetchall()
    return len(_match_conditional_rows(db, active, quotes, feed=feed))


def _parallel_day_charts(
    codes: list[str],
    *,
    feed: market_feed.MarketFeed,
    allow_fetch: bool = True,
    prefetched: dict[str, dict] | None = None,
    max_fetch: int = 25,
) -> dict[str, list[dict]]:
    """并发读取/复用多只股票的 160 日前复权日K序列，供自选列表、选股增强与盘后体检复用统一四维打分。"""
    bars_map: dict[str, list[dict]] = {}
    missing: list[str] = []
    is_real_feed = type(feed) is market_feed.MarketFeed
    for c in codes:
        if prefetched is not None and c in prefetched:
            b = prefetched[c].get("bars")
            if isinstance(b, list) and b:
                bars_map[c] = b
                continue
        if is_real_feed:
            cached = feed.cached_day_chart(c, 160)
            if cached is not None:
                b = cached.get("bars")
                if isinstance(b, list) and b:
                    bars_map[c] = b
                    continue
        if allow_fetch:
            missing.append(c)

    if not missing:
        return bars_map

    def _one(code: str) -> list[dict] | None:
        try:
            chart = feed.stock_chart(code, "day", 160)
        except market_feed.MarketDataError:
            return None
        b = chart.get("bars")
        return b if isinstance(b, list) and b else None

    if len(missing) == 1:
        b0 = _one(missing[0])
        if b0 is not None:
            bars_map[missing[0]] = b0
        return bars_map

    futs = {c: _EXEC.submit(_one, c) for c in missing[:max_fetch]}
    for c, fut in futs.items():
        b = fut.result()
        if b is not None:
            bars_map[c] = b
    return bars_map


def get_watchlist(
    db,
    *,
    mode: str = "swing",
    feed: market_feed.MarketFeed | None = None,
    prefetched_quotes: dict[str, dict] | None = None,
    _watch_rows: list | None = None,
    prefetched_charts: dict[str, dict] | None = None,
    prefetched_scores: dict[str, dict] | None = None,
    allow_chart_fetch: bool = True,
) -> list[dict]:
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    rows = (
        _watch_rows
        if _watch_rows is not None
        else db.execute(
            "SELECT code, name, note, added_price, added_at, sort_order FROM v2_watchlist ORDER BY sort_order ASC, added_at DESC"
        ).fetchall()
    )
    if not rows:
        return []
    codes = [str(r["code"]) for r in rows]
    quotes: dict[str, dict] = {}
    f_charts = _EXEC.submit(
        _parallel_day_charts,
        codes,
        feed=feed,
        allow_fetch=allow_chart_fetch,
        prefetched=prefetched_charts,
    ) if (prefetched_quotes is None and allow_chart_fetch) else None

    if prefetched_quotes is not None:
        quotes = {c: prefetched_quotes[c] for c in codes if c in prefetched_quotes}
    else:
        try:
            quotes = feed.batch_quotes(codes)
        except market_feed.MarketDataError:
            quotes = {}

    bars_by_code = (
        f_charts.result()
        if f_charts is not None
        else _parallel_day_charts(codes, feed=feed, allow_fetch=allow_chart_fetch, prefetched=prefetched_charts)
    )

    items: list[dict] = []
    for r in rows:
        code = str(r["code"])
        q = quotes.get(code)
        bar_scored = False
        if prefetched_scores is not None and code in prefetched_scores:
            scored = prefetched_scores[code]
            bar_scored = True
            price = q["price"] if q is not None else r["added_price"]
            pct = q["pct_change"] if q is not None else None
            name = (q["name"] or str(r["name"])) if q is not None else str(r["name"])
        elif q is not None:
            bars = bars_by_code.get(code)
            if bars:
                scored = quant_v2.score_stock_with_bars(q, bars, mode=mode)
                bar_scored = True
            else:
                scored = quant_v2.score_pool_item(q, mode=mode)
            price = q["price"]
            pct = q["pct_change"]
            name = q["name"] or str(r["name"])
        else:
            scored = None
            price = r["added_price"]
            pct = None
            name = str(r["name"])
        added_p = float(r["added_price"]) if r["added_price"] is not None else None
        since_pct = round((float(price) / added_p - 1.0) * 100.0, 2) if (price is not None and added_p and added_p > 0) else None
        items.append(
            {
                "code": code,
                "name": name,
                "board": market_feed.board_name(code),
                "note": str(r["note"]),
                "added_price": added_p,
                "added_at": str(r["added_at"]),
                "price": price,
                "pct_change": pct,
                "since_added_pct": since_pct,
                "score": scored["total_score"] if scored else None,
                "rating": scored["rating"] if scored else "neutral",
                "rating_label": scored["rating_label"] if scored else "待刷新",
                "rating_tone": scored["rating_tone"] if scored else "neutral",
                "levels": scored["levels"] if scored else None,
                "bar_scored": bar_scored,
            }
        )
    return items


def add_watchlist(db, code: str, *, note: str = "", feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(code)
    detail = feed.stock_detail(canon)
    clean_note = note.strip()[:120]
    stamp = _now_iso(feed)
    with db_backend.transaction(db):
        max_ord = db.execute("SELECT COALESCE(MAX(sort_order), 0) FROM v2_watchlist").fetchone()[0]
        db.execute(
            """
            INSERT INTO v2_watchlist(code, name, note, added_price, added_at, sort_order)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                note = CASE WHEN excluded.note <> '' THEN excluded.note ELSE v2_watchlist.note END
            """,
            (canon, detail["name"], clean_note, detail["price"], stamp, int(max_ord) + 1),
        )
    return {"ok": True, "code": canon, "name": detail["name"], "price": detail["price"]}


def remove_watchlist(db, code: str, *, feed: market_feed.MarketFeed | None = None) -> dict:
    ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(code)
    with db_backend.transaction(db):
        db.execute("DELETE FROM v2_watchlist WHERE code = ?", (canon,))
    return {"ok": True, "code": canon}


def get_account_overview(
    db,
    *,
    feed: market_feed.MarketFeed | None = None,
    overview_meta: dict | None = None,
    prefetched_quotes: dict[str, dict] | None = None,
    prefetched_bench_bars: list[dict] | None = None,
) -> dict:
    """汇总 7×24 仿真实券商模拟账户：自动除权校准、撮合待定挂单与条件单/OCO、重估持仓市值、更新净值与沪深300对比曲线。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)

    pending_rows = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id ASC").fetchall()
    pending_cond_rows = db.execute(
        "SELECT * FROM v2_conditional_orders WHERE status IN ('active', 'waiting_parent') ORDER BY id ASC"
    ).fetchall()
    plan_code_rows = db.execute("SELECT DISTINCT code FROM v2_trade_plans WHERE outcome_status = 'pending'").fetchall()
    pos_rows = db.execute("SELECT * FROM v2_positions ORDER BY updated_at DESC").fetchall()
    eq_rows = db.execute(
        "SELECT day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav FROM v2_equity_curve ORDER BY day ASC LIMIT 120"
    ).fetchall()
    known_bench_days = {str(r["day"]) for r in eq_rows if r["benchmark_close"] is not None}

    pos_codes_list = [str(r["code"]) for r in pos_rows]
    corp_codes_list = list(
        dict.fromkeys(
            [
                *pos_codes_list,
                *(str(r["code"]) for r in pending_cond_rows),
                *(str(r["code"]) for r in plan_code_rows),
            ]
        )
    )
    needed_quote_codes = sorted(
        {
            *(str(r["code"]) for r in pending_rows),
            *(str(r["code"]) for r in pending_cond_rows),
            *pos_codes_list,
        }
    )
    need_quotes = prefetched_quotes is None and bool(needed_quote_codes)
    need_overview = overview_meta is None
    need_bench_upfront = prefetched_bench_bars is None and not known_bench_days
    need_corp_actions = bool(corp_codes_list)

    task_count = int(need_quotes) + int(need_overview) + int(need_bench_upfront) + int(need_corp_actions)
    quotes: dict[str, dict] = dict(prefetched_quotes) if prefetched_quotes is not None else {}
    b_bars: list[dict] | None = prefetched_bench_bars
    corp_actions_map: dict[str, list[dict]] = {}

    if task_count >= 2:
        f_q = _EXEC.submit(feed.batch_quotes, needed_quote_codes) if need_quotes else None
        f_ov = _EXEC.submit(feed.market_overview) if need_overview else None
        f_b = _EXEC.submit(feed.benchmark_bars, 60) if need_bench_upfront else None
        f_ca = _EXEC.submit(prefetch_corporate_actions, corp_codes_list, feed=feed) if need_corp_actions else None
        if f_q is not None:
            try:
                quotes = f_q.result()
            except market_feed.MarketDataError:
                quotes = {}
        if f_ov is not None:
            try:
                overview_meta = f_ov.result()
            except market_feed.MarketDataError:
                overview_meta = None
        if f_b is not None:
            try:
                b_bars = f_b.result()
            except market_feed.MarketDataError:
                b_bars = []
        if f_ca is not None:
            corp_actions_map = f_ca.result()
    else:
        if need_quotes:
            try:
                quotes = feed.batch_quotes(needed_quote_codes)
            except market_feed.MarketDataError:
                quotes = {}
        if need_overview:
            try:
                overview_meta = feed.market_overview()
            except market_feed.MarketDataError:
                overview_meta = None
        if need_bench_upfront:
            try:
                b_bars = feed.benchmark_bars(limit=60)
            except market_feed.MarketDataError:
                b_bars = []
        if need_corp_actions:
            corp_actions_map = prefetch_corporate_actions(corp_codes_list, feed=feed)

    if overview_meta is not None:
        trade_date = overview_meta["trade_date"]
        sess = overview_meta["session"]
    else:
        sess = market_feed.session_info(feed._now())
        trade_date = sess["today"]

    if corp_actions_map:
        reconcile_corporate_actions(db, trade_date, feed=feed, actions_by_code=corp_actions_map)
        pending_rows = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id ASC").fetchall()

    if pending_rows and quotes:
        _match_pending_rows(
            db,
            pending_rows,
            {c: quotes[c] for c in {str(r["code"]) for r in pending_rows} if c in quotes},
            feed=feed,
        )

    active_cond_rows = db.execute("SELECT * FROM v2_conditional_orders WHERE status = 'active' ORDER BY id ASC").fetchall()
    if active_cond_rows and quotes:
        _match_conditional_rows(
            db,
            active_cond_rows,
            {c: quotes[c] for c in {str(r["code"]) for r in active_cond_rows} if c in quotes},
            feed=feed,
        )

    # 网络 I/O 后在同一事务内完成 T+1 解锁并紧邻重读现金、待撮合挂单、条件单与持仓，彻底消除并发下单 TOCTOU 竞态。
    with db_backend.transaction(db):
        _unlock_t1_shares(db, trade_date)
        acc = db.execute("SELECT initial_cash, cash, created_at FROM v2_account WHERE id = 1").fetchone()
        pending_orders = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id DESC").fetchall()
        pos_rows = db.execute("SELECT * FROM v2_positions ORDER BY updated_at DESC").fetchall()
        order_rows = db.execute("SELECT * FROM v2_orders ORDER BY id DESC LIMIT 60").fetchall()
        cond_rows = db.execute(
            "SELECT * FROM v2_conditional_orders ORDER BY CASE WHEN status IN ('active', 'waiting_parent') THEN 0 ELSE 1 END, id DESC LIMIT 60"
        ).fetchall()
        corp_applied_rows = db.execute(
            "SELECT * FROM v2_corp_actions_applied WHERE scope_key = 'manual' ORDER BY applied_at DESC LIMIT 20"
        ).fetchall()
    initial_cash = float(acc["initial_cash"])
    available_cash = round(float(acc["cash"]), 2)

    frozen_cash = round(sum(float(r["frozen_cash"]) for r in pending_orders if str(r["side"]) == "buy"), 2)
    pending_sell_by_code: dict[str, int] = {}
    for r in pending_orders:
        if str(r["side"]) == "sell":
            c = str(r["code"])
            pending_sell_by_code[c] = pending_sell_by_code.get(c, 0) + int(r["quantity"])

    active_cond_by_code: dict[str, list[dict]] = {}
    formatted_conds = [_fmt_conditional_order(r) for r in cond_rows]
    active_cond_count = 0
    waiting_cond_count = 0
    for c_item in formatted_conds:
        if c_item["status"] == "active":
            active_cond_count += 1
            active_cond_by_code.setdefault(c_item["code"], []).append(c_item)
        elif c_item["status"] == "waiting_parent":
            waiting_cond_count += 1

    positions: list[dict] = []
    market_value = 0.0
    today_pnl = 0.0
    unrealized_pnl = 0.0

    for r in pos_rows:
        code = str(r["code"])
        qty = int(r["quantity"])
        locked = int(r["locked_today_qty"]) if str(r["locked_date"]) == trade_date else 0
        frozen_sell = pending_sell_by_code.get(code, 0)
        sellable = max(0, qty - locked - frozen_sell)
        avg_cost = float(r["avg_cost"])
        q = quotes.get(code)
        price = float(q["price"]) if (q is not None and q["price"] is not None) else avg_cost
        prev_c = float(q["prev_close"]) if (q is not None and q["prev_close"] is not None) else price
        pct_chg = q["pct_change"] if q is not None else 0.0
        mv = round(price * qty, 2)
        pnl = round((price - avg_cost) * qty, 2)
        pnl_pct = round((price / avg_cost - 1.0) * 100.0, 2) if avg_cost > 0 else 0.0
        # 当日新买部分按现价减成本计当日盈亏，隔夜老仓按现价减昨收计
        overnight_qty = max(0, qty - locked)
        item_today_pnl = round(overnight_qty * (price - prev_c) + locked * (price - avg_cost), 2)

        pos_conds = active_cond_by_code.get(code, [])
        stop_cond = next((x for x in pos_conds if x["cond_type"] in ("stop_loss", "trailing_stop")), None)
        tp_cond = next((x for x in pos_conds if x["cond_type"] == "take_profit"), None)

        market_value += mv
        unrealized_pnl += pnl
        today_pnl += item_today_pnl
        positions.append(
            {
                "code": code,
                "name": q["name"] if q is not None else str(r["name"]),
                "board": market_feed.board_name(code),
                "industry": q.get("industry", "—") if q is not None else "—",
                "quantity": qty,
                "sellable_qty": sellable,
                "locked_today_qty": locked,
                "frozen_sell_qty": frozen_sell,
                "avg_cost": round(avg_cost, 3),
                "price": round(price, _price_decimals(code)),
                "pct_change": pct_chg,
                "market_value": mv,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "today_pnl": item_today_pnl,
                "active_stop_price": stop_cond["trigger_price"] if stop_cond is not None else None,
                "active_take_profit_price": tp_cond["trigger_price"] if tp_cond is not None else None,
                "has_protection": stop_cond is not None,
            }
        )

    market_value = round(market_value, 2)
    total_cash = round(available_cash + frozen_cash, 2)
    total_assets = round(total_cash + market_value, 2)
    for p in positions:
        p["weight_pct"] = round(p["market_value"] / total_assets * 100.0, 1) if total_assets > 0 else 0.0

    total_pnl = round(total_assets - initial_cash, 2)
    total_return_pct = round((total_assets / initial_cash - 1.0) * 100.0, 2) if initial_cash > 0 else 0.0
    pos_ratio_pct = round(market_value / total_assets * 100.0, 1) if total_assets > 0 else 0.0
    nav = round(total_assets / initial_cash, 4) if initial_cash > 0 else 1.0

    today_eq = next((r for r in eq_rows if str(r["day"]) == trade_date), None)
    if today_eq is None and len(eq_rows) == 120:
        today_eq = db.execute(
            "SELECT day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav FROM v2_equity_curve WHERE day = ?",
            (trade_date,),
        ).fetchone()

    has_today_bench = today_eq is not None and today_eq["benchmark_close"] is not None
    bench_close: float | None = None
    if not has_today_bench:
        if b_bars is None:
            try:
                b_bars = feed.benchmark_bars(limit=60)
            except market_feed.MarketDataError:
                b_bars = []
        if b_bars:
            bench_close = float(b_bars[-1]["close"])
            if len(b_bars) >= 2:
                with _BENCH_META_LOCK:
                    _BENCH_PREV_DAY[trade_date] = str(b_bars[-2]["date"])
    elif b_bars and len(b_bars) >= 2:
        with _BENCH_META_LOCK:
            _BENCH_PREV_DAY[trade_date] = str(b_bars[-2]["date"])

    eq_unchanged = (
        has_today_bench
        and round(float(today_eq["total_assets"]), 2) == total_assets
        and round(float(today_eq["cash"]), 2) == total_cash
        and round(float(today_eq["market_value"]), 2) == market_value
        and round(float(today_eq["nav"]), 4) == nav
    )
    if not eq_unchanged:
        stamp = _now_iso(feed)
        with db_backend.transaction(db):
            first_eq = (
                eq_rows[0]
                if eq_rows
                else db.execute("SELECT benchmark_close FROM v2_equity_curve ORDER BY day ASC LIMIT 1").fetchone()
            )
            if first_eq is not None and first_eq["benchmark_close"] is not None:
                base_bench = float(first_eq["benchmark_close"])
            elif b_bars and len(b_bars) >= 2 and float(b_bars[-2]["close"] or 0.0) > 0.0:
                prev_day_seed = str(b_bars[-2]["date"])
                prev_bench_seed = float(b_bars[-2]["close"])
                if prev_day_seed < trade_date:
                    db.execute(
                        """
                        INSERT INTO v2_equity_curve(day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav, updated_at)
                        VALUES(?, ?, ?, 0.0, 1.0, ?, 1.0, ?)
                        ON CONFLICT(day) DO NOTHING
                        """,
                        (prev_day_seed, initial_cash, initial_cash, prev_bench_seed, stamp),
                    )
                base_bench = prev_bench_seed
            else:
                base_bench = bench_close
            bench_nav = (
                round(bench_close / base_bench, 4)
                if (bench_close is not None and base_bench is not None and base_bench > 0)
                else (1.0 if today_eq is None else None)
            )
            db.execute(
                """
                INSERT INTO v2_equity_curve(day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day) DO UPDATE SET
                    total_assets = excluded.total_assets,
                    cash = excluded.cash,
                    market_value = excluded.market_value,
                    nav = excluded.nav,
                    benchmark_close = COALESCE(excluded.benchmark_close, v2_equity_curve.benchmark_close),
                    benchmark_nav = COALESCE(excluded.benchmark_nav, v2_equity_curve.benchmark_nav),
                    updated_at = excluded.updated_at
                """,
                (trade_date, total_assets, total_cash, market_value, nav, bench_close, bench_nav, stamp),
            )
        eq_rows = db.execute(
            "SELECT day, total_assets, nav, benchmark_nav FROM v2_equity_curve ORDER BY day ASC LIMIT 120"
        ).fetchall()

    equity_curve = [
        {
            "date": str(r["day"]),
            "total_assets": round(float(r["total_assets"]), 2),
            "account_return_pct": round((float(r["nav"]) - 1.0) * 100.0, 2),
            "benchmark_return_pct": round(((float(r["benchmark_nav"]) if r["benchmark_nav"] is not None else 1.0) - 1.0) * 100.0, 2),
        }
        for r in eq_rows
    ]
    if len(equity_curve) == 1:
        only_day = equity_curve[0]["date"]
        if b_bars and len(b_bars) >= 2:
            prev_day = str(b_bars[-2]["date"])
        else:
            with _BENCH_META_LOCK:
                cached_prev = _BENCH_PREV_DAY.get(only_day)
            prev_day = cached_prev if cached_prev is not None else _prev_weekday_str(only_day)
        if prev_day < only_day:
            equity_curve.insert(
                0,
                {
                    "date": prev_day,
                    "total_assets": initial_cash,
                    "account_return_pct": 0.0,
                    "benchmark_return_pct": 0.0,
                },
            )

    def _fmt_order(r) -> dict:
        c = str(r["code"])
        dec = _price_decimals(c)
        return {
            "id": int(r["id"]),
            "code": c,
            "name": str(r["name"]),
            "side": str(r["side"]),
            "side_label": "买入" if str(r["side"]) == "buy" else "卖出",
            "order_type": str(r["order_type"]),
            "order_type_label": "市价单" if str(r["order_type"]) == "market" else "限价单",
            "limit_price": round(float(r["limit_price"]), dec) if r["limit_price"] is not None else None,
            "quantity": int(r["quantity"]),
            "frozen_cash": round(float(r["frozen_cash"]), 2),
            "status": str(r["status"]),
            "status_label": {
                "pending": "待撮合",
                "filled": "已成交",
                "cancelled": "已撤单",
                "rejected": "已废单",
            }[str(r["status"])],
            "filled_price": round(float(r["filled_price"]), dec) if r["filled_price"] is not None else None,
            "filled_amount": round(float(r["filled_amount"]), 2) if r["filled_amount"] is not None else None,
            "fee": round(float(r["fee"]), 2) if r["fee"] is not None else None,
            "realized_pnl": round(float(r["realized_pnl"]), 2) if r["realized_pnl"] is not None else None,
            "submitted_at": str(r["submitted_at"]),
            "settled_at": str(r["settled_at"]) if r["settled_at"] is not None else None,
            "note": str(r["note"]),
        }

    formatted_orders = [_fmt_order(r) for r in order_rows]
    formatted_pending = [_fmt_order(r) for r in pending_orders]
    corp_history = [
        {
            "code": str(r["code"]),
            "name": str(r["name"]),
            "ex_date": str(r["ex_date"]),
            "plan_text": str(r["plan_text"]),
            "pre_qty": int(r["pre_qty"]),
            "post_qty": int(r["post_qty"]),
            "cash_credited": round(float(r["cash_credited"]), 2),
            "applied_at": str(r["applied_at"]),
        }
        for r in corp_applied_rows
    ]
    return {
        "session": sess,
        "summary": {
            "initial_cash": initial_cash,
            "available_cash": available_cash,
            "frozen_cash": frozen_cash,
            "market_value": market_value,
            "total_assets": total_assets,
            "total_pnl": total_pnl,
            "total_return_pct": total_return_pct,
            "unrealized_pnl": round(unrealized_pnl, 2),
            "today_pnl": round(today_pnl, 2),
            "position_ratio_pct": pos_ratio_pct,
            "position_count": len(positions),
            "pending_count": len(pending_orders),
            "conditional_active_count": active_cond_count,
            "conditional_waiting_count": waiting_cond_count,
        },
        "positions": positions,
        "pending_orders": formatted_pending,
        "conditional_orders": formatted_conds,
        "corporate_actions": corp_history,
        "orders": formatted_orders,
        "equity_curve": equity_curve,
    }


def submit_order(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """7×24 提交模拟买入/卖出委托：交易时段达价立即撮合，非交易时段或未触价限价单自动进入待成交队列。"""
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(str(payload.get("code", "")))
    side = str(payload.get("side", "")).strip().lower()
    order_type = str(payload.get("order_type", "market")).strip().lower()
    if order_type not in ("market", "limit"):
        raise ValueError("委托类型须为 market（市价单）或 limit（限价单）")
    raw_qty = payload.get("quantity")
    if isinstance(raw_qty, str) and raw_qty.strip().isdigit():
        raw_qty = int(raw_qty.strip())
    if type(raw_qty) is not int:
        raise ValueError("委托股数须为整数")
    quantity = raw_qty

    linked_plan_id: int | None = None
    raw_lpid = payload.get("linked_plan_id")
    if raw_lpid not in (None, ""):
        if isinstance(raw_lpid, bool):
            raise ValueError("关联交易计划 ID 无效")
        if isinstance(raw_lpid, str) and raw_lpid.strip().isdigit():
            raw_lpid = int(raw_lpid.strip())
        if type(raw_lpid) is not int or raw_lpid <= 0 or raw_lpid > 2**62:
            raise ValueError("关联交易计划 ID 须为有效正整数")
        linked_plan_id = raw_lpid

    detail = feed.stock_detail(canon)
    live_price = detail["price"]
    if live_price is None or live_price <= 0:
        raise ValueError(f"{detail['name']} 当前暂无有效参考报价，无法计算委托金额")
    trade_date = detail["trade_date"]
    sess = market_feed.session_info(feed._now(), latest_trade_date=trade_date)

    px_dec = _price_decimals(canon)
    px_eps = 0.0005 if market_feed.is_etf_code(canon) else 0.001
    px_fmt = f".{px_dec}f"
    limit_price: float | None = None
    if order_type == "limit":
        raw_lp = payload.get("limit_price")
        if raw_lp is None or raw_lp == "" or isinstance(raw_lp, bool):
            raise ValueError("限价单请填写有效的委托价格")
        try:
            lp_f = float(raw_lp)
        except (TypeError, ValueError) as exc:
            raise ValueError("限价单价格须为正数") from exc
        if not math.isfinite(lp_f) or lp_f <= 0 or lp_f > 1_000_000.0:
            raise ValueError("限价单价格须在 0 至 1,000,000 元之间")
        limit_price = round(lp_f, px_dec)
        if sess["is_trading_hours"]:
            if detail["limit_up"] is not None and limit_price > float(detail["limit_up"]) + px_eps:
                raise ValueError(f"委托价超过当日涨停价 {detail['limit_up']:{px_fmt}} 元")
            if detail["limit_down"] is not None and limit_price < float(detail["limit_down"]) - px_eps:
                raise ValueError(f"委托价低于当日跌停价 {detail['limit_down']:{px_fmt}} 元")

    # 可选在买入同时预挂止盈/止损保护单（括号单 Bracket Order）
    attach_sl = payload.get("stop_loss_price")
    attach_tp = payload.get("take_profit_price")
    parsed_sl: float | None = None
    parsed_tp: float | None = None
    if side == "buy":
        if attach_sl not in (None, ""):
            if isinstance(attach_sl, bool):
                raise ValueError("附加止损触发价格式无效")
            try:
                parsed_sl = round(float(attach_sl), px_dec)
            except (TypeError, ValueError) as exc:
                raise ValueError("附加止损触发价格式无效") from exc
            if not math.isfinite(parsed_sl) or parsed_sl <= 0 or parsed_sl > 1_000_000.0:
                raise ValueError("附加止损触发价须在 0 至 1,000,000 元之间")
        if attach_tp not in (None, ""):
            if isinstance(attach_tp, bool):
                raise ValueError("附加止盈触发价格式无效")
            try:
                parsed_tp = round(float(attach_tp), px_dec)
            except (TypeError, ValueError) as exc:
                raise ValueError("附加止盈触发价格式无效") from exc
            if not math.isfinite(parsed_tp) or parsed_tp <= 0 or parsed_tp > 1_000_000.0:
                raise ValueError("附加止盈触发价须在 0 至 1,000,000 元之间")
        if parsed_sl is not None and parsed_tp is not None and parsed_tp <= parsed_sl:
            raise ValueError("附加止盈触发价须高于附加止损触发价")

    reconcile_corporate_actions(db, trade_date, feed=feed)

    stamp = _now_iso(feed)
    user_note = str(payload.get("note") or "").strip()[:120]
    risk_hint = None
    fill_event: dict | None = None

    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        # 严格先锁定 v2_account(id=1) 再更新/锁定 v2_positions，消除 PostgreSQL 15 并发 AB-BA 死锁。
        acc = db.execute(f"SELECT initial_cash, cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        _unlock_t1_shares(db, trade_date)
        available_cash = float(acc["cash"])

        pos = db.execute(
            f"SELECT quantity, locked_today_qty, locked_date FROM v2_positions WHERE code = ?{lock_clause}",
            (canon,),
        ).fetchone()
        held_qty = int(pos["quantity"]) if pos is not None else 0
        locked_qty = (int(pos["locked_today_qty"]) if str(pos["locked_date"]) == trade_date else 0) if pos is not None else 0
        frozen_sell = int(
            db.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM v2_orders WHERE code = ? AND side = 'sell' AND status = 'pending'",
                (canon,),
            ).fetchone()[0]
        )
        sellable_qty = max(0, held_qty - locked_qty - frozen_sell)
        validate_order_quantity(canon, side, quantity, sellable_qty=sellable_qty)

        ref_price = limit_price if limit_price is not None else float(live_price)
        buffer_mult = 1.02 if (order_type == "market" and not sess["is_trading_hours"]) else 1.0
        est_amount = round(ref_price * buffer_mult * quantity, 2)
        est_fee = calc_trade_fee(canon, side, est_amount)
        frozen_need = round(est_amount + est_fee, 2) if side == "buy" else 0.0

        if side == "buy" and frozen_need > available_cash + 1e-6:
            raise ValueError(f"可用资金不足：预计需冻结 {frozen_need:,.2f} 元（含预估税费），当前可用 {available_cash:,.2f} 元")

        if side == "buy" and frozen_need > 0:
            db.execute(
                "UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1",
                (max(0.0, round(available_cash - frozen_need, 2)), stamp),
            )

        immediate_fill_price = None
        queue_msg = "已受理挂单 · 待下一交易时段开盘撮合"
        if sess["is_trading_hours"] and detail["tradable"]:
            lim_up = detail["limit_up"]
            lim_dn = detail["limit_down"]
            if order_type == "market":
                if side == "buy" and (lim_up is not None and float(live_price) >= float(lim_up) - 0.001):
                    queue_msg = "当前涨停封板，挂单排队等待打开涨停"
                elif side == "sell" and (lim_dn is not None and float(live_price) <= float(lim_dn) + 0.001):
                    queue_msg = "当前跌停封板，挂单排队等待打开跌停"
                else:
                    immediate_fill_price = float(live_price)
            else:
                assert limit_price is not None
                if side == "buy":
                    if float(live_price) <= limit_price and (lim_up is None or float(live_price) < float(lim_up) - 0.001):
                        immediate_fill_price = float(live_price)
                    else:
                        queue_msg = f"盘中挂单排队中 · 现价 {live_price:.2f}，等待回落至 {limit_price:.2f} 元"
                else:
                    if float(live_price) >= limit_price and (lim_dn is None or float(live_price) > float(lim_dn) + 0.001):
                        immediate_fill_price = float(live_price)
                    else:
                        queue_msg = f"盘中挂单排队中 · 现价 {live_price:.2f}，等待上冲至 {limit_price:.2f} 元"
        elif not detail["tradable"]:
            queue_msg = "当前标的停牌或未开盘 · 已预埋挂单"

        note_text = f"{queue_msg}（{user_note}）" if user_note else queue_msg
        if db_backend.is_postgres_conn(db):
            cur = db.execute(
                """
                INSERT INTO v2_orders(
                    code, name, side, order_type, limit_price, quantity, frozen_cash,
                    status, submitted_at, submitted_trade_date, note
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                RETURNING id
                """,
                (canon, detail["name"], side, order_type, limit_price, quantity, frozen_need, stamp, trade_date, note_text),
            )
            order_id = int(cur.fetchone()[0])
        else:
            cur = db.execute(
                """
                INSERT INTO v2_orders(
                    code, name, side, order_type, limit_price, quantity, frozen_cash,
                    status, submitted_at, submitted_trade_date, note
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (canon, detail["name"], side, order_type, limit_price, quantity, frozen_need, stamp, trade_date, note_text),
            )
            order_id = int(cur.lastrowid)

        if immediate_fill_price is not None:
            inserted = db.execute("SELECT * FROM v2_orders WHERE id = ?", (order_id,)).fetchone()
            fill_note = "盘中即时撮合成交" + (f" · {user_note}" if user_note else "")
            fill_event = _execute_fill(
                db,
                order_row=inserted,
                fill_price=immediate_fill_price,
                trade_date=trade_date,
                settled_at=stamp,
                note_msg=fill_note,
            )

        if side == "buy" and (parsed_sl is not None or parsed_tp is not None):
            ord_status_row = db.execute("SELECT status FROM v2_orders WHERE id = ?", (order_id,)).fetchone()
            ord_status = str(ord_status_row["status"]) if ord_status_row is not None else "rejected"
            if ord_status in ("filled", "pending"):
                child_status = "active" if ord_status == "filled" else "waiting_parent"
                oco_gid = f"oco_ord_{order_id}_{secrets.token_hex(3)}" if (parsed_sl is not None and parsed_tp is not None) else None
                if parsed_tp is not None:
                    _insert_cond_order_locked(
                        db,
                        code=canon,
                        name=detail["name"],
                        side="sell",
                        cond_type="take_profit",
                        oco_group_id=oco_gid,
                        parent_order_id=order_id,
                        initial_status=child_status,
                        trigger_price=parsed_tp,
                        trail_pct=None,
                        extreme_price=None,
                        order_price_mode="market",
                        quantity=quantity,
                        linked_plan_id=linked_plan_id,
                        expire_date=None,
                        note=f"买单 #{order_id} 联动止盈保护",
                        stamp=stamp,
                    )
                if parsed_sl is not None:
                    _insert_cond_order_locked(
                        db,
                        code=canon,
                        name=detail["name"],
                        side="sell",
                        cond_type="stop_loss",
                        oco_group_id=oco_gid,
                        parent_order_id=order_id,
                        initial_status=child_status,
                        trigger_price=parsed_sl,
                        trail_pct=None,
                        extreme_price=None,
                        order_price_mode="market",
                        quantity=quantity,
                        linked_plan_id=linked_plan_id,
                        expire_date=None,
                        note=f"买单 #{order_id} 联动止损保护",
                        stamp=stamp,
                    )

        if linked_plan_id is not None:
            cur_lp = db.execute("UPDATE v2_trade_plans SET linked_order_id = ? WHERE id = ?", (order_id, linked_plan_id))
            if cur_lp.rowcount == 0:
                raise ValueError("关联的交易计划不存在")

        if side == "buy":
            total_pos_val = (held_qty + quantity) * float(live_price)
            initial_c = float(acc["initial_cash"])
            if initial_c > 0 and total_pos_val / initial_c > 0.30:
                pct_est = total_pos_val / initial_c * 100.0
                risk_hint = f"仓位温和提醒：本笔委托后 {detail['name']} 预计约占初始本金 {pct_est:.1f}%（超过 30%），请注意单票波动风险。"

    if fill_event is not None:
        side_lbl = "买入" if fill_event["side"] == "buy" else "卖出"
        pnl_tail = f"，实现盈亏 {fill_event['realized_pnl']:+.2f} 元" if fill_event.get("realized_pnl") is not None else ""
        dispatch_alert_if_enabled(
            db,
            category="order_fill",
            dedup_key=f"order_fill:{fill_event['order_id']}",
            title=f"模拟盘{side_lbl}成交：{fill_event['name']}({fill_event['code']})",
            body=f"{side_lbl} {fill_event['quantity']} 股 @ {fill_event['filled_price']} 元{pnl_tail}",
            feed=feed,
        )

    overview = get_account_overview(db, feed=feed)
    created_order = next((o for o in overview["orders"] if o["id"] == order_id), None)
    return {
        "ok": True,
        "order": created_order,
        "risk_hint": risk_hint,
        "account": overview,
    }


def cancel_order(db, order_id: int, *, feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    stamp = _now_iso(feed)
    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        acc = db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        row = db.execute(f"SELECT * FROM v2_orders WHERE id = ?{lock_clause}", (order_id,)).fetchone()
        if row is None:
            raise KeyError("未找到该笔委托记录")
        if str(row["status"]) != "pending":
            raise ValueError("仅待撮合状态的挂单可撤单")
        frozen = float(row["frozen_cash"])
        if frozen > 0:
            db.execute(
                "UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1",
                (round(float(acc["cash"]) + frozen, 2), stamp),
            )
        db.execute(
            "UPDATE v2_orders SET status = 'cancelled', frozen_cash = 0.0, settled_at = ?, note = '用户主动撤单' WHERE id = ? AND status = 'pending'",
            (stamp, order_id),
        )
        db.execute(
            """
            UPDATE v2_conditional_orders
            SET status = 'cancelled', trigger_note = '关联父委托已撤单，联动保护单自动撤销', updated_at = ?
            WHERE parent_order_id = ? AND status IN ('waiting_parent', 'active')
            """,
            (stamp, order_id),
        )
    return {"ok": True, "order_id": order_id, "account": get_account_overview(db, feed=feed)}


def reset_account(db, *, initial_cash: float = DEFAULT_INITIAL_CASH, feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    if isinstance(initial_cash, bool):
        raise ValueError("初始资金须为有效数字")
    try:
        cap_f = float(initial_cash)
    except (TypeError, ValueError) as exc:
        raise ValueError("初始资金须为有效数字") from exc
    if not math.isfinite(cap_f):
        raise ValueError("初始资金须为有限数字")
    cap = round(cap_f, 2)
    if not (MIN_INITIAL_CASH <= cap <= MAX_INITIAL_CASH):
        raise ValueError(f"初始资金范围须在 {MIN_INITIAL_CASH:,.0f} 元至 {MAX_INITIAL_CASH:,.0f} 元之间")
    stamp = _now_iso(feed)
    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        db.execute(f"SELECT cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        db.execute("DELETE FROM v2_positions")
        db.execute("DELETE FROM v2_orders")
        db.execute("DELETE FROM v2_conditional_orders")
        db.execute("DELETE FROM v2_corp_actions_applied WHERE scope_key IN ('manual', 'manual_cond')")
        db.execute("DELETE FROM v2_equity_curve")
        db.execute(
            "UPDATE v2_account SET initial_cash = ?, cash = ?, updated_at = ? WHERE id = 1",
            (cap, cap, stamp),
        )
    return {"ok": True, "account": get_account_overview(db, feed=feed)}


_SCORED_POOL_LOCK = threading.Lock()
_SCORED_POOL_CACHE: dict[
    tuple[int, str, str],
    tuple[object, list[dict], list[tuple[dict, str]], dict[str, int]],
] = {}
_POOL_OPTIONS: tuple[dict[str, str], ...] = tuple(
    {"id": k, "label": v["label"]} for k, v in market_feed.POOL_DEFS.items()
)


SCREENER_SORT_FIELDS = frozenset({
    "total_score",
    "price",
    "pct_change",
    "chg_5d",
    "chg_60d",
    "roe",
    "pe_dynamic",
    "turnover_rate",
    "volume_ratio",
    "total_mv_yi",
})
SCREENER_SORT_DIRS = frozenset({"desc", "asc"})


def _screener_sort_key(row: dict, sort_by: str, sort_dir: str) -> tuple:
    raw = row.get(sort_by)
    valid = raw is not None and math.isfinite(raw)
    primary = 0.0 if not valid else (-float(raw) if sort_dir == "desc" else float(raw))
    return (0 if valid else 1, primary, -float(row["total_score"]), row["code"])


def _pool_snapshot_token(feed: market_feed.MarketFeed, raw_items: list[dict]) -> object:
    """真实 MarketFeed 采用 O(1) SWR 缓存首元素对象引用判定；自定义数据源采用全评分字段元组指纹确保变更即时失效。"""
    if type(feed) is market_feed.MarketFeed:
        return raw_items[0]
    return tuple(
        (
            it.get("code"),
            it.get("name"),
            it.get("industry"),
            it.get("price"),
            it.get("pct_change"),
            it.get("chg_5d"),
            it.get("chg_60d"),
            it.get("volume_ratio"),
            it.get("turnover_rate"),
            it.get("high"),
            it.get("low"),
            it.get("pe_dynamic"),
            it.get("pb"),
            it.get("roe"),
            it.get("revenue_yoy"),
            it.get("net_profit_yoy"),
            it.get("total_mv_yi"),
            it.get("is_st"),
            it.get("tradable"),
        )
        for it in raw_items
    )


def screen_pool(
    db,
    *,
    pool: str = "hs300",
    mode: str = "swing",
    rating_filter: str = "all",
    q: str = "",
    limit: int = 120,
    offset: int = 0,
    sort_by: str = "total_score",
    sort_dir: str = "desc",
    industry: str = "",
    min_score: float | None = None,
    min_roe: float | None = None,
    max_pe: float | None = None,
    min_mv: float | None = None,
    max_mv: float | None = None,
    min_turnover: float | None = None,
    max_turnover: float | None = None,
    min_vol_ratio: float | None = None,
    above_ma20: bool = False,
    exclude_st: bool = False,
    exclude_bse: bool = False,
    exclude_event_risk: bool = False,
    enrich_bars: bool = False,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """运行 0-100 多维量化选股雷达，支持行业板块 BKxxxx 穿透、多因子组合过滤、解禁减持排雷与 160 日 K 线评分对齐。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    if mode not in quant_v2.MODES:
        raise ValueError("评分模式须为 swing 或 trend")
    if sort_by not in SCREENER_SORT_FIELDS:
        raise ValueError(f"不支持的排序字段：{sort_by}")
    if sort_dir not in SCREENER_SORT_DIRS:
        raise ValueError("排序方向须为 desc 或 asc")
    if isinstance(limit, bool) or isinstance(offset, bool):
        raise ValueError("分页参数须为整数")
    for f_name, f_val in (
        ("min_score", min_score),
        ("min_roe", min_roe),
        ("max_pe", max_pe),
        ("min_mv", min_mv),
        ("max_mv", max_mv),
        ("min_turnover", min_turnover),
        ("max_turnover", max_turnover),
        ("min_vol_ratio", min_vol_ratio),
    ):
        if f_val is not None:
            if isinstance(f_val, bool):
                raise ValueError(f"筛选参数 {f_name} 须为有限数字")
            try:
                fv_chk = float(f_val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"筛选参数 {f_name} 须为有限数字") from exc
            if not math.isfinite(fv_chk):
                raise ValueError(f"筛选参数 {f_name} 须为有限数字")
    norm_pool, bcode = market_feed.normalize_pool_key(pool)
    safe_limit = max(1, min(500, int(limit)))
    safe_offset = max(0, int(offset))
    q_norm = q.strip().lower()
    ind_norm = industry.strip().lower()
    watch_codes = [
        str(r["code"]) for r in db.execute("SELECT code FROM v2_watchlist ORDER BY sort_order ASC").fetchall()
    ]
    watch_set = set(watch_codes)
    raw_items = feed.pool_snapshot(norm_pool, watch_codes=watch_codes)
    raw_by_code = {str(it["code"]): it for it in raw_items if it.get("code")}

    can_cache = norm_pool != "watchlist" and len(raw_items) > 0
    is_real_feed = type(feed) is market_feed.MarketFeed
    cache_key = (id(feed), norm_pool, mode)
    cached_scored: list[dict] | None = None
    search_pairs: list[tuple[dict, str]] | None = None
    counts: dict[str, int] | None = None
    snap_token: object = None
    if can_cache:
        snap_token = _pool_snapshot_token(feed, raw_items)
        with _SCORED_POOL_LOCK:
            hit = _SCORED_POOL_CACHE.get(cache_key)
            if hit is not None and (hit[0] is snap_token if is_real_feed else hit[0] == snap_token):
                cached_scored = hit[1]
                search_pairs = hit[2]
                counts = dict(hit[3])

    if cached_scored is None or search_pairs is None or counts is None:
        score_fn = quant_v2.score_pool_item
        base_scored = [score_fn(item, mode=mode) for item in raw_items]
        base_scored.sort(
            key=lambda x: (-x["total_score"], -(x["pct_change"] if x["pct_change"] is not None else 0.0), x["code"])
        )
        computed_counts = {"strong_bull": 0, "pullback_watch": 0, "neutral": 0, "avoid": 0}
        built_pairs: list[tuple[dict, str]] = []
        append_pair = built_pairs.append
        for s in base_scored:
            computed_counts[s["rating"]] += 1
            append_pair((s, f"{s['code']} {s['name']} {s['industry']}".lower()))
        if can_cache:
            with _SCORED_POOL_LOCK:
                if len(_SCORED_POOL_CACHE) >= 64 and cache_key not in _SCORED_POOL_CACHE:
                    _SCORED_POOL_CACHE.clear()
                _SCORED_POOL_CACHE[cache_key] = (snap_token, base_scored, built_pairs, computed_counts)
        cached_scored = base_scored
        search_pairs = built_pairs
        counts = dict(computed_counts)

    if rating_filter == "all" and not q_norm:
        filtered = list(cached_scored)
    elif not q_norm:
        filtered = [s for s in cached_scored if s["rating"] == rating_filter]
    elif rating_filter == "all":
        filtered = [s for s, hay in search_pairs if q_norm in hay]
    else:
        filtered = [s for s, hay in search_pairs if s["rating"] == rating_filter and q_norm in hay]

    has_metric_filters = any(
        x is not None
        for x in (min_score, min_roe, max_pe, min_mv, max_mv, min_turnover, max_turnover, min_vol_ratio)
    ) or bool(ind_norm or exclude_st or exclude_bse)

    if has_metric_filters:
        step_out: list[dict] = []
        for s in filtered:
            raw_it = raw_by_code.get(s["code"], s)
            if exclude_st and (raw_it.get("is_st") or "ST" in str(s["name"]).upper() or "退" in str(s["name"])):
                continue
            if exclude_bse and str(s["code"]).startswith("bj."):
                continue
            if ind_norm and ind_norm not in str(s.get("industry", "")).lower():
                continue
            if min_score is not None and float(s["total_score"]) < float(min_score):
                continue
            if min_roe is not None:
                roe_v = s.get("roe")
                if roe_v is None or float(roe_v) < float(min_roe):
                    continue
            if max_pe is not None:
                pe_v = s.get("pe_dynamic")
                if pe_v is None or float(pe_v) <= 0.0 or float(pe_v) > float(max_pe):
                    continue
            if min_mv is not None:
                mv_v = s.get("total_mv_yi")
                if mv_v is None or float(mv_v) < float(min_mv):
                    continue
            if max_mv is not None:
                mv_v = s.get("total_mv_yi")
                if mv_v is None or float(mv_v) > float(max_mv):
                    continue
            if min_turnover is not None:
                tr_v = s.get("turnover_rate")
                if tr_v is None or float(tr_v) < float(min_turnover):
                    continue
            if max_turnover is not None:
                tr_v = s.get("turnover_rate")
                if tr_v is None or float(tr_v) > float(max_turnover):
                    continue
            if min_vol_ratio is not None:
                vr_v = s.get("volume_ratio")
                if vr_v is None or float(vr_v) < float(min_vol_ratio):
                    continue
            step_out.append(s)
        filtered = step_out

    event_risk_map: dict[str, list[str]] = {}
    if exclude_event_risk and filtered:
        event_risk_map = feed.batch_event_risks([s["code"] for s in filtered])
        if event_risk_map:
            filtered = [s for s in filtered if not event_risk_map.get(s["code"])]

    bar_scored_codes: set[str] = set()
    ma20_map: dict[str, bool] = {}

    def _upgrade_with_bars(candidates: list[dict], bars_map_in: dict[str, list[dict]]) -> tuple[list[dict], int]:
        out: list[dict] = []
        dropped = 0
        for s in candidates:
            code = s["code"]
            bars = bars_map_in.get(code)
            if bars:
                last_b = bars[-1]
                cl_v = last_b.get("close")
                ma20_v = last_b.get("ma20")
                is_above = bool(cl_v is not None and ma20_v is not None and float(cl_v) >= float(ma20_v))
                ma20_map[code] = is_above
                if above_ma20 and not is_above:
                    dropped += 1
                    continue
                raw_it = raw_by_code.get(code, s)
                rescored = quant_v2.score_stock_with_bars(raw_it, bars, mode=mode)
                hl_list = rescored.get("highlights") or []
                rk_list = rescored.get("risks") or []
                merged = {
                    **s,
                    **rescored,
                    "highlight": str(hl_list[0]) if hl_list else s["highlight"],
                    "risk": str(rk_list[0]) if rk_list else s["risk"],
                }
                if rating_filter != "all" and merged["rating"] != rating_filter:
                    dropped += 1
                    continue
                if min_score is not None and float(merged["total_score"]) < float(min_score):
                    dropped += 1
                    continue
                bar_scored_codes.add(code)
                out.append(merged)
            else:
                # 严禁用 5 日涨跌伪造站上 MA20；未拿到 K 线无法证实站上 MA20 时直接剔除。
                if above_ma20:
                    dropped += 1
                    continue
                out.append(s)
        return out, dropped

    if (above_ma20 or enrich_bars) and filtered:
        if (sort_by, sort_dir) != ("total_score", "desc"):
            filtered.sort(key=lambda row: _screener_sort_key(row, sort_by, sort_dir))
        if above_ma20:
            probe_cap = min(len(filtered), min(240, max(60, safe_offset + safe_limit)))
            probe_codes = [s["code"] for s in filtered[:probe_cap]]
            bars_map = _parallel_day_charts(
                probe_codes,
                feed=feed,
                allow_fetch=True,
                max_fetch=max(1, len(probe_codes)),
            )
            upgraded, _ = _upgrade_with_bars(filtered[:probe_cap], bars_map)
            upgraded.sort(key=lambda row: _screener_sort_key(row, sort_by, sort_dir))
            matched_count = len(upgraded)
            sliced = upgraded[safe_offset : safe_offset + safe_limit]
        elif (safe_offset + safe_limit) <= 120:
            probe_cap = min(len(filtered), min(120, max(60, safe_offset + safe_limit)))
            probe_codes = [s["code"] for s in filtered[:probe_cap]]
            bars_map = _parallel_day_charts(
                probe_codes,
                feed=feed,
                allow_fetch=True,
                max_fetch=max(1, len(probe_codes)),
            )
            upgraded_head, _ = _upgrade_with_bars(filtered[:probe_cap], bars_map)
            upgraded_head.sort(key=lambda row: _screener_sort_key(row, sort_by, sort_dir))
            combined = upgraded_head + filtered[probe_cap:]
            matched_count = len(combined)
            sliced = combined[safe_offset : safe_offset + safe_limit]
        else:
            # 深分页窗口内优先增强并仅在已探测窗口内重排，杜绝未增强粗分尾部行反向挤出当前页已增强行。
            extra_buf = 20 if (rating_filter != "all" or min_score is not None) else 0
            probe_win_len = min(120, min(safe_limit, 120) + extra_buf)
            probe_slice = filtered[safe_offset : safe_offset + probe_win_len]
            probe_codes = [s["code"] for s in probe_slice]
            bars_map = (
                _parallel_day_charts(
                    probe_codes,
                    feed=feed,
                    allow_fetch=True,
                    max_fetch=max(1, len(probe_codes)),
                )
                if probe_codes
                else {}
            )
            upgraded_win, dropped_win = _upgrade_with_bars(probe_slice, bars_map)
            upgraded_win.sort(key=lambda row: _screener_sort_key(row, sort_by, sort_dir))
            unprobed_page_tail = filtered[safe_offset + probe_win_len : safe_offset + safe_limit + dropped_win]
            sliced = (upgraded_win + unprobed_page_tail)[:safe_limit]
            matched_count = max(safe_offset + len(sliced), len(filtered) - dropped_win)
    else:
        if (sort_by, sort_dir) != ("total_score", "desc"):
            filtered.sort(key=lambda row: _screener_sort_key(row, sort_by, sort_dir))
        matched_count = len(filtered)
        sliced = filtered[safe_offset : safe_offset + safe_limit]

    if not exclude_event_risk and sliced:
        # 仅在命中本地缓存时零延迟附带已缓存在内存中的风险标签（不主动阻塞分页请求）
        funda_cache = getattr(feed, "_funda_cache", None)
        if funda_cache is not None:
            for s in sliced:
                c = s["code"]
                st_e, ev_c = funda_cache.inspect(f"events:{c}")
                if st_e in ("fresh", "stale") and isinstance(ev_c, dict) and ev_c.get("risk_flags"):
                    event_risk_map[c] = list(ev_c["risk_flags"])

    rows = [
        {
            **s,
            "dimensions": dict(s["dimensions"]),
            "levels": dict(s["levels"]),
            "in_watchlist": s["code"] in watch_set,
            "bar_scored": s["code"] in bar_scored_codes,
            "above_ma20": ma20_map.get(s["code"]),
            "event_risks": event_risk_map.get(s["code"], []),
        }
        for s in sliced
    ]

    sector_name_resolved: str | None = None
    sectors_list = feed.list_sectors()
    if bcode is not None:
        sec_hit = next((sec for sec in sectors_list if sec.get("board_code") == bcode), None)
        if sec_hit is not None:
            sector_name_resolved = str(sec_hit.get("name") or "")
        elif raw_items and raw_items[0].get("industry") not in (None, "", "—"):
            sector_name_resolved = str(raw_items[0]["industry"])

    pool_options = [dict(p) for p in _POOL_OPTIONS]
    if bcode is not None:
        lbl = market_feed.pool_display_label(norm_pool, sector_name_resolved)
        pool_options.insert(0, {"id": norm_pool, "label": lbl})
    else:
        lbl = market_feed.POOL_DEFS[norm_pool]["label"]

    industries_in_pool = sorted(
        {str(it.get("industry")) for it in raw_items if it.get("industry") not in (None, "", "—")}
    )

    return {
        "pool": norm_pool,
        "board_code": bcode,
        "pool_label": lbl,
        "pools": pool_options,
        "sectors": sectors_list[:24],
        "industries": industries_in_pool[:48],
        "mode": mode,
        "mode_label": "短线波段(5-10日)" if mode == "swing" else "中线趋势(20-60日)",
        "sort_by": sort_by,
        "sort_dir": sort_dir,
        "total_count": len(cached_scored),
        "matched_count": matched_count,
        "limit": safe_limit,
        "offset": safe_offset,
        "has_more": (safe_offset + len(rows)) < matched_count,
        "counts": counts,
        "rows": rows,
    }


def inspect_stock_workspace(
    db,
    code: str,
    *,
    period: str = "day",
    mode: str = "swing",
    include_backtest: bool = False,
    include_events: bool = True,
    feed: market_feed.MarketFeed | None = None,
    prefetched: tuple[dict, dict, dict] | None = None,
    prefetched_bench: list[dict] | None = None,
    prefetched_events: dict | None = None,
) -> dict:
    """聚合看盘中心单股全部上下文：盘口财报 + 分时/K线 + 0-100四维评分点位 + 公告解禁除权事件雷达 + 自选与持仓状态。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(code)

    f_bench = None
    f_events = _EXEC.submit(feed.stock_events, canon) if (include_events and prefetched_events is None) else None

    if prefetched is not None:
        detail, day_chart, chart = prefetched
        if include_backtest and prefetched_bench is None:
            f_bench = _EXEC.submit(feed.benchmark_bars, 160)
    else:
        f_detail = _EXEC.submit(feed.stock_detail, canon)
        f_day = _EXEC.submit(feed.stock_chart, canon, "day", 160)
        f_chart = _EXEC.submit(feed.stock_chart, canon, period, 160) if period != "day" else None
        if include_backtest and prefetched_bench is None:
            f_bench = _EXEC.submit(feed.benchmark_bars, 160)

    in_watch = db.execute("SELECT 1 FROM v2_watchlist WHERE code = ?", (canon,)).fetchone() is not None
    pos = db.execute("SELECT quantity, locked_today_qty, locked_date, avg_cost FROM v2_positions WHERE code = ?", (canon,)).fetchone()
    active_conds = db.execute(
        "SELECT * FROM v2_conditional_orders WHERE code = ? AND status IN ('active', 'waiting_parent') ORDER BY id DESC",
        (canon,),
    ).fetchall()

    if prefetched is None:
        detail = f_detail.result()
        day_chart = f_day.result()
        chart = day_chart if f_chart is None else f_chart.result()

    if prefetched_events is not None:
        events_data = prefetched_events
    elif f_events is not None:
        try:
            events_data = f_events.result()
        except (market_feed.MarketDataError, ValueError):
            events_data = market_feed.empty_stock_events(canon, detail["trade_date"])
    else:
        events_data = market_feed.empty_stock_events(canon, detail["trade_date"])

    score = quant_v2.score_stock_with_bars(detail, day_chart["bars"], mode=mode)
    if events_data.get("risk_flags"):
        score = dict(score, risks=[*(f"事件排雷提醒：{fl}" for fl in events_data["risk_flags"]), *score["risks"]])

    pos_info = None
    if pos is not None:
        qty = int(pos["quantity"])
        locked = int(pos["locked_today_qty"]) if str(pos["locked_date"]) == detail["trade_date"] else 0
        frozen_sell = int(
            db.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM v2_orders WHERE code = ? AND side = 'sell' AND status = 'pending'",
                (canon,),
            ).fetchone()[0]
        )
        avg_c = float(pos["avg_cost"])
        price = float(detail["price"]) if detail["price"] is not None else avg_c
        pos_info = {
            "quantity": qty,
            "sellable_qty": max(0, qty - locked - frozen_sell),
            "frozen_sell_qty": frozen_sell,
            "avg_cost": round(avg_c, 3),
            "pnl": round((price - avg_c) * qty, 2),
            "pnl_pct": round((price / avg_c - 1.0) * 100.0, 2) if avg_c > 0 else 0.0,
        }

    pos_sig = f"pos{pos_info['quantity']}" if pos_info is not None else "flat"
    cached_ai = _read_ai_cache(db, f"stock:{canon}:{mode}:{pos_sig}", detail["trade_date"])
    bt = None
    if include_backtest:
        if prefetched_bench is not None:
            bench = prefetched_bench if prefetched_bench else None
        else:
            try:
                bench = f_bench.result() if f_bench is not None else feed.benchmark_bars(limit=160)
            except market_feed.MarketDataError:
                bench = None
        bt = quant_v2.backtest_stock_signal(day_chart["bars"], bench, mode=mode)

    return {
        "detail": detail,
        "chart": chart,
        "score": score,
        "events": events_data,
        "conditional_orders": [_fmt_conditional_order(r) for r in active_conds],
        "in_watchlist": in_watch,
        "position": pos_info,
        "cached_ai": cached_ai,
        "backtest": bt,
    }


def bootstrap_workspace(
    db,
    *,
    mode: str = "swing",
    include_stock: bool = False,
    code: str | None = None,
    period: str = "day",
    include_backtest: bool = False,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """单轮并发聚合工作台首屏数据：大盘概览 + 自选报价 + 模拟账户 + 可选当前个股完整工作区。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)

    watch_rows = db.execute(
        "SELECT code, name, note, added_price, added_at, sort_order FROM v2_watchlist ORDER BY sort_order ASC, added_at DESC"
    ).fetchall()
    pending_code_rows = db.execute("SELECT code FROM v2_orders WHERE status = 'pending'").fetchall()
    cond_code_rows = db.execute(
        "SELECT code FROM v2_conditional_orders WHERE status IN ('active', 'waiting_parent')"
    ).fetchall()
    pos_code_rows = db.execute("SELECT code FROM v2_positions").fetchall()
    has_any_bench = (
        db.execute("SELECT 1 FROM v2_equity_curve WHERE benchmark_close IS NOT NULL LIMIT 1").fetchone() is not None
    )

    all_quote_codes = sorted(
        {
            *(str(r["code"]) for r in watch_rows),
            *(str(r["code"]) for r in pending_code_rows),
            *(str(r["code"]) for r in cond_code_rows),
            *(str(r["code"]) for r in pos_code_rows),
        }
    )

    canon_stock: str | None = None
    if include_stock:
        raw_code = code.strip() if (isinstance(code, str) and code.strip()) else (
            str(watch_rows[0]["code"]) if watch_rows else "sh.688256"
        )
        canon_stock = market_feed.normalize_symbol(raw_code)

    need_bench_wave = (not has_any_bench) or (include_stock and include_backtest)
    bench_limit = 160 if (include_stock and include_backtest) else 60

    f_overview = _EXEC.submit(feed.market_overview)
    f_quotes = _EXEC.submit(feed.batch_quotes, all_quote_codes) if all_quote_codes else None
    f_bench = _EXEC.submit(feed.benchmark_bars, bench_limit) if need_bench_wave else None

    f_detail = None
    f_day_chart = None
    f_target_chart = None
    f_events = None
    if canon_stock is not None:
        f_detail = _EXEC.submit(feed.stock_detail, canon_stock)
        f_day_chart = _EXEC.submit(feed.stock_chart, canon_stock, "day", 160)
        if period != "day":
            f_target_chart = _EXEC.submit(feed.stock_chart, canon_stock, period, 160)
        f_events = _EXEC.submit(feed.stock_events, canon_stock)

    overview = f_overview.result()
    prefetched_quotes: dict[str, dict] = {}
    if f_quotes is not None:
        try:
            prefetched_quotes = f_quotes.result()
        except market_feed.MarketDataError:
            prefetched_quotes = {}

    bench_bars: list[dict] | None = None
    if f_bench is not None:
        try:
            bench_bars = f_bench.result()
        except market_feed.MarketDataError:
            bench_bars = []

    stock_ws = None
    prefetched_charts: dict[str, dict] | None = None
    prefetched_scores: dict[str, dict] | None = None
    if canon_stock is not None and f_detail is not None and f_day_chart is not None:
        detail = f_detail.result()
        day_chart = f_day_chart.result()
        target_chart = day_chart if f_target_chart is None else f_target_chart.result()
        ev_data = None
        if f_events is not None:
            try:
                ev_data = f_events.result()
            except (market_feed.MarketDataError, ValueError):
                ev_data = market_feed.empty_stock_events(canon_stock, detail["trade_date"])
        stock_ws = inspect_stock_workspace(
            db,
            canon_stock,
            period=period,
            mode=mode,
            include_backtest=include_backtest,
            feed=feed,
            prefetched=(detail, day_chart, target_chart),
            prefetched_bench=bench_bars,
            prefetched_events=ev_data,
        )
        prefetched_charts = {canon_stock: day_chart}
        prefetched_scores = {canon_stock: stock_ws["score"]}

    watch = get_watchlist(
        db,
        mode=mode,
        feed=feed,
        prefetched_quotes=prefetched_quotes,
        _watch_rows=watch_rows,
        prefetched_charts=prefetched_charts,
        prefetched_scores=prefetched_scores,
        allow_chart_fetch=False,
    )
    acc = get_account_overview(
        db,
        feed=feed,
        overview_meta=overview,
        prefetched_quotes=prefetched_quotes,
        prefetched_bench_bars=bench_bars[-60:] if (bench_bars is not None and len(bench_bars) > 60) else bench_bars,
    )
    result = {
        "overview": overview,
        "watchlist": watch,
        "account": acc,
    }
    if stock_ws is not None:
        result["stock"] = stock_ws
    return result


def _evaluate_pending_plans(
    db,
    quotes: dict[str, dict],
    current_trade_date: str,
    *,
    is_trading_hours: bool = False,
) -> None:
    pending_plans = db.execute(
        "SELECT * FROM v2_trade_plans WHERE outcome_status = 'pending' AND target_date <= ?",
        (current_trade_date,),
    ).fetchall()
    if not pending_plans:
        return
    with db_backend.transaction(db):
        for p in pending_plans:
            code = str(p["code"])
            q = quotes.get(code)
            if q is None or q["price"] is None or str(q["trade_date"]) < str(p["target_date"]):
                continue
            high_p = float(q["high"]) if q["high"] is not None else float(q["price"])
            low_p = float(q["low"]) if q["low"] is not None else float(q["price"])
            close_p = float(q["price"])
            trig = float(p["trigger_price"]) if p["trigger_price"] is not None else None
            stop = float(p["stop_price"]) if p["stop_price"] is not None else None
            direction = str(p["direction"])

            status = "untriggered"
            note = f"{q['trade_date']} 盘中区间 {low_p:.2f}–{high_p:.2f} 元，现/收 {close_p:.2f} 元"
            if stop is not None and low_p <= stop and direction in ("buy_dip", "buy_breakout", "stop_loss", "watch"):
                status = "stopped"
                note = f"触及止损参考价 {stop:.2f} 元（当日最低 {low_p:.2f}，收 {close_p:.2f}）"
            elif trig is not None:
                if direction in ("buy_dip",) and low_p <= trig:
                    status = "triggered"
                    note = f"回踩触及低吸计划价 {trig:.2f} 元（最低 {low_p:.2f}，现/收 {close_p:.2f}）"
                elif direction in ("buy_breakout", "take_profit") and high_p >= trig:
                    status = "triggered"
                    note = f"上冲触及目标触发价 {trig:.2f} 元（最高 {high_p:.2f}，现/收 {close_p:.2f}）"
                elif direction == "stop_loss" and low_p <= trig:
                    status = "triggered"
                    note = f"跌破止损触发价 {trig:.2f} 元（最低 {low_p:.2f}）"
            else:
                status = "reviewed"

            if str(q["trade_date"]) == str(p["target_date"]) and is_trading_hours and status in ("untriggered", "reviewed"):
                continue

            db.execute(
                "UPDATE v2_trade_plans SET outcome_status = ?, outcome_note = ? WHERE id = ?",
                (status, note, int(p["id"])),
            )


def _rule_market_wrap(overview: dict) -> str:
    b = overview["breadth"]
    idx_parts = [
        f"{i['name']} {i['price']:.2f}（{i['pct_change']:+.2f}%）"
        for i in overview["indices"]
        if i.get("price") is not None and i.get("pct_change") is not None
    ]
    leaders = "、".join(
        f"{s['name']}({s['pct_change']:+.2f}%)"
        for s in overview["leading_sectors"][:4]
        if s.get("pct_change") is not None
    )
    laggards = "、".join(
        f"{s['name']}({s['pct_change']:+.2f}%)"
        for s in overview["lagging_sectors"][:3]
        if s.get("pct_change") is not None
    )
    tone_advice = (
        "市场赚钱效应较强，可围绕主线前排顺势做多，忌盲目追高末端跟风。"
        if b["temperature"] >= 60
        else (
            "盘面结构性分化明显，宜轻指数重个股，优先在业绩扎实标的回踩支撑位时低吸。"
            if b["temperature"] >= 38
            else "市场处于普跌降温防御阶段，严格控制总仓位并执行破位止损纪律，耐心等待情绪冰点后的企稳信号。"
        )
    )
    lines = [
        f"**指数与量能**：{'，'.join(idx_parts)}；沪深两市成交额约 **{b['total_turnover_yi']:,.0f} 亿元**，上涨 {b['up_count']} 家 / 下跌 {b['down_count']} 家，市场情绪温度 **{b['temperature']}°（{b['temperature_label']}）**。",
    ]
    if leaders:
        lines.append(f"**领涨主线**：{leaders} 表现居前" + (f"；相对承压方向为 {laggards}。" if laggards else "。"))
    lines.append(f"**应对策略**：{tone_advice}")
    return "\n\n".join(lines)


def get_daily_review(db, *, mode: str = "swing", feed: market_feed.MarketFeed | None = None) -> dict:
    """生成每日复盘三步流：① 市场主线总结 → ② 持仓与自选异动体检 → ③ 结构化明日计划与结果核验。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)

    pos_rows = db.execute("SELECT code, name, quantity, avg_cost FROM v2_positions").fetchall()
    watch_rows = db.execute("SELECT code, name, note FROM v2_watchlist ORDER BY sort_order ASC").fetchall()
    plan_rows = db.execute("SELECT code FROM v2_trade_plans WHERE outcome_status = 'pending'").fetchall()

    held_map = {str(r["code"]): r for r in pos_rows}
    watch_map = {str(r["code"]): r for r in watch_rows}
    checkup_codes = list(dict.fromkeys([*held_map.keys(), *watch_map.keys()]))
    all_codes = list(dict.fromkeys([*checkup_codes, *(str(r["code"]) for r in plan_rows)]))
    if all_codes:
        f_ov = _EXEC.submit(feed.market_overview)
        f_q = _EXEC.submit(feed.batch_quotes, all_codes)
        f_charts = _EXEC.submit(_parallel_day_charts, checkup_codes[:25], feed=feed, allow_fetch=True)
        overview = f_ov.result()
        quotes = f_q.result()
        bars_by_code = f_charts.result()
    else:
        overview = feed.market_overview()
        quotes = {}
        bars_by_code = {}
    trade_date = overview["trade_date"]

    _evaluate_pending_plans(
        db,
        quotes,
        trade_date,
        is_trading_hours=bool(overview["session"]["is_trading_hours"]),
    )

    checkup_items: list[dict] = []
    for code in checkup_codes:
        q = quotes.get(code)
        if q is None or q["price"] is None:
            continue
        bars = bars_by_code.get(code)
        scored = quant_v2.score_stock_with_bars(q, bars, mode=mode) if bars else quant_v2.score_pool_item(q, mode=mode)
        price = float(q["price"])
        pct = float(q["pct_change"]) if q["pct_change"] is not None else 0.0
        vr = float(q["volume_ratio"]) if q["volume_ratio"] is not None else 1.0
        lv = scored["levels"]

        tags: list[dict] = []
        if code in held_map:
            avg_c = float(held_map[code]["avg_cost"])
            pnl_pct = round((price / avg_c - 1.0) * 100.0, 2) if avg_c > 0 else 0.0
            tags.append({"label": f"持仓 {pnl_pct:+.1f}%", "tone": "bull" if pnl_pct >= 0 else "bear"})
        else:
            tags.append({"label": "自选跟踪", "tone": "neutral"})

        hl_list = scored.get("highlights")
        action_note = str(hl_list[0]) if isinstance(hl_list, list) and hl_list else str(scored["highlight"])
        alert_level = 0
        if lv["stop_loss_price"] is not None and price <= float(lv["stop_loss_price"]) * 1.005:
            tags.append({"label": "触及止损警戒", "tone": "bear"})
            action_note = f"现价 {price:.2f} 已逼近/跌破止损参考位 {lv['stop_loss_price']:.2f} 元，优先控制回撤"
            alert_level = 3
        elif pct >= 2.5 and vr >= 1.25:
            tags.append({"label": "放量走强", "tone": "bull"})
            action_note = f"当日放量上涨 {pct:+.2f}%（量比 {vr:.2f}），上方压力参考 {lv['resistance_price']:.2f} 元"
            alert_level = 2
        elif pct <= -2.8 and vr >= 1.25:
            tags.append({"label": "放量调整", "tone": "bear"})
            action_note = f"当日放量回落 {pct:.2f}%，留意下方支撑位 {lv['support_price']:.2f} 元能否企稳"
            alert_level = 2
        elif lv["support_price"] is not None and price <= float(lv["support_price"]) * 1.018 and scored["total_score"] >= 58:
            tags.append({"label": "回踩支撑带", "tone": "watch"})
            action_note = f"股价贴近支撑位 {lv['support_price']:.2f} 元，缩量企稳可纳入低吸观察"
            alert_level = 1
        elif lv["resistance_price"] is not None and price >= float(lv["resistance_price"]) * 0.985:
            tags.append({"label": "临近压力位", "tone": "watch"})
            action_note = f"接近波段压力位 {lv['resistance_price']:.2f} 元，关注能否放量有效突破"
            alert_level = 1

        checkup_items.append(
            {
                "code": code,
                "name": q["name"],
                "is_holding": code in held_map,
                "holding_qty": int(held_map[code]["quantity"]) if code in held_map else 0,
                "price": round(price, 2),
                "pct_change": round(pct, 2),
                "volume_ratio": round(vr, 2),
                "total_score": scored["total_score"],
                "rating": scored["rating"],
                "rating_label": scored["rating_label"],
                "rating_tone": scored["rating_tone"],
                "levels": lv,
                "tags": tags,
                "action_note": action_note,
                "alert_level": alert_level,
            }
        )

    checkup_items.sort(key=lambda x: (-int(x["is_holding"]), -x["alert_level"], -x["total_score"]))

    active_plan_conds = {
        int(r["linked_plan_id"])
        for r in db.execute(
            "SELECT linked_plan_id FROM v2_conditional_orders WHERE linked_plan_id IS NOT NULL AND status IN ('active', 'waiting_parent')"
        ).fetchall()
    }
    plans_raw = db.execute("SELECT * FROM v2_trade_plans ORDER BY id DESC LIMIT 40").fetchall()
    plans = [
        {
            "id": int(r["id"]),
            "plan_date": str(r["plan_date"]),
            "target_date": str(r["target_date"]),
            "code": str(r["code"]),
            "name": str(r["name"]),
            "direction": str(r["direction"]),
            "direction_label": PLAN_DIRECTIONS[str(r["direction"])]["label"],
            "order_side": PLAN_DIRECTIONS[str(r["direction"])]["side"],
            "trigger_price": round(float(r["trigger_price"]), 2) if r["trigger_price"] is not None else None,
            "stop_price": round(float(r["stop_price"]), 2) if r["stop_price"] is not None else None,
            "quantity": int(r["quantity"]) if r["quantity"] is not None else None,
            "rationale": str(r["rationale"]),
            "linked_order_id": int(r["linked_order_id"]) if (r["linked_order_id"] is not None and int(r["linked_order_id"]) > 0) else None,
            "has_active_conditional": int(r["id"]) in active_plan_conds,
            "outcome_status": str(r["outcome_status"]),
            "outcome_label": {
                "pending": "待验证",
                "triggered": "已触及目标价",
                "stopped": "触及止损线",
                "untriggered": "未触及条件",
                "reviewed": "已复核",
            }.get(str(r["outcome_status"]), "待验证"),
            "outcome_note": str(r["outcome_note"]),
            "current_price": quotes[str(r["code"])]["price"] if str(r["code"]) in quotes else None,
        }
        for r in plans_raw
    ]

    cached_review_ai = _read_ai_cache(db, f"review:{trade_date}", trade_date)
    return {
        "trade_date": trade_date,
        "next_target_date": _next_weekday_str(trade_date),
        "overview": overview,
        "market_wrap": cached_review_ai["content"] if cached_review_ai is not None else _rule_market_wrap(overview),
        "market_wrap_source": cached_review_ai["source"] if cached_review_ai is not None else "quant_rule",
        "market_wrap_model": cached_review_ai["model"] if cached_review_ai is not None else None,
        "checkup": checkup_items,
        "plans": plans,
        "directions": [{"id": k, "label": v["label"], "side": v["side"]} for k, v in PLAN_DIRECTIONS.items()],
    }


def save_trade_plan(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(str(payload.get("code", "")))
    direction = str(payload.get("direction", "buy_dip")).strip()
    if direction not in PLAN_DIRECTIONS:
        raise ValueError("无效的计划方向")
    detail = feed.stock_detail(canon)
    px_dec = _price_decimals(canon)

    def _opt_price(key: str) -> float | None:
        raw = payload.get(key)
        if raw is None or raw == "":
            return None
        if isinstance(raw, bool):
            raise ValueError(f"{key} 价格格式无效")
        try:
            v_f = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 价格格式无效") from exc
        if not math.isfinite(v_f) or v_f <= 0.0 or v_f > 1_000_000.0:
            raise ValueError(f"{key} 须在 0 至 1,000,000 元之间")
        return round(v_f, px_dec)

    trigger_price = _opt_price("trigger_price")
    stop_price = _opt_price("stop_price")
    if (
        trigger_price is not None
        and stop_price is not None
        and direction in ("buy_dip", "buy_breakout", "take_profit")
        and stop_price >= trigger_price
    ):
        raise ValueError("风控止损价须低于计划触发价")

    raw_qty = payload.get("quantity")
    qty = None
    if raw_qty is not None and raw_qty != "":
        if isinstance(raw_qty, bool):
            raise ValueError("计划股数须为正整数")
        if isinstance(raw_qty, float) and math.isfinite(raw_qty) and raw_qty.is_integer():
            raw_qty = int(raw_qty)
        elif isinstance(raw_qty, str) and raw_qty.strip().isdigit():
            raw_qty = int(raw_qty.strip())
        if type(raw_qty) is not int or raw_qty <= 0 or raw_qty > 100_000_000:
            raise ValueError("计划股数须为 1 至 1 亿之间的正整数")
        if PLAN_DIRECTIONS[direction]["side"] == "buy":
            validate_order_quantity(canon, "buy", raw_qty)
        qty = raw_qty

    rationale = str(payload.get("rationale") or "").strip()[:240]
    if not rationale:
        rationale = f"按 {PLAN_DIRECTIONS[direction]['label']} 策略盯盘应对"
    plan_date = detail["trade_date"]
    target_date = str(payload.get("target_date") or "").strip() or _next_weekday_str(plan_date)
    date.fromisoformat(target_date)
    stamp = _now_iso(feed)

    with db_backend.transaction(db):
        if db_backend.is_postgres_conn(db):
            cur = db.execute(
                """
                INSERT INTO v2_trade_plans(
                    plan_date, target_date, code, name, direction,
                    trigger_price, stop_price, quantity, rationale, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (plan_date, target_date, canon, detail["name"], direction, trigger_price, stop_price, qty, rationale, stamp),
            )
            plan_id = int(cur.fetchone()[0])
        else:
            cur = db.execute(
                """
                INSERT INTO v2_trade_plans(
                    plan_date, target_date, code, name, direction,
                    trigger_price, stop_price, quantity, rationale, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (plan_date, target_date, canon, detail["name"], direction, trigger_price, stop_price, qty, rationale, stamp),
            )
            plan_id = int(cur.lastrowid)

    return {"ok": True, "plan_id": plan_id, "review": get_daily_review(db, feed=feed)}


def delete_trade_plan(db, plan_id: int, *, feed: market_feed.MarketFeed | None = None) -> dict:
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    with db_backend.transaction(db):
        db.execute("DELETE FROM v2_trade_plans WHERE id = ?", (plan_id,))
    return {"ok": True, "plan_id": plan_id}


def convert_plan_to_order(db, plan_id: int, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """将复盘页的结构化明日计划一键转为模拟账户委托挂单，或一键挂为智能条件单/OCO 双边保护单（原子防重）。"""
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""

    with _PLAN_CONVERT_LOCK:
        with db_backend.transaction(db):
            plan = db.execute(f"SELECT * FROM v2_trade_plans WHERE id = ?{lock_clause}", (plan_id,)).fetchone()
            if plan is None:
                raise KeyError("未找到对应的交易计划")
            existing_loid = int(plan["linked_order_id"]) if plan["linked_order_id"] is not None else None
            if existing_loid == -1:
                raise ValueError("该交易计划正在转单处理中，请勿重复提交")
            if existing_loid is not None and existing_loid > 0:
                ord_chk = db.execute("SELECT status FROM v2_orders WHERE id = ?", (existing_loid,)).fetchone()
                if ord_chk is not None and str(ord_chk["status"]) in ("pending", "filled"):
                    raise ValueError("该交易计划已转为委托挂单，请勿重复提交")
            cond_chk = db.execute(
                "SELECT id FROM v2_conditional_orders WHERE linked_plan_id = ? AND status IN ('active', 'waiting_parent', 'triggered') LIMIT 1",
                (plan_id,),
            ).fetchone()
            if cond_chk is not None:
                raise ValueError("该交易计划已挂出条件监控单，请勿重复提交")

            direction = str(plan["direction"])
            side = PLAN_DIRECTIONS[direction]["side"]
            if side is None:
                raise ValueError("「观察等待」类型的计划不含买卖方向，请先指定买入或卖出计划")

            code = str(plan["code"])
            default_qty = 200 if code.startswith(("sh.688", "sh.689")) else 100
            raw_qty = payload.get("quantity") if isinstance(payload, dict) else None
            if raw_qty is None:
                raw_qty = plan["quantity"] if plan["quantity"] is not None else default_qty
            if isinstance(raw_qty, bool):
                raise ValueError("委托股数须为正整数")
            if isinstance(raw_qty, str) and raw_qty.strip().isdigit():
                qty = int(raw_qty.strip())
            elif type(raw_qty) is int:
                qty = raw_qty
            else:
                raise ValueError("委托股数须为正整数")
            trig = float(plan["trigger_price"]) if plan["trigger_price"] is not None else None
            stop = float(plan["stop_price"]) if plan["stop_price"] is not None else None
            exec_mode = str((payload or {}).get("mode") or "order").strip().lower()
            if exec_mode not in ("order", "oco", "conditional"):
                raise ValueError("转单执行模式仅支持 order / oco / conditional")
            if exec_mode in ("oco", "conditional"):
                if side == "sell" and trig is None and stop is None:
                    raise ValueError("转为条件单需在计划中填写目标触发价或止损价")
                if direction == "buy_breakout" and trig is None:
                    raise ValueError("突破追入计划转为条件监控单需先填写突破触发价")
                if direction == "buy_dip" and stop is None:
                    raise ValueError("回踩低吸计划转为联动保护单需先填写风控止损价")
            db.execute("UPDATE v2_trade_plans SET linked_order_id = -1 WHERE id = ?", (plan_id,))

        try:
            if exec_mode in ("oco", "conditional"):
                plan_note = f"来自复盘计划 #{plan_id}（{PLAN_DIRECTIONS[direction]['label']}）"
                if side == "sell":
                    if trig is not None and stop is not None and abs(trig - stop) > 1e-4:
                        hi_p, lo_p = (trig, stop) if trig > stop else (stop, trig)
                        return create_conditional_order(
                            db,
                            {
                                "code": code,
                                "oco_pair": True,
                                "take_profit_price": hi_p,
                                "stop_loss_price": lo_p,
                                "quantity": qty,
                                "linked_plan_id": plan_id,
                                "note": plan_note,
                            },
                            feed=feed,
                        )
                    eff_trig = trig if trig is not None else stop
                    assert eff_trig is not None
                    ctype = "take_profit" if direction == "take_profit" else "stop_loss"
                    return create_conditional_order(
                        db,
                        {
                            "code": code,
                            "cond_type": ctype,
                            "trigger_price": eff_trig,
                            "quantity": qty,
                            "linked_plan_id": plan_id,
                            "note": plan_note,
                        },
                        feed=feed,
                    )

                # side == "buy": 突破追入严格挂为不预冻资金的 breakout_buy 条件单；回踩低吸挂限价买单并强制附加止损保护单
                if direction == "buy_breakout":
                    assert trig is not None
                    bo_note = f"{plan_note}（成交后联动止损 {stop} 元）" if stop is not None else plan_note
                    return create_conditional_order(
                        db,
                        {
                            "code": code,
                            "cond_type": "breakout_buy",
                            "trigger_price": trig,
                            "attached_stop_price": stop,
                            "quantity": qty,
                            "linked_plan_id": plan_id,
                            "note": bo_note,
                        },
                        feed=feed,
                    )

                order_body_oco = {
                    "code": code,
                    "side": "buy",
                    "order_type": "limit" if trig is not None else "market",
                    "limit_price": trig,
                    "quantity": qty,
                    "stop_loss_price": stop,
                    "linked_plan_id": plan_id,
                    "note": plan_note,
                }
                res_oco = submit_order(db, order_body_oco, feed=feed)
                return dict(res_oco, attached_protection=True)

            order_body = {
                "code": code,
                "side": side,
                "order_type": "limit" if trig is not None else "market",
                "limit_price": trig,
                "quantity": qty,
                "linked_plan_id": plan_id,
                "note": f"来自复盘计划 #{plan_id}（{PLAN_DIRECTIONS[direction]['label']}）",
            }
            return submit_order(db, order_body, feed=feed)
        except BaseException:
            with db_backend.transaction(db):
                db.execute(
                    "UPDATE v2_trade_plans SET linked_order_id = ? WHERE id = ? AND linked_order_id = -1",
                    (existing_loid, plan_id),
                )
            raise


def _classify_order_style(note: str, plan_dir: str | None) -> str:
    if plan_dir == "buy_dip" or "回踩低吸" in note:
        return "回踩低吸"
    if plan_dir == "buy_breakout" or "突破追" in note:
        return "突破追入"
    if "一键跟单" in note or "量化" in note or "策略" in note:
        return "量化跟单"
    if "条件单" in note or plan_dir in ("take_profit", "stop_loss"):
        return "纪律止盈止损"
    return "盘中自主"


def _pearson_corr(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 10 or n != len(ys):
        return None
    if not (all(math.isfinite(x) for x in xs) and all(math.isfinite(y) for y in ys)):
        return None
    mx = math.fsum(xs) / n
    my = math.fsum(ys) / n
    sxx = math.fsum((x - mx) * (x - mx) for x in xs)
    syy = math.fsum((y - my) * (y - my) for y in ys)
    if not (math.isfinite(sxx) and math.isfinite(syy)) or sxx <= 1e-12 or syy <= 1e-12:
        return None
    sxy = math.fsum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    c = sxy / math.sqrt(sxx * syy)
    if not math.isfinite(c):
        return None
    return round(max(-1.0, min(1.0, c)), 2)


def get_trading_analytics(db, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """计算个人交易行为归因（FIFO 批次持仓周期与模式胜率/盈亏比/纪律执行率）与当前持仓行业暴露及 60 日收益相关性矩阵。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)

    filled_orders = db.execute(
        "SELECT * FROM v2_orders WHERE status = 'filled' ORDER BY COALESCE(NULLIF(settled_at, ''), submitted_at) ASC, id ASC"
    ).fetchall()
    plans = db.execute("SELECT * FROM v2_trade_plans ORDER BY id DESC").fetchall()
    plan_by_order = {
        int(p["linked_order_id"]): str(p["direction"])
        for p in plans
        if p["linked_order_id"] is not None and int(p["linked_order_id"]) > 0
    }
    corp_splits = db.execute(
        "SELECT code, ex_date, bonus_per_10, pre_qty, post_qty FROM v2_corp_actions_applied WHERE scope_key = 'manual' ORDER BY ex_date ASC"
    ).fetchall()
    splits_by_code: dict[str, list[tuple[str, float, list[bool]]]] = {}
    for sr in corp_splits:
        bonus_10 = float(sr["bonus_per_10"] or 0.0)
        pre_q = int(sr["pre_qty"])
        post_q = int(sr["post_qty"])
        if bonus_10 > 0.0:
            mult = 1.0 + bonus_10 / 10.0
        elif pre_q > 0 and post_q > pre_q:
            mult = post_q / pre_q
        else:
            continue
        splits_by_code.setdefault(str(sr["code"]), []).append((str(sr["ex_date"]), mult, [False]))

    buy_lots: dict[str, deque[list]] = {}
    closed_trades: list[dict] = []
    total_fees = 0.0
    for r in filled_orders:
        oid = int(r["id"])
        code = str(r["code"])
        side = str(r["side"])
        qty_ord = int(r["quantity"])
        note = str(r["note"] or "")
        fee = float(r["fee"] or 0.0)
        total_fees += fee
        r_keys = r.keys()
        filled_td = r["filled_trade_date"] if "filled_trade_date" in r_keys else None
        day_s = str(filled_td or r["settled_at"] or r["submitted_at"])[:10]
        for ex_d, mult, done_flag in splits_by_code.get(code, ()):
            if not done_flag[0] and day_s >= ex_d:
                for lot in buy_lots.get(code, ()):
                    if str(lot[1]) < ex_d:
                        lot[0] = max(1, int(round(lot[0] * mult)))
                done_flag[0] = True
        style = _classify_order_style(note, plan_by_order.get(oid))
        if side == "buy":
            buy_lots.setdefault(code, deque()).append([qty_ord, day_s, style])
        elif r["realized_pnl"] is not None:
            pnl = float(r["realized_pnl"])
            q_lots = buy_lots.get(code)
            if q_lots:
                entry_day = str(q_lots[0][1])
                entry_style = str(q_lots[0][2])
                rem_consume = qty_ord
                while q_lots and rem_consume > 0:
                    take = min(int(q_lots[0][0]), rem_consume)
                    q_lots[0][0] -= take
                    rem_consume -= take
                    if q_lots[0][0] <= 0:
                        q_lots.popleft()
            else:
                entry_day = day_s
                entry_style = style
            eff_style = entry_style if entry_style != "盘中自主" else style
            try:
                hold_days = max(1, (date.fromisoformat(day_s) - date.fromisoformat(entry_day)).days)
            except ValueError:
                hold_days = 1
            closed_trades.append(
                {
                    "order_id": oid,
                    "code": code,
                    "name": str(r["name"]),
                    "date": day_s,
                    "pnl": round(pnl, 2),
                    "style": eff_style,
                    "hold_days": hold_days,
                }
            )

    n_closed = len(closed_trades)
    wins = [t for t in closed_trades if t["pnl"] > 0]
    losses = [t for t in closed_trades if t["pnl"] < 0]
    win_rate = round(len(wins) / n_closed * 100.0, 1) if n_closed > 0 else None
    avg_win = round(sum(t["pnl"] for t in wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(abs(sum(t["pnl"] for t in losses) / len(losses)), 2) if losses else 0.0
    payoff_ratio = round(avg_win / avg_loss, 2) if (avg_win > 0 and avg_loss > 0) else None
    avg_hold = round(sum(t["hold_days"] for t in closed_trades) / n_closed, 1) if n_closed > 0 else None
    realized_sum = round(sum(t["pnl"] for t in closed_trades), 2)

    buckets: dict[str, list[dict]] = {}
    for t in closed_trades:
        buckets.setdefault(t["style"], []).append(t)
    by_style = []
    for st_name, items in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        w_cnt = sum(1 for x in items if x["pnl"] > 0)
        w_sum = sum(x["pnl"] for x in items if x["pnl"] > 0)
        l_cnt = sum(1 for x in items if x["pnl"] < 0)
        l_sum = abs(sum(x["pnl"] for x in items if x["pnl"] < 0))
        st_pr = round((w_sum / w_cnt) / (l_sum / l_cnt), 2) if (w_cnt > 0 and l_cnt > 0 and l_sum > 0) else None
        by_style.append(
            {
                "style": st_name,
                "trades": len(items),
                "win_rate_pct": round(w_cnt / len(items) * 100.0, 1),
                "realized_pnl": round(sum(x["pnl"] for x in items), 2),
                "payoff_ratio": st_pr,
            }
        )

    total_plans = len(plans)
    actionable_plans = [p for p in plans if str(p["direction"]) != "watch"]
    buy_plans = [p for p in plans if str(p["direction"]) in ("buy_dip", "buy_breakout")]
    plans_with_stop = sum(1 for p in buy_plans if p["stop_price"] is not None)
    active_cond_plan_ids = {
        int(r[0])
        for r in db.execute(
            "SELECT DISTINCT linked_plan_id FROM v2_conditional_orders WHERE linked_plan_id IS NOT NULL"
        ).fetchall()
    }
    linked_plans = sum(
        1
        for p in actionable_plans
        if (p["linked_order_id"] is not None and int(p["linked_order_id"]) > 0) or int(p["id"]) in active_cond_plan_ids
    )
    triggered_plans = sum(1 for p in plans if str(p["outcome_status"]) == "triggered")
    stopped_plans = sum(1 for p in plans if str(p["outcome_status"]) == "stopped")

    # 组合行业集中度与 60 日收益相关性矩阵
    acc = get_account_overview(db, feed=feed)
    positions = acc["positions"]
    total_assets = float(acc["summary"]["total_assets"] or 1.0)
    ind_acc: dict[str, dict] = {}
    board_acc: dict[str, dict] = {}
    unprotected_codes: list[str] = []

    for p in positions:
        ind = str(p.get("industry") or "—")
        if ind in ("", "—"):
            ind = "其他/ETF" if market_feed.is_etf_code(p["code"]) else "未分类行业"
        node = ind_acc.setdefault(ind, {"industry": ind, "market_value": 0.0, "stock_count": 0, "codes": []})
        node["market_value"] = round(node["market_value"] + float(p["market_value"]), 2)
        node["stock_count"] += 1
        node["codes"].append(p["name"])

        bd = str(p["board"])
        b_node = board_acc.setdefault(bd, {"board": bd, "market_value": 0.0, "stock_count": 0})
        b_node["market_value"] = round(b_node["market_value"] + float(p["market_value"]), 2)
        b_node["stock_count"] += 1
        if not p.get("has_protection"):
            unprotected_codes.append(p["name"])

    industry_exposure = sorted(
        [
            {
                **v,
                "weight_pct": round(v["market_value"] / total_assets * 100.0, 1),
            }
            for v in ind_acc.values()
        ],
        key=lambda x: x["weight_pct"],
        reverse=True,
    )
    board_exposure = sorted(
        [
            {
                **v,
                "weight_pct": round(v["market_value"] / total_assets * 100.0, 1),
            }
            for v in board_acc.values()
        ],
        key=lambda x: x["weight_pct"],
        reverse=True,
    )

    top_holdings = sorted(positions, key=lambda x: float(x["market_value"]), reverse=True)[:10]
    corr_codes = [p["code"] for p in top_holdings]
    corr_names = [p["name"] for p in top_holdings]
    corr_matrix: list[list[float | None]] = []
    high_corr_pairs: list[dict] = []
    avg_corr: float | None = None

    if len(corr_codes) >= 2:
        bars_by_code = _parallel_day_charts(corr_codes, feed=feed, allow_fetch=True, max_fetch=10)
        ret_maps: dict[str, dict[str, float]] = {}
        for c in corr_codes:
            bars = bars_by_code.get(c, [])
            rmap: dict[str, float] = {}
            for idx in range(1, len(bars)):
                c0 = bars[idx - 1].get("close")
                c1 = bars[idx].get("close")
                d1 = bars[idx].get("date")
                if c0 is None or c1 is None or not d1:
                    continue
                f0, f1 = float(c0), float(c1)
                if math.isfinite(f0) and math.isfinite(f1) and f0 > 0.0 and f1 > 0.0:
                    ret_v = f1 / f0 - 1.0
                    if math.isfinite(ret_v):
                        rmap[str(d1)] = ret_v
            ret_maps[c] = rmap

        pair_vals: list[float] = []
        n_c = len(corr_codes)
        corr_matrix = [[1.0 if i == j else None for j in range(n_c)] for i in range(n_c)]
        for i in range(n_c):
            for j in range(i + 1, n_c):
                ca, cb = corr_codes[i], corr_codes[j]
                ma, mb = ret_maps.get(ca, {}), ret_maps.get(cb, {})
                common = sorted(set(ma).intersection(mb))[-60:]
                c_val = _pearson_corr([ma[d] for d in common], [mb[d] for d in common])
                corr_matrix[i][j] = c_val
                corr_matrix[j][i] = c_val
                if c_val is not None:
                    pair_vals.append(c_val)
                    if c_val >= 0.70:
                        high_corr_pairs.append(
                            {
                                "a_code": ca,
                                "a_name": corr_names[i],
                                "b_code": cb,
                                "b_name": corr_names[j],
                                "corr": c_val,
                            }
                        )
        high_corr_pairs.sort(key=lambda x: x["corr"], reverse=True)
        if pair_vals:
            avg_corr = round(sum(pair_vals) / len(pair_vals), 2)

    risk_warnings: list[str] = []
    if industry_exposure and industry_exposure[0]["weight_pct"] >= 40.0:
        top_ind = industry_exposure[0]
        risk_warnings.append(
            f"单一行业集中度较高：{top_ind['industry']} 占总资产 {top_ind['weight_pct']:.1f}%（含 {'、'.join(top_ind['codes'][:3])}），注意板块共振回撤。"
        )
    if high_corr_pairs:
        p0 = high_corr_pairs[0]
        risk_warnings.append(
            f"高同涨同跌暴露：{p0['a_name']} 与 {p0['b_name']} 近 60 日收益相关系数达 {p0['corr']:.2f}，分散度有限。"
        )
    if unprotected_codes:
        risk_warnings.append(
            f"裸奔持仓提醒：{'、'.join(unprotected_codes[:4])} 当前未挂载破位止损或移动止盈条件单。"
        )

    return {
        "attribution": {
            "closed_trades": n_closed,
            "win_trades": len(wins),
            "loss_trades": len(losses),
            "win_rate_pct": win_rate,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "payoff_ratio": payoff_ratio,
            "avg_holding_days": avg_hold,
            "total_realized_pnl": realized_sum,
            "total_fees": round(total_fees, 2),
            "by_style": by_style,
            "recent_closed": list(reversed(closed_trades[-15:])),
        },
        "discipline": {
            "total_plans": total_plans,
            "actionable_plans": len(actionable_plans),
            "linked_plans": linked_plans,
            "triggered_plans": triggered_plans,
            "stopped_plans": stopped_plans,
            "stop_loss_coverage_pct": round(plans_with_stop / len(buy_plans) * 100.0, 1) if buy_plans else None,
            "execution_rate_pct": round(linked_plans / len(actionable_plans) * 100.0, 1) if actionable_plans else None,
        },
        "portfolio_risk": {
            "position_count": len(positions),
            "position_ratio_pct": acc["summary"]["position_ratio_pct"],
            "max_single_weight_pct": max((p["weight_pct"] for p in positions), default=0.0),
            "top_industry_weight_pct": industry_exposure[0]["weight_pct"] if industry_exposure else 0.0,
            "industry_exposure": industry_exposure,
            "board_exposure": board_exposure,
            "correlation": {
                "codes": corr_codes,
                "names": corr_names,
                "matrix": corr_matrix,
                "avg_pairwise_corr": avg_corr,
                "high_corr_pairs": high_corr_pairs,
            },
            "risk_warnings": risk_warnings,
        },
    }


_IMPORT_SYM_RE = re.compile(r"(?i)(?:(sh|sz|bj)[.\-_]?)?([0-9]{6})")
_HEADER_CODE_KEYS = ("证券代码", "股票代码", "代码", "symbol", "code", "ticker")
_HEADER_QTY_KEYS = ("股票余额", "持仓数量", "当前持仓", "证券数量", "持有数量", "持仓", "数量", "qty", "quantity", "shares")
_HEADER_COST_KEYS = ("成本价", "参考成本价", "买入均价", "持仓成本", "均价", "成本", "cost", "avg_cost", "price")


def _clean_num_cell(raw: str) -> float | None:
    txt = str(raw or "").strip().replace(",", "").replace("¥", "").replace("￥", "").replace("元", "").replace("股", "")
    if not txt or txt == "-":
        return None
    try:
        f = float(txt)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def import_broker_positions(db, payload: dict, *, feed: market_feed.MarketFeed | None = None) -> dict:
    """解析券商导出 CSV / TSV / 自由文本持仓清单，支持 dry_run 预览校验与一键同步到 2.0 模拟账户。"""
    if not isinstance(payload, dict):
        raise ValueError("导入参数须为 JSON 对象")
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)

    raw_in = payload.get("raw_text")
    if raw_in is not None and not isinstance(raw_in, str):
        raise ValueError("导入清单内容须为文本字符串")
    raw_text = (raw_in or "").strip()
    if not raw_text:
        raise ValueError("请粘贴或上传包含股票代码、持仓股数与成本价的 CSV / 文本清单")
    if len(raw_text) > 204_800:
        raise ValueError("单次导入文本长度不能超过 200KB（204,800 字符）")

    mode = str(payload.get("mode") or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        raise ValueError("导入模式仅支持 merge（合并覆盖同代码）或 replace（重置为真实账户持仓）")
    dry_run = bool(payload.get("dry_run", False))

    opt_cash: float | None = None
    if payload.get("cash") not in (None, ""):
        if isinstance(payload.get("cash"), bool):
            raise ValueError("可用现金须为有效数字")
        try:
            c_val = round(float(payload["cash"]), 2)
        except (TypeError, ValueError) as exc:
            raise ValueError("可用现金须为有效数字") from exc
        if not math.isfinite(c_val) or c_val < 0.0 or c_val > MAX_INITIAL_CASH:
            raise ValueError(f"可用现金须在 0 至 {MAX_INITIAL_CASH:,.0f} 元之间")
        opt_cash = c_val

    lines = [ln.strip() for ln in raw_text.replace("\ufeff", "").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("未检测到有效文本行")
    if len(lines) > 2000:
        raise ValueError("单次导入最多支持 2000 行文本")

    delimiter = "\t" if "\t" in lines[0] else ("," if "," in lines[0] else (";" if ";" in lines[0] else None))
    rows_cells: list[list[str]] = []
    if delimiter is not None:
        try:
            for row in csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter):
                cleaned = [c.strip() for c in row if c is not None]
                if any(cleaned):
                    rows_cells.append(cleaned)
        except csv.Error as exc:
            raise ValueError(f"CSV 格式解析失败：{exc}") from exc
    else:
        for ln in lines:
            parts_ln = [seg.strip() for seg in re.split(r"[\s,;|]+", ln) if seg.strip()]
            if parts_ln:
                rows_cells.append(parts_ln)
    if not rows_cells:
        raise ValueError("未检测到有效持仓数据行")

    code_idx: int | None = None
    qty_idx: int | None = None
    cost_idx: int | None = None
    start_row = 0

    first_lower = [c.lower() for c in rows_cells[0]]
    if not any(_IMPORT_SYM_RE.fullmatch(c) for c in rows_cells[0]):
        for idx, col in enumerate(first_lower):
            if code_idx is None and any(k in col for k in _HEADER_CODE_KEYS):
                code_idx = idx
            elif qty_idx is None and any(k in col for k in _HEADER_QTY_KEYS) and "可用" not in col and "冻结" not in col:
                qty_idx = idx
            elif cost_idx is None and any(k in col for k in _HEADER_COST_KEYS) and "市值" not in col and "盈亏" not in col:
                cost_idx = idx
        if code_idx is not None:
            start_row = 1

    parsed_by_code: dict[str, dict] = {}
    warnings: list[str] = []
    capped_warned = False

    for r_i, cells in enumerate(rows_cells[start_row:], start=start_row + 1):
        canon: str | None = None
        qty_val: int | None = None
        cost_val: float | None = None
        bad_cost_cell = False
        bad_num_cell = False

        if code_idx is not None and code_idx < len(cells):
            m = _IMPORT_SYM_RE.search(cells[code_idx])
            if m:
                raw_sym = f"{m.group(1)}.{m.group(2)}" if m.group(1) else m.group(2)
                try:
                    canon = market_feed.normalize_symbol(raw_sym)
                except ValueError:
                    canon = None
            if qty_idx is not None and qty_idx < len(cells):
                qf = _clean_num_cell(cells[qty_idx])
                if qf is not None and 0 < qf <= 100_000_000 and abs(qf - round(qf)) < 1e-6:
                    qty_val = int(round(qf))
            if cost_idx is not None and cost_idx < len(cells):
                raw_c_txt = cells[cost_idx].strip()
                if raw_c_txt not in ("", "-"):
                    cf = _clean_num_cell(raw_c_txt)
                    if cf is not None and 0.0001 <= cf <= 1_000_000.0:
                        cost_val = cf
                    else:
                        bad_cost_cell = True
        else:
            num_tokens: list[float] = []
            for cell in cells:
                if canon is None:
                    m = _IMPORT_SYM_RE.search(cell)
                    if m and (len(cell) <= 10 or not cell.replace(".", "").isdigit()):
                        raw_sym = f"{m.group(1)}.{m.group(2)}" if m.group(1) else m.group(2)
                        try:
                            canon = market_feed.normalize_symbol(raw_sym)
                            continue
                        except ValueError:
                            canon = None
                norm_cell = cell.strip().replace(",", "").replace("¥", "").replace("￥", "").replace("元", "").replace("股", "")
                if not norm_cell or norm_cell == "-":
                    continue
                if norm_cell.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
                    bad_num_cell = True
                    continue
                nf = _clean_num_cell(cell)
                if nf is not None:
                    if nf <= 0:
                        bad_num_cell = True
                    else:
                        num_tokens.append(nf)
                elif any(ch.isdigit() for ch in norm_cell):
                    bad_num_cell = True
            if canon is not None and num_tokens and not bad_num_cell:
                if len(num_tokens) >= 2:
                    a, b = num_tokens[0], num_tokens[1]
                    if a >= 100 and a == round(a) and (b < a or b != round(b)):
                        cand_q, cand_c = a, b
                    elif b >= 100 and b == round(b) and a < b:
                        cand_c, cand_q = a, b
                    else:
                        cand_q, cand_c = a, b
                    if 0 < cand_q <= 100_000_000 and abs(cand_q - round(cand_q)) < 1e-6:
                        qty_val = int(round(cand_q))
                    if 0.0001 <= cand_c <= 1_000_000.0:
                        cost_val = cand_c
                    else:
                        bad_cost_cell = True
                elif 0 < num_tokens[0] <= 100_000_000 and abs(num_tokens[0] - round(num_tokens[0])) < 1e-6:
                    qty_val = int(round(num_tokens[0]))

        if canon is None:
            if any(c.isdigit() for c in "".join(cells)):
                warnings.append(f"第 {r_i} 行未识别出有效的 6 位 A 股/ETF 代码，已跳过")
            continue
        if bad_num_cell or qty_val is None or qty_val <= 0:
            warnings.append(f"第 {r_i} 行（{canon}）持仓数量或数值字段无效，已跳过")
            continue
        if bad_cost_cell or (cost_val is not None and not (0.0001 <= cost_val <= 1_000_000.0)):
            warnings.append(f"第 {r_i} 行（{canon}）成本价无效或超出合理范围，已跳过")
            continue

        if canon in parsed_by_code:
            prev = parsed_by_code[canon]
            old_q = int(prev["quantity"])
            if old_q + qty_val > 100_000_000:
                warnings.append(f"第 {r_i} 行（{canon}）合并后股数超过 1 亿股上限，已跳过")
                continue
            new_q = old_q + qty_val
            if prev["avg_cost"] is not None and cost_val is not None:
                prev["avg_cost"] = (prev["avg_cost"] * old_q + cost_val * qty_val) / new_q
            elif cost_val is not None:
                prev["avg_cost"] = cost_val
            prev["quantity"] = new_q
        else:
            if len(parsed_by_code) >= 120:
                if not capped_warned:
                    warnings.append("单次最多导入前 120 只持仓标的，超出部分已忽略")
                    capped_warned = True
                continue
            parsed_by_code[canon] = {"code": canon, "quantity": qty_val, "avg_cost": cost_val}

    if not parsed_by_code:
        raise ValueError("未能从文本中解析出任何有效持仓（示例格式：600519, 200, 1520.50）")

    codes_list = list(parsed_by_code.keys())
    quotes = feed.batch_quotes(codes_list)
    sess = market_feed.session_info(feed._now())
    batch_trade_date = max(
        [sess["today"], *(str(q["trade_date"]) for q in quotes.values() if q is not None and q.get("trade_date"))]
    )
    items_preview: list[dict] = []
    total_cost_basis = 0.0
    total_mv = 0.0

    for code, rec in parsed_by_code.items():
        q = quotes.get(code)
        live_p = float(q["price"]) if (q is not None and q.get("price")) else None
        eff_cost = float(rec["avg_cost"]) if rec["avg_cost"] is not None else live_p
        if eff_cost is None or not math.isfinite(eff_cost) or eff_cost <= 0.0:
            warnings.append(f"{code} 缺少成本价且未查到实时行情，已跳过")
            continue
        px = live_p if (live_p is not None and math.isfinite(live_p) and live_p > 0.0) else eff_cost
        name = str(q["name"]) if (q is not None and q.get("name")) else code
        qty = int(rec["quantity"])
        mv = round(px * qty, 2)
        cost_amt = round(eff_cost * qty, 2)
        if not (math.isfinite(mv) and math.isfinite(cost_amt)):
            warnings.append(f"{code} 持仓金额溢出，已跳过")
            continue
        total_mv += mv
        total_cost_basis += cost_amt
        items_preview.append(
            {
                "code": code,
                "name": name,
                "board": market_feed.board_name(code),
                "quantity": qty,
                "avg_cost": round(eff_cost, 4),
                "price": round(px, _price_decimals(code)),
                "market_value": mv,
                "pnl": round(mv - cost_amt, 2),
                "pnl_pct": round((px / eff_cost - 1.0) * 100.0, 2),
            }
        )

    if not items_preview:
        raise ValueError("解析出的代码均无法核验价格，请检查代码与成本价")
    if not (math.isfinite(total_cost_basis) and math.isfinite(total_mv)) or total_cost_basis > MAX_INITIAL_CASH:
        raise ValueError(f"导入持仓总成本不能超过 {MAX_INITIAL_CASH:,.0f} 元")
    warnings = warnings[:30]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "mode": mode,
            "parsed_count": len(items_preview),
            "total_cost_basis": round(total_cost_basis, 2),
            "total_market_value": round(total_mv, 2),
            "cash": opt_cash,
            "items": items_preview,
            "warnings": warnings,
        }

    stamp = _now_iso(feed)
    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        acc = db.execute(f"SELECT initial_cash, cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
        cur_cash = float(acc["cash"])
        cur_init = float(acc["initial_cash"])

        if mode == "replace":
            frozen_refund = float(
                db.execute(
                    "SELECT COALESCE(SUM(frozen_cash), 0.0) FROM v2_orders WHERE status = 'pending' AND side = 'buy'"
                ).fetchone()[0]
            )
            new_cash = opt_cash if opt_cash is not None else round(cur_cash + frozen_refund, 2)
            new_init = max(MIN_INITIAL_CASH, round(new_cash + total_cost_basis, 2))
            if new_init > MAX_INITIAL_CASH:
                raise ValueError(f"重置导入后账户总本金（{new_init:,.2f} 元）超出上限 {MAX_INITIAL_CASH:,.0f} 元")
            db.execute("DELETE FROM v2_positions")
            db.execute("DELETE FROM v2_orders")
            db.execute("DELETE FROM v2_conditional_orders")
            db.execute("DELETE FROM v2_corp_actions_applied WHERE scope_key IN ('manual', 'manual_cond')")
            db.execute("DELETE FROM v2_equity_curve")
            for it in items_preview:
                db.execute(
                    """
                    INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date, corp_baseline_date, avg_cost, updated_at)
                    VALUES(?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (it["code"], it["name"], it["quantity"], batch_trade_date, batch_trade_date, it["avg_cost"], stamp),
                )
            db.execute(
                "UPDATE v2_account SET initial_cash = ?, cash = ?, updated_at = ? WHERE id = 1",
                (new_init, new_cash, stamp),
            )
        else:
            pre_cost = float(
                db.execute("SELECT COALESCE(SUM(quantity * avg_cost), 0.0) FROM v2_positions").fetchone()[0]
            )
            frozen_buy = float(
                db.execute(
                    "SELECT COALESCE(SUM(frozen_cash), 0.0) FROM v2_orders WHERE status = 'pending' AND side = 'buy'"
                ).fetchone()[0]
            )
            for it in items_preview:
                db.execute(
                    """
                    INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date, corp_baseline_date, avg_cost, updated_at)
                    VALUES(?, ?, ?, 0, ?, ?, ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        name = excluded.name,
                        quantity = excluded.quantity,
                        locked_today_qty = 0,
                        locked_date = excluded.locked_date,
                        corp_baseline_date = excluded.corp_baseline_date,
                        avg_cost = excluded.avg_cost,
                        updated_at = excluded.updated_at
                    """,
                    (it["code"], it["name"], it["quantity"], batch_trade_date, batch_trade_date, it["avg_cost"], stamp),
                )
            post_cost = float(
                db.execute("SELECT COALESCE(SUM(quantity * avg_cost), 0.0) FROM v2_positions").fetchone()[0]
            )
            if opt_cash is not None:
                new_cash = opt_cash
                new_init = max(MIN_INITIAL_CASH, round(new_cash + frozen_buy + post_cost, 2))
            else:
                new_cash = cur_cash
                delta_cost = post_cost - pre_cost
                new_init = max(MIN_INITIAL_CASH, round(cur_init + delta_cost, 2))
            if new_init > MAX_INITIAL_CASH:
                raise ValueError(f"合并导入后账户总本金（{new_init:,.2f} 元）超出上限 {MAX_INITIAL_CASH:,.0f} 元")
            db.execute(
                "UPDATE v2_account SET initial_cash = ?, cash = ?, updated_at = ? WHERE id = 1",
                (new_init, new_cash, stamp),
            )

    return {
        "ok": True,
        "dry_run": False,
        "mode": mode,
        "imported_count": len(items_preview),
        "warnings": warnings,
        "account": get_account_overview(db, feed=feed),
    }


def _patrol_single_schema(
    db,
    quotes: dict[str, dict],
    overview_meta: dict | None,
    *,
    feed: market_feed.MarketFeed,
    snapshot_eod: bool = False,
    corp_actions_map: dict[str, list[dict]] | None = None,
) -> dict[str, int]:
    if not db_backend.has_table(db, "v2_account", current_schema_only=True):
        return {"filled": 0, "triggered": 0, "warned": 0}
    ensure_v2_schema(db, feed=feed)
    trade_date = overview_meta["trade_date"] if overview_meta else market_feed.session_info(feed._now())["today"]
    if quotes:
        max_q_day = max((str(q.get("trade_date") or "") for q in quotes.values()), default="")
        if max_q_day > trade_date:
            trade_date = max_q_day

    # 撮合与回撤预警前先幂等完成除权除息校准，严防送转除权日开盘按未除权止损价误杀清仓或假浮亏告警。
    if corp_actions_map is None:
        reconcile_corporate_actions(db, trade_date, feed=feed)
    elif corp_actions_map:
        reconcile_corporate_actions(db, trade_date, feed=feed, actions_by_code=corp_actions_map)

    pending = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id ASC").fetchall()
    filled = len(_match_pending_rows(db, pending, quotes, feed=feed)) if (pending and quotes) else 0
    conds = db.execute("SELECT * FROM v2_conditional_orders WHERE status = 'active' ORDER BY id ASC").fetchall()
    triggered = len(_match_conditional_rows(db, conds, quotes, feed=feed)) if (conds and quotes) else 0

    warned = 0
    pos_rows = db.execute("SELECT code, name, quantity, avg_cost FROM v2_positions").fetchall()
    if pos_rows and quotes:
        for pr in pos_rows:
            code = str(pr["code"])
            q = quotes.get(code)
            if q is None or q.get("price") is None:
                continue
            px = float(q["price"])
            avg_c = float(pr["avg_cost"])
            if avg_c > 0 and (px / avg_c - 1.0) <= -0.07:
                pnl_pct = (px / avg_c - 1.0) * 100.0
                sent = dispatch_alert_if_enabled(
                    db,
                    category="stop_warning",
                    dedup_key=f"stop_warn:{trade_date}:{code}",
                    title=f"持仓回撤预警：{pr['name']}({code}) 浮亏 {pnl_pct:.2f}%",
                    body=f"现价 {px:.2f} 元已较持仓成本 {avg_c:.2f} 元回撤超过 7%，请核查止损纪律或挂载条件止损单。",
                    feed=feed,
                )
                if sent:
                    warned += 1

    if snapshot_eod and (pos_rows or filled or triggered):
        get_account_overview(db, feed=feed, overview_meta=overview_meta, prefetched_quotes=quotes)

    return {"filled": filled, "triggered": triggered, "warned": warned}


def run_scheduled_patrol_all_users(
    db_target,
    *,
    feed: market_feed.MarketFeed | None = None,
    snapshot_eod: bool = False,
) -> dict[str, int]:
    """后台盘中巡检守护（每 3 分钟一次）：跨全租户去重合并行情与除权请求，自动撮合挂单与条件单/OCO 并推送提醒。"""
    feed = market_feed.default_feed() if feed is None else feed
    stats = {"schemas": 0, "filled": 0, "triggered": 0, "warned": 0, "failed": 0}

    with closing(db_backend.connect(db_target)) as db:
        is_pg = db_backend.is_postgres_conn(db)
        schemas = ["public"]
        if is_pg and db_backend.has_table(db, "auth_users"):
            for r in db.execute("SELECT schema_name FROM public.auth_users WHERE schema_name IS NOT NULL ORDER BY id ASC").fetchall():
                schemas.append(str(r[0]))

        needed_codes: set[str] = set()
        held_pos_codes: set[str] = set()
        active_schemas: list[str] = []
        for sch in (schemas if is_pg else ["sqlite"]):
            try:
                if is_pg:
                    db.set_search_path(sch, "public")
                if not db_backend.has_table(db, "v2_account", current_schema_only=True):
                    continue
                active_schemas.append(sch)
                for r in db.execute("SELECT code FROM v2_orders WHERE status = 'pending'").fetchall():
                    needed_codes.add(str(r[0]))
                if db_backend.has_table(db, "v2_conditional_orders", current_schema_only=True):
                    for r in db.execute(
                        "SELECT code FROM v2_conditional_orders WHERE status IN ('active', 'waiting_parent')"
                    ).fetchall():
                        c_cond = str(r[0])
                        needed_codes.add(c_cond)
                        held_pos_codes.add(c_cond)
                if db_backend.has_table(db, "v2_trade_plans", current_schema_only=True):
                    for r in db.execute("SELECT code FROM v2_trade_plans WHERE outcome_status = 'pending'").fetchall():
                        held_pos_codes.add(str(r[0]))
                for r in db.execute("SELECT code FROM v2_positions").fetchall():
                    c_str = str(r[0])
                    needed_codes.add(c_str)
                    held_pos_codes.add(c_str)
            except (*db_backend.OperationalError, ValueError, RuntimeError):
                stats["failed"] += 1
                try:
                    db.rollback()
                except (*db_backend.OperationalError,):
                    pass

        if not needed_codes and not snapshot_eod:
            return stats

        try:
            overview_meta = feed.market_overview()
        except market_feed.MarketDataError:
            overview_meta = None
        try:
            quotes = feed.batch_quotes(sorted(needed_codes)) if needed_codes else {}
        except market_feed.MarketDataError:
            quotes = {}
        corp_actions_map = prefetch_corporate_actions(sorted(held_pos_codes), feed=feed) if held_pos_codes else {}

        for sch in active_schemas:
            try:
                if is_pg:
                    db.set_search_path(sch, "public")
                res = _patrol_single_schema(
                    db,
                    quotes,
                    overview_meta,
                    feed=feed,
                    snapshot_eod=snapshot_eod,
                    corp_actions_map=corp_actions_map,
                )
                stats["schemas"] += 1
                stats["filled"] += res["filled"]
                stats["triggered"] += res["triggered"]
                stats["warned"] += res["warned"]
            except (
                market_feed.MarketDataError,
                *db_backend.OperationalError,
                *db_backend.IntegrityError,
                ValueError,
                RuntimeError,
            ) as exc:
                stats["failed"] += 1
                try:
                    db.rollback()
                except (*db_backend.OperationalError,):
                    pass
                print(f"[v2_patrol] 巡检异常 schema={sch}: {exc}", file=sys.stderr, flush=True)
    return stats


def _read_ai_cache(db, key: str, trade_date: str) -> dict | None:
    row = db.execute(
        "SELECT model, source, content, created_at FROM v2_ai_cache WHERE cache_key = ? AND trade_date = ?",
        (key, trade_date),
    ).fetchone()
    if row is None:
        return None
    return {
        "model": str(row["model"]),
        "source": str(row["source"]),
        "content": str(row["content"]),
        "created_at": str(row["created_at"]),
    }


def _write_ai_cache(db, key: str, trade_date: str, model: str, source: str, content: str, stamp: str) -> None:
    with db_backend.transaction(db):
        db.execute(
            """
            INSERT INTO v2_ai_cache(cache_key, trade_date, model, source, content, created_at)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                trade_date = excluded.trade_date,
                model = excluded.model,
                source = excluded.source,
                content = excluded.content,
                created_at = excluded.created_at
            """,
            (key, trade_date, model, source, content, stamp),
        )


def _active_llm_adapter(db) -> llm_provider.ProviderAdapter | None:
    cfg_path = llm_provider.db_config_path(db)
    cfg = llm_provider.get_active_provider(cfg_path)
    if cfg is None:
        return None
    return llm_provider.build_adapter(cfg)


def _call_metered_text_ai(
    db,
    adapter: llm_provider.ProviderAdapter,
    *,
    user: dict | None,
    endpoint: str,
    system_prompt: str,
    messages: list[dict],
    temperature: float,
) -> tuple[str, dict | None]:
    """受用户 AI 权限与 20 美元配额约束地调用外部文本模型，并在调用完成后（含空文本思考耗尽）落账真实 Token 与美元消耗。"""
    if user is None:
        text, _ = adapter.generate_text_with_usage(system_prompt, messages, temperature=temperature)
        return text, None
    uid = int(user["id"])
    metered = llm_provider.is_metered_provider(adapter.config.type)
    input_chars = len(system_prompt) + sum(len(str(m.get("content", ""))) for m in messages)
    reserve_usd = llm_provider.estimate_max_call_cost_usd(adapter.config, input_chars=input_chars, max_turns=1)
    with auth_service.ai_quota_guard(db, uid, metered=metered, reserve_usd=reserve_usd) as quota_lease:
        try:
            text, usage = adapter.generate_text_with_usage(system_prompt, messages, temperature=temperature)
        except llm_provider.ProviderError as exc:
            if metered and exc.usage is not None and exc.usage.total_tokens > 0:
                err_cost = llm_provider.estimate_cost_usd(adapter.config.type, adapter.config.model, exc.usage)
                quota_lease.record_usage(
                    provider_type=adapter.config.type,
                    model=adapter.config.model,
                    endpoint=endpoint,
                    prompt_tokens=exc.usage.prompt_tokens,
                    output_tokens=exc.usage.output_tokens,
                    thought_tokens=exc.usage.thought_tokens,
                    cached_tokens=exc.usage.cached_tokens,
                    cost_usd=err_cost,
                )
            raise
        if metered:
            cost_usd = llm_provider.estimate_cost_usd(adapter.config.type, adapter.config.model, usage)
            quota = quota_lease.record_usage(
                provider_type=adapter.config.type,
                model=adapter.config.model,
                endpoint=endpoint,
                prompt_tokens=usage.prompt_tokens,
                output_tokens=usage.output_tokens,
                thought_tokens=usage.thought_tokens,
                cached_tokens=usage.cached_tokens,
                cost_usd=cost_usd,
            )
        else:
            quota = auth_service.get_user_ai_quota(db, uid)
    return text, quota


def diagnose_stock_ai(
    db,
    code: str,
    *,
    mode: str = "swing",
    force: bool = False,
    user: dict | None = None,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """结合实时盘口、复权 K 线指标、四维评分、公告解禁除权雷达与用户持仓，调用模型生成深度诊断并缓存。"""
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    ws = inspect_stock_workspace(db, code, period="day", mode=mode, feed=feed)
    detail = ws["detail"]
    score = ws["score"]
    events = ws.get("events") or {}
    trade_date = detail["trade_date"]
    pos_sig = f"pos{ws['position']['quantity']}" if ws["position"] is not None else "flat"
    cache_key = f"stock:{detail['code']}:{mode}:{pos_sig}"

    if not force:
        cached = _read_ai_cache(db, cache_key, trade_date)
        if cached is not None and cached.get("source") == "ai":
            res = dict(cached, cached=True, code=detail["code"], mode=mode)
            if user is not None:
                res["ai_quota"] = auth_service.get_user_ai_quota(db, int(user["id"]))
            return res

    adapter = _active_llm_adapter(db)
    lv = score["levels"]
    bars_tail = ws["chart"]["bars"][-5:]
    bars_desc = "；".join(
        f"{b['date']} 收{b['close']}({(float(b['pct_change']) if b.get('pct_change') is not None else 0.0):+.2f}%)"
        for b in bars_tail
    )
    pos_desc = (
        f"用户当前模拟持仓 {ws['position']['quantity']} 股，成本 {ws['position']['avg_cost']} 元，浮盈 {ws['position']['pnl_pct']:+.2f}%。"
        if ws["position"] is not None
        else "用户当前未持有该股。"
    )
    ann_lines = "；".join(
        f"[{a['date']}·{a['category']}] {a['title']}"
        for a in (events.get("announcements") or [])[:4]
    ) or "近期无重大特殊公告"
    unlock_lines = "；".join(
        f"{u['free_date']} 解禁({u['ratio_pct'] if u.get('ratio_pct') is not None else '—'}%)"
        for u in (events.get("unlocks") or [])[:2]
    ) or "近期无限售解禁安排"

    quota_info: dict | None = None
    if adapter is not None:
        sys_prompt = (
            "你是观市 2.1 资深 A 股量化与基本面投研顾问。请严格基于提供的真实盘口、K线指标、四维评分和公司公告/解禁事件，用干练、专业、大白话的中文给出可执行分析。"
            "禁止编造未提供的财务或公告数字，禁止使用空洞免责套话刷屏。小标题请严格使用标准 Markdown `### `（禁止写【...**】或混杂半边星号）：\n"
            "### 1. 核心结论\n"
            "### 2. 趋势与量价拆解\n"
            "### 3. 基本面与事件排雷\n"
            "### 4. 操作计划与风控点位"
        )
        user_prompt = (
            f"标的：{detail['name']}（{detail['code']}，{detail['board']} / {detail['industry']}），交易日：{trade_date}\n"
            f"最新价：{detail['price']} 元（涨跌 {detail['pct_change']}%，换手率 {detail['turnover_rate']}%，量比 {detail['volume_ratio']}）\n"
            f"近5日走势：{bars_desc}\n"
            f"最新技术指标（最后一根日K）：MA5={bars_tail[-1]['ma5']}，MA20={bars_tail[-1]['ma20']}，MA60={bars_tail[-1]['ma60']}，"
            f"MACD_DIF={bars_tail[-1]['macd_dif']}，MACD_DEA={bars_tail[-1]['macd_dea']}，RSI14={bars_tail[-1]['rsi14']}\n"
            f"财务估值：动态PE={detail['pe_dynamic']}，PB={detail['pb']}，ROE={detail['roe']}%，营收同比={detail['revenue_yoy']}%，净利同比={detail['net_profit_yoy']}%，总市值={detail['total_mv_yi']}亿元\n"
            f"近期公告：{ann_lines}\n限售解禁：{unlock_lines}\n"
            f"量化评分（{score['mode_label']}）：总分 {score['total_score']}/100（{score['rating_label']}），"
            f"趋势 {score['dimensions']['trend']} / 量价 {score['dimensions']['volume']} / 动量 {score['dimensions']['momentum']} / 基本面 {score['dimensions']['fundamental']}\n"
            f"量化点位：参考介入区间 {lv['entry_low']}–{lv['entry_high']} 元，关键支撑 {lv['support_price']} 元，上方压力 {lv['resistance_price']} 元，止损参考 {lv['stop_loss_price']} 元（预估盈亏比 {lv['risk_reward']}）\n"
            f"持仓背景：{pos_desc}"
        )
        content, quota_info = _call_metered_text_ai(
            db,
            adapter,
            user=user,
            endpoint="stock_diagnose",
            system_prompt=sys_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            temperature=0.25,
        )
        model_name = adapter.config.model
        source = "ai"
    else:
        content = (
            f"### 核心结论\n{score['verdict']}\n\n"
            f"### 多头支撑证据\n" + "\n".join(f"- {h}" for h in score["highlights"]) + "\n\n"
            f"### 风险与防守边界\n" + "\n".join(f"- {rk}" for rk in score["risks"]) + "\n"
            f"- 关键支撑 **{lv['support_price']} 元** / 目标压力 **{lv['resistance_price']} 元** / 破位止损 **{lv['stop_loss_price']} 元**（盈亏比 {lv['risk_reward']}）。"
        )
        model_name = "quant-v2-local"
        source = "quant_rule"
        if user is not None:
            quota_info = auth_service.get_user_ai_quota(db, int(user["id"]))

    stamp = _now_iso(feed)
    if source == "ai":
        _write_ai_cache(db, cache_key, trade_date, model_name, source, content, stamp)
    result = {
        "code": detail["code"],
        "mode": mode,
        "model": model_name,
        "source": source,
        "content": content,
        "created_at": stamp,
        "cached": False,
    }
    if quota_info is not None:
        result["ai_quota"] = quota_info
    return result


def generate_review_ai(
    db,
    *,
    force: bool = False,
    user: dict | None = None,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """使用外部模型生成融合当日大盘温度、领涨主线与用户持仓/自选体检的个性化盘后复盘报告。"""
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    rev = get_daily_review(db, feed=feed)
    trade_date = rev["trade_date"]
    cache_key = f"review:{trade_date}"
    if not force:
        cached = _read_ai_cache(db, cache_key, trade_date)
        if cached is not None and cached.get("source") == "ai":
            res = dict(cached, cached=True)
            if user is not None:
                res["ai_quota"] = auth_service.get_user_ai_quota(db, int(user["id"]))
            return res

    adapter = _active_llm_adapter(db)
    quota_info: dict | None = None
    if adapter is not None:
        ov = rev["overview"]
        b = ov["breadth"]
        idx_str = "，".join(f"{i['name']} {i['pct_change']:+.2f}%" for i in ov["indices"] if i.get("pct_change") is not None)
        lead_str = "、".join(f"{s['name']}({s['pct_change']:+.2f}%，领涨 {s['leader_name']})" for s in ov["leading_sectors"][:5] if s.get("pct_change") is not None)
        lag_str = "、".join(f"{s['name']}({s['pct_change']:+.2f}%)" for s in ov["lagging_sectors"][:3] if s.get("pct_change") is not None)
        watch_str = "；".join(
            f"{c['name']}({'持仓' if c['is_holding'] else '自选'}，现价{c['price']}，涨跌{c['pct_change']:+.2f}%，评分{c['total_score']}/{c['rating_label']}，提示：{c['action_note']})"
            for c in rev["checkup"][:10]
        ) or "暂无持仓或自选标的"
        sys_prompt = (
            "你是观市 2.1 盘后复盘主笔。请根据今日真实 A 股指数、涨跌家数、板块冷热及用户的持仓/自选表现，"
            "写一份紧凑、有洞察、拒绝套话的盘后复盘（300-500字），分三段：\n"
            "1. **盘面情绪与资金主线**\n2. **持仓与自选重点盯防**\n3. **明日交易应对纲领**"
        )
        user_prompt = (
            f"日期：{trade_date}\n指数：{idx_str}\n"
            f"两市成交：{b['total_turnover_yi']} 亿元；涨跌家数：{b['up_count']} 涨 / {b['down_count']} 跌；情绪温度：{b['temperature']}°（{b['temperature_label']}）\n"
            f"领涨行业：{lead_str}\n领跌行业：{lag_str}\n"
            f"我的持仓与自选体检：{watch_str}"
        )
        content, quota_info = _call_metered_text_ai(
            db,
            adapter,
            user=user,
            endpoint="review",
            system_prompt=sys_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            temperature=0.25,
        )
        model_name = adapter.config.model
        source = "ai"
    else:
        content = _rule_market_wrap(rev["overview"])
        model_name = "quant-v2-local"
        source = "quant_rule"
        if user is not None:
            quota_info = auth_service.get_user_ai_quota(db, int(user["id"]))

    stamp = _now_iso(feed)
    if source == "ai":
        _write_ai_cache(db, cache_key, trade_date, model_name, source, content, stamp)
    result = {"model": model_name, "source": source, "content": content, "created_at": stamp, "cached": False}
    if quota_info is not None:
        result["ai_quota"] = quota_info
    return result


_COPILOT_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_stock_snapshot",
            "description": "查询任意 A 股或 ETF 的实时盘口报价、估值财务、160日K线四维评分、支撑/压力/止损点位及最新公告、限售解禁、分红除权事件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "股票代码或中文简称，如 sh.600519、300750 或 宁德时代"},
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_stocks",
            "description": "横向对比 2 至 5 只 A 股/ETF 的实时价格、涨跌幅、PE/PB/ROE、四维量化评分、预估盈亏比与事件风险。",
            "parameters": {
                "type": "object",
                "properties": {
                    "codes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "待对比的股票代码或名称列表（2-5只）",
                    },
                },
                "required": ["codes"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screen_market_stocks",
            "description": "调用多维选股雷达按股票池（hs300/zz500/cyb/kccy/active/watchlist 或行业板块 BKxxxx）与 ROE、PE、市值、换手率、排雷条件实时筛选高分标的。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pool": {"type": "string", "description": "选股池：hs300、zz500、cyb、kccy、active、watchlist 或 sector:BKxxxx"},
                    "industry": {"type": "string", "description": "可选行业关键字过滤，如 半导体、银行"},
                    "min_roe": {"type": "number", "description": "最低 ROE(%)，如 12"},
                    "max_pe": {"type": "number", "description": "最高正动态 PE，如 35"},
                    "exclude_event_risk": {"type": "boolean", "description": "是否自动剔除近期大额解禁与减持雷区"},
                    "limit": {"type": "integer", "description": "返回前 N 只（默认 6，最多 12）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_my_portfolio",
            "description": "读取当前用户的模拟账户现金、持仓盈亏、条件止损覆盖率、历史行为归因（胜率/盈亏比）以及行业集中度与 60 日相关性风险。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_trade_plan_card",
            "description": "仅当用户明确要求制定、保存或落库明日交易计划时调用：生成一张结构化明日交易计划卡片写入复盘计划表（不直接下单买卖）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "股票代码或名称"},
                    "direction": {
                        "type": "string",
                        "enum": ["buy_dip", "buy_breakout", "take_profit", "stop_loss", "watch"],
                        "description": "计划方向：buy_dip(回踩低吸)/buy_breakout(突破追入)/take_profit(冲高止盈)/stop_loss(破位止损)/watch(观察等待)",
                    },
                    "trigger_price": {"type": "number", "description": "计划触发价格（元）"},
                    "stop_price": {"type": "number", "description": "风控止损价格（元）"},
                    "quantity": {"type": "integer", "description": "计划股数（100整数倍，科创板>=200）"},
                    "rationale": {"type": "string", "description": "简明计划逻辑与触发条件"},
                },
                "required": ["code", "direction"],
            },
        },
    },
]


_COPILOT_TOOLS_CHARS = len(json.dumps(_COPILOT_TOOLS, ensure_ascii=False))


def _tool_opt_float(args: dict, key: str) -> float | None:
    val = args.get(key)
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"参数 {key} 须为数字")
    try:
        fv = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 {key} 须为数字") from exc
    if not math.isfinite(fv):
        raise ValueError(f"参数 {key} 须为有限数字")
    return fv


def _tool_opt_int(args: dict, key: str, *, lo: int = 1, hi: int = 100_000_000) -> int | None:
    val = args.get(key)
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"参数 {key} 须为整数")
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError(f"参数 {key} 须为整数")
        iv = int(val)
    elif isinstance(val, int):
        iv = val
    elif isinstance(val, str) and val.strip().lstrip("-").isdigit():
        iv = int(val.strip())
    else:
        raise ValueError(f"参数 {key} 须为整数")
    if not (lo <= iv <= hi):
        raise ValueError(f"参数 {key} 须在 {lo}–{hi} 之间")
    return iv


def _tool_bool(args: dict, key: str, *, default: bool = True) -> bool:
    if key not in args or args[key] is None:
        return default
    val = args[key]
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
    raise ValueError(f"参数 {key} 须为布尔值")


def _resolve_code_or_query(raw: str, feed: market_feed.MarketFeed) -> str:
    txt = str(raw or "").strip()
    if not txt:
        raise ValueError("股票代码不能为空")
    try:
        return market_feed.normalize_symbol(txt)
    except ValueError:
        hits = feed.search_stocks(txt, limit=3)
        if hits:
            return str(hits[0]["code"])
        raise ValueError(f"未找到匹配的 A 股代码：{txt}")


def _execute_copilot_tool(
    db,
    name: str,
    args: dict,
    *,
    mode: str,
    feed: market_feed.MarketFeed,
    created_plans: list[dict],
) -> tuple[dict, str]:
    """执行 AI 投研副驾工具调用并返回 (结构化 JSON 结果, 简短工具轨迹说明)。"""
    if not isinstance(args, dict):
        args = {}
    try:
        if name == "get_stock_snapshot":
            raw_c = args.get("code")
            if not isinstance(raw_c, str) or not raw_c.strip():
                raise ValueError("请提供有效的股票代码或简称")
            canon = _resolve_code_or_query(raw_c, feed)
            ws = inspect_stock_workspace(db, canon, period="day", mode=mode, feed=feed)
            d = ws["detail"]
            sc = ws["score"]
            ev = ws.get("events") or {}
            res = {
                "code": d["code"],
                "name": d["name"],
                "industry": d.get("industry"),
                "price": d["price"],
                "pct_change": d["pct_change"],
                "turnover_rate": d.get("turnover_rate"),
                "volume_ratio": d.get("volume_ratio"),
                "pe_dynamic": d.get("pe_dynamic"),
                "pb": d.get("pb"),
                "roe": d.get("roe"),
                "total_mv_yi": d.get("total_mv_yi"),
                "total_score": sc["total_score"],
                "rating_label": sc["rating_label"],
                "dimensions": sc["dimensions"],
                "levels": sc["levels"],
                "highlights": sc["highlights"][:3],
                "risks": sc["risks"][:3],
                "risk_flags": ev.get("risk_flags", []),
                "latest_announcements": [
                    {"date": a["date"], "category": a["category"], "title": a["title"]}
                    for a in (ev.get("announcements") or [])[:4]
                ],
                "upcoming_unlocks": (ev.get("unlocks") or [])[:2],
                "corporate_actions": (ev.get("corporate_actions") or [])[:2],
                "user_position": ws["position"],
            }
            return res, f"查盘口与事件：{d['name']}({d['code']}) · {sc['total_score']}分"

        if name == "compare_stocks":
            raw_list = args.get("codes")
            if not isinstance(raw_list, list) or len(raw_list) < 2:
                return {"error": "请提供至少 2 只股票进行对比"}, "多股横向对比（参数不足）"
            items = []
            names_seen = []
            for raw_c in raw_list[:5]:
                if not isinstance(raw_c, str) or not raw_c.strip():
                    raise ValueError("对比列表包含无效股票标识")
                canon = _resolve_code_or_query(raw_c, feed)
                ws = inspect_stock_workspace(db, canon, period="day", mode=mode, feed=feed)
                d = ws["detail"]
                sc = ws["score"]
                ev = ws.get("events") or {}
                names_seen.append(d["name"])
                items.append(
                    {
                        "code": d["code"],
                        "name": d["name"],
                        "industry": d.get("industry"),
                        "price": d["price"],
                        "pct_change": d["pct_change"],
                        "pe_dynamic": d.get("pe_dynamic"),
                        "pb": d.get("pb"),
                        "roe": d.get("roe"),
                        "total_score": sc["total_score"],
                        "rating_label": sc["rating_label"],
                        "dimensions": sc["dimensions"],
                        "levels": sc["levels"],
                        "risk_flags": ev.get("risk_flags", []),
                    }
                )
            items.sort(key=lambda x: x["total_score"], reverse=True)
            return {"mode": mode, "items": items}, f"多股横向 PK：{' vs '.join(names_seen)}"

        if name == "screen_market_stocks":
            raw_pool = str(args.get("pool") or "hs300").strip()
            lim_opt = _tool_opt_int(args, "limit", lo=1, hi=50)
            lim = max(1, min(12, lim_opt if lim_opt is not None else 6))
            min_roe = _tool_opt_float(args, "min_roe")
            max_pe = _tool_opt_float(args, "max_pe")
            ind = str(args.get("industry") or "").strip()
            excl_ev = _tool_bool(args, "exclude_event_risk", default=True)
            sc_res = screen_pool(
                db,
                pool=raw_pool,
                mode=mode,
                industry=ind,
                min_roe=min_roe,
                max_pe=max_pe,
                exclude_st=True,
                exclude_event_risk=excl_ev,
                limit=lim,
                feed=feed,
            )
            picks = [
                {
                    "code": r["code"],
                    "name": r["name"],
                    "industry": r["industry"],
                    "price": r["price"],
                    "pct_change": r["pct_change"],
                    "total_score": r["total_score"],
                    "rating_label": r["rating_label"],
                    "pe_dynamic": r["pe_dynamic"],
                    "roe": r["roe"],
                    "levels": r["levels"],
                }
                for r in sc_res["rows"]
            ]
            return {
                "pool_label": sc_res["pool_label"],
                "matched_count": sc_res["matched_count"],
                "top_candidates": picks,
            }, f"选股雷达扫描：{sc_res['pool_label']}（命中 {sc_res['matched_count']} 只）"

        if name == "analyze_my_portfolio":
            acc = get_account_overview(db, feed=feed)
            ana = get_trading_analytics(db, feed=feed)
            return {
                "summary": acc["summary"],
                "positions": acc["positions"][:12],
                "active_conditional_orders": [
                    c for c in acc["conditional_orders"] if c["status"] in ("active", "waiting_parent")
                ][:12],
                "attribution": ana["attribution"],
                "discipline": ana["discipline"],
                "portfolio_risk": ana["portfolio_risk"],
            }, f"诊断个人组合：持仓 {acc['summary']['position_count']} 只 · 仓位 {acc['summary']['position_ratio_pct']}%"

        if name == "create_trade_plan_card":
            if len(created_plans) >= 3:
                return {"error": "单轮对话最多创建 3 张计划卡"}, "计划卡上限保护"
            raw_c = args.get("code")
            if not isinstance(raw_c, str) or not raw_c.strip():
                raise ValueError("请提供有效的股票代码或简称")
            canon = _resolve_code_or_query(raw_c, feed)
            direction = str(args.get("direction") or "watch").strip()
            if direction not in PLAN_DIRECTIONS:
                raise ValueError(f"不支持的计划方向：{direction}")
            ws_p = inspect_stock_workspace(db, canon, period="day", mode=mode, include_events=False, feed=feed)
            lv_p = ws_p["score"]["levels"]
            trig_p = _tool_opt_float(args, "trigger_price")
            stop_p = _tool_opt_float(args, "stop_price")
            qty_p = _tool_opt_int(args, "quantity", lo=1, hi=100_000_000)
            if trig_p is None and direction == "buy_dip":
                trig_p = lv_p["support_price"]
            elif trig_p is None and direction in ("buy_breakout", "take_profit"):
                trig_p = lv_p["resistance_price"]
            elif trig_p is None and direction == "stop_loss":
                trig_p = lv_p["stop_loss_price"]
            if stop_p is None and direction in ("buy_dip", "buy_breakout"):
                cand_stop = lv_p["stop_loss_price"]
                if cand_stop is not None and (trig_p is None or float(cand_stop) < float(trig_p)):
                    stop_p = cand_stop
            saved = save_trade_plan(
                db,
                {
                    "code": canon,
                    "direction": direction,
                    "trigger_price": trig_p,
                    "stop_price": stop_p,
                    "quantity": qty_p,
                    "rationale": str(args.get("rationale") or f"AI 投研副驾协同生成 · {ws_p['score']['rating_label']}")[:220],
                },
                feed=feed,
            )
            plan_card = next((p for p in saved["review"]["plans"] if p["id"] == saved["plan_id"]), None)
            if plan_card is not None:
                created_plans.append(plan_card)
            return {"ok": True, "plan": plan_card}, f"生成明日计划卡：{ws_p['detail']['name']} · {PLAN_DIRECTIONS[direction]['label']}"

        return {"error": f"未知工具：{name}"}, f"忽略未知工具 {name}"
    except (ValueError, TypeError, OverflowError, KeyError, market_feed.MarketDataError) as exc:
        return {"error": str(exc)}, f"工具 {name} 提示：{exc}"


def _format_tool_budget_fallback(traces: list[str], payload_notes: list[str]) -> str:
    head = "已完成工具数据查询（当前轮次达到单次推理预算上限，直接汇总已采集的实时结构化结果）："
    trace_txt = "\n".join(f"- {t}" for t in traces[:8])
    raw_tail = "\n".join(payload_notes[-2:])[:1200]
    return f"{head}\n{trace_txt}" + (f"\n\n数据摘要：\n{raw_tail}" if raw_tail else "")


def chat_stock_ai(
    db,
    payload: dict,
    *,
    user: dict | None = None,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """跨工作台 Tool-Calling AI 投研副驾：原生支持实时查盘口公告、多股横向 PK、条件选股、诊断个人持仓风险及一键生成明日交易计划卡。"""
    if not isinstance(payload, dict):
        raise ValueError("提问参数须为 JSON 对象")
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    q_raw = payload.get("question")
    if not isinstance(q_raw, str) or not q_raw.strip():
        raise ValueError("请输入你想咨询的问题")
    question = q_raw.strip()
    if len(question) > 600:
        raise ValueError("单次提问请控制在 600 字以内")

    raw_code = str(payload.get("code") or "sh.688256")
    mode = str(payload.get("mode") or "swing")
    if mode not in quant_v2.MODES:
        mode = "swing"
    ws = inspect_stock_workspace(db, raw_code, period="day", mode=mode, feed=feed)
    detail = ws["detail"]
    score = ws["score"]
    lv = score["levels"]
    events = ws.get("events") or {}

    history_in = payload.get("history")
    clean_history = (
        llm_provider.sanitize_chat_history(history_in[-12:], max_turns=6, max_chars=1200)
        if isinstance(history_in, list)
        else []
    )

    adapter = _active_llm_adapter(db)
    tool_traces: list[str] = []
    tool_payload_notes: list[str] = []
    created_plans: list[dict] = []

    if adapter is not None:
        ev_brief = "；".join(events.get("risk_flags") or []) or "无明显近期解禁/减持雷区"
        sys_prompt = (
            "你是观市 2.1 跨工作台 AI 投研副驾，拥有实时查询全 A 股盘口/K线评分/公告解禁、多股横向对比、多维选股雷达、诊断用户模拟持仓相关性风险，以及为用户生成结构化明日交易计划卡的工具权限。\n"
            "工作准则：\n"
            "1. 当用户询问非当前股票、对比多只股票、筛选行业/高ROE低PE标的、诊断自己的持仓/仓位/相关性风险，或要求生成/落库明日交易计划时，必须主动调用对应工具拿真实数据，严禁凭记忆瞎编股价或财务数字。\n"
            "2. 仅在用户明确表达“制定计划/保存计划/写张明日计划卡”时调用 `create_trade_plan_card`；本工具只写计划卡不直接代客下单。\n"
            "3. 回答保持干练、有理有据，直接给出具体价位（支撑/压力/止损）与风险边界参考。\n"
            f"当前页面焦点标的：{detail['name']}（{detail['code']}，{detail['industry']}）现价 {detail['price']} 元（{detail['pct_change']}%），"
            f"动态PE={detail['pe_dynamic']}，PB={detail['pb']}，ROE={detail['roe']}%，事件扫描：{ev_brief}。\n"
            f"{score['mode_label']}评分：{score['total_score']}/100（{score['rating_label']}），"
            f"介入区间 {lv['entry_low']}–{lv['entry_high']} / 支撑 {lv['support_price']} / 压力 {lv['resistance_price']} / 止损 {lv['stop_loss_price']} 元。"
        )
        recorded_steps: list[llm_provider.UsageStats] = []

        def _run_tool_loop(budget_usd: float | None = None) -> str:
            session = adapter.start_session(sys_prompt, question, _COPILOT_TOOLS, history=clean_history)
            for round_idx in range(3):
                if round_idx > 0 and budget_usd is not None and recorded_steps:
                    spent_now = llm_provider.estimate_steps_cost_usd(
                        adapter.config.type, adapter.config.model, recorded_steps
                    )
                    if spent_now >= budget_usd - 1e-6:
                        return session.last_text or _format_tool_budget_fallback(tool_traces, tool_payload_notes)
                try:
                    calls = session.step()
                finally:
                    recorded_steps[:] = list(session.step_usages)
                if not calls:
                    if session.last_text:
                        return session.last_text
                    break
                round_results: list[tuple[llm_provider.ToolCall, dict]] = []
                for idx, tc in enumerate(calls):
                    if idx >= 4:
                        round_results.append(
                            (
                                tc,
                                {"error": "单轮最多并行执行 4 次工具调用，请先基于前 4 项工具结果继续推理或分轮查询"},
                            )
                        )
                        continue
                    res_obj, trace_lbl = _execute_copilot_tool(
                        db,
                        tc.name,
                        tc.arguments,
                        mode=mode,
                        feed=feed,
                        created_plans=created_plans,
                    )
                    tool_traces.append(trace_lbl)
                    tool_payload_notes.append(
                        f"[{tc.name}] {json.dumps(res_obj, ensure_ascii=False)[:1400]}"
                    )
                    round_results.append((tc, res_obj))
                session.add_tool_results(round_results)

            if budget_usd is not None and recorded_steps:
                spent_now = llm_provider.estimate_steps_cost_usd(
                    adapter.config.type, adapter.config.model, recorded_steps
                )
                if spent_now >= budget_usd - 1e-6:
                    return session.last_text or _format_tool_budget_fallback(tool_traces, tool_payload_notes)

            # 若 3 轮工具调用后仍未产出最终文本，附上真实工具结构化返回数据做一次收口生成
            payload_block = "\n".join(tool_payload_notes[-8:])
            synth_msgs = [
                *clean_history,
                {
                    "role": "user",
                    "content": (
                        f"{question}\n\n"
                        f"【已执行工具与真实返回数据】\n{payload_block}\n\n"
                        "请严格基于上述真实工具返回数据给出简洁明确的最终结论，禁止编造未出现的数值。"
                    ),
                },
            ]
            try:
                final_txt, extra_usage = adapter.generate_text_with_usage(sys_prompt, synth_msgs, temperature=0.25)
                recorded_steps.append(extra_usage)
            except llm_provider.ProviderError as exc_final:
                if exc_final.usage is not None and exc_final.usage.total_tokens > 0:
                    recorded_steps.append(exc_final.usage)
                raise
            return final_txt

        quota_info: dict | None = None
        if user is None:
            answer = _run_tool_loop()
        else:
            uid = int(user["id"])
            metered = llm_provider.is_metered_provider(adapter.config.type)
            in_chars = len(sys_prompt) + len(question) + sum(len(m["content"]) for m in clean_history)
            max_out_tok = (
                8192
                if (adapter.config.type == "gemini" and adapter.config.effective_thinking_level())
                else 4096
            )
            reserve_usd = llm_provider.estimate_max_call_cost_usd(
                adapter.config,
                input_chars=in_chars,
                max_output_tokens=max_out_tok,
                max_turns=4,
                tool_schema_chars=_COPILOT_TOOLS_CHARS,
            )
            with auth_service.ai_quota_guard(db, uid, metered=metered, reserve_usd=reserve_usd) as quota_lease:
                try:
                    answer = _run_tool_loop(quota_lease.reserved_usd if metered else None)
                except BaseException:
                    if metered and recorded_steps:
                        agg_err = llm_provider.UsageStats()
                        for st_u in recorded_steps:
                            agg_err = agg_err + st_u
                        if agg_err.total_tokens > 0:
                            err_cost = llm_provider.estimate_steps_cost_usd(
                                adapter.config.type, adapter.config.model, recorded_steps
                            )
                            quota_lease.record_usage(
                                provider_type=adapter.config.type,
                                model=adapter.config.model,
                                endpoint="chat_copilot",
                                prompt_tokens=agg_err.prompt_tokens,
                                output_tokens=agg_err.output_tokens,
                                thought_tokens=agg_err.thought_tokens,
                                cached_tokens=agg_err.cached_tokens,
                                cost_usd=err_cost,
                            )
                    raise
                if metered:
                    agg_ok = llm_provider.UsageStats()
                    for st_u in recorded_steps:
                        agg_ok = agg_ok + st_u
                    cost_usd = llm_provider.estimate_steps_cost_usd(
                        adapter.config.type, adapter.config.model, recorded_steps
                    )
                    quota_info = quota_lease.record_usage(
                        provider_type=adapter.config.type,
                        model=adapter.config.model,
                        endpoint="chat_copilot",
                        prompt_tokens=agg_ok.prompt_tokens,
                        output_tokens=agg_ok.output_tokens,
                        thought_tokens=agg_ok.thought_tokens,
                        cached_tokens=agg_ok.cached_tokens,
                        cost_usd=cost_usd,
                    )
                else:
                    quota_info = auth_service.get_user_ai_quota(db, uid)

        result = {
            "answer": answer,
            "model": adapter.config.model,
            "source": "ai",
            "tool_traces": tool_traces,
            "created_plans": created_plans,
        }
        if quota_info is not None:
            result["ai_quota"] = quota_info
        return result

    # 未配置外部大模型时的增强型本地量化副驾（同样支持持仓诊断、多股对比、选股与计划卡生成！）
    q_low = question.lower()
    mentioned_codes: list[str] = []
    for m in _IMPORT_SYM_RE.finditer(question):
        raw_s = f"{m.group(1)}.{m.group(2)}" if m.group(1) else m.group(2)
        try:
            c_norm = market_feed.normalize_symbol(raw_s)
            if c_norm not in mentioned_codes:
                mentioned_codes.append(c_norm)
        except ValueError:
            pass

    if any(k in question for k in ("我的持仓", "我的仓位", "组合风险", "相关性", "行为归因")):
        p_data, trace = _execute_copilot_tool(db, "analyze_my_portfolio", {}, mode=mode, feed=feed, created_plans=created_plans)
        tool_traces.append(trace)
        if "error" in p_data:
            answer = f"组合诊断未能完成：{p_data['error']}"
        else:
            s_acc = p_data["summary"]
            pr = p_data["portfolio_risk"]
            att = p_data["attribution"]
            warns = "；".join(pr["risk_warnings"]) if pr["risk_warnings"] else "行业分散度与止损保护良好"
            wr_txt = f"{att['win_rate_pct']}%" if att["win_rate_pct"] is not None else "暂无已平仓样本"
            answer = (
                f"基于本地组合风控引擎对你的模拟账户实时体检：\n"
                f"- **资金与仓位**：总资产 **{s_acc['total_assets']:,.2f} 元**（总收益 **{s_acc['total_return_pct']:+.2f}%**），持仓 **{s_acc['position_count']} 只**（仓位 **{s_acc['position_ratio_pct']}%**），活跃条件保护单 **{s_acc.get('conditional_active_count', 0)} 笔**\n"
                f"- **历史交易归因**：已结清 **{att['closed_trades']} 笔**，胜率 **{wr_txt}**，累计已实现盈亏 **{att['total_realized_pnl']:+,.2f} 元**\n"
                f"- **风险与相关性提示**：{warns}"
            )
    elif len(mentioned_codes) >= 2 or ("对比" in question and len(mentioned_codes) == 1):
        cmp_list = mentioned_codes if len(mentioned_codes) >= 2 else [detail["code"], mentioned_codes[0]]
        c_data, trace = _execute_copilot_tool(db, "compare_stocks", {"codes": cmp_list}, mode=mode, feed=feed, created_plans=created_plans)
        tool_traces.append(trace)
        if "error" in c_data:
            answer = f"横向对比未能完成：{c_data['error']}"
        else:
            lines = [
                f"- **{it['name']}（{it['code']}）**：现价 {it['price']} 元（{(float(it['pct_change']) if it.get('pct_change') is not None else 0.0):+.2f}%），总分 **{it['total_score']} 分 · {it['rating_label']}**，PE={it['pe_dynamic']} / ROE={it['roe']}%，支撑 {it['levels']['support_price']} / 止损 {it['levels']['stop_loss_price']} 元"
                for it in c_data.get("items", [])
            ]
            answer = f"基于本地四维量化引擎的实时横向 PK（{score['mode_label']}）：\n" + "\n".join(lines)
    elif any(k in question for k in ("生成计划", "制定计划", "保存计划", "明日计划卡")):
        target_c = mentioned_codes[0] if mentioned_codes else detail["code"]
        dir_pick = "buy_breakout" if "突破" in question else ("stop_loss" if "止损" in question else ("take_profit" if "止盈" in question else "buy_dip"))
        p_res, trace = _execute_copilot_tool(
            db,
            "create_trade_plan_card",
            {"code": target_c, "direction": dir_pick},
            mode=mode,
            feed=feed,
            created_plans=created_plans,
        )
        tool_traces.append(trace)
        if "error" in p_res:
            answer = f"明日交易计划卡未能生成：{p_res['error']}"
        else:
            pl = p_res.get("plan") or {}
            answer = (
                f"已为你生成并落库明日交易计划卡：\n"
                f"- **标的与策略**：**{pl.get('name', detail['name'])}（{pl.get('code', target_c)}）** · **{pl.get('direction_label', '')}**\n"
                f"- **计划点位**：触发价 **{pl.get('trigger_price')} 元** / 止损保护价 **{pl.get('stop_price')} 元**\n"
                f"- 可前往「每日复盘」一键转为挂单或 OCO 双边保护条件单。"
            )
    elif any(k in q_low for k in ("选股", "筛选", "推荐几只")):
        s_res, trace = _execute_copilot_tool(db, "screen_market_stocks", {"pool": "hs300", "limit": 5}, mode=mode, feed=feed, created_plans=created_plans)
        tool_traces.append(trace)
        if "error" in s_res:
            answer = f"选股扫描未能完成：{s_res['error']}"
        else:
            lines = [
                f"- **{it['name']}（{it['code']}）**：**{it['total_score']} 分 · {it['rating_label']}**，现价 {it['price']} 元（{(float(it['pct_change']) if it.get('pct_change') is not None else 0.0):+.2f}%），ROE={it['roe']}%"
                for it in s_res.get("top_candidates", [])
            ]
            answer = f"已在 **{s_res.get('pool_label', '沪深300')}** 扫描并剔除风险标的，当前排名前列候选：\n" + "\n".join(lines)
    else:
        ev_note = f"\n- **事件与排雷**：{'；'.join(events['risk_flags'])}" if events.get("risk_flags") else ""
        answer = (
            f"基于本地量化引擎对 **{detail['name']}（{detail['code']}）** 的实时测算：\n"
            f"- **{score['mode_label']}评级**：**{score['total_score']} 分 · {score['rating_label']}**（趋势 {score['dimensions']['trend']} / 量价 {score['dimensions']['volume']} / 动量 {score['dimensions']['momentum']} / 基本面 {score['dimensions']['fundamental']}）\n"
            f"- **参考点位**：关注区间 **{lv['entry_low']}–{lv['entry_high']} 元**，上方压力 **{lv['resistance_price']} 元**，破位止损 **{lv['stop_loss_price']} 元**（盈亏比 {lv['risk_reward']}）\n"
            f"- **核心依据**：{'；'.join(score['highlights'])}{ev_note}"
        )

    result = {
        "answer": answer,
        "model": "quant-v2-local",
        "source": "quant_rule",
        "tool_traces": tool_traces,
        "created_plans": created_plans,
    }
    if user is not None:
        result["ai_quota"] = auth_service.get_user_ai_quota(db, int(user["id"]))
    return result
