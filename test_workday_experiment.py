"""S4.2 同一组盘后信号的预算与时点，全部使用合成、不可变的本地归档。"""

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_postgres_auth import temporary_workspace
import db_backend
import guanshi
import workbench_v2 as w
from test_workbench_v2 import FakeMarketFeed
import workday_experiment as exp


DAY = "2026-12-02"
END = "2026-12-11"
CODES = ("sh.688001", "sh.688002", "sh.688003")
PRICES = (93.47, 259.20, 1090.00)
OPEN_DAYS = ("2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10")


def seed_signals(db, day, prices, *, provenance="live_frozen", recorded_at=None, status="succeeded"):
    stamp = recorded_at if recorded_at is not None else day + " 15:40:00"
    db.execute(
        """INSERT INTO v2_candidate_runs(snapshot_date,mode,pool,provenance,status,item_count,recorded_at,updated_at)
                  VALUES(?,'swing','hs300',?,?,?,?,?)""",
        (day, provenance, status, len(prices), stamp, stamp),
    )
    for i, (code, px) in enumerate(prices.items(), 1):
        db.execute(
            """INSERT INTO v2_candidate_snapshots(snapshot_date,code,name,industry,mode,rank_num,total_score,
                     rating,rating_label,signal_close,min_lot,min_lot_cost,provenance,created_at,updated_at)
                     VALUES(?,?,?,'不能回填的分类','swing',?,85,'strong_bull','合成',?,200,?,?,?,?)""",
            (day, code, f"样本{i}", i, px, round(px * 200, 2), provenance, stamp, stamp),
        )


def seed_open(db, day, quotes, *, stamp=None, mode="forward"):
    stocks = [
        dict(
            date=day,
            code=c,
            name="合成",
            previous_close=px,
            open=px,
            is_st=False,
            tradable=True,
            high=px * 1.05,
            low=px * 0.95,
            close=px,
            back_adjust_factor=1.0,
        )
        | extras
        for c, (px, extras) in quotes.items()
    ]
    raw = guanshi.encoded(dict(date=day, source="BaoStock", stocks=stocks, tracking_quotes=[]))
    db.execute(
        """INSERT INTO archives(day,mode,strategy,created,fingerprint,verified,origin,snapshot,compact,report)
                  VALUES(?,?,'fixture',?,'sample',1,'provider',?,?,?)""",
        (
            day,
            mode,
            stamp if stamp is not None else day + "T16:10:00+08:00",
            raw,
            guanshi.encoded({}),
            guanshi.encoded({}),
        ),
    )


def seed_sample(db):
    """只在已初始化、空白的测试工作空间内调用，不能影响原有排名、策略或成交。"""
    feed = FakeMarketFeed(datetime.fromisoformat(DAY + "T15:40:00+08:00"), DAY)
    w.ensure_v2_schema(db, feed=feed)
    with db_backend.transaction(db):
        seed_signals(db, DAY, dict(zip(CODES, PRICES)))
        for day, op in zip(OPEN_DAYS, (94, 98, 92, 96, 102, 100), strict=True):
            quotes = {
                CODES[0]: (op, {}),
                CODES[1]: (259.2, {}),
                CODES[2]: (1090, {}),
                "sh.510300": (4.0 if day != OPEN_DAYS[-1] else 4.2, {}),
            }
            seed_open(db, day, quotes)


def run(db, as_of=END, horizon=5):
    with patch("market_feed.default_feed", side_effect=AssertionError("实验不能访问实时行情")):
        return exp.report(db, as_of=as_of, mode="swing", horizon=horizon)


def cell(group, budget=100000, variant="cash", timing="next_open"):
    return next(r for r in group["rows"] if (r["budget"], r["variant"], r["timing"]) == (budget, variant, timing))


