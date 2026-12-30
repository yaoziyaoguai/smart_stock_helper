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

    def test_revoked_entry_allows_corrected_reimport_while_blocking_exact_resurrection(self):
        """撤销错误交割凭证后，放行修改字段的更正单（含不同 entry_key 与同 entry_key），同时拦截原样重传防误复活。"""
        self.apply("\n".join((HEADER, BUY_A)))
        key = self.book()["entries"][0]["entry_key"]
        self.later()
        self.post("revoke", entry_key=key, version=1, reason="证券或委托号录错")
        self.assertEqual(self.book()["entries"], [])

        # 原样重传（含同委托号与省略委托号变体）仍标为 duplicate，防止已撤销凭证误复活
        for same_raw in (
            "\n".join((HEADER, BUY_A)),
            "\n".join((HEADER, BUY_A.replace("A01,", ","))),
        ):
            pv_same = self.post("preview", kind="statement", raw_text=same_raw)
            self.assertEqual(pv_same["errors"], [])
            self.assertEqual(pv_same["items"][0]["classification"], "duplicate")
            self.assertEqual(self.apply(same_raw)["imported"], 0)
            self.assertEqual(self.book()["entries"], [])

        # 场景 1：不同 entry_key 的更正单（改委托编号 + 证券代码/方向）放行导入，不报“疑似重复，需核实原件”
        corrected_diff_key = "\n".join(
            (HEADER, "2026-12-07,10:10:01,买入,深市,002415,B01,X01,100,10.00,1000.00,1.66,-1001.66")
        )
        pv_diff = self.post("preview", kind="statement", raw_text=corrected_diff_key)
        self.assertEqual(pv_diff["errors"], [])
        self.assertEqual(pv_diff["items"][0]["classification"], "new")
        self.assertNotEqual(pv_diff["items"][0]["entry_key"], key)
        self.assertEqual(self.apply(corrected_diff_key)["imported"], 1)
        entries = self.book()["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["code"], "sz.002415")

        # 更正单生效后，再次同成交号改证券代码仍正常拦截“疑似重复，需核实原件”
        live_conflict = self.post(
            "preview",
            kind="statement",
            raw_text="\n".join((HEADER, "2026-12-07,10:10:01,买入,深市,000001,B01,X01,100,10.00,1000.00,1.66,-1001.66")),
        )
        self.assertTrue(live_conflict["errors"])
        self.assertIn("疑似重复", live_conflict["errors"][0]["reason"])

        # 场景 2：同 entry_key（同日同市场同委托号同成交号）撤销后修正证券代码/方向，也放行升级版本导入
        self.account_id = self.post("accounts", alias="同键撤销更正")["account"]["id"]
        self.apply("\n".join((HEADER, BUY_A)))
        same_key = self.book()["entries"][0]["entry_key"]
        self.later()
        self.post("revoke", entry_key=same_key, version=1, reason="原单标的有误")
        corrected_same_key = "\n".join((HEADER, BUY_A.replace("000001", "002415")))
        pv_same_key = self.post("preview", kind="statement", raw_text=corrected_same_key)
        self.assertEqual(pv_same_key["errors"], [])
        self.assertEqual(pv_same_key["items"][0]["entry_key"], same_key)
        self.assertEqual(pv_same_key["items"][0]["classification"], "new")
        self.assertEqual(pv_same_key["items"][0]["version"], 3)
        self.assertEqual(self.apply(corrected_same_key)["imported"], 1)
        self.assertEqual(self.book()["entries"][0]["code"], "sz.002415")

    def test_undated_batch_balance_anchor_aligns_with_same_day_timed_trades(self):
        """10 位无时间 balance_at 与同日 19 位带时间戳流水混用时按日终口径归并，不虚报差额也不清空已实现盈亏。"""
        # 场景 1：10 位日期作起点锚点 + 同日带时间戳买入 + 次日带时间戳卖出
        self.apply("\n".join((HEADER, BUY_A, BUY_B)))
        deposit_raw = "\n".join((HEADER, "2026-12-07,,入金,,,,M01,,,10000.00,,10000.00"))
        pv_dep = self.post("preview", kind="statement", raw_text=deposit_raw, balance="6974.99")
        self.assertEqual(pv_dep["errors"], [])
        self.post("confirm", kind="statement", raw_text=deposit_raw, balance="6974.99", preview_token=pv_dep["preview_token"])
        sell_raw = "\n".join((HEADER, SELL))
        pv_sell = self.post("preview", kind="statement", raw_text=sell_raw, balance="10118.39")
        self.assertEqual(pv_sell["errors"], [])
        self.post("confirm", kind="statement", raw_text=sell_raw, balance="10118.39", preview_token=pv_sell["preview_token"])
        s1 = self.book()["summary"]
        self.assertEqual(s1["balance_difference_fen"], 0)
        self.assertEqual(len(s1["balance_intervals"]), 1)
        self.assertEqual(s1["balance_intervals"][0]["status"], "balanced")
        self.assertEqual(s1["balance_intervals"][0]["difference_fen"], 0)
        self.assertEqual(s1["realized_pnl_fen"], 11839)
        self.assertEqual(s1["gaps"], [])

        # 场景 2：19 位时间作起点锚点 + 次日带时间戳买入与无时间分红 + 10 位日期作终点锚点
        self.account_id = self.post("accounts", alias="无时间终点余额")["account"]["id"]
        open_snap = dict(
            kind="snapshot",
            raw_text="000001 100 10",
            as_of="2026-12-06 15:00:00",
            cost_basis="inclusive",
            balance="10000.00",
        )
        self.post("confirm", **open_snap, preview_token=self.post("preview", **open_snap)["preview_token"])
        self.apply("\n".join((HEADER, BUY_A)))
        div_raw = "\n".join((HEADER, "2026-12-07,,分红,深市,000001,,D01,,,200.00,,200.00"))
        pv_div = self.post("preview", kind="statement", raw_text=div_raw, balance="9198.34")
        self.assertEqual(pv_div["errors"], [])
        self.post("confirm", kind="statement", raw_text=div_raw, balance="9198.34", preview_token=pv_div["preview_token"])
        s2 = self.book()["summary"]
        self.assertEqual(s2["balance_difference_fen"], 0)
        self.assertEqual(len(s2["balance_intervals"]), 1)
        self.assertEqual(s2["balance_intervals"][0]["status"], "balanced")
        self.assertEqual(s2["balance_intervals"][0]["difference_fen"], 0)
        self.assertEqual(s2["realized_pnl_fen"], 20000)
        self.assertEqual(s2["gaps"], [])

    def test_multi_fee_roundtrip_old_version_token_rejection_and_xlsx_sheet_selection(self):
        import base64
        from datetime import date
        import io
        import zipfile
        import personal_records as pr

        # 1) 经手费+证管费分项预览 -> 确认落库到分精确一致，交换列序后识别为同一凭证重复不重记
        hdr = "日期,时间,方向,市场,证券代码,委托编号,成交编号,股数,成交价,成交额,佣金,过户费,印花税,"
        s_ab = hdr + "经手费,证管费\n2026-12-07,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.06,0.02\n"
        s_ba = hdr + "证管费,经手费\n2026-12-07,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.02,0.06\n"
        pv = self.post("preview", kind="statement", raw_text=s_ab)
        self.assertEqual(pv["errors"], [])
        self.assertEqual(pv["parser_version"], "cn-statement-v2")
        self.assertEqual((pv["items"][0]["fee_fen"], pv["items"][0]["net_cash_fen"]), (509, -100509))

        # 跨解析版本（旧 cn-statement-v1）签发的旧预览令牌必须被拒绝，且无任何部分写入
        with self.connect() as db:
            acc = pr._account(db, pr.action_center.workspace(db, None), self.account_id)
        legacy_tok = pr._token(acc, "statement", pv["digest"], "cn-statement-v1")
        with self.assertRaisesRegex(ValueError, "重新预览"):
            self.post("confirm", kind="statement", raw_text=s_ab, preview_token=legacy_tok)
        self.assertEqual(self.book()["entries"], [])

        res_ok = self.post("confirm", kind="statement", raw_text=s_ab, preview_token=pv["preview_token"])
        self.assertEqual(res_ok["imported"], 1)
        saved_entry = self.book()["entries"][0]
        self.assertEqual((saved_entry["fee_fen"], saved_entry["net_cash_fen"]), (509, -100509))
        self.assertEqual(saved_entry["fees"], dict(commission=500, transfer=1, stamp=0, other=8))
        # 交换列序后再次确认判定为 duplicate，不多记一分钱
        pv_dup = self.post("preview", kind="statement", raw_text=s_ba)
        self.assertEqual(pv_dup["items"][0]["classification"], "duplicate")
        self.assertEqual(self.post("confirm", kind="statement", raw_text=s_ba, preview_token=pv_dup["preview_token"])["imported"], 0)
        self.assertEqual(len(self.book()["entries"]), 1)

        # 2) 多工作表 + Excel 数字日期序号 .xlsx：未选表时阻断确认且 0 写入，选定目标表后精确记入
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        rns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        pns = "http://schemas.openxmlformats.org/package/2006/relationships"
        serial = (date(2026, 12, 8) - date(1899, 12, 30)).days
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr(
                "xl/workbook.xml",
                f'<workbook xmlns="{ns}" xmlns:r="{rns}"><sheets>'
                '<sheet name="汇总说明" sheetId="1" r:id="rId1"/>'
                '<sheet name="12月成交" sheetId="2" r:id="rId2"/>'
                "</sheets></workbook>",
            )
            z.writestr(
                "xl/_rels/workbook.xml.rels",
                f'<Relationships xmlns="{pns}">'
                f'<Relationship Id="rStyle" Type="{rns}/styles" Target="styles.xml"/>'
                f'<Relationship Id="rId1" Type="{rns}/worksheet" Target="worksheets/sheet1.xml"/>'
                f'<Relationship Id="rId2" Type="{rns}/worksheet" Target="worksheets/sheet2.xml"/>'
                "</Relationships>",
            )
            z.writestr(
                "xl/styles.xml",
                f'<styleSheet xmlns="{ns}"><cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14" applyNumberFormat="1"/></cellXfs></styleSheet>',
            )
            z.writestr(
                "xl/worksheets/sheet1.xml",
                f'<worksheet xmlns="{ns}"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>月度汇总表</t></is></c></row></sheetData></worksheet>',
            )
            hdr_xml = "".join(
                f'<c r="{chr(65 + c)}1" t="inlineStr"><is><t>{col}</t></is></c>'
                for c, col in enumerate(["日期", "时间", "方向", "证券代码", "委托编号", "成交编号", "股数", "成交价", "成交额", "费用合计", "净发生额"])
            )
            z.writestr(
                "xl/worksheets/sheet2.xml",
                f'<worksheet xmlns="{ns}"><sheetData><row r="1">{hdr_xml}</row>'
                f'<row r="2"><c r="A2" s="1" t="n"><v>{serial}</v></c>'
                '<c r="B2" t="inlineStr"><is><t>10:05:00</t></is></c>'
                '<c r="C2" t="inlineStr"><is><t>卖出</t></is></c>'
                '<c r="D2" t="inlineStr"><is><t>000001</t></is></c>'
                '<c r="E2" t="inlineStr"><is><t>O9</t></is></c>'
                '<c r="F2" t="inlineStr"><is><t>T9</t></is></c>'
                '<c r="G2"><v>100</v></c><c r="H2"><v>10.50</v></c><c r="I2"><v>1050.00</v></c>'
                '<c r="J2"><v>5.53</v></c><c r="K2"><v>1044.47</v></c></row>'
                "</sheetData></worksheet>",
            )
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        pv_multi = self.post("preview", kind="statement", raw_base64=b64)
        self.assertIsNone(pv_multi["preview_token"])
        self.assertTrue(pv_multi["errors"])
        self.assertEqual([s["name"] for s in pv_multi["sheets"]], ["汇总说明", "12月成交"])
        with self.assertRaisesRegex(ValueError, "未修正的错误"):
            self.post("confirm", kind="statement", raw_base64=b64, preview_token="invalid")
        self.assertEqual(len(self.book()["entries"]), 1)

        pv_sheet = self.post("preview", kind="statement", raw_base64=b64, sheet_name="12月成交")
        self.assertEqual(pv_sheet["errors"], [])
        self.assertEqual(pv_sheet["selected_sheet"], "12月成交")
        self.assertEqual(
            self.post("confirm", kind="statement", raw_base64=b64, sheet_name="12月成交", preview_token=pv_sheet["preview_token"])["imported"],
            1,
        )
        self.assertEqual(self.book()["summary"]["realized_pnl_fen"], 3938)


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
