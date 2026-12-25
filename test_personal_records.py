from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
from threading import Barrier
import tempfile
import unittest
from unittest.mock import patch

import action_center
import db_backend
import guanshi
import live_http
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


HEADER = "日期,时间,方向,市场,证券代码,委托编号,成交编号,股数,成交价,成交额,费用合计,净发生额"
BUY_A = "2026-12-07,10:10:01,买入,深市,000001,A01,X01,100,10.00,1000.00,1.66,-1001.66"
BUY_B = "2026-12-07,10:10:01,买入,深市,000001,A01,X02,200,10.10,2020.00,3.35,-2023.35"
SELL = "2026-12-08,14:50:37,卖出,深市,000001,A02,X03,300,10.50,3150.00,6.60,3143.40"
TRADES = "\n".join((HEADER, BUY_A, BUY_B, SELL))
PROTECTED = (
    "account",
    "positions",
    "position_events",
    "orders",
    "conditional_orders",
    "corp_actions_applied",
    "equity_curve",
    "candidate_snapshots",
    "candidate_runs",
    "trade_plans",
    "quant_bots",
    "quant_positions",
    "quant_orders",
    "quant_nav",
    "quant_signals",
)


def guard(db):
    rows = {
        name: sorted((tuple(r) for r in db.execute(f"SELECT * FROM v2_{name}")), key=repr) for name in PROTECTED
    }
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


