from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
from time import perf_counter
import unittest
from unittest.mock import Mock, patch

import db_backend
import guanshi
import live_http
import market_feed
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


NOW = '2026-12-09 20:30:00'


class ActionCenter(unittest.TestCase):
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 12, 9, 20, 30, tzinfo=SHANGHAI), NOW[:10])
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'board.db'
        self.db = self.enterContext(closing(guanshi.connect(self.path)))

    def get(self, db, user=None, **query):
        return live_http.dispatch(db, 'GET', '/api/v2/actions', query, {}, feed=self.feed, user=user)

    def post(self, db, body, endpoint='decision', user=None):
        return live_http.dispatch(db, 'POST', '/api/v2/actions/'+endpoint, {}, body, feed=self.feed, user=user)

    def test_empty_and_failed_are_not_interchangeable(self):
        fresh = self.get(self.db)
        self.assertFalse(fresh['items'])
        self.assertEqual(self.db.total_changes, 0)
        self.assertIsNone(fresh['last_success_at'])
        self.assertFalse(fresh['settings']['external'])
        self.assertEqual(fresh['settings']['daily_limit'], 4)
        import scheduler_health
        w.ensure_v2_schema(self.db, feed=self.feed)
        scheduler_health.record(self.db, 'patrol', NOW, 2, 0, '失联')
        changes = self.db.total_changes
        with patch.object(self.feed, 'stock_events', side_effect=AssertionError), patch.object(self.feed, 'batch_quotes', side_effect=AssertionError):
            board = self.get(self.db)
        self.assertEqual(board['health']['jobs']['patrol']['missing'], 2)
        self.assertEqual(self.db.total_changes, changes)

    def test_priority_as_of_idempotence_and_no_per_item_io(self):
        import action_center as ac
        w.ensure_v2_schema(self.db, feed=self.feed)
        measures = []
        with patch.object(self.feed, 'stock_events', side_effect=AssertionError), patch.object(self.feed, 'batch_quotes', side_effect=AssertionError):
            for n in (3, 30):
                with db_backend.transaction(self.db):
                    for i in range(n):
                        ac.emit(self.db, 'change', i, 1, code='sh.600519', observed_at=NOW, reason='公告变化')
                changes = self.db.total_changes
                sql = []
                self.db.set_trace_callback(sql.append)
                start = perf_counter()
                board = self.get(self.db)
                measures.append((n, len(sql), round((perf_counter() - start)*1000, 3)))
                self.db.set_trace_callback(None)
                self.assertEqual(self.db.total_changes, changes)
                self.assertEqual((board['total'], board['remaining']), (n, n-3))
            self.assertEqual(measures[0][1], measures[1][1])
            print('items,SQL,ms', measures)
            with db_backend.transaction(self.db):
                eid = ac.emit(self.db, 'risk', 'new', 1, code='sh.600519', observed_at=NOW, priority=0,
                              source_at='2026-12-08', valid_until='2026-12-10 15:00:00', reason='待核对持仓')
            self.assertEqual(self.get(self.db)['items'][0]['id'], eid)
            self.assertEqual(self.get(self.db, as_of='2026-12-08')['items'], [])
            self.assertIsNone(self.get(self.db, id=eid)['items'][0]['decision'])
            with self.assertRaises(guanshi.NotFound):
                self.get(self.db, user={'id':2, 'role':'member'}, id=eid)
            self.post(self.db, dict(id=eid, version=0, action='read'))
            with self.assertRaises(ValueError):
                self.post(self.db, dict(id=eid, version=0, action='skip', reason='旧标签页'))
            self.feed.advance_clock(datetime(2026,12,10,10,tzinfo=SHANGHAI),'2026-12-10')
            self.post(self.db, dict(id=eid, version=1, action='pending_reconcile'))
            self.assertEqual(self.get(self.db,id=eid,as_of='2026-12-09')['items'][0]['decision']['action'], 'read')
            self.assertEqual(self.get(self.db,id=eid)['items'][0]['decision']['action'], 'pending_reconcile')
            self.feed.advance_clock(datetime(2026,12,11,10,tzinfo=SHANGHAI),'2026-12-11')
            self.assertTrue(self.get(self.db,id=eid)['items'][0]['expired'])
            with self.assertRaises(ValueError):
                self.post(self.db, dict(id=eid, version=2, action='later', remind_at='2026-12-12 10:00:00'))
            self.assertEqual(tuple(self.db.execute('SELECT cash,fill_sequence FROM v2_account').fetchone()), (1000000,0))
            for name in ('orders','quant_orders','equity_curve','quant_nav','ai_cache'):
                self.assertFalse(self.db.execute(f'SELECT * FROM v2_{name}').fetchall())

    def test_old_card_remains_auditable_after_reprice_but_is_not_an_active_rule(self):
        body = dict(code='600519', direction='buy_breakout', trigger_price=1560, quantity=100,
                    target_date='2026-12-10', notify_on_hit=True)
        plan = live_http.dispatch(self.db,'POST','/api/v2/plans',{},body,feed=self.feed)
        first = self.get(self.db)['items'][0]
        self.feed.advance_clock(datetime(2026,12,9,20,31,tzinfo=SHANGHAI),NOW[:10])
        live_http.dispatch(self.db,'POST','/api/v2/plans/rule',{},
                           dict(action='reprice',plan_id=plan['plan_id'],trigger_price=1580),feed=self.feed)
        latest = self.get(self.db)['items']
        self.assertEqual(len(latest),2)
        self.assertTrue(self.get(self.db,id=first['id'])['items'][0]['expired'])
        self.assertEqual(self.get(self.db,as_of=NOW)['items'],[first])
        self.assertEqual(latest[0]['source_version'],'2')
        with self.assertRaises(ValueError):
            self.post(self.db,dict(id=first['id'],version=0,action='keep'))

    def test_detail_links_only_matching_plan_and_visible_risk(self):
        import action_center as ac
        w.ensure_v2_schema(self.db, feed=self.feed)
        with db_backend.transaction(self.db):
            ac.emit(self.db,'plan','12',1,code='sh.600519',observed_at=NOW,reason='今晚计划')
            ac.emit(self.db,'risk','a',1,code='sh.600519',observed_at=NOW,reason='已知事件')
            ac.emit(self.db,'risk','b',1,code='sh.600519',observed_at='2026-12-09 20:33:00',reason='事后才知')
            eid=ac.emit(self.db,'price','12',1,code='sh.600519',observed_at='2026-12-09 20:32:00',
                        reason='触及',evidence_ref='plan:12:1')
        self.feed.advance_clock(datetime(2026,12,9,20,35,tzinfo=SHANGHAI),NOW[:10])
        details = self.get(self.db, id=eid)['items'][0]
        self.assertEqual((details['plan_reason'],details['risk_note']),('今晚计划','已知事件'))

    def test_unconfirmed_entitlement_is_an_action_not_a_cash_credit(self):
        w.import_broker_positions(self.db, dict(raw_text='600519 200 1480'), feed=self.feed)
        prior = self.db.execute('SELECT cash FROM v2_account').fetchone()[0]
        self.feed.advance_clock(datetime(2026,12,10,10,tzinfo=SHANGHAI),'2026-12-10')
        action = dict(ex_date='2026-12-10',record_date='2026-12-09',bonus_share_per_10=0,cash_div_per_10=10)
        self.feed.events_by_code['sh.600519'] = dict(corporate_actions=[action])
        for _ in range(2):
            w.reconcile_corporate_actions(self.db,'2026-12-10',feed=self.feed)
        gap, = self.get(self.db,kind='reconcile')['items']
        self.assertEqual(gap['quality'], 'pending')
        self.assertEqual(self.db.execute('SELECT cash FROM v2_account').fetchone()[0], prior)
        self.feed.advance_clock(datetime(2026,12,11,10,tzinfo=SHANGHAI),'2026-12-11')
        action['pay_date']='2026-12-11'
        w.reconcile_corporate_actions(self.db,'2026-12-11',feed=self.feed)
        self.assertTrue(self.get(self.db,id=gap['id'])['items'][0]['expired'])
        self.assertFalse(self.get(self.db,id=gap['id'],as_of='2026-12-10')['items'][0]['expired'])
        self.assertEqual(self.db.execute('SELECT cash FROM v2_account').fetchone()[0], prior+200)

    def test_delivery_quota_and_cancellation(self):
        import action_center as ac
        w.ensure_v2_schema(self.db, feed=self.feed)
        w.save_alert_settings(self.db, dict(enabled=True, webhook_url='https://fixture.invalid/hooks/one'),feed=self.feed)
        for invalid in ({'daily_limit':5},{'daily_limit':True},{'evening':'88:15'},{'external':'yes'}):
            with self.assertRaises(ValueError):
                self.post(self.db, invalid, 'settings')
        self.post(self.db, dict(external=True,daily_limit=1), 'settings')
        def enqueue(idx, stamp, important=False):
            with db_backend.transaction(self.db):
                eid = ac.emit(self.db, 'summary', idx, 1, observed_at=stamp, reason='待核实今日变动')
                return ac.queue_external(self.db, eid, stamp, important=important)
        key = enqueue(1,NOW)
        self.assertTrue(key)
        self.assertIsNone(enqueue(1,NOW))
        self.assertIsNone(enqueue(2,NOW))
        self.assertTrue(enqueue(3,NOW,True))
        self.assertIsNone(enqueue(4, '2026-12-09 22:30:00'))
        self.post(self.db, dict(external=False), 'settings')
        sender = Mock(side_effect=AssertionError)
        w.resume_alerts(self.db, self.feed, http_post_fn=sender)
        self.assertFalse(sender.called)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM v2_action_events').fetchone()[0], 4)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_member_cannot_read_another_users_card_or_decide_twice(self):
        import action_center as ac
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            for schema in ('user_5201','user_5202'):
                db_backend.init_pg_user_schema(db, schema)
        with closing(guanshi.connect(dsn,user_schema='user_5201')) as db:
            w.ensure_v2_schema(db,feed=self.feed)
            with db_backend.transaction(db):
                eid=ac.emit(db,'plan',7,1,observed_at=NOW,reason='观察')
        with closing(guanshi.connect(dsn,user_schema='user_5202')) as db:
            with self.assertRaises(guanshi.NotFound):
                self.get(db,id=eid)
        barrier = Barrier(2)
        def decide(_):
            with closing(guanshi.connect(dsn,user_schema='user_5201')) as db:
                barrier.wait(timeout=5)
                try:
                    self.post(db,dict(id=eid,version=0,action='keep'))
                except ValueError as error:
                    self.assertIn('刷新',str(error))
                    return False
                return True
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(decide,range(2))),[False,True])

    def test_published_at_never_invents_a_minute(self):
        def raw(url,timeout):
            rows = [dict(title='甲', notice_date='2026-12-08', display_time='2026-12-08 22:37:00'),
                    dict(title='乙', notice_date='2026-12-08')]
            return json.dumps(dict(data={'list':rows},result={'data':[]},success=True)).encode()
        source=market_feed.MarketFeed(clock=self.feed._now,http_get=raw,enable_datacenter_funda=True)
        records=source.stock_events('sh.600519')['announcements']
        self.assertEqual({r['title']:r['published_at'] for r in records},{'甲':'2026-12-08 22:37:00','乙':None})
