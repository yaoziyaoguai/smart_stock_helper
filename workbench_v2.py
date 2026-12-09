"""观市 2.0 个人工作台核心业务：自选体检、四维选股池、7×24 仿真实券商模拟盘、每日复盘计划与混合 AI 诊断。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
import math
import os
from pathlib import Path
import threading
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

_V2_SCHEMA_LOCK = threading.Lock()
_V2_SCHEMA_READY: set[tuple] = set()
_BENCH_META_LOCK = threading.Lock()
_BENCH_PREV_DAY: dict[str, str] = {}
_EXEC = ThreadPoolExecutor(max_workers=24, thread_name_prefix="guanshi-v2")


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
    """生成 PostgreSQL（带 schema 前缀）或 SQLite 兼容的 2.0 个人业务表 DDL。"""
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
    )


def ensure_v2_schema(db, *, feed: market_feed.MarketFeed | None = None) -> None:
    """幂等确保当前连接可见的个人 v2 表结构及初始 100 万账户与默认观察标的已就绪。"""
    cache_key = _v2_schema_cache_key(db)
    if cache_key is not None:
        with _V2_SCHEMA_LOCK:
            if cache_key in _V2_SCHEMA_READY:
                return
    is_pg = db_backend.is_postgres_conn(db)
    if (
        not db_backend.has_table(db, "v2_account", current_schema_only=True)
        or not db_backend.has_table(db, "v2_ai_cache", current_schema_only=True)
        or not db_backend.has_table(db, "v2_quant_bots", current_schema_only=True)
        or not db_backend.has_table(db, "v2_quant_nav", current_schema_only=True)
    ):
        with db_backend.transaction(db):
            for sql in v2_personal_ddl("", pg=is_pg):
                db.execute(sql)
    else:
        with db_backend.transaction(db):
            db.execute("CREATE INDEX IF NOT EXISTS idx_v2_quant_orders_bot_id ON v2_quant_orders(bot_id, id DESC)")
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
        return round(commission, 2)
    transfer = round(amount * 0.00001, 2) if code.startswith(("sh.", "bj.")) else 0.0
    stamp_tax = round(amount * 0.0005, 2) if side == "sell" else 0.0
    return round(commission + transfer + stamp_tax, 2)


def validate_order_quantity(code: str, side: str, quantity: int, *, sellable_qty: int = 0) -> None:
    if type(quantity) is not int or quantity <= 0:
        raise ValueError("委托股数须为正整数")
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


def _execute_fill(
    db,
    *,
    order_row,
    fill_price: float,
    trade_date: str,
    settled_at: str,
    note_msg: str,
) -> None:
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
            db.execute("UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1", (available_with_frozen, settled_at))
            return

        new_cash = max(0.0, round(available_with_frozen - total_cost, 2))
        db.execute("UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1", (new_cash, settled_at))

        pos = db.execute(
            f"SELECT quantity, locked_today_qty, locked_date, avg_cost FROM v2_positions WHERE code = ?{lock_clause}",
            (code,),
        ).fetchone()
        if pos is None:
            new_avg = round(total_cost / qty, 4)
            db.execute(
                """
                INSERT INTO v2_positions(code, name, quantity, locked_today_qty, locked_date, avg_cost, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (code, name, qty, qty, trade_date, new_avg, settled_at),
            )
        else:
            old_qty = int(pos["quantity"])
            old_locked = int(pos["locked_today_qty"]) if str(pos["locked_date"]) == trade_date else 0
            old_cost = float(pos["avg_cost"])
            merged_qty = old_qty + qty
            merged_avg = round((old_cost * old_qty + total_cost) / merged_qty, 4)
            db.execute(
                """
                UPDATE v2_positions
                SET name = ?, quantity = ?, locked_today_qty = ?, locked_date = ?, avg_cost = ?, updated_at = ?
                WHERE code = ?
                """,
                (name, merged_qty, old_locked + qty, trade_date, merged_avg, settled_at, code),
            )
        db.execute(
            """
            UPDATE v2_orders
            SET status = 'filled', frozen_cash = 0.0, filled_price = ?, filled_amount = ?, fee = ?, settled_at = ?, note = ?
            WHERE id = ? AND status = 'pending'
            """,
            (exec_p, amount, fee, settled_at, note_msg, oid),
        )
    else:
        pos = db.execute(
            f"SELECT quantity, locked_today_qty, locked_date, avg_cost FROM v2_positions WHERE code = ?{lock_clause}",
            (code,),
        ).fetchone()
        if pos is None or int(pos["quantity"]) < qty:
            db.execute(
                "UPDATE v2_orders SET status = 'rejected', settled_at = ?, note = '持仓不足，委托已失效' WHERE id = ? AND status = 'pending'",
                (settled_at, oid),
            )
            return
        old_qty = int(pos["quantity"])
        avg_cost = float(pos["avg_cost"])
        net_proceeds = round(amount - fee, 2)
        realized = round(net_proceeds - avg_cost * qty, 2)
        new_cash = round(cash + net_proceeds, 2)
        db.execute("UPDATE v2_account SET cash = ?, updated_at = ? WHERE id = 1", (new_cash, settled_at))
        rem_qty = old_qty - qty
        if rem_qty <= 0:
            db.execute("DELETE FROM v2_positions WHERE code = ?", (code,))
        else:
            locked = min(rem_qty, int(pos["locked_today_qty"]) if str(pos["locked_date"]) == trade_date else 0)
            db.execute(
                "UPDATE v2_positions SET quantity = ?, locked_today_qty = ?, updated_at = ? WHERE code = ?",
                (rem_qty, locked, settled_at, code),
            )
        db.execute(
            """
            UPDATE v2_orders
            SET status = 'filled', filled_price = ?, filled_amount = ?, fee = ?, realized_pnl = ?, settled_at = ?, note = ?
            WHERE id = ? AND status = 'pending'
            """,
            (exec_p, amount, fee, realized, settled_at, note_msg, oid),
        )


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
) -> int:
    if not pending or not quotes:
        return 0
    any_quote = next(iter(quotes.values()))
    sess = market_feed.session_info(feed._now(), latest_trade_date=any_quote["trade_date"])
    filled_count = 0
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
                _execute_fill(
                    db,
                    order_row=row,
                    fill_price=fill_price,
                    trade_date=fill_day,
                    settled_at=stamp,
                    note_msg=reason,
                )
                if fill_day < any_quote["trade_date"]:
                    _unlock_t1_shares(db, any_quote["trade_date"])
                filled_count += 1
    return filled_count