class PersonalCases:
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 12, 9, 17, tzinfo=SHANGHAI), "2026-12-09")
        self.setup_target()
        self.db = self.enterContext(closing(self.connect()))
        w.ensure_v2_schema(self.db, feed=self.feed)
        w.import_broker_positions(self.db, dict(raw_text="000001 200 10.1"), feed=self.feed)
        self.before = guard(self.db)
        self.account_id = self.post("accounts", alias="独立记录")["account"]["id"]

    def tearDown(self):
        self.assertEqual(self.before, guard(self.db))

    def post(self, route, **kwargs):
        if route != "accounts":
            kwargs.setdefault("account_id", self.account_id)
        return live_http.dispatch(self.db, "POST", "/api/v2/personal/" + route, {}, kwargs, feed=self.feed)

    def book(self, **kwargs):
        kwargs.setdefault("account_id", self.account_id)
        return live_http.dispatch(self.db, "GET", "/api/v2/personal/book", kwargs, {}, feed=self.feed)

    def later(self):
        self.feed.advance_clock(self.feed.now_dt + timedelta(minutes=1), self.feed.trade_date)

    def apply(self, raw, **options):
        request = dict(kind="statement", raw_text=raw)
        preview = self.post("preview", **request)
        self.assertFalse(preview["errors"])
        return self.post("confirm", **request, preview_token=preview["preview_token"], **options)

    def test_two_fills_conflict_correction_and_prior_cutoff(self):
        text = dict(raw_text=TRADES, kind="statement")
        preview = self.post("preview", **text)
        self.assertFalse(preview["errors"])
        self.assertTrue(all(i["classification"] == "new" for i in preview["items"]))
        self.assertFalse(self.book()["entries"])
        other = self.post("accounts", alias="另一个账户")["account"]["id"]
        with self.assertRaises(ValueError):
            self.post("confirm", **text, account_id=other, preview_token=preview["preview_token"])
        self.assertFalse(self.book(account_id=other)["entries"])
        self.post("confirm", **text, preview_token=preview["preview_token"])
        before = self.book()
        self.assertEqual(before["summary"]["realized_pnl_fen"], 11839)
        self.assertEqual(before["summary"]["cash_delta_fen"], 11839)
        self.assertTrue(
            all(
                i["classification"] == "duplicate"
                for i in self.post("preview", kind="statement", raw_text="\n".join((HEADER, SELL, BUY_B, BUY_A)))[
                    "items"
                ]
            )
        )
        self.later()
        changed = "\n".join((HEADER, BUY_A.replace("1.66", "1.67")))
        change = self.post("preview", kind="statement", raw_text=changed)
        self.assertEqual(change["items"][0]["classification"], "conflict")
        with self.assertRaises(ValueError):
            self.post("confirm", kind="statement", raw_text=changed, preview_token=change["preview_token"])
        self.assertEqual(self.book()["summary"]["realized_pnl_fen"], 11839)
        self.apply(changed, accept_conflicts=True)
        current = self.book()
        self.assertEqual((len(current["history"]), len(current["entries"])), (4, 3))
        self.assertEqual(current["summary"]["realized_pnl_fen"], 11838)
        self.assertEqual(self.book(as_of="2026-12-09 17:00:00")["summary"]["realized_pnl_fen"], 11839)
        with closing(self.connect()) as other_db:
            reloaded = live_http.dispatch(
                other_db, "GET", "/api/v2/personal/book", dict(account_id=self.account_id), {}, feed=self.feed
            )
            self.assertEqual(reloaded["summary"], current["summary"])
        print(
            "S3_AUDIT",
            json.dumps(
                dict(
                    backend=type(self).__name__,
                    before=self.before,
                    after=guard(self.db),
                    original=before["summary"],
                    corrected=current["summary"],
                    history=current["history"],
                ),
                ensure_ascii=False,
            ),
            flush=True,
        )

    def test_actual_order_fee_allocation_and_separate_cash_events(self):
        lines = [
            HEADER,
            BUY_A.rsplit(",", 2)[0] + ",,",
            BUY_B.rsplit(",", 2)[0] + ",,",
            "2026-12-07,,合计,深市,000001,A01,,300,,3020.00,5.01,-3025.01",
        ]
        self.apply("\n".join(lines))
        book = self.book()
        self.assertEqual(sorted(e["fee_fen"] for e in book["entries"]), [166, 335])
        self.assertEqual(book["summary"]["cash_delta_fen"], -302501)
        self.assertEqual(book["summary"]["positions"][0]["quantity"], 300)
        self.apply(TRADES)
        self.assertEqual(self.book()["summary"]["realized_pnl_fen"], 11839)
        self.account_id = self.post("accounts", alias="权益记录")["account"]["id"]
        snap = dict(
            kind="snapshot",
            raw_text="000001 200 10",
            as_of="2026-12-06 15:00:00",
            cost_basis="inclusive",
            balance="0",
        )
        self.post("confirm", **snap, preview_token=self.post("preview", **snap)["preview_token"])
        lines = [
            HEADER,
            "2026-12-07,,送转,深市,000001,,B01,200,,,,",
            "2026-12-07,,分红,深市,000001,,D01,,,200.00,,200.00",
            "2026-12-07,,补税,深市,000001,,T01,,,20.00,,-20.00",
            "2026-12-07,,入金,,,,M01,,,10000.00,,10000.00",
        ]
        self.later()
        self.apply("\n".join(lines))
        self.assertEqual(len(self.book(as_of="2026-12-09 17:00:00")["entries"]), 1)
        summary = self.book()["summary"]
        self.assertEqual(summary["positions"][0]["quantity"], 400)
        self.assertEqual(summary["income_fen"], 18000)
        self.assertEqual(summary["external_flow_fen"], 1000000)
        self.assertEqual(summary["cash_delta_fen"], 1018000)
        self.assertEqual(summary["realized_pnl_fen"], 18000)
        self.later()
        closing_snap = dict(snap, as_of="2026-12-08 15:00:00", raw_text="000001 400 5", balance="10179.99")
        self.post("confirm", **closing_snap, preview_token=self.post("preview", **closing_snap)["preview_token"])
        diff = self.book()["summary"]
        self.assertEqual(diff["balance_difference_fen"], -1)
        self.assertEqual(diff["cash_delta_fen"], 1018000)
        self.assertTrue(diff["gaps"])
        self.assertIsNone(diff["realized_pnl_fen"])
        print(
            "S3_RIGHTS",
            json.dumps(dict(backend=type(self).__name__, confirmed=summary, mismatch=diff), ensure_ascii=False),
            flush=True,
        )

    def test_anonymous_overlap_in_another_file_needs_new_confirmation(self):
        anonymous = BUY_A.replace("X01", "")
        self.apply("\n".join((HEADER, anonymous)), accept_unidentified=True)
        new_file = "\n".join((HEADER, anonymous, BUY_B))
        preview = self.post("preview", kind="statement", raw_text=new_file)
        self.assertEqual(preview["items"][0]["classification"], "unidentified")
        with self.assertRaises(ValueError):
            self.apply(new_file)
        self.assertEqual(len(self.book()["entries"]), 1)

    def test_partial_sale_no_quotes_or_simulated_fees_and_history_isolation(self):
        self.feed.quotes.clear()
        partial = "2026-12-08,10:01:00,卖出,深市,000001,A02,X04,150,10.50,1575.00,3.30,1571.70"
        with (
            patch.object(self.feed, "batch_quotes", side_effect=AssertionError),
            patch.object(w, "calc_trade_fee", side_effect=AssertionError),
        ):
            self.apply("\n".join((HEADER, BUY_A, BUY_B, partial)))
            book = self.book()
        self.assertEqual(book["summary"]["positions"][0]["quantity"], 150)
        self.assertEqual(book["summary"]["positions"][0]["cost_fen"], 151250)
        self.assertEqual(book["summary"]["realized_pnl_fen"], 5919)
        invalid = self.post("preview", kind="statement", raw_text=TRADES.replace("买入", "未知方向"))
        self.assertTrue(invalid["errors"])
        self.assertIsNone(invalid["preview_token"])
        self.assertEqual(self.book()["entries"], book["entries"])
        self.later()
        snapshot = dict(
            kind="snapshot", raw_text="000001 150 10.083333", as_of="2026-12-08 15:00:00", cost_basis="inclusive"
        )
        self.post("confirm", **snapshot, preview_token=self.post("preview", **snapshot)["preview_token"])
        self.assertEqual(self.book()["summary"]["positions"][0]["quantity"], 150)
        self.assertEqual(len(self.book(as_of="2026-12-09 17:00:00")["entries"]), 3)

    def test_concurrent_confirmation_once_and_fault_rollback(self):
        params = dict(kind="statement", raw_text=TRADES)
        params["preview_token"] = self.post("preview", **params)["preview_token"]
        with patch("personal_records._append", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.post("confirm", **params)
        self.assertFalse(self.book()["entries"])
        barrier = Barrier(2)

        def do(_):
            with closing(self.connect()) as db:
                barrier.wait(timeout=5)
                return live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/personal/confirm",
                    {},
                    dict(params, account_id=self.account_id),
                    feed=self.feed,
                )["imported"]

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(do, range(2))), [0, 3])
        self.assertEqual(self.book()["summary"]["realized_pnl_fen"], 11839)

    def test_copy_preview_belongs_to_one_workspace_and_does_not_change_books(self):
        import quant_auto
        blocked = quant_auto.preview_copy_signal_to_manual(self.db, dict(code="sh.600519", weight_pct=25),
                                                          feed=self.feed, owner="workspace-A")
        self.assertEqual(blocked["block_code"], "target_valuation_degraded")
        self.feed.quotes["sz.000001"] = dict(self.feed.quotes["sh.600519"], code="sz.000001", price=10,
                                              name="样例", prev_close=10, open=10, high=10, low=10)
        pv = quant_auto.preview_copy_signal_to_manual(self.db, dict(code="sz.000001", side="sell", quantity=100),
                                                      feed=self.feed, owner="workspace-A")
        self.assertTrue(pv["can_submit"], pv["block_reason"])
        with self.assertRaises(quant_auto.CopyOrderStaleError):
            quant_auto.copy_signal_to_manual(self.db, dict(confirm_token=pv["confirm_token"]), feed=self.feed,
                                              owner="workspace-B")

    def test_late_receipt_requires_matching_expired_notice_and_never_changes_decisions(self):
        with db_backend.transaction(self.db):
            ref = action_center.emit(self.db, "price", 15, 1, observed_at="2026-12-09 10:00:00",
                                     code="sz.000001", reason="回看", delivery_key="notice-15",
                                     valid_until="2026-12-09 15:00:00")
        request = dict(event_id=ref, code="000001", side="buy", business_at="2026-12-09",
                       status="reported", version=0)
        with self.assertRaisesRegex(ValueError, "没有可关联"):
            self.post("report", **request)
        with self.assertRaisesRegex(ValueError, "没有可关联"):
            self.post("report", **dict(request, code="600519"), late_receipt=True)
        self.post("report", **request, late_receipt=True)
        self.assertEqual(len(self.book()["reports"]),1)
        self.assertTrue(any(r["kind"] == "待补凭证" and r["event_id"] == ref for r in self.book()["issues"]))
        second = self.post("accounts", alias="另一账户")["account"]["id"]
        with self.assertRaisesRegex(ValueError, "另一个个人账户"):
            self.post("report", **request, account_id=second, late_receipt=True)
        self.assertFalse(self.book(account_id=second)["reports"])
        self.assertFalse(self.book()["entries"])
        item = action_center.read(self.db, {"id": ref}, "2026-12-09 17:01:00")["items"][0]
        self.assertIsNone(item["decision"])
        self.assertTrue(item["receipt_only"])
        self.assertEqual(item["receipt_account"], self.account_id)
        self.post("report", **dict(request, status="revoked", version=1))
        self.post("report", **request, account_id=second, late_receipt=True)
        with self.assertRaisesRegex(ValueError, "另一个个人账户"):
            self.post("report", **dict(request, version=2))
        self.assertEqual(action_center.read(self.db, {"id": ref}, "2026-12-09 17:01:00")["items"][0]["receipt_account"], second)

    def test_statement_aliases_and_rounded_average(self):
        import personal_statements as statements
        for label, expected in [("红利入账", "dividend"), ("银证转入", "deposit"), ("银证转出", "withdrawal")]:
            row = statements._parse_row(dict(date="2026-12-03", direction=label, amount="60",
                                        code="688256" if label == "红利入账" else ""), 2)
            self.assertEqual(row["kind"], expected)
        fields = dict(date="2026-12-03", time="10:10:00", code="688256", direction="买入",
                      quantity="300", price="10.33", amount="3099", fee="5")
        self.assertEqual(statements._parse_row(fields, 2)["kind"], "trade")
        with self.assertRaisesRegex(ValueError, "均价"):
            statements._parse_row(dict(fields,amount="3100"), 2)

    def test_report_pair_revoke_export_and_confirmed_delete(self):
        with db_backend.transaction(self.db):
            ids = [
                action_center.emit(
                    self.db, "price", i, 1, observed_at="2026-12-07 10:00:00", code="sz.000001", reason="观察"
                )
                for i in (1, 2)
            ]
        for event_id in ids:
            action_center.decide(
                self.db, dict(id=event_id, action="pending_reconcile", version=0), "2026-12-09 16:00:00"
            )
            self.post(
                "report",
                event_id=event_id,
                code="000001",
                side="buy",
                business_at="2026-12-07",
                status="reported",
                version=0,
                note="=1+1",
            )
        self.assertFalse(self.book()["entries"])
        self.assertEqual(len(self.book()["reports"]), 2)
        self.apply(TRADES)
        purchases = sorted((r for r in self.book()["entries"] if r["side"] == "buy"), key=lambda r: r["quantity"])
        key = purchases[0]["entry_key"]
        for event_id, qty in zip(ids, (30, 70)):
            self.post("link", entry_key=key, event_id=event_id, quantity=qty)
        self.post("link", entry_key=purchases[1]["entry_key"], event_id=ids[1], quantity=100)
        links = [link for link in self.book()["links"] if link["entry_key"] == key]
        self.assertEqual(sum(link["fee_fen"] for link in links), 166)
        self.assertEqual(sum(link["amount_fen"] for link in links), 100000)
        with self.assertRaises(ValueError):
            self.post("link", entry_key=key, event_id=ids[0], quantity=101)
        self.later()
        self.post("unlink", entry_key=key, event_id=ids[0])
        self.assertEqual(len(self.book()["links"]), 2)
        export = live_http.dispatch(
            self.db, "GET", "/api/v2/personal/export", dict(account_id=self.account_id), {}, feed=self.feed
        )
        self.assertIn("'=1+1", export["csv"])
        self.assertNotIn("X01", export["csv"])
        delete = self.post("delete", dry_run=True)
        self.post("revoke", entry_key=key, version=1, reason="来源有误")
        self.assertIsNone(self.book()["summary"]["realized_pnl_fen"])
        with self.assertRaises(ValueError):
            self.post("delete", preview_token=delete["preview_token"], confirm_delete=True)
        self.assertEqual(len(self.book()["entries"]), 2)
        receipt = self.post(
            "delete", preview_token=self.post("delete", dry_run=True)["preview_token"], confirm_delete=True
        )
        self.assertTrue(receipt["receipt_id"])
        with self.assertRaises(guanshi.NotFound):
            self.book()

    def test_snapshot_unknown_cost_unidentified_rows_and_duplicate_file(self):
        request = dict(kind="snapshot", raw_text="000001 300", cost_basis="unknown", as_of="2026-12-06 16:00:00")
        preview = self.post("preview", **request)
        self.post("confirm", **request, preview_token=preview["preview_token"])
        summary = self.book()["summary"]
        self.assertIsNone(summary["realized_pnl_fen"])
        self.assertEqual(summary["positions"][0]["quantity"], 300)
        unnumbered = "\n".join((HEADER, *[BUY_A.replace("X01", "")] * 2))
        with self.assertRaises(ValueError):
            self.apply(unnumbered)
        self.apply(unnumbered, accept_unidentified=True)
        self.assertEqual(self.apply(unnumbered, accept_unidentified=True)["imported"], 0)
        self.assertEqual(len(self.book()["entries"]), 3)
        # PostgreSQL 请求在会话入口选择个人 schema，SQLite 在同一库内按身份隔离。
        if db_backend.is_postgres_conn(self.db):
            with closing(guanshi.connect(self.dsn)) as admin:
                db_backend.init_pg_user_schema(admin, "user_5399")
            other = self.enterContext(closing(guanshi.connect(self.dsn, user_schema="user_5399")))
        else:
            other = self.db
        with self.assertRaises(guanshi.NotFound):
            live_http.dispatch(
                other,
                "GET",
                "/api/v2/personal/book",
                dict(account_id=self.account_id),
                {},
                user={"id": 99, "role": "member"},
                feed=self.feed,
            )

    def test_repo_example_statement_valid_on_2026_12_02_clock(self):
        """官方脱敏样例交割单须使用已过去的真实历史交易日，确保 2026-12-02 离线试用环境下预览零报错。"""
        example_path = Path(__file__).resolve().parent / "docs" / "examples" / "personal-statement.csv"
        raw = example_path.read_text(encoding="utf-8")
        early_feed = FakeMarketFeed(datetime(2026, 12, 2, 15, 30, tzinfo=SHANGHAI), "2026-12-02")
        res = live_http.dispatch(
            self.db,
            "POST",
            "/api/v2/personal/preview",
            {},
            dict(account_id=self.account_id, kind="statement", raw_text=raw),
            feed=early_feed,
        )
        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["items"]), 3)
        self.assertTrue(all(it["classification"] == "new" for it in res["items"]))


class SQLitePersonal(PersonalCases, unittest.TestCase):
    def setup_target(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "personal.db"

    def connect(self):
        return guanshi.connect(self.path)


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "需要独立测试 PostgreSQL")
class PgPersonal(PersonalCases, unittest.TestCase):
    def setup_target(self):
        self.dsn = os.environ["TEST_DATABASE_URL"]
        self.schema = "user_" + str(
            5301 + unittest.defaultTestLoader.getTestCaseNames(type(self)).index(self._testMethodName)
        )
        guanshi.initialize(self.dsn)
        with closing(guanshi.connect(self.dsn)) as db:
            db_backend.init_pg_user_schema(db, self.schema)

    def connect(self):
        return guanshi.connect(self.dsn, user_schema=self.schema)
