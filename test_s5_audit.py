"""合成交割、行动投递与个人核账的双库回归。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
import os
import sys
import unittest
from unittest.mock import patch

import action_center as ac
import briefings
import db_backend
import guanshi
import live_http
import market_feed
import personal_records as pr
import workbench_v2 as w
from test_periodic_review import seed_case
from test_personal_records import BUY_A, BUY_B, HEADER, PersonalCases, guard
from test_workbench_v2 import SHANGHAI
import test_personal_records as fixtures


class Audit:
    connect = fixtures.SQLitePersonal.connect
    setup_target = fixtures.SQLitePersonal.setup_target
    setUp = PersonalCases.setUp
    tearDown = PersonalCases.tearDown
    post = PersonalCases.post
    book = PersonalCases.book
    apply = PersonalCases.apply
    later = PersonalCases.later

    def account(self, alias):
        self.account_id = self.post("accounts", alias=alias)["account"]["id"]

    def test_F01_number_variants(self):
        short = BUY_A.replace("A01,", ",")
        for i, (first, second) in enumerate(((BUY_A, short), (short, BUY_A))):
            self.account("倒序" + str(i))
            stale = dict(kind="statement", raw_text=HEADER + "\n" + second)
            stale["preview_token"] = self.post("preview", **stale)["preview_token"]
            self.apply(HEADER + "\n" + first)
            self.assertEqual(self.post("confirm", **stale)["imported"], 0)
            self.assertEqual(self.book()["summary"]["cash_delta_fen"], -100166)
        self.account("同批")
        self.assertEqual(self.apply("\n".join((HEADER, BUY_A, short)))["imported"], 1)
        self.apply(HEADER + "\n" + BUY_A.replace("X01", "X09"))
        s = self.book()["summary"]
        self.assertEqual(
            (s["cash_delta_fen"], s["positions"][0]["quantity"]), (-200332, 200)
        )
        self.apply(HEADER + "\n" + BUY_A.replace("12-07", "12-08"))
        for changed in (
            BUY_A.replace("A01", "B01"),
            short.replace("1.66", "1.67"),
            BUY_A.replace("000001", "002415"),
        ):
            self.assertTrue(
                self.post(
                    "preview", kind="statement", raw_text=HEADER + "\n" + changed
                )["errors"]
            )

    def test_F01_old_conflict_revoke(self):
        self.apply(HEADER + "\n" + BUY_A)
        old = self.book()["entries"][0]
        with db_backend.transaction(self.db):
            pr._append(
                self.db,
                self.account_id,
                dict(old, entry_key="old", order_ref=None),
                old["batch_digest"],
                w._now_iso(self.feed),
                "verified",
                "旧单",
            )
        stamp = w._now_iso(self.feed)
        self.assertIsNone(self.book()["summary"]["cash_delta_fen"])
        self.assertEqual(len(self.book()["conflicts"]), 2)
        self.later()
        self.post("revoke", entry_key="old", version=1, reason="核对原单")
        self.assertEqual(
            self.apply(HEADER + "\n" + BUY_A.replace("A01,", ","))["imported"], 0
        )
        self.assertEqual(self.book()["summary"]["cash_delta_fen"], -100166)
        self.assertEqual(len(self.book(as_of=stamp)["conflicts"]), 2)

    def test_F02_signed_cash(self):
        header = "日期,方向,证券代码,成交编号,成交额,净发生额,费用合计"
        valid = "2026-12-02,分红,000001,Y,100,95,5"
        for name, code, net, fee in (
            ("分红", "000001", "120", ""),
            ("入金", "", "100.01", ""),
            ("补税", "000001", "-80", ""),
            ("出金", "", "-99.99", ""),
            ("分红", "000001", "95", "4.99"),
        ):
            raw = (
                header + "\n" + valid + f"\n2026-12-02,{name},{code},X,100,{net},{fee}"
            )
            args = dict(kind="statement", raw_text=raw)
            self.assertTrue(self.post("preview", **args)["errors"])
            with self.assertRaises(ValueError):
                self.post("confirm", **args)
            self.assertFalse(self.book()["batches"])
        self.apply(header + "\n" + valid + "\n2026-12-02,入金,,Z,100,100,0")
        self.assertEqual(self.book()["summary"]["realized_pnl_fen"], 9500)
        row = next(r for r in self.book()["entries"] if r["kind"] == "dividend")
        with db_backend.transaction(self.db):
            pr._append(
                self.db,
                self.account_id,
                dict(
                    row,
                    entry_key="old",
                    trade_ref=None,
                    net_cash_fen=12000,
                    fee_fen=None,
                ),
                row["batch_digest"],
                w._now_iso(self.feed),
                "verified",
                "旧单",
            )
        self.assertIsNone(self.book()["summary"]["realized_pnl_fen"])

    def test_F03_intervals(self):
        for day, num, bal in (
            ("12-02", 3, "1200"),
            ("11-30", 1, "1000"),
            ("12-01", 2, "1090"),
        ):
            args = dict(
                kind="statement",
                balance=bal,
                raw_text=f"日期,时间,方向,成交编号,成交额\n2026-{day},10:01:00,入金,Z{num},100",
            )
            self.post(
                "confirm",
                **args,
                preview_token=self.post("preview", **args)["preview_token"],
            )
        s = self.book()["summary"]
        self.assertIsNone(s["realized_pnl_fen"])
        self.assertEqual(s["balance_difference_fen"], 0)
        self.assertEqual(
            [i["difference_fen"] for i in s["balance_intervals"]], [-1000, 1000]
        )
        args.update(balance="1100")
        self.post(
            "confirm",
            **args,
            preview_token=self.post("preview", **args)["preview_token"],
        )
        self.assertTrue(
            all(
                i["status"] == "conflict"
                for i in self.book()["summary"]["balance_intervals"]
            )
        )

    def seed(self):
        self.account_id = seed_case(self.db, self.feed)
        self.before = guard(self.db)

    def review(self):
        return live_http.dispatch(
            self.db,
            "GET",
            "/api/v2/personal/review",
            dict(account_id=self.account_id, as_of="2026-12-09"),
            {},
            feed=self.feed,
        )

    def test_F04_plan_evidence(self):
        self.seed()
        report = self.book()["reports"][0]
        args = {
            k: report[k]
            for k in ("event_id", "business_at", "status", "code", "side", "version")
        }
        for change in (
            dict(code="000001"),
            dict(quantity=10),
            dict(business_at="2026-12-05"),
            dict(side="sell" if report["side"] == "buy" else "buy"),
        ):
            with self.assertRaises(ValueError):
                self.post("report", **(args | change))
        self.post("report", **args, note="核对")
        self.assertEqual(self.review()["counts"]["matched"], 2)
        with db_backend.transaction(self.db):
            self.db.execute(
                "UPDATE personal_reports SET quantity=10 WHERE account_id=? AND event_id=?",
                (self.account_id, report["event_id"]),
            )
        self.assertEqual(self.review()["counts"]["matched"], 1)
        self.assertFalse(
            [a for a in self.review()["attributions"] if a["status"] == "verified"]
        )
        self.assertEqual(self.book()["summary"]["cash_delta_fen"], 7000)

    def test_F04_many_to_one(self):
        with db_backend.transaction(self.db):
            eid = ac.emit(
                self.db,
                "price",
                1,
                1,
                observed_at="2026-12-07 10:00:00",
                code="sz.000001",
                reason="核验",
            )
        ac.decide(
            self.db,
            dict(id=eid, version=0, action="pending_reconcile"),
            w._now_iso(self.feed),
        )
        self.post(
            "report",
            event_id=eid,
            code="000001",
            side="buy",
            business_at="2026-12-07",
            status="reported",
            quantity=100,
            version=0,
        )
        self.apply("\n".join((HEADER, BUY_A, BUY_B)))
        a, b = self.book()["entries"]
        self.post("link", event_id=eid, entry_key=a["entry_key"], quantity=40)
        with self.assertRaises(ValueError):
            self.post("link", event_id=eid, entry_key=b["entry_key"], quantity=61)
        self.post("link", event_id=eid, entry_key=b["entry_key"], quantity=60)
        self.assertEqual(sum(r["quantity"] for r in self.book()["links"]), 100)

    def schedule(self, action, first=503):
        cfg = dict(
            enabled=True,
            channel_type="feishu",
            webhook_url="https://notify.invalid/test",
        )
        w.save_alert_settings(self.db, cfg, feed=self.feed)
        stamp = w._now_iso(self.feed)
        ac.configure(self.db, dict(enabled=True, external=True), stamp)
        with db_backend.transaction(self.db):
            eid = ac.emit(
                self.db,
                "summary",
                1,
                1,
                observed_at=stamp,
                reason="隐私内容",
                valid_until="2026-12-10 18:00:00",
            )
            key = ac.queue_external(self.db, eid, stamp)
        self.sent = []

        def send(*args):
            self.sent.append((w._now_iso(self.feed), str(args[1])))
            return (first if len(self.sent) == 1 else 200, '{"code":0}')

        self.send = send
        w.deliver_alert(self.db, key, self.feed, http_post_fn=send)
        ac.decide(
            self.db,
            dict(
                id=eid,
                version=0,
                action=action,
                reason="不操作",
                remind_at="2026-12-09 17:15:00",
            ),
            "2026-12-09 17:00:20",
        )
        return eid

    def tick(self, stamp):
        self.feed.advance_clock(
            datetime.fromisoformat(stamp).replace(tzinfo=SHANGHAI), stamp[:10]
        )
        with closing(self.connect()) as db:
            briefings.tick(db, self.feed, http_post_fn=self.send)

    def test_F05_stop_old_delivery(self):
        self.schedule("skip")
        self.tick("2026-12-09 17:01:00")
        self.assertEqual(len(self.sent), 1)
        row = self.db.execute(
            "SELECT status,error_msg FROM v2_alert_logs WHERE category='action'"
        ).fetchone()
        self.assertEqual(row[0], "cancelled")
        self.assertTrue(row[1])

    def test_N01_reschedule(self):
        with patch.dict(os.environ, GUANSHI_PUBLIC_ORIGIN="https://audit.invalid"):
            eid = self.schedule("later", 200)
            ac.decide(
                self.db,
                dict(
                    id=eid, version=1, action="later", remind_at="2026-12-10 10:30:00"
                ),
                "2026-12-09 17:01:00",
            )
            self.tick("2026-12-09 17:16:00")
            self.assertEqual(len(self.sent), 1)
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(self.tick, ["2026-12-10 10:30:00"] * 2))
            self.tick("2026-12-10 10:31:00")
            self.assertEqual(len(self.sent), 2)
            for _, message in self.sent:
                self.assertIn(
                    "https://audit.invalid/live.html#actions?id=" + eid, message
                )
                self.assertNotIn("隐私内容", message)

    def test_N01_cli_origin_lifetime(self):
        key = "GUANSHI_PUBLIC_ORIGIN"
        target = self.dsn if hasattr(self, "dsn") else str(self.path)
        argv = [
            "guanshi.py",
            "--db",
            target,
            "serve",
            "--no-schedule",
            "--public-origin",
            "https://audit.invalid",
        ]
        with patch.dict(os.environ), patch.object(sys, "argv", argv):
            for previous in (None, "https://other.invalid"):
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous

                def serve(*args, **kwargs):
                    self.assertEqual(kwargs["public_origin"], "https://audit.invalid")
                    self.assertIn(
                        "https://audit.invalid/live.html", ac._message("a" * 32)
                    )
                    if previous:
                        raise RuntimeError("合成中断")

                with (
                    self.subTest(previous=previous),
                    patch.object(live_http, "serve", side_effect=serve),
                ):
                    if previous is None:
                        guanshi.cli()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "合成中断"):
                            guanshi.cli()
                    self.assertEqual(os.environ.get(key), previous)

    def test_N01_expired_external_card_is_read_only(self):
        eid = self.schedule("later", 200)
        stamp = "2026-12-10 18:00:00"
        item = ac.read(self.db, dict(id=eid), stamp)["items"][0]
        self.assertTrue(item["receipt_only"])
        for action in ("skip", "read", "pending_reconcile"):
            with self.assertRaises(ValueError):
                ac.decide(
                    self.db,
                    dict(id=eid, version=1, action=action, reason="过期"),
                    stamp,
                )
        self.assertEqual(ac.read(self.db, dict(id=eid), stamp)["items"][0], item)

    def test_N01_quiet_and_no_url(self):
        self.schedule("later")
        ac.configure(self.db, dict(quiet_start="17:10"), "2026-12-09 17:05:00")
        self.tick("2026-12-09 17:15:00")
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("/live.html", self.sent[0][1])

    def test_N02_open_items(self):
        self.seed()

        def count():
            return briefings._observe(
                self.db, self.feed, "local", w._now_iso(self.feed), "evening"
            )["outstanding"]

        link = self.book()["links"][0]
        args = {k: link[k] for k in ("event_id", "entry_key")}
        self.assertEqual(count(), 0)
        self.later()
        self.post("unlink", **args)
        self.assertEqual(count(), 1)
        self.post("link", **args, quantity=40)
        self.assertEqual(count(), 1)
        self.post("unlink", **args)
        self.post("link", **args, quantity=100)
        self.assertEqual(count(), 0)

    def checkpoint(self, at="2026-12-09 15:00:00", **kw):
        args = (
            dict(
                as_at=at,
                scope="partial",
                positions={"000001": 100},
                cash="0",
                revision=0,
                source="盘后核对",
            )
            | kw
        )
        return self.post("checkpoint", **args)

    def test_N02_checkpoint(self):
        self.apply(HEADER + "\n" + BUY_A)
        a = self.checkpoint(positions={"000001": 200})
        self.assertEqual(a["id"], self.checkpoint(positions={"000001": 200})["id"])
        b = self.book()
        self.assertEqual(b["summary"]["positions"][0]["quantity"], 100)
        self.assertEqual(b["checkpoints"][0]["differences"]["sz.000001"], 100)
        self.assertEqual(b["checkpoints"][0]["cash_fen"], 0)
        stamp = w._now_iso(self.feed)
        self.later()
        self.checkpoint(revision=1, id=a["id"], cash="")
        self.assertIsNone(self.book()["checkpoints"][0]["cash_fen"])
        self.assertEqual(self.book(as_of=stamp)["checkpoints"], b["checkpoints"])
        with self.assertRaises(ValueError):
            self.checkpoint(revision=1, id=a["id"], cash="88")

    def test_N02b_order_cash(self):
        import quant_auto

        for status, side, amount, fee, net in (
            ("filled", "buy", 120000, 31.2, -12003120),
            ("filled", "sell", 61000, 46.36, 6095364),
            ("pending", "buy", 0, 0, None),
            ("rejected", "sell", 0, 0, None),
            ("filled", "buy", 100, None, None),
            ("filled", "sell", 100, 0, 10000),
        ):
            order = dict(
                id=1,
                code="sh.688256",
                name="合成",
                order_type="market",
                quantity=200,
                status=status,
                side=side,
                amount=amount,
                filled_amount=amount,
                fee=fee,
                exec_price=600,
                filled_price=600,
                frozen_cash=0,
                limit_price=None,
                realized_pnl=None,
                trade_date="2026-12-03",
                filled_at=None,
                settled_at=None,
                submitted_at=None,
                submitted_trade_date=None,
                fill_sequence=None,
                filled_trade_date="2026-12-03",
                signal_date="2026-12-02",
                created_at="",
                note="",
                reason="",
                source_snapshot_id=None,
            )
            self.assertEqual(w._fmt_paper_order(order)["net_cash_fen"], net)
            self.assertEqual(quant_auto._format_order(order)["net_cash_fen"], net)

    def test_N03_metrics_and_shared_quote(self):
        import time

        counts = []
        for n in (3, 30):
            if counts:
                self.post(
                    "delete",
                    confirm_delete=True,
                    preview_token=self.post("delete", dry_run=True)["preview_token"],
                )
                self.account("三十只")
            codes = self.portfolio(n)
            sql = []
            with (
                patch.object(
                    self.feed, "batch_quotes", wraps=self.feed.batch_quotes
                ) as quotes,
                patch.object(
                    self.feed, "stock_events", wraps=self.feed.stock_events
                ) as events,
            ):
                if db_backend.is_postgres_conn(self.db):
                    execute = self.db.execute

                    def collect(query, *args, **kw):
                        sql.append(query)
                        return execute(query, *args, **kw)

                    hook = patch.object(self.db, "execute", side_effect=collect)
                else:
                    from contextlib import nullcontext

                    hook = nullcontext()
                    self.db.set_trace_callback(sql.append)
                with hook:
                    start = time.perf_counter()
                    snapshot = briefings._observe(
                        self.db, self.feed, "local", w._now_iso(self.feed), "evening"
                    )
                    duration = 1000 * (time.perf_counter() - start)
                if not db_backend.is_postgres_conn(self.db):
                    self.db.set_trace_callback(None)
                self.assertEqual(snapshot["coverage"]["verified"], n)
                self.assertEqual(quotes.call_count, 1)
                for code in codes:
                    self.assertEqual(quotes.call_args.args[0].count(code), 1)
                    self.assertEqual(
                        sum(call.args[0] == code for call in events.call_args_list), 1
                    )
                counts.append(len(sql))
                print(
                    "S5_METRICS",
                    json.dumps(
                        dict(
                            db=type(self).__name__,
                            n=n,
                            sql=len(sql),
                            quote_batches=quotes.call_count,
                            event_calls=events.call_count,
                            personal_event_calls=n,
                            ms=round(duration, 3),
                        )
                    ),
                    flush=True,
                )
        self.assertEqual(counts[0], counts[1])

    def test_N01_N02_N03_ten_sessions(self):
        from test_briefings import DAYS
        import personal_checks

        def at(day, hm):
            self.feed.advance_clock(
                datetime.fromisoformat(day + " " + hm).replace(tzinfo=SHANGHAI), day
            )
            return w._now_iso(self.feed)

        at(DAYS[0], "16:00")
        self.account("合成十日")
        w.save_alert_settings(
            self.db,
            dict(
                enabled=True,
                channel_type="feishu",
                webhook_url="https://notify.invalid/test",
            ),
            feed=self.feed,
        )
        ac.configure(
            self.db,
            dict(enabled=True, external=True, closing=None, evening=None, morning=None),
            w._now_iso(self.feed),
        )
        self.post("coverage", enabled=True, allow_query=True, version=0)
        code = "sz.002415"
        self.apply(
            HEADER
            + "\n"
            + BUY_A.replace("000001", "002415").replace("2026-12-07", DAYS[0])
        )
        self.feed.quotes[code] = dict(code=code, price=10)
        for i, day in enumerate(DAYS):
            stamp = at(day, "17:00")
            line = (
                BUY_A.replace("2026-12-07", day)
                .replace("X01", "Q02")
                .replace("000001", "002415")
            )
            args = dict(raw_text=HEADER + "\n" + line, kind="statement")
            pre = self.post("preview", **args)
            self.post("confirm", **args, preview_token=pre["preview_token"])
            self.checkpoint(
                at=day + " 15:00:00", positions={code: 100 * (i + 2)}, cash=""
            )
            with db_backend.transaction(self.db):
                eid = ac.emit(
                    self.db,
                    "price",
                    "check" + day,
                    1,
                    observed_at=day + " 10:01:00",
                    code=code,
                    reason="个人核对",
                )
                remind = ac.emit(
                    self.db,
                    "summary",
                    "notify" + day,
                    1,
                    observed_at=stamp,
                    reason="隐私字段",
                    valid_until=day + " 18:00:00",
                )
            ac.decide(
                self.db, dict(id=eid, action="pending_reconcile", version=0), stamp
            )
            ac.decide(
                self.db,
                dict(id=remind, version=0, action="later", remind_at=day + " 17:15:00"),
                stamp,
            )
            if i == 3:
                ac.decide(
                    self.db,
                    dict(id=remind, version=1, action="skip", reason="不再需要"),
                    stamp,
                )
            self.post(
                "report",
                code=code,
                quantity=100,
                event_id=eid,
                status="reported",
                business_at=day,
                side="buy",
                version=0,
            )

            def pending():
                return pr.overview(self.db, "local", w._now_iso(self.feed))["total"]

            trace = [pending()]
            link = dict(event_id=eid, entry_key=pre["items"][0]["entry_key"])
            for op in ("link", "unlink", "link"):
                self.post(op, **link, quantity=100)
                trace.append(pending())
            self.assertEqual(trace, [1, 0, 1, 0])
            self.sent = []

            def send(*args):
                self.sent.append(w._now_iso(self.feed))
                self.assertFalse(
                    any(
                        word in str(args[1])
                        for word in ("隐私字段", "002415", "合成十日", "100股")
                    )
                )
                return 200, '{"code":0}'

            self.send = send
            due = day + (" 18:01:00" if i == 6 else " 17:15:00")
            self.tick(day + " 17:14:00")
            self.tick(due)
            self.tick(due)
            expected = [] if i in (3, 6) else [due]
            self.assertEqual(self.sent, expected)
            if i == 5:
                missing = self.feed.quotes.pop(code)
            snapshot = briefings._observe(self.db, self.feed, "local", due, "evening")
            scope = snapshot["coverage"]
            with db_backend.transaction(self.db):
                personal_checks.save_inspections(self.db, scope, due)
            verified = 0 if i == 5 else 1
            self.assertEqual((scope["verified"], scope["total"]), (verified, 1))
            if i == 5:
                self.feed.quotes[code] = missing
            print(
                "S5_DAY",
                json.dumps(
                    dict(
                        db=type(self).__name__,
                        day=day,
                        expected=expected,
                        actual=self.sent,
                        pending=trace,
                        expected_pending=[1, 0, 1, 0],
                        complete=2,
                        reopen=1,
                        verified=scope["verified"],
                        total=1,
                        expected_verified=verified,
                        exception={3: "skip", 5: "missing_quote", 6: "expired"}.get(i),
                    )
                ),
                flush=True,
            )
            if i in (2, 5):
                holiday = "2026-09-26" if i == 2 else "2026-10-01"
                self.tick(holiday + " 17:15:00")
                self.assertEqual(self.sent, expected)
                self.assertEqual(
                    personal_checks._expected_day(self.db, holiday + " 17:15:00"), day
                )

    def test_N01_expire_disable_and_replay(self):
        eid = self.schedule("later", 200)
        ac.configure(self.db, dict(external=False), "2026-12-09 17:05:00")
        ac.configure(self.db, dict(external=True), "2026-12-09 17:08:00")
        self.tick("2026-12-09 17:15:00")
        self.assertEqual(len(self.sent), 1)
        with self.assertRaises(ValueError):
            ac.decide(
                self.db,
                dict(
                    id=eid, action="later", version=1, remind_at="2026-12-10 18:00:00"
                ),
                "2026-12-09 17:16:00",
            )
        with self.assertRaises(guanshi.NotFound):
            ac.decide(
                self.db,
                dict(id=eid, action="skip", version=1, reason="错误账户"),
                "2026-12-09 17:16:00",
                "user:404",
            )
        ac.decide(
            self.db,
            dict(id=eid, action="later", version=1, remind_at="2026-12-09 17:20:00"),
            "2026-12-09 17:16:00",
        )
        ac.configure(self.db, dict(daily_limit=1), "2026-12-09 17:18:00")
        self.tick("2026-12-09 17:20:00")
        self.assertEqual(len(self.sent), 1)
        self.assertIn(
            "上限",
            ac.read(self.db, dict(id=eid), w._now_iso(self.feed))["items"][0][
                "reminder_reason"
            ],
        )

    def test_F04_concurrent_and_accounts(self):
        with db_backend.transaction(self.db):
            eid = ac.emit(
                self.db,
                "price",
                123,
                1,
                observed_at="2026-12-07 10:00:00",
                code="sz.000001",
                reason="合成",
            )
        ac.decide(
            self.db,
            dict(id=eid, version=0, action="pending_reconcile"),
            w._now_iso(self.feed),
        )
        report = dict(
            code="000001",
            event_id=eid,
            side="buy",
            status="reported",
            business_at="2026-12-07",
            quantity=100,
            version=0,
        )
        self.post("report", **report)
        self.apply("\n".join((HEADER, BUY_A, BUY_B)))
        keys = [r["entry_key"] for r in self.book()["entries"]]

        def claim(key):
            with closing(self.connect()) as db:
                try:
                    pr.dispatch(
                        db,
                        "POST",
                        "link",
                        dict(
                            account_id=self.account_id,
                            event_id=eid,
                            entry_key=key,
                            quantity=100,
                        ),
                        w._now_iso(self.feed),
                        None,
                    )
                except ValueError as exc:
                    self.assertIn("股数", str(exc))
                    return 0
                return 1

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(claim, keys)), [0, 1])
        first = self.account_id
        self.assertEqual(
            pr.overview(self.db, "local", w._now_iso(self.feed))["total"], 0
        )
        self.account("第二独立账户")
        self.post("report", **report)
        self.assertEqual(
            pr.overview(self.db, "local", w._now_iso(self.feed))["total"], 1
        )
        self.assertFalse(self.book(account_id=first)["issues"])
        with self.assertRaises(guanshi.NotFound):
            self.post("link", event_id=eid, entry_key=keys[0], quantity=1)
        self.assertEqual(len(self.book(account_id=first)["links"]), 1)

    def test_F05_lost_receipt_and_changed_target(self):
        self.schedule("later", 503)
        w.save_alert_settings(
            self.db,
            dict(
                enabled=True,
                channel_type="feishu",
                webhook_url="https://other.invalid/test",
            ),
            feed=self.feed,
        )
        self.tick("2026-12-09 17:15:00")
        self.assertEqual(len(self.sent), 1)
        for i, expected in enumerate(("unknown", "failed", "accepted")):
            stamp = w._now_iso(self.feed)
            with db_backend.transaction(self.db):
                event = ac.emit(
                    self.db,
                    "summary",
                    "other" + str(i),
                    1,
                    observed_at=stamp,
                    reason="仅站内",
                )
                key = ac.queue_external(self.db, event, stamp, important=True)
            attempts = []

            def send(*args):
                attempts.append(1)
                if i == 0:
                    raise TimeoutError()
                if i == 1:
                    return 200, '{"code":1}'
                return (503, "") if len(attempts) == 1 else (200, '{"code":0}')

            self.send = send
            w.deliver_alert(self.db, key, self.feed, http_post_fn=send)
            self.tick("2026-12-09 17:" + str(16 + i) + ":00")
            row = self.db.execute(
                "SELECT status,attempt_history FROM v2_alert_logs WHERE dedup_key=?",
                (key,),
            ).fetchone()
            self.assertEqual(row[0], expected)
            self.assertEqual(len(json.loads(row[1])), 2 if i == 2 else 1)

    def test_N03_correction_cutoff_and_source(self):
        import personal_checks

        code = self.portfolio(1)[0]
        with db_backend.transaction(self.db):
            self.db.execute(
                "INSERT INTO v2_watchlist(code,name,sort_order,added_at) VALUES(?,?,?,?)",
                (code, "合成", 100, w._now_iso(self.feed)),
            )
        link = "https://www.cninfo.com.cn/fixture"

        def observe(title):
            self.feed.events_by_code[code] = dict(
                announcements=[
                    dict(title=title, date="2026-12-09", url=link),
                    dict(title="未来公告", date="2026-12-10", url=link + "2"),
                ]
            )
            stamp = w._now_iso(self.feed)
            with patch.object(
                self.feed, "stock_events", wraps=self.feed.stock_events
            ) as events:
                scope = briefings._observe(
                    self.db, self.feed, "local", stamp, "evening"
                )["coverage"]
            self.assertEqual(sum(c.args[0] == code for c in events.call_args_list), 1)
            with db_backend.transaction(self.db):
                personal_checks.save_inspections(self.db, scope, stamp)
            return stamp

        first = observe("首次")
        self.later()
        current = observe("更正")
        for stamp, title in ((first, "首次"), (current, "更正")):
            entry = pr.overview(self.db, "local", stamp)["coverage"]["accounts"][0][
                "items"
            ][0]
            self.assertIn("自选", entry["sources"])
            self.assertEqual([e["title"] for e in entry["events"]], [title])
        self.later()
        self.post("coverage", enabled=False, allow_query=False, version=1)
        snapshot = briefings._observe(
            self.db, self.feed, "local", w._now_iso(self.feed), "evening"
        )
        self.assertIn(code, snapshot["codes"])
        self.assertFalse(snapshot["coverage"]["accounts"])
        self.assertEqual(
            pr.overview(self.db, "local", first)["coverage"]["verified"], 1
        )

    def test_N03_stale_close_and_bonus(self):
        code = self.portfolio(1)[0]
        self.feed.events_by_code[code] = dict(
            corporate_actions=[
                dict(ex_date="2026-12-09", bonus_share_per_10=5, cash_div_per_10=0)
            ]
        )

        def observe():
            return briefings._observe(
                self.db, self.feed, "local", w._now_iso(self.feed), "evening"
            )["coverage"]

        self.assertEqual(observe()["verified"], 0)
        self.feed.advance_clock(
            datetime(2026, 12, 10, 17, tzinfo=SHANGHAI), "2026-12-10"
        )
        self.assertIn("过期", observe()["accounts"][0]["items"][0]["problem"])

    def test_N02_conflicts_empty_partial_and_cross_account(self):
        self.apply(HEADER + "\n" + BUY_A)
        self.assertIsNotNone(self.checkpoint(cash="", positions={"002415": 0}))
        self.assertEqual(self.book()["checkpoints"][0]["differences"], {"sz.002415": 0})
        self.checkpoint(positions={}, scope="full", cash="0")
        self.checkpoint(positions={}, scope="partial", cash="1")
        data = self.book()
        self.assertTrue(data["summary"]["balance_conflicts"])
        self.assertTrue(any(i["kind"] == "证券数量差异" for i in data["issues"]))
        self.assertEqual(data["summary"]["positions"][0]["quantity"], 100)
        item = data["checkpoints"][0]
        self.account("无权更正")
        with self.assertRaises(ValueError):
            self.checkpoint(id=item["id"], revision=1)
        self.assertFalse(self.book()["checkpoints"])

    def test_F04_stale_revision_and_old_plan(self):
        self.seed()
        before = self.book()
        link = before["links"][0]
        args = {k: link[k] for k in ("entry_key", "event_id")}
        self.post("unlink", **args)
        with self.assertRaises(ValueError):
            self.post(
                "link",
                **args,
                quantity=100,
                account_revision=before["account"]["revision"],
            )
        self.later()
        with db_backend.transaction(self.db):
            self.db.execute(
                "UPDATE v2_plan_reminders SET retired_at=? WHERE event_id=?",
                (w._now_iso(self.feed), link["event_id"]),
            )
        with self.assertRaises(ValueError):
            self.post("link", **args, quantity=100)

    def test_N01_read_retains_decision(self):
        eid = self.schedule("later", 200)
        ac.decide(
            self.db, dict(id=eid, version=1, action="read"), "2026-12-09 17:04:00"
        )
        item = ac.read(self.db, dict(id=eid), "2026-12-09 17:06:00")["items"][0]
        self.assertTrue(item["deferred"])
        self.tick("2026-12-09 17:15:00")
        self.assertEqual(len(self.sent), 2)
        ac.decide(
            self.db,
            dict(id=eid, version=2, action="pending_reconcile"),
            "2026-12-09 17:16:00",
        )
        ac.decide(
            self.db, dict(id=eid, version=3, action="read"), "2026-12-09 17:17:00"
        )
        self.assertEqual(
            pr.overview(self.db, "local", "2026-12-09 17:18:00")["total"], 1
        )

    def test_N03_window_recovery(self):
        code = self.portfolio(1)[0]
        quote = self.feed.quotes.pop(code)
        ac.configure(
            self.db, dict(evening="17:00", morning=None), w._now_iso(self.feed)
        )

        def status():
            with patch.object(briefings, "_scope", return_value=(set(), [], [])):
                briefings.tick(
                    self.db,
                    self.feed,
                    http_post_fn=lambda *_: self.fail("站内检查不能外发"),
                )
            return pr.overview(self.db, "local", w._now_iso(self.feed))["coverage"]

        self.assertEqual(status()["verified"], 0)
        self.feed.quotes[code] = quote
        self.feed.advance_clock(
            datetime(2026, 12, 9, 17, 5, tzinfo=SHANGHAI), "2026-12-09"
        )
        self.assertEqual(status()["verified"], 1)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM personal_inspections").fetchone()[0],
            2,
        )
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM v2_action_events WHERE code=?", (code,)
            ).fetchone()[0],
            0,
        )

    def test_F02_split_and_unknown(self):
        head = "日期,方向,证券代码,成交编号,成交额,净发生额,佣金,过户费,印花税,其他费用,费用合计"
        for fee in ("1,2,1,1,5", "1,2,1,1,", "5,,,,"):
            self.account("费用" + fee)
            self.apply(head + "\n2026-12-02,分红,000001,D,100,95," + fee)
            self.assertEqual(self.book()["summary"]["income_fen"], 9500)
        for fee in ("5.01,,,,", "1,2,1,1,4.99"):
            self.assertTrue(
                self.post(
                    "preview",
                    kind="statement",
                    raw_text=head + "\n2026-12-02,分红,000001,D,100,95," + fee,
                )["errors"]
            )
        self.assertIsNone(self.book()["entries"][0]["fee_fen"])

    def test_N02b_real_simulated_sale(self):
        from decimal import Decimal
        import test_quant_auto
        import quant_auto as qa

        qa.invalidate_quant_caches()
        self.addCleanup(qa.invalidate_quant_caches)
        first = test_quant_auto.QuantFakeFeed()
        first.now_dt = first.now_dt.replace(hour=20, minute=30)
        bot = qa.create_bot(
            self.db,
            dict(
                strategy_id="etf_rotation",
                initial_cash=100000,
                params=dict(rebalance_days=1),
            ),
            feed=first,
        )
        day_two = test_quant_auto.QuantFakeFeed(extra_day=True)
        # 压低红利ETF收盘价以触发真实模拟调仓卖出信号。
        day_two.quotes["sh.510880"]["price"] = 3.60
        day_two.bars_by_code["sh.510880"][-1]["close"] = 3.60
        qa.sync_bot(self.db, bot["id"], feed=day_two)
        days = test_quant_auto._weekdays("2026-04-01", 166)
        with patch.object(test_quant_auto, "_weekdays", return_value=days):
            later = test_quant_auto.QuantFakeFeed(extra_day=True)
        # 保留昨日（day_two）已结算收盘价 3.60，保持两日历史 K 线与昨收自洽。
        import market_feed
        later.bars_by_code["sh.510880"][-2]["close"] = 3.60
        later.bars_by_code["sh.510880"][-1]["previous_close"] = 3.60
        dn, up = market_feed.calc_price_limits("sh.510880", 3.60, day=later.trade_date)
        later.quotes["sh.510880"].update(prev_close=3.60, limit_down=dn, limit_up=up)
        qa.sync_bot(self.db, bot["id"], feed=later)
        self.before = guard(self.db)
        detail = qa.get_bot_detail(self.db, bot["id"], feed=later)
        self.assertTrue(
            any(
                o["side"] == "sell" and o["status"] == "filled"
                for o in detail["orders"]
            )
        )
        for order in detail["orders"]:
            row = self.db.execute(
                "SELECT amount,fee,side,status FROM v2_quant_orders WHERE id=?",
                (order["id"],),
            ).fetchone()
            cash = (
                Decimal(str(row["amount"])) * (1 if row["side"] == "sell" else -1)
                - Decimal(str(row["fee"]))
            ) * 100
            self.assertEqual(
                order["net_cash_fen"], cash if row["status"] == "filled" else None
            )
        print(
            "S5_SALE",
            json.dumps(
                dict(db=type(self).__name__, orders=detail["orders"]),
                ensure_ascii=False,
            ),
            flush=True,
        )

    def portfolio(self, n, *, online=True):
        codes = ["sz." + str(2415 + i).zfill(6) for i in range(n)]
        rows = [
            BUY_A.replace("000001", code[-6:]).replace("X01", "X" + str(i))
            for i, code in enumerate(codes)
        ]
        self.apply("\n".join([HEADER] + rows))
        self.checkpoint(positions=dict.fromkeys(codes, 100), scope="full")
        self.post("coverage", enabled=True, allow_query=online, version=0)
        for code in codes:
            self.feed.quotes[code] = dict(
                price=10,
                code=code,
                trade_date="2026-12-09",
                quote_at="2026-12-09 15:00:00",
            )
        return codes

    def test_N03_partial_and_isolation(self):
        codes = self.portfolio(3)
        self.account("第二账户")
        self.portfolio(1)
        self.feed.quotes.pop(codes[2])
        with patch.object(
            self.feed, "stock_events", wraps=self.feed.stock_events
        ) as fetch:
            snap = briefings._observe(
                self.db, self.feed, "local", w._now_iso(self.feed), "evening"
            )
        self.assertEqual(
            (snap["coverage"]["total"], snap["coverage"]["verified"]), (3, 2)
        )
        self.assertEqual(sum(c.args[0] == codes[0] for c in fetch.call_args_list), 1)
        self.assertEqual(len(snap["coverage"]["accounts"]), 2)
        self.assertNotIn(
            codes[0],
            briefings._observe(
                self.db, self.feed, "user:404", w._now_iso(self.feed), "evening"
            )["codes"],
        )
        self.feed.quotes[codes[2]] = dict(self.feed.quotes[codes[0]], code=codes[2])
        self.assertEqual(
            briefings._observe(
                self.db, self.feed, "local", w._now_iso(self.feed), "evening"
            )["coverage"]["verified"],
            3,
        )
        self.post(
            "delete",
            confirm_delete=True,
            preview_token=self.post("delete", dry_run=True)["preview_token"],
        )
        self.assertEqual(
            len(
                briefings._observe(
                    self.db, self.feed, "local", w._now_iso(self.feed), "evening"
                )["coverage"]["accounts"]
            ),
            1,
        )

    def test_N03_cache_only_and_sale(self):
        code = self.portfolio(1, online=False)[0]
        with (
            patch.object(self.feed, "batch_quotes", wraps=self.feed.batch_quotes) as q,
            patch.object(self.feed, "stock_events", wraps=self.feed.stock_events) as ev,
        ):
            snap = briefings._observe(
                self.db, self.feed, "local", w._now_iso(self.feed), "evening"
            )
        self.assertEqual(snap["coverage"]["verified"], 0)
        self.assertTrue(all(code not in c.args[0] for c in q.call_args_list))
        self.assertTrue(all(c.args[0] != code for c in ev.call_args_list))
        self.apply(
            HEADER + "\n2026-12-09,15:01:00,卖出,深市,002415,S1,S2,100,10,1000,5,995"
        )
        self.assertNotIn(
            code,
            briefings._observe(
                self.db, self.feed, "local", w._now_iso(self.feed), "evening"
            )["codes"],
        )

    def test_N03_coverage_and_revoke(self):
        self.apply(HEADER + "\n" + BUY_A.replace("000001", "002415"))
        code = "sz.002415"
        self.checkpoint(positions={code: 100})

        def observe():
            return briefings._observe(
                self.db, self.feed, "local", w._now_iso(self.feed), "evening"
            )

        self.assertNotIn(code, observe()["codes"])
        args = dict(enabled=True, allow_query=True, version=0)
        self.post("coverage", **args)
        self.feed.quotes[code] = dict(
            code=code, price=10, trade_date="2026-12-09", quote_at="2026-12-09 15:00:00"
        )
        with patch.object(
            self.feed,
            "stock_events",
            side_effect=lambda c: market_feed.empty_stock_events(c, "2026-12-09"),
        ):
            snap = observe()
            self.assertIn(code, snap["codes"])
            self.assertEqual(snap["coverage"]["verified"], 1)
            self.assertEqual(snap["coverage"]["total"], 1)
            self.post("coverage", enabled=False, allow_query=False, version=1)
            self.assertNotIn(code, observe()["codes"])
            with self.assertRaises(ValueError):
                self.post("coverage", **args)


class SQLiteAudit(Audit, unittest.TestCase):
    pass


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "需要独立测试 PostgreSQL")
class PgAudit(Audit, unittest.TestCase):
    def setup_target(self):
        self.dsn = os.environ["TEST_DATABASE_URL"]
        self.schema = "user_" + str(
            8600
            + unittest.defaultTestLoader.getTestCaseNames(type(self)).index(
                self._testMethodName
            )
        )
        guanshi.initialize(self.dsn)
        with closing(guanshi.connect(self.dsn)) as db:
            db_backend.init_pg_user_schema(db, self.schema)

    connect = fixtures.PgPersonal.connect
