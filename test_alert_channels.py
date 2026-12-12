"""通知渠道业务回执和草稿试发；所有发送均用注入桩。"""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import db_backend
import guanshi
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


class AlertChannelTests(unittest.TestCase):
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 12, 9, 10, tzinfo=SHANGHAI), '2026-12-09')

    def test_draft_does_not_change_settings_even_on_success(self):
        with tempfile.TemporaryDirectory() as home, closing(guanshi.connect(Path(home) / 'draft.db')) as db:
            w.save_alert_settings(db, dict(enabled=True, webhook_url='https://notify.invalid/test'), feed=self.feed)
            w.send_test_alert(db, {'enabled': False}, feed=self.feed, http_post_fn=Mock(return_value=(200, '{"code":0}')))
            self.assertEqual(db.execute('SELECT enabled FROM v2_alert_settings').fetchone()[0], 1)

    def test_six_channel_receipts(self):
        import alert_channels
        examples = {
            'feishu': ({'code': 0}, {'code': 19024, 'msg': 'private'}, {'code': False}),
            'dingtalk': ({'errcode': 0}, {'errcode': 310000}, {'errcode': '0'}),
            'wecom': ({'errcode': 0}, {'errcode': 93000}, {'errcode': False}),
            'bark': ({'code': 200}, {'code': 400}, {'success': True}),
            'telegram': ({'ok': True}, {'ok': False, 'error_code': 403}, {'ok': 1}),
            'webhook': ({'ok': True}, {'ok': False}, {'ok': 'true'}),
        }
        self.assertEqual(set(examples), set(w.ALERT_CHANNELS))
        for channel, (accepted, failed, bad) in examples.items():
            with self.subTest(channel=channel):
                for code, body, expected in ((200, json.dumps(accepted), 'accepted'), (200, json.dumps(failed), 'failed'),
                                             (200, json.dumps(bad), 'unknown'), (204, '', 'unknown'), (200, '[]', 'unknown'),
                                             (200, 'not-json', 'unknown'), (200, '{}', 'unknown'), (400, '{}', 'failed'),
                                             (429, '', 'retry'), (503, json.dumps(accepted), 'retry')):
                    status, error = alert_channels.receipt(channel, code, body)
                    self.assertEqual(status, expected)
                    self.assertEqual(bool(error), expected != 'accepted')
                    self.assertNotIn('private', error)
        self.assertIn('19024', alert_channels.receipt('feishu', 200, '{"code":19024}')[1])

    def test_sqlite_drafts(self):
        with tempfile.TemporaryDirectory() as root:
            self.check_drafts(Path(root) / 'test.db', None)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_postgres_drafts(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            db_backend.init_pg_user_schema(db, 'user_4406')
        self.check_drafts(dsn, 'user_4406')

    def check_drafts(self, target, schema):
        original = dict(enabled=True, channel_type='feishu', webhook_url='https://notify.invalid/original',
                        secret_token='fixture-signature', notify_cond_trigger=True, notify_price_alert=False)
        draft = dict(enabled=False, webhook_url='https://draft.invalid/sample',
                     notify_cond_trigger=False, notify_price_alert=True)
        with closing(guanshi.connect(target, user_schema=schema)) as db:
            w.save_alert_settings(db, original, feed=self.feed)
            before = tuple(db.execute('SELECT * FROM v2_alert_settings').fetchone())
            for detached in (False, True):
                for status, code in (('failed', 19024), ('accepted', 0)):
                    with self.subTest(detached=detached, status=status):
                        sender = Mock(return_value=(200, json.dumps(dict(code=code, msg='do-not-store'))))
                        if detached:
                            result = w.send_test_alert_detached(target, draft, schema_name=schema,
                                                                feed=self.feed, http_post_fn=sender)
                        else:
                            result = w.send_test_alert(db, draft, feed=self.feed, http_post_fn=sender)
                        self.assertEqual(sender.call_count, 1)
                        url, payload, headers = sender.call_args.args
                        self.assertTrue(url == draft['webhook_url'])
                        self.assertNotIn('sign', payload)
                        self.assertNotIn('Authorization', headers)
                        self.assertEqual(result['ok'], status == 'accepted')
                        self.assertEqual(result['status'], status)
                        self.assertTrue(tuple(db.execute('SELECT * FROM v2_alert_settings').fetchone()) == before)
                        saved = result['settings']
                        self.assertTrue(saved['enabled'])
                        self.assertTrue(saved['notify_cond_trigger'])
                        self.assertFalse(saved['notify_price_alert'])
                        log = saved['recent_logs'][0]
                        self.assertEqual((log['category'], log['status'], log['attempts']), ('test', status, 1))
                        self.assertIsNone(log['read_at'])
                        self.assertIsNone(log['handled_at'])
                        self.assertIsNone(log['next_attempt_at'])
                        for private in ('do-not-store', 'fixture-signature', '/original', '/sample'):
                            self.assertNotIn(private, json.dumps(result))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM v2_alert_logs WHERE category='test'").fetchone()[0], 4)
            for invalid in (dict(secret_token='••••'), dict(webhook_url='https://draft.invalid/****'),
                            dict(notify_price_alert='false'), dict(enabled=1), dict(channel_type='other'),
                            dict(channel_type='telegram'), dict(webhook_url='http://localhost'),
                            dict(clear_secret=True, secret_token='new')):
                with self.subTest(fields=list(invalid)):
                    sender = Mock()
                    with self.assertRaises(ValueError):
                        w.send_test_alert(db, invalid, feed=self.feed, http_post_fn=sender)
                    with self.assertRaises(ValueError):
                        w.save_alert_settings(db, invalid, feed=self.feed)
                    sender.assert_not_called()
                    self.assertTrue(tuple(db.execute('SELECT * FROM v2_alert_settings').fetchone()) == before)
            for cond, price in ((False, True), (False, False), (True, True), (True, False)):
                w.save_alert_settings(db, dict(notify_price_alert=price, notify_cond_trigger=cond), feed=self.feed)
                saved = w.get_alert_settings(db, feed=self.feed)
                self.assertEqual((saved['notify_price_alert'], saved['notify_cond_trigger']), (price, cond))
            for sender, state in ((Mock(side_effect=TimeoutError('draft-private')), 'unknown'),
                                  (Mock(return_value=(503, 'draft-private')), 'failed')):
                result = w.send_test_alert(db, feed=self.feed, http_post_fn=sender)
                self.assertEqual(result['status'], state)
                self.assertFalse(result['ok'])
                self.assertIsNone(result['settings']['recent_logs'][0]['next_attempt_at'])
                self.assertNotIn('draft-private', json.dumps(result))
            cleared = w.save_alert_settings(db, dict(enabled=False, clear_webhook=True, clear_secret=True), feed=self.feed)
            self.assertFalse(cleared['has_webhook'])
            self.assertFalse(cleared['has_secret'])
