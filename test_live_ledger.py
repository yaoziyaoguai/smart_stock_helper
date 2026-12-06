"""真实个人账本与三期限自动模拟账本的反例与契约测试。"""

from __future__ import annotations

import sqlite3
import unittest
from datetime import date, timedelta

import live_ledger as ledger


def connect_memory() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def tx(db: sqlite3.Connection):
    class _Tx:
        def __enter__(self):
            db.execute("BEGIN IMMEDIATE")
            return db

        def __exit__(self, exc_type, exc, tb):
            if exc_type is None:
                db.commit()
            else:
                db.rollback()

    return _Tx()


def make_bar(
    code: str = "sh.600000",
    *,
    name: str | None = None,
    open_p: float | None = None,
    high_p: float | None = None,
    low_p: float | None = None,
    close_p: float = 10.0,
    prev_close: float | None = None,
    tradable: bool = True,
    is_st: bool = False,
    volume: float = 100_000.0,
    back_adjust_factor: float | None = None,
) -> dict:
    actual_open = close_p if open_p is None else open_p
    actual_high = max(actual_open, close_p) + 0.5 if high_p is None else high_p
    actual_low = max(0.01, min(actual_open, close_p) - 0.5) if low_p is None else low_p
    actual_prev = close_p if prev_close is None else prev_close
    row = {
        "code": code,
        "name": code if name is None else name,
        "open": actual_open,
        "high": actual_high,
        "low": actual_low,
        "close": close_p,
        "previous_close": actual_prev,
        "tradable": tradable,
        "is_st": is_st,
        "volume": volume,
        "history": [],
    }
    if back_adjust_factor is not None:
        row["back_adjust_factor"] = back_adjust_factor
    return row


def make_day(
    index: int,
    stocks: list[dict],
    *,
    decisions: dict[str, list[tuple[str, str]]] | None = None,
    tracking_quotes: list[dict] | None = None,
) -> tuple[dict, dict]:
    current = date(2026, 3, 2) + timedelta(days=index)
    prev = date(2026, 3, 2) + timedelta(days=index - 1)
    snap: dict = {
        "date": current.isoformat(),
        "previous_trading_date": prev.isoformat(),
        "stocks": stocks,
    }
    if tracking_quotes is not None:
        snap["tracking_quotes"] = tracking_quotes
    names = {s["code"]: s["name"] for s in stocks}
    rankings: dict[str, list[dict]] = {"5": [], "20": [], "120": []}
    if decisions is not None:
        for h_key, items in decisions.items():
            rankings[h_key] = [
                {
                    "code": code,
                    "name": names.get(code, code),
                    "rank": rank,
                    "decision": dec,
                    "reason": f"测试依据 {h_key}日 #{rank} {dec}",
                }
                for rank, (code, dec) in enumerate(items, start=1)
            ]
    report = {"date": current.isoformat(), "rankings": rankings}
    return snap, report


class CounterexampleBackfillAndGapTests(unittest.TestCase):
    def setUp(self):
        self.db = connect_memory()
        self.addCleanup(self.db.close)
        with tx(self.db):
            ledger.init_ledger(self.db)

    def test_backfill_never_creates_auto_trades_or_matches_pending_orders(self):
        # 纯历史回填即使报告出现 consider，也绝不能写入自动实绩账本。
        s0, r0 = make_day(
            0,
            [make_bar("sh.600000")],
            decisions={"5": [("sh.600000", "consider")]},
        )
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=False, consecutive=False)
        summary5 = ledger.auto_summary(self.db, 5)
        self.assertEqual(summary5["periods"], 0)
        self.assertEqual(summary5["completed"], 0)
        self.assertIsNone(summary5["net_return"])
        self.assertIsNone(summary5["max_drawdown"])

        # 第 1 日晚真实前瞻运行：生成自动买单并提交一笔手动买单。
        s1, r1 = make_day(
            1,
            [make_bar("sh.600000")],
            decisions={"5": [("sh.600000", "consider")]},
        )
        with tx(self.db):
            ledger.advance(self.db, s1, r1, forward=True, consecutive=False)
            order = ledger.place_order(self.db, s1, "sh.600000", "buy", 200)
        self.assertEqual(order["status"], "pending")
        self.assertEqual(ledger.auto_summary(self.db, 5)["periods"], 1)

        # 第 2 日晚漏跑，事后以 forward=False 补算第 2 日：前序手动与自动委托必须失效而非回补成交。
        s2, r2 = make_day(2, [make_bar("sh.600000", open_p=9.8, close_p=10.4)])
        with tx(self.db):
            ledger.advance(self.db, s2, r2, forward=False, consecutive=True)
        acct = ledger.account(self.db, s2)
        self.assertEqual(acct["cash"], 100_000.0)
        self.assertEqual(acct["available_cash"], 100_000.0)
        self.assertEqual(acct["positions"], [])
        self.assertEqual(acct["orders"][0]["status"], "expired")

        # 第 3 日晚恢复实时运行，调用方因第 2 日已有回填归档而传入 consecutive=True：
        # 账本仍须识别第 2 日并非 forward 实时运行，标记缺口且绝不错位撮合旧单。
        s3, r3 = make_day(3, [make_bar("sh.600000", open_p=10.4, close_p=10.6, prev_close=10.4)])
        with tx(self.db):
            ledger.advance(self.db, s3, r3, forward=True, consecutive=True)
        auto5 = ledger.auto_summary(self.db, 5)
        self.assertIsNone(auto5["net_return"])
        self.assertTrue(any("缺口" in rec["detail"] or "回补" in rec["detail"] for rec in auto5["records"]))

    def test_missed_day_while_holding_marks_auto_unresolved_and_expires_orders(self):
        s0, r0 = make_day(
            0,
            [make_bar("sh.600000")],
            decisions={"5": [("sh.600000", "consider")]},
        )
        s1, r1 = make_day(1, [make_bar("sh.600000")])
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
            ledger.advance(self.db, s1, r1, forward=True, consecutive=True)
            sell_order = ledger.place_order(self.db, s1, "sh.600000", "backup_fail" if False else "buy", 100)
        self.assertEqual(sell_order["status"], "pending")

        # 跳过 day=2，直接跑 day=3（consecutive=False）：在途持仓因漏跑断档不得编造实绩净值。
        s3, r3 = make_day(3, [make_bar("sh.600000", open_p=10.5, close_p=10.8)])
        with tx(self.db):
            ledger.advance(self.db, s3, r3, forward=True, consecutive=False)
        acct = ledger.account(self.db, s3)
        self.assertEqual(acct["orders"][0]["status"], "expired")
        auto5 = ledger.auto_summary(self.db, 5)
        self.assertIsNone(auto5["net_return"])
        self.assertIsNone(auto5["max_drawdown"])


