from contextlib import closing, nullcontext
from datetime import date, timedelta
from http.client import IncompleteRead
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import provider_baostock as source
import quant_auto
import research_history as h
from test_provider_baostock import Result


A, B = "sh.600000", "sz.000001"
THU, FRI, MON = "2024-12-12", "2024-12-13", "2024-12-16"


def trading(start, end):
    d = date.fromisoformat(start)
    while d.isoformat() <= end:
        if d.weekday() < 5:
            yield d.isoformat()
        d += timedelta(days=1)


def quote(code, day, *, preclose="10"):
    return dict(code=code, date=day, open="10", high="11", low="9", close="10",
                preclose=preclose, volume="1200", tradestatus="1", isST="0", adjustflag="3",
                amount="12000", turn="0", peTTM="", pbMRQ="1.5")


class Vendor:
    def __init__(self):
        self.calls = []
        self.fail = None
        self.inspect_reader = None

    def query_trade_dates(self, start_date, end_date):
        first, last = map(date.fromisoformat, (start_date, end_date))
        days = (first+timedelta(days=i) for i in range((last-first).days+1))
        return Result([dict(calendar_date=d.isoformat(), is_trading_day=str(int(d.weekday()<5))) for d in days])

    def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
        self.calls.append((code, start_date, end_date))
        if code == self.fail:
            raise source.DataUnavailable("fixture: 行情中断")
        return Result([
            quote(code, day, preclose=str(round(10.0 / 1.2, 6)) if day == FRI else "10")
            for day in trading(start_date, end_date)
            if not (code == B and day == THU)
        ])

    def query_adjust_factor(self, code, start_date, end_date):
        return Result([dict(code=code, dividOperateDate=FRI, backAdjustFactor="1.2")]
                      if start_date <= FRI <= end_date else [])

    def query_daily_adjust_factor(self, date):
        return Result([])

    def query_daily_history_k_AStock(self, date):
        if self.inspect_reader:
            self.inspect_reader()
        return Result([quote(A, date), quote(B, date)])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.tmp)/"research.db"
        self.vendor = Vendor()
        self.session = self.enterContext(patch.object(source, "_session", side_effect=lambda:nullcontext(self.vendor)))
        self.enterContext(patch.object(source, "_members", side_effect=self.members))

    @staticmethod
    def members(api, day, dates):
        if day < MON:
            return ({A:"先前成分"}, "2024-12-09")
        return ({B:"新调入"}, MON)

    def test_pit_rebalance_retains_removed_position_and_distinguishes_missing_fields(self):
        ready = h.build_research(self.path, THU, MON)
        self.assertEqual((ready["weeks_done"], ready["sessions"], ready["missing_member_bars"], ready["missing_benchmark_days"]),
                         (2, 3, 0, 0))
        with closing(h.open_research(self.path)) as db:
            thu, fri, mon = list(h.iter_sessions(db))
            self.assertEqual([s["stocks"][0]["code"] for s in (thu, fri, mon)], [A, A, B])
            self.assertEqual([s["snapshot_date"] for s in (thu, fri, mon)], ["2024-12-09", "2024-12-09", MON])
            self.assertEqual((thu["tracking_quotes"], mon["tracking_quotes"][0]["code"]), ([], A))
            self.assertEqual((thu["benchmark"]["adjusted_close"], fri["benchmark"]["adjusted_close"]), (10, 12))
            self.assertEqual((mon["stocks"][0]["turnover"], mon["stocks"][0]["pe_ttm"]), (0, None))
            self.assertEqual(len({b["date"] for b in h.iter_bars(db)}), 123)
            self.assertEqual(len(list(h.iter_sessions(db, start=MON))[0]["tracking_quotes"]), 1)
        same = h.build_research(self.path, THU, MON)
        self.assertEqual(ready["revision"], same["revision"])
        self.assertEqual(self.session.call_count, 1)
        with self.assertRaisesRegex(ValueError, "区间"):
            h.build_research(self.path, FRI, MON)

    def test_historical_hole_is_explicit(self):
        with patch.object(source, "_members", return_value=({B:"成员"}, "2024-12-09")):
            ready = h.build_research(self.path, THU, FRI)
        self.assertEqual(ready["missing_member_bars"], 1)
        self.assertEqual(ready["delisted_member_bars"], 0)
        self.assertEqual(ready["unexplained_member_bars"], 1)
        with closing(h.open_research(self.path)) as db:
            day = next(h.iter_sessions(db))
            self.assertEqual((day["stocks"], day["missing_members"], day["delisted_members"]), ([], [B], []))

    def test_delisted_member_is_separated_from_unexplained_missing_bars(self):
        def stock_basic(code):
            out = THU if code == B else ""
            return Result([dict(code=code, code_name="证券", ipoDate="2010-01-01",
                                outDate=out, type="1", status="0" if out else "1")])
        self.vendor.query_stock_basic = stock_basic
        with patch.object(source, "_members", return_value=({B:"已退市成员"}, "2024-12-09")):
            ready = h.build_research(self.path, THU, FRI)
        self.assertEqual((ready["missing_member_bars"], ready["delisted_member_bars"], ready["unexplained_member_bars"]),
                         (1, 1, 0))
        self.assertEqual(ready["delisted_members"], [dict(code=B, name="已退市成员", out_date=THU, dates=[THU])])
        with closing(h.open_research(self.path)) as db:
            day = next(h.iter_sessions(db))
            self.assertEqual((day["missing_members"], day["delisted_members"]), ([], [B]))

    def test_resume_keeps_completed_jobs_and_failure_state(self):
        paused = h.build_research(self.path, THU, MON, max_items=3)
        self.assertEqual((paused["status"], paused["weeks_done"], paused["symbols_done"]), ("paused", 2, 1))
        self.vendor.fail = A
        with self.assertRaisesRegex(source.DataUnavailable, "行情中断"):
            h.build_research(self.path, THU, MON)
        with closing(h.open_research(self.path)) as db:
            self.assertEqual(h.coverage(db)["status"], "interrupted")
            with self.assertRaisesRegex(ValueError, "未采集完成"):
                list(h.iter_sessions(db))
        self.vendor.fail = None
        self.assertEqual(h.build_research(self.path, THU, MON)["status"], "ready")
        self.assertEqual(sum(c[0] == h.BENCHMARK for c in self.vendor.calls), 1)

    def test_extension_is_atomic_idempotent_and_warms_only_new_symbol(self):
        base = h.build_research(self.path, THU, FRI)
        self.vendor.calls.clear()
        def check_reader():
            with closing(h.open_research(self.path)) as other:
                current = h.coverage(other)
                self.assertEqual((current["end"], current["revision"], current["status"]), (FRI, base["revision"], "ready"))
        self.vendor.inspect_reader = check_reader
        self.vendor.fail = h.BENCHMARK
        with self.assertRaisesRegex(source.DataUnavailable, "行情中断"):
            h.extend_research(self.path, MON)
        with closing(h.open_research(self.path)) as db:
            current = h.coverage(db)
            self.assertEqual((current["end"], current["revision"], current["extension_status"]), (FRI, base["revision"], "interrupted"))
            self.assertEqual(db.execute("SELECT count(*) FROM symbols WHERE code=?", (B,)).fetchone()[0], 0)
        self.vendor.calls.clear()
        self.vendor.fail = None
        ext = h.extend_research(self.path, MON)
        self.assertEqual((ext["status"], ext["end"], ext["symbols_done"], ext["missing_member_bars"]), ("ready", MON, 3, 0))
        self.assertNotEqual(base["revision"], ext["revision"])
        self.assertEqual([c[0] for c in self.vendor.calls], [B, h.BENCHMARK])
        self.assertEqual(self.vendor.calls[-1], (h.BENCHMARK, MON, MON))
        with closing(h.open_research(self.path)) as db:
            mon = next(h.iter_sessions(db, MON, MON))
            self.assertEqual((mon["stocks"][0]["code"], mon["tracking_quotes"][0]["code"]), (B, A))
            self.assertEqual(mon["tracking_quotes"][0]["back_adjust_factor"], 1.2)
        self.vendor.calls.clear()
        self.assertEqual(h.extend_research(self.path, MON)["revision"], ext["revision"])
        self.assertEqual(self.vendor.calls, [])

    def test_empty_db_and_read_only_consumer(self):
        with sqlite3.connect(self.path):
            pass
        with closing(h.open_research(self.path)) as db:
            self.assertEqual(h.coverage(db)["status"], "empty")
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("CREATE TABLE stray(id)")

    def test_research_writer_rejects_an_unrelated_account_before_writing(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE account_events(id)")
        with self.assertRaisesRegex(ValueError, "独立的研究库"):
            h.build_research(self.path, THU, MON)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [("account_events",)])

    def test_extend_research_tolerates_confirmed_delisting_matches_full_build_and_blocks_unexplained(self):
        # 复现海通证券（2025-03-04 退市，03-05..07 周名单滞后）与中国重工（2025-09-05 退市）的逐日增量场景。
        haitong, csic, normal = "sh.600837", "sh.601989", "sh.600000"
        delisted_meta = {
            haitong: ("海通证券", "2025-03-04"),
            csic: ("中国重工", "2025-09-05"),
        }
        base_end = "2025-03-04"
        ext_end = "2025-03-07"
        unexplained_day = "2025-03-10"

        class DelistingVendor(Vendor):
            def __init__(self):
                super().__init__()
                self.delisted_active = False
                self.drop_normal_on = None

            def query_stock_basic(self, code):
                if code in delisted_meta and self.delisted_active:
                    name, out_d = delisted_meta[code]
                    return Result([dict(code=code, code_name=name, ipoDate="2010-01-01",
                                        outDate=out_d, type="1", status="0")])
                return Result([dict(code=code, code_name="正常股", ipoDate="2010-01-01",
                                    outDate="", type="1", status="1")])

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                rows = []
                for day in trading(start_date, end_date):
                    if code == haitong and day >= "2025-03-05":
                        continue
                    rows.append(quote(code, day))
                return Result(rows)

            def query_daily_history_k_AStock(self, date):
                rows = []
                if date != self.drop_normal_on:
                    rows.append(quote(normal, date))
                if date < "2025-03-05":
                    rows.append(quote(haitong, date))
                if date < "2025-09-05":
                    rows.append(quote(csic, date))
                return Result(rows)

            def query_adjust_factor(self, code, start_date, end_date):
                return Result([])

        def week_members(api, day, dates):
            if day <= ext_end:
                return ({normal: "浦发银行", haitong: "海通证券"}, "2025-03-03")
            return ({normal: "浦发银行", csic: "中国重工"}, "2025-03-10")

        vendor = DelistingVendor()
        inc_path = Path(self.tmp) / "inc.db"
        full_path = Path(self.tmp) / "full.db"
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(vendor)),
            patch.object(source, "_members", side_effect=week_members),
        ):
            # 1) 先建库至 2025-03-04（此时 securities 缓存的海通证券 out_date 为空），再开启退市元数据并逐日追加至 2025-03-07。
            base_cov = h.build_research(inc_path, "2025-03-03", base_end)
            self.assertEqual(base_cov["status"], "ready")
            vendor.delisted_active = True
            inc_cov = h.extend_research(inc_path, ext_end)
            self.assertEqual((inc_cov["status"], inc_cov["end"]), ("ready", ext_end))
            self.assertEqual((inc_cov["missing_member_bars"], inc_cov["delisted_member_bars"], inc_cov["unexplained_member_bars"]),
                             (3, 3, 0))
            self.assertEqual(len(inc_cov["gap_notes"]), 3)
            self.assertTrue(all(n["code"] == haitong and n["reason"] == "delisted_weekly_lag" for n in inc_cov["gap_notes"]))

            # 2) 与直接全量建库至 2025-03-07 核对：revision、缺口分类、gap_notes 及逐日会话完全一致。
            full_cov = h.build_research(full_path, "2025-03-03", ext_end)
            self.assertEqual(inc_cov["revision"], full_cov["revision"])
            self.assertEqual(inc_cov["delisted_members"], full_cov["delisted_members"])
            self.assertEqual(inc_cov["gap_notes"], full_cov["gap_notes"])
            with closing(h.open_research(inc_path)) as db1, closing(h.open_research(full_path)) as db2:
                self.assertEqual(list(h.iter_sessions(db1)), list(h.iter_sessions(db2)))

            # 3) 未解释缺报（normal 仍在上市但 2025-03-10 缺报）必须继续拦截并回滚，绝不放行发布。
            vendor.drop_normal_on = unexplained_day
            with self.assertRaisesRegex(source.DataUnavailable, "沪深300行情不齐"):
                h.extend_research(inc_path, unexplained_day)
            with closing(h.open_research(inc_path)) as db1:
                after = h.coverage(db1)
                self.assertEqual((after["end"], after["revision"], after["extension_status"]),
                                 (ext_end, inc_cov["revision"], "interrupted"))

            # 4) 修订 securities 元数据后重新发布必须改变 revision，防止缓存复用旧判定（P1-6）。
            with closing(sqlite3.connect(inc_path)) as dbw:
                old_rev = dbw.execute("SELECT revision FROM build_state WHERE id=1").fetchone()[0]
                with dbw:
                    dbw.execute("UPDATE securities SET out_date='' WHERE code=?", (haitong,))
                    h._publish(dbw)
                new_rev = dbw.execute("SELECT revision FROM build_state WHERE id=1").fetchone()[0]
                self.assertNotEqual(old_rev, new_rev)

    def test_preclose_discontinuity_and_reconcile_recent_factors_record_revision_notes(self):
        # 复现 P1-6：增量遇到前收断层时实时复核后复权因子并留痕；供应商补发/修订历史因子后回查更新并刷新 revision。
        # FRI 原始除权参考价为 10/1.35，初建时供应商漏发 FRI 复权因子，增量 MON 模拟前收断层 9.90 触发实时复核。
        fri_pre = str(round(10.0 / 1.35, 6))
        with (
            patch.object(
                self.vendor, "query_history_k_data_plus",
                side_effect=lambda code, fields, start_date, end_date, frequency, adjustflag: Result([
                    quote(code, day, preclose=fri_pre if day == FRI else "10")
                    for day in trading(start_date, end_date)
                    if not (code == B and day == THU)
                ]),
            ),
            patch.object(self.vendor, "query_adjust_factor", return_value=Result([])),
            patch.object(
                self.vendor, "query_daily_history_k_AStock",
                side_effect=lambda date: Result([
                    quote(A, date, preclose="9.90"),
                    quote(B, date, preclose="9.90"),
                ]),
            ),
        ):
            base = h.build_research(self.path, THU, FRI)
            self.assertEqual(base["status"], "ready")
            ext = h.extend_research(self.path, MON)
        with closing(h.open_research(self.path)) as db:
            cov = h.coverage(db)
            self.assertTrue(any(n["kind"] == "preclose_discontinuity_recheck" for n in cov["revision_notes"]))
        # 模拟供应商事后补发 FRI 的后复权因子 1.35（与原始除权参考价 10/1.35 一致），reconcile_recent_factors 须留痕并刷新版本。
        with patch.object(
            self.vendor, "query_adjust_factor",
            side_effect=lambda code, start_date, end_date: Result(
                [dict(code=code, dividOperateDate=FRI, backAdjustFactor="1.35")]
                if start_date <= FRI <= end_date else []
            ),
        ):
            rec = h.reconcile_recent_factors(self.path, lookback_days=3)
        self.assertGreater(rec["updated"], 0)
        self.assertNotEqual(rec["revision"], ext["revision"])
        self.assertTrue(any(n["kind"] == "factor_reconcile" and n["new_value"] == "1.35" for n in rec["revision_notes"]))

    def test_reconcile_recent_factors_updates_full_history_without_left_boundary_jump(self):
        # 复现 P1-6：旧除权日（早于 lookback_days 窗口左边界）的因子被供应商事后补发 1.32 时，须对该股全史重算，左边界绝不产生伪跳空。
        p = Path(self.tmp) / "reconcile_full.db"
        start_d, end_d = "2024-12-09", "2024-12-20"
        old_div_day = "2024-12-10"
        factor_val = {"v": None}

        class FullHistVendor(Vendor):
            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                rows = []
                px = 10.0
                prev_px = 10.0
                for day in trading(start_date, end_date):
                    px = round(px * 1.00287, 4)
                    pre = round(prev_px / 1.32, 6) if (code == A and day == old_div_day) else prev_px
                    q = quote(code, day)
                    q.update(open=str(px), high=str(px), low=str(px), close=str(px), preclose=str(pre))
                    rows.append(q)
                    prev_px = px
                return Result(rows)

            def query_adjust_factor(self, code, start_date, end_date):
                if code == A and factor_val["v"] is not None and start_date <= old_div_day <= end_date:
                    return Result([dict(code=code, dividOperateDate=old_div_day, backAdjustFactor=factor_val["v"])])
                return Result([])

        v = FullHistVendor()
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v)),
            patch.object(source, "_members", return_value=({A: "浦发银行"}, "2024-12-09")),
        ):
            h.build_research(p, start_d, end_d)
            with closing(h.open_research(p)) as db:
                before_b = db.execute(
                    "SELECT date, adjusted_close, back_adjust_factor FROM bars WHERE code=? AND date IN ('2024-12-18','2024-12-19') ORDER BY date",
                    (A,),
                ).fetchall()
            ret_before = before_b[1][1] / before_b[0][1] - 1.0

            # 供应商补发远早于 lookback_days=2（窗口 12-19..12-20）的 12-10 复权因子 1.32（与当日除权参考价一致）。
            factor_val["v"] = "1.32"
            rec = h.reconcile_recent_factors(p, lookback_days=2)
            self.assertGreaterEqual(rec["updated"], 9)
            with closing(h.open_research(p)) as db:
                after_b = db.execute(
                    "SELECT date, adjusted_close, back_adjust_factor FROM bars WHERE code=? AND date IN ('2024-12-10','2024-12-18','2024-12-19','2024-12-20') ORDER BY date",
                    (A,),
                ).fetchall()
            # 全史从 12-10 到 12-20 全部同步更新至 1.32，窗口左边界 12-18 -> 12-19 单日涨幅完全不变。
            for row in after_b:
                self.assertAlmostEqual(row[2], 1.32, places=6)
            ret_after = after_b[2][1] / after_b[1][1] - 1.0
            self.assertAlmostEqual(ret_after, ret_before, places=6)

    def test_price_tuple_casts_flags_to_int_for_postgres(self):
        raw = {
            "date": "2026-12-09",
            "code": A,
            "open": "10.0",
            "high": "10.5",
            "low": "9.8",
            "close": "10.2",
            "preclose": "10.0",
            "volume": "100000",
            "adjustflag": "3",
            "tradestatus": "1",
            "isST": "0",
            "amount": "1020000",
            "turn": "1.2",
            "peTTM": "12.0",
            "pbMRQ": "1.1",
        }
        row = h._price_tuple(raw, 1.0)
        tr_idx = h.COLUMNS.index("tradable")
        st_idx = h.COLUMNS.index("is_st")
        self.assertIs(type(row[tr_idx]), int)
        self.assertIs(type(row[st_idx]), int)
        self.assertEqual((row[tr_idx], row[st_idx]), (1, 0))

        halted_st = dict(raw, tradestatus="0", isST="1", volume="0", amount="0", turn="0")
        row2 = h._price_tuple(halted_st, 1.0)
        self.assertIs(type(row2[tr_idx]), int)
        self.assertIs(type(row2[st_idx]), int)
        self.assertEqual((row2[tr_idx], row2[st_idx]), (0, 1))

    def test_enrich_research_etfs_pit_industry_bisect_and_pit_financials(self):
        """断点续跑补齐 6 只核心 ETF、二分定位行业切换生效日与严格按 pubDate 对齐的季报指标。"""
        start_d, end_d, next_d = "2024-12-12", "2024-12-16", "2024-12-17"
        switch_day = "2024-12-13"

        class EnrichVendor(Vendor):
            def query_stock_industry(self, code, date):
                if code == A:
                    if date < switch_day:
                        eff = date if date < "2024-12-09" else "2024-12-09"
                        return Result([dict(updateDate=eff, code=code, code_name="浦发", industry="J66货币金融服务", industryClassification="证监会行业分类")])
                    return Result([dict(updateDate=switch_day, code=code, code_name="浦发", industry="J67资本市场服务", industryClassification="证监会行业分类")])
                eff = date if date < "2024-12-09" else "2024-12-09"
                return Result([dict(updateDate=eff, code=code, code_name="平安", industry="J66货币金融服务", industryClassification="证监会行业分类")])

            def query_profit_data(self, code, year, quarter):
                q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
                stat = f"{year}-{q_end}"
                # 构造 A 在 2024Q3 披露日 2024-12-13；2024Q4 披露晚于研究期；2023Q3 提供营收同比基准
                if code == A and (year, quarter) == (2023, 3):
                    return Result([dict(code=code, pubDate="2023-10-28", statDate=stat, roeAvg="0.10", gpMargin="0.50", npMargin="0.30", netProfit="1000", MBRevenue="2000")])
                if code == A and (year, quarter) == (2024, 3):
                    return Result([dict(code=code, pubDate="2024-12-13", statDate=stat, roeAvg="0.125", gpMargin="0.55", npMargin="0.32", netProfit="1200", MBRevenue="2500")])
                if code == A and (year, quarter) == (2023, 4):
                    return Result([dict(code=code, pubDate="2024-03-30", statDate=stat, roeAvg="0.14", gpMargin="0.52", npMargin="0.31", netProfit="1500", MBRevenue="")])
                return Result([])

            def query_growth_data(self, code, year, quarter):
                q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
                stat = f"{year}-{q_end}"
                if code == A and (year, quarter) == (2024, 3):
                    return Result([dict(code=code, pubDate="2024-12-13", statDate=stat, YOYEquity="0.08", YOYAsset="0.07", YOYNI="0.15", YOYEPSBasic="0.14", YOYPNI="0.16")])
                if code == A and (year, quarter) == (2023, 4):
                    return Result([dict(code=code, pubDate="2024-03-30", statDate=stat, YOYEquity="0.05", YOYAsset="0.05", YOYNI="0.09", YOYEPSBasic="0.09", YOYPNI="0.10")])
                return Result([])

        v = EnrichVendor()
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v)),
            patch.object(source, "_members", side_effect=self.members),
        ):
            base = h.build_research(self.path, start_d, end_d)
            self.assertEqual((base["core_etfs_ready"], base["core_etfs_total"], base["industry_symbols"], base["financial_symbols"]), (1, 6, 0, 0))

            # 分批续跑：先补 2 只 ETF（max_items=2）
            p1 = h.enrich_research(self.path, etfs=True, industries=False, financials=False, max_items=2)
            self.assertEqual(p1["core_etfs_ready"], 3)
            self.assertNotEqual(p1["revision"], base["revision"])

            # 再补齐全部 ETF、行业与季报
            full = h.enrich_research(self.path, etfs=True, industries=True, financials=True)
            self.assertEqual((full["core_etfs_ready"], full["industry_symbols"], full["financial_symbols"]), (6, 2, 1))
            self.assertGreater(full["financial_rows"], 0)

            with closing(h.open_research(self.path)) as db:
                # 验证 2024-12-12 行业仍为 J66、季报仍为 2023Q4（不提前泄漏 12-13 的 J67 与 2024Q3）
                # 2024-12-13 起行业切为 J67、季报切为 2024Q3（且归母净利同比 0.16->16.0%，营收同比 (2500/2000-1)*100=25.0%）
                s_thu, s_fri, s_mon = list(h.iter_sessions(db))
                a_thu = s_thu["stocks"][0]
                a_fri = s_fri["stocks"][0]
                self.assertEqual(a_thu["industry"], "J66货币金融服务")
                self.assertEqual(a_thu["financial_stat_date"], "2023-12-31")
                self.assertIsNone(a_thu["revenue_yoy"])  # 空 MBRevenue 绝不伪造 0
                self.assertAlmostEqual(a_thu["net_profit_yoy"], 10.0, places=4)

                self.assertEqual(a_fri["industry"], "J67资本市场服务")
                self.assertEqual(a_fri["financial_stat_date"], "2024-09-30")
                self.assertAlmostEqual(a_fri["net_profit_yoy"], 16.0, places=4)
                self.assertAlmostEqual(a_fri["revenue_yoy"], 25.0, places=4)
                self.assertEqual(s_mon["stocks"][0]["code"], B)
                self.assertEqual(s_mon["stocks"][0]["industry"], "J66货币金融服务")

                # 回归：未变更时再次 enrich 幂等不增发新请求
                v.calls.clear()
                idem = h.enrich_research(self.path)
                self.assertEqual(idem["revision"], full["revision"])
                self.assertEqual(v.calls, [])

                # 扩展 1 个交易日时，全部 6 只已跟踪核心 ETF 同步更新
                ext = h.extend_research(self.path, next_d)
                self.assertEqual(ext["end"], next_d)
                self.assertEqual(ext["core_etfs_ready"], 6)
                with closing(h.open_research(self.path)) as db2:
                    cnt = db2.execute(
                        f"SELECT COUNT(*) FROM bars WHERE date=? AND code IN ({','.join('?' for _ in h.CORE_ETF_CODES)})",
                        (next_d, *h.CORE_ETF_CODES),
                    ).fetchone()[0]
                    self.assertEqual(int(cnt), 6)

    def test_missing_prehistory_vendor_factor_jump_is_causally_chained_and_reconcile_safe(self):
        """复现 sh.510500 缺失早期历史折算基准的 BaoStock 缺陷：因果链式修复并保证 extend 与 reconcile 不回退。"""
        d1, d2, d3, d4 = "2024-05-16", "2024-05-17", "2024-05-20", "2024-05-21"
        etf = "sh.510500"
        raw_bars = {
            d1: ("5.555", "5.560", "5.500", "5.513", "5.539"),
            d2: ("5.439", "5.510", "5.420", "5.504", "5.426"),
            d3: ("5.500", "5.550", "5.490", "5.520", str(round(5.504 / (0.331600 / 0.326220), 6))),
            d4: ("5.520", "5.560", "5.500", "5.530", str(round(5.520 / (0.334090 / 0.331600), 6))),
        }
        all_events = [
            dict(code=etf, dividOperateDate=d2, backAdjustFactor="0.326220"),
            dict(code=etf, dividOperateDate=d3, backAdjustFactor="0.331600"),
            dict(code=etf, dividOperateDate=d4, backAdjustFactor="0.334090"),
        ]

        class BrokenBaselineVendor(Vendor):
            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                if code == etf:
                    rows = []
                    for day in trading(start_date, end_date):
                        op, hi, lo, cl, pc = raw_bars.get(day, ("5.513", "5.550", "5.500", "5.513", "5.513"))
                        rows.append(dict(
                            code=code, date=day, open=op, high=hi, low=lo, close=cl, preclose=pc,
                            volume="10000", tradestatus="1", isST="0", adjustflag="3",
                            amount="55000", turn="1.0", peTTM="", pbMRQ="",
                        ))
                    return Result(rows)
                return super().query_history_k_data_plus(code, fields, start_date, end_date, frequency, adjustflag)

            def query_adjust_factor(self, code, start_date, end_date):
                if code == etf:
                    return Result([e for e in all_events if start_date <= e["dividOperateDate"] <= end_date])
                return Result([])

            def query_daily_history_k_AStock(self, date):
                return Result([quote(A, date), quote(B, date)])

        v = BrokenBaselineVendor()
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v)),
            patch.object(source, "_members", return_value=({A: "浦发银行"}, "2024-05-13")),
        ):
            h.build_research(self.path, d1, d3)
            h.enrich_research(self.path, etfs=True, industries=False, financials=False)
            with closing(h.open_research(self.path)) as db:
                got = {
                    r[0]: r[1]
                    for r in db.execute(
                        "SELECT date, back_adjust_factor FROM bars WHERE code=? AND date IN (?,?,?) ORDER BY date",
                        (etf, d1, d2, d3),
                    ).fetchall()
                }
            self.assertAlmostEqual(got[d1], 1.0, places=6)
            self.assertAlmostEqual(got[d2], round(5.513 / 5.426, 6), places=6)
            # 后续事件沿用修复比例 scale 连续推进，不发生任何回退或暴跌跳空
            self.assertAlmostEqual(got[d3], round(got[d2] * (0.331600 / 0.326220), 6), places=5)

            # reconcile_recent_factors 与因果规则一致，不得把已修复序列改回脏值 0.32622
            rec = h.reconcile_recent_factors(self.path, lookback_days=3)
            self.assertEqual(rec["updated"], 0)

            # extend_research 到 d4（再次除息），检查因子延续修复后比例而非跳回 0.33409
            h.extend_research(self.path, d4)
            with closing(h.open_research(self.path)) as db:
                f_d4 = db.execute("SELECT back_adjust_factor FROM bars WHERE code=? AND date=?", (etf, d4)).fetchone()[0]
            self.assertAlmostEqual(f_d4, round(got[d3] * (0.334090 / 0.331600), 6), places=5)

    def test_repair_research_hygiene_fixes_etf_st_securities_and_causal_factors_idempotently(self):
        """校验 repair_research_hygiene 原子修复 ETF 脏 ST、缺失 ETF 证券主表与因果复权跳变，并保证二次运行幂等。"""
        d1, d2, d3 = THU, FRI, MON
        with patch.object(source, "_members", return_value=({A: "浦发银行", B: "白云机场"}, "2024-12-09")):
            base = h.build_research(self.path, d1, d3)
            h.enrich_research(self.path, etfs=True, industries=False, financials=False)

        with sqlite3.connect(self.path) as db:
            # 1) 注入 ETF 脏 is_st=1（以及保留普通股票 B 的真实 is_st=1 不应被误清）
            db.execute("UPDATE bars SET is_st=1 WHERE code=? AND date IN (?,?)", (h.BENCHMARK, d1, d2))
            db.execute("UPDATE bars SET is_st=1 WHERE code=? AND date=?", (B, d2))
            # 2) 删除 2 只核心 ETF 的 securities 主表记录
            db.execute("DELETE FROM securities WHERE code IN ('sh.510500', 'sh.511010')")
            # 3) 对 sh.510500 在 d2/d3 注入异常负向复权跳变（原始昨收==今日前收，但因子骤降至 0.32622）
            row_d1 = db.execute(
                "SELECT close, back_adjust_factor FROM bars WHERE code=? AND date=?", ("sh.510500", d1)
            ).fetchone()
            base_f = float(row_d1[1])
            bad_f = round(base_f * 0.32622, 6)
            db.execute(
                "UPDATE bars SET previous_close=?, back_adjust_factor=?, adjusted_close=round(close*?,6) "
                "WHERE code='sh.510500' AND date=?",
                (row_d1[0], bad_f, bad_f, d2),
            )
            row_d2 = db.execute("SELECT close FROM bars WHERE code='sh.510500' AND date=?", (d2,)).fetchone()
            db.execute(
                "UPDATE bars SET previous_close=?, back_adjust_factor=?, adjusted_close=round(close*?,6) "
                "WHERE code='sh.510500' AND date=?",
                (row_d2[0], bad_f, bad_f, d3),
            )
            db.commit()

        rep1 = h.repair_research_hygiene(self.path)
        self.assertEqual(rep1["etf_st_fixed"], 2)
        self.assertEqual(rep1["securities_added"], 2)
        self.assertEqual(rep1["factor_symbols_repaired"], 1)
        self.assertEqual(rep1["factor_rows_repaired"], 2)
        self.assertTrue(rep1["revision"])
        self.assertNotEqual(rep1["revision"], base["revision"])

        with closing(h.open_research(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM bars WHERE code=? AND is_st!=0", (h.BENCHMARK,)).fetchone()[0],
                0,
            )
            # 非 ETF 股票的真实 ST 标志必须完整保留
            self.assertEqual(
                db.execute("SELECT is_st FROM bars WHERE code=? AND date=?", (B, d2)).fetchone()[0],
                1,
            )
            sec_etfs = {
                r[0]: (r[1], r[2])
                for r in db.execute(
                    "SELECT code, security_type, status FROM securities WHERE code IN ({})".format(
                        ",".join("?" for _ in h.CORE_ETF_CODES)
                    ),
                    h.CORE_ETF_CODES,
                ).fetchall()
            }
            self.assertEqual(len(sec_etfs), len(h.CORE_ETF_CODES))
            self.assertTrue(all(v == ("5", "1") for v in sec_etfs.values()))
            repaired_rows = db.execute(
                "SELECT date, close, back_adjust_factor, adjusted_close FROM bars "
                "WHERE code='sh.510500' AND date IN (?,?) ORDER BY date",
                (d2, d3),
            ).fetchall()
            for _, cl, f_val, adj_val in repaired_rows:
                self.assertAlmostEqual(f_val, base_f, places=6)
                self.assertAlmostEqual(adj_val, round(cl * base_f, 6), places=6)
            notes = db.execute(
                "SELECT kind, code FROM revision_notes WHERE kind='hygiene_causal_factor_repair'"
            ).fetchall()
            self.assertEqual(len(notes), 2)
            self.assertEqual(h.coverage(db)["revision"], rep1["revision"])

        # 二次执行严格幂等：0 变更、版本不变
        rep2 = h.repair_research_hygiene(self.path)
        self.assertEqual(rep2["etf_st_fixed"], 0)
        self.assertEqual(rep2["securities_added"], 0)
        self.assertEqual(rep2["factor_symbols_repaired"], 0)
        self.assertEqual(rep2["factor_rows_repaired"], 0)
        self.assertEqual(rep2["revision"], rep1["revision"])

    def test_zz500_members_validation_boundaries(self):
        """校验 _zz500_members 允许 495–505 成员并拦截越界、重复代码和未来快照日期。"""
        class ZZMock:
            def __init__(self, rows):
                self._rows = rows

            def query_zz500_stocks(self, date):
                return Result(self._rows)

        pool_495 = [dict(code=f"sh.{n:06d}", code_name="股票", updateDate=MON) for n in range(495)]
        pool_505 = [dict(code=f"sh.{n:06d}", code_name="股票", updateDate=MON) for n in range(505)]
        m495, s495 = source._zz500_members(ZZMock(pool_495), MON, [THU, FRI, MON])
        m505, s505 = source._zz500_members(ZZMock(pool_505), MON, [THU, FRI, MON])
        self.assertEqual((len(m495), s495, len(m505), s505), (495, MON, 505, MON))

        for bad_pool, day in [
            (pool_495[:494], MON),
            (pool_505 + [dict(code="sh.999999", code_name="超限", updateDate=MON)], MON),
            (pool_495[:-1] + [pool_495[0]], MON),
            (pool_495, FRI),
        ]:
            with self.assertRaises(source.DataUnavailable):
                source._zz500_members(ZZMock(bad_pool), day, [THU, FRI, MON])

    def test_ready_hs300_expands_to_csi800_in_place(self):
        """X-01：在同一份已发布的 SQLite 库上补种中证 500 周表。"""
        base = h.build_research(self.path, THU, MON, universe="hs300")
        self.assertEqual((base["status"], base["has_zz500"]), ("ready", False))
        self.assertTrue(base["revision"])
        zz = "sz.002001"

        def zz_members(api, day, dates):
            return {zz: "中证500成分"}, "2024-12-09" if day < MON else MON

        with patch.object(source, "_zz500_members", side_effect=zz_members):
            expanded = h.build_research(self.path, THU, MON, universe="csi800")
        self.assertNotEqual(expanded["revision"], base["revision"])
        with closing(h.open_research(self.path)) as db:
            current = h.coverage(db)
            self.assertEqual((current["status"], current["revision"]), ("ready", expanded["revision"]))
            self.assertEqual((current["zz500_weeks_done"], current["zz500_weeks_total"]), (2, 2))
            self.assertEqual((current["core_etfs_ready"], current["zz500_unexplained_member_bars"]), (6, 0))
            self.assertEqual([tuple(r) for r in db.execute("SELECT stamp,code FROM members ORDER BY stamp")],
                             [("2024-12-09", A), (MON, B)])
            self.assertEqual([tuple(r) for r in db.execute("SELECT stamp,code FROM zz500_members ORDER BY stamp")],
                             [("2024-12-09", zz), (MON, zz)])
            self.assertEqual([r[0] for r in db.execute(
                "SELECT date FROM bars WHERE code=? AND date>=? ORDER BY date", (zz, THU)
            )], [THU, FRI, MON])

    def _published_rows(self, revision):
        # 从独立连接逐表核对已发布数据，extension 允许单独记录失败。
        with closing(h.open_research(self.path)) as db:
            current = h.coverage(db)
            self.assertTrue(revision)
            self.assertEqual((current["status"], current["revision"], current["end"]), ("ready", revision, FRI))
            return {
                table: [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
                for table in ("span", "calendar", "weeks", "members", "zz500_weeks", "zz500_members",
                              "symbols", "bars", "securities", "quality", "gap_notes", "revision_notes",
                              "industries", "financials", "enrichment_state")
            }

    def test_failed_csi800_expansion_preserves_ready_hs300(self):
        base = h.build_research(self.path, THU, FRI, universe="hs300")
        before = self._published_rows(base["revision"])
        zz = "sz.002001"
        self.vendor.fail = zz
        with patch.object(source, "_zz500_members", return_value=({zz: "中证500成分"}, "2024-12-09")):
            with self.assertRaisesRegex(source.DataUnavailable, "行情中断"):
                h.build_research(self.path, THU, FRI, universe="csi800")
        self.assertEqual(self._published_rows(base["revision"]), before)

    def test_failed_multiday_extension_preserves_ready_hs300(self):
        base = h.build_research(self.path, THU, FRI, universe="hs300")
        before = self._published_rows(base["revision"])
        # 第一天已写入调仓和行情，第二天中断时整批都要回滚。
        with patch.object(self.vendor, "query_daily_history_k_AStock", side_effect=[
            Result([quote(A, MON), quote(B, MON)]), source.DataUnavailable("次日行情中断"),
        ]):
            with self.assertRaisesRegex(source.DataUnavailable, "次日行情中断"):
                h.extend_research(self.path, "2024-12-17")
        self.assertEqual(self._published_rows(base["revision"]), before)

    def test_csi800_build_coverage_delisting_lag_and_extend_research(self):
        """验证 universe='csi800' 分批断点构建、退市 0 行兜底、覆盖率统计、续更中证 500 与 300-only 指纹兼容。"""
        zz_keep = "sz.002001"
        zz_delisted_zero = "sz.002002"
        zz_new = "sz.002003"
        zz_unexplained = "sz.002004"

        class CSI800Vendor(Vendor):
            def __init__(self):
                super().__init__()
                self.drop_active_zero = False

            def query_stock_basic(self, code):
                if code == zz_delisted_zero:
                    return Result([dict(code=code, code_name="退市中证500", ipoDate="2010-01-01",
                                        outDate="2024-12-01", type="1", status="0")])
                return Result([dict(code=code, code_name="正常股", ipoDate="2010-01-01",
                                    outDate="", type="1", status="1")])

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                self.calls.append((code, start_date, end_date))
                if code == zz_delisted_zero:
                    return Result([])
                if code == zz_unexplained and self.drop_active_zero:
                    return Result([])
                rows = [
                    quote(code, day) for day in trading(start_date, end_date)
                    if not (code == zz_unexplained and day == FRI)
                ]
                return Result(rows)

            def query_daily_history_k_AStock(self, date):
                return Result([
                    quote(A, date), quote(B, date), quote(zz_keep, date),
                    quote(zz_new, date), quote(zz_unexplained, date),
                ])

            def query_adjust_factor(self, code, start_date, end_date):
                return Result([])

        def zz_members(api, day, dates):
            if day < MON:
                return ({zz_keep: "中证保留", zz_delisted_zero: "退市中证500", zz_unexplained: "缺口样本"}, "2024-12-09")
            return ({zz_keep: "中证保留", zz_new: "新调入500"}, MON)

        v = CSI800Vendor()
        p300 = Path(self.tmp) / "hs300.db"
        p800 = Path(self.tmp) / "csi800.db"
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v)),
            patch.object(source, "_members", side_effect=self.members),
            patch.object(source, "_zz500_members", side_effect=zz_members),
        ):
            # 1) 300-only 库向后兼容：has_zz500=False，zz500 字段为 0
            cov300 = h.build_research(p300, THU, FRI, universe="hs300")
            self.assertFalse(cov300["has_zz500"])
            self.assertEqual((cov300["zz500_weeks_done"], cov300["zz500_weeks_total"], cov300["zz500_unexplained_member_bars"]), (0, 0, 0))

            # 2) 未退市股 0 行行情仍严格抛 DataUnavailable
            p_fail = Path(self.tmp) / "fail_zero.db"
            v.drop_active_zero = True
            with self.assertRaisesRegex(source.DataUnavailable, zz_unexplained):
                h.build_research(p_fail, THU, FRI, universe="csi800")
            v.drop_active_zero = False

            # 3) 分批构建 csi800（先跑 max_items=2 暂停，再不显式传 universe 也能自动续建完成）
            paused = h.build_research(p800, THU, FRI, max_items=2, universe="csi800")
            self.assertEqual(paused["status"], "paused")
            self.assertTrue(paused["has_zz500"])
            self.assertEqual((paused["weeks_done"], paused["zz500_weeks_done"]), (1, 1))

            ready = h.build_research(p800, THU, FRI)
            self.assertEqual(ready["status"], "ready")
            self.assertTrue(ready["has_zz500"])
            self.assertEqual((ready["zz500_weeks_done"], ready["zz500_weeks_total"]), (1, 1))
            self.assertEqual(ready["core_etfs_ready"], 6)
            # zz_delisted_zero 2 日缺口已由 out_date 核实归入 delisted_weekly_lag，仅 zz_unexplained 的 FRI 计入未查明缺口
            self.assertEqual(ready["zz500_unexplained_member_bars"], 1)
            self.assertEqual(ready["unexplained_member_bars"], 0)
            self.assertTrue(any(n["code"] == zz_delisted_zero and n["reason"] == "delisted_weekly_lag" for n in ready["gap_notes"]))

            # 确认 weeks/members 保持纯 HS300 不受中证 500 污染
            with closing(h.open_research(p800)) as db:
                hs_codes = {r[0] for r in db.execute("SELECT DISTINCT code FROM members")}
                zz_codes = {r[0] for r in db.execute("SELECT DISTINCT code FROM zz500_members")}
                self.assertEqual(hs_codes, {A})
                self.assertEqual(zz_codes, {zz_keep, zz_delisted_zero, zz_unexplained})

            # 4) extend_research 续更至 MON：同步维护 zz500_weeks/zz500_members 并为新调入 zz_new 补史
            ext = h.extend_research(p800, MON)
            self.assertEqual((ext["status"], ext["end"], ext["zz500_weeks_done"], ext["zz500_weeks_total"]), ("ready", MON, 2, 2))
            with closing(h.open_research(p800)) as db:
                new_bars = db.execute("SELECT COUNT(*) FROM bars WHERE code=? AND date=?", (zz_new, MON)).fetchone()[0]
                self.assertEqual(int(new_bars), 1)
                mon_zz = {r[0] for r in db.execute("SELECT code FROM zz500_members WHERE stamp=?", (MON,))}
                self.assertEqual(mon_zz, {zz_keep, zz_new})

    def test_fast_bulk_pit_industry_snapshot_and_bisect_fallback(self):
        """验证 >=25 只标的时启用全市场年度锚点批量行业快照，行业切换或尾部缺失自动回退精确二分。"""
        codes = [f"sh.60{n:04d}" for n in range(1, 27)]  # 26 只股票
        switch_code = codes[0]
        tail_missing_code = codes[1]
        switch_day = FRI

        class BulkIndVendor(Vendor):
            def __init__(self):
                super().__init__()
                self.bulk_calls = []
                self.single_calls = []

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                return Result([quote(code, day) for day in trading(start_date, end_date)])

            def query_stock_industry(self, code=None, date=""):
                if code is None:
                    self.bulk_calls.append(date)
                    rows = []
                    for c in codes:
                        if c == tail_missing_code and date >= MON:
                            continue
                        if c == switch_code and date >= switch_day:
                            rows.append(dict(updateDate=switch_day, code=c, code_name=c, industry="J67资本市场服务", industryClassification="证监会行业分类"))
                        else:
                            eff = date if date < "2024-06-01" else "2024-06-01"
                            rows.append(dict(updateDate=eff, code=c, code_name=c, industry="J66货币金融服务", industryClassification="证监会行业分类"))
                    return Result(rows)
                self.single_calls.append((code, date))
                if code == switch_code and date >= switch_day:
                    return Result([dict(updateDate=switch_day, code=code, code_name=code, industry="J67资本市场服务", industryClassification="证监会行业分类")])
                eff = date if date < "2024-06-01" else "2024-06-01"
                return Result([dict(updateDate=eff, code=code, code_name=code, industry="J66货币金融服务", industryClassification="证监会行业分类")])

        v = BulkIndVendor()
        member_map = {c: c for c in codes}
        p_bulk = Path(self.tmp) / "bulk_ind.db"
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v)),
            patch.object(source, "_members", return_value=(member_map, "2024-12-09")),
        ):
            h.build_research(p_bulk, THU, MON)
            cov = h.enrich_research(p_bulk, etfs=False, industries=True, financials=False)
            self.assertEqual(cov["industry_symbols"], 26)
            # 批量锚点仅为 2024 年首日 + MON，共 2 次全市场调用
            self.assertEqual(len(v.bulk_calls), 2)
            # 24 只行业不变且首尾覆盖完整的股票零逐股查询；仅 switch_code 与 tail_missing_code 触发精确二分
            single_codes = {c for c, _ in v.single_calls}
            self.assertEqual(single_codes, {switch_code, tail_missing_code})
            with closing(h.open_research(p_bulk)) as db:
                sw_rows = db.execute(
                    "SELECT effective_date, industry FROM industries WHERE code=? ORDER BY effective_date",
                    (switch_code,),
                ).fetchall()
                self.assertEqual(len(sw_rows), 2)
                self.assertEqual(sw_rows[0][1], "J66货币金融服务")
                self.assertEqual((sw_rows[1][0], sw_rows[1][1]), (switch_day, "J67资本市场服务"))
                tm_rows = db.execute("SELECT industry FROM industries WHERE code=?", (tail_missing_code,)).fetchall()
                self.assertEqual([r[0] for r in tm_rows], ["J66货币金融服务"])

        # 验证仅接受 code 位置参数的单测桩能通过 TypeError 平滑回退逐股二分
        class CodeOnlyIndVendor(BulkIndVendor):
            def query_stock_industry(self, code, date):  # type: ignore[override]
                self.single_calls.append((code, date))
                eff = date if date < "2024-06-01" else "2024-06-01"
                return Result([dict(updateDate=eff, code=code, code_name=code, industry="J66货币金融服务", industryClassification="证监会行业分类")])

        v2 = CodeOnlyIndVendor()
        p_code_only = Path(self.tmp) / "code_only_ind.db"
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v2)),
            patch.object(source, "_members", return_value=(member_map, "2024-12-09")),
        ):
            h.build_research(p_code_only, THU, MON)
            cov2 = h.enrich_research(p_code_only, etfs=False, industries=True, financials=False)
            self.assertEqual(cov2["industry_symbols"], 26)
            self.assertEqual({c for c, _ in v2.single_calls}, set(codes))

    def test_eastmoney_late_f10_disclosure_enters_pit_on_its_own_day(self):
        """B-08：主表先披露，次日 F10 才能触发高债失血，不能丢失主表指标。"""
        stat, main_day, f10_day = "2026-09-30", "2026-10-28", "2026-10-29"

        def response(url, *, timeout):
            if "RPT_LICO_FN_CPD" in url:
                row = dict(REPORTDATE=stat, NOTICE_DATE=main_day, SJLTZ=0, YSTZ=12)
            else:
                self.assertIn("RPT_F10_FINANCE_MAINFINADATA", url)
                row = dict(REPORT_DATE=stat, NOTICE_DATE=f10_day, ZCFZL=82, JYXJLYYSR=-0.05)
            return {"success": True, "result": {"pages": 1, "data": [dict(row, SECUCODE="600000.SH")]}}

        with patch.object(h, "_eastmoney_get_json", side_effect=response):
            rows = h._fetch_eastmoney_quarter_financials([stat], {A})[A]
        self.assertEqual([(r["code"], r["stat_date"], r["pub_date"]) for r in rows],
                         [(A, stat, main_day), (A, stat, f10_day)])
        self.assertEqual([{k: r[k] for k in h.FINANCIAL_COLUMNS[3:] if r[k] is not None} for r in rows], [
            {"net_profit_yoy_pct": 0, "parent_profit_yoy_pct": 0, "revenue_yoy_pct": 12},
            {"debt_ratio_pct": 82, "cfo_to_or_pct": -5},
        ])
        with closing(sqlite3.connect(":memory:")) as db:
            h._setup(db)
            db.executemany(h.INSERT_BAR, (
                (day, A, 10, 11, 9, 10, 10, 10, 1, 2e9, 100000, 1, 8, 1, 1, 0)
                for day in trading("2026-08-03", "2026-11-13")
            ))
            db.execute("INSERT INTO industries VALUES (?, ?, '机械设备', '申万一级', 'fixture')", (A, stat))
            db.executemany(f"INSERT INTO financials VALUES ({','.join(':' + k for k in h.FINANCIAL_COLUMNS)})", rows)
            bundle = quant_auto._stream_research_bundle_from_cursor(
                db.execute, table_prefix="", has_securities=False, has_member_tables=False,
                has_industries=True, has_financials=True, has_financial_ext_cols=True,
                data_source="research_sqlite", revision="late-f10",
            )
        panel = bundle.get("hs300")
        s = panel.series[A]
        for day, expected, rejected in (
            ("2026-10-27", (None, None, None, None), False),
            (main_day, (0, 12, None, None), False),
            (f10_day, (0, 12, 82, -5), True),
            ("2026-11-13", (0, 12, 82, -5), True),
        ):
            with self.subTest(day=day):
                t = panel.date_idx[day]
                self.assertEqual((s.profit_yoy[t], s.revenue_yoy[t], s.debt_ratio[t], s.cfo_to_or[t]), expected)
                self.assertIs(quant_auto._fails_pit_financial_guard(s, t), rejected)

    def test_eastmoney_sparse_f10_preserves_intervening_debt_correction(self):
        """R3-P1-08：F10 后续只披露现金流，不能把旧负债率带到更正日之后。"""
        stat = "2026-09-30"
        first, corrected, late = "2026-10-29", "2026-10-30", "2026-11-02"
        with patch.object(source, "_members", return_value=({A: "浦发"}, "2026-10-26")):
            h.build_research(self.path, first, late)
        # 主表已有更正值，东财季报仅补同一披露日的其他字段。
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO financials(code,stat_date,pub_date,debt_ratio_pct) VALUES(?,?,?,50)",
                       (A, stat, corrected))
            h._publish(db)

        def response(url, *, timeout):
            if stat not in url:
                return {"success": True, "result": None}
            if "RPT_LICO_FN_CPD" in url:
                rows = [dict(REPORTDATE=stat, NOTICE_DATE=corrected, YSTZ=12)]
            else:
                self.assertIn("RPT_F10_FINANCE_MAINFINADATA", url)
                rows = [dict(REPORT_DATE=stat, NOTICE_DATE=first, ZCFZL=82),
                        dict(REPORT_DATE=stat, NOTICE_DATE=late, JYXJLYYSR=-0.05)]
            return {"success": True, "result": {"pages": 1, "data": [dict(r, SECUCODE="600000.SH") for r in rows]}}

        with patch.object(h, "_eastmoney_get_json", side_effect=response):
            cov = h.enrich_research(self.path, etfs=False, industries=False, financial_source="eastmoney")
        with closing(h.open_research(self.path)) as db:
            rows = db.execute(
                "SELECT pub_date,debt_ratio_pct,cfo_to_or_pct FROM financials "
                "WHERE code=? AND stat_date=? ORDER BY pub_date", (A, stat),
            )
            self.assertEqual([tuple(r) for r in rows], [(first, 82, None), (corrected, 50, None), (late, None, -5)])
            panel = quant_auto._stream_research_bundle_from_cursor(
                db.execute, table_prefix="", has_securities=True, has_member_tables=True,
                has_financials=True, has_financial_ext_cols=True, data_source="research_sqlite", revision=cov["revision"],
            ).get("hs300")
        series = panel.series[A]
        for day, expected in ((first, (82, None)), (corrected, (50, None)), (late, (50, -5))):
            with self.subTest(day=day):
                t = panel.date_idx[day]
                self.assertEqual((series.debt_ratio[t], series.cfo_to_or[t]), expected)

    def test_waveh_eastmoney_v3_v4_upgrade_matches_fresh_v6_and_pit(self):
        """G2 P1-07 / G3 #3.2：清除跨日复制的负债率，保留独立更正与退市股原始财报。"""
        stat, first, corrected, late = "2026-09-30", "2026-10-29", "2026-10-30", "2026-11-02"
        delisted = "sh.600837"

        def response(url, *, timeout):
            if stat not in url:
                return {"success": True, "result": None}
            if "RPT_LICO_FN_CPD" in url:
                rows = [dict(REPORTDATE=stat, NOTICE_DATE=corrected, YSTZ=12)]
            else:
                self.assertIn("RPT_F10_FINANCE_MAINFINADATA", url)
                rows = [dict(REPORT_DATE=stat, NOTICE_DATE=first, ZCFZL=82),
                        dict(REPORT_DATE=stat, NOTICE_DATE=late, JYXJLYYSR=-0.05)]
            return {"success": True, "result": {"pages": 1, "data": [dict(r, SECUCODE="600000.SH") for r in rows]}}

        def build_and_enrich(version):
            path = Path(self.tmp) / ("fresh.db" if version is None else f"v{version}.db")
            with patch.object(source, "_members", return_value=({A: "浦发", delisted: "海通"}, "2026-10-26")):
                h.build_research(path, first, late)
            # 新旧库共享独立披露。只有旧库预先写入东财结果和错误副本。
            rows = [(A, stat, corrected, 50.0, -5.0), (delisted, stat, late, 82.0, -5.0)]
            scopes = ["financials"]
            if version is not None:
                rows.extend([(A, stat, first, 82.0, None), (A, stat, late, 82.0, -5.0)])
                scopes.append(f"financials_eastmoney_v{version}")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO securities VALUES(?, '海通', '2000-01-01', '2026-11-03', '1', '0')",
                           (delisted,))
                db.executemany(
                    "INSERT INTO financials(code,stat_date,pub_date,debt_ratio_pct,cfo_to_or_pct) VALUES(?,?,?,?,?)",
                    rows,
                )
                db.executemany("INSERT INTO enrichment_state VALUES(?,?,?,?)", [
                    (code, scope, late, "2026-11-02T16:00:00+08:00") for code in (A, delisted) for scope in scopes
                ])
                h._publish(db)

            with (
                patch.object(h, "_eastmoney_get_json", side_effect=response),
                patch.object(source, "_session", side_effect=AssertionError("不得登录 BaoStock")),
            ):
                cov = h.enrich_research(path, etfs=False, industries=False, financial_source="eastmoney")
            with closing(h.open_research(path)) as db:
                self.assertEqual([tuple(r) for r in db.execute(
                    "SELECT code,through_date FROM enrichment_state WHERE scope='financials_eastmoney_v6' ORDER BY code"
                )], [(A, late), (delisted, late)])
                financials = [dict(r) for r in db.execute("SELECT * FROM financials ORDER BY code,stat_date,pub_date")]
                self.assertEqual([(r["code"], r["pub_date"], r["debt_ratio_pct"], r["cfo_to_or_pct"])
                                  for r in financials], [
                    (A, first, 82.0, None), (A, corrected, 50.0, -5.0), (A, late, None, -5.0),
                    (delisted, late, 82.0, -5.0),
                ])
                panel = quant_auto._stream_research_bundle_from_cursor(
                    db.execute, table_prefix="", has_securities=True, has_member_tables=True,
                    has_financials=True, has_financial_ext_cols=True, data_source="research_sqlite",
                    revision=cov["revision"],
                ).get("hs300")
            s = panel.series[A]
            indices = [panel.date_idx[day] for day in (first, corrected, late)]
            pit = [(s.debt_ratio[t], s.cfo_to_or[t]) for t in indices]
            self.assertEqual(pit, [(82.0, None), (50.0, -5.0), (50.0, -5.0)])
            return financials, pit, cov["revision"]

        fresh = build_and_enrich(None)
        for version in (3, 4):
            with self.subTest(version=version):
                self.assertEqual(build_and_enrich(version), fresh)

    def test_eastmoney_missing_middle_page_retries_without_completion_marker(self):
        """R3-P2-04：季报或 F10 连续三次缺第 2 页，都不能标记为已补齐。"""
        self._assert_eastmoney_middle_page_failure(lambda: [])

    def test_waveh_eastmoney_null_middle_page_retries_without_completion_marker(self):
        """G3 #3.3：仅有 null 元素的中间页没有有效记录。"""
        self._assert_eastmoney_middle_page_failure(lambda: [None])

    def test_waveh_eastmoney_incomplete_read_retries_without_completion_marker(self):
        """G3 #3.3：连接中断重试耗尽后统一报告数据不可用。"""
        def truncated():
            raise IncompleteRead(b'{"result":', 100)

        self._assert_eastmoney_middle_page_failure(truncated)

    def _assert_eastmoney_middle_page_failure(self, second_page):
        stat = "2024-09-30"
        for report in ("RPT_LICO_FN_CPD", "RPT_F10_FINANCE_MAINFINADATA"):
            with self.subTest(report=report):
                path = Path(self.tmp) / f"{report}.db"
                h.build_research(path, THU, FRI)
                requested = []

                def response(url, *, timeout):
                    if stat not in url:
                        return {"success": True, "result": None}
                    query = parse_qs(urlsplit(url).query)
                    name = query["reportName"][0]
                    page = int(query["pageNumber"][0])
                    if name == report:
                        requested.append(page)
                    row = dict(SECUCODE="600000.SH", NOTICE_DATE="2024-10-29")
                    if name == "RPT_LICO_FN_CPD":
                        row.update(REPORTDATE=stat, YSTZ=12)
                    else:
                        row.update(REPORT_DATE=stat, ZCFZL=82)
                    pages = 3 if name == report else 1
                    return {"success": True, "result": {"pages": pages, "data": second_page() if page == 2 else [row]}}

                with (
                    patch.object(h, "_eastmoney_get_json", side_effect=response),
                    patch.object(h.py_time, "sleep"),
                    self.assertRaisesRegex(source.DataUnavailable, "page=2"),
                ):
                    h.enrich_research(path, etfs=False, industries=False, financial_source="eastmoney")
                self.assertEqual(requested, [1, 2, 2, 2])
                with closing(h.open_research(path)) as db:
                    self.assertIsNone(db.execute("SELECT 1 FROM enrichment_state WHERE scope LIKE 'financials%'").fetchone())
                    self.assertIsNone(db.execute("SELECT 1 FROM financials").fetchone())

    def test_eastmoney_v3_backfills_late_f10_once_and_preserves_existing_values(self):
        """B-08：同一截止日的 v3 库仍需补录晚到披露，当前东财版本完成后重跑不再请求。"""
        stat, main_day, f10_day = "2024-09-30", "2024-10-28", "2024-10-29"
        h.build_research(self.path, THU, FRI)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO financials(code,stat_date,pub_date,roe_ytd_pct,net_profit_yoy_pct) "
                "VALUES(?,?,?,9.5,0)", (A, stat, main_day),
            )
            db.executemany(
                "INSERT INTO enrichment_state VALUES(?,?,?,?)",
                [(A, scope, FRI, "2024-12-13T16:00:00+08:00") for scope in ("financials", "financials_eastmoney_v3")],
            )
            h._publish(db)
            old_revision = h.coverage(db)["revision"]

        def response(url, *, timeout):
            if stat not in url:
                return {"success": True, "result": None}
            if "RPT_LICO_FN_CPD" in url:
                # 故意与存量 ROE 和零增长冲突，只有空列可以补写。
                row = dict(REPORTDATE=stat, NOTICE_DATE=main_day, WEIGHTAVG_ROE=35, SJLTZ=8, YSTZ=12)
            else:
                self.assertIn("RPT_F10_FINANCE_MAINFINADATA", url)
                row = dict(REPORT_DATE=stat, NOTICE_DATE=f10_day, ZCFZL=82, JYXJLYYSR=-0.05)
            return {"success": True, "result": {"pages": 1, "data": [dict(row, SECUCODE="600000.SH")]}}

        def financial_rows():
            with closing(h.open_research(self.path)) as db:
                self.assertEqual([tuple(r) for r in db.execute(
                    "SELECT code,through_date FROM enrichment_state WHERE scope=?", (h.EASTMONEY_FINANCIAL_SCOPE,),
                )], [(A, FRI)])
                return [tuple(r) for r in db.execute(
                    "SELECT code,stat_date,pub_date,roe_ytd_pct,net_profit_yoy_pct,revenue_yoy_pct,"
                    "debt_ratio_pct,cfo_to_or_pct FROM financials ORDER BY pub_date"
                )]

        options = dict(etfs=False, industries=False, financials=True, financial_source="eastmoney")
        self.session.reset_mock()
        with patch.object(h, "_eastmoney_get_json", side_effect=response) as fetch:
            upgraded = h.enrich_research(self.path, **options)
            self.assertNotEqual(upgraded["revision"], old_revision)
            rows = financial_rows()
            self.assertEqual(rows, [
                (A, stat, main_day, 9.5, 0, 12, None, None),
                (A, stat, f10_day, None, None, None, 82, -5),
            ])
            fetch.reset_mock()
            repeated = h.enrich_research(self.path, **options)
            fetch.assert_not_called()
            self.assertEqual(repeated["revision"], upgraded["revision"])
            self.assertEqual(financial_rows(), rows)
        self.session.assert_not_called()

    def test_hybrid_eastmoney_and_baostock_fallback_financials(self):
        """验证东财并发财报（含脏披露日过滤/新列/合法零值）+ 退市股 BaoStock 兜底（现金流与负债率）及旧表升级。"""
        active_code = A  # sh.600000 -> 600000.SH
        delisted_code = "sh.600837"  # 东财返回 0 条，走 BaoStock 兜底

        class HybridFinVendor(Vendor):
            def __init__(self):
                super().__init__()
                self.bs_fin_codes = set()

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                return Result([quote(code, day) for day in trading(start_date, end_date)])

            def query_profit_data(self, code, year, quarter):
                self.bs_fin_codes.add(code)
                q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
                stat = f"{year}-{q_end}"
                if code == delisted_code and (year, quarter) == (2023, 3):
                    return Result([dict(code=code, pubDate="2023-10-28", statDate=stat,
                                        roeAvg="0.08", gpMargin="0.40", npMargin="0.20",
                                        netProfit="1000", MBRevenue="2000")])
                if code == delisted_code and (year, quarter) == (2024, 3):
                    return Result([dict(code=code, pubDate="2024-10-30", statDate=stat,
                                        roeAvg="0.10", gpMargin="0.42", npMargin="0.22",
                                        netProfit="1250", MBRevenue="2500")])
                return Result([])

            def query_growth_data(self, code, year, quarter):
                q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
                stat = f"{year}-{q_end}"
                if code == delisted_code and (year, quarter) == (2024, 3):
                    return Result([dict(code=code, pubDate="2024-10-30", statDate=stat,
                                        YOYEquity="0.06", YOYAsset="0.05", YOYNI="0.25",
                                        YOYEPSBasic="0.24", YOYPNI="0.26")])
                return Result([])

            def query_cash_flow_data(self, code, year, quarter):
                q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
                stat = f"{year}-{q_end}"
                if code == delisted_code and (year, quarter) == (2024, 3):
                    return Result([dict(code=code, pubDate="2024-10-30", statDate=stat, CFOToOR="0.25")])
                return Result([])

            def query_balance_data(self, code, year, quarter):
                q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
                stat = f"{year}-{q_end}"
                if code == delisted_code and (year, quarter) == (2024, 3):
                    return Result([dict(code=code, pubDate="2024-10-30", statDate=stat, liabilityToAsset="0.68")])
                return Result([])

        em_calls = []

        def fake_em_get(url, *, timeout=12.0):
            em_calls.append(url)
            if "2024-09-30" in url and "pageNumber=1" in url:
                return {
                    "success": True,
                    "result": {
                        "pages": 1,
                        "data": [
                            {
                                # 合法行（含合法 0 值与 ocf_per_share）
                                "SECUCODE": "600000.SH",
                                "SECURITY_CODE": "600000",
                                "REPORTDATE": "2024-09-30 00:00:00",
                                "NOTICE_DATE": "2024-10-29 00:00:00",
                                "TOTAL_OPERATE_INCOME": 0,
                                "YSTZ": 18.5,
                                "PARENT_NETPROFIT": 35000000000.0,
                                "SJLTZ": 12.3,
                                "WEIGHTAVG_ROE": 14.2,
                                "MGJYXJJE": 2.45,
                                "XSMLL": "NaN",
                            },
                            {
                                # 脏行：pub_date < stat_date 必须严格丢弃
                                "SECUCODE": "600000.SH",
                                "SECURITY_CODE": "600000",
                                "REPORTDATE": "2024-09-30 00:00:00",
                                "NOTICE_DATE": "2024-09-15 00:00:00",
                                "TOTAL_OPERATE_INCOME": 999999.0,
                                "YSTZ": 999.0,
                                "PARENT_NETPROFIT": 999.0,
                                "SJLTZ": 999.0,
                                "WEIGHTAVG_ROE": 99.0,
                                "MGJYXJJE": 99.0,
                                "XSMLL": 99.0,
                            },
                        ],
                    },
                }
            return {"success": False, "code": 9201, "result": None}

        # 1) 验证旧版 13 列 SQLite financials 表经 _setup 幂等补齐 3 列
        legacy_db = Path(self.tmp) / "legacy.db"
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.executescript("""
                CREATE TABLE span(start TEXT, end TEXT, warmup_start TEXT);
                CREATE TABLE calendar(date TEXT PRIMARY KEY, previous TEXT, week TEXT);
                CREATE TABLE weeks(week TEXT PRIMARY KEY, anchor TEXT NOT NULL, stamp TEXT);
                CREATE TABLE members(stamp TEXT, code TEXT, name TEXT NOT NULL, PRIMARY KEY(stamp,code));
                CREATE TABLE symbols(code TEXT PRIMARY KEY, done INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE bars(date TEXT, code TEXT, open REAL, PRIMARY KEY(date,code));
                CREATE TABLE financials(
                    code TEXT NOT NULL, stat_date TEXT NOT NULL, pub_date TEXT NOT NULL,
                    roe_ytd_pct REAL, gp_margin_pct REAL, np_margin_pct REAL,
                    net_profit_yuan REAL, mb_revenue_yuan REAL, revenue_yoy_pct REAL,
                    net_profit_yoy_pct REAL, parent_profit_yoy_pct REAL, eps_yoy_pct REAL, equity_yoy_pct REAL,
                    PRIMARY KEY(code, stat_date, pub_date));
            """)
            h._setup(conn)
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(financials)").fetchall()}
            self.assertTrue({"ocf_per_share", "cfo_to_or_pct", "debt_ratio_pct"}.issubset(cols))
            self.assertTrue({"zz500_weeks", "zz500_members"}.issubset(
                {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            ))

        # 2) 验证 financial_source="auto" 在假 _session mock 环境下绝不触网，自动走 BaoStock 桩
        v_auto = HybridFinVendor()
        p_auto = Path(self.tmp) / "auto_mock.db"
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v_auto)),
            patch.object(source, "_members", return_value=({active_code: "浦发", delisted_code: "海通"}, "2024-12-09")),
            patch.object(h, "_eastmoney_get_json", side_effect=AssertionError("mock 环境下 auto 不应请求东财")),
        ):
            h.build_research(p_auto, THU, FRI)
            cov_auto = h.enrich_research(p_auto, etfs=False, industries=False, financials=True, financial_source="auto")
            self.assertEqual(cov_auto["financial_symbols"], 1)
            self.assertEqual(v_auto.bs_fin_codes, {active_code, delisted_code})

        # 3) 验证混合东财 + 退市股 BaoStock 兜底
        v_hyb = HybridFinVendor()
        p_hyb = Path(self.tmp) / "hybrid_fin.db"
        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v_hyb)),
            patch.object(source, "_members", return_value=({active_code: "浦发", delisted_code: "海通"}, "2024-12-09")),
            patch.object(h, "_eastmoney_get_json", side_effect=fake_em_get),
        ):
            h.build_research(p_hyb, THU, FRI)
            cov_hyb = h.enrich_research(p_hyb, etfs=False, industries=False, financials=True, financial_source="eastmoney")
            self.assertEqual(cov_hyb["financial_symbols"], 2)
            self.assertGreater(len(em_calls), 0)
            # active_code 命中东财不再走 BaoStock；delisted_code 东财返回 0 条后强制回退 BaoStock
            self.assertEqual(v_hyb.bs_fin_codes, {delisted_code})

            with closing(h.open_research(p_hyb)) as db:
                a_rows = db.execute(
                    "SELECT stat_date, pub_date, mb_revenue_yuan, revenue_yoy_pct, parent_profit_yoy_pct, "
                    "net_profit_yoy_pct, gp_margin_pct, ocf_per_share, cfo_to_or_pct, debt_ratio_pct "
                    "FROM financials WHERE code=? ORDER BY stat_date, pub_date",
                    (active_code,),
                ).fetchall()
                # 脏行 (pub_date=2024-09-15 < 2024-09-30) 已被过滤，仅留 1 条合法记录
                self.assertEqual(len(a_rows), 1)
                self.assertEqual((a_rows[0][0], a_rows[0][1]), ("2024-09-30", "2024-10-29"))
                self.assertEqual(a_rows[0][2], 0.0)  # 合法零值保留
                self.assertAlmostEqual(a_rows[0][3], 18.5, places=4)
                self.assertAlmostEqual(a_rows[0][4], 12.3, places=4)
                self.assertAlmostEqual(a_rows[0][5], 12.3, places=4)
                self.assertIsNone(a_rows[0][6])  # "NaN" -> None
                self.assertAlmostEqual(a_rows[0][7], 2.45, places=4)
                self.assertIsNone(a_rows[0][8])
                self.assertIsNone(a_rows[0][9])

                d_row = db.execute(
                    "SELECT revenue_yoy_pct, parent_profit_yoy_pct, ocf_per_share, cfo_to_or_pct, debt_ratio_pct "
                    "FROM financials WHERE code=? AND stat_date='2024-09-30'",
                    (delisted_code,),
                ).fetchone()
                self.assertIsNotNone(d_row)
                self.assertAlmostEqual(d_row[0], 25.0, places=4)  # (2500/2000-1)*100
                self.assertAlmostEqual(d_row[1], 26.0, places=4)
                self.assertIsNone(d_row[2])
                self.assertAlmostEqual(d_row[3], 25.0, places=4)  # 0.25 * 100
                self.assertAlmostEqual(d_row[4], 68.0, places=4)  # 0.68 * 100

    def test_eastmoney_non_destructive_backfill_skips_baostock_when_prior_financials_exist(self):
        """已有 BaoStock 财报（含退市股）的库运行 financial_source='eastmoney' 时不登录 BaoStock，且 COALESCE 保留原列。"""
        active_code = "sh.600000"
        delisted_code = "sh.600837"
        p_merge = Path(self.tmp) / "merge_em.sqlite3"
        class _SimpleVendor(Vendor):
            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                return Result([quote(code, day) for day in trading(start_date, end_date)])

        v = _SimpleVendor()

        def fake_em_get(url: str, *, timeout: float = 12.0):
            if "2024-09-30" in url and "pageNumber=1" in url:
                if "RPT_F10_FINANCE_MAINFINADATA" in url:
                    return {
                        "success": True,
                        "result": {
                            "pages": 1,
                            "data": [
                                {
                                    "SECUCODE": "600000.SH",
                                    "REPORT_DATE": "2024-09-30 00:00:00",
                                    "NOTICE_DATE": "2024-10-29 00:00:00",
                                    "ZCFZL": 77.5,
                                    "JYXJLYYSR": 0.25,
                                },
                                {
                                    # 未来修订披露日 > 主表 pub_date，严禁前视泄漏
                                    "SECUCODE": "600000.SH",
                                    "REPORT_DATE": "2024-09-30 00:00:00",
                                    "NOTICE_DATE": "2024-11-15 00:00:00",
                                    "ZCFZL": 99.9,
                                    "JYXJLYYSR": 0.999,
                                },
                            ],
                        },
                    }
                return {
                    "success": True,
                    "result": {
                        "pages": 1,
                        "data": [
                            {
                                "SECUCODE": "600000.SH",
                                "SECURITY_CODE": "600000",
                                "REPORTDATE": "2024-09-30 00:00:00",
                                "NOTICE_DATE": "2024-10-29 00:00:00",
                                "TOTAL_OPERATE_INCOME": 98000000000.0,
                                "YSTZ": 14.2,
                                "PARENT_NETPROFIT": 35000000000.0,
                                "SJLTZ": 8.6,
                                "WEIGHTAVG_ROE": 10.4,
                                "MGJYXJJE": 3.15,
                                "XSMLL": 41.0,
                            }
                        ],
                    },
                }
            return {"success": True, "result": None}

        with (
            patch.object(source, "_session", side_effect=lambda: nullcontext(v)),
            patch.object(source, "_members", return_value=({active_code: "浦发", delisted_code: "海通"}, "2024-12-09")),
        ):
            h.build_research(p_merge, THU, FRI)

        # 预置两只标的已有 BaoStock 财报（active_code 缺 revenue_yoy_pct / ocf_per_share / cfo_to_or_pct / debt_ratio_pct，保留 np_margin_pct）。
        with sqlite3.connect(p_merge) as db:
            db.execute(
                "INSERT INTO financials(code,stat_date,pub_date,roe_ytd_pct,gp_margin_pct,np_margin_pct,"
                "net_profit_yuan,mb_revenue_yuan,revenue_yoy_pct,net_profit_yoy_pct,parent_profit_yoy_pct,"
                "eps_yoy_pct,equity_yoy_pct,ocf_per_share,cfo_to_or_pct,debt_ratio_pct) "
                "VALUES(?,?,?,9.9,40.0,22.5,34000000000,NULL,NULL,8.0,8.1,7.5,6.2,NULL,NULL,NULL)",
                (active_code, "2024-09-30", "2024-10-29"),
            )
            db.execute(
                "INSERT INTO financials(code,stat_date,pub_date,roe_ytd_pct,gp_margin_pct,np_margin_pct,"
                "net_profit_yuan,mb_revenue_yuan,revenue_yoy_pct,net_profit_yoy_pct,parent_profit_yoy_pct,"
                "eps_yoy_pct,equity_yoy_pct,ocf_per_share,cfo_to_or_pct,debt_ratio_pct) "
                "VALUES(?,?,?,5.1,30.0,15.2,1000000000,NULL,NULL,-5.0,-5.0,-4.0,1.0,NULL,12.0,65.0)",
                (delisted_code, "2024-09-30", "2024-10-29"),
            )
            for c in (active_code, delisted_code):
                db.execute(
                    "INSERT INTO enrichment_state(code,scope,through_date,updated_at) VALUES(?,?,?,?)",
                    (c, "financials", FRI, "2026-12-25T00:00:00+08:00"),
                )
            db.commit()

        # 显式东财补齐不得触碰 BaoStock _session()
        with (
            patch.object(source, "_session", side_effect=AssertionError("不得登录 BaoStock")),
            patch.object(h, "_eastmoney_get_json", side_effect=fake_em_get),
        ):
            cov = h.enrich_research(p_merge, etfs=False, industries=False, financials=True, financial_source="eastmoney")
            self.assertEqual(cov["financial_symbols"], 2)

        with closing(h.open_research(p_merge)) as db:
            a = db.execute(
                "SELECT revenue_yoy_pct, ocf_per_share, np_margin_pct, cfo_to_or_pct, debt_ratio_pct "
                "FROM financials WHERE code=? AND stat_date='2024-09-30'",
                (active_code,),
            ).fetchone()
            self.assertAlmostEqual(a[0], 14.2, places=4)
            self.assertAlmostEqual(a[1], 3.15, places=4)
            # COALESCE 完整保留 BaoStock 原有字段，并从东财三表严校披露日补齐现金流与资产负债率（不泄漏 2024-11-15 未来值）
            self.assertAlmostEqual(a[2], 22.5, places=4)
            self.assertAlmostEqual(a[3], 25.0, places=4)
            self.assertAlmostEqual(a[4], 77.5, places=4)

            d = db.execute(
                "SELECT np_margin_pct, cfo_to_or_pct, debt_ratio_pct FROM financials WHERE code=? AND stat_date='2024-09-30'",
                (delisted_code,),
            ).fetchone()
            self.assertAlmostEqual(d[0], 15.2, places=4)
            self.assertAlmostEqual(d[1], 12.0, places=4)
            self.assertAlmostEqual(d[2], 65.0, places=4)

    def test_wavej_eastmoney_v6_preserves_same_day_baostock_and_rejects_page1_null_data(self):
        """J2 P1 #1 / P2 #2：v6 清理仅作用于 pub_date > ? 保留当日 BaoStock 独立值；首页 [None] 重试抛错。"""
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        h._setup(db)
        cols = h.FINANCIAL_COLUMNS
        fin_upsert = (
            f"INSERT INTO financials({','.join(cols)}) VALUES({','.join('?' for _ in cols)}) "
            "ON CONFLICT(code, stat_date, pub_date) DO UPDATE SET "
            + ", ".join(
                f"{col}=COALESCE(financials.{col}, excluded.{col})"
                for col in cols if col not in ("code", "stat_date", "pub_date")
            )
        )
        base = dict.fromkeys(cols)
        db.executemany(
            f"INSERT INTO financials({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
            [
                tuple({**base, "code": "sh.600000", "stat_date": "2026-09-30", "pub_date": "2026-10-29",
                       "debt_ratio_pct": 60.0, "cfo_to_or_pct": 10.0}[k] for k in cols),
                tuple({**base, "code": "sh.600000", "stat_date": "2026-09-30", "pub_date": "2026-11-02",
                       "debt_ratio_pct": 50.0, "cfo_to_or_pct": None}[k] for k in cols),
                tuple({**base, "code": "sh.600000", "stat_date": "2026-09-30", "pub_date": "2026-11-05",
                       "debt_ratio_pct": 82.0, "cfo_to_or_pct": None}[k] for k in cols),
            ],
        )
        h._upsert_eastmoney_financials(db, fin_upsert, [
            {**base, "code": "sh.600000", "stat_date": "2026-09-30", "pub_date": "2026-10-29",
             "debt_ratio_pct": 82.0, "cfo_to_or_pct": None},
            {**base, "code": "sh.600000", "stat_date": "2026-09-30", "pub_date": "2026-11-02",
             "debt_ratio_pct": None, "cfo_to_or_pct": -5.0},
        ])
        got = db.execute(
            "SELECT pub_date, debt_ratio_pct, cfo_to_or_pct FROM financials ORDER BY pub_date"
        ).fetchall()
        self.assertEqual(got, [
            ("2026-10-29", 60.0, 10.0),
            ("2026-11-02", 50.0, -5.0),
            ("2026-11-05", None, -5.0 if False else None),
        ])
        with (
            patch.object(h, "_eastmoney_get_json", return_value={"success": True, "result": {"pages": 1, "data": [None]}}) as gj,
            patch.object(h.py_time, "sleep"),
        ):
            with self.assertRaises(h.bs_source.DataUnavailable):
                h._eastmoney_financial_page("http://example.invalid", "F10", "2026-09-30", 1)
            self.assertEqual(gj.call_count, 3)

    def test_append_day_preclose_discontinuity_and_resumption_use_causal_factor(self):
        """Fix-4 P1：_append_day 前收断层校验有限性并走 _step_causal_factor，复牌分支沿历史因子保留既有 scale 防伪跳变。"""
        from unittest.mock import Mock
        # 1. preclose 非有限值（nan）须由 bs_source._number 拦截
        db_nan = sqlite3.connect(":memory:")
        self.addCleanup(db_nan.close)
        h._setup(db_nan)
        db_nan.execute("INSERT INTO span VALUES('2024-12-12','2024-12-13','2024-12-12')")
        db_nan.execute("INSERT INTO calendar VALUES('2024-12-13','2024-12-12','2024-12-09')")
        db_nan.execute("INSERT INTO weeks VALUES('2024-12-09','2024-12-12','2024-12-09')")
        db_nan.execute("INSERT INTO members VALUES('2024-12-09',?,'浦发银行')", (A,))
        db_nan.execute("INSERT INTO symbols VALUES(?,1)", (A,))
        db_nan.execute("INSERT INTO symbols VALUES(?,1)", (h.BENCHMARK,))
        db_nan.execute(h.INSERT_BAR, ("2024-12-13", A, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 1.0, 1e6, 1.0, 1.0, 10.0, 1.0, 1, 0))
        db_nan.execute(h.INSERT_BAR, ("2024-12-13", h.BENCHMARK, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 1.0, 1e6, 1.0, 1.0, 10.0, 1.0, 1, 0))

        nan_row = dict(quote(A, "2024-12-16"), preclose="nan")
        api_nan = Mock()
        with (
            patch.object(source, "_members", return_value=({A: "浦发银行"}, "2024-12-16")),
            patch.object(source, "_market_update", return_value=({A: nan_row}, {})),
        ):
            with self.assertRaisesRegex(source.DataUnavailable, "非有限数值"):
                h._append_day(db_nan, api_nan, "2024-12-16")

        # 2. 前收断层 + 停牌复牌（既有非 1 scale 保留 & 伪跳变拦截）
        code_disc = "sh.600001"
        code_scale = "sh.600002"
        code_jump = "sh.600003"
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        h._setup(db)
        db.execute("INSERT INTO span VALUES('2024-12-12','2024-12-13','2024-12-12')")
        db.execute("INSERT INTO calendar VALUES('2024-12-12','2024-12-11','2024-12-09')")
        db.execute("INSERT INTO calendar VALUES('2024-12-13','2024-12-12','2024-12-09')")
        db.execute("INSERT INTO weeks VALUES('2024-12-09','2024-12-12','2024-12-09')")
        for code in (code_disc, code_scale, code_jump):
            db.execute("INSERT INTO members VALUES('2024-12-09',?,?)", (code, code))
            db.execute("INSERT INTO symbols VALUES(?,1)", (code,))
        db.execute("INSERT INTO symbols VALUES(?,1)", (h.BENCHMARK,))
        # code_disc 在 12-13 有报价（close=10.0, factor=1.0），12-16 preclose=9.90 触发断层复核且供应商错给 factor=5.0
        db.execute(h.INSERT_BAR, ("2024-12-13", code_disc, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 1.0, 1e6, 1.0, 1.0, 10.0, 1.0, 1, 0))
        # code_scale 在 12-12 有报价（close=10.0, factor=1.0，但供应商截至 12-12 为 2.0，即既有 scale=0.5），12-13 停牌无行，12-16 复牌无新除权
        db.execute(h.INSERT_BAR, ("2024-12-12", code_scale, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 1.0, 1e6, 1.0, 1.0, 10.0, 1.0, 1, 0))
        # code_jump 在 12-12 有报价（close=10.0, factor=1.0，供应商截至 12-12 为 1.0），12-13 停牌无行，12-16 复牌供应商错跳至 4.5 而 preclose=9.8
        db.execute(h.INSERT_BAR, ("2024-12-12", code_jump, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 1.0, 1e6, 1.0, 1.0, 10.0, 1.0, 1, 0))
        db.execute(h.INSERT_BAR, ("2024-12-13", h.BENCHMARK, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 1.0, 1e6, 1.0, 1.0, 10.0, 1.0, 1, 0))

        events_map = {
            code_disc: [dict(code=code_disc, dividOperateDate="2024-12-16", backAdjustFactor="5.0")],
            code_scale: [dict(code=code_scale, dividOperateDate="2024-12-10", backAdjustFactor="2.0")],
            code_jump: [dict(code=code_jump, dividOperateDate="2024-12-16", backAdjustFactor="4.5")],
        }
        daily_map = {
            code_disc: dict(quote(code_disc, "2024-12-16"), close="10.0", preclose="9.9"),
            code_scale: dict(quote(code_scale, "2024-12-16"), close="10.2", preclose="10.0"),
            code_jump: dict(quote(code_jump, "2024-12-16"), close="9.9", preclose="9.8"),
        }
        etf_row = ("2024-12-16", h.BENCHMARK, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 1.0, 1e6, 1.0, 1.0, 10.0, 1.0, 1, 0)
        api = Mock()
        with (
            patch.object(source, "_members", return_value=({c: c for c in (code_disc, code_scale, code_jump)}, "2024-12-16")),
            patch.object(source, "_market_update", return_value=(daily_map, {})),
            patch.object(source, "_events", side_effect=lambda _api, code, _end: events_map[code]),
            patch.object(h, "_read_prices", return_value=[etf_row]),
        ):
            h._append_day(db, api, "2024-12-16")

        got = dict(db.execute("SELECT code, back_adjust_factor FROM bars WHERE date='2024-12-16'").fetchall())
        self.assertAlmostEqual(got[code_disc], round(1.0 * (10.0 / 9.9), 6), places=6)
        self.assertAlmostEqual(got[code_scale], 1.0, places=6)
        self.assertAlmostEqual(got[code_jump], round(1.0 * (10.0 / 9.8), 6), places=6)
        note = db.execute("SELECT new_value FROM revision_notes WHERE code=? AND kind='preclose_discontinuity_recheck'", (code_disc,)).fetchone()
        self.assertIsNotNone(note)
        self.assertIn(f"factor={got[code_disc]}", note[0])

    def test_migrate_sqlite_to_pg_research_idempotent_and_cross_version_atomic_replace(self):
        """Fix-4 P0：replace_research=False 首次空库/跨版本均走原子替换，同版本校验一致才幂等跳过 already_synced。"""
        from scripts import migrate_sqlite_to_pg
        import db_backend
        import auth_service

        tmp_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        r_src = tmp_dir / "research_src.sqlite3"
        r_dst = tmp_dir / "research_dst.sqlite3"

        def _seed_r(path: Path, close_val: float):
            with closing(sqlite3.connect(path)) as conn:
                h._setup(conn)
                with conn:
                    conn.execute("DELETE FROM span")
                    conn.execute("DELETE FROM bars")
                    conn.execute("DELETE FROM calendar")
                    conn.execute("DELETE FROM weeks")
                    conn.execute("DELETE FROM members")
                    conn.execute("DELETE FROM symbols")
                    conn.execute("DELETE FROM securities")
                    conn.execute("INSERT INTO span VALUES('2026-12-02','2026-12-03','2026-12-02')")
                    conn.execute("INSERT INTO calendar VALUES('2026-12-02','2026-12-01','2026-11-30')")
                    conn.execute("INSERT INTO calendar VALUES('2026-12-03','2026-12-02','2026-11-30')")
                    conn.execute("INSERT INTO weeks VALUES('2026-11-30','2026-12-02','2026-11-30')")
                    conn.execute("INSERT INTO members VALUES('2026-11-30','sh.600000','浦发银行')")
                    conn.execute("INSERT INTO symbols VALUES('sh.510300',1)")
                    conn.execute("INSERT INTO symbols VALUES('sh.600000',1)")
                    conn.execute("INSERT INTO securities VALUES('sh.600000','浦发银行','1999-11-10','','1','1')")
                    for day in ("2026-12-02", "2026-12-03"):
                        for code in ("sh.510300", "sh.600000"):
                            conn.execute(
                                h.INSERT_BAR,
                                (day, code, 10.0, 10.5, 9.8, close_val, 10.0, close_val, 1.0, 1e8, 1e7, 1.2, 12.0, 1.1, 1, 0),
                            )
                    h._publish(conn)

        _seed_r(r_src, 10.2)
        with closing(sqlite3.connect(r_dst)) as conn:
            h._setup(conn)

        sync_calls: list[Path] = []

        def fake_sync(src_path: Path, _pg_target: str) -> dict:
            sync_calls.append(src_path)
            with closing(sqlite3.connect(src_path)) as s_conn, closing(sqlite3.connect(r_dst)) as d_conn:
                s_conn.backup(d_conn)
            with closing(sqlite3.connect(r_dst)) as d_conn:
                d_conn.row_factory = sqlite3.Row
                cov = h.coverage(d_conn)
                return {k: cov.get(k) for k in ("status", "start", "end", "rows", "revision",
                                                "core_etfs_ready", "industry_symbols", "financial_symbols",
                                                "financial_rows", "has_zz500", "zz500_weeks_done")}

        def run_migrate():
            adapter = sqlite3.connect(":memory:", isolation_level=None)
            adapter.execute("ATTACH DATABASE ':memory:' AS public")
            adapter.execute("CREATE TABLE public.auth_users(id INTEGER PRIMARY KEY, schema_name TEXT)")
            adapter.execute("ATTACH DATABASE ? AS research", (str(r_dst),))
            with (
                patch.object(db_backend, "connect", return_value=adapter),
                patch.object(db_backend, "init_pg_core"),
                patch.object(db_backend, "init_pg_research"),
                patch.object(auth_service, "ensure_auth_schema"),
                patch.object(h, "open_research", side_effect=lambda _: sqlite3.connect(r_dst)),
                patch.object(h, "sync_sqlite_research_to_pg", side_effect=fake_sync),
            ):
                return migrate_sqlite_to_pg.migrate("sqlite-adapter", research_db=r_src, replace_research=False)

        # 1) 首次迁空库：走原子同步
        res1 = run_migrate()
        self.assertEqual(res1["research_sync_mode"], "atomic_replace")
        self.assertEqual(res1["research"]["bars"], 4)
        self.assertEqual(len(sync_calls), 1)

        # 2) 同版本重跑：指纹核验一致，幂等跳过 already_synced
        res2 = run_migrate()
        self.assertEqual(res2["research_sync_mode"], "already_synced")
        self.assertEqual(res2["research"]["bars"], 4)
        self.assertEqual(len(sync_calls), 1)

        # 3) 源库升级为新版本后以默认 replace_research=False 重跑：自动走原子替换并更新全部数据与 revision
        _seed_r(r_src, 11.5)
        res3 = run_migrate()
        self.assertEqual(res3["research_sync_mode"], "atomic_replace")
        self.assertEqual(len(sync_calls), 2)
        with closing(sqlite3.connect(r_dst)) as d_conn:
            closes = {r[0] for r in d_conn.execute("SELECT close FROM bars").fetchall()}
            self.assertEqual(closes, {11.5})
            self.assertEqual(h._revision(d_conn), res3["research_coverage"]["revision"])

    def test_migrate_sqlite_to_pg_target_preserved_plan_reminders_and_secondary_unique(self):
        """Fix-4 P1：v2_plan_reminders 纳入 target_preserved，无目标列 ON CONFLICT DO NOTHING 防护二级 UNIQUE。"""
        from scripts import migrate_sqlite_to_pg
        import auth_service
        import db_backend
        import guanshi as app
        import workbench_v2

        self.assertIn("v2_plan_reminders", migrate_sqlite_to_pg.V2_ACCOUNT_TABLES)

        tmp_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src_path = tmp_dir / "src.sqlite3"
        dst_path = tmp_dir / "dst.sqlite3"
        with patch.object(auth_service, "bootstrap_from_env"):
            app.initialize(src_path)
            app.initialize(dst_path)

        stamp = "2026-12-03 10:00:00"
        with closing(app.connect(src_path)) as src:
            workbench_v2.ensure_v2_schema(src)
            with db_backend.transaction(src):
                src.execute(
                    """INSERT INTO v2_trade_plans(id, plan_date, target_date, code, name, direction, trigger_price,
                               quantity, rationale, outcome_status, outcome_note, created_at)
                       VALUES(1, '2026-12-03', '2026-12-04', 'sh.600519', '源计划', 'buy_dip', 1500.0, 100, '源', 'pending', '', ?)""",
                    (stamp,),
                )
                src.execute(
                    """INSERT INTO v2_plan_reminders(plan_id, version, owner, code, direction, target_date,
                               trigger_price, notify_on_hit, created_at, valid_until, status)
                       VALUES(1, 1, 'local', 'sh.600519', 'buy_dip', '2026-12-04', 1500.0, 1, ?, '2026-12-04 15:00:00', 'active')""",
                    (stamp,),
                )
                # 双冲突用例：id=1 撞目标主键，id=2 撞目标二级 UNIQUE(dedup_key='dup-key')
                src.execute(
                    """INSERT INTO v2_alert_logs(id, dedup_key, category, title, body, status, created_at)
                       VALUES(1, 'src-only-key', 'price', '源1', 'b1', 'sent', ?),
                             (2, 'dup-key', 'price', '源2', 'b2', 'sent', ?)""",
                    (stamp, stamp),
                )

        with closing(app.connect(dst_path)) as dst:
            workbench_v2.ensure_v2_schema(dst)
            with db_backend.transaction(dst):
                # 目标未动现金/成交，但已有 trade_plans + plan_reminders，须触发 target_preserved
                dst.execute(
                    """INSERT INTO v2_trade_plans(id, plan_date, target_date, code, name, direction, trigger_price,
                               quantity, rationale, outcome_status, outcome_note, created_at)
                       VALUES(1, '2026-12-03', '2026-12-04', 'sz.000001', '目标计划', 'buy_dip', 12.0, 200, '目标', 'pending', '', ?)""",
                    (stamp,),
                )
                dst.execute(
                    """INSERT INTO v2_plan_reminders(plan_id, version, owner, code, direction, target_date,
                               trigger_price, notify_on_hit, created_at, valid_until, status)
                       VALUES(1, 1, 'local', 'sz.000001', 'buy_dip', '2026-12-04', 12.0, 1, ?, '2026-12-04 15:00:00', 'active')""",
                    (stamp,),
                )
                dst.execute(
                    """INSERT INTO v2_alert_logs(id, dedup_key, category, title, body, status, created_at)
                       VALUES(1, 'dup-key', 'price', '目标日志', 'tb', 'sent', ?)""",
                    (stamp,),
                )

        class SqliteTarget(sqlite3.Connection):
            def execute(self, sql, params=()):
                if sql.startswith("LOCK TABLE "):
                    return None
                return super().execute(sql, params)

        adapter = sqlite3.connect(":memory:", factory=SqliteTarget, isolation_level=None)
        adapter.execute("ATTACH DATABASE ? AS public", (str(dst_path),))
        with (
            patch.object(db_backend, "connect", return_value=adapter),
            patch.object(db_backend, "init_pg_core"),
            patch.object(auth_service, "ensure_auth_schema"),
            patch.object(migrate_sqlite_to_pg, "PUBLIC_SHARED_TABLES", ()),
            patch.object(migrate_sqlite_to_pg, "_reset_sequence"),
        ):
            report = migrate_sqlite_to_pg.migrate("sqlite-adapter", personal_db=src_path)

        self.assertEqual(report["v2_account_ledger"], "target_preserved")
        self.assertEqual(report["personal"]["v2_alert_logs"], 1)
        with closing(app.connect(dst_path)) as dst:
            plan_names = [r["name"] for r in dst.execute("SELECT name FROM v2_trade_plans")]
            rem_codes = [r["code"] for r in dst.execute("SELECT code FROM v2_plan_reminders")]
            self.assertEqual(plan_names, ["目标计划"])
            self.assertEqual(rem_codes, ["sz.000001"])

        # 空表真实丢行时仍须严格抛 RuntimeError
        with self.assertRaisesRegex(RuntimeError, "迁移行数不足"):
            migrate_sqlite_to_pg._check_copied_row_count(
                "user_1", "v2_alert_logs",
                before_count=0, source_count=2, after_count=1, allow_conflict_skip=True,
            )

    def test_step_causal_factor_tightened_tolerance_jump_and_downward_drift(self):
        """校验收紧后的 0.5% 容忍度与负向因子漂移拦截（覆盖 sz.302132 +462% 跳变与 sz.000002 -1.18% 漂移）。"""
        # 1) 正常除权在 0.5% 容忍度内：直接沿用供应商因子
        f_ok, sc_ok = h._step_causal_factor(1.0, 1.0, 1.050, 1.0, 10.0, 10.0 / 1.048)
        self.assertAlmostEqual(f_ok, 1.050, places=6)
        self.assertAlmostEqual(sc_ok, 1.0, places=6)

        # 2) sz.302132 类 +462% 伪跳变（m_vendor=5.62 vs m_raw=1.01）：按因果原始比例修复并记录 scale
        f_jump, sc_jump = h._step_causal_factor(1.0, 1.0, 5.62, 1.0, 10.1, 10.0)
        self.assertAlmostEqual(f_jump, 1.01, places=6)
        self.assertAlmostEqual(sc_jump, 1.01 / 5.62, places=6)

        # 3) 超出 0.5% 的中等偏差（+1.0% 偏差，旧 0.50..2.00 规则会漏放）现在必须被因果修复
        f_mid, _ = h._step_causal_factor(2.0, 2.0, 2.12, 1.0, 10.5, 10.0)  # m_vendor=1.06, m_raw=1.05
        self.assertAlmostEqual(f_mid, 2.10, places=6)

        # 4) sz.000002 类 -1.18% 负向漂移（m_vendor=0.9882 < 1 且 m_raw=1.0 >= 1）：拒绝负向步进
        f_drift, sc_drift = h._step_causal_factor(2.0, 2.0, 2.0 * 0.9882, 1.0, 10.0, 10.0)
        self.assertAlmostEqual(f_drift, 2.0, places=6)
        self.assertAlmostEqual(sc_drift, 2.0 / (2.0 * 0.9882), places=6)

        # 5) 微小 -0.2% 负向漂移（虽在 0.5% 幅度内，但 m_vendor < 0.999999 且 m_raw >= 0.999999）：同样必须拦截
        f_tiny, _ = h._step_causal_factor(1.5, 1.5, 1.5 * 0.998, 1.0, 10.0, 10.0)
        self.assertAlmostEqual(f_tiny, 1.5, places=6)

        # 6) 真实缩股（m_raw=0.5 < 0.999999 且 m_vendor=0.5 与之匹配）：不得误伤
        f_rev, sc_rev = h._step_causal_factor(1.0, 1.0, 0.5, 1.0, 5.0, 10.0)
        self.assertAlmostEqual(f_rev, 0.5, places=6)
        self.assertAlmostEqual(sc_rev, 1.0, places=6)

        # 7) 端到端 _read_prices 验证：经历 +462% 跳变与 -1.18% 漂移后，后续正常除权仍按 scale 连续步进
        days = ["2024-12-10", "2024-12-11", "2024-12-12", "2024-12-13"]

        class DriftJumpApi:
            def query_adjust_factor(self, code, start_date, end_date):
                return Result([
                    dict(code=code, dividOperateDate=days[1], backAdjustFactor="5.62"),
                    dict(code=code, dividOperateDate=days[2], backAdjustFactor=str(round(5.62 * 0.9882, 6))),
                    dict(code=code, dividOperateDate=days[3], backAdjustFactor=str(round(5.62 * 0.9882 * 1.05, 6))),
                ])

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                return Result([
                    quote(code, days[0], preclose="10"),
                    quote(code, days[1], preclose="10"),  # m_raw=1.0, 拦截 5.62 跳变 -> 保持 1.0
                    quote(code, days[2], preclose="10"),  # m_raw=1.0, 拦截 -1.18% 漂移 -> 保持 1.0
                    quote(code, days[3], preclose=str(round(10.0 / 1.05, 6))),  # 正常 1.05 除权 -> 连续推至 1.05
                ])

        rows = list(h._read_prices(DriftJumpApi(), "sz.302132", days[0], days[-1], set(days)))
        f_idx = h.COLUMNS.index("back_adjust_factor")
        factors = [r[f_idx] for r in rows]
        self.assertAlmostEqual(factors[0], 1.0, places=6)
        self.assertAlmostEqual(factors[1], 1.0, places=6)
        self.assertAlmostEqual(factors[2], 1.0, places=6)
        self.assertAlmostEqual(factors[3], 1.05, places=5)

    def test_etf_is_st_forced_zero_in_price_tuple_and_read_prices(self):
        """场内 ETF 代码（CORE_ETF_CODES 及 sh.51/sh.56/sh.58/sz.15 前缀）强制 is_st=0，普通股票保留 is_st=1。"""
        st_idx = h.COLUMNS.index("is_st")
        etf_codes = (*h.CORE_ETF_CODES, "sh.512480", "sh.560050", "sh.588000", "sz.159949")
        for code in etf_codes:
            raw = dict(quote(code, THU), isST="1")
            tup = h._price_tuple(raw, 1.0)
            self.assertIs(type(tup[st_idx]), int)
            self.assertEqual(tup[st_idx], 0, msg=f"{code} 的 is_st 必须强制为 0")

        # 普通股票 ST 标志必须保留为 1
        for stock_code in ("sh.600000", "sz.000001", "sz.300750", "sh.688981"):
            raw = dict(quote(stock_code, THU), isST="1")
            tup = h._price_tuple(raw, 1.0)
            self.assertEqual(tup[st_idx], 1)

        # 通过 _read_prices 端到端验证 ETF isST='1' 入库时也被强制清洗为 0
        class DirtyEtfApi:
            def query_adjust_factor(self, code, start_date, end_date):
                return Result([])

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                return Result([dict(quote(code, THU), isST="1"), dict(quote(code, FRI), isST="1")])

        rows = list(h._read_prices(DirtyEtfApi(), "sz.159915", THU, FRI, {THU, FRI}))
        self.assertEqual([r[st_idx] for r in rows], [0, 0])

    def test_enrich_research_upserts_core_etf_securities_when_absent(self):
        """enrich_research(..., etfs=True) 须补齐缺失的 6 只 CORE_ETF_CODES 证券元信息，且不覆盖已有记录。"""
        base = h.build_research(self.path, THU, FRI)
        # 预置一只已有完整 ipo_date 的 ETF，验证 ON CONFLICT DO NOTHING 不会覆盖已有记录
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO securities(code,name,ipo_date,out_date,security_type,status) VALUES(?,?,?,?,?,?)",
                ("sh.510300", "华泰柏瑞沪深300ETF", "2012-05-28", "", "5", "1"),
            )
            h._publish(db)

        cov = h.enrich_research(self.path, etfs=True, industries=False, financials=False)
        self.assertEqual(cov["core_etfs_ready"], 6)
        with closing(h.open_research(self.path)) as db:
            sec_map = {
                r["code"]: (r["name"], r["ipo_date"], r["security_type"], r["status"])
                for r in db.execute(
                    f"SELECT code,name,ipo_date,security_type,status FROM securities WHERE code IN ({','.join('?' for _ in h.CORE_ETF_CODES)})",
                    h.CORE_ETF_CODES,
                )
            }
        self.assertEqual(set(sec_map.keys()), set(h.CORE_ETF_CODES))
        # 已有记录保持原样
        self.assertEqual(sec_map["sh.510300"], ("华泰柏瑞沪深300ETF", "2012-05-28", "5", "1"))
        # 其余 5 只缺失 ETF 自动补齐 security_type='5', status='1' 与清晰简称
        for code in h.CORE_ETF_CODES:
            if code != "sh.510300":
                self.assertEqual(sec_map[code], (h.CORE_ETF_NAMES[code], "", "5", "1"))

        # 再次幂等运行不触发新请求且版本不变
        self.vendor.calls.clear()
        idem = h.enrich_research(self.path, etfs=True, industries=False, financials=False)
        self.assertEqual(idem["revision"], cov["revision"])
        self.assertEqual(self.vendor.calls, [])

        # 若 bars 已齐但 securities 中核心 ETF 被清空，enrich_research(etfs=True) 仍能无网补齐 securities
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                f"DELETE FROM securities WHERE code IN ({','.join('?' for _ in h.CORE_ETF_CODES)})",
                h.CORE_ETF_CODES,
            )
            h._publish(db)
        with patch.object(source, "_session", side_effect=AssertionError("仅补 securities 不应登录 BaoStock")):
            repaired = h.enrich_research(self.path, etfs=True, industries=False, financials=False)
        self.assertEqual(repaired["core_etfs_ready"], 6)
        with closing(h.open_research(self.path)) as db:
            cnt = db.execute(
                f"SELECT COUNT(*) FROM securities WHERE security_type='5' AND status='1' AND code IN ({','.join('?' for _ in h.CORE_ETF_CODES)})",
                h.CORE_ETF_CODES,
            ).fetchone()[0]
        self.assertEqual(cnt, 6)

