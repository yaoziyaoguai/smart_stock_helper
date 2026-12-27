from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from threading import Barrier
import tempfile
import unittest
from unittest.mock import Mock, patch
from test_postgres_auth import temporary_workspace

import db_backend
import guanshi
import live_http
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


NOW = datetime(2026, 12, 9, 10, tzinfo=SHANGHAI)
CFG = dict(enabled=True, channel_type='feishu', webhook_url='https://fixture.invalid/one')
OK = (200, '{"code":0}')


class Delivery(unittest.TestCase):
    def setUp(self):
        self.feed = FakeMarketFeed(NOW, '2026-12-09')

    def test_sqlite_recovery(self):
        with tempfile.TemporaryDirectory() as home:
            self.scenario(Path(home) / 'delivery.db', None)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_recovery(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        for _ in range(2):
            self.scenario(dsn, temporary_workspace(self, dsn))

    def scenario(self, path, schema):
        def connect():
            return closing(guanshi.connect(path, user_schema=schema))

        def send(db, key, response):
            def stub(*args, **kw):
                self.assertFalse(db.in_transaction)
                self.assertNotIn('private position', str(args))
                return response
            return w.dispatch_alert_if_enabled(db, category='order_fill', dedup_key=key,
                                               title='private position', body='private position',
                                               feed=self.feed, http_post_fn=stub)

        def log(db, key):
            return dict(db.execute('SELECT * FROM v2_alert_logs WHERE dedup_key=?', (key,)).fetchone())

        self.feed.advance_clock(NOW, '2026-12-09')
        with connect() as db:
            w.save_alert_settings(db, CFG, feed=self.feed)
            self.assertFalse(send(db, 'bad', (200, '{"code":19024}')))
            self.assertFalse(send(db, '503', (503, 'outage')))
            self.assertEqual(log(db, '503')['next_attempt_at'], '2026-12-09 10:01:00')
            self.assertEqual(log(db, 'bad')['status'], 'failed')
            with self.assertRaises(InterruptedError):
                with db_backend.transaction(db):
                    w.queue_alert(db, 'order_fill', 'rollback', self.feed)
                    raise InterruptedError
            self.assertEqual(db.execute("SELECT count(*) FROM v2_alert_logs WHERE dedup_key='rollback'").fetchone()[0], 0)
            with db_backend.transaction(db):
                w.queue_alert(db, 'order_fill', 'crash', self.feed)
            self.assertEqual(log(db, 'crash')['status'], 'queued')
        self.feed.advance_clock(NOW + timedelta(minutes=1), '2026-12-09')
        barrier = Barrier(2)
        posted = Mock(return_value=OK)
        def worker(_):
            with connect() as db:
                barrier.wait(timeout=5)
                w.resume_alerts(db, self.feed, http_post_fn=posted)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(worker, range(2)))
        self.assertEqual(posted.call_count, 2)
        with connect() as db:
            for key in ('crash', '503'):
                row = log(db, key)
                self.assertEqual(row['status'], 'accepted')
                self.assertIsNone(row['read_at'])
                self.assertIsNone(row['handled_at'])
                self.assertNotIn('private position', str(row))
                print(schema, key, row['status'], row['attempts'], row['attempted_at'])
            live_http.dispatch(db, 'POST', '/api/v2/alerts/ack', {}, dict(id=row['id'], action='handled'), feed=self.feed)
            self.assertIsNotNone(log(db, '503')['handled_at'])
            self.assertEqual(log(db, '503')['status'], 'accepted')
            with db_backend.transaction(db):
                for key in ('lost', 'changed', 'expired'):
                    w.queue_alert(db, 'order_fill', key, self.feed)
            def interrupted(*args, **kwargs):
                raise InterruptedError('simulated stop')
            with self.assertRaises(InterruptedError):
                w.deliver_alert(db, 'lost', self.feed, http_post_fn=interrupted)
            w.save_alert_settings(db, dict(CFG, webhook_url='https://fixture.invalid/two'), feed=self.feed)
            self.feed.advance_clock(NOW + timedelta(minutes=3), '2026-12-09')
            with db_backend.transaction(db):
                db.execute("UPDATE v2_alert_logs SET expires_at='2026-12-09 10:02:00' WHERE dedup_key='expired'")
            w.resume_alerts(db, self.feed, http_post_fn=posted)
            self.assertEqual(log(db, 'lost')['status'], 'unknown')
            self.assertEqual(log(db, 'changed')['status'], 'cancelled')
            self.assertEqual(log(db, 'expired')['status'], 'expired')
            with db_backend.transaction(db):
                w.queue_alert(db, 'order_fill', 'off', self.feed)
            w.save_alert_settings(db, dict(CFG, enabled=False), feed=self.feed)
            w.resume_alerts(db, self.feed, http_post_fn=posted)
            self.assertEqual(log(db, 'off')['status'], 'cancelled')
            self.assertEqual(posted.call_count, 2)
            self.assertNotIn('fixture.invalid/one', json.dumps(w.get_alert_settings(db, feed=self.feed)))

    def test_retry_cancelled_before_finish_preserves_actual_decision(self):
        with tempfile.TemporaryDirectory() as home, closing(guanshi.connect(Path(home) / 'cancel.db')) as db:
            w.save_alert_settings(db, CFG, feed=self.feed)
            with db_backend.transaction(db):
                w.queue_alert(db, 'order_fill', 'cancel', self.feed)
            with patch("action_center.delivery_block", side_effect=[None, "用户已处理"]):
                w.deliver_alert(db, 'cancel', self.feed, http_post_fn=Mock(return_value=(429, '')))
            row = db.execute("SELECT * FROM v2_alert_logs WHERE dedup_key='cancel'").fetchone()
            last = json.loads(row["attempt_history"])[-1]
            self.assertEqual(row["status"], "cancelled")
            self.assertEqual(last["status"], "cancelled")
            self.assertIsNone(last["next_attempt_at"])

    def test_late_receipt_cannot_overwrite_unknown_and_retry_is_bounded(self):
        with tempfile.TemporaryDirectory() as home, closing(guanshi.connect(Path(home) / 'late.db')) as db:
            w.save_alert_settings(db, CFG, feed=self.feed)
            with db_backend.transaction(db):
                w.queue_alert(db, 'order_fill', 'late', self.feed)
            def delayed(*args):
                self.feed.advance_clock(NOW + timedelta(seconds=31), '2026-12-09')
                w.resume_alerts(db, self.feed, http_post_fn=Mock(side_effect=AssertionError))
                return OK
            self.assertFalse(w.deliver_alert(db, 'late', self.feed, http_post_fn=delayed))
            self.assertEqual(db.execute('SELECT status FROM v2_alert_logs').fetchone()[0], 'unknown')
            health = live_http.dispatch(db, 'GET', '/api/v2/patrol/health', {}, {}, feed=self.feed)
            self.assertEqual(health['delivery']['unknown'], 1)
            with db_backend.transaction(db):
                w.queue_alert(db, 'order_fill', 'limit', self.feed)
            post = Mock(return_value=(429, ''))
            for minute in (1, 2, 3, 7, 22, 23):
                self.feed.advance_clock(NOW + timedelta(minutes=minute), '2026-12-09')
                w.resume_alerts(db, self.feed, http_post_fn=post)
            self.assertEqual(post.call_count, 4)
            row = db.execute("SELECT * FROM v2_alert_logs WHERE dedup_key='limit'").fetchone()
            self.assertEqual(row['status'], 'failed')
            self.assertEqual([a['started_at'][11:16] for a in json.loads(row['attempt_history'])],
                             ['10:01', '10:02', '10:07', '10:22'])

    def test_alert_and_outbox_are_one_commit(self):
        with tempfile.TemporaryDirectory() as home, closing(guanshi.connect(Path(home) / 'atomic.db')) as db:
            w.save_alert_settings(db, dict(CFG, notify_price_alert=True, notify_cond_trigger=False), feed=self.feed)
            w.create_price_alert(db, dict(code='600519', rule_type='price_above', threshold=1500), feed=self.feed)
            with patch.object(w, 'queue_alert', side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    w.evaluate_price_alerts(db, self.feed.quotes, feed=self.feed)
            self.assertEqual(db.execute('SELECT status FROM v2_price_alerts').fetchone()[0], 'active')
            with patch.object(w._ALERT_EXEC, 'submit'):
                w.evaluate_price_alerts(db, self.feed.quotes, feed=self.feed)
            self.assertEqual(db.execute('SELECT status FROM v2_alert_logs').fetchone()[0], 'queued')
            self.assertEqual(db.execute('SELECT status FROM v2_price_alerts').fetchone()[0], 'triggered')

    def test_enqueue_conflict_retries_with_hash_key_on_different_event_or_target(self):
        import alert_delivery
        import hashlib
        with tempfile.TemporaryDirectory() as home, closing(guanshi.connect(Path(home) / 'conflict.db')) as db:
            w.save_alert_settings(db, CFG, feed=self.feed)
            stamp = '2026-12-09 10:00:00'
            with db_backend.transaction(db):
                first_key = alert_delivery.enqueue(db, 'order_fill', 'shared-1', stamp)
            self.assertEqual(first_key, 'shared-1')
            # 模拟并发竞态：首次 SELECT 未见已有行，直接撞 ON CONFLICT DO NOTHING，应回查并以组合哈希键重试入队。
            orig_execute = db.execute
            saw_first_select = False

            class _RaceProxy:
                def execute(self, sql, params=()):
                    nonlocal saw_first_select
                    if not saw_first_select and 'SELECT event_key,target_hash FROM v2_alert_logs' in sql:
                        saw_first_select = True
                        return orig_execute('SELECT event_key,target_hash FROM v2_alert_logs WHERE 1=0')
                    return orig_execute(sql, params)

            with db_backend.transaction(db):
                retry_key = alert_delivery.enqueue(_RaceProxy(), 'cond_trigger', 'shared-1', stamp)
            settings = db.execute('SELECT * FROM v2_alert_settings WHERE id=1').fetchone()
            expected = hashlib.sha256(f"v1:cond_trigger:shared-1:{alert_delivery._target(settings)}".encode()).hexdigest()
            self.assertEqual(retry_key, expected)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_alert_logs').fetchone()[0], 2)

    def test_due_expires_stale_backlog_without_starving_fresh_tail(self):
        import alert_delivery
        with tempfile.TemporaryDirectory() as home, closing(guanshi.connect(Path(home) / 'starve.db')) as db:
            w.save_alert_settings(db, CFG, feed=self.feed)
            with db_backend.transaction(db):
                for i in range(105):
                    alert_delivery.enqueue(db, 'order_fill', f'old-{i}', '2026-12-09 09:00:00')
                for i in range(2):
                    alert_delivery.enqueue(db, 'order_fill', f'fresh-{i}', '2026-12-09 10:00:00')
            keys = alert_delivery.due(db, '2026-12-09 10:05:00')
            self.assertEqual(keys, ['fresh-0', 'fresh-1'])
            expired_cnt = db.execute("SELECT COUNT(*) FROM v2_alert_logs WHERE status='expired'").fetchone()[0]
            self.assertEqual(expired_cnt, 105)