class CounterexampleExecutionAndRulesTests(unittest.TestCase):
    def setUp(self):
        self.db = connect_memory()
        self.addCleanup(self.db.close)
        with tx(self.db):
            ledger.init_ledger(self.db)

    def test_next_open_fill_t_plus_1_fees_and_cancel_release(self):
        s0, r0 = make_day(0, [make_bar("sh.600000", close_p=10.0), make_bar("sz.000001", close_p=20.0)])
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
            o1 = ledger.place_order(self.db, s0, "sh.600000", "buy", 1000)

        # 下单当日尚未成交：预留 1000*10 + 10 元预估费 = 10010 元；未交割前不可卖出。
        acct0 = ledger.account(self.db, s0)
        self.assertEqual(acct0["cash"], 100_000.0)
        self.assertEqual(acct0["available_cash"], 89_990.0)
        self.assertEqual(acct0["positions"], [])
        with self.assertRaises(ValueError):
            with tx(self.db):
                ledger.place_order(self.db, s0, "sh.600000", "sell", 100)

        # 撤单立即释放可用现金，再次撤单报错。
        with tx(self.db):
            cancelled = ledger.cancel_order(self.db, o1["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(ledger.account(self.db, s0)["available_cash"], 100_000.0)
        with self.assertRaises(ValueError):
            with tx(self.db):
                ledger.cancel_order(self.db, o1["id"])
        with self.assertRaises(ValueError):
            with tx(self.db):
                ledger.cancel_order(self.db, 9999)

        # 重新提交买单，在下一交易日开盘价 10.20 成交（而非昨日收盘 10.00）。
        with tx(self.db):
            o2 = ledger.place_order(self.db, s0, "sh.600000", "buy", 1000)
        s1, r1 = make_day(
            1,
            [
                make_bar("sh.600000", open_p=10.2, high_p=10.6, low_p=10.0, close_p=10.5, prev_close=10.0),
                make_bar("sz.000001", close_p=20.0),
            ],
        )
        with tx(self.db):
            ledger.advance(self.db, s1, r1, forward=True, consecutive=True)
        acct1 = ledger.account(self.db, s1)
        # 买进本金 10200 + 费用 10.20 = 10210.20 -> 现金 89789.80；收盘市值 10500.00。
        self.assertEqual(acct1["cash"], 89_789.8)
        self.assertEqual(acct1["available_cash"], 89_789.8)
        self.assertEqual(acct1["total_assets"], 100_289.8)
        self.assertEqual(
            acct1["positions"],
            [{"code": "sh.600000", "name": "sh.600000", "quantity": 1000, "available": 1000, "market_value": 10_500.0}],
        )
        filled_row = next(o for o in acct1["orders"] if o["id"] == o2["id"])
        self.assertEqual(filled_row["status"], "filled")

        # Day 1 盘后挂卖 400 股（将于 Day 2 开盘 T+1 成交），剩余可卖立减为 600 股。
        with tx(self.db):
            ledger.place_order(self.db, s1, "sh.600000", "sell", 400)
        self.assertEqual(ledger.account(self.db, s1)["positions"][0]["available"], 600)
        with self.assertRaises(ValueError):
            with tx(self.db):
                ledger.place_order(self.db, s1, "sh.600000", "sell", 700)

        s2, r2 = make_day(
            2,
            [
                make_bar("sh.600000", open_p=10.4, high_p=10.8, low_p=10.2, close_p=10.5, prev_close=10.5),
                make_bar("sz.000001", close_p=20.0),
            ],
        )
        with tx(self.db):
            ledger.advance(self.db, s2, r2, forward=True, consecutive=True)
        acct2 = ledger.account(self.db, s2)
        # 卖出 400 * 10.40 = 4160.00，扣费 4.16 -> 净回款 4155.84 -> 现金 93945.64，剩 600 股。
        self.assertEqual(acct2["cash"], 93_945.64)
        self.assertEqual(acct2["positions"][0]["quantity"], 600)
        self.assertEqual(acct2["positions"][0]["available"], 600)

    def test_lot_size_star_board_200_and_25pct_capacity_cap(self):
        s0, r0 = make_day(
            0,
            [
                make_bar("sh.600000", close_p=10.0),
                make_bar("sh.688001", close_p=20.0),
                make_bar("sz.000002", close_p=10.0, is_st=True),
            ],
        )
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)

        for bad_qty in (0, -100, 150, True):
            with self.assertRaises((ValueError, TypeError)):
                with tx(self.db):
                    ledger.place_order(self.db, s0, "sh.600000", "buy", bad_qty)  # type: ignore[arg-type]

        # 科创板至少 200 股整手；ST 股保守拒绝新买单。
        with self.assertRaisesRegex(ValueError, "200"):
            with tx(self.db):
                ledger.place_order(self.db, s0, "sh.688001", "buy", 100)
        with self.assertRaisesRegex(ValueError, "ST"):
            with tx(self.db):
                ledger.place_order(self.db, s0, "sz.000002", "buy", 100)

        with tx(self.db):
            ledger.place_order(self.db, s0, "sh.688001", "buy", 200)
            # sh.600000 单票 25% 上限为 25,000 元（2500 股），先挂 2400 股通过，再加 200 股超限拒绝。
            ledger.place_order(self.db, s0, "sh.600000", "buy", 2400)
        with self.assertRaisesRegex(ValueError, "25%"):
            with tx(self.db):
                ledger.place_order(self.db, s0, "sh.600000", "buy", 200)

    def test_gap_up_fill_reports_planned_cap_vs_actual_position_weight(self):
        # 复现开盘跳空反例：前收 10.00 下单 2,500 股刚好命中 25% 上限（25,000 元），次日高开 10.80 成交后实际仓位升至 27.01%。
        s0, r0 = make_day(0, [make_bar("sh.600000", close_p=10.0)])
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
            order = ledger.place_order(self.db, s0, "sh.600000", "buy", 2500)
        self.assertEqual(order["status"], "pending")

        s1, r1 = make_day(
            1,
            [make_bar("sh.600000", open_p=10.80, high_p=10.90, low_p=10.70, close_p=10.80, prev_close=10.0)],
        )
        with tx(self.db):
            ledger.advance(self.db, s1, r1, forward=True, consecutive=True)
        acct = ledger.account(self.db, s1)
        self.assertEqual(acct["cash"], 72_973.0)
        self.assertEqual(acct["total_assets"], 99_973.0)
        self.assertEqual(acct["position_cap_pct"], 25)
        wt = acct["position_weights"]["sh.600000"]
        self.assertEqual(wt["cost"], 27_027.0)
        self.assertEqual(wt["planned_cap_pct"], 25)
        self.assertAlmostEqual(wt["actual_weight"], 27_000.0 / 99_973.0, places=5)
        self.assertTrue(wt["over_cap"])
        self.assertIn("27.01%", acct["orders"][0]["message"])
        self.assertIn("25%", acct["orders"][0]["message"])

    def test_star_board_200_plus_1_step_main_board_st_2026_07_06_and_byd_corporate_action(self):
        # 1) 科创板 200 股起按 1 股递增：生益电子 93.47 元、25% 上限（25,000 元）下可买 267 股，201 股与 267 股合法，268 股超限。
        s0, r0 = make_day(0, [make_bar("sh.688183", name="生益电子", close_p=93.47), make_bar("sz.002594", name="比亚迪", close_p=337.00)])
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
        sizing0 = ledger.max_buyable_shares(self.db, s0, "sh.688183")
        self.assertEqual(sizing0["status"], "affordable")
        self.assertEqual(sizing0["max_shares"], 267)
        with tx(self.db):
            o201 = ledger.place_order(self.db, s0, "sh.688183", "buy", 201)
            ledger.cancel_order(self.db, o201["id"])
            o267 = ledger.place_order(self.db, s0, "sh.688183", "buy", 267)
        self.assertEqual(o267["status"], "pending")
        # 挂单占用 267 股后，可新增买入立刻降为 0，且再买 200 股被拒绝。
        sizing_after = ledger.max_buyable_shares(self.db, s0, "sh.688183")
        self.assertEqual(sizing_after["max_shares"], 0)
        self.assertEqual(sizing_after["status"], "cap_occupied")
        with self.assertRaisesRegex(ValueError, "25%"):
            with tx(self.db):
                ledger.place_order(self.db, s0, "sh.688183", "buy", 200)
        with tx(self.db):
            ledger.cancel_order(self.db, o267["id"])
        with self.assertRaisesRegex(ValueError, "25%"):
            with tx(self.db):
                ledger.place_order(self.db, s0, "sh.688183", "buy", 268)

        # 2) 主板 ST 涨跌幅 2026-07-06 新规：同前收 10.00、开盘 9.45，2026-07-03 按 5%（跌停 9.50）拦截卖出，2026-07-06 按 10%（跌停 9.00）放行。
        self.assertIsNotNone(
            ledger.open_trade_block(
                code="sh.600001", open_p=9.45, previous_close=10.00,
                tradable=True, is_st=True, volume=1000.0, side="sell", day="2026-07-03",
            )
        )
        self.assertIsNone(
            ledger.open_trade_block(
                code="sh.600001", open_p=9.45, previous_close=10.00,
                tradable=True, is_st=True, volume=1000.0, side="sell", day="2026-07-06",
            )
        )

        # 3) 比亚迪 10送8转12派39.74 对账：100 股 -> 300 股 + 税前红利 397.40 元（含未来到账日应收 -> 到账日实收、重复导入幂等）。
        db_byd = connect_memory()
        self.addCleanup(db_byd.close)
        with tx(db_byd):
            ledger.init_ledger(db_byd)
            db_byd.execute("UPDATE manual_account SET position_cap_pct = 100 WHERE id = 1")
        snap_buy = {"date": "2025-07-25", "previous_trading_date": "2025-07-24", "stocks": [make_bar("sz.002594", name="比亚迪", close_p=337.00, prev_close=337.00, back_adjust_factor=1.0)]}
        rep_buy = {"date": "2025-07-25", "rankings": {"5": [], "20": [], "120": []}}
        snap_fill = {"date": "2025-07-28", "previous_trading_date": "2025-07-25", "stocks": [make_bar("sz.002594", name="比亚迪", open_p=337.00, close_p=337.00, prev_close=337.00, back_adjust_factor=1.0)]}
        rep_fill = {"date": "2025-07-28", "rankings": {"5": [], "20": [], "120": []}}
        snap_ex = {"date": "2025-07-29", "previous_trading_date": "2025-07-28", "stocks": [make_bar("sz.002594", name="比亚迪", open_p=111.01, high_p=112.0, low_p=110.5, close_p=111.42, prev_close=111.01, back_adjust_factor=3.0247)]}
        rep_ex = {"date": "2025-07-29", "rankings": {"5": [], "20": [], "120": []}}
        snap_pay = {"date": "2025-07-30", "previous_trading_date": "2025-07-29", "stocks": [make_bar("sz.002594", name="比亚迪", open_p=111.42, high_p=112.0, low_p=111.0, close_p=111.42, prev_close=111.42, back_adjust_factor=3.0247)]}
        rep_pay = {"date": "2025-07-30", "rankings": {"5": [], "20": [], "120": []}}
        with tx(db_byd):
            ledger.advance(db_byd, snap_buy, rep_buy, forward=True, consecutive=False)
            ledger.place_order(db_byd, snap_buy, "sz.002594", "buy", 100)
            ledger.advance(db_byd, snap_fill, rep_fill, forward=True, consecutive=True)
            ledger.advance(db_byd, snap_ex, rep_ex, forward=True, consecutive=True)
        # 未登记公告前维持除权未决（不编造 -66.94% 亏损）。
        acct_tainted = ledger.account(db_byd, snap_ex)
        self.assertIsNone(acct_tainted["total_assets"])
        self.assertEqual(ledger.max_buyable_shares(db_byd, snap_ex, "sz.002594")["status"], "unresolved")

        # 登记公告（设 pay_date=2025-07-30 检验应收 -> 实收转换，tax=None 标待核实）。
        action_payload = {
            "code": "sz.002594",
            "announce_date": "2025-07-22",
            "record_date": "2025-07-28",
            "ex_date": "2025-07-29",
            "pay_date": "2025-07-30",
            "cash_per_10": 39.74,
            "bonus_per_10": 8.0,
            "transfer_per_10": 12.0,
            "tax": None,
            "source_note": "比亚迪2024年度权益分派实施公告",
        }
        with tx(db_byd):
            ledger.record_corporate_action(db_byd, action_payload, snap_ex)
            # 重复导入完全幂等，绝不重复加股或加现金。
            dup = ledger.record_corporate_action(db_byd, action_payload, snap_ex)
        self.assertEqual(dup["applied_events"], [])
        acct_ex = ledger.account(db_byd, snap_ex)
        self.assertEqual(acct_ex["as_of"], "2025-07-29")
        self.assertEqual(acct_ex["positions"][0]["quantity"], 300)
        self.assertEqual(acct_ex["positions"][0]["market_value"], 33_426.0)
        self.assertEqual(acct_ex["pnl_breakdown"]["receivable_dividends"], 397.4)
        self.assertEqual(acct_ex["pnl_breakdown"]["settled_dividends"], 0.0)
        self.assertEqual(acct_ex["pnl_breakdown"]["unverified_tax_events"], 1)

        # 到账日推进后，397.40 元自动转为已到账现金。
        cash_before_pay = acct_ex["cash"]
        with tx(db_byd):
            ledger.advance(db_byd, snap_pay, rep_pay, forward=True, consecutive=True)
        acct_pay = ledger.account(db_byd, snap_pay)
        self.assertAlmostEqual(acct_pay["cash"], cash_before_pay + 397.40, places=2)
        self.assertEqual(acct_pay["pnl_breakdown"]["settled_dividends"], 397.4)
        self.assertEqual(acct_pay["pnl_breakdown"]["receivable_dividends"], 0.0)

    def test_locks_halts_and_deferred_exit_prevent_fabricated_profits(self):
        # 第 0 日信号触发自动买单与手动买单；第 1 日一字涨停（open == high > previous_close），均不得成交。
        s0, r0 = make_day(
            0,
            [make_bar("sh.600000", close_p=10.0)],
            decisions={"5": [("sh.600000", "consider")]},
        )
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
            ledger.place_order(self.db, s0, "sh.600000", "buy", 500)

        s1, r1 = make_day(
            1,
            [make_bar("sh.600000", open_p=11.0, high_p=11.0, low_p=11.0, close_p=11.0, prev_close=10.0)],
            decisions={"5": [("sh.600000", "consider")]},
        )
        with tx(self.db):
            ledger.advance(self.db, s1, r1, forward=True, consecutive=True)
        acct1 = ledger.account(self.db, s1)
        self.assertEqual(acct1["positions"], [])
        self.assertEqual(acct1["orders"][0]["status"], "expired")
        # 第一期自动买单锁板未成交：已完成 1 期、净收益精确为 0.0，且当晚可继续登记下一期。
        auto_after_lock = ledger.auto_summary(self.db, 5)
        self.assertEqual(auto_after_lock["completed"], 1)
        self.assertEqual(auto_after_lock["net_return"], 0.0)
        self.assertEqual(auto_after_lock["periods"], 2)

        # 第 2 日正常开盘买入第 2 期持仓；持有满 5 个交易日（day 2..6），day 6 盘后生成退出卖单。
        for d in range(2, 7):
            sd, rd = make_day(d, [make_bar("sh.600000", open_p=11.0, high_p=11.5, low_p=10.5, close_p=11.0, prev_close=11.0)])
            with tx(self.db):
                ledger.advance(self.db, sd, rd, forward=True, consecutive=True)
        self.assertEqual(ledger.auto_summary(self.db, 5)["completed"], 1)

        # 第 7 日一字跌停（open == low < previous_close），退出卖单不得按跌停假设全身而退，须顺延！
        s7, r7 = make_day(
            7,
            [make_bar("sh.600000", open_p=9.9, high_p=9.9, low_p=9.9, close_p=9.9, prev_close=11.0)],
            decisions={"5": [("sh.600000", "consider")]},
        )
        with tx(self.db):
            ledger.advance(self.db, s7, r7, forward=True, consecutive=True)
        self.assertEqual(ledger.auto_summary(self.db, 5)["completed"], 1)
        self.assertEqual(ledger.auto_summary(self.db, 5)["periods"], 2)

        # 第 8 日开板（open=9.5 > low=9.3），顺延卖单在开盘真实成交并结清第 2 期。
        s8, r8 = make_day(
            8,
            [make_bar("sh.600000", open_p=9.5, high_p=9.8, low_p=9.3, close_p=9.6, prev_close=9.9)],
        )
        with tx(self.db):
            ledger.advance(self.db, s8, r8, forward=True, consecutive=True)
        done = ledger.auto_summary(self.db, 5)
        self.assertEqual(done["completed"], 2)
        self.assertLess(done["net_return"], -0.02)
        self.assertGreater(done["max_drawdown"], 0.02)

    def test_open_execution_is_invariant_to_intraday_high_low_and_respects_board_limits(self):
        # 2023-12-01 华能国际反例：前收 7.71、开盘 7.72，无论当日最高 7.72 还是 7.73，开盘均未触及涨停 8.48，均可买入。
        for high_p in (7.72, 7.73):
            db = connect_memory()
            self.addCleanup(db.close)
            with tx(db):
                ledger.init_ledger(db)
            s0, r0 = make_day(0, [make_bar("sh.600011", close_p=7.71, prev_close=7.70)])
            s1, r1 = make_day(
                1,
                [make_bar("sh.600011", open_p=7.72, high_p=high_p, low_p=7.65, close_p=7.66, prev_close=7.71)],
            )
            with tx(db):
                ledger.advance(db, s0, r0, forward=True, consecutive=False)
                ledger.place_order(db, s0, "sh.600011", "buy", 1000)
                ledger.advance(db, s1, r1, forward=True, consecutive=True)
            acct = ledger.account(db, s1)
            self.assertEqual(acct["orders"][0]["status"], "filled")
            self.assertEqual(acct["positions"][0]["quantity"], 1000)

        # 板块与生效日期涨跌停核验：主板 ±10%、主板 ST ±5%、科创板 ±20%、创业板 2020-08-24 前后分界、ETF ±10% 三位小数、注册制新股前5日无限制。
        from decimal import Decimal
        self.assertEqual(ledger.price_limits("sh.600011", 7.71), (Decimal("6.94"), Decimal("8.48")))
        self.assertEqual(ledger.price_limits("sh.600745", 28.12, is_st=True), (Decimal("26.71"), Decimal("29.53")))
        self.assertEqual(ledger.price_limits("sh.688001", 20.00, is_st=True), (Decimal("16.00"), Decimal("24.00")))
        self.assertEqual(ledger.price_limits("sz.300001", 10.00, day="2020-08-21"), (Decimal("9.00"), Decimal("11.00")))
        self.assertEqual(ledger.price_limits("sz.300001", 10.00, day="2020-08-24"), (Decimal("8.00"), Decimal("12.00")))
        self.assertEqual(ledger.price_limits("sh.510300", 3.743, is_st=True), (Decimal("3.369"), Decimal("4.117")))
        self.assertEqual(ledger.price_limits("sz.001391", 10.00, unbounded_ipo=True), (None, None))
        self.assertIsNone(
            ledger.open_trade_block(
                code="sh.510300", open_p=3.750, previous_close=3.743,
                tradable=True, is_st=True, volume=1000, side="buy", day="2024-01-02",
            )
        )
        self.assertIsNotNone(
            ledger.open_trade_block(
                code="sh.510300", open_p=4.117, previous_close=3.743,
                tradable=True, is_st=False, volume=1000, side="buy", day="2024-01-02",
            )
        )


class CounterexampleValuationAndIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.db = connect_memory()
        self.addCleanup(self.db.close)
        with tx(self.db):
            ledger.init_ledger(self.db)

    def test_universe_exit_uses_tracking_quotes_or_returns_none_without_fabricating(self):
        s0, r0 = make_day(
            0,
            [make_bar("sh.600000", close_p=10.0), make_bar("sz.000001", close_p=20.0)],
            decisions={"5": [("sz.000001", "consider")]},
        )
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
            ledger.place_order(self.db, s0, "sz.000001", "buy", 500)
        self.assertEqual(set(ledger.tracked_codes(self.db)), {"sz.000001"})

        s1, r1 = make_day(1, [make_bar("sh.600000", close_p=10.0), make_bar("sz.000001", close_p=20.0)])
        with tx(self.db):
            ledger.advance(self.db, s1, r1, forward=True, consecutive=True)

        # Day 2：sz.000001 调出沪深300（不在 stocks），但存在于 tracking_quotes：可正常估值但禁止新买入。
        s2, r2 = make_day(
            2,
            [make_bar("sh.600000", close_p=10.0)],
            tracking_quotes=[make_bar("sz.000001", close_p=21.0, prev_close=20.0)],
        )
        with tx(self.db):
            ledger.advance(self.db, s2, r2, forward=True, consecutive=True)
        acct2 = ledger.account(self.db, s2)
        self.assertEqual(acct2["positions"][0]["market_value"], 10_500.0)
        self.assertEqual(acct2["total_assets"], 100_490.0)
        with self.assertRaises(ValueError):
            with tx(self.db):
                ledger.place_order(self.db, s2, "sz.000001", "buy", 100)

        # Day 3：sz.000001 连 tracking_quotes 也缺失：手动与自动账本均不得编造盈亏，返回 None。
        s3, r3 = make_day(3, [make_bar("sh.600000", close_p=10.0)])
        with tx(self.db):
            ledger.advance(self.db, s3, r3, forward=True, consecutive=True)
        acct3 = ledger.account(self.db, s3)
        self.assertIsNone(acct3["positions"][0]["market_value"])
        self.assertIsNone(acct3["total_assets"])
        self.assertIsNone(ledger.account(self.db, None)["total_assets"])
        auto5 = ledger.auto_summary(self.db, 5)
        self.assertIsNone(auto5["net_return"])
        self.assertIsNone(auto5["max_drawdown"])

    def test_ex_rights_discontinuity_without_corporate_action_data_returns_none(self):
        s0, r0 = make_day(
            0,
            [make_bar("sh.600000", close_p=20.0)],
            decisions={"5": [("sh.600000", "consider")]},
        )
        s1, r1 = make_day(1, [make_bar("sh.600000", open_p=20.0, high_p=20.5, low_p=19.5, close_p=20.0, prev_close=20.0)])
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
            ledger.place_order(self.db, s0, "sh.600000", "buy", 500)
            ledger.advance(self.db, s1, r1, forward=True, consecutive=True)
            sell_before_split = ledger.place_order(self.db, s1, "sh.600000", "sell", 500)

        # Day 2 发生 10送10 除权：昨收 20.0，今日除权前收变为 10.0、开盘 10.0，无送转派息明细。
        # 绝不能按旧 500 股 * 10.0 元编造 -5000 元亏损，原未除权卖单也须失效保护！
        s2, r2 = make_day(2, [make_bar("sh.600000", open_p=10.0, high_p=10.3, low_p=9.8, close_p=10.0, prev_close=10.0)])
        with tx(self.db):
            ledger.advance(self.db, s2, r2, forward=True, consecutive=True)
        acct2 = ledger.account(self.db, s2)
        self.assertEqual(acct2["cash"], 89_990.0)
        self.assertIsNone(acct2["positions"][0]["market_value"])
        self.assertEqual(acct2["positions"][0]["available"], 0)
        self.assertIsNone(acct2["total_assets"])
        order_row = next(o for o in acct2["orders"] if o["id"] == sell_before_split["id"])
        self.assertEqual(order_row["status"], "expired")
        auto5 = ledger.auto_summary(self.db, 5)
        self.assertIsNone(auto5["net_return"])
        self.assertIsNone(auto5["max_drawdown"])

    def test_three_horizons_independent_hold_buffer_and_idempotent_retry(self):
        # 5 日给 consider，20 日仅给 watch，120 日给另一只 consider；验证三套账本完全独立且幂等。
        stocks0 = [
            make_bar("sh.600000", close_p=10.0),
            make_bar("sh.600001", close_p=20.0),
            make_bar("sz.000001", close_p=10.0),
        ]
        s0, r0 = make_day(
            0,
            stocks0,
            decisions={
                "5": [("sh.600000", "consider"), ("sh.600001", "consider")],
                "20": [("sh.600000", "watch")],
                "120": [("sz.000001", "consider")],
            },
        )
        with tx(self.db):
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
            # 重复调用同一日 advance 与 init_ledger 必须完全幂等。
            ledger.init_ledger(self.db)
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)

        self.assertEqual(ledger.auto_summary(self.db, 5)["periods"], 1)
        self.assertEqual(ledger.auto_summary(self.db, 20)["periods"], 0)
        self.assertEqual(ledger.auto_summary(self.db, 120)["periods"], 1)

        # Day 1..5：即便 sh.600000 在第 3 日跌出前 3 变成 watch，期内也不提前换仓；满 5 日后于 Day 6 开盘退出。
        for d in range(1, 7):
            price_a = 10.0 + 0.2 * d
            stocks_d = [
                make_bar("sh.600000", open_p=price_a, high_p=price_a + 0.3, low_p=price_a - 0.3, close_p=price_a, prev_close=10.0 + 0.2 * (d - 1)),
                make_bar("sh.600001", open_p=20.0, high_p=20.5, low_p=19.5, close_p=20.0, prev_close=20.0),
                make_bar("sz.000001", open_p=10.0, high_p=10.5, low_p=9.5, close_p=10.0, prev_close=10.0),
            ]
            sd, rd = make_day(
                d,
                stocks_d,
                decisions={"5": [("sz.000001", "consider")], "20": [("sh.600000", "watch")], "120": []},
            )
            with tx(self.db):
                ledger.advance(self.db, sd, rd, forward=True, consecutive=True)
            if d == 3:
                self.assertEqual(ledger.auto_summary(self.db, 5)["completed"], 0)
            if d == 6:
                snap_before = ledger.auto_summary(self.db, 5)
                with tx(self.db):
                    ledger.advance(self.db, sd, rd, forward=True, consecutive=True)
                self.assertEqual(ledger.auto_summary(self.db, 5), snap_before)

        s5 = ledger.auto_summary(self.db, 5)
        s20 = ledger.auto_summary(self.db, 20)
        s120 = ledger.auto_summary(self.db, 120)
        # Day 6 开盘第 1 期结清，且 Day 6 收盘因 sz.000001 为 consider 自动开启第 2 期。
        self.assertEqual(s5["completed"], 1)
        self.assertEqual(s5["periods"], 2)
        self.assertGreater(s5["net_return"], 0.01)
        self.assertIsNotNone(s5["max_drawdown"])

        # 20 日始终只有 watch，保持 0 期；120 日仍在第 1 期持有中（completed=0, net_return=None）。
        self.assertEqual(s20["periods"], 0)
        self.assertIsNone(s20["net_return"])
        self.assertEqual(s120["periods"], 1)
        self.assertEqual(s120["completed"], 0)
        self.assertIsNone(s120["net_return"])

    def test_same_day_manual_order_never_fills_on_report_date_and_stale_snapshot_rejected(self):
        s0, r0 = make_day(0, [make_bar("sh.600000", open_p=9.8, close_p=10.0)])
        # 即便调用顺序先落了与 s0 同日的委托再执行 s0 的 advance，同日委托也绝不能在 s0 成交。
        with tx(self.db):
            early = ledger.place_order(self.db, s0, "sh.600000", "buy", 300)
            ledger.advance(self.db, s0, r0, forward=True, consecutive=False)
        acct0 = ledger.account(self.db, s0)
        self.assertEqual(acct0["positions"], [])
        self.assertEqual(acct0["orders"][0]["id"], early["id"])
        self.assertEqual(acct0["orders"][0]["status"], "pending")

        s1, r1 = make_day(1, [make_bar("sh.600000", open_p=10.1, close_p=10.2, prev_close=10.0)])
        with tx(self.db):
            ledger.advance(self.db, s1, r1, forward=True, consecutive=True)
        self.assertEqual(ledger.account(self.db, s1)["positions"][0]["quantity"], 300)

        # 账本已推进至 s1 后，禁止再用旧快照 s0 下单或估值。
        with self.assertRaises(ValueError):
            with tx(self.db):
                ledger.place_order(self.db, s0, "sh.600000", "buy", 100)
        with self.assertRaises(ValueError):
            ledger.account(self.db, s0)

    def test_consecutive_ex_dates_keep_tainted_until_every_break_resolved(self):
        # 两批 100 股持仓在连续两个交易日（11-26 派息、11-27 送股）发生除权：只登记 11-26 绝不能误解冻 11-27。
        def _snap(day: str, prev: str, *, close_p: float, prev_close: float, factor: float) -> tuple[dict, dict]:
            bar = make_bar(
                "sh.600000",
                name="浦发银行",
                open_p=close_p,
                high_p=close_p + 0.1,
                low_p=max(0.01, close_p - 0.1),
                close_p=close_p,
                prev_close=prev_close,
                back_adjust_factor=factor,
            )
            return (
                {"date": day, "previous_trading_date": prev, "stocks": [bar]},
                {"date": day, "rankings": {"5": [], "20": [], "120": []}},
            )

        s23, r23 = _snap("2026-11-23", "2026-11-20", close_p=10.0, prev_close=10.0, factor=1.0)
        s24, r24 = _snap("2026-11-24", "2026-11-23", close_p=10.0, prev_close=10.0, factor=1.0)
        s25, r25 = _snap("2026-11-25", "2026-11-24", close_p=10.0, prev_close=10.0, factor=1.0)
        s26, r26 = _snap("2026-11-26", "2026-11-25", close_p=9.9, prev_close=9.9, factor=1.0101)
        s27, r27 = _snap("2026-11-27", "2026-11-26", close_p=4.95, prev_close=4.95, factor=2.0202)

        with tx(self.db):
            ledger.advance(self.db, s23, r23, forward=True, consecutive=False)
            ledger.place_order(self.db, s23, "sh.600000", "buy", 100)
            ledger.advance(self.db, s24, r24, forward=True, consecutive=True)
            ledger.place_order(self.db, s24, "sh.600000", "buy", 100)
            ledger.advance(self.db, s25, r25, forward=True, consecutive=True)
            ledger.advance(self.db, s26, r26, forward=True, consecutive=True)
            ledger.advance(self.db, s27, r27, forward=True, consecutive=True)

        # 仅登记 11-26 现金分红：11-27 送股断层仍未核销，必须保持不可卖、不可估值。
        with tx(self.db):
            ledger.record_corporate_action(
                self.db,
                {
                    "code": "sh.600000",
                    "ex_date": "2026-11-26",
                    "pay_date": "2026-11-26",
                    "cash_per_10": 1.0,
                    "bonus_per_10": 0.0,
                    "transfer_per_10": 0.0,
                    "tax": None,
                    "source_note": "11-26 派息公告",
                },
                s27,
            )
        acct_partial = ledger.account(self.db, s27)
        self.assertEqual(acct_partial["positions"][0]["quantity"], 200)
        self.assertEqual(acct_partial["positions"][0]["available"], 0)
        self.assertIsNone(acct_partial["positions"][0]["market_value"])
        self.assertIsNone(acct_partial["total_assets"])
        with self.assertRaisesRegex(ValueError, "除权除息"):
            with tx(self.db):
                ledger.place_order(self.db, s27, "sh.600000", "sell", 100)

        # 补登 11-27 10送10 公告后，两批合计升至 400 股并完整解锁估值与卖出。
        with tx(self.db):
            ledger.record_corporate_action(
                self.db,
                {
                    "code": "sh.600000",
                    "ex_date": "2026-11-27",
                    "pay_date": "2026-11-27",
                    "cash_per_10": 0.0,
                    "bonus_per_10": 10.0,
                    "transfer_per_10": 0.0,
                    "tax": None,
                    "source_note": "11-27 送股公告",
                },
                s27,
            )
        acct_done = ledger.account(self.db, s27)
        self.assertEqual(acct_done["positions"][0]["quantity"], 400)
        self.assertEqual(acct_done["positions"][0]["available"], 400)
        self.assertEqual(acct_done["positions"][0]["market_value"], 1_980.0)
        self.assertEqual(acct_done["total_assets"], 99_998.0)
        with tx(self.db):
            sell_ok = ledger.place_order(self.db, s27, "sh.600000", "sell", 400)
        self.assertEqual(sell_ok["status"], "pending")

    def test_multi_lot_shared_dividend_tax_receivable_assets_and_post_sale_tax_update(self):
        # 两批 100 股在 10.00 买入（每批含费 1,001.00，现金 97,998.00）；每 10 股派 1 元（总红利 20.00）且总税额 2.00 元、未来到账。
        def _snap(day: str, prev: str, *, close_p: float, prev_close: float, factor: float) -> tuple[dict, dict]:
            bar = make_bar(
                "sh.600000",
                name="浦发银行",
                open_p=close_p,
                high_p=close_p + 0.1,
                low_p=max(0.01, close_p - 0.1),
                close_p=close_p,
                prev_close=prev_close,
                back_adjust_factor=factor,
            )
            return (
                {"date": day, "previous_trading_date": prev, "stocks": [bar]},
                {"date": day, "rankings": {"5": [], "20": [], "120": []}},
            )

        s23, r23 = _snap("2026-11-23", "2026-11-20", close_p=10.0, prev_close=10.0, factor=1.0)
        s24, r24 = _snap("2026-11-24", "2026-11-23", close_p=10.0, prev_close=10.0, factor=1.0)
        s25, r25 = _snap("2026-11-25", "2026-11-24", close_p=10.0, prev_close=10.0, factor=1.0)
        s26, r26 = _snap("2026-11-26", "2026-11-25", close_p=9.9, prev_close=9.9, factor=1.0101)
        s27, r27 = _snap("2026-11-27", "2026-11-26", close_p=9.9, prev_close=9.9, factor=1.0101)

        with tx(self.db):
            ledger.advance(self.db, s23, r23, forward=True, consecutive=False)
            ledger.place_order(self.db, s23, "sh.600000", "buy", 100)
            ledger.advance(self.db, s24, r24, forward=True, consecutive=True)
            ledger.place_order(self.db, s24, "sh.600000", "buy", 100)
            ledger.advance(self.db, s25, r25, forward=True, consecutive=True)
            ledger.advance(self.db, s26, r26, forward=True, consecutive=True)

        action_with_tax = {
            "code": "sh.600000",
            "ex_date": "2026-11-26",
            "pay_date": "2026-11-27",
            "cash_per_10": 1.0,
            "bonus_per_10": 0.0,
            "transfer_per_10": 0.0,
            "tax": 2.0,
            "source_note": "两批共用 2 元红利税单",
        }
        with tx(self.db):
            ledger.record_corporate_action(self.db, action_with_tax, s26)
        acct_ex = ledger.account(self.db, s26)
        self.assertEqual(acct_ex["cash"], 97_998.0)
        self.assertEqual(acct_ex["total_assets"], 99_996.0)
        self.assertEqual(acct_ex["pnl_breakdown"]["receivable_dividends"], 20.0)
        self.assertEqual(acct_ex["pnl_breakdown"]["net_receivable_dividends"], 18.0)
        self.assertEqual(acct_ex["pnl_breakdown"]["verified_taxes"], 2.0)
        self.assertEqual(acct_ex["pnl_breakdown"]["deducted_taxes"], 0.0)

        with tx(self.db):
            ledger.advance(self.db, s27, r27, forward=True, consecutive=True)
            ledger.record_corporate_action(self.db, action_with_tax, s27)
        acct_pay = ledger.account(self.db, s27)
        # 账户级总红利 20.00 减总税额 2.00 = +18.00，只扣一次，绝非按两批扣成 98,014.00！
        self.assertEqual(acct_pay["cash"], 98_016.0)
        self.assertEqual(acct_pay["total_assets"], 99_996.0)
        self.assertEqual(acct_pay["pnl_breakdown"]["settled_dividends"], 20.0)
        self.assertEqual(acct_pay["pnl_breakdown"]["net_receivable_dividends"], 0.0)
        self.assertEqual(acct_pay["pnl_breakdown"]["deducted_taxes"], 2.0)

        # 另开账本检验：先按 tax=None 到账，清仓卖出后再补登差别化红利税 2.00 元，仅扣减一次且禁止清空已核实税额。
        db2 = connect_memory()
        self.addCleanup(db2.close)
        s28, r28 = _snap("2026-11-28", "2026-11-27", close_p=9.9, prev_close=9.9, factor=1.0101)
        with tx(db2):
            ledger.init_ledger(db2)
            ledger.advance(db2, s23, r23, forward=True, consecutive=False)
            ledger.place_order(db2, s23, "sh.600000", "buy", 100)
            ledger.advance(db2, s24, r24, forward=True, consecutive=True)
            ledger.place_order(db2, s24, "sh.600000", "buy", 100)
            ledger.advance(db2, s25, r25, forward=True, consecutive=True)
            ledger.advance(db2, s26, r26, forward=True, consecutive=True)
            ledger.record_corporate_action(db2, {**action_with_tax, "tax": None}, s26)
            ledger.advance(db2, s27, r27, forward=True, consecutive=True)
            ledger.place_order(db2, s27, "sh.600000", "sell", 200)
            ledger.advance(db2, s28, r28, forward=True, consecutive=True)
        cash_after_sell = ledger.account(db2, s28)["cash"]
        with tx(db2):
            res_tax = ledger.record_corporate_action(db2, action_with_tax, s28)
            res_repeat = ledger.record_corporate_action(db2, action_with_tax, s28)
        self.assertTrue(res_tax["tax_updated"])
        self.assertFalse(res_repeat["tax_updated"])
        acct_after_tax = ledger.account(db2, s28)
        self.assertEqual(acct_after_tax["positions"], [])
        self.assertEqual(acct_after_tax["cash"], round(cash_after_sell - 2.0, 2))
        self.assertEqual(acct_after_tax["pnl_breakdown"]["deducted_taxes"], 2.0)
        self.assertEqual(acct_after_tax["pnl_breakdown"]["unverified_tax_events"], 0)
        with self.assertRaisesRegex(ValueError, "代扣税额"):
            with tx(db2):
                ledger.record_corporate_action(db2, {**action_with_tax, "tax": None}, s28)


if __name__ == "__main__":
    unittest.main()
