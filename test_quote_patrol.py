from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import db_backend
import guanshi
import market_feed
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


CODE = 'sh.600519'
DAY = '2026-12-09'


def clock(h, m, s=0):
    return datetime(2026, 12, 9, h, m, s, tzinfo=SHANGHAI)


def add(db, feed, code=CODE):
    return w.create_price_alert(db, dict(code=code, rule_type='price_above', threshold=1600), feed=feed)['alert']


class Patrol(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'alerts.db'
        self.feed = FakeMarketFeed(clock(10, 0), DAY)
        self.db = self.enterContext(closing(guanshi.connect(self.path)))
        add(self.db, self.feed)

    def test_source_time_boundaries_and_prior_high(self):
        self.feed.advance_clock(clock(10, 4), DAY)
        q = dict(self.feed.quotes[CODE], price=1601, high=1700, fetched_at=DAY+' 10:04:00')
        for stamp, override in ((None, {}), ('2026-12-08 10:04:00', dict(trade_date='2026-12-08')),
                                (DAY+' 10:04:01', {}), (DAY+' 10:00:59', {}),
                                (DAY+' 10:01:00', dict(tradable=False)), (DAY+' 10:03:00', dict(price=1520)),
                                (DAY+' 10:03:00', dict(fetched_at=DAY+' 10:02:59'))):
            with self.subTest(stamp=stamp, override=override):
                quote = dict(q, quote_at=stamp, **override)
                self.assertEqual(w.evaluate_price_alerts(self.db, {CODE: quote}, feed=self.feed), [])
                print('active', DAY+' 10:00:00', quote['trade_date'], stamp, override, 'calls=0')
        hit = {CODE: dict(q, quote_at=DAY+' 10:01:00')}
        result, = w.evaluate_price_alerts(self.db, hit, feed=self.feed)
        self.assertEqual(result['evidence']['quote_at'], DAY+' 10:01:00')
        self.assertEqual(result['evidence']['basis'], 'last')
        self.assertEqual(w.evaluate_price_alerts(self.db, hit, feed=self.feed), [])
        print('triggered once', result)

    def test_session_creation_holiday_and_corporate_gap(self):
        feed = self.feed
        for day, hm, event in (('2026-12-10', '09:20:00', True), ('2026-12-10', '12:45:00', True),
                               ('2026-12-10', '10:00:00', False), ('2026-12-12', '10:00:00', True),
                               ('2026-12-14', '10:00:00', True)):
            if day == '2026-12-14':
                with self.db:
                    self.db.execute("INSERT INTO trading_calendar VALUES (?, 0, 'fixture', ?)", (day, day))
            feed.advance_clock(datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SHANGHAI), day)
            quote = dict(feed.quotes[CODE], quote_at=day+' '+hm, high=1660, price=1650)
            feed.events_by_code[CODE] = dict(_bonus_ok=event)
            with self.subTest(day=day, hm=hm):
                self.assertFalse(w.evaluate_price_alerts(self.db, {CODE: quote}, feed=feed))
        self.assertEqual(w.list_price_alerts(self.db, feed=feed)[0]['status'], 'active')

    def test_failed_patrol_persists_per_account_recovers_after_reopen(self):
        with patch.object(self.feed, 'batch_quotes', side_effect=market_feed.MarketDataError('outage')):
            for n in (1, 2):
                self.feed.advance_clock(clock(10, (n - 1) * 3), DAY)
                stats = w.run_scheduled_patrol_all_users(self.path, feed=self.feed)
                self.assertEqual(stats['missing_quotes'], 1)
                health = self.db.execute("SELECT * FROM v2_job_health WHERE job='patrol'").fetchone()
                self.assertEqual((health['requested'], health['valid'], health['consecutive_misses']), (1, 0, n))
                self.assertIsNone(health['last_success_at'])
        self.feed.advance_clock(clock(10, 6), DAY)
        self.feed.quotes[CODE]['price'] = 1610
        self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 1)
        self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 0)
        health = self.db.execute("SELECT * FROM v2_job_health WHERE job='patrol'").fetchone()
        self.assertEqual((health['consecutive_misses'], health['last_success_at']), (0, DAY+' 10:06:00'))

    def race(self, path, schema):
        barrier = Barrier(2)
        self.feed.advance_clock(clock(10, 1), DAY)
        quotes = {CODE: dict(self.feed.quotes[CODE], price=1605, quote_at=DAY+' 10:01:00')}
        def run(_):
            with closing(guanshi.connect(path, user_schema=schema)) as db:
                barrier.wait(timeout=5)
                return len(w.evaluate_price_alerts(db, quotes, feed=self.feed))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(run, range(2))), [0, 1])

    def test_sqlite_overlap(self):
        self.race(self.path, None)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_overlap_and_isolation(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            for schema in ('user_4301', 'user_4302'):
                db_backend.init_pg_user_schema(db, schema)
                with closing(guanshi.connect(dsn, user_schema=schema)) as user:
                    add(user, self.feed)
            self.race(dsn, 'user_4301')
            self.assertEqual(db.execute('SELECT status FROM user_4302.v2_price_alerts').fetchone()[0], 'active')
            self.race(dsn, 'user_4302')
