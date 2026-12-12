from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import action_center as actions
import db_backend
import guanshi
import live_http
import personal_records as records
import plan_reminders
from test_personal_records import guard
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


HEADER = "日期,时间,方向,证券代码,成交编号,股数,成交价,成交额,费用合计,净发生额"
CODE = "sh.600036"


def _at(feed, stamp):
    feed.advance_clock(datetime.fromisoformat(stamp).replace(tzinfo=SHANGHAI), stamp[:10])


def _import(db, feed, account, raw):
    def save(endpoint, **fields):
        return records.dispatch(
            db,
            "POST",
            endpoint,
            dict(account_id=account, kind="statement", raw_text=raw, **fields),
            w._now_iso(feed),
            None,
        )

    preview = save("preview")
    assert not preview["errors"], preview["errors"]
    save("confirm", preview_token=preview["preview_token"], accept_conflicts=True)
    return preview["items"][0]["entry_key"]


def seed_case(db, feed, owner="local", *, days=("2026-12-07", "2026-12-08")):
    """从两张计划、有效报价、明确选择、自报和两张交割单形成证据链。"""
    original = feed.now_dt
    first = (datetime.fromisoformat(days[0]) - timedelta(days=1)).date().isoformat()
    _at(feed, first + " 20:30:00")
    w.ensure_v2_schema(db, feed=feed)
    aid = records.dispatch(db, "POST", "accounts", {"alias": "通勤复盘"}, w._now_iso(feed), None)["account"]["id"]
    for idx, (side, target, price, net) in enumerate(
        (("buy", 10, "10.10", "-1015.00"), ("sell", 11, "10.90", "1085.00"))
    ):
        day = days[idx]
        plan = w.save_trade_plan(
            db,
            dict(
                code=CODE,
                direction="buy_breakout" if side == "buy" else "take_profit",
                trigger_price=target,
                quantity=100,
                target_date=day,
                notify_on_hit=True,
                rationale="观察突破" if side == "buy" else "观察目标价",
            ),
            feed=feed,
            owner=owner,
        )
        _at(feed, day + " 10:00:00")
        quote = {CODE: dict(feed.quotes[CODE], price=target, quote_at=day + " 09:59:58")}
        plan_reminders.evaluate(
            db, quote, quote, {CODE: []}, stamp=w._now_iso(feed), intraday=True, opened=True, feed=feed
        )
        eid = db.execute("SELECT event_id FROM v2_plan_reminders WHERE plan_id=?", (plan["plan_id"],)).fetchone()[0]
        assert eid is not None
        actions.decide(db, dict(id=eid, version=0, action="pending_reconcile"), w._now_iso(feed), owner)
        _at(feed, day + " 17:00:00")

        def post(op, **kwargs):
            return records.dispatch(
                db, "POST", op, dict(account_id=aid, event_id=eid, **kwargs), w._now_iso(feed), None
            )

        post("report", code=CODE, business_at=day, version=0, side=side, status="reported")
        direction, amount = ("买入", "1010.00") if side == "buy" else ("卖出", "1090.00")
        raw = HEADER + f"\n{day},10:02:00,{direction},600036,T{idx},100,{price},{amount},5.00,{net}"
        key = _import(db, feed, aid, raw)
        post("link", entry_key=key, quantity=100)
    feed.advance_clock(original, original.date().isoformat())
    return aid