def match_pending_orders(
    db,
    feed: market_feed.MarketFeed | None = None,
    *,
    prefetched_quotes: dict[str, dict] | None = None,
) -> int:
    """自动扫描并撮合已满足行情条件的挂单（支持盘中实时触价与跨交易日开盘/盘中撮合）。"""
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
    return _match_pending_rows(db, pending, quotes, feed=feed)


def _parallel_day_charts(
    codes: list[str],
    *,
    feed: market_feed.MarketFeed,
    allow_fetch: bool = True,
    prefetched: dict[str, dict] | None = None,
) -> dict[str, list[dict]]:
    """并发读取/复用多只股票的 160 日前复权日K序列，供自选列表与盘后体检复用统一四维打分。"""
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

    futs = {c: _EXEC.submit(_one, c) for c in missing[:25]}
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
    """汇总 7×24 仿真实券商模拟账户：自动撮合待定挂单、重估持仓市值、更新净值与沪深300对比曲线。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)

    pending_rows = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id ASC").fetchall()
    pos_rows = db.execute("SELECT * FROM v2_positions ORDER BY updated_at DESC").fetchall()
    eq_rows = db.execute(
        "SELECT day, total_assets, cash, market_value, nav, benchmark_close, benchmark_nav FROM v2_equity_curve ORDER BY day ASC LIMIT 120"
    ).fetchall()
    known_bench_days = {str(r["day"]) for r in eq_rows if r["benchmark_close"] is not None}

    needed_quote_codes = sorted(
        {*(str(r["code"]) for r in pending_rows), *(str(r["code"]) for r in pos_rows)}
    )
    need_quotes = prefetched_quotes is None and bool(needed_quote_codes)
    need_overview = overview_meta is None
    need_bench_upfront = prefetched_bench_bars is None and not known_bench_days

    task_count = int(need_quotes) + int(need_overview) + int(need_bench_upfront)
    quotes: dict[str, dict] = dict(prefetched_quotes) if prefetched_quotes is not None else {}
    b_bars: list[dict] | None = prefetched_bench_bars

    if task_count >= 2:
        f_q = _EXEC.submit(feed.batch_quotes, needed_quote_codes) if need_quotes else None
        f_ov = _EXEC.submit(feed.market_overview) if need_overview else None
        f_b = _EXEC.submit(feed.benchmark_bars, 60) if need_bench_upfront else None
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

    if pending_rows and quotes:
        _match_pending_rows(
            db,
            pending_rows,
            {c: quotes[c] for c in {str(r["code"]) for r in pending_rows} if c in quotes},
            feed=feed,
        )

    # 网络 I/O 后在同一事务内紧邻重读现金、待撮合挂单与持仓，彻底消除并发下单 TOCTOU 导致的冻结资金蒸发与脏净值写入。
    with db_backend.transaction(db):
        acc = db.execute("SELECT initial_cash, cash, created_at FROM v2_account WHERE id = 1").fetchone()
        pending_orders = db.execute("SELECT * FROM v2_orders WHERE status = 'pending' ORDER BY id DESC").fetchall()
        pos_rows = db.execute("SELECT * FROM v2_positions ORDER BY updated_at DESC").fetchall()
        order_rows = db.execute("SELECT * FROM v2_orders ORDER BY id DESC LIMIT 60").fetchall()
    initial_cash = float(acc["initial_cash"])
    available_cash = round(float(acc["cash"]), 2)

    frozen_cash = round(sum(float(r["frozen_cash"]) for r in pending_orders if str(r["side"]) == "buy"), 2)
    pending_sell_by_code: dict[str, int] = {}
    for r in pending_orders:
        if str(r["side"]) == "sell":
            c = str(r["code"])
            pending_sell_by_code[c] = pending_sell_by_code.get(c, 0) + int(r["quantity"])

    if overview_meta is not None:
        trade_date = overview_meta["trade_date"]
        sess = overview_meta["session"]
    else:
        sess = market_feed.session_info(feed._now())
        trade_date = sess["today"]

    if any(int(r["locked_today_qty"]) > 0 and str(r["locked_date"]) < trade_date for r in pos_rows):
        with db_backend.transaction(db):
            _unlock_t1_shares(db, trade_date)
        pos_rows = db.execute("SELECT * FROM v2_positions ORDER BY updated_at DESC").fetchall()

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

        market_value += mv
        unrealized_pnl += pnl
        today_pnl += item_today_pnl
        positions.append(
            {
                "code": code,
                "name": q["name"] if q is not None else str(r["name"]),
                "board": market_feed.board_name(code),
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
                # 建户首日持久化上一交易日基准原点（benchmark_nav=1.0），既展示首日沪深300真实涨跌幅，
                # 又保证次日起基准锚点恒定不回溯漂移。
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
        },
        "positions": positions,
        "pending_orders": formatted_pending,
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
        if not math.isfinite(lp_f) or lp_f <= 0:
            raise ValueError("限价单价格须大于 0")
        limit_price = round(lp_f, px_dec)
        if sess["is_trading_hours"]:
            if detail["limit_up"] is not None and limit_price > float(detail["limit_up"]) + px_eps:
                raise ValueError(f"委托价超过当日涨停价 {detail['limit_up']:{px_fmt}} 元")
            if detail["limit_down"] is not None and limit_price < float(detail["limit_down"]) - px_eps:
                raise ValueError(f"委托价低于当日跌停价 {detail['limit_down']:{px_fmt}} 元")

    stamp = _now_iso(feed)
    user_note = str(payload.get("note") or "").strip()[:120]
    risk_hint = None

    lock_clause = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    with db_backend.transaction(db):
        _unlock_t1_shares(db, trade_date)
        acc = db.execute(f"SELECT initial_cash, cash FROM v2_account WHERE id = 1{lock_clause}").fetchone()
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
            _execute_fill(
                db,
                order_row=inserted,
                fill_price=immediate_fill_price,
                trade_date=trade_date,
                settled_at=stamp,
                note_msg=fill_note,
            )

        if side == "buy":
            total_pos_val = (held_qty + quantity) * float(live_price)
            initial_c = float(acc["initial_cash"])
            if initial_c > 0 and total_pos_val / initial_c > 0.30:
                pct_est = total_pos_val / initial_c * 100.0
                risk_hint = f"仓位温和提醒：本笔委托后 {detail['name']} 预计约占初始本金 {pct_est:.1f}%（超过 30%），请注意单票波动风险。"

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
    with db_backend.transaction(db):
        db.execute("DELETE FROM v2_positions")
        db.execute("DELETE FROM v2_orders")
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


SCREENER_SORT_FIELDS = frozenset({"total_score", "price", "pct_change", "chg_5d", "chg_60d"})
SCREENER_SORT_DIRS = frozenset({"desc", "asc"})


def _screener_sort_key(row: dict, sort_by: str, sort_dir: str) -> tuple:
    raw = row[sort_by]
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
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """运行 0-100 多维量化选股雷达，按指定指标全池排序并支持关键字过滤与分页（预计算小写检索索引）。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    if mode not in quant_v2.MODES:
        raise ValueError("评分模式须为 swing 或 trend")
    if sort_by not in SCREENER_SORT_FIELDS:
        raise ValueError(f"不支持的排序字段：{sort_by}")
    if sort_dir not in SCREENER_SORT_DIRS:
        raise ValueError("排序方向须为 desc 或 asc")
    safe_limit = max(1, min(500, int(limit)))
    safe_offset = max(0, int(offset))
    q_norm = q.strip().lower()
    watch_codes = [
        str(r["code"]) for r in db.execute("SELECT code FROM v2_watchlist ORDER BY sort_order ASC").fetchall()
    ]
    watch_set = set(watch_codes)
    raw_items = feed.pool_snapshot(pool, watch_codes=watch_codes)

    can_cache = pool != "watchlist" and len(raw_items) > 0
    is_real_feed = type(feed) is market_feed.MarketFeed
    cache_key = (id(feed), pool, mode)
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
        filtered = list(cached_scored) if (sort_by, sort_dir) != ("total_score", "desc") else cached_scored
    elif not q_norm:
        filtered = [s for s in cached_scored if s["rating"] == rating_filter]
    elif rating_filter == "all":
        filtered = [s for s, hay in search_pairs if q_norm in hay]
    else:
        filtered = [s for s, hay in search_pairs if s["rating"] == rating_filter and q_norm in hay]

    if (sort_by, sort_dir) != ("total_score", "desc"):
        filtered.sort(key=lambda row: _screener_sort_key(row, sort_by, sort_dir))

    matched_count = len(filtered)
    sliced = filtered[safe_offset : safe_offset + safe_limit]
    rows = [
        {
            **s,
            "dimensions": dict(s["dimensions"]),
            "levels": dict(s["levels"]),
            "in_watchlist": s["code"] in watch_set,
        }
        for s in sliced
    ]

    return {
        "pool": pool,
        "pool_label": market_feed.POOL_DEFS[pool]["label"],
        "pools": [dict(p) for p in _POOL_OPTIONS],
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
    feed: market_feed.MarketFeed | None = None,
    prefetched: tuple[dict, dict, dict] | None = None,
    prefetched_bench: list[dict] | None = None,
) -> dict:
    """聚合看盘中心单股全部上下文：盘口财报 + 分时/K线 + 0-100四维评分点位 + 自选与持仓状态。"""
    feed = market_feed.default_feed() if feed is None else feed
    ensure_v2_schema(db, feed=feed)
    canon = market_feed.normalize_symbol(code)

    f_bench = None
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

    if prefetched is None:
        detail = f_detail.result()
        day_chart = f_day.result()
        chart = day_chart if f_chart is None else f_chart.result()

    score = quant_v2.score_stock_with_bars(detail, day_chart["bars"], mode=mode)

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
    pos_code_rows = db.execute("SELECT code FROM v2_positions").fetchall()
    has_any_bench = (
        db.execute("SELECT 1 FROM v2_equity_curve WHERE benchmark_close IS NOT NULL LIMIT 1").fetchone() is not None
    )

    all_quote_codes = sorted(
        {
            *(str(r["code"]) for r in watch_rows),
            *(str(r["code"]) for r in pending_code_rows),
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
    if canon_stock is not None:
        f_detail = _EXEC.submit(feed.stock_detail, canon_stock)
        f_day_chart = _EXEC.submit(feed.stock_chart, canon_stock, "day", 160)
        if period != "day":
            f_target_chart = _EXEC.submit(feed.stock_chart, canon_stock, period, 160)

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
        stock_ws = inspect_stock_workspace(
            db,
            canon_stock,
            period=period,
            mode=mode,
            include_backtest=include_backtest,
            feed=feed,
            prefetched=(detail, day_chart, target_chart),
            prefetched_bench=bench_bars,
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

            # 交易时段内尚未触价的当日计划保持 pending，避免早盘误定性为未触发而漏掉午后突破。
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
            "linked_order_id": int(r["linked_order_id"]) if r["linked_order_id"] is not None else None,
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

    def _opt_price(key: str) -> float | None:
        raw = payload.get(key)
        if raw is None or raw == "":
            return None
        try:
            v = round(float(raw), 2)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 价格格式无效") from exc
        if v <= 0 or math.isnan(v) or math.isinf(v):
            raise ValueError(f"{key} 须大于 0")
        return v

    trigger_price = _opt_price("trigger_price")
    stop_price = _opt_price("stop_price")
    raw_qty = payload.get("quantity")
    qty = None
    if raw_qty is not None and raw_qty != "":
        if isinstance(raw_qty, str) and raw_qty.strip().isdigit():
            raw_qty = int(raw_qty.strip())
        if type(raw_qty) is not int or raw_qty <= 0:
            raise ValueError("计划股数须为正整数")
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
    """将复盘页的结构化明日计划一键转为模拟账户委托挂单并回写关联。"""
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    plan = db.execute("SELECT * FROM v2_trade_plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise KeyError("未找到对应的交易计划")
    direction = str(plan["direction"])
    side = PLAN_DIRECTIONS[direction]["side"]
    if side is None:
        raise ValueError("「观察等待」类型的计划不含买卖方向，请先指定买入或卖出计划")

    code = str(plan["code"])
    default_qty = 200 if code.startswith(("sh.688", "sh.689")) else 100
    raw_qty = payload.get("quantity")
    if raw_qty is None:
        raw_qty = plan["quantity"] if plan["quantity"] is not None else default_qty
    qty = raw_qty
    if isinstance(qty, str) and qty.strip().isdigit():
        qty = int(qty.strip())
    trig = plan["trigger_price"]
    order_body = {
        "code": code,
        "side": side,
        "order_type": "limit" if trig is not None else "market",
        "limit_price": float(trig) if trig is not None else None,
        "quantity": int(qty),
        "note": f"来自复盘计划 #{plan_id}（{PLAN_DIRECTIONS[direction]['label']}）",
    }
    res = submit_order(db, order_body, feed=feed)
    oid = int(res["order"]["id"])
    with db_backend.transaction(db):
        db.execute("UPDATE v2_trade_plans SET linked_order_id = ? WHERE id = ?", (oid, plan_id))
    return res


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
            # 思考耗尽 maxOutputTokens 抛出空文本异常时，仍按上游实际消耗的思考+输入 Token 扣费。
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
    """结合实时盘口、复权 K 线指标、四维评分与用户持仓，调用 Gemini 生成白话多空深度诊断并按日+持仓态缓存。"""
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    ws = inspect_stock_workspace(db, code, period="day", mode=mode, feed=feed)
    detail = ws["detail"]
    score = ws["score"]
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
        f"{b['date']} 收{b['close']}({b.get('pct_change', 0):+.2f}%)"
        for b in bars_tail
    )
    pos_desc = (
        f"用户当前模拟持仓 {ws['position']['quantity']} 股，成本 {ws['position']['avg_cost']} 元，浮盈 {ws['position']['pnl_pct']:+.2f}%。"
        if ws["position"] is not None
        else "用户当前未持有该股。"
    )

    quota_info: dict | None = None
    if adapter is not None:
        sys_prompt = (
            "你是观市 2.0 资深 A 股量化与基本面投研顾问。请严格基于提供的真实盘口、K线指标和四维评分，用干练、专业、大白话的中文给出可执行分析。"
            "禁止编造未提供的财务或公告数字，禁止使用空洞免责套话刷屏。小标题请严格使用标准 Markdown `### `（禁止写【...**】或混杂半边星号）：\n"
            "### 1. 核心结论\n"
            "### 2. 趋势与量价拆解\n"
            "### 3. 基本面与估值底色\n"
            "### 4. 操作计划与风控点位"
        )
        user_prompt = (
            f"标的：{detail['name']}（{detail['code']}，{detail['board']} / {detail['industry']}），交易日：{trade_date}\n"
            f"最新价：{detail['price']} 元（涨跌 {detail['pct_change']}%，换手率 {detail['turnover_rate']}%，量比 {detail['volume_ratio']}）\n"
            f"近5日走势：{bars_desc}\n"
            f"最新技术指标（最后一根日K）：MA5={bars_tail[-1]['ma5']}，MA20={bars_tail[-1]['ma20']}，MA60={bars_tail[-1]['ma60']}，"
            f"MACD_DIF={bars_tail[-1]['macd_dif']}，MACD_DEA={bars_tail[-1]['macd_dea']}，RSI14={bars_tail[-1]['rsi14']}\n"
            f"财务估值：动态PE={detail['pe_dynamic']}，PB={detail['pb']}，ROE={detail['roe']}%，营收同比={detail['revenue_yoy']}%，净利同比={detail['net_profit_yoy']}%，总市值={detail['total_mv_yi']}亿元\n"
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
    """使用 Gemini 生成融合当日大盘温度、领涨主线与用户持仓/自选体检的个性化盘后复盘报告。"""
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
            "你是观市 2.0 盘后复盘主笔。请根据今日真实 A 股指数、涨跌家数、板块冷热及用户的持仓/自选表现，"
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


def chat_stock_ai(
    db,
    payload: dict,
    *,
    user: dict | None = None,
    feed: market_feed.MarketFeed | None = None,
) -> dict:
    """围绕当前正在查看的股票与个人模拟账户状态进行多轮交互式追问。"""
    feed = feed or market_feed.default_feed()
    ensure_v2_schema(db, feed=feed)
    question = str(payload.get("question") or "").strip()
    if not question:
        raise ValueError("请输入你想咨询的问题")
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

    history_in = payload.get("history")
    clean_history: list[dict] = []
    if isinstance(history_in, list):
        for item in history_in[-6:]:
            if isinstance(item, dict) and item.get("role") in ("user", "assistant") and isinstance(item.get("content"), str):
                clean_history.append({"role": item["role"], "content": item["content"][:1200]})

    adapter = _active_llm_adapter(db)
    if adapter is not None:
        sys_prompt = (
            "你是观市 2.0 个人投研助手。当前用户正在查看以下 A 股标的的实时 K 线与量化评估，请直接、简洁、有理有据地回答用户追问，给出具体价位与风险边界参考，不讲废话。\n"
            f"当前标的：{detail['name']}（{detail['code']}，{detail['industry']}）现价 {detail['price']} 元（{detail['pct_change']}%），"
            f"动态PE={detail['pe_dynamic']}，PB={detail['pb']}，ROE={detail['roe']}%\n"
            f"{score['mode_label']}评分：{score['total_score']}/100（{score['rating_label']}），"
            f"支撑 {lv['support_price']} / 压力 {lv['resistance_price']} / 止损 {lv['stop_loss_price']} 元。"
        )
        msgs = [*clean_history, {"role": "user", "content": question}]
        answer, quota_info = _call_metered_text_ai(
            db,
            adapter,
            user=user,
            endpoint="chat",
            system_prompt=sys_prompt,
            messages=msgs,
            temperature=0.3,
        )
        result = {"answer": answer, "model": adapter.config.model, "source": "ai"}
        if quota_info is not None:
            result["ai_quota"] = quota_info
        return result

    # 未配置外部大模型时的透明本地量化解答
    answer = (
        f"基于本地量化引擎对 **{detail['name']}（{detail['code']}）** 的实时测算：\n"
        f"- **{score['mode_label']}评级**：**{score['total_score']} 分 · {score['rating_label']}**（趋势 {score['dimensions']['trend']} / 量价 {score['dimensions']['volume']} / 动量 {score['dimensions']['momentum']} / 基本面 {score['dimensions']['fundamental']}）\n"
        f"- **参考点位**：关注区间 **{lv['entry_low']}–{lv['entry_high']} 元**，上方压力 **{lv['resistance_price']} 元**，破位止损 **{lv['stop_loss_price']} 元**（盈亏比 {lv['risk_reward']}）\n"
        f"- **核心依据**：{'；'.join(score['highlights'])}"
    )
    result = {"answer": answer, "model": "quant-v2-local", "source": "quant_rule"}
    if user is not None:
        result["ai_quota"] = auth_service.get_user_ai_quota(db, int(user["id"]))
    return result