class BaoStockGuardTests(unittest.TestCase):
    def test_baostock_cooldown_10001011_fail_fast_and_persists_timestamp(self):
        """BaoStock 返回 10001011 时须立即抛出 BaoStockCooldownError（非 DataUnavailable）、写入冷却文件并阻断后续会话。"""
        import json
        from unittest.mock import Mock

        self.assertTrue(issubclass(source.BaoStockCooldownError, RuntimeError))
        self.assertFalse(issubclass(source.BaoStockCooldownError, source.DataUnavailable))

        def _err_10001011():
            r = Result([])
            r.error_code = "10001011"
            r.error_msg = "IP blocked / rate limited"
            return r

        with tempfile.TemporaryDirectory() as tmp_home:
            home_path = Path(tmp_home)
            default_cd = home_path / ".guanshi" / "baostock-cooldown.json"
            custom_cd = home_path / "custom-cooldown.json"

            # 1) 查询命中 10001011：立即中止并持久化至默认 HOME 冷却文件
            sdk = Mock()
            sdk.login.return_value = Result([])
            sdk.query_trade_dates.return_value = _err_10001011()
            with (
                patch.object(source.Path, "home", return_value=home_path),
                patch.dict("sys.modules", baostock=sdk),
            ):
                with self.assertRaises(source.BaoStockCooldownError):
                    with source._session() as api:
                        api.query_trade_dates(start_date=THU, end_date=FRI)
                self.assertTrue(default_cd.is_file())
                saved = json.loads(default_cd.read_text(encoding="utf-8"))
                self.assertEqual(saved["error_code"], "10001011")
                self.assertGreater(saved["cooldown_until_epoch"], saved["triggered_at_epoch"])
                sdk.login.assert_called_once_with()
                sdk.logout.assert_called_once_with()

                # 2) 冷却期内再次进入 _session() 必须直接 fail-fast，不再调用 bs.login()
                sdk.login.reset_mock()
                with self.assertRaises(source.BaoStockCooldownError):
                    with source._session():
                        self.fail("冷却期内不应进入会话体")
                sdk.login.assert_not_called()

                # 3) 冷却过期后或 clear_cooldown 后恢复正常
                self.assertIsNone(source.get_cooldown_state(now=saved["cooldown_until_epoch"] + 1.0))
                source.clear_cooldown()
                self.assertFalse(default_cd.exists())

                # 4) 支持自定义 cooldown_path，且 login 返回 10001011 同样触发 fail-fast
                sdk.login.return_value = _err_10001011()
                with self.assertRaises(source.BaoStockCooldownError):
                    with source._session(cooldown_path=custom_cd, cooldown_seconds=60.0):
                        pass
                self.assertTrue(custom_cd.is_file())
                self.assertFalse(default_cd.exists())

    def test_baostock_serial_query_pacer_mock_zero_delay_and_real_module_default(self):
        """Mock 环境下串行节流器默认 0.0 秒零延迟；真实 baostock 模块默认 0.42 秒，并支持显式间隔控制。"""
        import types
        from unittest.mock import Mock

        # 1) Mock / 无 __file__ 桩模块 -> 默认 0.0 秒
        sdk_mock = Mock()
        sdk_mock.login.return_value = Result([])
        sdk_mock.query_trade_dates.return_value = Result([])
        self.assertEqual(source._resolve_min_interval(sdk_mock), 0.0)
        fake_no_file = types.ModuleType("baostock")
        self.assertEqual(source._resolve_min_interval(fake_no_file), 0.0)

        # 2) 含 __file__ 的真实 baostock 模块 -> 默认 0.42 秒
        real_like = types.ModuleType("baostock")
        real_like.__file__ = "/opt/venv/lib/python3.12/site-packages/baostock/__init__.py"
        self.assertAlmostEqual(source._resolve_min_interval(real_like), 0.42, places=6)

        # 3) _session() 在 Mock 下保持零延迟且不调用 time.sleep
        with (
            tempfile.TemporaryDirectory() as tmp_home,
            patch.object(source.Path, "home", return_value=Path(tmp_home)),
            patch.dict("sys.modules", baostock=sdk_mock),
            patch.object(source.time, "sleep") as sleep_mock,
        ):
            with source._session() as api:
                self.assertEqual(api.min_interval_sec, 0.0)
                api.query_trade_dates(start_date=THU, end_date=FRI)
                api.query_trade_dates(start_date=THU, end_date=FRI)
            sleep_mock.assert_not_called()

        # 4) 显式 min_interval_sec=0.5 精确控制串行查询间隔
        now_box = [100.0]
        sleeps: list[float] = []

        def fake_clock():
            return now_box[0]

        def fake_sleep(sec):
            sleeps.append(round(sec, 6))
            now_box[0] += sec

        paced = source._PacedBaoStock(
            sdk_mock,
            min_interval_sec=0.5,
            clock=fake_clock,
            sleeper=fake_sleep,
        )
        paced.query_trade_dates(start_date=THU, end_date=FRI)  # 首次查询不等待
        now_box[0] += 0.2  # 经过 0.2s -> 需补睡 0.3s
        paced.query_trade_dates(start_date=THU, end_date=FRI)
        now_box[0] += 0.8  # 经过 0.8s >= 0.5s -> 无需等待
        paced.query_trade_dates(start_date=THU, end_date=FRI)
        self.assertEqual(sleeps, [0.3])

        # 5) 非法参数校验
        for bad in (-0.1, True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                source._resolve_min_interval(sdk_mock, bad)

    def test_auto_backfill_drip_feeds_securities_and_progresses_stage1_to_stage2_and_cooldown_backoff(self):
        """验证后台低频影子库回填：securities 严格纳入 max_items 分批预算、在库期间零污染原 hs300、冷却自动退避、追平新交易日后 Stage1 -> Stage2 -> completed 原子演进。"""
        zz_keep = "sz.002001"
        zz_new = "sz.002003"
        stage2_start = "2024-12-09"

        class AutoBackfillVendor(Vendor):
            def __init__(self):
                super().__init__()
                self.basic_calls: list[str] = []

            def query_stock_basic(self, code):
                self.basic_calls.append(code)
                return Result([
                    dict(code=code, code_name=f"证券{code[-4:]}", ipoDate="2010-01-01", outDate="", type="1", status="1")
                ])

            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                self.calls.append((code, start_date, end_date))
                return Result([quote(code, day) for day in trading(start_date, end_date)])

            def query_daily_history_k_AStock(self, date):
                return Result([quote(A, date), quote(B, date), quote(zz_keep, date), quote(zz_new, date)])

            def query_adjust_factor(self, code, start_date, end_date):
                return Result([])

            def query_stock_industry(self, code=None, date=""):
                codes = [A, B, zz_keep, zz_new] if code is None else [code]
                return Result([
                    dict(updateDate="2020-01-02", code=c, code_name=c, industry="J66货币金融服务", industryClassification="证监会行业分类")
                    for c in codes
                ])

            def query_profit_data(self, code, year, quarter):
                stat_d = h._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=25)).isoformat()
                return Result([
                    dict(code=code, statDate=stat_d, pubDate=pub_d, roeAvg="0.12", gpMargin="0.35", npMargin="0.18", netProfit="1000000", MBRevenue="5000000")
                ])

            def query_growth_data(self, code, year, quarter):
                stat_d = h._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=25)).isoformat()
                return Result([
                    dict(code=code, statDate=stat_d, pubDate=pub_d, YOYNI="0.10", YOYPNI="0.11", YOYEPSBasic="0.09", YOYEquity="0.08")
                ])

            def query_cash_flow_data(self, code, year, quarter):
                stat_d = h._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=25)).isoformat()
                return Result([dict(code=code, statDate=stat_d, pubDate=pub_d, CFOToOR="0.22")])

            def query_balance_data(self, code, year, quarter):
                stat_d = h._quarter_end_iso(year, quarter)
                pub_d = (date.fromisoformat(stat_d) + timedelta(days=25)).isoformat()
                return Result([dict(code=code, statDate=stat_d, pubDate=pub_d, liabilityToAsset="0.45")])

        def zz_members(api, day, dates):
            if day < MON:
                return ({zz_keep: "中证保留"}, "2024-12-09")
            return ({zz_keep: "中证保留", zz_new: "中证新进"}, MON)

        v = AutoBackfillVendor()
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(source, "_session", side_effect=lambda **kw: nullcontext(v)),
            patch.object(source, "_members", side_effect=HistoryTests.members),
            patch.object(source, "_zz500_members", side_effect=zz_members),
            patch.object(h, "AUTO_BACKFILL_STAGE1_START", THU),
            patch.object(h, "AUTO_BACKFILL_STAGE2_START", stage2_start),
            patch.object(h, "_AUTO_BACKFILL_STAGE2_DONE_FLOOR", "2024-12-10"),
        ):
            live_db = Path(tmp_dir) / "live_research.sqlite3"
            state_dir = Path(tmp_dir) / "state"
            # 初始线上为 300-only 研究库（截止 FRI，无 zz500）
            init_cov = h.build_research(live_db, THU, FRI, universe="hs300")
            self.assertEqual(init_cov["status"], "ready")
            self.assertFalse(init_cov["has_zz500"])
            orig_rev = init_cov["revision"]

            # 1) 冷却保护激活时：0 次 BaoStock 调用，直接写入 cooldown_backoff
            v.calls.clear()
            v.basic_calls.clear()
            source._record_cooldown("test rate limit", cooldown_path=state_dir / "baostock-cooldown.json", cooldown_seconds=600.0)
            cd_res = h.step_auto_backfill(live_db, anchor_day=FRI, state_dir=state_dir, build_batch_size=2)
            self.assertEqual(cd_res["action"], "cooldown_backoff")
            self.assertTrue(h.get_auto_backfill_status(state_dir=state_dir)["baostock_in_cooldown"])
            self.assertEqual(v.calls, [])
            source.clear_cooldown(cooldown_path=state_dir / "baostock-cooldown.json")

            # 2) Stage 1 先以 FRI 构建完成财报，随后收盘日推进到 MON，验证 extend_catchup -> 新调入股补齐财报 -> published
            stage1_actions: list[str] = []
            max_basic_per_step = 0
            cur_anchor = FRI
            for _ in range(35):
                v.basic_calls.clear()
                res = h.step_auto_backfill(
                    live_db,
                    anchor_day=cur_anchor,
                    state_dir=state_dir,
                    build_batch_size=2,
                    industry_batch_size=2,
                    financial_baostock_batch_size=1,
                )
                stage1_actions.append(res["action"])
                max_basic_per_step = max(max_basic_per_step, len(v.basic_calls))
                # 当 FRI 的财报全部补完（pending_financials == 0）后，模拟新收盘日 MON 到来，触发真实追平分支
                if res["action"] == "enrich_financials" and res.get("pending_financials") == 0 and cur_anchor == FRI:
                    cur_anchor = MON
                if res["action"] != "published":
                    cur_live = h._inspect_target_coverage(live_db)
                    self.assertEqual(cur_live["revision"], orig_rev)
                    self.assertFalse(cur_live["has_zz500"])
                else:
                    break
            self.assertEqual(stage1_actions[-1], "published")
            self.assertIn("build_step", stage1_actions)
            self.assertIn("hygiene_repaired", stage1_actions)
            self.assertIn("enrich_industries", stage1_actions)
            self.assertIn("enrich_financials", stage1_actions)
            self.assertIn("extend_catchup", stage1_actions)
            self.assertLessEqual(max_basic_per_step, 2)
            self.assertFalse((state_dir / "staging_csi800_3y.sqlite3").exists())

            after_s1 = h._inspect_target_coverage(live_db)
            self.assertEqual((after_s1["status"], after_s1["start"], after_s1["end"]), ("ready", THU, MON))
            self.assertTrue(after_s1["has_zz500"])
            self.assertEqual(after_s1["core_etfs_ready"], 6)
            # MON 新调入的 B 与 zz_new 均已在追平后补齐季报与行业，合计 4 只个股全部具备财报
            self.assertEqual(after_s1["industry_symbols"], 4)
            self.assertEqual(after_s1["financial_symbols"], 4)
            s1_rev = after_s1["revision"]

            # 验证真实 MarketFeed 在 research 库就绪后读取 PIT 基本面回退（无 NameError: closing）及缓存失效
            import market_feed
            mf = market_feed.MarketFeed(
                http_get=lambda url, timeout=5.0: (_ for _ in ()).throw(market_feed.MarketDataError("offline")),
                enable_datacenter_funda=True,
                research_fallback_target=live_db,
            )
            funda_res = mf.batch_fundamentals([A, zz_new])
            self.assertIn(A, funda_res)
            self.assertIn(zz_new, funda_res)
            self.assertAlmostEqual(funda_res[zz_new]["cfo_to_or"], 22.0, places=3)
            mf.invalidate_research_caches()

            # 3) 继续触发自动进入 Stage 2（更长历史区间 stage2_start..MON），全部封口后原子升级上线
            stage2_actions: list[str] = []
            for _ in range(35):
                res2 = h.step_auto_backfill(
                    live_db,
                    anchor_day=MON,
                    state_dir=state_dir,
                    build_batch_size=3,
                    industry_batch_size=3,
                    financial_baostock_batch_size=2,
                )
                stage2_actions.append(res2["action"])
                if res2["action"] != "published":
                    self.assertEqual(h._inspect_target_coverage(live_db)["revision"], s1_rev)
                else:
                    break
            self.assertEqual(stage2_actions[-1], "published")
            self.assertFalse((state_dir / "staging_csi800_10y.sqlite3").exists())

            after_s2 = h._inspect_target_coverage(live_db)
            self.assertEqual((after_s2["status"], after_s2["start"], after_s2["end"]), ("ready", stage2_start, MON))
            self.assertTrue(after_s2["has_zz500"])
            self.assertNotEqual(after_s2["revision"], s1_rev)

            # 4) Stage 2 完成后再次调度立即进入 O(1) noop_completed，不再发起任何上游请求
            v.calls.clear()
            v.basic_calls.clear()
            done_res = h.step_auto_backfill(live_db, anchor_day=MON, state_dir=state_dir)
            self.assertEqual((done_res["stage"], done_res["action"]), ("completed", "noop_completed"))
            self.assertEqual((v.calls, v.basic_calls), ([], []))

            # 5) 保护非研究 SQLite 文件不被影子发布覆盖，以及未结算日全市场空表立即中止不触发百次 query_stock_basic
            foreign_db = Path(tmp_dir) / "foreign.sqlite3"
            with closing(sqlite3.connect(foreign_db)) as fdb:
                fdb.execute("CREATE TABLE personal_notes(id INTEGER PRIMARY KEY, note TEXT)")
                fdb.execute("INSERT INTO personal_notes VALUES(1, 'keep')")
                fdb.commit()
            with self.assertRaisesRegex(ValueError, "独立的研究库"):
                h._publish_staging_to_target(live_db, foreign_db, total_stocks=4)
            with closing(sqlite3.connect(foreign_db)) as fdb:
                self.assertEqual(fdb.execute("SELECT COUNT(*) FROM personal_notes").fetchone()[0], 1)

            v.basic_calls.clear()
            big_pool = {f"sh.60{i:04d}": f"样本{i}" for i in range(1, 40)}
            unsettled_db = Path(tmp_dir) / "unsettled.sqlite3"
            with patch.object(source, "_members", return_value=(big_pool, "2024-12-09")):
                h.build_research(unsettled_db, THU, FRI, universe="hs300")
                v.basic_calls.clear()
                with patch.object(v, "query_daily_history_k_AStock", return_value=Result([])):
                    with self.assertRaisesRegex(source.DataUnavailable, "全市场日线尚未就绪"):
                        h.extend_research(unsettled_db, MON)
                self.assertEqual(v.basic_calls, [])

    def test_enrichment_progress_never_faked_on_catchup_and_discovers_late_filings(self):
        """08: 日线连续短追平不得虚增行业/财报 through_date；只有真实查询提交后才推进，失败时完整回滚。"""
        with tempfile.TemporaryDirectory() as tmp_d:
            p = Path(tmp_d) / "catchup_pit.sqlite3"
            with closing(sqlite3.connect(p)) as con:
                h._setup(con)
                code = "sh.600519"
                con.execute("INSERT INTO span VALUES('2026-10-01', '2026-10-30', '2026-10-01')")
                con.execute("INSERT INTO build_state(id, status, revision) VALUES(1, 'ready', 'rev-0')")
                con.execute("INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES(?, '贵州茅台', '2001-08-27', '', '1', '1')", (code,))
                for d_cal in ("2026-10-20", "2026-10-29", "2026-10-30", "2026-11-10"):
                    con.execute("INSERT INTO calendar(date) VALUES(?)", (d_cal,))
                for c_etf, nm_etf in h.CORE_ETF_NAMES.items():
                    con.execute("INSERT INTO securities(code, name, ipo_date, out_date, security_type, status) VALUES(?, ?, '', '', '5', '1')", (c_etf, nm_etf))
                    con.execute("INSERT INTO symbols(code, done) VALUES(?, 1)", (c_etf,))
                    con.execute("INSERT INTO bars(date, code, open, high, low, close, previous_close, adjusted_close, back_adjust_factor, amount, volume, turnover, tradable, is_st) VALUES('2026-10-20', ?, 4, 4, 4, 4, 4, 4, 1, 1000, 100, 1, 1, 0)", (c_etf,))
                con.execute("INSERT INTO symbols(code, done) VALUES(?, 1)", (code,))
                con.execute("INSERT INTO bars(date, code, open, high, low, close, previous_close, adjusted_close, back_adjust_factor, amount, volume, turnover, tradable, is_st) VALUES('2026-10-30', ?, 1500, 1510, 1490, 1505, 1500, 1505, 1, 100000, 100, 0.5, 1, 0)", (code,))
                for sc in ("industry", "financials", h.EASTMONEY_FINANCIAL_SCOPE):
                    con.execute("INSERT INTO enrichment_state VALUES(?, ?, '2026-10-20', '2026-10-20T20:00:00')", (code, sc))
                con.execute("INSERT INTO financials(code, stat_date, pub_date, roe_ytd_pct) VALUES(?, '2026-06-30', '2026-08-26', 15.2)", (code,))
                con.execute("INSERT INTO industries VALUES(?, '2026-01-05', '白酒', '证监会', 'BaoStock')", (code,))
                con.commit()

            # 连续两次短追平：_advance_existing_enrichment_through 不得虚增 through_date
            for old_d, new_d in (("2026-10-20", "2026-10-30"), ("2026-10-30", "2026-11-10")):
                self.assertEqual(h._staging_enrichment_gaps(p, new_d), (1, 1, 1))
                h._advance_existing_enrichment_through(p, old_d, new_d)
                self.assertEqual(h._staging_enrichment_gaps(p, new_d), (1, 1, 1))

            # 上游采集抛异常时：事务回滚，through_date 保持在 2026-10-20
            with patch.object(source, "_session") as mock_sess:
                mock_sess.return_value.__enter__.side_effect = source.DataUnavailable("timeout")
                with self.assertRaises(source.DataUnavailable):
                    h.enrich_research(p, etfs=False, industries=True, financials=True, financial_source="baostock")
            self.assertEqual(h._staging_enrichment_gaps(p, "2026-10-30"), (1, 1, 1))

            # 真实执行增量查询后：10-29 新披露三季报与行业变更均被发现入库，且水位推进至 2026-10-30
            fake_q3 = [{
                col: (
                    code if col == "code" else
                    "2026-09-30" if col == "stat_date" else
                    "2026-10-29" if col == "pub_date" else
                    22.6 if col == "roe_ytd_pct" else None
                )
                for col in h.FINANCIAL_COLUMNS
            }]
            with patch.object(source, "_session") as mock_sess, \
                 patch.object(h, "_collect_industry_transitions", return_value=[(code, "2026-10-29", "食品饮料", "申万", "stub")]), \
                 patch.object(source, "fetch_quarter_financials", side_effect=lambda _api, _c, y, q: list(fake_q3) if (y, q) == (2026, 3) else []):
                mock_sess.return_value.__enter__.return_value = object()
                mock_sess.return_value.__exit__.return_value = False
                h.enrich_research(p, etfs=False, industries=True, financials=True, financial_source="baostock")

            self.assertEqual(h._staging_enrichment_gaps(p, "2026-10-30"), (1, 0, 0))
            with closing(sqlite3.connect(p)) as con:
                max_pub = con.execute("SELECT MAX(pub_date) FROM financials WHERE code=?", (code,)).fetchone()[0]
                latest_ind = con.execute("SELECT industry FROM industries WHERE code=? ORDER BY effective_date DESC LIMIT 1", (code,)).fetchone()[0]
            self.assertEqual(max_pub, "2026-10-29")
            self.assertEqual(latest_ind, "食品饮料")
