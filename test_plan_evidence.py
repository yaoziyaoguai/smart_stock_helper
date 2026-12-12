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
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


class PlanEvidence(unittest.TestCase):
    def test_sqlite(self):
        with tempfile.TemporaryDirectory() as root:
            self.scenario(Path(root) / 'plans.db', None)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_postgres(self):
        target = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(target)
        with closing(guanshi.connect(target)) as db:
            db_backend.init_pg_user_schema(db, 'user_4601')
        self.scenario(target, 'user_4601')

    def scenario(self, target, schema):
        code, day = 'sh.600519', '2026-12-09'
        feed = FakeMarketFeed(datetime(2026, 12, 8, 16, tzinfo=SHANGHAI), '2026-12-08')
        with closing(guanshi.connect(target, user_schema=schema)) as db:
            for direction in ('buy_dip', 'buy_breakout', 'buy_dip'):
                w.save_trade_plan(db, dict(code=code, direction=direction, trigger_price=1480,
                                          stop_price=1400, quantity=100, target_date=day), feed=feed)
            feed.advance_clock(datetime(2026, 12, 9, 15, 35, tzinfo=SHANGHAI), day)
            quote = dict(feed.quotes[code], price=760, low=750, high=775)
            for incomplete in (dict(fetch_status='partial', _bonus_ok=False), dict(fetch_status='ok')):
                with patch.object(feed, 'stock_events', return_value=dict(incomplete, corporate_actions=[])):
                    w._evaluate_pending_plans(db, {code: quote}, day, feed=feed)
                row = db.execute('SELECT * FROM v2_trade_plans ORDER BY id').fetchone()
                self.assertEqual(row['outcome_status'], 'pending')
                self.assertIn('待核验', row['outcome_note'])
                self.assertIn('重查', row['outcome_note'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_alert_logs').fetchone()[0], 0)
        with closing(guanshi.connect(target, user_schema=schema)) as db:
            w.ensure_v2_schema(db, feed=feed)
            feed.events_by_code[code] = dict(fetch_status='partial', _bonus_ok=True, _announcements_ok=False,
                corporate_actions=[dict(ex_date=day, bonus_share_per_10=10, cash_div_per_10=0)])
            for _ in range(2):
                w.reconcile_corporate_actions(db, day, feed=feed)
            w._evaluate_pending_plans(db, {code: dict(quote, low=690)}, day, feed=feed)
            dip, breakout, _ = db.execute('SELECT * FROM v2_trade_plans ORDER BY id')
            self.assertEqual((dip['trigger_price'], dip['stop_price']), (740, 700))
            self.assertEqual(dip['outcome_status'], 'stopped')
            self.assertIn('先后', breakout['outcome_note'])
            history = json.loads(dip['verification_json'])
            self.assertEqual(history['original']['trigger_price'], 1480)
            self.assertEqual(history['original']['stop_price'], 1400)
            self.assertEqual(history['checks'][0]['status'], 'pending')
            self.assertEqual(history['checks'][-1]['status'], 'stopped')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_alert_logs').fetchone()[0], 0)

    def test_late_verified_decline_is_not_a_live_alert(self):
        feed = FakeMarketFeed(datetime(2026, 12, 8, 16, tzinfo=SHANGHAI), '2026-12-08')
        with tempfile.TemporaryDirectory() as root, closing(guanshi.connect(Path(root) / 'plans.db')) as db:
            w.save_trade_plan(db, dict(code='600519', direction='buy_dip', trigger_price=1480, stop_price=1400,
                                      quantity=100, target_date='2026-12-09'), feed=feed)
            feed.advance_clock(datetime(2026, 12, 10, 15, 35, tzinfo=SHANGHAI), '2026-12-10')
            bar = dict(date='2026-12-09', high=1485, low=1399, close=1401)
            with patch.object(feed, 'stock_chart', return_value={'bars': [bar]}):
                w._evaluate_pending_plans(db, {}, '2026-12-10', feed=feed)
            row = db.execute('SELECT * FROM v2_trade_plans').fetchone()
            self.assertEqual(row['outcome_status'], 'stopped')
            check = json.loads(row['verification_json'])['checks'][-1]
            self.assertTrue(check['retrospective'])
            self.assertEqual(check['checked_at'], '2026-12-10 15:35:00')
            self.assertIn('2026-12-09', row['outcome_note'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_alert_logs').fetchone()[0], 0)
