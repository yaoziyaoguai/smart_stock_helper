"""调度开关和独立任务健康；所有时刻由夹具驱动。"""
from contextlib import closing
from datetime import datetime, time
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

import auth_service
import db_backend
import guanshi
import live_http
import market_feed
import quant_auto
import scheduler_health
from test_guanshi import snapshot
from test_quant_auto import QuantFakeFeed
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2


class SchedulerHealth(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'jobs.sqlite3'
        self.clock = datetime(2026, 12, 9, 21, 0, tzinfo=SHANGHAI)
        self.feed = FakeMarketFeed(self.clock, '2026-12-09')

    def test_no_schedule_stops_daily_and_v2_workers_including_warmup(self):
        for flags, expected in ((['--no-schedule'], 0), ([], 2)):
            argv = ['guanshi.py', '--db', str(self.path), 'serve', '--public-origin', 'https://fixture.invalid', *flags]
            with (self.subTest(flags=flags), patch.object(sys, 'argv', argv),
                  patch.object(live_http, '_BoundedThreadingHTTPServer') as server,
                  patch.object(live_http.signal, 'signal'), patch.object(live_http.threading, 'Thread') as worker,
                  patch.object(market_feed, 'default_feed', return_value=self.feed),
                  patch.object(self.feed, 'warm_background') as warm):
                guanshi.cli()
                server.return_value.__enter__.return_value.serve_forever.assert_called_once()
                self.assertEqual(worker.return_value.start.call_count, expected)
                self.assertEqual(warm.call_count, int(not flags))

    def jobs(self, db):
        return live_http.dispatch(db, 'GET', '/api/v2/patrol/health', {}, {}, feed=self.feed)['jobs']

    def test_get_on_pre_upgrade_db_creates_no_accounts_or_tables(self):
        with closing(guanshi.connect(self.path)) as db:
            before = db_backend.list_tables(db)
            self.assertEqual(self.jobs(db), dict(patrol=None, freeze=None, strategy=None, daily=None))
            self.assertEqual(db_backend.list_tables(db), before)
            self.assertEqual(db.total_changes, 0)

    def test_daily_failure_and_recovery_do_not_claim_strategy_success(self):
        guanshi.initialize(self.path)
        state = {}
        with (patch.object(guanshi, 'now', return_value=self.clock),
              patch.object(guanshi, 'collect_isolated', side_effect=RuntimeError('fixture-outage'))):
            self.assertEqual(guanshi._scheduled_tick(self.path, time(20, 30), state), 1800)
        with closing(guanshi.connect(self.path)) as db:
            failed = self.jobs(db)['daily']
            self.assertEqual((failed['status'], failed['requested'], failed['valid']), ('failed', 1, 0))
            self.assertNotIn('fixture-outage', failed['reason'])
            self.assertIsNone(self.jobs(db)['strategy'])

        def collect(path, day):
            with closing(guanshi.connect(path)) as db:
                guanshi.persist(db, snapshot(day, '2026-12-08'), mode='forward', at=guanshi.now(),
                                membership=dict(date=day, source='fixture'))

        with (patch.object(guanshi, 'now', return_value=self.clock.replace(minute=30)),
              patch.object(guanshi, 'collect_isolated', side_effect=collect)):
            self.assertEqual(guanshi._scheduled_tick(self.path, time(20, 30), state), 30)
        with closing(guanshi.connect(self.path)) as db:
            daily = self.jobs(db)['daily']
            self.assertEqual((daily['status'], daily['consecutive_misses'], daily['last_success_at']),
                             ('ok', 0, '2026-12-09 21:30:00'))
            self.assertIsNone(self.jobs(db)['strategy'])

    def seed_strategies(self, db, feed):
        workbench_v2.ensure_v2_schema(db, feed=feed)
        with db_backend.transaction(db):
            for strategy in ('low_vol_value', 'etf_rotation'):
                db.execute("""INSERT INTO v2_quant_bots(
                    name,strategy_id,status,pool,initial_cash,cash,params_json,started_date,
                    last_synced_at,peak_equity,created_at,execution_version)
                    VALUES(?,?,'active','hs300',1000000,1000000,'{}',?,?,1000000,?,'open-v2')""",
                           (strategy, strategy, feed.trade_date, feed.now_dt.isoformat(), feed.now_dt.isoformat()))

    def test_strategy_partial_failure_then_success_per_run(self):
        feed = QuantFakeFeed()
        with closing(guanshi.connect(self.path)) as db:
            self.seed_strategies(db, feed)
            with patch.object(quant_auto, 'sync_bot', side_effect=[market_feed.MarketDataError('outage'), {}]):
                stats = quant_auto.run_scheduled_sync_all_users(self.path, feed=feed)
            self.assertEqual((stats['synced'], stats['failed']), (1, 1))
            failed = self.jobs(db)['strategy']
            self.assertEqual((failed['status'], failed['requested'], failed['missing']), ('partial', 2, 1))
            self.assertIsNone(self.jobs(db)['patrol'])
            self.assertIsNone(self.jobs(db)['daily'])
            feed.now_dt = feed.now_dt.replace(minute=40)
            with patch.object(quant_auto, 'sync_bot', return_value={}):
                quant_auto.run_scheduled_sync_all_users(self.path, feed=feed)
            current = self.jobs(db)['strategy']
            self.assertEqual((current['status'], current['valid'], current['consecutive_misses']), ('ok', 2, 0))

    def check_health(self, target, schema=None):
        with closing(guanshi.connect(target, user_schema=schema)) as db:
            workbench_v2.ensure_v2_schema(db, feed=self.feed)
            scheduler_health.record(db, 'patrol', '2026-12-09 10:00:00', 3, 3)
            scheduler_health.record(db, 'patrol', '2026-12-09 10:03:00', 3, 2, '缺一条行情')
            partial = self.jobs(db)['patrol']
            self.assertEqual((partial['status'], partial['missing'], partial['consecutive_misses']), ('partial', 1, 1))
            for _ in range(2):
                scheduler_health.record(db, 'patrol', '2026-12-09 10:06:00', 3, 0, '行情不可用')
            scheduler_health.record(db, 'patrol', '2026-12-09 10:02:00', 3, 3)
            scheduler_health.record(db, 'freeze', '2026-12-09 15:12:00', 0, 0)
        with closing(guanshi.connect(target, user_schema=schema)) as db:
            jobs = self.jobs(db)
            self.assertEqual((jobs['freeze']['status'], jobs['freeze']['last_success_at']), ('idle', None))
            self.assertIsNone(jobs['daily'])
            self.assertEqual(jobs['patrol'], dict(job='patrol', status='failed', checked_at='2026-12-09 10:06:00',
                                               requested=3, valid=0, missing=3, consecutive_misses=2,
                                               reason='行情不可用', last_success_at='2026-12-09 10:00:00'))
            with self.assertRaises(InterruptedError), db_backend.transaction(db):
                scheduler_health.record(db, 'patrol', '2026-12-09 10:09:00', 3, 3)
                raise InterruptedError('中断外层事务')
            self.assertEqual(self.jobs(db), jobs)
            scheduler_health.record(db, 'patrol', '2026-12-09 10:09:00', 3, 3)
            current = self.jobs(db)['patrol']
            self.assertEqual((current['status'], current['consecutive_misses'], current['last_success_at']),
                             ('ok', 0, '2026-12-09 10:09:00'))

    def test_sqlite_health_restart_and_rollback(self):
        self.check_health(self.path)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_health_isolated_users_and_public(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            for schema in ('user_4391', 'user_4392'):
                db_backend.init_pg_user_schema(db, schema)
            before = self.jobs(db)
        self.check_health(dsn, 'user_4391')
        with closing(guanshi.connect(dsn, user_schema='user_4392')) as other:
            self.assertIsNone(self.jobs(other)['patrol'])
        with closing(guanshi.connect(dsn)) as db:
            self.assertEqual(self.jobs(db), before)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_daily_is_shared_but_failed_strategy_is_tenant_scoped(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        feed = QuantFakeFeed()
        with closing(guanshi.connect(dsn)) as db:
            users = [auth_service.ensure_admin_user(db, email=f'job-{i}@example.test',
                                                    password=secrets.token_hex(20)) for i in (1, 2)]
        first, second = (u['schema_name'] for u in users)
        with closing(guanshi.connect(dsn, user_schema=first)) as db:
            self.seed_strategies(db, feed)

        def sync(db, bot_id, *, force_rebalance, feed):
            if db.current_schema == first:
                raise market_feed.MarketDataError('fixture-outage')
            return {}

        with patch.object(quant_auto, 'sync_bot', side_effect=sync):
            quant_auto.run_scheduled_sync_all_users(dsn, feed=feed)
        with (patch.object(guanshi, 'now', return_value=self.clock),
              patch.object(guanshi, 'sync_calendar_isolated', side_effect=RuntimeError('fixture-calendar')),
              patch.object(guanshi, 'collect_isolated', side_effect=RuntimeError('fixture-outage'))):
            self.assertEqual(guanshi._scheduled_tick(dsn, time(20, 30), {}), 1800)
        with closing(guanshi.connect(dsn, user_schema=first)) as db:
            jobs = self.jobs(db)
            self.assertEqual((jobs['strategy']['status'], jobs['strategy']['missing']), ('failed', 2))
            self.assertEqual(jobs['daily']['status'], 'failed')
            self.assertNotIn('fixture-', jobs['daily']['reason'])
        with closing(guanshi.connect(dsn, user_schema=second)) as db:
            other = self.jobs(db)
            self.assertEqual(other['daily'], jobs['daily'])
            self.assertEqual((other['strategy']['status'], other['strategy']['requested']), ('idle', 0))
