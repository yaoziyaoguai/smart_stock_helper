"""沪深300采集只用合成数据和一次性 PostgreSQL，无需真实凭据。"""
from contextlib import closing
from datetime import timedelta
import json
import os
import unittest
from unittest.mock import Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq

import guanshi
import hithink_daily as daily
import hithink_dump as dump
import hithink_index as index
import hithink_observation as obs
import hithink_store as store
import hithink_study
import provider_hithink as th
from test_hithink_shared import NOW, collect, source

MEMBERS = obs.CODES[:-1]+[f"{603000+i}.SH" for i in range(271)]
ALL = MEMBERS+[obs.CODES[-1]]
URL = "https://o.thsi.cn/data/sample.parquet?sample=1"


def parquet(codes, stamp=NOW, **overrides):
    midnight = stamp.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [dict(dict(thscode=c, currency="CNY", interval="1d", adjusted="none",
                      date_ms=int(midnight.timestamp()*1000), close_price=42., volume=35.),
                 **overrides) for c in codes]
    output = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows), output)
    return output.getvalue().to_pybytes()


class DumpTests(unittest.TestCase):
    def test_file_requires_single_actual_day_unadjusted_unique_bars(self):
        c = MEMBERS[0]
        self.assertEqual(dump.parse(parquet(MEMBERS),[c],NOW), {c:{"daily_fen":4200}})
        self.assertFalse(dump.parse(parquet([c],NOW-timedelta(days=1)),[c],NOW))
        for raw in (b"bad",parquet([c,c]),parquet([c],adjusted="forward"),parquet([c],currency="USD")):
            with self.assertRaises(th.SourceError):
                dump.parse(raw,[c],NOW)
        self.assertIn("reason",dump.parse(parquet([c],volume=0.),[c],NOW)[c])
        for url in (URL.replace("https:", "http:"),URL.replace("o.thsi.cn","example.org"),URL+"#x"):
            with self.assertRaises(th.SourceError):
                dump._file_url(dict(presigned_url=url))

    def test_explicit_admin_cap(self):
        from types import SimpleNamespace
        def config():
            a = SimpleNamespace(hithink_shared=False,hithink_auto=False,hithink_readers=None,
                                hithink_limit=None,hithink_coverage=None,hithink_dir=None,hithink_follow=None,
                                no_schedule=False, public_origin=None, host="127.0.0.1")
            return daily.configure(a, "postgresql://localhost/guanshi_test")
        for key, val in (("LIMIT","61"),("READERS","2"),("COVERAGE","60"),("UNIVERSE","invalid")):
            with patch.dict(os.environ, {"GUANSHI_HITHINK_MODE":"shared-auto","GUANSHI_HITHINK_UNIVERSE":"hs300",
                                         "GUANSHI_HITHINK_"+key:val},clear=True), self.assertRaises(ValueError):
                config()
        with self.assertRaises(ValueError):
            collect(":memory:",coverage="hs300")
        with self.assertRaises(ValueError):
            daily.SharedResearch("postgresql://localhost/guanshi_test", readers=[2], coverage="hs300")

    def test_members_parse_and_http_incomplete_read_are_caught_cleanly(self):
        import http.client
        import xlrd.compdoc
        fake_db = Mock()
        fake_db.execute.return_value.fetchone.return_value = None
        for err in (xlrd.compdoc.CompDocError("截断 OLE"), http.client.IncompleteRead(b"part")):
            with self.subTest(err=type(err).__name__):
                meter = Mock(db=fake_db, day="2026-12-16")
                with patch("hithink_daily.payload", return_value={"report": None, "sectors": []}), \
                        patch("hithink_index._members", side_effect=err):
                    self.assertTrue(index.collect(meter, NOW, lambda c: {}))
                    meter.finish.assert_called_once()
                    self.assertEqual(meter.finish.call_args.args[1], "waiting")
                with patch("hithink_daily.payload", return_value={"report": None, "sectors": []}), \
                        patch("hithink_index._members", side_effect=err), \
                        self.assertRaises(th.TemporarySourceError):
                    index.collect(meter, NOW.replace(hour=20, minute=40), lambda c: {})

    def test_non_admin_reports_sql_excludes_index_reports_table(self):
        fake_db = Mock()
        with patch("hithink_store.prefix", return_value="public.hithink_"), \
                patch("hithink_store.exists", return_value=True):
            self.assertIn("hithink_index_reports", daily._reports(fake_db, include_index=True))
            self.assertNotIn("hithink_index_reports", daily._reports(fake_db, include_index=False))


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "需要隔离 PostgreSQL 测试库")
class IndexTests(unittest.TestCase):
    def setUp(self):
        from test_postgres_auth import _reset_pg_test_db
        self.dsn = os.environ["TEST_DATABASE_URL"]
        _reset_pg_test_db(self.dsn)
        guanshi.initialize(self.dsn)
        self.app = daily.SharedResearch(self.dsn,coverage="hs300")
        self.app.prepare()
        self.db = self.enterContext(closing(guanshi.connect(self.dsn)))
        self.xlsx = self.enterContext(patch("live_universe.load_members", return_value=(
            {daily.canonical(c): "样本" for c in MEMBERS},{})))
        self.download = self.enterContext(patch("hithink_dump._download", return_value=parquet(ALL)))

    def archive(self, day):
        stocks = [dict(code=daily.canonical(c),is_st=False,tradable=True,momentum_pct={"20":i})
                  for i,c in enumerate(MEMBERS)]
        raw = guanshi.encoded(dict(date=day,source="BaoStock",universe="沪深300",stocks=stocks))
        self.db.execute("""INSERT INTO archives(day,mode,strategy,created,fingerprint,verified,origin,snapshot,compact,report)
            VALUES(?,'forward','fixture',?,'sample',1,'provider',?,?,?)""",(day,day+" 17:00:00",raw,raw,raw))

    def update(self, stamp=NOW, effect=None, **opts):
        def fetch(path, params):
            if "dump/" in path:
                return dict(presigned_url=URL)
            return (effect or source)(path, params, stamp)
        return collect(self.dsn,stamp,request=Mock(side_effect=fetch),coverage="hs300",automatic=True,**opts)

    def read(self, stamp=NOW):
        return daily.payload(self.db,stamp.strftime("%F %T"))

    def counts(self):
        calls, raw = self.db.execute("SELECT calls,by_kind FROM public.hithink_daily_usage ORDER BY day DESC LIMIT 1").fetchone()
        self.assertEqual(calls,sum(json.loads(raw).values()))
        self.assertLessEqual(calls,60)
        return calls

    def test_37_used_same_day_upgrade_preserves_old_cutoff_and_does_not_repeat(self):
        self.archive("2026-12-15")
        self.archive("2026-12-16")
        self.assertEqual(collect(self.dsn,coverage=60)[1].call_count,32)
        before = self.read()
        meter = store.Meter(self.db,"2026-12-16",1,None,lambda:NOW)
        for _ in range(5):
            meter.counted("probe",lambda:None)
        self.assertEqual(self.counts(),37)
        later = NOW+timedelta(hours=3)
        with patch("hithink_index._priority",return_value=[MEMBERS[31]]):
            done,req = self.update(later)
        self.assertTrue(done)
        self.xlsx.assert_not_called()
        self.assertEqual(self.counts(),37+req.call_count+1)
        after = self.read(later)
        self.assertEqual(after["version"],2)
        self.assertEqual(before["report"],self.read()["report"])
        self.assertEqual(len(before["report"]["rows"]),60)
        self.assertEqual(len(after["report"]["rows"]),301)
        self.assertEqual(set(after["coverage"]["members"]),{daily.canonical(c) for c in MEMBERS})
        self.assertEqual(after["coverage"]["prices"],300)
        self.assertEqual(after["coverage"]["years"],79)
        priority = next(r for r in after["report"]["rows"] if r["code"]==MEMBERS[31])
        self.assertEqual(priority["years_as_of"],"2026-12-16")
        self.assertFalse(self.update(later)[0])
        self.assertFalse(collect(self.dsn,later,coverage=60,retry=True)[0])
        self.assertEqual(self.download.call_count,1)
        self.assertFalse(self.app.can_read(dict(id=1,role="user",schema_name="user_1")))

    def test_consecutive_days_cover_members_without_dropping_fixed_nonmember(self):
        for offset,n in ((0,99),(1,199),(2,299),(5,300),(6,300)):
            stamp = NOW+timedelta(days=offset)
            self.download.return_value = parquet(ALL,stamp)
            done,req = self.update(stamp)
            self.assertTrue(done)
            self.assertEqual(self.counts(),req.call_count+1)
            info = self.read(stamp)
            stats = info["coverage"]
            self.assertEqual((stats["prices"],stats["industries"],stats["valuations"]),(300,300,300))
            self.assertEqual((stats["years"],stats["complete"]),(n,n))
            rows = info["report"]["rows"]
            self.assertEqual([r["code"] for r in rows[:30]],obs.CODES)
            self.assertEqual(rows[0]["industry_as_of"],"2026-12-16")
            self.assertEqual(rows[0]["years_as_of"],"2026-12-16")
            self.assertEqual(rows[0]["quotes"]["timestamp"][:10],stamp.strftime("%F"))
            self.assertEqual(len(hithink_study.quality(info["report"])),301)
            if offset == 6:
                self.assertFalse(any("financials" in c.args[0] for c in req.call_args_list))
                self.assertAlmostEqual(info["sectors"][0]["five"],5.101)
        self.assertFalse(self.update(stamp)[0])

    def test_wait_for_today_then_fallback_to_unadjusted_batches(self):
        self.xlsx.side_effect = ValueError("昨日成分")
        self.assertTrue(self.update()[0])
        self.assertIsNone(self.read()["report"])
        self.assertEqual(self.counts(),0)
        self.assertFalse(self.update(NOW+timedelta(hours=1))[0])
        self.xlsx.side_effect = None
        self.download.return_value = parquet(ALL,NOW-timedelta(days=1))
        stamp = NOW+timedelta(hours=3)
        done,req = self.update(stamp)
        self.assertTrue(done)
        self.assertEqual(self.read(stamp)["coverage"]["prices"],300)
        self.assertEqual(sum("historical" in c.args[0] for c in req.call_args_list),31)
        self.assertEqual(self.db.execute("SELECT attempts FROM public.hithink_daily_usage").fetchone()[0],1)
        self.assertLessEqual(self.counts(),60)

    def test_expired_or_missing_snapshots_never_claim_verified_and_stop_on_denial(self):
        def stale(p,q,stamp):
            result = source(p,q,stamp)
            if p=="a-share/prices/snapshot":
                result["item"].pop()
            if "valuations" in p:
                result["timestamp"] -= 86400000
            return result
        self.update(effect=stale)
        stats = self.read()["coverage"]
        self.assertLess(stats["prices"],300)
        self.assertEqual((stats["valuations"],stats["complete"]),(0,0))
        self.assertLessEqual(self.counts(),60)
        later = NOW+timedelta(days=1)
        self.download.side_effect = th.StopCollection("限流")
        with self.assertRaises(th.StopCollection):
            self.update(later)
        self.assertFalse(self.update(later+timedelta(hours=1))[0])
        self.assertLessEqual(self.counts(),60)
        self.assertEqual(self.read(later)["report"]["observed_at"][:10],"2026-12-16")

    def test_waiting_keeps_previous_index_and_health_excludes_extra(self):
        self.update()
        prior = self.read()
        next_day = NOW+timedelta(days=1)
        self.xlsx.side_effect = ValueError("尚未发布")
        self.assertTrue(self.update(next_day)[0])
        waiting = self.read(next_day)
        self.assertEqual(waiting["report"],prior["report"])
        self.assertEqual(waiting["coverage"],prior["coverage"])
        self.assertEqual(waiting["state"]["status"],"waiting")
        self.assertEqual(self.counts(),0)
        self.assertEqual(len(store.previous_rows(self.db,"2026-12-17")),301)
        self.xlsx.side_effect = None
        self.download.return_value = parquet(ALL,next_day)
        later = next_day+timedelta(hours=3)
        self.update(later)
        info = self.read(later)
        health = store.health(self.db,info,later.strftime("%F %T"),60)
        self.assertEqual((health["industry_reused"],health["years_reused"]),(300,99))

    def test_late_file_rechecks_once_before_large_fallback_without_backdating_prices(self):
        self.download.return_value = parquet(ALL,NOW-timedelta(days=1))
        done,req = self.update()
        self.assertTrue(done)
        self.assertEqual(self.read()["coverage"]["prices"],0)
        self.assertFalse(any("historical" in c.args[0] or "financials" in c.args[0] for c in req.call_args_list))
        self.download.return_value = parquet(ALL)
        later = NOW+timedelta(minutes=11)
        self.assertTrue(self.update(later)[0])
        self.assertEqual(self.read(later)["coverage"]["prices"],300)
        self.assertEqual(self.read()["coverage"]["prices"],0)
        self.assertLessEqual(self.counts(),60)

    def test_one_remaining_call_preserves_legacy_and_never_sends_a_61st(self):
        self.archive("2026-12-15")
        self.archive("2026-12-16")
        collect(self.dsn,coverage=60)
        old = self.read()["report"]
        meter = store.Meter(self.db,"2026-12-16",1,None,lambda:NOW)
        for _ in range(27):
            meter.counted("other",lambda:None)
        later = NOW+timedelta(minutes=10)
        done,req = self.update(later)
        self.assertTrue(done)
        self.assertEqual((req.call_count,self.counts()),(1,60))
        self.download.assert_not_called()
        self.assertEqual(self.read()["report"],old)
        after = self.read(later)
        self.assertEqual(after["state"]["status"],"partial")
        self.assertEqual(after["coverage"]["prices"],59)
        self.assertFalse(self.update(later+timedelta(hours=1))[0])
        self.assertFalse(collect(self.dsn,later,coverage="hs300",retry=True)[0])

    def test_invalid_years_do_not_replace_current_valid_cache_or_block_a_repair(self):
        self.update()
        good = self.read()["report"]["rows"][0]
        c = good["code"]
        sql = "SELECT value FROM public.hithink_fundamentals WHERE code=? AND kind='years'"
        expected = self.db.execute(sql,(c,)).fetchone()[0]
        index._save_cache(self.db,[],"2026-12-16",{c})
        self.assertEqual(self.db.execute(sql,(c,)).fetchone()[0],expected)
        self.db.execute("UPDATE public.hithink_fundamentals SET value=NULL WHERE code=? AND kind='years'",(c,))
        index._save_cache(self.db,[good],"2026-12-16",set())
        self.assertEqual(self.db.execute(sql,(c,)).fetchone()[0],expected)

    def test_hs300_index_reports_stay_isolated_from_non_admin_readers_at_read_time(self):
        import auth_service
        import secrets
        password = secrets.token_hex(24)
        admin = auth_service.ensure_admin_user(self.db, email="hs300-admin@example.invalid",
                                               display_name="管理员", password=password)
        reader = auth_service.register_user(self.db, email="hs300-reader@example.invalid",
                                            display_name="普通读者", password=password,
                                            invite_code=auth_service.get_auth_settings(self.db)["invite_code"])
        self.update()
        # 切回 shared-read 并授权普通读者时，读时仍不得泄露仅限管理员的沪深300截面。
        shared_read = daily.SharedResearch(self.dsn, readers=[reader["id"]], coverage=30)
        with closing(guanshi.connect(self.dsn, user_schema=admin["schema_name"])) as admin_db:
            admin_brief = shared_read.brief(admin_db, clock=lambda: NOW)
        with closing(guanshi.connect(self.dsn, user_schema=reader["schema_name"])) as reader_db:
            reader_brief = shared_read.brief(reader_db, clock=lambda: NOW)
        self.assertEqual(len(admin_brief["report"]["rows"]), 301)
        self.assertEqual(admin_brief["coverage"]["prices"], 300)
        self.assertIsNone(reader_brief["report"])
        self.assertNotIn("coverage", reader_brief)
        self.assertIsNone(reader_brief["state"])
