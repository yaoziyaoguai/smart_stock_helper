"""盘后和隔夜窗口用模拟交易所时钟推进，不等待真实时间。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import briefings
import action_center as center
import db_backend
import guanshi
import market_feed
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


DAYS = ('2026-09-22', '2026-09-23', '2026-09-24', '2026-09-28', '2026-09-29',
        '2026-09-30', '2026-10-08', '2026-10-09', '2026-10-12', '2026-10-13')
CODE = 'sh.600519'
ACCEPT = (200, '{"code":0}')


class Briefings(unittest.TestCase):
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 9, 22, 14, 0, tzinfo=SHANGHAI), DAYS[0])
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'window.db'
        self.db = self.enterContext(closing(guanshi.connect(self.path)))
        self.prepare(self.db)
        self.post = Mock(return_value=ACCEPT)
        self.events = []
        self.feed.stock_events = self.stock_events

    def prepare(self, db):
        w.ensure_v2_schema(db, feed=self.feed)
        with db_backend.transaction(db):
            db.execute('DELETE FROM v2_watchlist WHERE code<>?', (CODE,))
            db.execute('''INSERT INTO v2_watchlist(code,name,added_at,sort_order) VALUES(?,?,?,0)
                          ON CONFLICT(code) DO NOTHING''', (CODE, '测试标的', DAYS[0]+' 14:00:00'))

    def stock_events(self, code):
        self.assertEqual(code, CODE)
        ev = market_feed.empty_stock_events(code, self.feed._now().date().isoformat())
        ev['announcements'] = list(self.events)
        return ev

    def at(self, day, hm, *, quote_day=None, db=None):
        moment = datetime.fromisoformat(day+'T'+hm+':00+08:00')
        self.feed.advance_clock(moment, day if quote_day is None else quote_day)
        target = self.db if db is None else db
        briefings.tick(target, self.feed, http_post_fn=self.post)
        return briefings.status(target, w._now_iso(self.feed))

    def test_overnight_announcement_is_new_only_once_and_does_not_change_prior_evening(self):
        first = self.at(DAYS[0], '20:30')[0]
        self.assertEqual(first['job'], 'evening')
        self.assertEqual(first['status'], 'ok')
        self.assertTrue(first['event_id'])
        self.events.append(dict(date=DAYS[0], published_at=DAYS[0]+' 22:37:00', title='关于股东大会的公告',
                                url='https://example.invalid/notice/11'))
        morning = self.at(DAYS[1], '08:45', quote_day=DAYS[0])[0]
        self.assertEqual(morning['job'], 'morning')
        self.assertEqual(morning['status'], 'ok')
        changes = self.db.execute("SELECT * FROM v2_action_events WHERE kind='change'").fetchall()
        self.assertEqual(len(changes), 1)
        self.assertIn('新增', changes[0]['reason'])
        self.assertEqual(changes[0]['observed_at'], DAYS[1]+' 08:45:00')
        self.assertEqual(changes[0]['source_at'], DAYS[0]+' 22:37:00')
        self.assertEqual(changes[0]['evidence_ref'], self.events[0]['url'])
        refs = briefings.evidence(self.db, morning['event_id'], DAYS[1]+' 08:45:00')
        self.assertEqual([r['event_id'] for r in refs], [changes[0]['id']])
        self.assertNotIn('利好', changes[0]['reason'])
        self.assertEqual(briefings.status(self.db, DAYS[0]+' 20:31:00')[0], first)
        self.assertEqual(self.at(DAYS[1], '08:46', quote_day=DAYS[0])[0], morning)
        self.assertEqual(self.at(DAYS[2], '08:45', quote_day=DAYS[1])[0]['status'], 'unchanged')
        self.assertEqual(self.db.execute("SELECT count(*) FROM v2_action_events WHERE kind='change'").fetchone()[0], 1)
        self.post.assert_not_called()

    def subscribe(self, db, **settings):
        w.save_alert_settings(db, dict(enabled=True, channel_type='feishu',
                                        webhook_url='https://fixture.invalid/delivery'), feed=self.feed)
        center.configure(db, dict(external=True, **settings), w._now_iso(self.feed))

    def test_quiet_period_rolls_into_next_summary_and_quota_is_enforced(self):
        self.subscribe(self.db, daily_limit=1, quiet_start='20:00')
        first = self.at(DAYS[0], '20:30')[0]
        self.assertIn('静默期', first['suppression'])
        self.post.assert_not_called()
        recovered = self.at(DAYS[1], '08:45', quote_day=DAYS[0])[0]
        self.assertIn('静默期', recovered['reason'])
        self.assertEqual(recovered['delivery_status'], 'accepted')
        center.configure(self.db, {'quiet_start': '21:00'}, w._now_iso(self.feed))
        limited = self.at(DAYS[1], '20:30')[0]
        self.assertEqual(limited['status'], 'ok')
        self.assertIn('上限', limited['suppression'])
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_action_events WHERE kind='summary'").fetchone()[0], 3)

    def test_changed_plan_after_evening_is_a_morning_change_not_a_repriced_evening(self):
        self.subscribe(self.db)
        first = self.at(DAYS[0], '20:30')[0]
        self.feed.advance_clock(datetime(2026, 9, 22, 21, 11, tzinfo=SHANGHAI), DAYS[0])
        w.save_trade_plan(self.db, dict(code=CODE, direction='buy_breakout', trigger_price=1560,
                                        target_date=DAYS[1]), feed=self.feed)
        updated = self.at(DAYS[1], '08:45', quote_day=DAYS[0])[0]
        self.assertIn('计划 1 项', updated['reason'])
        self.assertEqual(updated['delivery_status'], 'accepted')
        self.assertEqual(briefings.status(self.db, DAYS[0]+' 22:00:00')[0], first)
        self.assertEqual(self.post.call_count, 2)

    def test_calendar_and_stale_quote_recovery(self):
        self.subscribe(self.db)
        for day in ('2026-09-26', '2026-10-05', '2027-01-06'):
            self.assertFalse(self.at(day, '20:30'))
        with patch.object(self.feed, 'batch_quotes', return_value={CODE: dict(
                self.feed.quotes[CODE], trade_date='2026-09-21', quote_at='2026-09-21 15:00:00')}):
            failure = self.at(DAYS[0], '20:30')[0]
            self.assertEqual((failure['status'], failure['missing']), ('retry', 1))
            self.assertIn('未核验', failure['reason'])
        self.assertEqual(self.at(DAYS[0], '20:34')[0], failure)
        self.assertEqual(self.at(DAYS[0], '20:35')[0]['delivery_status'], 'accepted')
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(briefings.status(self.db, DAYS[0]+' 20:31:00')[0], failure)

    def test_recent_windows_do_not_invent_past_runs_or_rewrite_a_close(self):
        self.subscribe(self.db, closing='15:30')
        self.at(DAYS[0], '15:30')
        evening = self.at(DAYS[0], '20:30')[0]
        self.assertEqual(evening['status'], 'unchanged')
        self.assertEqual(self.post.call_count, 1)
        self.assertFalse(self.db.execute("SELECT * FROM v2_briefing_runs WHERE job='morning'").fetchall())
        self.events.append(dict(date=DAYS[1], title='披露时刻不详', url='https://example.invalid/docs/2'))
        self.at(DAYS[1], '08:45', quote_day=DAYS[0])
        row = self.db.execute('SELECT * FROM v2_briefing_evidence').fetchone()
        self.assertEqual(row['source_at'], DAYS[1])
        self.assertEqual(row['version'], 1)
        self.events[0]['title'] = '补充公告'
        self.at(DAYS[1], '15:30')
        self.assertEqual([r[0] for r in self.db.execute('SELECT version FROM v2_briefing_evidence ORDER BY version')], [1, 2])
        self.assertEqual(briefings.evidence(self.db, row['event_id'], DAYS[0]+' 23:59:59'), [])
        self.assertEqual(briefings.evidence(self.db, row['event_id'], DAYS[1]+' 09:00:00')[0]['source_at'], DAYS[1])

    def test_unverified_source_not_inferred_safe_and_paid_model_never_called(self):
        self.subscribe(self.db)
        with patch.object(w, '_active_llm_adapter', side_effect=AssertionError), \
                patch.object(self.feed, 'stock_events', side_effect=market_feed.MarketDataError('not available')):
            current = self.at(DAYS[0], '20:30')[0]
            self.assertEqual((current['requested'], current['valid'], current['missing']), (1, 0, 1))
            self.assertEqual(self.at(DAYS[0], '20:35')[0]['event_id'], current['event_id'])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_briefing_evidence WHERE quality='pending'").fetchone()[0], 3)
        self.post.assert_not_called()
        self.assertEqual(self.at(DAYS[0], '20:40')[0]['delivery_status'], 'accepted')
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(briefings.status(self.db, DAYS[0]+' 20:38:00')[0]['status'], 'retry')

    def test_sqlite_member_has_no_local_watchlist_or_channel(self):
        self.subscribe(self.db)
        stamp = DAYS[0] + ' 20:30:00'
        center.configure(self.db, dict(enabled=True), stamp, 'user:102')
        self.feed.advance_clock(datetime.fromisoformat(stamp).replace(tzinfo=SHANGHAI), DAYS[0])
        briefings.run_scheduled(self.path, feed=self.feed, http_post_fn=self.post)
        member = briefings.status(self.db, stamp, 'user:102')[0]
        primary = briefings.status(self.db, stamp)[0]
        self.assertEqual((member['requested'], primary['requested']), (0, 1))
        self.assertNotEqual(primary['event_id'], member['event_id'])
        self.assertIsNone(member['delivery_key'])
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(briefings.evidence(self.db, primary['event_id'], stamp, 'user:102'), [])

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_concurrent_users_isolated_from_each_other_and_public(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as public:
            for schema in ('user_5231', 'user_5232'):
                db_backend.init_pg_user_schema(public, schema)
                with closing(guanshi.connect(dsn, user_schema=schema)) as db:
                    self.prepare(db)
                    self.subscribe(db)
            existing = briefings.status(public, DAYS[0]+' 20:31:00')
            self.feed.advance_clock(datetime(2026, 9, 22, 20, 30, tzinfo=SHANGHAI), DAYS[0])
            self.events.append(dict(date=DAYS[0], title='公告', url='https://example.invalid/docs/3'))
            def run(schema):
                with closing(guanshi.connect(dsn, user_schema=schema)) as db:
                    briefings.tick(db, self.feed, http_post_fn=self.post)
                    return briefings.status(db, w._now_iso(self.feed))[0]['event_id']
            with ThreadPoolExecutor(max_workers=3) as workers:
                a, b, other = workers.map(run, ['user_5231', 'user_5231', 'user_5232'])
            self.assertEqual(a, b)
            self.assertNotEqual(a, other)
            self.assertEqual(self.post.call_count, 2)
            self.assertEqual(briefings.status(public, DAYS[0]+' 20:31:00'), existing)
            for schema in ('user_5231', 'user_5232'):
                with closing(guanshi.connect(dsn, user_schema=schema)) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_briefing_runs').fetchone()[0], 1)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_alert_logs').fetchone()[0], 1)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0], 0)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_quant_orders').fetchone()[0], 0)

    def test_ten_session_ledger(self):
        self.subscribe(self.db)
        # 两个独立的新进程并发检查同一个临时库，子进程只使用本地桩。
        command = '''
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from test_briefings import FakeMarketFeed, DAYS, SHANGHAI, datetime, Mock, ACCEPT, briefings
feed = FakeMarketFeed(datetime(2026,9,22,20,30,tzinfo=SHANGHAI),DAYS[0])
sender = Mock(return_value=ACCEPT)
briefings.run_scheduled(Path(sys.argv[2]),feed=feed,http_post_fn=sender)
print(sender.call_count)
'''
        def launch(_):
            invocation = [sys.executable, '-IB', '-c', command, str(Path(__file__).parent), str(self.path)]
            result = subprocess.run(invocation, cwd=self.path.parent, check=True, timeout=30,
                                    capture_output=True, text=True, env=dict(HOME=str(self.path.parent), PATH=os.environ['PATH']))
            return int(result.stdout)
        def protected():
            return {name: [tuple(r) for r in self.db.execute(f'SELECT * FROM v2_{name}')]
                    for name in ('orders', 'positions', 'account', 'position_events', 'corp_actions_applied',
                                 'equity_curve', 'quant_orders', 'quant_bots', 'quant_positions', 'quant_nav')}
        before = protected()
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(launch, (1, 2))), [0, 1])
        for i, day in enumerate(DAYS):
            if i == 1:
                self.events.append(dict(date=DAYS[0], published_at=DAYS[0]+' 22:37:00', title='股东大会公告',
                                        url='https://example.invalid/docs/new'))
            if i:
                am = self.at(day, '08:45', quote_day=DAYS[i-1])[0]
                self.assertEqual(am['status'], 'ok' if i in (1, 6) else 'unchanged')
            self.post.return_value = ACCEPT
            if i == 1:
                self.post.return_value = (503, '')
            if i == 2:
                self.post.return_value = (200, '{"code":19024}')
            if i == 3:
                expired = self.at(day, '21:10')[0]
                self.assertEqual(expired['status'], 'expired')
                self.assertIsNone(expired['delivery_key'])
                continue
            if i == 4:
                with patch.object(self.feed, 'batch_quotes', side_effect=market_feed.MarketDataError('offline')):
                    outage = self.at(day, '20:30')[0]
                self.assertEqual(outage['status'], 'retry')
                self.assertEqual(outage['next_attempt_at'], day+' 20:35:00')
            if i in (5, 6, 7):
                center.configure(self.db, dict(external=i != 6, quiet_start='20:00' if i == 5 else '21:00'), day+' 15:00:00')
            latest = self.at(day, '20:35' if i == 4 else '20:30')[0]
            self.assertEqual(latest['status'], 'ok')
            if i == 1:
                self.assertEqual(latest['delivery_status'], 'retry')
                self.assertEqual(latest['next_attempt_at'], day+' 20:31:00')
                self.post.return_value = ACCEPT
                with closing(guanshi.connect(self.path)) as reopened:
                    retry = self.at(day, '20:31', db=reopened)[0]
                self.assertEqual(retry['event_id'], latest['event_id'])
                self.assertEqual(retry['delivery_status'], 'accepted')
                self.assertEqual(briefings.status(self.db, day+' 20:30:30')[0]['delivery_status'], 'retry')
            elif i == 2:
                self.assertEqual(latest['delivery_status'], 'failed')
            elif i in (5, 6):
                self.assertIn('静默期' if i == 5 else '未订阅', latest['suppression'])
                self.assertIsNone(latest['delivery_key'])
            else:
                self.assertEqual(latest['delivery_status'], 'accepted')
        runs = [dict(r) for r in self.db.execute('''SELECT r.day,r.job,r.attempt,r.checked_at,r.status,r.reason,
                r.requested,r.valid,r.missing,r.event_id,r.next_attempt_at,e.suppression,l.status AS receipt,
                l.attempts,l.attempt_history FROM v2_briefing_runs r LEFT JOIN v2_action_events e ON e.id=r.event_id
                LEFT JOIN v2_alert_logs l ON l.dedup_key=e.delivery_key ORDER BY r.window_at,r.attempt''')]
        self.assertEqual({r['day'] for r in runs}, set(DAYS))
        self.assertEqual(len(runs), 20)
        for r in runs:
            if r['attempt_history'] is not None:
                r['attempt_history'] = json.loads(r['attempt_history'])
        ids = [r['event_id'] for r in runs if r['event_id'] is not None]
        duplicates = len(ids) - len(set(ids))
        accepted = sum(r['receipt'] == 'accepted' for r in runs)
        rejected = sum(r['receipt'] == 'failed' for r in runs)
        missed = sum(r['status'] == 'expired' for r in runs)
        skipped = sum(r['suppression'] is not None for r in runs)
        retries = sum(r['status'] == 'retry' for r in runs)
        attempted = [r for r in runs if r['receipt'] is not None]
        self.assertEqual(len(ids), accepted + rejected + missed + skipped + retries)
        self.assertEqual((accepted,rejected,missed,skipped,retries,duplicates), (8,1,1,2,1,0))
        self.assertEqual(sum(r['attempts'] for r in attempted), self.post.call_count + 1)
        self.assertEqual(protected(), before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v2_action_events WHERE owner<>'local'").fetchone()[0], 0)
        print('S2_TIMELINE_JSON', json.dumps(dict(days=DAYS, runs=runs, accepted=accepted, failed=rejected,
              expired=missed, suppressed=skipped, pending_checks=retries, duplicates=duplicates, wrong_tenant=0,
              unaccounted=0, calls=self.post.call_count+1, ledger_before=before, ledger_after=protected()), ensure_ascii=False))