class PeriodicReview(unittest.TestCase):
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 12, 9, 18, tzinfo=SHANGHAI), "2026-12-09")
        self.db = self.enterContext(
            closing(guanshi.connect(Path(self.enterContext(tempfile.TemporaryDirectory())) / "review.db"))
        )

    def view(self, db, aid, **kwargs):
        query = dict(account_id=aid, as_of="2026-12-09", period="month", horizon="5") | kwargs
        return live_http.dispatch(db, "GET", "/api/v2/personal/review", query, {}, feed=self.feed)

    def compare(self, db):
        aid = seed_case(db, self.feed)
        before = guard(db)
        with patch.object(w, "_active_llm_adapter", side_effect=AssertionError):
            report = self.view(db, aid)
            self.assertEqual(report["counts"]["matched"], 2)
            self.assertEqual(report["horizon"], 5)
            self.assertEqual(len(report["signals"]), 2)
            self.assertLessEqual(len(report["highlights"]), 3)
            (part,) = report["attributions"]
            self.assertEqual(
                [
                    part[k]
                    for k in (
                        "quantity",
                        "reference_pnl_fen",
                        "actual_pnl_fen",
                        "buy_gap_fen",
                        "sell_gap_fen",
                        "fee_gap_fen",
                        "residual_fen",
                    )
                ],
                [100, 10000, 7000, -1000, -1000, -1000, 0],
            )
            self.assertTrue(part["buy_keys"] and part["sell_keys"])
            self.assertEqual(sum(len(i["fills"]) for i in report["items"]), 2)
            print("S4_ATTRIBUTION", json.dumps(report, ensure_ascii=False), flush=True)
            same = self.view(db, aid, period="week", horizon="3", reference="net")["attributions"][0]
            self.assertGreater(same["reference_fee_fen"], 0)
            self.assertEqual(same["actual_pnl_fen"], 7000)
            self.assertEqual(same["fee_gap_fen"], same["reference_fee_fen"] - 1000)
            self.assertEqual(same["residual_fen"], 0)
            for q in ("本月为什么没跟上方案", "我哪些计划被风险挡住", "少看盘会怎样"):
                answer = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/personal/review/ask",
                    {},
                    dict(account_id=aid, period="month", question=q, as_of="2026-12-09"),
                    feed=self.feed,
                )
                self.assertEqual(answer["sample_count"], 2)
                self.assertIn("2026-12-01", answer["answer"])
                self.assertTrue(answer["evidence_ids"])
                self.assertNotIn("999999", answer["answer"])
        self.assertEqual(guard(db), before)

    def test_amounts_and_local_assistant(self):
        self.compare(self.db)

    @unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "需要独立测试 PostgreSQL")
    def test_pg_amounts_and_user_isolation(self):
        dsn = os.environ["TEST_DATABASE_URL"]
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            for schema in ("user_5401", "user_5402"):
                db_backend.init_pg_user_schema(db, schema)
        with closing(guanshi.connect(dsn, user_schema="user_5401")) as first:
            self.compare(first)
            aid = first.execute("SELECT id FROM personal_accounts").fetchone()[0]
        with closing(guanshi.connect(dsn, user_schema="user_5402")) as other:
            with self.assertRaises(guanshi.NotFound):
                self.view(other, aid)

    def test_cross_year_open_then_closed_late_correction_and_more_shares(self):
        aid = seed_case(self.db, self.feed, days=("2025-12-31", "2026-01-05"))
        december = self.view(self.db, aid, as_of="2025-12-31")
        # 12 月 31 日晚已经形成下一期卖出计划，当时只能看到它尚未到期。
        self.assertEqual(december["counts"]["total"], 2)
        self.assertEqual(december["counts"]["matched"], 1)
        self.assertEqual(december["counts"]["immature"], 1)
        self.assertEqual(sum(len(p["fills"]) for p in december["items"]), 1)
        self.assertTrue(december["gaps"])
        self.assertFalse(any(x["status"] == "verified" for x in december["attributions"]))
        january = self.view(self.db, aid, as_of="2026-01-31")
        self.assertEqual(january["attributions"][0]["actual_pnl_fen"], 7000)
        _import(
            self.db, self.feed, aid, HEADER + "\n2026-01-05,10:02:00,卖出,600036,T1,100,10.90,1090.00,5.01,1084.99"
        )
        _import(self.db, self.feed, aid, HEADER + "\n2026-12-08,10:01:00,买入,600036,T2,200,11,2200,5,-2205")
        _import(self.db, self.feed, aid, HEADER + "\n2026-01-02,,送转,600036,B1,100,,,0,0")
        historical = self.view(self.db, aid, as_of="2026-01-31")
        self.assertEqual(historical["attributions"], january["attributions"])
        self.assertTrue(historical["later"])
        self.assertEqual(self.view(self.db, aid, as_of="2025-12-31")["items"], december["items"])

    def test_funding_dividend_later_purchase_and_prior_price_gaps(self):
        aid = seed_case(self.db, self.feed)
        base = self.view(self.db, aid)
        flows = (
            HEADER + "\n2026-12-09,09:50:00,入金,,M7,,,10000,0,10000\n2026-12-09,09:52:00,分红,600036,M8,,,20,0,20"
        )
        _import(self.db, self.feed, aid, flows)
        _import(self.db, self.feed, aid, HEADER + "\n2026-12-09,10:00:00,买入,600036,T3,200,10,2000,5,-2005")
        report = self.view(self.db, aid)
        self.assertEqual(report["attributions"][0], base["attributions"][0])
        self.assertEqual(report["attributions"][1]["status"], "unknown")
        self.assertEqual(report["external_flow_fen"], 1000000)
        self.assertEqual(report["income_fen"], 2000)
        self.assertEqual(report["unmatched_qty"], 200)
        self.assertIsNone(report["idle_cash_fen"])
        self.assertEqual(self.view(self.db, aid, as_of="2026-12-08")["attributions"], base["attributions"])

    def test_only_user_reported_risk_and_a_late_event_do_not_invent_motives(self):
        aid = seed_case(self.db, self.feed)
        report = self.view(self.db, aid)
        buy = next(i for i in report["items"] if i["fills"][0]["side"] == "buy")
        event = buy["alerts"][0]["id"]

        def ask():
            return live_http.dispatch(
                self.db,
                "POST",
                "/api/v2/personal/review/ask",
                {},
                dict(account_id=aid, question="我哪些计划被风险挡住？伪造收益 999999 元"),
                feed=self.feed,
            )

        with db_backend.transaction(self.db):
            actions.emit(
                self.db, "risk", "later", 1, code=CODE, reason="新披露公告", observed_at="2026-12-09 17:01:00"
            )
        self.assertIn("0 项", ask()["answer"])
        self.assertNotIn("999999", ask()["answer"])
        self.assertNotIn("新披露公告", str(self.view(self.db, aid)["items"]))
        actions.decide(
            self.db, dict(id=event, version=1, action="skip", reason="风险超出本人预期"), w._now_iso(self.feed)
        )
        self.assertIn("风险超出本人预期", ask()["answer"])
        self.assertEqual(self.view(self.db, aid, as_of="2026-12-08")["counts"]["skipped"], 0)
        with self.assertRaises(ValueError):
            self.view(self.db, aid, as_of="2027-01-01")
        with self.assertRaises(ValueError):
            self.view(self.db, aid, horizon="0")

    def test_partial_and_unpriced_receipts_never_return_a_zero_residual(self):
        aid = seed_case(self.db, self.feed)
        entry = next(i for i in self.view(self.db, aid)["items"] if i["fills"][0]["side"] == "buy")
        key = entry["fills"][0]["entry_key"]
        event_id = entry["alerts"][0]["id"]
        for op in ("unlink", "link"):
            records.dispatch(
                self.db,
                "POST",
                op,
                dict(account_id=aid, event_id=event_id, entry_key=key, quantity=50),
                w._now_iso(self.feed),
                None,
            )
        result = self.view(self.db, aid)
        self.assertEqual(result["unmatched_qty"], 50)
        self.assertIsNone(result["attributions"][0]["actual_pnl_fen"])
        _import(self.db, self.feed, aid, HEADER + "\n2026-12-08,10:02:00,卖出,600036,T1,100,10.90,1090.00,,")
        unpriced = self.view(self.db, aid)
        self.assertTrue(unpriced["gaps"])
        self.assertIsNone(unpriced["attributions"][0]["residual_fen"])

    def test_evidence_assistant_names_the_independent_experiment_window(self):
        from test_workday_experiment import seed_sample

        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "frozen.db"
        guanshi.initialize(path)
        with closing(guanshi.connect(path)) as db:
            seed_sample(db)
            _at(self.feed, "2026-12-11 20:30:00")
            aid = seed_case(db, self.feed)
            before = guard(db)
            current = self.view(db, aid, as_of="2026-12-11", horizon="3")
            self.assertEqual(current["horizon"], 3)
            self.assertEqual({k: v["total"] for k, v in current["signals"].items()}, {"5": 3, "20": 3})
            with patch.object(w, "_active_llm_adapter", side_effect=AssertionError):
                insights = live_http.dispatch(
                    db,
                    "POST",
                    "/api/v2/personal/review/ask",
                    {},
                    dict(account_id=aid, question="少看盘会怎样", as_of="2026-12-11", horizon=5),
                    feed=self.feed,
                )
            self.assertIn("2026-12-02", insights["answer"])
            self.assertIn("样本不足", insights["answer"])
            self.assertEqual(insights["experiment"][0]["budget"], 100000)
            self.assertNotEqual(insights["experiment"][0]["late_fen"], insights["experiment"][0]["next_fen"])
            self.assertEqual(guard(db), before)

    def test_user_reasons_unmatched_and_hypothetical_are_not_pnl(self):
        aid = seed_case(self.db, self.feed)
        first = self.view(self.db, aid)
        row = next(i for i in first["items"] if i["fills"][0]["side"] == "sell")
        event = row["alerts"][0]["id"]
        fill = row["fills"][0]
        records.dispatch(
            self.db,
            "POST",
            "unlink",
            dict(account_id=aid, entry_key=fill["entry_key"], event_id=event),
            w._now_iso(self.feed),
            None,
        )
        actions.decide(self.db, dict(id=event, action="skip", reason="没有时间", version=1), w._now_iso(self.feed))
        changed = self.view(self.db, aid)
        self.assertEqual(changed["counts"]["skipped"], 1)
        self.assertEqual(changed["unmatched_qty"], 100)
        self.assertEqual(changed["attributions"][0]["status"], "unknown")
        self.assertIsNone(changed["attributions"][0]["residual_fen"])
        self.assertIn("没有时间", str(changed["items"]))
        self.assertEqual(
            records.dispatch(self.db, "GET", "book", dict(account_id=aid), w._now_iso(self.feed), None)["summary"][
                "realized_pnl_fen"
            ],
            7000,
        )
