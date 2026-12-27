"""计划回顾、独立提醒、盘中命中与模拟成交是四类不同的事实。"""
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import action_center
import db_backend
import guanshi
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


CODE = 'sh.600519'
DAY = '2026-12-10'


class PlanRules(unittest.TestCase):
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 12, 9, 20, 30, tzinfo=SHANGHAI), '2026-12-09')
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'plans.db'
        self.db = self.enterContext(closing(guanshi.connect(self.path)))
        w.ensure_v2_schema(self.db, feed=self.feed)

    def plan(self, **fields):
        payload = dict(code=CODE, target_date=DAY, direction='watch', trigger_price=1560,
                       rationale='只做观察，不生成委托', notify_on_hit=True)
        return w.save_trade_plan(self.db, {**payload, **fields}, feed=self.feed)

    def quote(self, time, *, price=1561, low=1510, high=1572, day=DAY):
        self.feed.advance_clock(datetime.fromisoformat(f'{day}T{time}:00+08:00'), day)
        self.feed.quotes[CODE].update(price=price, low=low, high=high)

    def test_fresh_quote_after_creation_fires_once_and_survives_restart(self):
        response = self.plan()
        row, = response['review']['plans']
        self.assertTrue(row['notify_on_hit'])
        self.assertEqual((row['rule_status'], row['plan_version']), ('active', 1))
        ledger = self.ledger()
        self.quote('10:01')
        for n in (1, 0):
            stats = w.run_scheduled_patrol_all_users(self.path, feed=self.feed)
            self.assertEqual((stats['triggered'], stats['failed']), (n, 0))
        w.get_daily_review(self.db, feed=self.feed)
        with closing(guanshi.connect(self.path)) as db:
            hit, = db.execute("SELECT * FROM v2_action_events WHERE kind='price'")
            self.assertEqual((hit['code'], hit['observed_at'], hit['source_at']),
                             (CODE, DAY+' 10:01:00', DAY+' 10:01:00'))
            self.assertIn('1561', hit['reason'])
            self.assertIn('1560', hit['reason'])
            self.assertNotIn('已买入', hit['reason'])
        self.assertEqual(ledger, self.ledger())

    def test_day_high_after_close_is_not_a_live_hit(self):
        self.plan()
        self.quote('15:35', price=1510, low=1490)
        with patch('action_center.queue_external', side_effect=AssertionError('不得补发')):
            w.run_scheduled_patrol_all_users(self.path, feed=self.feed, snapshot_eod=True)
            w.run_scheduled_patrol_all_users(self.path, feed=self.feed, snapshot_eod=True)
        event, = self.db.execute("SELECT * FROM v2_action_events WHERE kind='price'")
        self.assertIn('日线显示曾触及，盘中未确认', event['reason'])
        self.assertIn('1572', event['reason'])
        self.assertEqual(event['observed_at'], DAY+' 15:35:00')
        self.assertIsNone(event['delivery_key'])
        self.assertEqual(self.db.execute('SELECT status FROM v2_plan_reminders').fetchone()[0], 'retrospective')
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_alert_logs').fetchone()[0], 0)

    def test_only_raw_daily_range_is_historical_evidence_and_never_a_live_hit(self):
        self.plan()
        self.quote('15:35')
        bar = dict(date=DAY, open=1511, high=1572, low=1510, close=1520, price_basis='raw')
        self.feed.quotes[CODE]['quote_at'] = DAY+' 10:00:00'
        with patch.object(self.feed, 'stock_raw_day_bars', return_value=[bar]), \
                patch('action_center.queue_external', side_effect=AssertionError('不得补发')):
            w.run_scheduled_patrol_all_users(self.path, feed=self.feed, snapshot_eod=True)
        event, = self.db.execute("SELECT * FROM v2_action_events WHERE kind='price'")
        self.assertEqual(event['source_at'], DAY)
        self.assertEqual(event['quality'], 'retrospective')
        self.assertIn('日线显示曾触及，盘中未确认', event['reason'])

    def test_midday_creation_cannot_claim_morning_high_or_fill(self):
        self.quote('12:00', price=1510, low=1490)
        self.plan(direction='buy_breakout')
        self.quote('14:55', price=1510, low=1490)
        w.run_scheduled_patrol_all_users(self.path, feed=self.feed)
        self.assertFalse(self.db.execute("SELECT 1 FROM v2_action_events WHERE kind='price'").fetchall())
        self.quote('15:35', price=1510, low=1490)
        w.run_scheduled_patrol_all_users(self.path, feed=self.feed, snapshot_eod=True)
        event, = self.db.execute("SELECT * FROM v2_action_events WHERE kind='pending'")
        self.assertIn('先后', event['reason'])
        self.assertIsNone(event['delivery_key'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)
        review = w.get_daily_review(self.db, feed=self.feed)
        self.assertEqual(review['plans'][0]['outcome_status'], 'pending')

    def test_default_off_and_invalid_choice_cannot_partially_write(self):
        body = dict(code=CODE, target_date=DAY, direction='buy_dip', trigger_price=1560)
        for override in (dict(notify_on_hit='false'), dict(notify_on_hit=True, trigger_price=None)):
            with self.assertRaises(ValueError):
                w.save_trade_plan(self.db, {**body, **override}, feed=self.feed)
        with patch('action_center.emit', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.plan()
        for table in ('v2_trade_plans', 'v2_plan_reminders', 'v2_action_events'):
            self.assertEqual(self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        saved = w.save_trade_plan(self.db, body, feed=self.feed)
        self.assertFalse(saved['notify_on_hit'])
        self.assertEqual(saved['rule_status'], 'disabled')
        self.quote('10:01', price=1510)
        self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 0)

    def test_versions_cancel_messages_and_keep_independent_rule(self):
        import plan_reminders
        aid = w.create_price_alert(self.db, dict(code=CODE, rule_type='price_above', threshold=1690), feed=self.feed)['alert']['id']
        plan_id = self.plan()['plan_id']
        def change(action, **fields):
            return plan_reminders.change(self.db, dict(action=action, plan_id=plan_id, **fields), feed=self.feed)
        with self.assertRaises(ValueError):
            plan_reminders.change(self.db, dict(plan_id=plan_id, action='cancel'), owner='other', feed=self.feed)
        self.assertEqual(change('pause')['rule_status'], 'paused')
        self.assertEqual(change('reprice', trigger_price=1550)['rule_status'], 'paused')
        self.quote('09:40')
        self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 0)
        self.assertEqual(change('resume')['plan_version'], 4)
        self.quote('09:41')
        w.save_alert_settings(self.db, dict(enabled=True, channel_type='feishu', webhook_url='https://fixture.invalid/plan'), feed=self.feed)
        action_center.configure(self.db, {'external': True}, w._now_iso(self.feed))
        with patch.object(w._ALERT_EXEC, 'submit'):
            self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 1)
        self.assertEqual(self.db.execute('SELECT status FROM v2_alert_logs').fetchone()[0], 'queued')
        self.assertEqual(change('cancel')['plan_version'], 5)
        self.assertEqual(self.db.execute('SELECT status FROM v2_alert_logs').fetchone()[0], 'cancelled')
        self.assertEqual(w.list_price_alerts(self.db, feed=self.feed)[0]['id'], aid)
        self.assertEqual(w.list_price_alerts(self.db, feed=self.feed)[0]['status'], 'active')
        w.delete_trade_plan(self.db, plan_id, feed=self.feed)
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_plan_reminders WHERE retired_at IS NULL').fetchone()[0], 0)

    def test_timing_directions_and_recovery(self):
        for direction, threshold in [('buy_dip', 1510), ('buy_breakout', 1540), ('stop_loss', 1500)]:
            self.plan(direction=direction, trigger_price=threshold)
        self.feed.events_by_code[CODE] = dict(fetch_status='partial', _bonus_ok=False)
        self.quote('10:01')
        self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 0)
        self.feed.events_by_code[CODE] = dict(fetch_status='ok', _bonus_ok=True)
        self.feed.quotes[CODE]['quote_at'] = DAY + ' 09:52:00'
        self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 0)
        for minute, price in [('10:02', 1541), ('10:05', 1508), ('10:08', 1499)]:
            self.quote(minute, price=price, low=1490)
            self.assertEqual(w.run_scheduled_patrol_all_users(self.path, feed=self.feed)['triggered'], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM v2_action_events WHERE kind='price'").fetchone()[0], 3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)

    def test_both_lines_are_not_an_execution_sequence(self):
        self.plan(direction='buy_breakout', trigger_price=1560, stop_price=1500)
        self.quote('15:35', price=1510, low=1490, high=1572)
        w.run_scheduled_patrol_all_users(self.path, feed=self.feed, snapshot_eod=True)
        event, = self.db.execute("SELECT * FROM v2_action_events WHERE kind='price'")
        self.assertIn('先后未知', event['reason'])
        self.assertIsNone(event['delivery_key'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)

    def test_late_ex_date_retires_pending_delivery_and_preserves_price_history(self):
        w.save_alert_settings(self.db, dict(enabled=True, channel_type='feishu', webhook_url='https://fixture.invalid/plan'), feed=self.feed)
        action_center.configure(self.db, {'external': True}, w._now_iso(self.feed))
        self.plan()
        self.quote('10:01')
        with patch.object(w._ALERT_EXEC, 'submit'):
            w.run_scheduled_patrol_all_users(self.path, feed=self.feed)
        self.assertEqual(self.db.execute('SELECT status FROM v2_alert_logs').fetchone()[0], 'queued')
        self.feed.events_by_code[CODE] = dict(corporate_actions=[dict(ex_date=DAY, bonus_share_per_10=10, cash_div_per_10=0)])
        self.quote('10:02', price=771, low=750, high=786)
        with patch.object(w._ALERT_EXEC, 'submit', side_effect=lambda fn,*args: fn(*args)), \
                patch.object(w, '_post_webhook_json', return_value=(200, '{"code":0}')) as post:
            for _ in range(2):
                w.run_scheduled_patrol_all_users(self.path, feed=self.feed)
            self.assertEqual(post.call_count, 0)
        versions = self.db.execute('SELECT version,trigger_price FROM v2_plan_reminders ORDER BY version').fetchall()
        self.assertEqual([tuple(r) for r in versions], [(1,1560), (2,780)])
        self.assertEqual(self.db.execute('SELECT status FROM v2_alert_logs').fetchone()[0], 'cancelled')
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)

    def test_cost_mute_is_per_symbol_and_independent_alert_is_not_a_plan(self):
        w.import_broker_positions(self.db, dict(raw_text='600519 200 1800\n688256 200 700'), feed=self.feed)
        action_center.configure(self.db, {'muted_codes': [CODE]}, w._now_iso(self.feed))
        aid = w.create_price_alert(self.db, dict(code=CODE, rule_type='price_above', threshold=1560), feed=self.feed)['alert']['id']
        self.quote('10:01')
        for _ in range(2):
            w.run_scheduled_patrol_all_users(self.path, feed=self.feed)
        cost, = self.db.execute("SELECT * FROM v2_action_events WHERE kind='holding_risk'")
        self.assertEqual(cost['code'], 'sh.688256')
        self.assertIn('持仓成本', cost['reason'])
        alert, = self.db.execute("SELECT * FROM v2_action_events WHERE kind='price'")
        self.assertEqual(alert['source_id'], f'alert:{aid}')
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_plan_reminders').fetchone()[0], 0)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_competing_patrol_workers_deliver_exactly_one_action(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as admin:
            db_backend.init_pg_user_schema(admin, 'user_5202')
            db_backend.init_pg_user_schema(admin, 'user_5203')
        with closing(guanshi.connect(dsn, user_schema='user_5202')) as db:
            w.save_trade_plan(db, dict(code=CODE, target_date=DAY, direction='watch', trigger_price=1560,
                                       notify_on_hit=True), feed=self.feed)
            w.save_alert_settings(db, dict(enabled=True, channel_type='feishu', webhook_url='https://fixture.invalid/plan'), feed=self.feed)
            action_center.configure(db, {'external': True}, w._now_iso(self.feed))
        self.quote('10:01')
        barrier = Barrier(2)
        def worker(_):
            with closing(guanshi.connect(dsn, user_schema='user_5202')) as db:
                barrier.wait(timeout=8)
                return w._patrol_single_schema(db, self.feed.batch_quotes([CODE]), self.feed.market_overview(),
                          feed=self.feed, requested_codes={CODE}, corp_actions_map={CODE: []})['triggered']
        with patch.object(w._ALERT_EXEC, 'submit', side_effect=lambda fn,*args: fn(*args)), \
                patch.object(w, '_post_webhook_json', return_value=(200, '{"code":0}')) as post:
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(worker, range(2))), [0, 1])
            self.assertEqual(post.call_count, 1)
        with closing(guanshi.connect(dsn)) as admin:
            self.assertEqual(admin.execute("SELECT count(*) FROM user_5202.v2_action_events WHERE kind='price'").fetchone()[0], 1)
            self.assertEqual(admin.execute('SELECT status FROM user_5202.v2_alert_logs').fetchone()[0], 'accepted')
            self.assertEqual(admin.execute('SELECT count(*) FROM user_5203.v2_action_events').fetchone()[0], 0)
            self.assertEqual(admin.execute('SELECT count(*) FROM user_5202.v2_orders').fetchone()[0], 0)

    def test_owners_lookup_preserves_non_local_owner_across_as_of_boundary(self):
        import plan_reminders
        saved = w.save_trade_plan(
            self.db,
            dict(code=CODE, target_date=DAY, direction='watch', trigger_price=1560, notify_on_hit=True),
            feed=self.feed,
            owner='member_a',
        )
        pid = saved['plan_id']
        # as_of 早于计划提醒创建时刻时 summary 返回空，但 owners 仍精确返回 member_a，绝不误归 local。
        self.assertEqual(plan_reminders.summary(self.db, [pid], '2026-12-08 23:59:59'), {})
        self.assertEqual(plan_reminders.owners(self.db, [pid]), {pid: 'member_a'})
        with db_backend.transaction(self.db):
            self.db.execute("UPDATE v2_plan_reminders SET retired_at = '2026-12-09 21:00:00' WHERE plan_id = ?", (pid,))
        self.assertEqual(plan_reminders.summary(self.db, [pid], '2026-12-09 23:59:59'), {})
        self.assertEqual(plan_reminders.owners(self.db, [pid]), {pid: 'member_a'})

    def ledger(self):
        return {name: [tuple(r) for r in self.db.execute('SELECT * FROM v2_' + name)]
                for name in ('orders', 'positions', 'account', 'equity_curve', 'quant_bots', 'quant_orders')}
