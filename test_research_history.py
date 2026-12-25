from contextlib import closing, nullcontext
from datetime import date, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import provider_baostock as source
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


def quote(code, day):
    return dict(code=code, date=day, open="10", high="11", low="9", close="10",
                preclose="9.5", volume="1200", tradestatus="1", isST="0", adjustflag="3",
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
        return Result([quote(code, day) for day in trading(start_date, end_date)
                       if not (code == B and day == THU)])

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
        # 复现 P1-6：增量遇到前收断层时实时复核后复权因子并留痕；供应商修订历史因子后回查更新并刷新 revision。
        base = h.build_research(self.path, THU, FRI)
        ext = h.extend_research(self.path, MON)
        with closing(h.open_research(self.path)) as db:
            cov = h.coverage(db)
            self.assertTrue(any(n["kind"] == "preclose_discontinuity_recheck" for n in cov["revision_notes"]))
        # 模拟供应商事后将 FRI 的后复权因子由 1.2 修订为 1.35，reconcile_recent_factors 须留痕并刷新版本。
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
        # 复现 P1-6：旧除权日（早于 lookback_days 窗口左边界）的因子被供应商上修 10% 时，须对该股全史重算，左边界绝不产生伪 +10% 单日收益。
        p = Path(self.tmp) / "reconcile_full.db"
        start_d, end_d = "2024-12-09", "2024-12-20"
        old_div_day = "2024-12-10"
        factor_val = {"v": "1.2"}

        class FullHistVendor(Vendor):
            def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
                rows = []
                px = 10.0
                for day in trading(start_date, end_date):
                    px = round(px * 1.00287, 4)
                    q = quote(code, day)
                    q.update(open=str(px), high=str(px), low=str(px), close=str(px), preclose=str(px))
                    rows.append(q)
                return Result(rows)

            def query_adjust_factor(self, code, start_date, end_date):
                if code == A and start_date <= old_div_day <= end_date:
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

            # 供应商将远早于 lookback_days=2（窗口 12-19..12-20）的 12-10 复权因子上调 10%（1.2 -> 1.32）。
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
