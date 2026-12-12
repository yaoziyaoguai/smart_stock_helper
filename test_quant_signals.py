from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import db_backend
import guanshi
import live_http
import quant_auto as qa
from test_quant_auto import QuantFakeFeed
import workbench_v2 as w


class SignalTimeline(unittest.TestCase):
    def setUp(self):
        self.feed = QuantFakeFeed()
        self.feed.now_dt = self.feed.now_dt.replace(hour=20, minute=30)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'quant.db'
        self.db = self.enterContext(closing(guanshi.connect(self.path)))
        qa.invalidate_quant_caches()

    def test_two_closed_baskets_do_not_spend_cash(self):
        for strategy, n in (('etf_rotation', 2), ('low_vol_value', 5)):
            bot = qa.create_bot(self.db, dict(strategy_id=strategy, initial_cash=100000), feed=self.feed)
            self.assertEqual((bot['position_count'], bot['total_trades'], bot['cash']), (0, 0, 100000))
            self.assertEqual(bot['execution_version'], 'open-v2')
            self.assertEqual(len(bot['pending_signals']), n)
            for signal in bot['pending_signals']:
                self.assertEqual((signal['signal_date'], signal['target_date']), ('2026-11-16', '2026-11-17'))
                self.assertEqual(signal['available_at'], '2026-11-16 20:30:00')
            self.assertEqual(qa.sync_bot(self.db, bot['id'], force_rebalance=True, feed=self.feed)['signals'], bot['signals'])
            before = QuantFakeFeed(extra_day=True)
            before.now_dt = before.now_dt.replace(hour=9, minute=29)
            self.assertFalse(qa.sync_bot(self.db, bot['id'], feed=before)['orders'])
        self.assertEqual(tuple(self.db.execute('SELECT cash,fill_sequence FROM v2_account').fetchone()), (1000000, 0))
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)

    def test_cancel_pause_missed_day_and_legacy_read_only(self):
        create = lambda: qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=100000), feed=self.feed)
        bot = create()
        cancelled = live_http.dispatch(self.db, 'POST', '/api/v2/quant/bots/action', {},
                                       dict(bot_id=bot['id'], action='cancel_signals'), feed=self.feed)
        self.assertEqual([s['status'] for s in cancelled['signals']], ['cancelled', 'cancelled'])
        self.assertFalse(qa.sync_bot(self.db, bot['id'], force_rebalance=True, feed=self.feed)['signals'][0]['order_id'])
        missed = create()
        qa.update_bot_status(self.db, missed['id'], 'paused', feed=self.feed)
        later = QuantFakeFeed(extra_day=True)
        later.now_dt = datetime.fromisoformat('2026-11-18T10:00:00+08:00')
        qa.update_bot_status(self.db, missed['id'], 'active', feed=later)
        late = qa.sync_bot(self.db, missed['id'], feed=later)
        self.assertEqual({s['status'] for s in late['signals']}, {'expired'})
        self.assertEqual(late['orders'], [])
        with self.db:
            self.db.execute("UPDATE v2_quant_bots SET execution_version='legacy-v1' WHERE id=?", (bot['id'],))
        prior = self.db.total_changes
        legacy = qa.sync_bot(self.db, bot['id'], feed=self.feed, force_rebalance=True)
        self.assertEqual(legacy['execution_version'], 'legacy-v1')
        with self.assertRaises(ValueError):
            qa.delete_bot(self.db, bot['id'], feed=self.feed)
        self.assertEqual(self.db.total_changes, prior)
        fresh = live_http.dispatch(self.db, 'POST', '/api/v2/quant/bots/action', {},
                                   dict(action='restart', bot_id=bot['id']), feed=self.feed)
        self.assertNotEqual(fresh['id'], bot['id'])
        self.assertEqual(fresh['predecessor_id'], bot['id'])

    def test_weekend_holiday_unknown_calendar_and_empty_regimes(self):
        for day, target in [('2026-11-13', '2026-11-16'), ('2026-09-30', '2026-10-08'), ('2026-12-31', None)]:
            with self.subTest(day=day):
                self.feed.now_dt = datetime.fromisoformat(day+'T16:10:00+08:00')
                self.feed.trade_date = day
                cursor = self.feed.now_dt.date()
                for i in reversed(range(len(self.feed.days))):
                    while cursor.weekday() >= 5:
                        cursor -= timedelta(days=1)
                    self.feed.days[i] = cursor.isoformat()
                    cursor -= timedelta(days=1)
                for bars in self.feed.bars_by_code.values():
                    for bar, sample_day in zip(bars, self.feed.days, strict=True):
                        bar['date'] = sample_day
                for quote in self.feed.quotes.values():
                    quote['trade_date'] = day
                qa.invalidate_quant_caches()
                bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation'), feed=self.feed)
                self.assertTrue(bot['pending_signals'])
                self.assertEqual({s['target_date'] for s in bot['pending_signals']}, {target})
                self.assertFalse(bot['orders'])
        fresh = QuantFakeFeed()
        qa.invalidate_quant_caches()
        for regime, note in [('risk_off', '风控空仓'), ('risk_on', '无合格标的')]:
            with patch.object(qa, '_score_universe_at', return_value=(regime, note, [])):
                bot = qa.create_bot(self.db, dict(strategy_id='low_vol_value'), feed=fresh)
            self.assertEqual(bot['regime_note'], note)
            self.assertEqual(bot['signals'], [])
            self.assertEqual(bot['orders'], [])

    def test_strategy_overview_and_order_return_do_not_post_to_manual_account(self):
        w.ensure_v2_schema(self.db, feed=self.feed)
        count = self.db.total_changes
        for path, query in (('/api/v2/quant/overview', {}), ('/api/v2/account', {'view': 'history'})):
            with self.subTest(path=path):
                live_http.dispatch(self.db, 'GET', path, query, {}, feed=self.feed)
                self.assertEqual(self.db.total_changes, count)
                self.assertFalse(self.db.execute('SELECT day FROM v2_equity_curve').fetchall())

    def test_sqlite_open_once(self):
        self.race(self.path, None)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_postgres_open_once(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            db_backend.init_pg_user_schema(db, 'user_4201')
        self.race(dsn, 'user_4201')

    def race(self, path, schema):
        def connect():
            return closing(guanshi.connect(path, user_schema=schema))
        tomorrow = QuantFakeFeed(extra_day=True)
        tomorrow.now_dt = tomorrow.now_dt.replace(hour=10, minute=0)
        with connect() as db:
            bot = qa.create_bot(db, dict(strategy_id='etf_rotation', initial_cash=100000), feed=self.feed)
            self.assertFalse(bot['orders'])
            with patch.object(w, 'queue_alert', side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    qa.sync_bot(db, bot['id'], feed=tomorrow)
            self.assertEqual(qa.get_bot_detail(db, bot['id'], feed=tomorrow)['cash'], 100000)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_quant_orders').fetchone()[0], 0)
        barrier = Barrier(2)
        def worker(force):
            with connect() as db:
                barrier.wait(timeout=5)
                return qa.sync_bot(db, bot['id'], feed=tomorrow, force_rebalance=force)['cash']
        with ThreadPoolExecutor(max_workers=2) as pool:
            cash = list(pool.map(worker, [False, True]))
        self.assertEqual(cash[0], cash[1])
        with connect() as db:
            result = qa.sync_bot(db, bot['id'], feed=tomorrow, force_rebalance=True)
            self.assertEqual(result['total_trades'], 2)
            self.assertEqual(len(result['orders']), 2)
            self.assertEqual(sum(round(o['amount'] * 100) + round(o['fee'] * 100) for o in result['orders']) + round(cash[0]*100), 10000000)
            for order in result['orders']:
                self.assertEqual((order['trade_date'], order['signal_date']), ('2026-11-17', '2026-11-16'))
                self.assertEqual(order['exec_price'], tomorrow.quotes[order['code']]['open'])
                self.assertEqual(order['created_at'], '2026-11-17 10:00:00')
                print(schema, order, 'cash', result['cash'])
            self.assertFalse(result['pending_signals'])
            self.assertEqual(db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)
