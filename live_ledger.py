"""观市真实个人版：手动模拟账本与三期限独立前瞻自动模拟账本。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
from math import floor, isfinite
import re
import sqlite3
import zlib
from zoneinfo import ZoneInfo

import db_backend

HORIZONS: tuple[int, ...] = (5, 20, 120)
STARTING_CASH_CENTS = 10_000_000  # 100,000.00 元
DEFAULT_POSITION_CAP_PCT = 25
AUTO_MAX_SLOTS = 3
AUTO_SLOT_PCT = 25
FEE_BPS = 10  # 单边按成交金额 0.10% 模拟估算综合交易成本
SHANGHAI = ZoneInfo("Asia/Shanghai")
_SYMBOL_RE = re.compile(r"^(?:sh|sz)\.[0-9]{6}$")
_ETF_PREFIXES = ("sh.51", "sh.56", "sh.58", "sz.15")
_CHINEXT_20PCT_START = "2020-08-24"
_MAIN_BOARD_ST_10PCT_START = "2026-07-06"
_TICK_STOCK = Decimal("0.01")
_TICK_ETF = Decimal("0.001")


@dataclass(frozen=True)
class _Bar:
    code: str
    name: str
    open_p: float
    high_p: float
    low_p: float
    close_p: float
    previous_close: float
    tradable: bool
    is_st: bool
    volume: float
    back_adjust_factor: float | None


@dataclass(frozen=True)
class _Snapshot:
    day: str
    previous_trading_date: str | None
    stocks: dict[str, _Bar]
    tracking_quotes: dict[str, _Bar]


@dataclass(frozen=True)
class _Candidate:
    code: str
    name: str
    rank: int
    decision: str
    reason: str


@dataclass(frozen=True)
class _Report:
    day: str
    rankings: dict[int, list[_Candidate]]
    allocation: dict[int, dict[str,float]] | None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_day(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label}必须为 YYYY-MM-DD 字符串")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label}格式无效：{value}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{label}必须为标准 YYYY-MM-DD：{value}")
    return value


def _parse_symbol(value: object) -> str:
    if not isinstance(value, str) or not _SYMBOL_RE.fullmatch(value):
        raise ValueError(f"股票代码须为 sh.600000 或 sz.000001 格式：{value}")
    return value


def _parse_finite_float(raw: dict, key: str, code: str, *, allow_zero: bool = False) -> float:
    if key not in raw:
        raise ValueError(f"{code} 缺少行情字段 {key}")
    val = raw[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{code} 字段 {key} 必须为数值")
    fval = float(val)
    if not isfinite(fval) or (fval < 0.0 if allow_zero else fval <= 0.0):
        raise ValueError(f"{code} 字段 {key} 超出有效范围：{val}")
    return fval


def _parse_bar(raw: object) -> _Bar:
    if not isinstance(raw, dict):
        raise ValueError("单只股票行情须为字典")
    if "code" not in raw or "name" not in raw or "tradable" not in raw or "is_st" not in raw:
        raise ValueError("股票行情缺少必要标识字段")
    code = _parse_symbol(raw["code"])
    name = raw["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{code} 缺少有效股票简称")
    tradable = raw["tradable"]
    is_st = raw["is_st"]
    if type(tradable) is not bool or type(is_st) is not bool:
        raise ValueError(f"{code} tradable 与 is_st 须为布尔值")
    open_p = _parse_finite_float(raw, "open", code)
    high_p = _parse_finite_float(raw, "high", code)
    low_p = _parse_finite_float(raw, "low", code)
    close_p = _parse_finite_float(raw, "close", code)
    prev_close = _parse_finite_float(raw, "previous_close", code, allow_zero=True)
    volume = _parse_finite_float(raw, "volume", code, allow_zero=True)
    if low_p > min(open_p, close_p) or high_p < max(open_p, close_p):
        raise ValueError(f"{code} 高开低收价格关系矛盾")
    factor: float | None = None
    if "back_adjust_factor" in raw and raw["back_adjust_factor"] is not None:
        factor = _parse_finite_float(raw, "back_adjust_factor", code)
    return _Bar(
        code=code,
        name=name.strip(),
        open_p=open_p,
        high_p=high_p,
        low_p=low_p,
        close_p=close_p,
        previous_close=prev_close,
        tradable=tradable,
        is_st=is_st,
        volume=volume,
        back_adjust_factor=factor,
    )


def _parse_snapshot(raw: object, *, require_prev: bool) -> _Snapshot:
    if not isinstance(raw, dict) or "date" not in raw or "stocks" not in raw:
        raise ValueError("行情快照缺少 date 或 stocks")
    day = _parse_iso_day(raw["date"], "快照日期")
    prev_day: str | None = None
    if "previous_trading_date" in raw and raw["previous_trading_date"] is not None:
        prev_day = _parse_iso_day(raw["previous_trading_date"], "上一交易日")
        if prev_day >= day:
            raise ValueError(f"上一交易日 {prev_day} 必须早于当前快照日 {day}")
    elif require_prev:
        raise ValueError("推进账本需要快照包含 previous_trading_date")

    raw_stocks = raw["stocks"]
    if not isinstance(raw_stocks, list):
        raise ValueError("快照 stocks 须为列表")
    stocks: dict[str, _Bar] = {}
    for item in raw_stocks:
        bar = _parse_bar(item)
        if bar.code in stocks:
            raise ValueError(f"快照成分中存在重复股票代码：{bar.code}")
        stocks[bar.code] = bar

    tracking: dict[str, _Bar] = {}
    if "tracking_quotes" in raw and raw["tracking_quotes"] is not None:
        raw_tracking = raw["tracking_quotes"]
        if not isinstance(raw_tracking, list):
            raise ValueError("tracking_quotes 须为列表")
        for item in raw_tracking:
            bar = _parse_bar(item)
            if bar.code in tracking or bar.code in stocks:
                raise ValueError(f"跟踪行情存在重复或与成分池重叠代码：{bar.code}")
            tracking[bar.code] = bar

    return _Snapshot(day=day, previous_trading_date=prev_day, stocks=stocks, tracking_quotes=tracking)


def _parse_report(raw: object, expected_day: str) -> _Report:
    if not isinstance(raw, dict) or "date" not in raw or "rankings" not in raw:
        raise ValueError("日报缺少 date 或 rankings")
    day = _parse_iso_day(raw["date"], "日报日期")
    if day != expected_day:
        raise ValueError(f"日报日期 {day} 与快照日期 {expected_day} 不一致")
    raw_rankings = raw["rankings"]
    if not isinstance(raw_rankings, dict):
        raise ValueError("日报 rankings 须为字典")
    rankings: dict[int, list[_Candidate]] = {}
    for h in HORIZONS:
        key = str(h)
        if key not in raw_rankings or not isinstance(raw_rankings[key], list):
            raise ValueError(f"日报缺少观察期 {key} 的排名列表")
        parsed_rows: list[_Candidate] = []
        for entry in raw_rankings[key]:
            if not isinstance(entry, dict):
                raise ValueError("排名条目须为字典")
            for req_key in ("code", "name", "rank", "decision", "reason"):
                if req_key not in entry:
                    raise ValueError(f"排名条目缺少字段 {req_key}")
            code = _parse_symbol(entry["code"])
            name = entry["name"]
            rank = entry["rank"]
            decision = entry["decision"]
            reason = entry["reason"]
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"{code} 排名条目缺少有效名称")
            if type(rank) is not int or rank <= 0:
                raise ValueError(f"{code} rank 须为正整数")
            if decision not in {"consider", "watch"}:
                raise ValueError(f"{code} decision 无效：{decision}")
            if not isinstance(reason, str):
                raise ValueError(f"{code} reason 须为字符串")
            parsed_rows.append(_Candidate(code=code, name=name.strip(), rank=rank, decision=decision, reason=reason))
        parsed_rows.sort(key=lambda item: (item.rank, item.code))
        rankings[h] = parsed_rows
    allocation = None
    if 'auto_allocation' in raw:
        allocation = {}
        plans = raw['auto_allocation']
        if not isinstance(plans,dict):
            raise ValueError('自动配仓计划格式无效')
        for h in HORIZONS:
            plan = plans.get(str(h))
            if not isinstance(plan,dict) or plan.get('signal_source') != 'frozen_consider' or plan.get('selected') not in ('risk','equal'):
                raise ValueError('自动委托必须引用已冻结的买入信号配仓计划')
            codes = {r.code for r in rankings[h] if r.rank <= AUTO_MAX_SLOTS and r.decision == 'consider'}
            weights = plan.get('weights')
            fraction = plan.get('budget_fraction')
            if (not isinstance(weights,dict) or set(weights) != codes
                    or type(fraction) not in (int,float) or not 0 < fraction <= 1
                    or any(type(w) not in (int,float) or not 0 <= w <= AUTO_SLOT_PCT/100 + 1e-12 for w in weights.values())):
                raise ValueError('自动配仓对象、投入额或单股权重无效')
            target = min(fraction, len(codes)*AUTO_SLOT_PCT/100)
            if abs(sum(weights.values())-target) > 1e-9:
                raise ValueError('实际目标权重与同预算上限不符')
            if plan['selected'] == 'equal' and codes and any(abs(w-target/len(codes)) > 1e-9 for w in weights.values()):
                raise ValueError('等权计划的目标权重不一致')
            allocation[h] = weights
    return _Report(day=day, rankings=rankings, allocation=allocation)


def _parse_submitted_at(submitted_at: object, snapshot_day: str) -> str:
    if submitted_at is None:
        return _utc_now_iso()
    if not isinstance(submitted_at, str) or not submitted_at.strip():
        raise ValueError("submitted_at 须为有效 ISO 时间字符串")
    try:
        dt = datetime.fromisoformat(submitted_at)
    except ValueError as exc:
        raise ValueError(f"submitted_at 时间格式无效：{submitted_at}") from exc
    check_day = dt.astimezone(SHANGHAI).date().isoformat() if dt.tzinfo is not None else dt.date().isoformat()
    if check_day < snapshot_day:
        raise ValueError("委托提交时间早于所依据的日报日期")
    return submitted_at


def _to_cents(yuan: float) -> int:
    return round(yuan * 100)


def _to_yuan(cents: int) -> float:
    return round(cents / 100, 2)


def _fee_cents(gross_cents: int) -> int:
    if gross_cents <= 0:
        return 0
    return max(1, round(gross_cents * FEE_BPS / 10_000))


def _min_buy_lot(code: str) -> int:
    return 200 if code.startswith(("sh.688", "sh.689")) else 100


def _buy_step(code: str) -> int:
    return 1 if code.startswith(("sh.688", "sh.689")) else 100


def _valid_buy_quantity(code: str, quantity: int) -> bool:
    if type(quantity) is not int:
        return False
    min_lot = _min_buy_lot(code)
    step = _buy_step(code)
    return quantity >= min_lot and (quantity - min_lot) % step == 0


def _size_buy(cash_cents: int, weight: float, close_cents: int, code: str = "sh.600000") -> tuple[int, int]:
    budget_cents = floor(cash_cents * weight)
    if close_cents <= 0 or budget_cents <= 0:
        return budget_cents, 0
    step = _buy_step(code)
    min_lot = _min_buy_lot(code)
    qty = floor(budget_cents / (close_cents * (1.0 + FEE_BPS / 10_000) * step)) * step
    while qty > 0 and qty * close_cents + _fee_cents(qty * close_cents) > budget_cents:
        qty -= step
    if qty < min_lot:
        return budget_cents, 0
    return budget_cents, qty


def _quote_for_holding(snap: _Snapshot, code: str) -> _Bar | None:
    if code in snap.stocks:
        return snap.stocks[code]
    if code in snap.tracking_quotes:
        return snap.tracking_quotes[code]
    return None


def price_limits(
    code: str,
    previous_close: float,
    *,
    is_st: bool = False,
    day: str | None = None,
    unbounded_ipo: bool = False,
) -> tuple[Decimal | None, Decimal | None]:
    """按证券板块、生效日期与风险警示状态计算当日有效涨跌停价，四舍五入到最小报价单位。"""
    if unbounded_ipo or not isfinite(previous_close) or previous_close <= 0:
        return None, None
    if code.startswith(_ETF_PREFIXES):
        is_20_etf = code.startswith(("sh.588", "sh.589")) or code in {
            "sz.159915", "sz.159949", "sz.159952", "sz.159977",
            "sz.159781", "sz.159782", "sz.159783", "sz.159967",
        }
        ratio = Decimal("0.20") if is_20_etf else Decimal("0.10")
        tick = _TICK_ETF
    else:
        tick = _TICK_STOCK
        if code.startswith(("sh.688", "sh.689")):
            ratio = Decimal("0.20")
        elif code.startswith("sz.30"):
            if day is None or day >= _CHINEXT_20PCT_START:
                ratio = Decimal("0.20")
            else:
                ratio = Decimal("0.05") if is_st else Decimal("0.10")
        else:
            if is_st and (day is None or day < _MAIN_BOARD_ST_10PCT_START):
                ratio = Decimal("0.05")
            else:
                ratio = Decimal("0.10")
    prev = Decimal(str(previous_close))
    down = (prev * (Decimal("1") - ratio)).quantize(tick, rounding=ROUND_HALF_UP)
    up = (prev * (Decimal("1") + ratio)).quantize(tick, rounding=ROUND_HALF_UP)
    return down, up


def open_trade_block(
    *,
    code: str,
    open_p: float,
    previous_close: float,
    tradable: bool,
    is_st: bool,
    volume: float,
    side: str,
    day: str | None = None,
    unbounded_ipo: bool = False,
) -> str | None:
    """日线开盘价保守模拟：依据开盘价、停牌标记、日成交量非零及按板块和生效日计算的涨跌停价判定，不读取日内最高或最低价。"""
    if side not in ("buy", "sell"):
        raise ValueError(f"side 须为 buy 或 sell：{side}")
    if not tradable or volume <= 0:
        return "停牌或无有效成交量，保守不成交"
    if not isfinite(previous_close) or previous_close <= 0 or not isfinite(open_p) or open_p <= 0:
        return "缺少有效开盘或前收盘参考价，保守不成交"
    if side == "buy" and not code.startswith(_ETF_PREFIXES) and is_st:
        return "风险警示(ST)状态，保守不买入"
    down, up = price_limits(code, previous_close, is_st=is_st, day=day, unbounded_ipo=unbounded_ipo)
    open_d = Decimal(str(open_p))
    if side == "buy" and up is not None and open_d >= up:
        return "开盘触及涨停价，无法确认开盘排队成交"
    if side == "sell" and down is not None and open_d <= down:
        return "开盘触及跌停价，无法确认开盘卖出成交，顺延"
    return None


def _can_buy_at_open(bar: _Bar, day: str | None = None) -> tuple[bool, str]:
    reason = open_trade_block(
        code=bar.code,
        open_p=bar.open_p,
        previous_close=bar.previous_close,
        tradable=bar.tradable,
        is_st=bar.is_st,
        volume=bar.volume,
        side="buy",
        day=day,
    )
    return (True, "") if reason is None else (False, reason)


def _can_sell_at_open(bar: _Bar, day: str | None = None) -> tuple[bool, str]:
    reason = open_trade_block(
        code=bar.code,
        open_p=bar.open_p,
        previous_close=bar.previous_close,
        tradable=bar.tradable,
        is_st=bar.is_st,
        volume=bar.volume,
        side="sell",
        day=day,
    )
    return (True, "") if reason is None else (False, reason)


def _has_ex_rights_break(
    *,
    last_date: str,
    last_close_cents: int,
    last_adj_factor: float | None,
    snap: _Snapshot,
    bar: _Bar,
) -> bool:
    if last_adj_factor is not None and bar.back_adjust_factor is not None:
        if abs(bar.back_adjust_factor - last_adj_factor) > 1e-6:
            return True
    if snap.day <= last_date:
        return False
    if snap.previous_trading_date == last_date:
        return _to_cents(bar.previous_close) != last_close_cents
    # 跨缺失交易日且无不变的后复权因子可佐证未除权时，保守认定除权连续性不可证。
    if last_adj_factor is not None and bar.back_adjust_factor is not None:
        return False
    return True


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return db_backend.has_table(db, name)


def init_ledger(db: sqlite3.Connection) -> None:
    """在调用方事务内幂等初始化手动账本与三期限自动策略账本表结构。"""
    statements = (
        """
        CREATE TABLE IF NOT EXISTS ledger_days(
            day TEXT PRIMARY KEY,
            prev_day TEXT NOT NULL,
            forward INTEGER NOT NULL CHECK (forward IN (0, 1)),
            consecutive INTEGER NOT NULL CHECK (consecutive IN (0, 1)),
            recorded_at TEXT NOT NULL
        )
        """,
        """
        CREATE TRIGGER IF NOT EXISTS trg_ledger_days_immutable_upd
        BEFORE UPDATE ON ledger_days
        BEGIN
            SELECT RAISE(ABORT, '已归档账本日期记录不可篡改');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS trg_ledger_days_immutable_del
        BEFORE DELETE ON ledger_days
        BEGIN
            SELECT RAISE(ABORT, '已归档账本日期记录不可删除');
        END
        """,
        """
        CREATE TABLE IF NOT EXISTS manual_account(
            id INTEGER PRIMARY KEY CHECK (id = 1),
            cash_cents INTEGER NOT NULL CHECK (cash_cents >= 0),
            position_cap_pct INTEGER NOT NULL CHECK (position_cap_pct BETWEEN 1 AND 100)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS manual_lots(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            acquired_date TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            cost_cents INTEGER NOT NULL CHECK (cost_cents >= 0),
            last_date TEXT NOT NULL,
            last_close_cents INTEGER NOT NULL,
            last_adj_factor REAL,
            ex_rights_tainted INTEGER NOT NULL DEFAULT 0 CHECK (ex_rights_tainted IN (0, 1))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS manual_orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submitted_date TEXT NOT NULL,
            submitted_at TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            reserved_cents INTEGER NOT NULL DEFAULT 0 CHECK (reserved_cents >= 0),
            status TEXT NOT NULL CHECK (status IN ('pending', 'filled', 'expired', 'cancelled')),
            settled_date TEXT,
            fill_price_cents INTEGER,
            fee_cents INTEGER,
            message TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS auto_ledgers(
            horizon INTEGER PRIMARY KEY CHECK (horizon IN (5, 20, 120)),
            cash_cents INTEGER NOT NULL CHECK (cash_cents >= 0),
            peak_equity_cents INTEGER NOT NULL CHECK (peak_equity_cents > 0),
            max_drawdown REAL NOT NULL DEFAULT 0.0 CHECK (max_drawdown >= 0.0),
            has_equity_marks INTEGER NOT NULL DEFAULT 0 CHECK (has_equity_marks IN (0, 1)),
            gap_tainted INTEGER NOT NULL DEFAULT 0 CHECK (gap_tainted IN (0, 1))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS auto_periods(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            horizon INTEGER NOT NULL REFERENCES auto_ledgers(horizon),
            signal_date TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('entering', 'holding', 'exiting', 'completed', 'unresolved')),
            start_equity_cents INTEGER NOT NULL,
            end_equity_cents INTEGER,
            exit_date TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS auto_lots(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            horizon INTEGER NOT NULL REFERENCES auto_ledgers(horizon),
            period_id INTEGER NOT NULL REFERENCES auto_periods(id),
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            acquired_date TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            held_sessions INTEGER NOT NULL DEFAULT 0 CHECK (held_sessions >= 0),
            last_date TEXT NOT NULL,
            last_close_cents INTEGER NOT NULL,
            last_adj_factor REAL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS auto_orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            horizon INTEGER NOT NULL REFERENCES auto_ledgers(horizon),
            period_id INTEGER NOT NULL REFERENCES auto_periods(id),
            submitted_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            status TEXT NOT NULL CHECK (status IN ('pending', 'filled', 'expired')),
            settled_date TEXT,
            fill_price_cents INTEGER,
            fee_cents INTEGER,
            message TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS auto_sizing(
            order_id INTEGER PRIMARY KEY REFERENCES auto_orders(id),
            budget_cents INTEGER NOT NULL, signal_price_cents INTEGER NOT NULL)
        """,
        """
        CREATE TABLE IF NOT EXISTS auto_records(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            horizon INTEGER NOT NULL REFERENCES auto_ledgers(horizon),
            day TEXT NOT NULL,
            detail TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS corporate_actions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            announce_date TEXT,
            record_date TEXT,
            ex_date TEXT NOT NULL,
            pay_date TEXT,
            cash_per_10_cents INTEGER NOT NULL DEFAULT 0 CHECK (cash_per_10_cents >= 0),
            bonus_per_10 REAL NOT NULL DEFAULT 0.0 CHECK (bonus_per_10 >= 0.0),
            transfer_per_10 REAL NOT NULL DEFAULT 0.0 CHECK (transfer_per_10 >= 0.0),
            tax_cents INTEGER CHECK (tax_cents IS NULL OR tax_cents >= 0),
            source_note TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(code, ex_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS ledger_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_id INTEGER NOT NULL REFERENCES corporate_actions(id),
            lot_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            pay_date TEXT,
            old_quantity INTEGER NOT NULL CHECK (old_quantity > 0),
            added_shares INTEGER NOT NULL DEFAULT 0 CHECK (added_shares >= 0),
            gross_dividend_cents INTEGER NOT NULL DEFAULT 0 CHECK (gross_dividend_cents >= 0),
            tax_cents INTEGER CHECK (tax_cents IS NULL OR tax_cents >= 0),
            cash_settled INTEGER NOT NULL DEFAULT 0 CHECK (cash_settled IN (0, 1)),
            created_at TEXT NOT NULL,
            UNIQUE(action_id, lot_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS manual_lot_breaks(
            lot_id INTEGER NOT NULL,
            break_date TEXT NOT NULL,
            resolved_action_id INTEGER,
            PRIMARY KEY(lot_id, break_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS dividend_settlements(
            action_id INTEGER PRIMARY KEY REFERENCES corporate_actions(id),
            code TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            pay_date TEXT,
            gross_dividend_cents INTEGER NOT NULL DEFAULT 0 CHECK (gross_dividend_cents >= 0),
            tax_cents INTEGER CHECK (tax_cents IS NULL OR tax_cents >= 0),
            settled_gross_cents INTEGER NOT NULL DEFAULT 0 CHECK (settled_gross_cents >= 0),
            deducted_tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (deducted_tax_cents >= 0),
            cash_settled INTEGER NOT NULL DEFAULT 0 CHECK (cash_settled IN (0, 1)),
            updated_at TEXT NOT NULL
        )
        """,
    )
    for sql in statements:
        db.execute(sql)

    db.execute(
        "INSERT INTO manual_account(id, cash_cents, position_cap_pct) VALUES(1, ?, ?) ON CONFLICT(id) DO NOTHING",
        (STARTING_CASH_CENTS, DEFAULT_POSITION_CAP_PCT),
    )
    for horizon in HORIZONS:
        db.execute(
            """
            INSERT INTO auto_ledgers(horizon, cash_cents, peak_equity_cents, max_drawdown, has_equity_marks, gap_tainted)
            VALUES(?, ?, ?, 0.0, 0, 0)
            ON CONFLICT(horizon) DO NOTHING
            """,
            (horizon, STARTING_CASH_CENTS, STARTING_CASH_CENTS),
        )


def planned_buys(db: sqlite3.Connection, day: str) -> dict:
    """当日报告最终归档时读取实际生成的买单，空结果表示该期保持原账本状态。"""
    orders = {str(h): [] for h in HORIZONS}
    rows = db.execute("""SELECT o.id,o.horizon,o.code,o.quantity,p.start_equity_cents,s.budget_cents,s.signal_price_cents
                        FROM auto_orders o JOIN auto_periods p ON p.id=o.period_id JOIN auto_sizing s ON s.order_id=o.id
                        WHERE o.submitted_date=? AND o.side='buy' ORDER BY o.id""", (day,))
    for r in rows:
        orders[str(r['horizon'])].append(dict(id=r['id'],code=r['code'],quantity=r['quantity'],
               cash_at_signal=_to_yuan(r['start_equity_cents']), target_budget=_to_yuan(r['budget_cents']),
               signal_close=_to_yuan(r['signal_price_cents'])))
    return orders


def tracked_codes(db: sqlite3.Connection) -> list[str]:
    """返回手动与自动账本中当前持有或待撮合的全部股票代码，供池外调出成分继续取价。"""
    rows = db.execute(
        """
        SELECT code FROM manual_lots WHERE quantity > 0
        UNION
        SELECT code FROM manual_orders WHERE status = 'pending'
        UNION
        SELECT code FROM auto_lots WHERE quantity > 0
        UNION
        SELECT code FROM auto_orders WHERE status = 'pending'
        ORDER BY code
        """
    ).fetchall()
    return [row["code"] for row in rows]


def _order_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "submitted_date": row["submitted_date"],
        "code": row["code"],
        "side": row["side"],
        "quantity": row["quantity"],
        "status": row["status"],
        "message": row["message"],
    }


def _reserved_buy_cents(db: sqlite3.Connection) -> int:
    row = db.execute(
        "SELECT COALESCE(SUM(reserved_cents), 0) AS total FROM manual_orders WHERE status = 'pending' AND side = 'buy'"
    ).fetchone()
    return int(row["total"])


def _pending_qty(db: sqlite3.Connection, code: str, side: str) -> int:
    row = db.execute(
        "SELECT COALESCE(SUM(quantity), 0) AS total FROM manual_orders WHERE status = 'pending' AND code = ? AND side = ?",
        (code, side),
    ).fetchone()
    return int(row["total"])


def place_order(
    db: sqlite3.Connection,
    snapshot: dict,
    code: str,
    side: str,
    quantity: int,
    *,
    submitted_at: str | None = None,
) -> dict:
    """基于当期快照提交下一交易日开盘手动模拟委托。"""
    snap = _parse_snapshot(snapshot, require_prev=False)
    symbol = _parse_symbol(code)
    if side not in {"buy", "sell"}:
        raise ValueError("委托方向必须为 buy 或 sell")
    if type(quantity) is not int or quantity <= 0:
        raise ValueError("委托股数必须为正整数")
    stamp = _parse_submitted_at(submitted_at, snap.day)

    latest_day_row = db.execute("SELECT MAX(day) AS max_day FROM ledger_days WHERE forward = 1").fetchone()
    if latest_day_row["max_day"] is not None and snap.day < latest_day_row["max_day"]:
        raise ValueError("快照日期早于账本最新实时结算日，请按最新日报重新提交委托")

    acct = db.execute("SELECT cash_cents, position_cap_pct FROM manual_account WHERE id = 1").fetchone()
    if acct is None:
        raise RuntimeError("账本尚未初始化，请先调用 init_ledger")
    cash_cents = int(acct["cash_cents"])
    cap_pct = int(acct["position_cap_pct"])

    lots = db.execute(
        "SELECT id, quantity, acquired_date, last_date, last_close_cents, last_adj_factor, ex_rights_tainted, name FROM manual_lots WHERE code = ? ORDER BY id",
        (symbol,),
    ).fetchall()

    if side == "buy":
        min_lot = _min_buy_lot(symbol)
        if not _valid_buy_quantity(symbol, quantity):
            if symbol.startswith("sh.688"):
                raise ValueError(f"科创板买入股数须不少于 {min_lot} 股（超过 {min_lot} 股可按 1 股递增）")
            raise ValueError(f"买入股数须为 100 股整数倍且不少于 {min_lot} 股")
        if symbol not in snap.stocks:
            raise ValueError("该股票不在当期成分归档名单内，无法提交新买入委托")
        bar = snap.stocks[symbol]
        if bar.is_st:
            raise ValueError("风险警示(ST)股票保守不支持新模拟买入")
        if any(
            int(lot["ex_rights_tainted"]) == 1
            or (
                not _lot_has_resolved_action(db, int(lot["id"]), snap.day)
                and _has_ex_rights_break(
                    last_date=lot["last_date"],
                    last_close_cents=int(lot["last_close_cents"]),
                    last_adj_factor=lot["last_adj_factor"],
                    snap=snap,
                    bar=bar,
                )
            )
            for lot in lots
        ):
            raise ValueError("该持仓存在缺少送转派息明细的除权记录，暂停同标的加仓以免混淆成本")

        close_cents = _to_cents(bar.close_p)
        gross_cents = quantity * close_cents
        fee_cents = _fee_cents(gross_cents)
        need_cents = gross_cents + fee_cents
        avail_cents = cash_cents - _reserved_buy_cents(db)
        if need_cents > avail_cents:
            raise ValueError("可用现金不足（已计入 0.10% 预估费用及待成交买单预留）")

        # 持仓容量校验：不扣减可能因跌停落空的待卖委托；缺估值持仓按 0 保守计入总资产分母。
        held_qty = sum(int(lot["quantity"]) for lot in lots)
        pending_buy = _pending_qty(db, symbol, "buy")
        projected_stock_cents = (held_qty + pending_buy + quantity) * close_cents

        all_lots = db.execute(
            "SELECT id, code, quantity, last_date, last_close_cents, last_adj_factor, ex_rights_tainted FROM manual_lots"
        ).fetchall()
        known_holdings_cents = 0
        for row in all_lots:
            q_bar = _quote_for_holding(snap, row["code"])
            if q_bar is None or int(row["ex_rights_tainted"]) == 1:
                continue
            if not _lot_has_resolved_action(db, int(row["id"]), snap.day) and _has_ex_rights_break(
                last_date=row["last_date"],
                last_close_cents=int(row["last_close_cents"]),
                last_adj_factor=row["last_adj_factor"],
                snap=snap,
                bar=q_bar,
            ):
                continue
            known_holdings_cents += int(row["quantity"]) * _to_cents(q_bar.close_p)
        conservative_equity_cents = cash_cents + known_holdings_cents + _net_receivable_dividend_cents(db)
        if cap_pct < 100 and projected_stock_cents * 100 > conservative_equity_cents * cap_pct:
            raise ValueError(f"预计单票仓位超出 {cap_pct}% 持仓容量上限")

        stock_name = bar.name
        reserved_cents = need_cents
    else:
        if not lots:
            raise ValueError("当前无该股票已交割持仓，受 T+1 限制未成交买单不可同日预挂卖出")
        q_bar = _quote_for_holding(snap, symbol)
        if any(int(lot["ex_rights_tainted"]) == 1 for lot in lots) or (
            q_bar is not None
            and any(
                not _lot_has_resolved_action(db, int(lot["id"]), snap.day)
                and _has_ex_rights_break(
                    last_date=lot["last_date"],
                    last_close_cents=int(lot["last_close_cents"]),
                    last_adj_factor=lot["last_adj_factor"],
                    snap=snap,
                    bar=q_bar,
                )
                for lot in lots
            )
        ):
            raise ValueError("该持仓发生除权除息且缺少分红送转明细，保守暂停卖出结算以免编造盈亏")

        settled_qty = sum(int(lot["quantity"]) for lot in lots if lot["acquired_date"] <= snap.day)
        avail_qty = settled_qty - _pending_qty(db, symbol, "sell")
        if quantity > avail_qty:
            raise ValueError("可卖股数不足（含 T+1 交割限制与已挂卖单占用）")
        min_lot = _min_buy_lot(symbol)
        if quantity != avail_qty and not _valid_buy_quantity(symbol, quantity):
            if symbol.startswith("sh.688"):
                raise ValueError(f"科创板卖出股数须不少于 {min_lot} 股（或一次性清仓全部可卖余股）")
            raise ValueError(f"卖出股数须为 100 股整数倍且不少于 {min_lot} 股（或一次性清仓全部可卖余股）")

        stock_name = q_bar.name if q_bar is not None else str(lots[0]["name"])
        reserved_cents = 0

    msg = "待下一交易日开盘撮合（单边费用按成交额 0.10% 模拟估算）"
    order_id = int(
        db.execute(
            """
            INSERT INTO manual_orders(submitted_date, submitted_at, code, name, side, quantity, reserved_cents, status, message)
            VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            RETURNING id
            """,
            (snap.day, stamp, symbol, stock_name, side, quantity, reserved_cents, msg),
        ).fetchone()[0]
    )
    row = db.execute("SELECT * FROM manual_orders WHERE id = ?", (order_id,)).fetchone()
    return _order_dict(row)


def cancel_order(db: sqlite3.Connection, order_id: int) -> dict:
    """撤销仍处于 pending 状态的手动模拟委托，释放预留资金或可卖股数。"""
    if type(order_id) is not int or order_id <= 0:
        raise ValueError("委托编号须为正整数")
    row = db.execute("SELECT * FROM manual_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise ValueError("未找到该笔模拟委托")
    if row["status"] != "pending":
        raise ValueError("该笔委托已处理，无法撤单")
    msg = "已手动撤单，预留现金或可卖股数已释放"
    db.execute(
        "UPDATE manual_orders SET status = 'cancelled', reserved_cents = 0, message = ? WHERE id = ?",
        (msg, order_id),
    )
    updated = db.execute("SELECT * FROM manual_orders WHERE id = ?", (order_id,)).fetchone()
    return _order_dict(updated)


def _net_receivable_dividend_cents(db: sqlite3.Connection) -> int:
    """按账户级分红流水汇总尚未到账的净应收红利（已扣已知税款），避免多批次重复扣税。"""
    if _has_table(db, "dividend_settlements"):
        row = db.execute(
            """
            SELECT COALESCE(SUM(gross_dividend_cents - COALESCE(tax_cents, 0)), 0) AS total
            FROM dividend_settlements
            WHERE cash_settled = 0
            """
        ).fetchone()
        return int(row["total"]) if row is not None else 0
    if _has_table(db, "ledger_events"):
        row = db.execute(
            """
            SELECT COALESCE(SUM(gross_dividend_cents - COALESCE(tax_cents, 0)), 0) AS total
            FROM ledger_events
            WHERE cash_settled = 0
            """
        ).fetchone()
        return int(row["total"]) if row is not None else 0
    return 0


def _lot_has_resolved_action(db: sqlite3.Connection, lot_id: int, day: str) -> bool:
    if _has_table(db, "ledger_events"):
        row = db.execute(
            "SELECT 1 FROM ledger_events WHERE lot_id = ? AND ex_date = ? LIMIT 1",
            (lot_id, day),
        ).fetchone()
        if row is not None:
            return True
    if _has_table(db, "manual_lot_breaks"):
        row = db.execute(
            "SELECT resolved_action_id FROM manual_lot_breaks WHERE lot_id = ? AND break_date = ?",
            (lot_id, day),
        ).fetchone()
        if row is not None and row["resolved_action_id"] is not None:
            return True
    return False


def _sync_lot_taint_flag(db: sqlite3.Connection, lot_id: int) -> bool:
    """按批次逐日断层台账重算 ex_rights_tainted：仅当该批次全部历史除权断层均已核销时解锁。"""
    if not _has_table(db, "manual_lot_breaks"):
        row = db.execute("SELECT ex_rights_tainted FROM manual_lots WHERE id = ?", (lot_id,)).fetchone()
        return bool(row is not None and int(row["ex_rights_tainted"]) == 1)
    total_breaks = int(db.execute(
        "SELECT COUNT(*) FROM manual_lot_breaks WHERE lot_id = ?", (lot_id,)
    ).fetchone()[0])
    if total_breaks == 0:
        row = db.execute("SELECT ex_rights_tainted FROM manual_lots WHERE id = ?", (lot_id,)).fetchone()
        return bool(row is not None and int(row["ex_rights_tainted"]) == 1)
    unresolved = db.execute(
        "SELECT 1 FROM manual_lot_breaks WHERE lot_id = ? AND resolved_action_id IS NULL LIMIT 1",
        (lot_id,),
    ).fetchone() is not None
    db.execute("UPDATE manual_lots SET ex_rights_tainted = ? WHERE id = ?", (1 if unresolved else 0, lot_id))
    return unresolved


def prepare_buyable_evaluator(db: sqlite3.Connection, snapshot: dict):
    """一次性读取账户、持仓、挂单与应收红利状态，返回可重复评估任意成分股可买股数的纯内存函数。"""
    snap = _parse_snapshot(snapshot, require_prev=False)
    acct = db.execute("SELECT cash_cents, position_cap_pct FROM manual_account WHERE id = 1").fetchone()
    if acct is None:
        raise RuntimeError("账本尚未初始化，请先调用 init_ledger")
    cash_cents = int(acct["cash_cents"])
    cap_pct = int(acct["position_cap_pct"])

    pending_buy_qty: dict[str, int] = {}
    reserved_buy_cents = 0
    for prow in db.execute(
        "SELECT code, quantity, reserved_cents FROM manual_orders WHERE status = 'pending' AND side = 'buy'"
    ).fetchall():
        p_code = str(prow["code"])
        pending_buy_qty[p_code] = (pending_buy_qty[p_code] if p_code in pending_buy_qty else 0) + int(prow["quantity"])
        reserved_buy_cents += int(prow["reserved_cents"])
    avail_cents = cash_cents - reserved_buy_cents

    all_lots = db.execute(
        "SELECT id, code, quantity, last_date, last_close_cents, last_adj_factor, ex_rights_tainted FROM manual_lots WHERE quantity > 0"
    ).fetchall()
    unresolved_lot_ids: set[int] = set()
    if _has_table(db, "manual_lot_breaks"):
        unresolved_lot_ids = {
            int(r[0]) for r in db.execute("SELECT DISTINCT lot_id FROM manual_lot_breaks WHERE resolved_action_id IS NULL")
        }
    resolved_today_lots: set[int] = set()
    if _has_table(db, "ledger_events"):
        resolved_today_lots = {
            int(r[0]) for r in db.execute("SELECT DISTINCT lot_id FROM ledger_events WHERE ex_date = ?", (snap.day,))
        }

    known_holdings_cents = 0
    all_valued = True
    held_by_code: dict[str, int] = {}
    tainted_codes: set[str] = set()
    for row in all_lots:
        lot_id = int(row["id"])
        lot_code = str(row["code"])
        q_bar = _quote_for_holding(snap, lot_code)
        tainted = int(row["ex_rights_tainted"]) == 1 or lot_id in unresolved_lot_ids
        if not tainted and q_bar is not None and lot_id not in resolved_today_lots:
            tainted = _has_ex_rights_break(
                last_date=row["last_date"],
                last_close_cents=int(row["last_close_cents"]),
                last_adj_factor=row["last_adj_factor"],
                snap=snap,
                bar=q_bar,
            )
        held_by_code[lot_code] = (held_by_code[lot_code] if lot_code in held_by_code else 0) + int(row["quantity"])
        if tainted:
            tainted_codes.add(lot_code)
        if tainted or q_bar is None:
            all_valued = False
            continue
        known_holdings_cents += int(row["quantity"]) * _to_cents(q_bar.close_p)

    net_receivable_cents = _net_receivable_dividend_cents(db)
    total_assets_cents = cash_cents + known_holdings_cents + net_receivable_cents
    cap_yuan = _to_yuan((total_assets_cents * cap_pct) // 100) if cap_pct < 100 else _to_yuan(total_assets_cents)

    def evaluate(code: str) -> dict:
        symbol = _parse_symbol(code)
        min_lot = _min_buy_lot(symbol)
        step = _buy_step(symbol)
        if symbol not in snap.stocks:
            return {
                "code": symbol,
                "min_lot": min_lot,
                "step": step,
                "max_shares": 0,
                "status": "not_in_universe",
                "reason": "不在当期成分归档名单内，无法提交新买入委托",
                "available_cash": _to_yuan(avail_cents),
                "cap_pct": cap_pct,
                "cap_yuan": None,
            }
        bar = snap.stocks[symbol]
        close_cents = _to_cents(bar.close_p)
        min_amount_cents = min_lot * close_cents
        min_cost_cents = min_amount_cents + _fee_cents(min_amount_cents)
        if bar.is_st:
            return {
                "code": symbol,
                "min_lot": min_lot,
                "step": step,
                "max_shares": 0,
                "status": "st_blocked",
                "reason": "风险警示(ST)股票保守不支持新模拟买入",
                "available_cash": _to_yuan(avail_cents),
                "cap_pct": cap_pct,
                "cap_yuan": None,
            }
        if symbol in tainted_codes or not all_valued:
            return {
                "code": symbol,
                "min_lot": min_lot,
                "step": step,
                "max_shares": 0,
                "status": "unresolved",
                "reason": "账户存在除权未决或缺报价持仓，总资产与单票上限待核对",
                "available_cash": _to_yuan(avail_cents),
                "cap_pct": cap_pct,
                "cap_yuan": None,
            }
        held_qty = held_by_code[symbol] if symbol in held_by_code else 0
        pending_buy = pending_buy_qty[symbol] if symbol in pending_buy_qty else 0
        committed_qty = held_qty + pending_buy

        if cap_pct < 100:
            max_total_stock_cents = (total_assets_cents * cap_pct) // 100
            rem_cap_cents = max(0, max_total_stock_cents - committed_qty * close_cents)
            max_by_cap = int(rem_cap_cents // close_cents)
        else:
            max_by_cap = 10**9

        max_by_cash = int(avail_cents // (close_cents * (1.0 + FEE_BPS / 10_000)))
        while max_by_cash > 0 and max_by_cash * close_cents + _fee_cents(max_by_cash * close_cents) > avail_cents:
            max_by_cash -= 1

        raw_max = min(max_by_cap, max_by_cash)
        if raw_max < min_lot:
            if min_cost_cents > avail_cents:
                status = "exceeds_cash"
                reason = f"超可用现金（最低 {min_lot} 股含费需 {_to_yuan(min_cost_cents):,.2f} 元，可用 {_to_yuan(avail_cents):,.2f} 元）"
            elif committed_qty == 0 and cap_pct < 100 and min_amount_cents * 100 > total_assets_cents * cap_pct:
                status = "exceeds_cap"
                reason = f"超单票{cap_pct}%上限（最低 {min_lot} 股需 {_to_yuan(min_amount_cents):,.0f} 元 > {cap_yuan:,.0f} 元）"
            else:
                status = "cap_occupied"
                reason = f"已持/待买 {committed_qty} 股已占用单票{cap_pct}%容量，剩余空间不足再买最低 {min_lot} 股"
            max_shares = 0
        else:
            max_shares = min_lot + ((raw_max - min_lot) // step) * step
            status = "affordable"
            reason = f"预算内可买（{min_lot}股约 {_to_yuan(min_amount_cents):,.0f} 元，上限内最多 {max_shares} 股）"

        return {
            "code": symbol,
            "min_lot": min_lot,
            "step": step,
            "max_shares": max_shares,
            "status": status,
            "reason": reason,
            "available_cash": _to_yuan(avail_cents),
            "cap_pct": cap_pct,
            "cap_yuan": cap_yuan,
            "held_quantity": held_qty,
            "pending_buy_quantity": pending_buy,
        }

    return evaluate


def max_buyable_shares(db: sqlite3.Connection, snapshot: dict, code: str) -> dict:
    """与 place_order 共用同一套容量、可用现金、挂单占用、除权未决与板块步长规则，计算当前账户可新增买入股数。"""
    return prepare_buyable_evaluator(db, snapshot)(code)


def _apply_corporate_actions(db: sqlite3.Connection, current_day: str, snap: _Snapshot | None) -> list[dict]:
    """按公告登记的公司行动幂等对账：逐批调整股数与对应除权日断层，按账户单次核算红利到账与税款流水。"""
    if not _has_table(db, "corporate_actions") or not _has_table(db, "ledger_events"):
        return []
    has_breaks = _has_table(db, "manual_lot_breaks")
    has_settlements = _has_table(db, "dividend_settlements")
    applied: list[dict] = []
    actions = db.execute(
        "SELECT * FROM corporate_actions WHERE ex_date <= ? ORDER BY ex_date ASC, id ASC",
        (current_day,),
    ).fetchall()
    for act in actions:
        action_id = int(act["id"])
        code = str(act["code"])
        ex_date = str(act["ex_date"])
        pay_date = act["pay_date"]
        cash_per_10_cents = int(act["cash_per_10_cents"])
        share_ratio = (float(act["bonus_per_10"]) + float(act["transfer_per_10"])) / 10.0
        tax_cents = int(act["tax_cents"]) if act["tax_cents"] is not None else None
        settle_now = (pay_date is None) or (str(pay_date) <= current_day)

        lots = db.execute(
            "SELECT * FROM manual_lots WHERE code = ? AND quantity > 0 AND acquired_date < ? ORDER BY id ASC",
            (code, ex_date),
        ).fetchall()
        for lot in lots:
            lot_id = int(lot["id"])
            exists = db.execute(
                "SELECT 1 FROM ledger_events WHERE action_id = ? AND lot_id = ?",
                (action_id, lot_id),
            ).fetchone()
            if exists is None:
                old_qty = int(lot["quantity"])
                added_shares = floor(old_qty * share_ratio + 1e-9)
                gross_div_cents = round(old_qty * cash_per_10_cents / 10.0)
                new_qty = old_qty + added_shares
                db.execute("UPDATE manual_lots SET quantity = ? WHERE id = ?", (new_qty, lot_id))
                db.execute(
                    """
                    INSERT INTO ledger_events(
                        action_id, lot_id, code, ex_date, pay_date, old_quantity, added_shares,
                        gross_dividend_cents, tax_cents, cash_settled, created_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    """,
                    (
                        action_id, lot_id, code, ex_date, pay_date, old_qty, added_shares,
                        gross_div_cents, 1 if settle_now else 0, _utc_now_iso(),
                    ),
                )
                applied.append({
                    "action_id": action_id,
                    "lot_id": lot_id,
                    "code": code,
                    "ex_date": ex_date,
                    "old_quantity": old_qty,
                    "new_quantity": new_qty,
                    "added_shares": added_shares,
                    "gross_dividend": _to_yuan(gross_div_cents),
                    "cash_settled": settle_now,
                })
            # 仅核销该批次在 ex_date 当日的除权断层，绝不误解冻其他未核对除权日！
            if has_breaks:
                existing_break = db.execute(
                    "SELECT resolved_action_id FROM manual_lot_breaks WHERE lot_id = ? AND break_date = ?",
                    (lot_id, ex_date),
                ).fetchone()
                if existing_break is None:
                    db.execute(
                        "INSERT INTO manual_lot_breaks(lot_id, break_date, resolved_action_id) VALUES(?, ?, ?)",
                        (lot_id, ex_date, action_id),
                    )
                elif existing_break["resolved_action_id"] is None:
                    db.execute(
                        "UPDATE manual_lot_breaks SET resolved_action_id = ? WHERE lot_id = ? AND break_date = ?",
                        (action_id, lot_id, ex_date),
                    )
                _sync_lot_taint_flag(db, lot_id)
                # 全部断层核清且快照已至 ex_date 或之后时，刷新连续性锚点避免重复误报。
                still_tainted = int(db.execute("SELECT ex_rights_tainted FROM manual_lots WHERE id = ?", (lot_id,)).fetchone()["ex_rights_tainted"]) == 1
                if not still_tainted and snap is not None and snap.day >= ex_date:
                    q_bar = _quote_for_holding(snap, code)
                    if q_bar is not None and snap.day >= str(lot["last_date"]):
                        db.execute(
                            "UPDATE manual_lots SET last_date = ?, last_close_cents = ?, last_adj_factor = ? WHERE id = ?",
                            (snap.day, _to_cents(q_bar.close_p), q_bar.back_adjust_factor, lot_id),
                        )

        # 账户级红利与税款结算：同一 (code, ex_date) 税单全账户仅扣一次，并支持事后追加/修订税款流水。
        if has_settlements:
            ev_sum = db.execute(
                "SELECT COALESCE(SUM(gross_dividend_cents), 0) AS total_gross, COUNT(*) AS cnt FROM ledger_events WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            if ev_sum is not None and int(ev_sum["cnt"]) > 0:
                total_gross = int(ev_sum["total_gross"])
                target_tax = tax_cents if tax_cents is not None else 0
                if target_tax > total_gross:
                    raise ValueError(f"红利税额（{_to_yuan(target_tax):.2f} 元）不能超过应得红利总额（{_to_yuan(total_gross):.2f} 元）")
                prev_st = db.execute(
                    "SELECT settled_gross_cents, deducted_tax_cents, cash_settled FROM dividend_settlements WHERE action_id = ?",
                    (action_id,),
                ).fetchone()
                prev_settled_gross = int(prev_st["settled_gross_cents"]) if prev_st is not None else 0
                prev_deducted_tax = int(prev_st["deducted_tax_cents"]) if prev_st is not None else 0
                if settle_now:
                    gross_delta = total_gross - prev_settled_gross
                    tax_delta = target_tax - prev_deducted_tax
                    cash_delta = gross_delta - tax_delta
                    if cash_delta != 0:
                        cash_now = int(db.execute("SELECT cash_cents FROM manual_account WHERE id = 1").fetchone()["cash_cents"])
                        if cash_now + cash_delta < 0:
                            raise ValueError(
                                f"当前可用现金不足以补扣红利税（需补扣 {_to_yuan(-cash_delta):.2f} 元，可用 {_to_yuan(cash_now):.2f} 元）"
                            )
                        db.execute("UPDATE manual_account SET cash_cents = ? WHERE id = 1", (cash_now + cash_delta,))
                    db.execute(
                        """
                        INSERT INTO dividend_settlements(
                            action_id, code, ex_date, pay_date, gross_dividend_cents, tax_cents,
                            settled_gross_cents, deducted_tax_cents, cash_settled, updated_at
                        )
                        VALUES(?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                        ON CONFLICT(action_id) DO UPDATE SET
                            pay_date = excluded.pay_date,
                            gross_dividend_cents = excluded.gross_dividend_cents,
                            tax_cents = excluded.tax_cents,
                            settled_gross_cents = excluded.settled_gross_cents,
                            deducted_tax_cents = excluded.deducted_tax_cents,
                            cash_settled = 1,
                            updated_at = excluded.updated_at
                        """,
                        (action_id, code, ex_date, pay_date, total_gross, tax_cents, total_gross, target_tax, _utc_now_iso()),
                    )
                    db.execute("UPDATE ledger_events SET cash_settled = 1 WHERE action_id = ?", (action_id,))
                else:
                    db.execute(
                        """
                        INSERT INTO dividend_settlements(
                            action_id, code, ex_date, pay_date, gross_dividend_cents, tax_cents,
                            settled_gross_cents, deducted_tax_cents, cash_settled, updated_at
                        )
                        VALUES(?, ?, ?, ?, ?, ?, 0, 0, 0, ?)
                        ON CONFLICT(action_id) DO UPDATE SET
                            pay_date = excluded.pay_date,
                            gross_dividend_cents = excluded.gross_dividend_cents,
                            tax_cents = excluded.tax_cents,
                            updated_at = excluded.updated_at
                        """,
                        (action_id, code, ex_date, pay_date, total_gross, tax_cents, _utc_now_iso()),
                    )
    return applied


def list_corporate_actions(db: sqlite3.Connection) -> list[dict]:
    if not _has_table(db, "corporate_actions"):
        return []
    rows = db.execute("SELECT * FROM corporate_actions ORDER BY ex_date DESC, id DESC").fetchall()
    return [
        {
            "id": int(r["id"]),
            "code": str(r["code"]),
            "announce_date": r["announce_date"],
            "record_date": r["record_date"],
            "ex_date": str(r["ex_date"]),
            "pay_date": r["pay_date"],
            "cash_per_10": _to_yuan(int(r["cash_per_10_cents"])),
            "bonus_per_10": float(r["bonus_per_10"]),
            "transfer_per_10": float(r["transfer_per_10"]),
            "tax": _to_yuan(int(r["tax_cents"])) if r["tax_cents"] is not None else None,
            "source_note": str(r["source_note"]),
        }
        for r in rows
    ]


def record_corporate_action(
    db: sqlite3.Connection,
    payload: dict,
    snapshot_or_none: dict | None = None,
) -> dict:
    """按公告登记单只证券分红送转事件，并对符合股权登记条件的手动持仓幂等对账。"""
    if not isinstance(payload, dict):
        raise ValueError("公司行动记录须为 JSON 对象")
    for req in ("code", "ex_date", "source_note"):
        if req not in payload:
            raise ValueError(f"公司行动缺少必填字段 {req}")
    code = _parse_symbol(payload["code"])
    ex_date = _parse_iso_day(payload["ex_date"], "除权除息日")
    announce_date = _parse_iso_day(payload["announce_date"], "公告日") if "announce_date" in payload and payload["announce_date"] is not None else None
    record_date = _parse_iso_day(payload["record_date"], "股权登记日") if "record_date" in payload and payload["record_date"] is not None else None
    pay_date = _parse_iso_day(payload["pay_date"], "红利到账日") if "pay_date" in payload and payload["pay_date"] is not None else None
    source_note = payload["source_note"]
    if not isinstance(source_note, str) or not source_note.strip():
        raise ValueError("请填写公告来源说明")

    def _non_neg(key: str) -> float:
        if key not in payload or payload[key] is None:
            return 0.0
        val = payload[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not isfinite(float(val)) or float(val) < 0.0:
            raise ValueError(f"{key} 必须为非负数值")
        return float(val)

    cash_per_10_cents = _to_cents(_non_neg("cash_per_10"))
    bonus_per_10 = _non_neg("bonus_per_10")
    transfer_per_10 = _non_neg("transfer_per_10")
    if cash_per_10_cents == 0 and bonus_per_10 == 0.0 and transfer_per_10 == 0.0:
        raise ValueError("现金分红、送股或转增至少需有一项大于 0")
    tax_cents: int | None = None
    if "tax" in payload and payload["tax"] is not None:
        tax_cents = _to_cents(_non_neg("tax"))

    existing = db.execute(
        "SELECT * FROM corporate_actions WHERE code = ? AND ex_date = ?",
        (code, ex_date),
    ).fetchone()
    tax_updated = False
    if existing is not None:
        core_same = (
            int(existing["cash_per_10_cents"]) == cash_per_10_cents
            and abs(float(existing["bonus_per_10"]) - bonus_per_10) <= 1e-9
            and abs(float(existing["transfer_per_10"]) - transfer_per_10) <= 1e-9
            and existing["pay_date"] == pay_date
        )
        if not core_same:
            raise ValueError(f"{code} 在 {ex_date} 已登记不同参数的公司行动，禁止覆盖历史对账记录")
        action_id = int(existing["id"])
        existing_tax = int(existing["tax_cents"]) if existing["tax_cents"] is not None else None
        if existing_tax != tax_cents:
            if tax_cents is None:
                raise ValueError(f"{code} 在 {ex_date} 已核实代扣税额，不能改回空白")
            # 允许在除权后或卖出补扣差别化红利税后补登/修订代扣税额，由账户级流水按差额补扣一次。
            db.execute(
                "UPDATE corporate_actions SET tax_cents = ?, source_note = ? WHERE id = ?",
                (tax_cents, source_note.strip(), action_id),
            )
            tax_updated = True
    else:
        action_id = int(
            db.execute(
                """
                INSERT INTO corporate_actions(
                    code, announce_date, record_date, ex_date, pay_date,
                    cash_per_10_cents, bonus_per_10, transfer_per_10, tax_cents, source_note, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (
                    code, announce_date, record_date, ex_date, pay_date,
                    cash_per_10_cents, bonus_per_10, transfer_per_10, tax_cents, source_note.strip(), _utc_now_iso(),
                ),
            ).fetchone()[0]
        )

    snap = _parse_snapshot(snapshot_or_none, require_prev=False) if snapshot_or_none is not None else None
    max_day_row = db.execute("SELECT MAX(day) AS max_day FROM ledger_days").fetchone()
    if snap is not None:
        current_day = snap.day
    elif max_day_row["max_day"] is not None:
        current_day = str(max_day_row["max_day"])
    else:
        current_day = ex_date
    applied = _apply_corporate_actions(db, current_day, snap)
    return {
        "id": action_id,
        "code": code,
        "ex_date": ex_date,
        "pay_date": pay_date,
        "cash_per_10": _to_yuan(cash_per_10_cents),
        "bonus_per_10": bonus_per_10,
        "transfer_per_10": transfer_per_10,
        "tax": _to_yuan(tax_cents) if tax_cents is not None else None,
        "tax_updated": tax_updated,
        "applied_events": applied,
    }


def account(db: sqlite3.Connection, snapshot_or_none: dict | None) -> dict:
    """读取手动模拟账户资产、持仓与委托记录；缺报价或未复权断层返回 None，绝不编造盈亏。"""
    snap = _parse_snapshot(snapshot_or_none, require_prev=False) if snapshot_or_none is not None else None
    if snap is not None:
        max_day_row = db.execute("SELECT MAX(day) AS max_day FROM ledger_days WHERE forward = 1").fetchone()
        if max_day_row["max_day"] is not None and snap.day < max_day_row["max_day"]:
            raise ValueError("估值快照日期早于账本最新实时结算日")
    acct = db.execute("SELECT cash_cents, position_cap_pct FROM manual_account WHERE id = 1").fetchone()
    if acct is None:
        raise RuntimeError("账本尚未初始化，请先调用 init_ledger")
    cash_cents = int(acct["cash_cents"])
    cap_pct = int(acct["position_cap_pct"])
    avail_cents = cash_cents - _reserved_buy_cents(db)

    lot_rows = db.execute(
        """
        SELECT id, code, name, acquired_date, quantity, cost_cents, last_date, last_close_cents, last_adj_factor, ex_rights_tainted
        FROM manual_lots
        WHERE quantity > 0
        ORDER BY code, id
        """
    ).fetchall()
    unresolved_lot_ids: set[int] = set()
    if _has_table(db, "manual_lot_breaks"):
        unresolved_lot_ids = {
            int(r[0]) for r in db.execute("SELECT DISTINCT lot_id FROM manual_lot_breaks WHERE resolved_action_id IS NULL")
        }

    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in lot_rows:
        grouped.setdefault(row["code"], []).append(row)

    positions: list[dict] = []
    costs_by_code: dict[str, float] = {}
    all_valued = True
    holdings_value_cents = 0

    for code, rows in grouped.items():
        total_qty = sum(int(r["quantity"]) for r in rows)
        costs_by_code[code] = _to_yuan(sum(int(r["cost_cents"]) for r in rows))
        q_bar = _quote_for_holding(snap, code) if snap is not None else None
        display_name = q_bar.name if q_bar is not None else str(rows[-1]["name"])

        tainted = any(int(r["ex_rights_tainted"]) == 1 or int(r["id"]) in unresolved_lot_ids for r in rows)
        if not tainted and snap is not None and q_bar is not None:
            tainted = any(
                not _lot_has_resolved_action(db, int(r["id"]), snap.day)
                and _has_ex_rights_break(
                    last_date=r["last_date"],
                    last_close_cents=int(r["last_close_cents"]),
                    last_adj_factor=r["last_adj_factor"],
                    snap=snap,
                    bar=q_bar,
                )
                for r in rows
            )

        if tainted:
            available_qty = 0
            market_value: float | None = None
            all_valued = False
        else:
            settled_qty = (
                sum(int(r["quantity"]) for r in rows if r["acquired_date"] <= snap.day)
                if snap is not None
                else total_qty
            )
            available_qty = max(0, settled_qty - _pending_qty(db, code, "sell"))
            if q_bar is None:
                market_value = None
                all_valued = False
            else:
                val_cents = total_qty * _to_cents(q_bar.close_p)
                holdings_value_cents += val_cents
                market_value = _to_yuan(val_cents)

        positions.append(
            {
                "code": code,
                "name": display_name,
                "quantity": total_qty,
                "available": available_qty,
                "market_value": market_value,
            }
        )

    net_receivable_cents = _net_receivable_dividend_cents(db)
    total_assets: float | None = (
        _to_yuan(cash_cents + holdings_value_cents + net_receivable_cents) if all_valued else None
    )
    position_weights: dict[str, dict] = {}
    for pos in positions:
        code = pos["code"]
        mv = pos["market_value"]
        actual_weight = (
            round(mv / total_assets, 6)
            if mv is not None and total_assets is not None and total_assets > 0
            else None
        )
        position_weights[code] = {
            "cost": costs_by_code[code],
            "planned_cap_pct": cap_pct,
            "actual_weight": actual_weight,
            "over_cap": actual_weight is not None and actual_weight > cap_pct / 100.0 + 1e-9,
        }
    orders = [
        _order_dict(row)
        for row in db.execute("SELECT * FROM manual_orders ORDER BY id DESC").fetchall()
    ]
    total_cost_cents = sum(int(r["cost_cents"]) for r in lot_rows)
    unrealized_capital_gain = (
        _to_yuan(holdings_value_cents - total_cost_cents)
        if all_valued
        else None
    )
    fee_row = db.execute(
        "SELECT COALESCE(SUM(fee_cents), 0) AS total FROM manual_orders WHERE status = 'filled'"
    ).fetchone()
    total_fees_cents = int(fee_row["total"]) if fee_row is not None else 0
    settled_div_cents = 0
    receivable_div_cents = 0
    verified_tax_cents = 0
    deducted_tax_cents = 0
    unverified_tax_events = 0
    if _has_table(db, "dividend_settlements"):
        for ev in db.execute(
            "SELECT gross_dividend_cents, tax_cents, settled_gross_cents, deducted_tax_cents, cash_settled FROM dividend_settlements"
        ).fetchall():
            g_c = int(ev["gross_dividend_cents"])
            t_c = int(ev["tax_cents"]) if ev["tax_cents"] is not None else None
            settled_div_cents += int(ev["settled_gross_cents"])
            deducted_tax_cents += int(ev["deducted_tax_cents"])
            if int(ev["cash_settled"]) == 0:
                receivable_div_cents += g_c
            if t_c is None:
                if g_c > 0:
                    unverified_tax_events += 1
            else:
                verified_tax_cents += t_c
    elif _has_table(db, "ledger_events"):
        for ev in db.execute("SELECT gross_dividend_cents, tax_cents, cash_settled FROM ledger_events").fetchall():
            g_c = int(ev["gross_dividend_cents"])
            t_c = int(ev["tax_cents"]) if ev["tax_cents"] is not None else None
            if t_c is None:
                if g_c > 0:
                    unverified_tax_events += 1
            else:
                verified_tax_cents += t_c
            if int(ev["cash_settled"]) == 1:
                settled_div_cents += g_c
                if t_c is not None:
                    deducted_tax_cents += t_c
            else:
                receivable_div_cents += g_c
    return {
        "as_of": snap.day if snap is not None else None,
        "cash": _to_yuan(cash_cents),
        "available_cash": _to_yuan(avail_cents),
        "total_assets": total_assets,
        "position_cap_pct": cap_pct,
        "position_weights": position_weights,
        "positions": positions,
        "orders": orders,
        "corporate_actions": list_corporate_actions(db),
        "pnl_breakdown": {
            "unrealized_capital_gain": unrealized_capital_gain,
            "settled_dividends": _to_yuan(settled_div_cents),
            "receivable_dividends": _to_yuan(receivable_div_cents),
            "net_receivable_dividends": _to_yuan(net_receivable_cents),
            "total_fees": _to_yuan(total_fees_cents),
            "verified_taxes": _to_yuan(verified_tax_cents),
            "deducted_taxes": _to_yuan(deducted_tax_cents),
            "unverified_tax_events": unverified_tax_events,
        },
    }


def _expire_stale_manual_orders(db: sqlite3.Connection, day: str, reason: str) -> None:
    db.execute(
        """
        UPDATE manual_orders
        SET status = 'expired', reserved_cents = 0, settled_date = ?, message = ?
        WHERE status = 'pending' AND submitted_date < ?
        """,
        (day, reason, day),
    )


def _expire_stale_auto_orders(db: sqlite3.Connection, day: str, reason: str) -> None:
    db.execute(
        """
        UPDATE auto_orders
        SET status = 'expired', settled_date = ?, message = ?
        WHERE status = 'pending' AND submitted_date < ?
        """,
        (day, reason, day),
    )


def _record_lot_break(db: sqlite3.Connection, lot_id: int, break_date: str) -> None:
    """为批次逐日登记除权断层；若该日已有公司行动对账事件，直接关联核销。"""
    resolved_id: int | None = None
    if _has_table(db, "ledger_events"):
        ev = db.execute(
            "SELECT action_id FROM ledger_events WHERE lot_id = ? AND ex_date = ? LIMIT 1",
            (lot_id, break_date),
        ).fetchone()
        if ev is not None:
            resolved_id = int(ev["action_id"])
    if not _has_table(db, "manual_lot_breaks"):
        if resolved_id is None:
            db.execute("UPDATE manual_lots SET ex_rights_tainted = 1 WHERE id = ?", (lot_id,))
        return
    existing = db.execute(
        "SELECT resolved_action_id FROM manual_lot_breaks WHERE lot_id = ? AND break_date = ?",
        (lot_id, break_date),
    ).fetchone()
    if existing is None:
        db.execute(
            "INSERT INTO manual_lot_breaks(lot_id, break_date, resolved_action_id) VALUES(?, ?, ?)",
            (lot_id, break_date, resolved_id),
        )
    elif existing["resolved_action_id"] is None and resolved_id is not None:
        db.execute(
            "UPDATE manual_lot_breaks SET resolved_action_id = ? WHERE lot_id = ? AND break_date = ?",
            (resolved_id, lot_id, break_date),
        )


def _refresh_manual_lots_continuity(db: sqlite3.Connection, snap: _Snapshot, *, is_gap: bool) -> None:
    """逐日记录存量持仓的除权断层：即使已处于未决状态也继续检查后续日期，严防连续两日除权被单条公告误解冻。"""
    lots = db.execute(
        "SELECT id, code, name, last_date, last_close_cents, last_adj_factor, ex_rights_tainted FROM manual_lots WHERE quantity > 0"
    ).fetchall()
    has_archives = _has_table(db, "archives")
    for lot in lots:
        lot_id = int(lot["id"])
        code = str(lot["code"])
        cur_name = str(lot["name"])
        cur_date = str(lot["last_date"])
        cur_close_cents = int(lot["last_close_cents"])
        cur_adj_factor = lot["last_adj_factor"]

        steps: list[tuple[_Snapshot, bool]] = []
        if has_archives and snap.previous_trading_date is not None and snap.previous_trading_date > cur_date:
            mid_rows = db.execute(
                "SELECT snapshot FROM archives WHERE day > ? AND day < ? ORDER BY day ASC",
                (cur_date, snap.day),
            ).fetchall()
            for mr in mid_rows:
                raw_snap = mr["snapshot"]
                snap_obj = json.loads(
                    zlib.decompress(bytes(raw_snap)) if isinstance(raw_snap, (bytes, bytearray, memoryview)) else raw_snap
                )
                steps.append((_parse_snapshot(snap_obj, require_prev=False), False))
        steps.append((snap, is_gap))

        for step_snap, step_is_gap in steps:
            bar = _quote_for_holding(step_snap, code)
            if bar is None:
                if step_is_gap and cur_adj_factor is None:
                    _record_lot_break(db, lot_id, step_snap.day)
                continue
            if _has_ex_rights_break(
                last_date=cur_date,
                last_close_cents=cur_close_cents,
                last_adj_factor=cur_adj_factor,
                snap=step_snap,
                bar=bar,
            ):
                _record_lot_break(db, lot_id, step_snap.day)
            if step_snap.day >= cur_date:
                cur_name = bar.name
                cur_date = step_snap.day
                cur_close_cents = _to_cents(bar.close_p)
                cur_adj_factor = bar.back_adjust_factor

        db.execute(
            "UPDATE manual_lots SET name = ?, last_date = ?, last_close_cents = ?, last_adj_factor = ? WHERE id = ?",
            (cur_name, cur_date, cur_close_cents, cur_adj_factor, lot_id),
        )
        _sync_lot_taint_flag(db, lot_id)


def _match_manual_orders_at_open(db: sqlite3.Connection, snap: _Snapshot, prev_day: str) -> None:
    pending = db.execute(
        "SELECT * FROM manual_orders WHERE status = 'pending' AND submitted_date = ? ORDER BY id ASC",
        (prev_day,),
    ).fetchall()
    for order in pending:
        oid = int(order["id"])
        code = str(order["code"])
        side = str(order["side"])
        qty = int(order["quantity"])
        bar = _quote_for_holding(snap, code)
        if bar is None:
            db.execute(
                "UPDATE manual_orders SET status = 'expired', reserved_cents = 0, settled_date = ?, message = ? WHERE id = ?",
                (snap.day, f"{snap.day} 缺少该股当日行情（如调出名单且无跟踪报价），保守不成交", oid),
            )
            continue

        if side == "buy":
            if code not in snap.stocks:
                db.execute(
                    "UPDATE manual_orders SET status = 'expired', reserved_cents = 0, settled_date = ?, message = ? WHERE id = ?",
                    (snap.day, f"{snap.day} 该股已不在当期成分名单内，新买单保守失效", oid),
                )
                continue
            ok, reason = _can_buy_at_open(bar, snap.day)
            if not ok:
                db.execute(
                    "UPDATE manual_orders SET status = 'expired', reserved_cents = 0, settled_date = ?, message = ? WHERE id = ?",
                    (snap.day, f"{snap.day} {reason}", oid),
                )
                continue
            price_cents = _to_cents(bar.open_p)
            gross_cents = qty * price_cents
            fee_cents = _fee_cents(gross_cents)
            total_cost = gross_cents + fee_cents
            acct_row = db.execute("SELECT cash_cents, position_cap_pct FROM manual_account WHERE id = 1").fetchone()
            cash_cents = int(acct_row["cash_cents"])
            cap_pct = int(acct_row["position_cap_pct"])
            if total_cost > cash_cents:
                db.execute(
                    "UPDATE manual_orders SET status = 'expired', reserved_cents = 0, settled_date = ?, message = ? WHERE id = ?",
                    (snap.day, f"{snap.day} 开盘价高于预估导致现金不足，保守不成交", oid),
                )
                continue
            new_cash_cents = cash_cents - total_cost
            db.execute("UPDATE manual_account SET cash_cents = ? WHERE id = 1", (new_cash_cents,))
            db.execute(
                """
                INSERT INTO manual_lots(code, name, acquired_date, quantity, cost_cents, last_date, last_close_cents, last_adj_factor, ex_rights_tainted)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (code, bar.name, snap.day, qty, total_cost, snap.day, _to_cents(bar.close_p), bar.back_adjust_factor),
            )
            msg = (
                f"{snap.day} 开盘按 {_to_yuan(price_cents):.2f} 元成交 {qty} 股，"
                f"模拟费用 {_to_yuan(fee_cents):.2f} 元（0.10% 估算）"
            )
            # 提交时按前收盘校验仓位上限，开盘跳空成交后实际占比可能超出计划上限，须在成交回执中明示。
            if cap_pct < 100:
                all_lots = db.execute(
                    "SELECT code, quantity, ex_rights_tainted FROM manual_lots WHERE quantity > 0"
                ).fetchall()
                stock_open_cents = 0
                known_holdings_open_cents = 0
                for lot in all_lots:
                    if int(lot["ex_rights_tainted"]) == 1:
                        continue
                    q_bar = _quote_for_holding(snap, str(lot["code"]))
                    if q_bar is None:
                        continue
                    lot_val = int(lot["quantity"]) * _to_cents(q_bar.open_p)
                    known_holdings_open_cents += lot_val
                    if str(lot["code"]) == code:
                        stock_open_cents += lot_val
                equity_open_cents = new_cash_cents + known_holdings_open_cents
                if equity_open_cents > 0 and stock_open_cents * 100 > equity_open_cents * cap_pct:
                    actual_pct = stock_open_cents / equity_open_cents * 100.0
                    msg += f"；开盘跳空后实际仓位 {actual_pct:.2f}%（超出提交时 {cap_pct}% 计划上限）"
            db.execute(
                """
                UPDATE manual_orders
                SET status = 'filled', reserved_cents = 0, settled_date = ?, fill_price_cents = ?, fee_cents = ?, message = ?
                WHERE id = ?
                """,
                (snap.day, price_cents, fee_cents, msg, oid),
            )
        else:
            lots = db.execute(
                "SELECT * FROM manual_lots WHERE code = ? AND quantity > 0 AND acquired_date < ? ORDER BY id ASC",
                (code, snap.day),
            ).fetchall()
            if any(int(l["ex_rights_tainted"]) == 1 for l in lots):
                db.execute(
                    "UPDATE manual_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                    (snap.day, f"{snap.day} 持仓发生除权除息且缺少送转派息明细，卖单失效以免编造盈亏", oid),
                )
                continue
            ok, reason = _can_sell_at_open(bar, snap.day)
            if not ok:
                db.execute(
                    "UPDATE manual_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                    (snap.day, f"{snap.day} {reason}", oid),
                )
                continue
            avail_qty = sum(int(l["quantity"]) for l in lots)
            if avail_qty < qty:
                db.execute(
                    "UPDATE manual_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                    (snap.day, f"{snap.day} T+1 可交割持仓不足，未成交", oid),
                )
                continue

            remaining = qty
            for lot in lots:
                if remaining == 0:
                    break
                lot_id = int(lot["id"])
                lot_qty = int(lot["quantity"])
                lot_cost = int(lot["cost_cents"])
                take = min(remaining, lot_qty)
                cost_cut = round(lot_cost * take / lot_qty)
                new_qty = lot_qty - take
                if new_qty == 0:
                    db.execute("DELETE FROM manual_lots WHERE id = ?", (lot_id,))
                else:
                    db.execute(
                        "UPDATE manual_lots SET quantity = ?, cost_cents = ? WHERE id = ?",
                        (new_qty, max(0, lot_cost - cost_cut), lot_id),
                    )
                remaining -= take

            price_cents = _to_cents(bar.open_p)
            gross_cents = qty * price_cents
            fee_cents = _fee_cents(gross_cents)
            proceeds = max(0, gross_cents - fee_cents)
            cash_cents = int(db.execute("SELECT cash_cents FROM manual_account WHERE id = 1").fetchone()["cash_cents"])
            db.execute("UPDATE manual_account SET cash_cents = ? WHERE id = 1", (cash_cents + proceeds,))
            msg = (
                f"{snap.day} 开盘按 {_to_yuan(price_cents):.2f} 元卖出 {qty} 股，"
                f"模拟费用 {_to_yuan(fee_cents):.2f} 元（0.10% 估算）"
            )
            db.execute(
                """
                UPDATE manual_orders
                SET status = 'filled', settled_date = ?, fill_price_cents = ?, fee_cents = ?, message = ?
                WHERE id = ?
                """,
                (snap.day, price_cents, fee_cents, msg, oid),
            )


def _record_auto(db: sqlite3.Connection, horizon: int, day: str, detail: str) -> None:
    db.execute("INSERT INTO auto_records(horizon, day, detail) VALUES(?, ?, ?)", (horizon, day, detail))


def _taint_auto_horizon_on_gap(db: sqlite3.Connection, horizon: int, day: str, note: str) -> None:
    open_period = db.execute(
        "SELECT id, status FROM auto_periods WHERE horizon = ? AND status IN ('entering', 'holding', 'exiting') ORDER BY id DESC LIMIT 1",
        (horizon,),
    ).fetchone()
    if open_period is not None:
        db.execute("UPDATE auto_periods SET status = 'unresolved' WHERE id = ?", (int(open_period["id"]),))
        db.execute("UPDATE auto_ledgers SET gap_tainted = 1 WHERE horizon = ?", (horizon,))
    else:
        db.execute("UPDATE auto_ledgers SET gap_tainted = 1 WHERE horizon = ?", (horizon,))
    _record_auto(db, horizon, day, note)


def _update_auto_drawdown(db: sqlite3.Connection, horizon: int, equity_cents: int) -> None:
    row = db.execute("SELECT peak_equity_cents, max_drawdown FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()
    peak = max(int(row["peak_equity_cents"]), equity_cents)
    dd = max(float(row["max_drawdown"]), 0.0 if peak <= 0 else 1.0 - (equity_cents / peak))
    db.execute(
        "UPDATE auto_ledgers SET peak_equity_cents = ?, max_drawdown = ?, has_equity_marks = 1 WHERE horizon = ?",
        (peak, dd, horizon),
    )


def _advance_single_auto_horizon(
    db: sqlite3.Connection,
    horizon: int,
    snap: _Snapshot,
    report: _Report,
    prev_day: str | None,
    *,
    can_match_prior: bool,
) -> None:
    notes: list[str] = []

    unresolved = db.execute(
        "SELECT id FROM auto_periods WHERE horizon = ? AND status = 'unresolved' LIMIT 1",
        (horizon,),
    ).fetchone()
    if unresolved is not None:
        _record_auto(db, horizon, snap.day, "存在缺行情、除权无明细或归档断档的未决持仓，暂停自动新委托")
        return

    # 1. 先检查在途持仓是否缺失当日报价或发生无明细除权（在开盘卖单撮合之前拦截，严防按除权后半价错卖编造亏损）。
    held_before = db.execute(
        "SELECT * FROM auto_lots WHERE horizon = ? AND quantity > 0 ORDER BY id ASC",
        (horizon,),
    ).fetchall()
    for lot in held_before:
        code = str(lot["code"])
        bar = _quote_for_holding(snap, code)
        if bar is None:
            db.execute("UPDATE auto_periods SET status = 'unresolved' WHERE id = ?", (int(lot["period_id"]),))
            db.execute(
                "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE horizon = ? AND status = 'pending'",
                (snap.day, f"{snap.day} 持仓 {code} 缺少当日行情，停止编造盈亏", horizon),
            )
            _record_auto(db, horizon, snap.day, f"持仓 {code} 调出成分且无跟踪报价，本期转为未决状态（不编造盈亏）")
            return
        if _has_ex_rights_break(
            last_date=str(lot["last_date"]),
            last_close_cents=int(lot["last_close_cents"]),
            last_adj_factor=lot["last_adj_factor"],
            snap=snap,
            bar=bar,
        ):
            db.execute("UPDATE auto_periods SET status = 'unresolved' WHERE id = ?", (int(lot["period_id"]),))
            db.execute(
                "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE horizon = ? AND status = 'pending'",
                (snap.day, f"{snap.day} 持仓 {code} 发生除权除息且缺少送转派息明细，停止撮合", horizon),
            )
            _record_auto(db, horizon, snap.day, f"持仓 {code} 发生除权除息且缺分红送转明细，本期转为未决状态（不编造盈亏）")
            return

    # 2. 若连续实时运行，按今日开盘价撮合上一交易日盘后生成的自动委托。
    if can_match_prior and prev_day is not None:
        pending_orders = db.execute(
            "SELECT * FROM auto_orders WHERE horizon = ? AND status = 'pending' AND submitted_date = ? ORDER BY id ASC",
            (horizon, prev_day),
        ).fetchall()
        for order in pending_orders:
            oid = int(order["id"])
            pid = int(order["period_id"])
            code = str(order["code"])
            side = str(order["side"])
            qty = int(order["quantity"])
            bar = _quote_for_holding(snap, code)
            if bar is None:
                db.execute(
                    "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                    (snap.day, f"{snap.day} 缺少行情未成交", oid),
                )
                notes.append(f"{code} 缺行情未买进")
                continue

            if side == "buy":
                if code not in snap.stocks:
                    db.execute(
                        "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                        (snap.day, f"{snap.day} 已调出成分名单未买进", oid),
                    )
                    notes.append(f"{code} 调出名单放弃买入")
                    continue
                ok, reason = _can_buy_at_open(bar, snap.day)
                if not ok:
                    db.execute(
                        "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                        (snap.day, reason, oid),
                    )
                    notes.append(f"{code} 开盘未买进（{reason}）")
                    continue
                price_cents = _to_cents(bar.open_p)
                gross = qty * price_cents
                fee = _fee_cents(gross)
                total_cost = gross + fee
                cash_cents = int(
                    db.execute("SELECT cash_cents FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()["cash_cents"]
                )
                if total_cost > cash_cents:
                    db.execute(
                        "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                        (snap.day, "开盘跳空后预算现金不足未成交", oid),
                    )
                    notes.append(f"{code} 开盘跳空超出预算未买进")
                    continue
                db.execute("UPDATE auto_ledgers SET cash_cents = ? WHERE horizon = ?", (cash_cents - total_cost, horizon))
                db.execute(
                    """
                    INSERT INTO auto_lots(horizon, period_id, code, name, acquired_date, quantity, held_sessions, last_date, last_close_cents, last_adj_factor)
                    VALUES(?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (horizon, pid, code, bar.name, snap.day, qty, snap.day, _to_cents(bar.close_p), bar.back_adjust_factor),
                )
                db.execute(
                    "UPDATE auto_orders SET status = 'filled', settled_date = ?, fill_price_cents = ?, fee_cents = ?, message = ? WHERE id = ?",
                    (snap.day, price_cents, fee, "开盘买入成交", oid),
                )
                notes.append(f"开盘买入 {code} {qty} 股（{_to_yuan(price_cents):.2f} 元）")
            else:
                ok, reason = _can_sell_at_open(bar, snap.day)
                if not ok:
                    db.execute(
                        "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                        (snap.day, reason, oid),
                    )
                    notes.append(f"{code} 到期卖出受阻顺延（{reason}）")
                    continue
                lot = db.execute(
                    "SELECT * FROM auto_lots WHERE horizon = ? AND period_id = ? AND code = ? AND acquired_date < ? LIMIT 1",
                    (horizon, pid, code, snap.day),
                ).fetchone()
                if lot is None or int(lot["quantity"]) != qty:
                    db.execute(
                        "UPDATE auto_orders SET status = 'expired', settled_date = ?, message = ? WHERE id = ?",
                        (snap.day, "无可交割对应批次", oid),
                    )
                    continue
                price_cents = _to_cents(bar.open_p)
                gross = qty * price_cents
                fee = _fee_cents(gross)
                proceeds = max(0, gross - fee)
                cash_cents = int(
                    db.execute("SELECT cash_cents FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()["cash_cents"]
                )
                db.execute("UPDATE auto_ledgers SET cash_cents = ? WHERE horizon = ?", (cash_cents + proceeds, horizon))
                db.execute("DELETE FROM auto_lots WHERE id = ?", (int(lot["id"]),))
                db.execute(
                    "UPDATE auto_orders SET status = 'filled', settled_date = ?, fill_price_cents = ?, fee_cents = ?, message = ? WHERE id = ?",
                    (snap.day, price_cents, fee, "开盘到期退出成交", oid),
                )
                notes.append(f"开盘卖出 {code} {qty} 股（{_to_yuan(price_cents):.2f} 元）")

    # 3. 更新本期状态、持有交易日计数及收盘市值回撤。
    active = db.execute(
        "SELECT * FROM auto_periods WHERE horizon = ? AND status IN ('entering', 'holding', 'exiting') ORDER BY id DESC LIMIT 1",
        (horizon,),
    ).fetchone()

    if active is not None:
        pid = int(active["id"])
        p_status = str(active["status"])
        rem_lots = db.execute(
            "SELECT * FROM auto_lots WHERE horizon = ? AND period_id = ? AND quantity > 0 ORDER BY id ASC",
            (horizon, pid),
        ).fetchall()
        rem_pending = db.execute(
            "SELECT COUNT(*) AS cnt FROM auto_orders WHERE horizon = ? AND period_id = ? AND status = 'pending'",
            (horizon, pid),
        ).fetchone()["cnt"]

        if p_status == "entering" and rem_pending == 0 and len(rem_lots) == 0:
            cash_now = int(
                db.execute("SELECT cash_cents FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()["cash_cents"]
            )
            db.execute(
                "UPDATE auto_periods SET status = 'completed', end_equity_cents = ?, exit_date = ? WHERE id = ?",
                (cash_now, snap.day, pid),
            )
            _update_auto_drawdown(db, horizon, cash_now)
            notes.append("本期候选开盘均未成交，留现结清（净收益 0.00%）")
            active = None
        elif p_status == "exiting" and rem_pending == 0 and len(rem_lots) == 0:
            cash_now = int(
                db.execute("SELECT cash_cents FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()["cash_cents"]
            )
            db.execute(
                "UPDATE auto_periods SET status = 'completed', end_equity_cents = ?, exit_date = ? WHERE id = ?",
                (cash_now, snap.day, pid),
            )
            _update_auto_drawdown(db, horizon, cash_now)
            notes.append("本期持仓已全部退出结清")
            active = None
        elif len(rem_lots) > 0:
            if p_status == "entering":
                db.execute("UPDATE auto_periods SET status = 'holding' WHERE id = ?", (pid,))
            market_cents = 0
            min_sessions = 10**9
            for lot in rem_lots:
                bar = _quote_for_holding(snap, str(lot["code"]))
                if bar is None:
                    db.execute("UPDATE auto_periods SET status = 'unresolved' WHERE id = ?", (pid,))
                    _record_auto(db, horizon, snap.day, "持仓收盘缺报价，转为未决")
                    return
                sessions = int(lot["held_sessions"]) + 1
                min_sessions = min(min_sessions, sessions)
                close_cents = _to_cents(bar.close_p)
                market_cents += int(lot["quantity"]) * close_cents
                db.execute(
                    "UPDATE auto_lots SET name = ?, held_sessions = ?, last_date = ?, last_close_cents = ?, last_adj_factor = ? WHERE id = ?",
                    (bar.name, sessions, snap.day, close_cents, bar.back_adjust_factor, int(lot["id"])),
                )
            cash_now = int(
                db.execute("SELECT cash_cents FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()["cash_cents"]
            )
            _update_auto_drawdown(db, horizon, cash_now + market_cents)

            if min_sessions >= horizon:
                db.execute("UPDATE auto_periods SET status = 'exiting' WHERE id = ?", (pid,))
                for lot in rem_lots:
                    db.execute(
                        """
                        INSERT INTO auto_orders(horizon, period_id, submitted_date, code, name, side, quantity, status, message)
                        VALUES(?, ?, ?, ?, ?, 'sell', ?, 'pending', '持有期满，待下一交易日开盘退出')
                        """,
                        (horizon, pid, snap.day, str(lot["code"]), str(lot["name"]), int(lot["quantity"])),
                    )
                notes.append(f"持满 {min_sessions}/{horizon} 个交易日，已生成下一交易日开盘退出卖单")
            else:
                notes.append(f"持仓观察第 {min_sessions}/{horizon} 个交易日（期内排名波动不提前换仓）")

    # 4. 若当前无在途周期，则仅按日报中 decision == 'consider' 的前三候选按当日冻结预算生成下一交易日开盘买单。
    if active is None:
        considers = [
            cand
            for cand in report.rankings[horizon]
            if cand.rank <= AUTO_MAX_SLOTS and cand.decision == "consider"
        ][:AUTO_MAX_SLOTS]
        if not considers:
            notes.append("今日无「考虑买入」候选，保持空仓")
        else:
            cash_now = int(
                db.execute("SELECT cash_cents FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()["cash_cents"]
            )
            planned = []
            for cand in considers:
                if cand.code not in snap.stocks:
                    continue
                bar = snap.stocks[cand.code]
                if bar.is_st:
                    continue
                weight = AUTO_SLOT_PCT/100 if report.allocation is None else report.allocation[horizon][cand.code]
                unit_cost_cents = _to_cents(bar.close_p)
                slot_budget_cents, qty = _size_buy(cash_now, weight, unit_cost_cents, cand.code)
                if qty >= _min_buy_lot(cand.code):
                    planned.append((cand, qty, slot_budget_cents, unit_cost_cents))

            if not planned:
                notes.append("「考虑买入」候选因整手门槛或风险警示未生成有效委托，保持空仓")
            else:
                new_pid = int(
                    db.execute(
                        "INSERT INTO auto_periods(horizon, signal_date, status, start_equity_cents) VALUES(?, ?, 'entering', ?) RETURNING id",
                        (horizon, snap.day, cash_now),
                    ).fetchone()[0]
                )
                labels = []
                for cand, qty, budget, price in planned:
                    order_id = int(
                        db.execute(
                            """
                            INSERT INTO auto_orders(horizon, period_id, submitted_date, code, name, side, quantity, status, message)
                            VALUES(?, ?, ?, ?, ?, 'buy', ?, 'pending', '按当日冻结预算生成下一交易日开盘买单')
                            RETURNING id
                            """,
                            (horizon, new_pid, snap.day, cand.code, cand.name, qty),
                        ).fetchone()[0]
                    )
                    db.execute('INSERT INTO auto_sizing VALUES(?,?,?)',(order_id,budget,price))
                    labels.append(f"{cand.code}({qty}股)")
                notes.append(f"按当日冻结预算登记新周期买单：{'、'.join(labels)}")

    _record_auto(db, horizon, snap.day, "；".join(notes))


def advance(
    db: sqlite3.Connection,
    snapshot: dict,
    report: dict,
    *,
    forward: bool,
    consecutive: bool,
    include_manual: bool = True,
    include_auto: bool = True,
) -> dict:
    """推进单日账本：仅在当日晚真实连续前瞻运行时撮合前序委托并生成新自动委托；重跑幂等。"""
    if type(forward) is not bool or type(consecutive) is not bool:
        raise ValueError("forward 与 consecutive 必须为布尔值")
    if type(include_manual) is not bool or type(include_auto) is not bool or (not include_manual and not include_auto):
        raise ValueError("include_manual 与 include_auto 须为布尔值且至少开启一项")
    snap = _parse_snapshot(snapshot, require_prev=True)
    rep = _parse_report(report, snap.day)
    if snap.previous_trading_date is None:
        raise ValueError("推进账本需要 previous_trading_date")
    prev_day = snap.previous_trading_date

    existing = db.execute("SELECT day, forward, consecutive FROM ledger_days WHERE day = ?", (snap.day,)).fetchone()
    if existing is not None:
        return {"date": snap.day, "already_advanced": True, "forward": bool(existing["forward"])}

    latest_forward_row = db.execute("SELECT MAX(day) AS max_day FROM ledger_days WHERE forward = 1").fetchone()
    latest_forward_day = latest_forward_row["max_day"]
    if forward and latest_forward_day is not None and snap.day < latest_forward_day:
        raise ValueError(f"实时前瞻归档日期 {snap.day} 不能早于已有实时归档 {latest_forward_day}")

    has_prior_forward = (
        db.execute("SELECT 1 FROM ledger_days WHERE forward = 1 AND day < ? LIMIT 1", (snap.day,)).fetchone()
        is not None
    )
    if not forward and not has_prior_forward:
        # 启用实时前瞻之前的纯历史回填：绝不生成自动模拟实绩，仅清理早于该日的残留挂单（若存在）。
        if include_manual:
            _expire_stale_manual_orders(db, snap.day, f"{snap.day} 为历史补算而非实时运行，前序委托不补撮合")
        if include_auto:
            _expire_stale_auto_orders(db, snap.day, f"{snap.day} 为历史补算，不补撮合")
        db.execute(
            "INSERT INTO ledger_days(day, prev_day, forward, consecutive, recorded_at) VALUES(?, ?, 0, ?, ?)",
            (snap.day, prev_day, int(consecutive), _utc_now_iso()),
        )
        return {"date": snap.day, "already_advanced": False, "forward": False, "gap": False}

    latest_ledger_row = db.execute("SELECT MAX(day) AS max_day FROM ledger_days").fetchone()
    latest_ledger_day = latest_ledger_row["max_day"]
    if not forward and latest_ledger_day is not None and snap.day < str(latest_ledger_day):
        # 晚于该日的交易日已先完成归档：此处为事后补录旧漏跑日，只登记回填留痕与更早挂单失效，绝不干扰后续已发生账本状态。
        reason = f"{snap.day} 为事后补录的历史回填日，不回写或改写后续交易日账本"
        if include_manual:
            _expire_stale_manual_orders(db, snap.day, reason)
        if include_auto:
            _expire_stale_auto_orders(db, snap.day, reason)
        db.execute(
            "INSERT INTO ledger_days(day, prev_day, forward, consecutive, recorded_at) VALUES(?, ?, 0, ?, ?)",
            (snap.day, prev_day, int(consecutive), _utc_now_iso()),
        )
        return {"date": snap.day, "already_advanced": False, "forward": False, "gap": True}

    if not forward:
        # 启用实时前瞻之后发生的事后历史补算：绝不回写成交，失效前序委托并明确标记实绩缺口。
        reason = f"{snap.day} 为事后历史补算（非当日晚实时运行），委托保守失效不补撮合"
        if include_manual:
            _expire_stale_manual_orders(db, snap.day, reason)
            _refresh_manual_lots_continuity(db, snap, is_gap=False)
        if include_auto:
            _expire_stale_auto_orders(db, snap.day, reason)
            for h in HORIZONS:
                _taint_auto_horizon_on_gap(
                    db, h, snap.day, f"当日为历史回补归档而非实时运行，拒绝回写成交并标记实绩缺口"
                )
        db.execute(
            "INSERT INTO ledger_days(day, prev_day, forward, consecutive, recorded_at) VALUES(?, ?, 0, ?, ?)",
            (snap.day, prev_day, int(consecutive), _utc_now_iso()),
        )
        return {"date": snap.day, "already_advanced": False, "forward": False, "gap": True}

    last_prior = db.execute(
        "SELECT day, forward FROM ledger_days WHERE day < ? ORDER BY day DESC LIMIT 1",
        (snap.day,),
    ).fetchone()
    prev_record = db.execute("SELECT forward FROM ledger_days WHERE day = ?", (prev_day,)).fetchone()

    def _has_pending_before(cutoff: str) -> bool:
        parts = []
        args: list[str] = []
        if include_manual:
            parts.append("SELECT 1 FROM manual_orders WHERE status = 'pending' AND submitted_date < ?")
            args.append(cutoff)
        if include_auto:
            parts.append("SELECT 1 FROM auto_orders WHERE status = 'pending' AND submitted_date < ?")
            args.append(cutoff)
        return db.execute(" UNION ALL ".join(parts) + " LIMIT 1", tuple(args)).fetchone() is not None

    has_pending_prior = _has_pending_before(snap.day)
    has_older_than_prev = _has_pending_before(prev_day)

    is_gap = False
    if has_older_than_prev:
        is_gap = True
    elif has_prior_forward:
        if (
            not consecutive
            or last_prior is None
            or str(last_prior["day"]) != prev_day
            or int(last_prior["forward"]) != 1
            or (prev_record is not None and int(prev_record["forward"]) != 1)
        ):
            is_gap = True
    elif has_pending_prior and not consecutive:
        is_gap = True

    if is_gap:
        gap_msg = f"{snap.day} 前存在漏跑或非实时回补缺口（上一交易日 {prev_day} 未连续实时运行），委托失效不补撮合"
        if include_manual:
            _expire_stale_manual_orders(db, snap.day, gap_msg)
            _apply_corporate_actions(db, snap.day, snap)
            _refresh_manual_lots_continuity(db, snap, is_gap=True)
        if include_auto:
            _expire_stale_auto_orders(db, snap.day, gap_msg)
            for h in HORIZONS:
                _taint_auto_horizon_on_gap(
                    db, h, snap.day, f"检测到实绩归档缺口（上一交易日 {prev_day} 未连续实时运行），前序委托不撮合并标记缺口"
                )
        db.execute(
            "INSERT INTO ledger_days(day, prev_day, forward, consecutive, recorded_at) VALUES(?, ?, 1, ?, ?)",
            (snap.day, prev_day, int(consecutive), _utc_now_iso()),
        )
        return {"date": snap.day, "already_advanced": False, "forward": True, "gap": True}

    can_match_prior = consecutive and (has_prior_forward or has_pending_prior)
    if include_manual:
        # 先对已登记公告的公司行动对账，再核验存量手动持仓除权连续性，防止除权日按旧股数半价错卖。
        _apply_corporate_actions(db, snap.day, snap)
        _refresh_manual_lots_continuity(db, snap, is_gap=False)
        if can_match_prior:
            _match_manual_orders_at_open(db, snap, prev_day)
        _refresh_manual_lots_continuity(db, snap, is_gap=False)

    if include_auto:
        for h in HORIZONS:
            _advance_single_auto_horizon(db, h, snap, rep, prev_day, can_match_prior=can_match_prior)

    db.execute(
        "INSERT INTO ledger_days(day, prev_day, forward, consecutive, recorded_at) VALUES(?, ?, 1, ?, ?)",
        (snap.day, prev_day, int(consecutive), _utc_now_iso()),
    )
    return {"date": snap.day, "already_advanced": False, "forward": True, "gap": False}


def auto_summary(db: sqlite3.Connection, horizon: int) -> dict:
    """返回指定观察期前瞻自动模拟账本摘要；存在缺口、除权未决或尚未走完周期时不编造实绩收益。"""
    if type(horizon) is not int or horizon not in HORIZONS:
        raise ValueError("观察期应为 5、20 或 120 个交易日")

    state = db.execute("SELECT * FROM auto_ledgers WHERE horizon = ?", (horizon,)).fetchone()
    if state is None:
        raise RuntimeError("账本尚未初始化，请先调用 init_ledger")

    periods_rows = db.execute("SELECT status, end_equity_cents FROM auto_periods WHERE horizon = ? ORDER BY id ASC", (horizon,)).fetchall()
    total_periods = len(periods_rows)
    completed_rows = [r for r in periods_rows if r["status"] == "completed"]
    completed_count = len(completed_rows)
    has_unresolved = any(r["status"] == "unresolved" for r in periods_rows)
    gap_tainted = int(state["gap_tainted"]) == 1

    records = [
        {"date": str(row["day"]), "detail": str(row["detail"])}
        for row in db.execute(
            "SELECT day, detail FROM auto_records WHERE horizon = ? ORDER BY day DESC, id DESC",
            (horizon,),
        ).fetchall()
    ]

    if has_unresolved:
        net_return: float | None = None
        max_drawdown: float | None = None
        desc = (
            f"观察期 {horizon} 日前瞻自动账本存在在途归档缺口、调出缺报价或除权缺明细的未决周期，"
            "按保守原则暂停汇总收益率与最大回撤，不把补算或缺失数据当成实绩。"
        )
    else:
        if completed_count > 0:
            last_done_equity = int(completed_rows[-1]["end_equity_cents"])
            net_return = round(last_done_equity / STARTING_CASH_CENTS - 1.0, 6)
        else:
            net_return = None

        max_drawdown = round(float(state["max_drawdown"]), 6) if int(state["has_equity_marks"]) == 1 else None
        gap_prefix = "记录期间曾出现空仓归档缺口（缺口日已标记且未补算成交）；" if gap_tainted else ""
        desc = (
            f"{gap_prefix}仅记录启用后的当日收盘实时前瞻归档（历史回测与补算不计入）："
            f"仅对「考虑买入」按等权参考（单票上限 25%）生成下一交易日开盘买单，"
            f"持满 {horizon} 个交易日后生成下一交易日开盘卖单，单边费用按 0.10% 模拟估算。"
        )

    return {
        "horizon": horizon,
        "periods": total_periods,
        "completed": completed_count,
        "net_return": net_return,
        "max_drawdown": max_drawdown,
        "description": desc,
        "records": records,
    }
