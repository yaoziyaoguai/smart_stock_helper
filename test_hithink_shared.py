"""同花顺公共盘后资料。仅用合成行情与临时数据库。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import db_backend
import guanshi
import hithink_daily as daily
import hithink_observation as obs
import provider_hithink as th
from test_hithink_daily import NOW, quotes, source


def collect(target, stamp=NOW, **opts):
    request = opts.pop("request", None) or Mock(side_effect=lambda p,q: source(p,q,stamp))
    done = daily.update(target, request, clock=lambda: stamp, reference=lambda codes: quotes(codes,stamp), **opts)
    return done, request


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())) / "market"
        self.app = daily.LocalResearch(self.directory)
        self.db = self.enterContext(closing(db_backend.connect(":memory:")))

    def brief(self, stamp=NOW):
        return self.app.brief(self.db, clock=lambda:stamp)

    def test_next_close_is_fresh_but_statements_and_classification_are_reused(self):
        _, first = collect(self.directory)
        tomorrow = NOW + timedelta(days=1)
        _, second = collect(self.directory, tomorrow)
        self.assertEqual([first.call_count,second.call_count], [17,7])
        self.assertEqual([p.args[0].split("/")[-1] for p in second.call_args_list],
                         ["trading-days","snapshot","snapshot","historical-batch","historical-batch",
                          "historical-batch","snapshot"])
        brief = self.brief(tomorrow)
        self.assertEqual(brief["health"]["calls"], 7)
        self.assertEqual(brief["health"]["years_reused"], 30)
        self.assertEqual(brief["report"]["rows"][0]["years_as_of"], "2026-12-16")
        self.assertEqual(brief["report"]["rows"][0]["quotes"]["timestamp"][:10], "2026-12-17")
        self.assertEqual(self.brief()["report"]["observed_at"][:10], "2026-12-16")
        self.assertEqual(self.brief()["health"]["calls"],17)

    def test_limit_persists_on_restart_and_does_not_charge_cache_reads(self):
        request = Mock(side_effect=lambda p,q: source(p,q,NOW))
        for retry in (False, True):
            with self.assertRaisesRegex(th.StopCollection,"上限"):
                collect(self.directory,request=request,limit=3,retry=retry)
        with self.assertRaisesRegex(th.StopCollection,"上限"):
            collect(self.directory,request=request,retry=True,limit=60)
        self.assertEqual(request.call_count,3)
        brief = self.brief()
        self.assertEqual(brief["health"]["limit"],3)
        self.assertEqual(brief["health"]["calls"],3)
        self.assertIsNone(brief["health"]["retry_at"])
        self.assertIsNone(brief["report"])

    def test_late_bar_retries_atomically_and_never_relabels_a_failed_revision(self):
        def late(p,q):
            d = source(p,q,NOW)
            if p.endswith("historical-batch"):
                d["item"][0]["item"] = []
            return d
        collect(self.directory,request=late,automatic=True)
        initial = self.brief()
        self.assertEqual(initial["state"]["status"],"partial")
        self.assertEqual(initial["health"]["retry_at"],"2026-12-16 18:10:00")
        def fail_sector(p,q):
            if "index/prices" in p:
                raise th.TemporarySourceError("HTTP 503")
            return source(p,q,NOW)
        with self.assertRaises(th.SourceError):
            collect(self.directory,NOW+timedelta(minutes=10),request=fail_sector,automatic=True)
        failed = self.brief(NOW+timedelta(minutes=10))
        self.assertEqual(failed["state"]["status"],"failed")
        self.assertEqual(failed["version"],1)
        self.assertEqual(failed["sectors"],initial["sectors"])
        self.assertEqual(failed["health"]["retry_at"],"2026-12-16 18:40:00")
        self.assertFalse(collect(self.directory,NOW+timedelta(minutes=39),automatic=True)[0])
        collect(self.directory,NOW+timedelta(minutes=40),automatic=True)
        recovered = self.brief(NOW+timedelta(minutes=40))
        self.assertEqual(recovered["state"]["status"],"ready")
        self.assertIsNone(recovered["health"]["retry_at"])
        self.assertEqual(recovered["version"],2)
        self.assertEqual(recovered["health"]["attempts"],3)
        # 两次补查收盘数据均应沿用首次成功核对的三表与行业分类。
        self.assertEqual(recovered["health"]["calls"],17+7+7)

    def test_missed_session_is_explicit_and_does_not_bridge_industry_return(self):
        collect(self.directory)
        stamp = NOW+timedelta(days=2)
        collect(self.directory,stamp)
        self.assertEqual(self.brief(stamp)["health"]["gaps"],["2026-12-17"])
        self.assertEqual(self.brief(stamp)["health"]["calls"],7)
        self.assertFalse(self.brief(stamp)["sectors"][0]["five"])

    def test_recheck_after_april_even_with_fresh_cache_date(self):
        from test_hithink_incremental import make_fake_source
        apr = NOW.replace(month=4,day=30)
        may = NOW.replace(month=5,day=6)
        codes = obs.CODES[:1]
        prior = th.collect(codes,make_fake_source(apr),observation=True,clock=lambda:apr)["rows"][0]
        self.assertEqual(prior["years"][0]["period"],"2024-12-31")
        calls = []
        data = th.collect(codes,make_fake_source(may,calls=calls),observation=True,clock=lambda:may,
                          reuse={codes[0]:dict(prior,day="2026-04-30")})
        self.assertEqual(sum("financials" in p for p,_ in calls),3)
        self.assertEqual(data["rows"][0]["years"][0]["period"],"2025-12-31")

    def test_scheduler_restarts_waits_and_caps_attempts(self):
        def run(*minutes):
            ticks = [NOW+timedelta(minutes=n) for n in minutes]
            stop = Mock()
            stop.is_set.side_effect = lambda:not ticks
            def clock():
                return ticks[0]
            stop.wait.side_effect = lambda _: ticks.pop(0)
            self.app.scheduled(None,stop,clock=clock)

        self.app.request = Mock(side_effect=th.TemporarySourceError("HTTP 503"))
        with self.assertLogs("guanshi.hithink",level="WARNING"):
            run(0,1)
            run(9,10,11,39,40,41,55)
        self.assertEqual(self.app.request.call_count,3)
        self.assertIsNone(self.brief(NOW+timedelta(hours=1))["health"]["retry_at"])
        self.assertEqual(self.app.patrol(self.db,clock=lambda:NOW+timedelta(hours=1))["status"],"failed")
        self.assertEqual(self.app.patrol(self.db,clock=lambda:NOW+timedelta(days=1))["status"],"missed")

    def test_preflight_rejects_incompatible_options_before_asking_for_key(self):
        from types import SimpleNamespace
        opts = dict(hithink_shared=True,hithink_auto=True,hithink_dir=None,hithink_follow=None,
                    no_schedule=False,host="127.0.0.1",public_origin=None,hithink_limit=None,
                    hithink_coverage=None,hithink_readers=None)
        with patch.object(th,"local_client",side_effect=AssertionError("不应请求密钥")):
            for invalid in [dict(hithink_readers="*"),dict(hithink_readers="0"),dict(hithink_dir=self.directory),
                            dict(no_schedule=True),dict(hithink_follow="600519"),dict(hithink_limit=-1),
                            dict(host="0.0.0.0"),dict(hithink_shared=False,hithink_readers="2")]:
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    daily.configure(SimpleNamespace(**(opts|invalid)),"postgres")
            with self.assertRaises(ValueError):
                daily.configure(SimpleNamespace(**opts),self.directory)
            app = daily.configure(SimpleNamespace(**(opts | dict(hithink_auto=False,hithink_readers="2,4"))),"postgres")
            self.assertFalse(app.can_read(None))
            self.assertFalse(app.can_read(dict(id=2,schema_name="user_4",role="member")))
            self.assertTrue(app.can_read(dict(id=2,schema_name="user_2",role="member")))

    def test_container_config_reads_only_when_enabled(self):
        from argparse import Namespace
        def configure():
            opts = Namespace(hithink_shared=False,hithink_auto=False,hithink_dir=None,hithink_follow=None,
                             no_schedule=False,host="0.0.0.0",public_origin="https://example.invalid",
                             hithink_limit=None,hithink_coverage=None,hithink_readers=None)
            return daily.configure(opts,"postgres")
        with patch.dict(os.environ,{},clear=True), patch.object(th,"local_client") as client:
            self.assertIsNone(configure())
            os.environ.update(GUANSHI_HITHINK_MODE="shared-read", GUANSHI_HITHINK_READERS="3,6",
                              GUANSHI_HITHINK_COVERAGE="60",GUANSHI_HITHINK_LIMIT="45")
            self.assertEqual(configure().readers,{3,6})
            client.assert_not_called()
            os.environ["GUANSHI_HITHINK_MODE"] = "shared-auto"
            app = configure()
            self.assertEqual((app.coverage,app.limit),(60,45))
            client.assert_called_once()
            for invalid in ("-1","3000","abc","31"):
                os.environ["GUANSHI_HITHINK_COVERAGE"] = invalid
                with self.assertRaises(ValueError):
                    configure()
            client.assert_called_once()

    def test_preclose_valuations_never_qualify_as_a_close(self):
        from test_provider_hithink import ms
        def early(p,q):
            result = source(p,q,NOW)
            if "valuations" in p:
                result["timestamp"] = ms("2026-12-16T14:59:59")
            return result
        collect(self.directory,request=early,automatic=True)
        initial = self.brief()
        self.assertEqual(initial["state"]["status"],"partial")
        self.assertTrue(all(q["status"]=="unknown" for q in initial["quality"]))
        stamp = NOW+timedelta(minutes=10)
        self.assertTrue(collect(self.directory,stamp,automatic=True)[0])
        self.assertEqual(self.brief(stamp)["state"]["status"],"ready")

    def test_permission_code_stops_immediately(self):
        with self.assertRaises(th.MissingPermission):
            th._response(200,b'{"code":2004}')

    def test_transient_retry_and_stop_signals_are_distinct(self):
        for idx, exc in enumerate((th.TemporarySourceError("请求失败或超时"),th.StopCollection("限流"),
                                   th.MissingPermission("无权限"))):
            directory = self.directory / str(idx)
            req = Mock(side_effect=exc)
            with self.assertRaises(th.SourceError):
                collect(directory,request=req,automatic=True)
            done, _ = collect(directory,NOW+timedelta(minutes=1),request=req,automatic=True)
            self.assertFalse(done)
            done, _ = collect(directory,NOW+timedelta(minutes=20),automatic=True)
            self.assertEqual(done,idx==0)
            self.assertEqual(req.call_count,1)
            self.assertFalse(collect(directory,NOW+timedelta(hours=1),automatic=True)[0])



@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "需要隔离 PostgreSQL 测试库")
class SharedTests(unittest.TestCase):
    def setUp(self):
        from test_postgres_auth import _reset_pg_test_db
        self.dsn = os.environ["TEST_DATABASE_URL"]
        _reset_pg_test_db(self.dsn)
        guanshi.initialize(self.dsn)
        self.app = daily.SharedResearch(self.dsn)
        self.app.prepare()

    def test_shared_cli_recovery_does_not_open_a_personal_database(self):
        from contextlib import redirect_stdout
        from io import StringIO
        with self.assertRaises(th.StopCollection):
            collect(self.dsn,request=Mock(side_effect=th.StopCollection("限流")))
        req = Mock(side_effect=lambda p,q:source(p,q,NOW))
        with patch.object(th,"local_client",return_value=req), patch.object(daily,"now",return_value=NOW), \
                patch("market_feed.MarketFeed.batch_quotes",side_effect=lambda c:quotes(c,NOW)), \
                patch.object(obs,"_open",side_effect=AssertionError("不应访问 SQLite")), redirect_stdout(StringIO()):
            self.assertEqual(daily.run(self.dsn,None,True),0)
            self.assertEqual(daily.run(self.dsn,None,True),0)
            self.assertEqual(req.call_count,17)

    def test_single_producer_meter_and_freshness(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(lambda _:collect(self.dsn,automatic=True),range(2)))
        self.assertEqual(sum(bool(r[0]) for r in attempts),1)
        self.assertEqual(sum(r[1].call_count for r in attempts),17)
        self.assertFalse(collect(self.dsn,retry=True)[0])
        self.assertEqual(collect(self.dsn,NOW+timedelta(days=1))[1].call_count,7)
        with closing(guanshi.connect(self.dsn)) as db:
            self.assertEqual([r[0] for r in db.execute(
                "SELECT calls FROM public.hithink_daily_usage ORDER BY day")],[17,7])
            with self.assertRaises(ValueError):
                self.app.brief(db)
        with self.assertRaises(ValueError):
            collect(self.dsn,follow=["600519.SH"])

    def test_expansion_ignores_private_tracking_and_falls_back_without_verified_prior(self):
        stocks = [dict(code=f"sh.{603000+i}",is_st=False,tradable=True,momentum_pct={"20":i}) for i in range(300)]
        snap = dict(date="2026-12-15",source="BaoStock",universe="沪深300",stocks=stocks,
                    tracking_quotes=[dict(code="sh.601999")])
        raw = guanshi.encoded(snap)
        with closing(guanshi.connect(self.dsn)) as db:
            db.execute("""INSERT INTO archives(day,mode,strategy,created,fingerprint,verified,origin,snapshot,compact,report)
                      VALUES('2026-12-15','forward','fixture','2026-12-15 21:00:00','sample',1,'provider',?,?,?)""",
                       (raw,raw,raw))
            done,req = collect(self.dsn,coverage=60)
            self.assertTrue(done)
            self.assertEqual(req.call_count,32)
            self.assertNotIn("601999",str(req.call_args_list))
            self.assertTrue(all("notice" not in c.args[0] for c in req.call_args_list))
            self.assertEqual(max(len(c.args[1].get("thscodes","").split(",")) for c in req.call_args_list),30)
            rows = daily.payload(db,NOW.strftime("%F %T"))["report"]["rows"]
            self.assertEqual(len(rows),60)
            self.assertEqual(rows[30]["code"],"603299.SH")
            tomorrow = NOW + timedelta(days=1)
            collect(self.dsn,tomorrow,coverage=60)
            brief = daily.payload(db,tomorrow.strftime("%F %T"))
            self.assertEqual(len(brief["report"]["rows"]),30)
            self.assertIn("缺上一交易日",brief["state"]["note"])

    def test_warm_300_rows_fit_budget_and_stay_separate_from_fixed_baseline(self):
        stocks = [dict(code=f"sh.{603000+i}",is_st=False,tradable=True,momentum_pct={"20":i}) for i in range(300)]
        with closing(guanshi.connect(self.dsn)) as db:
            for day in ("2026-12-15","2026-12-16"):
                raw = guanshi.encoded(dict(date=day,source="BaoStock",universe="沪深300",stocks=stocks))
                db.execute("""INSERT INTO archives(day,mode,strategy,created,fingerprint,verified,origin,snapshot,compact,report)
                     VALUES(?,'forward','fixture',?,'sample',1,'provider',?,?,?)""",(day,day+" 21:00:00",raw,raw,raw))
            _,first = collect(self.dsn,coverage=300,limit=170)
            self.assertEqual(first.call_count,152)
            stamp = NOW+timedelta(days=1)
            _,second = collect(self.dsn,stamp,coverage=300,limit=60)
            self.assertEqual(second.call_count,52)
            self.assertFalse(any("financials" in c.args[0] for c in second.call_args_list))
            brief = daily.payload(db,stamp.strftime("%F %T"))
            self.assertEqual(len(brief["report"]["rows"]),300)
            self.assertEqual(brief["state"]["status"],"ready")
            fixed = db.execute("SELECT samples FROM public.hithink_observations ORDER BY day DESC LIMIT 1").fetchone()
            import json
            self.assertEqual([r["code"] for r in json.loads(fixed[0])],obs.CODES)

    def test_expands_with_a_hard_limit_over_ten_sessions(self):
        from test_hithink_observation import trading_days

        stocks = [dict(code=f"sh.{603000+i}",is_st=False,tradable=True,momentum_pct={"20":i}) for i in range(300)]
        with closing(guanshi.connect(self.dsn)) as db:
            counts = []
            for i in range(14):
                stamp = NOW.replace(day=2)+timedelta(days=i)
                if stamp.weekday() >= 5:
                    continue
                day = trading_days(stamp)[-2]
                raw = guanshi.encoded(dict(date=day,source="BaoStock",universe="沪深300",stocks=stocks))
                db.execute("""INSERT INTO archives(day,mode,strategy,created,fingerprint,verified,origin,snapshot,compact,report)
                         VALUES(?,'forward','fixture',?,'sample',1,'provider',?,?,?)""",(day,day+" 21:00:00",raw,raw,raw))

                def industry_batches(path,params):
                    result = source(path,params,stamp)
                    if "ths-index-list" in path:
                        for item in result["item"]:
                            index = int(item["thscode"][:6])%22
                            item["index_list"][0].update(name=f"行业{index}",thscode=f"881{index:03}.TI")
                    return result

                _,req = collect(self.dsn,stamp,coverage=300,limit=60,request=Mock(side_effect=industry_batches))
                brief = daily.payload(db,stamp.strftime("%F %T"))
                rows = brief["report"]["rows"]
                self.assertEqual(len(brief["sectors"]),22)
                self.assertLessEqual(req.call_count,60)
                self.assertEqual(len(set(r["code"] for r in rows)),len(rows))
                self.assertEqual(brief["state"]["status"],"ready" if len(rows)==300 else "partial")
                counts.append(len(rows))
            self.assertEqual(len(counts),10)
            self.assertEqual(counts,sorted(counts))
            self.assertEqual(counts[-5:],[300]*5)

    def test_http_member_allow_list_and_personal_pair_isolation(self):
        import auth_service
        import secrets
        import workbench_v2
        from functools import partial
        from test_postgres_auth import _http, _start_test_server, _cookie_pair
        from test_workbench_v2 import FakeMarketFeed
        from test_workday_experiment import seed_signals, seed_open
        password = secrets.token_hex(24)
        feed = FakeMarketFeed(NOW,"2026-12-16")
        self.enterContext(patch("market_feed.default_feed",return_value=feed))
        with closing(guanshi.connect(self.dsn)) as db:
            users = [auth_service.ensure_admin_user(db,email="admin@example.invalid",
                                                   display_name="管理员",password=password)]
            for name in ("reader","other"):
                users.append(auth_service.register_user(db,email=name+"@example.invalid",display_name=name,
                    password=password,invite_code=auth_service.get_auth_settings(db)["invite_code"]))
            seed_open(db,"2026-12-16",{})
        self.assertFalse(self.app.can_read(users[1]))
        app = daily.SharedResearch(self.dsn,readers=[users[1]["id"]])
        for index,user in enumerate(users):
            with closing(guanshi.connect(self.dsn,user_schema=user["schema_name"])) as db:
                workbench_v2.ensure_v2_schema(db,feed=feed)
                with db_backend.transaction(db):
                    db.execute("DELETE FROM v2_watchlist")
                    db.execute("""INSERT INTO v2_watchlist(code,name,added_at)
                                  VALUES(?,?,'2026-12-16')""",(f"sh.60199{index}","私有"+str(index)))
                    db.execute("UPDATE v2_account SET cash=? WHERE id=1",(50000.25+index,))
                    seed_signals(db,"2026-12-16",{f"sh.68810{index}":42})
        _,req = collect(self.dsn)
        self.assertNotIn("60199", str(req.call_args_list))
        self.assertTrue(app.capture(self.dsn,"2026-12-16 21:00:00"))
        self.assertTrue(app.capture(self.dsn,"2026-12-16 21:10:00"))
        self.enterContext(patch.object(app,"brief",partial(app.brief,clock=lambda:NOW+timedelta(hours=4))))
        self.enterContext(patch.object(app,"patrol",partial(app.patrol,clock=lambda:NOW+timedelta(hours=4))))
        port,stop = _start_test_server(self.dsn,hithink=app)
        self.addCleanup(stop)
        route = "/api/v2/hithink/brief"
        self.assertEqual(_http(port,"GET",route)[0],401)
        for index,user in enumerate(users):
            status,_,cookies,_ = _http(port,"POST","/api/auth/login",body={"email":user["email"],"password":password})
            self.assertEqual(status,200)
            headers = {"Cookie":_cookie_pair(cookies)}
            session = _http(port,"GET","/api/auth/session",headers=headers)[3]
            self.assertEqual(bool(session.get("hithink_local")),index<2)
            status,_,_,patrol = _http(port,"GET","/api/v2/patrol/health",headers=headers)
            self.assertEqual(status,200)
            self.assertEqual("hithink" in patrol,index<2)
            if index<2:
                self.assertEqual(patrol["hithink"]["status"],"ready")
            status,meta,_,info = _http(port,"GET",route+"?owner=1",headers=headers)
            self.assertIn("no-store",meta["cache-control"])
            with closing(guanshi.connect(self.dsn,user_schema=user["schema_name"])) as db:
                self.assertEqual(db_backend.has_table(db,"daily_pairs",current_schema_only=True),index<2)
            if index==2:
                self.assertEqual(status,404)
                self.assertNotIn("report",info)
                continue
            self.assertEqual(status,200)
            self.assertEqual(info["owner"],user["id"])
            self.assertEqual(info["watchlist"],[{"code":f"sh.60199{index}","name":"私有"+str(index)}])
            self.assertEqual(info["account"]["summary"]["available_cash"],50000.25+index)
            pairs = info["forward"]["rows"]
            self.assertEqual(len(pairs),1)
            self.assertEqual(pairs[0]["candidates"][0]["code"],f"sh.68810{index}")
            self.assertEqual(info["health"]["calls"],17)
            self.assertTrue(info["shared"])
        with closing(guanshi.connect(self.dsn)) as db:
            self.assertFalse(db_backend.has_table(db,"daily_pairs",current_schema_only=True))
            self.assertEqual(db.execute("SELECT calls FROM public.hithink_daily_usage").fetchone()[0],17)
