from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import db_backend
import guanshi
import market_feed
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


class RiskFreeze(unittest.TestCase):
    def test_sqlite(self):
        with tempfile.TemporaryDirectory() as root:
            self.scenario(Path(root) / 'risk.db', None)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_postgres(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            db_backend.init_pg_user_schema(db, 'user_4501')
        self.scenario(dsn, 'user_4501')

    def test_cached_snapshot_cannot_be_repriced_by_later_mutation(self):
        day = '2026-12-02'
        feed = FakeMarketFeed(datetime(2026, 12, 2, 16, tzinfo=SHANGHAI), day)
        code = 'sh.688256'
        with tempfile.TemporaryDirectory() as home, closing(guanshi.connect(Path(home) / 'pool.db')) as db:
            def scores():
                result = w.screen_pool(db, feed=feed, exclude_event_risk=True, enrich_bars=True)
                return {r['code']: (r['total_score'], r['rating']) for r in result['rows']}
            before = scores()
            original = dict(feed.quotes[code])
            feed.quotes[code].update(price=300, high=301, low=299, pct_change=-50.0)
            feed.quotes[code] = original
            self.assertEqual(scores(), before)
            frozen = w.freeze_closing_candidates(db, feed=feed, top_n=5)
            self.assertIn(code, {r['code'] for r in frozen})

    def test_auto_freeze_outage_does_not_display_yesterdays_success(self):
        feed = FakeMarketFeed(datetime(2026, 12, 8, 15, 35, tzinfo=SHANGHAI), '2026-12-08')
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / 'daily.db'
            with closing(guanshi.connect(path)) as db:
                self.assertTrue(w.freeze_closing_candidates(db, feed=feed))
            feed.advance_clock(datetime(2026, 12, 9, 15, 35, tzinfo=SHANGHAI), '2026-12-09')
            real = market_feed.MarketFeed(clock=feed._now, enable_datacenter_funda=True)
            with patch.object(real, '_get_json', side_effect=market_feed.MarketDataError('outage')), \
                    patch.object(feed, 'batch_event_risks', real.batch_event_risks):
                stats = w.run_scheduled_patrol_all_users(path, feed=feed, snapshot_eod=True)
            self.assertEqual(stats['candidate_failed'], 2)
            with closing(guanshi.connect(path)) as db:
                report = w.get_closing_candidates_report(db, feed=feed)
                self.assertEqual(report['run_status'], 'failed')
                self.assertEqual(report['risk_coverage']['status'], 'unavailable')
                self.assertEqual(report['items'], [])
                self.assertEqual(w.get_closing_candidates_report(db, feed=feed, date_str='2026-12-08')['run_status'], 'succeeded')

    def scenario(self, target, schema):
        day = '2026-12-09'
        feed = FakeMarketFeed(datetime(2026, 12, 9, 15, 35, tzinfo=SHANGHAI), day)
        status = 'unavailable'

        def evidence(codes):
            stocks = [code for code in codes if not market_feed.is_etf_code(code)]
            unknown = stocks if status == 'unavailable' else stocks[:1] if status == 'partial' else []
            return dict(status=status, checked=[c for c in stocks if c not in unknown],
                        unknown={c: '上游业务失败' for c in unknown}, excluded=[c for c in codes if c not in stocks],
                        flags={}, cached_announcements=[], rule='45日大额解禁', version='test-1',
                        fetched_at=feed._now().isoformat(), sources={})

        with patch.object(feed, 'batch_event_risks', side_effect=evidence):
            for status in ('unavailable', 'partial', 'verified'):
                with closing(guanshi.connect(target, user_schema=schema)) as db:
                    w.ensure_v2_schema(db, feed=feed)
                    if status != 'verified':
                        with self.assertRaises(market_feed.MarketDataError):
                            w.freeze_closing_candidates(db, mode='swing', top_n=3, feed=feed)
                        self.assertEqual(db.execute('SELECT count(*) FROM v2_candidate_snapshots').fetchone()[0], 0)
                        self.assertEqual(db.execute('SELECT status FROM v2_candidate_runs').fetchone()[0], 'failed')
                    else:
                        frozen = w.freeze_closing_candidates(db, mode='swing', top_n=3, feed=feed)
                        self.assertEqual(len(frozen), 3)
                    report = w.get_closing_candidates_report(db, mode='swing', date_str=day, feed=feed)
                    self.assertEqual(report['risk_coverage']['status'], status)
                    print(schema, status, json.dumps(report['risk_coverage'], ensure_ascii=False))
            with closing(guanshi.connect(target, user_schema=schema)) as db:
                raw = db.execute('SELECT risk_history_json FROM v2_candidate_runs').fetchone()[0]
                self.assertEqual([r['status'] for r in json.loads(raw)], ['unavailable', 'partial', 'verified'])
                status = 'unavailable'
                self.assertEqual(w.freeze_closing_candidates(db, mode='swing', top_n=3, feed=feed), frozen)
                self.assertEqual(db.execute('SELECT risk_history_json FROM v2_candidate_runs').fetchone()[0], raw)
                self.assertEqual(w.screen_pool(db, feed=feed)['risk_coverage']['status'], 'disabled')
                status = 'partial'
                screen = w.screen_pool(db, feed=feed, exclude_event_risk=True)
                self.assertTrue(screen['risk_coverage']['unknown'])
                self.assertTrue(screen['rows'])
                for row in screen['rows']:
                    self.assertNotIn(row['code'], screen['risk_coverage']['unknown'])
            with closing(guanshi.connect(target, user_schema=schema)) as db:
                status = 'verified'
                def all_risky(codes):
                    result = evidence(codes)
                    result['flags'] = {c: ['大额解禁'] for c in codes}
                    return result
                with patch.object(feed, 'batch_event_risks', side_effect=all_risky):
                    self.assertEqual(w.freeze_closing_candidates(db, mode='trend', feed=feed), [])
                    run = db.execute("SELECT * FROM v2_candidate_runs WHERE mode='trend'").fetchone()
                    self.assertEqual(run['status'], 'empty_valid')
                    print(schema, 'all-risk', run['risk_history_json'])
