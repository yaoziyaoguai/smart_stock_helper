"""离线验证本机观察、去重、证据隔离及同信号前瞻结算。"""
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import guanshi
import hithink_daily as daily
import hithink_observation as obs
import hithink_study as study
from test_hithink_observation import NOW, fake_source, quotes, ms, th
from test_workbench_v2 import FakeMarketFeed
from test_workday_experiment import seed_open, seed_signals
import workbench_v2 as w


def source(path, params, stamp):
    day = str(stamp.date())
    if path == "news/notice/list":
        return {"items": [dict(title="样本公告 "+day, date=day,
                               pc_url="https://news.10jqka.com.cn/field/sn/"+day.replace("-", "")+"/123456.shtml")]}
    if path == "a-share-index/prices/snapshot":
        return dict(timestamp=ms(day+"T15:00:02"), item=[
            dict(thscode=c, last_price=500, price_change_ratio_pct=1) for c in params["thscodes"].split(",")])
    data = fake_source(path, params, stamp)
    for r in data["item"]:
        if "index_list" in r:
            r["index_list"][0].update(name="白酒", thscode="881273.TI")
        if "valuations" in path:
            r.update(pe_ttm=22, name="样本"+r["thscode"][:6])
        if "financials" in path:
            for entry in r["item"]:
                entry.update(accounts_receivable=42, net_profit=27, act_cash_flow_net=0 if
                             r["thscode"] in ("600519.SH", "688256.SH") else 25)
    return data


def observe(directory, stamp=NOW, follow=("600519.SH",), request=None, retry=False):
    return daily.update(directory, request or (lambda p, q: source(p, q, stamp)), follow,
                        clock=lambda:stamp, reference=lambda c:quotes(c, stamp), retry=retry)


class DailyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = daily.LocalResearch(self.root / "private")
        self.path = self.root / "test.sqlite3"
        guanshi.initialize(self.path)
        self.db = self.enterContext(closing(guanshi.connect(self.path)))
        self.feed = FakeMarketFeed(NOW, str(NOW.date()))
        w.ensure_v2_schema(self.db, feed=self.feed)

    def brief(self, stamp=NOW):
        return self.app.brief(self.db, lambda: stamp)

    def test_defaults_read_only_and_local_boundary(self):
        self.assertIsNone(self.brief()["report"])
        self.assertFalse(self.app.path.exists())
        for host, origin in [("0.0.0.0", None), ("127.0.0.1","https://host")]:
            with self.assertRaises(ValueError):
                self.app.check_server(self.path, host, origin, False)
        with self.assertRaises(ValueError):
            self.app.check_server("postgresql://localhost/db", "localhost", None, False)
        with self.assertRaises(ValueError):
            daily.LocalResearch(self.root, request=Mock()).check_server(self.path,"127.0.0.1",None,False)
        with self.assertRaises(ValueError):
            daily.LocalResearch(self.path.parent).check_server(self.root/obs.FILENAME,"127.0.0.1",None,True)
        self.assertFalse(self.app.path.exists())

    def test_version_and_same_day_idempotence_and_recovery(self):
        seen = []
        def check(p,q):
            seen.append(p)
            return source(p,q,NOW)
        self.assertTrue(observe(self.app.directory, request=check, follow=("600519.SH","600000.SH")))
        self.assertEqual(len(seen), 16+7+1+2)
        before = self.app.path.read_bytes()
        self.assertFalse(observe(self.app.directory, request=check, retry=True))
        self.assertEqual(before, self.app.path.read_bytes())
        self.assertEqual(len(seen),26)
        info = self.brief()
        self.assertEqual(len(info["quality"]),31)
        self.assertEqual(info["state"]["status"],"ready")
        self.assertEqual(info["notices"][0]["status"],"baseline")
        self.assertIsNone(self.brief(NOW-timedelta(minutes=1))["report"])
        from test_hithink_observation import collect
        obs.save(self.app.directory,collect(),retry=True)
        self.assertEqual(self.brief()["state"]["status"],"older")
        self.assertIsNone(self.brief()["notices"])
        self.assertTrue(observe(self.app.directory, request=check, retry=True))
        latest = self.brief()
        self.assertEqual(latest["version"],2)
        self.assertEqual(latest["notices"][0]["status"],"baseline")

    def test_notices_compare_with_last_success_do_not_bridge_missing_session_for_returns(self):
        for i in (0,1,2,5,6):
            stamp = NOW + timedelta(days=i)
            def fetch(p,q):
                if i == 1 and "notice" in p:
                    raise th.SourceError("请求失败或超时")
                return source(p,q,stamp)
            observe(self.app.directory,stamp,request=fetch)
            info = self.brief(stamp)
            if i == 1:
                self.assertEqual((info["state"]["status"],info["notices"][0]["status"]),("partial","failed"))
                with self.assertRaises(th.StopCollection):
                    observe(self.app.directory,stamp,request=Mock(side_effect=th.StopCollection("限流")),retry=True)
                previous = self.brief(stamp)
                self.assertEqual(previous["state"]["status"],"failed")
                self.assertEqual(previous["sectors"],info["sectors"])
                self.assertTrue(observe(self.app.directory,stamp,request=fetch,retry=True))
            if i == 2:
                self.assertEqual(info["notices"][0]["previous_at"],"2026-12-16 18:00:00")
                self.assertEqual(len(info["notices"][0]["additions"]),1)
        self.assertEqual(info["sectors"][0]["five"],5.101)
        self.assertIsNone(info["sectors"][0]["twenty"])
        stamp += timedelta(days=2)
        observe(self.app.directory,stamp)
        self.assertIsNone(self.brief(stamp)["sectors"][0]["five"])

    def test_reuse_legacy_verified_sample_and_missing_timestamp(self):
        from test_hithink_observation import collect
        sample = collect()
        for r in sample["rows"]:
            r["verification"].pop("snapshot_state")
        sample["rows"][1]["quotes"]["timestamp"] = "2026-12-16 14:50:00"
        with closing(obs._open(self.app.path)) as cache, cache:
            cache.execute("INSERT INTO observations VALUES(?,?,?,?,?,?)",("2026-12-16",1,sample["observed_at"],
                          json.dumps(sample["calendar"]),"{}",json.dumps(sample["rows"])))
        request = Mock(side_effect=lambda p,q: source(p,q,NOW))
        observe(self.app.directory,request=request)
        self.assertEqual(request.call_count,2)
        rows = self.brief()["report"]["rows"]
        self.assertEqual([r["verification"]["snapshot_state"] for r in rows[:2]],["same","missing"])

    def test_permission_stops_and_waits_for_explicit_retry(self):
        request = Mock(side_effect=th.StopCollection("触发同花顺限流"))
        with self.assertRaises(th.StopCollection):
            observe(self.app.directory,request=request)
        self.assertFalse(observe(self.app.directory,request=request))
        self.assertEqual(request.call_count,1)
        self.assertEqual(self.brief()["state"]["status"],"failed")
        self.assertTrue(observe(self.app.directory,retry=True))
        self.assertTrue(daily._reserve(self.app.directory, "2026-12-17 17:00:00",False))
        with self.assertRaises(ValueError):
            daily._reserve(self.app.directory, "2026-12-17 17:29:59",True)

    def test_secondary_screen_quality_and_unknowns(self):
        observe(self.app.directory)
        report = self.brief()["report"]
        rows = report["rows"]
        def decide():
            return study.quality(report)[1]
        self.assertEqual(study.quality(report)[0]["status"],"watch")
        self.assertEqual(decide()["status"],"pass")
        r = rows[1]
        r["valuations"]["pe_ttm"] = 34
        self.assertEqual(decide()["status"],"watch")
        r["valuations"]["pe_ttm"] = 20
        r["years"][0]["accounts_receivable"] = 60
        self.assertEqual(decide()["status"],"watch")
        r["years"][0]["accounts_receivable"] = None
        self.assertEqual(decide()["status"],"unknown")
        r["years"][0]["accounts_receivable"] = 0
        self.assertEqual(decide()["gap"],-100)
        r["years"][1]["accounts_receivable"] = 0
        self.assertTrue(decide()["both_zero"])
        self.assertNotIn("gap",decide())
        self.assertEqual(decide()["status"],"pass")
        r["years"][0]["net_profit"] = None
        self.assertEqual(decide()["status"],"unknown")
        r["years"][0]["net_profit"] = 1
        r["industry"]["name"] = "银行"
        self.assertEqual(decide()["status"],"unknown")
        r["industry"]["name"] = "白酒"
        r["years"][0]["dates"][1] = "2026-12-17"
        self.assertEqual(decide()["status"],"unknown")
        r["years"][0]["dates"][1] = "2026-12-15"
        r["valuations"]["timestamp"] = "2026-12-16 14:59:59"
        self.assertEqual(decide()["status"],"unknown")

    def test_paired_study_only_commits_today_and_matches_ledger_fees(self):
        observe(self.app.directory)
        code = "sh.688256"
        prices = {code:42,"sh.688002":15}
        when = "2026-12-16 20:45:00"
        with self.db:
            seed_signals(self.db,when[:10],prices)
            seed_open(self.db,"2026-12-15",{},mode="backfill")
        self.assertFalse(self.app.capture(self.path,when))
        with self.db:
            seed_open(self.db,when[:10],{})
        self.assertFalse(self.app.capture(self.path,"2026-12-16 20:29:59"))
        self.assertFalse(self.app.capture(self.path,"2026-12-17 21:00:00"))
        self.assertTrue(self.app.capture(self.path,when))
        before = self.app.path.read_bytes()
        self.assertTrue(self.app.capture(self.path,"2026-12-16 21:00:00"))
        self.assertEqual(self.app.path.read_bytes(),before)
        self.assertEqual(self.brief()["forward"]["rows"],[])
        initial = self.brief(NOW+timedelta(hours=3))["forward"]["rows"][0]
        self.assertEqual([q["decision"] for q in initial["candidates"]],["watch","unknown"])
        self.assertEqual(initial["status"],"pending")
        with self.db:
            for i in (17,18,21,22,23,24):
                day = f"2026-12-{i}"
                seed_open(self.db,day, {code:(43 if i==24 else 42,{}),"sh.688002":(15,{}),"sh.510300":(4,{})})
        end = NOW + timedelta(days=8)
        pair = self.brief(end)["forward"]
        self.assertEqual((pair["counted"],pair["comparable"]),(1,1))
        row = pair["rows"][0]
        a,b = row["trades"]
        self.assertEqual(a[1]["net_pnl_fen"],b[0]["net_pnl_fen"])
        qty = a[0]["quantity"]
        fees = sum(round(w.ledger_fee(code, side, price*qty, date)*100)
                   for side,price,date in [("buy",42,"2026-12-17"),("sell",43,"2026-12-24")])
        self.assertEqual(row["delta_fen"],fees-qty*100)
        # 另一条路径用真实回填归档，不能覆盖已封存样本。
        path = self.root / "gap.sqlite3"
        guanshi.initialize(path)
        with closing(guanshi.connect(path)) as other, other:
            for i in (17,18,21,22,23,24):
                seed_open(other,f"2026-12-{i}", {code:(42,{}),"sh.688002":(15,{}),"sh.510300":(4,{})},
                          mode="backfill" if i==21 else "forward")
            missing = self.app.brief(other,lambda:end)["forward"]
            self.assertEqual(missing["counted"],0)
            self.assertIsNone(missing["rows"][0]["delta_fen"])

    def test_account_pending_cash_only_read_not_match(self):
        observe(self.app.directory)
        with self.db:
            self.db.execute("""INSERT INTO v2_positions(code,name,quantity,locked_date,avg_cost,last_price,
                last_price_date,updated_at) VALUES('sh.600519','样本',100,'2026-12-16',35,42,'2026-12-16','2026-12-16')""")
            self.db.execute("""INSERT INTO v2_orders(code,name,side,order_type,limit_price,quantity,frozen_cash,
                status,submitted_at,submitted_trade_date)
                VALUES('sh.600519','样本','buy','limit',41,100,4105.04,'pending','2026-12-16 16:00:00','2026-12-16')""")
            self.db.execute("UPDATE v2_account SET cash=995894.96")
        self.db.execute("PRAGMA query_only=ON")
        before = self.db.total_changes
        with patch("market_feed.default_feed", side_effect=AssertionError("不应请求行情")):
            a = self.brief()["account"]
            self.assertEqual(a["summary"]["available_cash"],995894.96)
            self.assertEqual(a["summary"]["total_assets"],1004200)
            self.assertEqual(self.db.execute("SELECT status FROM v2_orders").fetchone()[0],"pending")
            self.assertFalse(a["summary"]["valuation_degraded"])
            self.assertTrue(self.brief(NOW+timedelta(days=1))["account"]["summary"]["valuation_degraded"])
        self.assertEqual(self.db.total_changes,before)

    def test_intraday_marks_do_not_mix_with_yesterday_or_trigger_quote_refresh(self):
        observe(self.app.directory)
        stamp = (NOW+timedelta(days=1)).replace(hour=10)
        with self.db:
            for code in ("sh.600519","sh.600036"):
                self.db.execute("""INSERT INTO v2_positions(code,name,quantity,locked_date,avg_cost,last_price,
                    last_price_date,updated_at) VALUES(?,?,100,'2026-12-16',35,42,'2026-12-16','2026-12-16')""",
                    (code,"样本"))
        with patch("market_feed.default_feed",side_effect=AssertionError("不应请求行情")):
            old = self.brief(stamp)["account"]["summary"]
            self.assertEqual(old["valuation_day"],"2026-12-16")
            self.assertFalse(old["intraday_book"])
            with self.db:
                self.db.execute("""UPDATE v2_positions SET last_price=45,last_price_date='2026-12-17'
                                   WHERE code='sh.600519'""")
            mixed = self.brief(stamp)["account"]
            self.assertTrue(mixed["summary"]["valuation_degraded"])
            self.assertEqual({p["valuation_status"] for p in mixed["positions"]},{"stale","book"})
            with self.db:
                self.db.execute("UPDATE v2_positions SET last_price_date='2026-12-17'")
            before = self.db.total_changes
            current = self.brief(stamp)["account"]["summary"]
            self.assertEqual(current["valuation_day"],"2026-12-17")
            self.assertTrue(current["intraday_book"])
            self.assertFalse(current["valuation_degraded"])
            self.assertEqual(self.db.total_changes,before)
            self.assertTrue(self.brief(stamp.replace(hour=17))["account"]["summary"]["valuation_degraded"])

    def test_weekend_valuation_allows_last_close_and_etf_book_not_missing_days(self):
        friday = NOW+timedelta(days=2)
        observe(self.app.directory,friday)
        for code,price in [("sh.600519",42.01),("sh.510300",3.513)]:
            self.db.execute("""INSERT INTO v2_positions(code,name,quantity,locked_date,avg_cost,last_price,
                last_price_date,updated_at) VALUES(?, ?,100,'2026-12-18',35,?,'2026-12-18','2026-12-18')""",
                (code,code,price))
        sat = self.brief(friday+timedelta(days=1))["account"]
        self.assertEqual([p["valuation_status"] for p in sat["positions"]],["matched","book"])
        self.assertFalse(sat["summary"]["valuation_degraded"])
        self.assertTrue(self.brief(friday+timedelta(days=3))["account"]["summary"]["valuation_degraded"])

    def test_original_risk_and_ineligible_slots_excluded_from_both_sides(self):
        observe(self.app.directory)
        with self.db:
            seed_signals(self.db, "2026-12-16", {"sh.688256":42, "sh.688002":15})
            self.db.execute("UPDATE v2_candidate_snapshots SET rating='neutral' WHERE code='sh.688256'")
            self.db.execute("""UPDATE v2_candidate_snapshots SET risk_flags_json='["事件风险"]'
                               WHERE code='sh.688002'""")
            seed_open(self.db, "2026-12-16", {})
        self.assertTrue(self.app.capture(self.path,"2026-12-16 20:31:00"))
        result = self.brief(NOW + timedelta(hours=3))["forward"]
        self.assertEqual((result["counted"],result["rows"][0]["status"]),(0,"no_signal"))
        self.assertEqual(len(result["rows"][0]["omitted"]),2)

    def test_auto_runs_at_most_once_each_day_and_rechecks_for_evening_signal(self):
        self.app.request = Mock()
        times = [NOW.replace(hour=h,minute=m) for h,m in [(17,14),(17,15),(17,16),(20,30),(20,31),(20,32)]]
        stop = Mock()
        stop.is_set.side_effect = lambda:not times
        with closing(obs._open(self.app.path)), patch("hithink_daily.update") as update, \
                patch.object(self.app,"capture",side_effect=[False,True]) as capture:
            self.app.scheduled(self.path,stop,clock=lambda:times.pop(0))
        update.assert_called_once()
        self.assertEqual([args.args[1] for args in capture.call_args_list],
                         ["2026-12-16 20:30:00","2026-12-16 20:31:00"])

    def test_http_brief_cache_is_only_advertised_to_local_owner(self):
        import auth_service
        import secrets
        from test_postgres_auth import _http, _start_test_server, _cookie_pair
        password = secrets.token_hex(24)
        auth_service.ensure_admin_user(self.db,email="one@example.com",display_name="甲",password=password)
        auth_service.register_user(self.db,email="two@example.com",display_name="乙",password=password,
                                   invite_code=auth_service.get_auth_settings(self.db)["invite_code"])
        observe(self.app.directory)
        self.enterContext(patch("market_feed.default_feed",return_value=self.feed))
        from functools import partial
        self.enterContext(patch.object(self.app,"brief",partial(self.app.brief,clock=lambda:NOW)))
        port,stop = _start_test_server(self.path,hithink=self.app)
        self.addCleanup(stop)
        route = "/api/v2/hithink/brief"
        self.assertEqual(_http(port,"GET",route)[0],401)
        for user in ("one","two"):
            code,_,cookies,_ = _http(port,"POST","/api/auth/login",body={
                "email":user+"@example.com","password":password})
            self.assertEqual(code,200)
            headers = {"Cookie":_cookie_pair(cookies)}
            session = _http(port,"GET","/api/auth/session",headers=headers)[3]
            self.assertEqual(bool(session.get("hithink_local")),user=="one")
            status,meta,_,result = _http(port,"GET",route,headers=headers)
            self.assertEqual(status,200 if user=="one" else 404)
            self.assertIn("no-store",meta["cache-control"])
            if user=="one":
                self.assertEqual(result["owner"],session["user"]["id"])
                self.assertEqual(len(result["report"]["rows"]),30)
            else:
                self.assertNotIn("report",result)

    def test_full_twenty_session_window_and_untrusted_sector_batches(self):
        stamp = NOW
        for _ in range(20):
            observe(self.app.directory,stamp,follow=())
            last = stamp
            stamp += timedelta(days=1)
            while stamp.weekday() >= 5:
                stamp += timedelta(days=1)
        data = self.brief(last)
        self.assertEqual(data["sectors"][0]["twenty"],22.019)
        rows = data["report"]["rows"]
        for bad in [dict(timestamp=ms("2026-12-16T14:59:59"),item=[]),
                    dict(timestamp=ms("2026-12-16T15:05:00"),item=[dict(thscode="000000.TI")])]:
            with self.assertRaises(th.SourceError):
                daily._sectors(lambda p,q:bad,rows,"2026-12-16",lambda:NOW)

    def test_repeated_failure_status_is_not_reported_as_zero_notices(self):
        from contextlib import redirect_stdout
        from io import StringIO
        failure = Mock(side_effect=th.StopCollection("限流"))
        with self.assertRaises(th.StopCollection):
            observe(self.app.directory,request=failure)
        output = StringIO()
        with patch.object(th, "local_client", return_value=failure), patch.object(daily,"now",return_value=NOW), \
                redirect_stdout(output):
            self.assertEqual(daily.run(self.app.directory,None,False),2)
        self.assertIn("关注公告 未核对",output.getvalue())
        self.assertEqual(failure.call_count,1)

    def test_unexpected_exception_marks_failed_and_keeps_scheduler_alive(self):
        import xlrd.compdoc
        boom = Mock(side_effect=xlrd.compdoc.CompDocError("截断文件"))
        with self.assertRaises(xlrd.compdoc.CompDocError):
            observe(self.app.directory, request=boom)
        self.assertEqual(self.brief()["state"]["status"], "failed")

        self.app.request = Mock()
        times = [NOW.replace(hour=17, minute=15), NOW.replace(hour=20, minute=30)]
        stop = Mock()
        stop.is_set.side_effect = lambda: not times
        with closing(obs._open(self.app.path)), \
                patch("hithink_daily.update", side_effect=xlrd.compdoc.CompDocError("截断文件")) as upd, \
                patch.object(self.app, "capture", return_value=True) as cap:
            self.app.scheduled(self.path, stop, clock=lambda: times.pop(0))
        upd.assert_called_once()
        cap.assert_called_once()

    def test_rollback_removes_newly_created_html_report_for_clean_retry(self):
        orig_finish = daily.store.Meter.finish
        calls = [0]

        def fail_once(meter_self, stamp, status, note, *args, **kwargs):
            calls[0] += 1
            if calls[0] == 1 and status in ("ready", "partial"):
                raise sqlite3.OperationalError("模拟提交前失败")
            return orig_finish(meter_self, stamp, status, note, *args, **kwargs)

        # 首轮写入 pending retry 时事务回滚，不能遗留孤儿 HTML 阻塞下次重试。
        self.assertTrue(observe(self.app.directory, follow=()))
        first_html = self.app.directory / "guanshi-2026-12-16-v1.html"
        self.assertTrue(first_html.is_file())
        second_html = self.app.directory / "guanshi-2026-12-16-v2.html"
        with closing(obs._checked(self.app.path, "rw")) as cache, cache:
            cache.execute("UPDATE daily_usage SET refresh=1 WHERE day='2026-12-16'")
            cache.execute("UPDATE daily_updates SET status='partial' WHERE day='2026-12-16'")
        with patch.object(daily.store.Meter, "finish", fail_once):
            with self.assertRaises(sqlite3.OperationalError):
                observe(self.app.directory, follow=(), retry=True)
        self.assertFalse(second_html.exists())
        self.assertTrue(observe(self.app.directory, follow=(), retry=True))
        self.assertTrue(second_html.is_file())

    def test_fix5_shared_patrol_reuses_pg_conn_and_filters_admin_hs300_note(self):
        import db_backend
        import hithink_store as store

        # 用 SQLite 内存库承载 public.hithink_* 表结构，模拟传入已打开的 PgConnection 校验零嵌套 connect 与 hs300 摘要隔离。
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        self.addCleanup(mem.close)
        mem.execute(
            "CREATE TABLE hithink_daily_updates(day TEXT PRIMARY KEY, updated TEXT, status TEXT, note TEXT)"
        )
        mem.execute(
            "CREATE TABLE hithink_daily_research(day TEXT PRIMARY KEY, updated TEXT, status TEXT, note TEXT, version INT, extra TEXT, notices TEXT, sectors TEXT)"
        )
        mem.execute(
            "CREATE TABLE hithink_index_reports(day TEXT, version INT, updated TEXT, status TEXT, note TEXT, members TEXT, extra TEXT, sectors TEXT)"
        )
        mem.execute(
            "CREATE TABLE hithink_daily_usage(day TEXT PRIMARY KEY, attempts INT, calls INT, ceiling INT, by_kind TEXT, changed TEXT, retry_at TEXT, refresh INT, failures INT)"
        )
        # 昨日有常规 30 股更新，今日有管理员专属 hs300 核对记录。
        mem.execute(
            "INSERT INTO hithink_daily_updates VALUES('2026-12-15','2026-12-15 18:00:00','ready','更新完成')"
        )
        mem.execute(
            "INSERT INTO hithink_daily_research VALUES('2026-12-15','2026-12-15 18:00:00','ready','更新完成',1,'[]','[]','[]')"
        )
        mem.execute(
            "INSERT INTO hithink_daily_updates VALUES('2026-12-16','2026-12-16 17:40:00','ready','沪深300 收盘核对 300/300，三年年报 280/300')"
        )
        mem.execute(
            "INSERT INTO hithink_index_reports VALUES('2026-12-16',1,'2026-12-16 17:40:00','ready','沪深300 收盘核对 300/300，三年年报 280/300','[]','[]','[]')"
        )
        mem.execute(
            "INSERT INTO hithink_daily_usage VALUES('2026-12-16',1,45,60,'{}','2026-12-16 17:40:00',NULL,0,0)"
        )

        class _FakePgPatrolConn(db_backend.PgConnection):
            def __init__(self, backing):
                self._backing = backing
                self._closed = False
                self.dsn = "postgresql://u:p@127.0.0.1:5432/d"

            def execute(self, sql, params=()):
                rewritten = sql.replace("public.", "")
                if "FROM pg_tables" in rewritten:
                    tbl = params[0] if params else ""
                    return self._backing.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                    )
                return self._backing.execute(rewritten, params or ())

        pg_conn = _FakePgPatrolConn(mem)
        shared_app = daily.SharedResearch("postgresql://u:p@127.0.0.1:5432/d", readers=[2])
        with (
            patch.object(store, "connect", side_effect=AssertionError("PG 模式下 patrol 不得嵌套 connect()")),
            patch.object(db_backend, "connect", side_effect=AssertionError("PG 模式下 patrol 不得嵌套 connect()")),
        ):
            admin_state = shared_app.patrol(pg_conn, clock=lambda: NOW, include_index=True)
            self.assertEqual(admin_state["status"], "ready")
            self.assertIn("沪深300", admin_state["note"])
            self.assertEqual(admin_state["calls"], 45)

            member_state = shared_app.patrol(pg_conn, clock=lambda: NOW, include_index=False)
            self.assertEqual(member_state["status"], "ready")
            self.assertEqual(member_state["note"], "更新完成")
            self.assertEqual(member_state["at"], "2026-12-15 18:00:00")
            self.assertNotIn("沪深300", member_state["note"])
            self.assertNotIn("calls", member_state)

            # 即使今日 hs300 处于等待中证名单阶段（尚未写入 index_reports），也不得泄露给非管理员。
            mem.execute("DELETE FROM hithink_index_reports")
            mem.execute(
                "UPDATE hithink_daily_updates SET status='waiting', note='等待当日中证名单，20:35 再核对' WHERE day='2026-12-16'"
            )
            member_wait = shared_app.patrol(pg_conn, clock=lambda: NOW, include_index=False)
            self.assertEqual(member_wait["note"], "更新完成")
            self.assertNotIn("中证名单", member_wait["note"])
            self.assertNotIn("calls", member_wait)