class Experiment(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "experiment.db"
        guanshi.initialize(path)
        self.db = self.enterContext(closing(guanshi.connect(path)))

    def test_run_finalized_at_auction_does_not_qualify(self):
        seed_sample(self.db)
        self.db.execute("UPDATE v2_candidate_runs SET updated_at=?", (OPEN_DAYS[0] + " 09:25:00",))
        self.assertEqual(cell(run(self.db)["groups"][0])["periods"][0]["status"], "late_signal")

    def test_cold_start_and_prior_cutoff_cannot_infer_return(self):
        report = run(self.db)
        for group in report["groups"]:
            self.assertEqual(group["sample_count"], 0)
            self.assertTrue(group["issues"])
            self.assertIsNone(cell(group)["net_return_pct"])
        seed_sample(self.db)
        self.assertEqual(run(self.db, DAY + " 15:39:59")["groups"][0]["sample_count"], 0)
        for at in (DAY, OPEN_DAYS[1], OPEN_DAYS[-1] + " 16:09:59"):
            with self.subTest(at=at):
                row = cell(run(self.db, at)["groups"][0])
                self.assertEqual(row["valid_periods"], 0)
                self.assertIsNone(row["net_return_pct"])
                self.assertIsNone(row["filled_pct"])
        self.assertEqual(cell(run(self.db, OPEN_DAYS[-1] + " 16:10:00")["groups"][0])["valid_periods"], 1)
        for horizon in (0, True, 121, 1.5):
            with self.assertRaises(ValueError):
                run(self.db, horizon=horizon)

    def test_change_one_open_never_reselects_after_halt_or_uses_volume(self):
        seed_sample(self.db)
        samples, marks = exp._load(self.db, END + " 23:59:59", "swing", 5)

        def replay(**changes):
            first = (OPEN_DAYS[0], CODES[0])
            inputs = {**marks, first: {**marks[first], **changes}}
            return exp.evaluate(samples, inputs, as_of=END + " 23:59:59", mode="swing", horizon=5)["groups"][0]

        self.assertEqual(replay(), replay(volume=0, high=2500, low=1, close=1800))
        halted = replay(tradable=False)
        self.assertEqual(cell(halted)["executed_count"], 0)
        self.assertEqual(cell(halted, timing="late_open")["executed_count"], 1)
        self.assertIn("停牌", cell(halted)["periods"][0]["excluded"][0]["reason"])
        self.assertIn("涨停", cell(replay(open=112.8))["periods"][0]["excluded"][0]["reason"])
        self.assertEqual(cell(replay(open=95))["periods"][0]["trades"][0]["quantity"], 263)

    def test_missing_second_open_is_not_a_skip_or_zero_return(self):
        seed_sample(self.db)
        samples, marks = exp._load(self.db, END + " 23:59:59", "swing", 5)
        del marks[OPEN_DAYS[1], CODES[0]]
        group = exp.evaluate(samples, marks, as_of=END + " 23:59:59", mode="swing", horizon=5)["groups"][0]
        row = cell(group, timing="late_open")
        self.assertEqual(row["periods"][0]["status"], "insufficient")
        self.assertIsNone(row["periods"][0]["net_pnl_fen"])
        self.assertEqual(row["coverage_pct"], 0)
        self.assertIsNone(row["net_return_pct"])
        # 第二天也是首日已建仓组合的持有日，缺口必须同时阻断两组。
        self.assertEqual(cell(group)["coverage_pct"], 0)
        broken = cell(group)["periods"][0]
        self.assertEqual(broken["status"], "insufficient")
        self.assertTrue(any(OPEN_DAYS[1] in r["reason"] and r["code"] == CODES[0] for r in broken["excluded"]))
        self.assertIsNone(broken["trades"][0]["net_pnl_fen"])
        for field in ("net_pnl_fen", "max_drawdown_pct", "idle_fen", "known_at"):
            self.assertIsNone(broken[field])
        self.assertEqual(cell(group)["valid_periods"], 0)
        skipped = cell(group, timing="skip")
        self.assertEqual(skipped["periods"][0]["status"], "skipped")
        self.assertEqual(skipped["periods"][0]["net_pnl_fen"], 0)
        self.assertEqual(skipped["coverage_pct"], 100)

    def test_first_four_leave_cash_or_substitute_only_from_the_frozen_ranking(self):
        codes = [f"sh.68800{i}" for i in range(1, 7)]
        prices = dict(zip(codes, (130, 90, 110, 240, 95, 85), strict=True))
        w.ensure_v2_schema(self.db, feed=FakeMarketFeed(datetime.fromisoformat(DAY + "T16:00:00+08:00"), DAY))
        with db_backend.transaction(self.db):
            seed_signals(self.db, DAY, prices)
            for d in OPEN_DAYS:
                quotes = {
                    c: (120 if c == codes[0] else px, {"tradable": c != codes[2]}) for c, px in prices.items()
                }
                seed_open(self.db, d, quotes)
            self.db.executemany(
                "INSERT INTO industry_classifications VALUES(?,?,?,?,?,?)",
                [
                    (codes[1], "历史分类", "材料", DAY, DAY + " 13:50:00", "合成披露"),
                    (codes[4], "历史分类", "电子", DAY, DAY + " 15:40:01", "收盘生成后披露"),
                ],
            )
        group = run(self.db)["groups"][0]
        first, retained, substitutes = [cell(group, variant=v) for v in exp.VARIANTS]
        self.assertEqual([t["code"] for t in first["periods"][0]["trades"]], codes[:2])
        self.assertEqual([t["code"] for t in retained["periods"][0]["trades"]], [codes[1]])
        self.assertEqual([t["code"] for t in substitutes["periods"][0]["trades"]], [codes[1], codes[4], codes[5]])
        self.assertIsNone(substitutes["benchmark_pct"])
        self.assertIsNone(substitutes["excess_pct"])
        self.assertIsNotNone(substitutes["net_return_pct"])
        self.assertGreater(retained["industry_max_pct"], 20)
        self.assertEqual(retained["unknown_industry_pct"], 0)
        self.assertGreater(substitutes["unknown_industry_pct"], 50)
        self.assertGreater(substitutes["board_max_pct"], 70)
        self.assertLess(substitutes["idle_pct"], retained["idle_pct"])

    def test_walk_forward_filters_unmatured_labels_and_never_trains_on_backfill(self):
        seed_sample(self.db)
        with db_backend.transaction(self.db):
            prices = dict(zip(CODES, PRICES))
            for day in ("2026-12-03", "2026-12-08", "2026-12-09"):
                seed_signals(self.db, day, prices)
            seed_signals(self.db, "2026-12-04", prices, provenance="backfill", recorded_at="2026-12-10 18:00:00")
            seed_signals(self.db, "2026-12-07", prices, status="failed")
            for day in (END, "2026-12-14"):
                quotes = {code: (price, {}) for code, price in prices.items()}
                quotes["sh.510300"] = (4.3, {})
                seed_open(self.db, day, quotes)
        early = run(self.db, "2026-12-10 17:59:59", 2)
        self.assertFalse(early["groups"][1]["dates"])
        report = run(self.db, "2026-12-14", 2)
        live, backfill = report["groups"]
        self.assertEqual(live["dates"], [DAY, "2026-12-03", "2026-12-08", "2026-12-09"])
        self.assertEqual(backfill["dates"], ["2026-12-04"])
        self.assertEqual(backfill["folds"], [])
        self.assertEqual([f["train_count"] for f in live["folds"]], [0, 0, 1, 2])
        self.assertEqual([f["eligible_train_labels"] for f in live["folds"]][-1], [DAY, "2026-12-03"])
        self.assertEqual([f["train_count"] for f in early["groups"][0]["folds"]], [0, 0, 1, 2])
        early_fold = early["groups"][0]["folds"][-1]
        self.assertFalse(early_fold["test_matured"])
        self.assertTrue(live["folds"][-1]["test_matured"])
        self.assertEqual(early_fold["eligible_train_labels"], live["folds"][-1]["eligible_train_labels"])
        for f in live["folds"]:
            if f["train_count"]:
                self.assertLess(f["last_label_at"], f["signal_date"])
                self.assertLessEqual(f["last_label_at"], f["train_cutoff"])
        print("S4_ROLLING_JSON", json.dumps(live["folds"], ensure_ascii=False, allow_nan=False), flush=True)

    def test_calendar_unknown_and_corporate_action_do_not_fabricate_precision(self):
        seed_sample(self.db)
        with db_backend.transaction(self.db):
            seed_signals(self.db, "2026-12-31", dict(zip(CODES, PRICES)))
        report = run(self.db, "2027-01-12")
        self.assertEqual(cell(report["groups"][0])["periods"][-1]["status"], "calendar_unknown")
        samples, marks = exp._load(self.db, END + " 23:59:59", "swing", 5)
        marks[OPEN_DAYS[-1], CODES[0]]["factor"] = 2
        row = cell(exp.evaluate(samples, marks, as_of=END + " 23:59:59", mode="swing", horizon=5)["groups"][0])
        self.assertIsNone(row["net_return_pct"])
        p = row["periods"][0]
        self.assertIsNone(p["net_pnl_fen"])
        self.assertTrue(any("权益" in r["reason"] for r in p["excluded"]))

    @unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "需要独立测试 PostgreSQL")
    def test_pg_real_schema_and_workspace_isolation(self):
        dsn = os.environ["TEST_DATABASE_URL"]
        guanshi.initialize(dsn)
        spaces = [temporary_workspace(self, dsn) for _ in range(2)]
        with closing(guanshi.connect(dsn)) as admin:
            for schema in spaces:
                with db_backend.transaction(admin):
                    admin.execute(f"CREATE TABLE {schema}.archives (LIKE public.archives INCLUDING ALL)")
        seed_sample(self.db)
        with closing(guanshi.connect(dsn, user_schema=spaces[0])) as first:
            seed_sample(first)
            before = [tuple(r) for r in first.execute("SELECT * FROM v2_candidate_snapshots ORDER BY id")]
            self.assertEqual(run(first), run(self.db))
            self.assertEqual(
                before, [tuple(r) for r in first.execute("SELECT * FROM v2_candidate_snapshots ORDER BY id")]
            )
            for table in ("orders", "quant_orders", "position_events", "equity_curve", "quant_nav"):
                self.assertEqual(first.execute(f"SELECT COUNT(*) FROM v2_{table}").fetchone()[0], 0)
        with closing(guanshi.connect(dsn, user_schema=spaces[1])) as second:
            self.assertFalse(run(second)["groups"][0]["dates"])

    def test_three_budgets_and_distinct_timing_paths_preserve_originals(self):
        seed_sample(self.db)
        before = self.db.total_changes
        report = run(self.db)
        self.assertEqual(report, run(self.db))
        self.assertEqual(self.db.total_changes, before)
        live, backfill = report["groups"]
        self.assertEqual(live["common_dates"], [DAY])
        self.assertFalse(backfill["dates"])
        self.assertEqual(len(live["rows"]), 27)
        self.assertEqual([cell(live, amt)["affordable_count"] for amt in (30000, 50000, 100000)], [0, 0, 1])
        base = cell(live)
        self.assertEqual(
            [s["min_cost_fen"] for s in base["periods"][0]["candidates"]], [1869400, 5184000, 21800000]
        )
        self.assertEqual(base["unknown_industry_pct"], 100)
        self.assertIsNone(base["industry_max_pct"])
        self.assertEqual(base["executed_count"], 1)
        (trade,) = base["periods"][0]["trades"]
        self.assertEqual((trade["entry_price"], trade["exit_price"], trade["quantity"]), (94, 100, 265))
        # 2026-12-10 的旧版冻结信号，模拟费用按当日版本重放。佣金 6.62、过户 0.27、印花 13.25。
        self.assertEqual((trade["entry_fee_version"], trade["exit_fee_version"]), ("legacy-v1", "legacy-v1"))
        self.assertEqual((trade["amount_fen"], trade["buy_fee_fen"], trade["sell_fee_fen"]), (2491000, 648, 2014))
        self.assertEqual(trade["net_pnl_fen"], 156338)
        late = cell(live, timing="late_open")["periods"][0]
        self.assertEqual(late["target_date"], OPEN_DAYS[1])
        self.assertEqual(late["trades"][0]["entry_price"], 98)
        self.assertNotEqual(late["net_pnl_fen"], trade["net_pnl_fen"])
        skip = cell(live, timing="skip")["periods"][0]
        self.assertIsNone(skip["target_date"])
        self.assertEqual(skip["trades"], [])
        self.assertEqual(skip["net_pnl_fen"], 0)
        self.assertEqual(base["benchmark_pct"], 5)
        # 98 → 92 元，265 股跌 1590 元，峰值资产 101053.52 元，含空置现金。
        self.assertEqual(base["max_drawdown_pct"], 1.5734)
        print("S4_EXPERIMENT_JSON", json.dumps(report, ensure_ascii=False, allow_nan=False), flush=True)
