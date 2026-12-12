"""个人凭证复算：只传已经选定账户、截止时点与版本的凭证，不读行情或模拟账。"""

from itertools import permutations
import unittest

import personal_book


CODE = "sz.000001"
BUY_DAY = "2026-12-09"
SELL_DAY = "2026-12-10"


def entry(
    key,
    kind="trade",
    *,
    at=BUY_DAY,
    code=CODE,
    side=None,
    qty=None,
    price=None,
    amount=None,
    fee=None,
    net=None,
    recorded="2026-12-11 10:00:00",
):
    return dict(
        entry_key=key,
        kind=kind,
        code=code,
        business_at=at,
        recorded_at=recorded,
        side=side,
        quantity=qty,
        price=price,
        amount_fen=amount,
        fee_fen=fee,
        net_cash_fen=net,
    )


FIRST = entry("A", side="buy", qty=100, price="10.00", amount=100000, fee=166, net=-100166)
SECOND = entry("B", side="buy", qty=200, price="10.10", amount=202000, fee=335, net=-202335)
SALE = entry("C", at=SELL_DAY, side="sell", qty=300, price="10.50", amount=315000, fee=660, net=314340)


class PersonalBook(unittest.TestCase):
    def test_missing_cost_or_fees_are_not_zero_and_snapshot_is_not_a_buy(self):
        snapshot = entry("快照", "snapshot", qty=300)
        report = personal_book.summarize([snapshot])
        self.assertEqual(report["positions"], [dict(code=CODE, quantity=300, cost_fen=None, avg_cost=None)])
        self.assertIsNone(report["realized_pnl_fen"])
        self.assertIsNone(report["cash_delta_fen"])
        self.assertTrue(report["gaps"])
        sold = personal_book.summarize([snapshot, SALE])
        self.assertEqual(sold["cash_delta_fen"], 314340)
        self.assertIsNone(sold["realized_pnl_fen"])
        self.assertIsNone(sold["closed"][0]["realized_pnl_fen"])
        incomplete = dict(FIRST, fee_fen=None, net_cash_fen=None)
        result = personal_book.summarize([incomplete, SECOND, SALE])
        self.assertIsNone(result["cash_delta_fen"])
        self.assertIsNone(result["realized_pnl_fen"])
        self.assertTrue(result["gaps"])
        # 拿不到报价不影响已由交割单证明的净现金，不推算缺失费项。
        confirmed = personal_book.summarize([dict(FIRST, price=None, fee_fen=None), SECOND, SALE])
        self.assertEqual(confirmed["realized_pnl_fen"], 11839)

    def test_partial_sale_penny_conservation_and_real_zero(self):
        sale1 = entry("售1", side="sell", at=SELL_DAY, qty=100, price="10.10", amount=101000, fee=166, net=None)
        sale2 = entry("售2", side="sell", at="2026-12-11", qty=200, amount=202000, fee=333, net=201667)
        interim = personal_book.summarize([FIRST, SECOND, sale1])
        self.assertEqual(interim["positions"][0]["cost_fen"], 201667)
        self.assertEqual(interim["closed"][0]["cost_fen"], 100834)
        self.assertEqual(interim["realized_pnl_fen"], 0)
        complete = personal_book.summarize([FIRST, SECOND, sale1, sale2])
        self.assertEqual(sum(x["cost_fen"] for x in complete["closed"]), 302501)
        self.assertEqual((complete["cash_delta_fen"], complete["realized_pnl_fen"]), (0, 0))
        self.assertEqual(complete["positions"], [])

    def test_amount_conflict_shortfall_and_invalid_direction(self):
        mismatch = personal_book.summarize([FIRST, SECOND, dict(SALE, net_cash_fen=314339)])
        self.assertEqual(mismatch["cash_delta_fen"], 11838)
        self.assertIsNone(mismatch["realized_pnl_fen"])
        self.assertIn("-1 分", " ".join(mismatch["gaps"]))
        oversold = personal_book.summarize([FIRST, SALE])
        self.assertIsNone(oversold["realized_pnl_fen"])
        self.assertEqual(oversold["cash_delta_fen"], 214174)
        self.assertIn("200 股", " ".join(oversold["gaps"]))
        with self.assertRaisesRegex(ValueError, "方向"):
            personal_book.summarize([dict(FIRST, side="bad")])

    def test_snapshot_overlap_does_not_double_count_or_invent_missing_orders(self):
        mark = entry("0", "snapshot", at="2026-12-09 16:00:00", qty=300, amount=302501)
        first = dict(FIRST, business_at="2026-12-09 10:00:00")
        second = dict(SECOND, business_at="2026-12-09 10:00:00")
        verified = personal_book.summarize([mark, first, second, SALE])
        self.assertEqual(verified["realized_pnl_fen"], 11839)
        self.assertEqual(verified["cash_delta_fen"], 11839)
        same_day = personal_book.summarize([dict(mark, business_at=BUY_DAY), FIRST, SECOND])
        self.assertEqual(same_day["positions"][0]["quantity"], 300)
        self.assertEqual(same_day["cash_delta_fen"], -302501)
        shifted = dict(mark, entry_key="晚到", business_at="2026-12-10", quantity=299, amount_fen=301493)
        mismatch = personal_book.summarize([mark, shifted])
        self.assertEqual(mismatch["positions"][0]["quantity"], 299)
        self.assertEqual(mismatch["closed"], [])
        self.assertIsNone(mismatch["cash_delta_fen"])
        self.assertIsNone(mismatch["realized_pnl_fen"])
        self.assertIn("-1 股", " ".join(mismatch["gaps"]))

    def test_conflicting_snapshot_cannot_erase_known_quantity_or_create_income(self):
        one = entry("期初1", "snapshot", qty=300, amount=302501)
        two = dict(one, entry_key="期初2", amount_fen=302502)
        conflict = personal_book.summarize([one, two])
        self.assertEqual(conflict["positions"], [dict(code=CODE, quantity=300, cost_fen=None, avg_cost=None)])
        self.assertTrue(conflict["gaps"])
        self.assertIsNone(conflict["realized_pnl_fen"])
        overlap = personal_book.summarize([one, FIRST])
        self.assertEqual(overlap["positions"][0]["quantity"], 300)
        self.assertEqual(overlap["cash_delta_fen"], -100166)
        self.assertTrue(overlap["gaps"])
        self.assertIsNone(overlap["realized_pnl_fen"])

    def test_no_key_or_recording_order_decides_same_second_buy_and_sell(self):
        moment = "2026-12-10 10:00:00"
        for ordered in (("1", "2"), ("2", "1")):
            extra = dict(SECOND, business_at=moment, entry_key=ordered[0])
            sold = entry(ordered[1], at=moment, qty=100, amount=105000, side="sell", net=104500, fee=500)
            for when in (moment, SELL_DAY):
                result = personal_book.summarize([dict(sold, business_at=when), FIRST, extra])
                self.assertEqual(result["positions"][0]["quantity"], 200)
                self.assertIsNone(result["positions"][0]["cost_fen"])
                self.assertEqual(result["cash_delta_fen"], -198001)
                self.assertIsNone(result["realized_pnl_fen"])
                self.assertIsNone(result["closed"][0]["realized_pnl_fen"])
                self.assertIn("先后", " ".join(result["gaps"]))
        # 秒级先后明确时，录入较晚的早盘卖单仍按原始的 100 股持仓计算。
        later = dict(extra, business_at="2026-12-10 10:00:01")
        timed = personal_book.summarize([later, FIRST, sold])
        self.assertEqual(timed["realized_pnl_fen"], 4334)
        self.assertEqual(timed["positions"][0]["cost_fen"], 202335)
        two_buys = personal_book.summarize([FIRST, dict(FIRST, entry_key="A2")])
        self.assertEqual(two_buys["positions"][0]["quantity"], 200)

    def test_simultaneous_sales_can_prove_total_not_individual_rounding(self):
        small = entry("A", qty=200, amount=200000, fee=501, net=-200501, side="buy")
        one = entry("S1", qty=100, amount=105000, fee=330, net=104670, side="sell", at=SELL_DAY)
        two = dict(one, entry_key="S2")
        result = personal_book.summarize([small, one, two])
        self.assertEqual(result["realized_pnl_fen"], 8839)
        self.assertEqual([s["realized_pnl_fen"] for s in result["closed"]], [None, None])
        self.assertTrue(all(s["reason"] for s in result["closed"]))
        self.assertEqual(result["positions"], [])

    def test_stock_grant_does_not_mint_cash_and_deposit_does_not_create_income(self):
        base = entry("期初", "snapshot", qty=200, price="10.0025")
        grant = entry("转", "bonus", at=SELL_DAY, qty=200)
        dividend = entry("派", "dividend", at=SELL_DAY, amount=20000, net=20000)
        tax = entry("扣税", "tax", at=SELL_DAY, amount=2000, net=-2000, recorded="2026-12-14 09:00:00")
        funding = entry("入金", "deposit", at=SELL_DAY, code=None, amount=1000000, net=1000000)
        before = personal_book.summarize([base, grant, dividend])
        result = personal_book.summarize([tax, grant, funding, dividend, base])
        self.assertEqual((result["cash_delta_fen"], result["external_flow_fen"]), (1018000, 1000000))
        self.assertEqual((result["realized_pnl_fen"], result["income_fen"]), (18000, 18000))
        self.assertEqual(result["positions"], [dict(code=CODE, quantity=400, cost_fen=200050, avg_cost="5.001250")])
        self.assertEqual(before["cash_delta_fen"], 20000)
        self.assertEqual(result["closed"], [])
        self.assertFalse(result["gaps"])
        payment = entry("出金", "withdrawal", code=None, net=-5000, amount=5000)
        final = personal_book.summarize([base, grant, dividend, tax, funding, payment])
        self.assertEqual(
            (final["cash_delta_fen"], final["external_flow_fen"], final["realized_pnl_fen"]),
            (1013000, 995000, 18000),
        )

    def test_split_fills_and_fee_correction_are_exact_in_every_input_order(self):
        purchases = personal_book.summarize([FIRST, SECOND])
        self.assertEqual(purchases["cash_delta_fen"], -302501)
        (position,) = purchases["positions"]
        self.assertEqual((position["code"], position["quantity"], position["cost_fen"]), (CODE, 300, 302501))
        changed = dict(FIRST, fee_fen=167, net_cash_fen=-100167, recorded_at="2026-12-12 12:00:00")
        for buy, profit in ((FIRST, 11839), (changed, 11838)):
            for rows in permutations([buy, SECOND, SALE]):
                result = personal_book.summarize(list(rows))
                self.assertEqual(result["positions"], [])
                self.assertEqual(result["gaps"], [])
                self.assertEqual(result["cash_delta_fen"], profit)
                self.assertEqual(result["realized_pnl_fen"], profit)
                (sale,) = result["closed"]
                self.assertEqual(
                    (sale["entry_key"], sale["code"], sale["quantity"], sale["realized_pnl_fen"]),
                    ("C", CODE, 300, profit),
                )
        self.assertEqual(personal_book.summarize([FIRST, SECOND, SALE])["realized_pnl_fen"], 11839)
