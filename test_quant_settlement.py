"""自动模拟日结。对照同一组完整开盘证据一次取得和分次取得的结果。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from test_postgres_auth import temporary_workspace
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import db_backend
import guanshi
import market_feed
import quant_auto as qa
from test_quant_auto import QuantFakeFeed
import workbench_v2 as w


FIRST = '2026-11-16'
DAY = '2026-11-17'
NEXT = '2026-11-18'
ETF = 'sh.510880'
STOCK = 'sz.000858'


def fen(amount):
    value = Decimal(str(amount)) * 100
    assert value == int(value)
    return int(value)


def snapshot(db, bid):
    return {table: [dict(r) for r in db.execute(
        f'SELECT * FROM v2_quant_{table} WHERE {key}=? ORDER BY {order}', (bid,))]
        for table, key, order in [('bots', 'id', 'id'), ('positions', 'bot_id', 'code'),
                                  ('orders', 'bot_id', 'id'), ('nav', 'bot_id', 'day'),
                                  ('signals', 'bot_id', 'id')]}


class SettlementCases:
    def setUp(self):
        self.first = QuantFakeFeed()
        self.first.now_dt = self.first.now_dt.replace(hour=20, minute=30)
        self.feed = QuantFakeFeed(extra_day=True)
        # 新版风险调整双动量在原始夹具上会续持红利ETF；仅压低 DAY 收盘价至 3.60（开盘不变）以构造次日换仓信号。
        self.feed.quotes[ETF]['price'] = 3.60
        self.feed.bars_by_code[ETF][-1]['close'] = 3.60
        qa.invalidate_quant_caches()
        self.addCleanup(qa.invalidate_quant_caches)
        self.target, self.schema = self.database()
        self.db = self.enterContext(self.connect())
        w.ensure_v2_schema(self.db, feed=self.first)

    def connect(self):
        return closing(guanshi.connect(self.target, user_schema=self.schema))

    def create(self, strategy='etf_rotation', **params):
        bot = qa.create_bot(self.db, dict(strategy_id=strategy, initial_cash=100000, params=params), feed=self.first)
        self.assertEqual((bot['cash'], bot['last_run_date'], bot['total_trades']), (100000, FIRST, 0))
        return bot['id']

    def pending(self, bid, code, *, force=False):
        with patch.dict(self.feed.quotes[code], open=None):
            detail = qa.sync_bot(self.db, bid, feed=self.feed, force_rebalance=force)
        self.assertTrue(any(s['code'] == code for s in detail['pending_signals']))
        self.assertEqual(detail['last_run_date'], FIRST)
        self.assertEqual(detail['pending_close_date'], DAY)
        self.assertEqual([n['date'] for n in detail['nav_curve']], [FIRST])
        self.assertEqual({s['signal_date'] for s in detail['signals']}, {FIRST})
        row, = snapshot(self.db, bid)['bots']
        self.assertEqual((row['peak_equity'], row['max_drawdown_pct'], row['last_rebalance_date']), (100000, 0, FIRST))
        return detail

    def test_delayed_open_matches_complete_evidence(self):
        for strategy, symbol, count, cash, close, dd, excess in (
                ('etf_rotation', ETF, 2, 26167, 9642157, 3.58, -2.76),
                ('low_vol_value', STOCK, 5, 3374755, 9954355, 0.46, 0.36)):
            for mode in ('default', 'daily', 'force'):
                with self.subTest(strategy=strategy, mode=mode):
                    params = {'rebalance_days': 1} if mode == 'daily' else {}
                    normal, late = [self.create(strategy, **params) for _ in range(2)]
                    force = mode == 'force'
                    self.feed.now_dt = self.feed.now_dt.replace(hour=15, minute=30)
                    ready = qa.sync_bot(self.db, normal, feed=self.feed, force_rebalance=force)
                    self.pending(late, symbol, force=force)
                    partial = snapshot(self.db, late)
                    self.feed.now_dt = self.feed.now_dt.replace(hour=16, minute=0)
                    with self.connect() as db:
                        restored = qa.sync_bot(db, late, feed=self.feed, force_rebalance=force)
                        settled = snapshot(db, late)
                    for field in ('cash', 'market_value', 'positions', 'position_ratio_pct', 'equity',
                                  'nav_curve', 'total_return_pct', 'max_drawdown_pct', 'excess_return_pct'):
                        self.assertEqual(restored[field], ready[field], field)
                    for table, keys in [('orders', ('code', 'side', 'quantity', 'exec_price', 'amount', 'fee')),
                                        ('signals', ('signal_date', 'target_date', 'seq', 'code', 'side', 'weight',
                                                     'rank_num', 'status', 'budget_fen', 'reason'))]:
                        def rows(state):
                            return [tuple(r[k] for k in keys) for r in state[table]]
                        self.assertEqual(rows(settled), rows(snapshot(self.db, normal)))
                    for table in ('orders', 'nav'):
                        self.assertEqual(settled[table][:len(partial[table])], partial[table])
                    self.assertEqual(len(restored['orders']), count)
                    orders = restored['orders']
                    self.assertEqual(10000000 - sum(fen(o['amount']) + fen(o['fee']) for o in orders), cash)
                    self.assertEqual(fen(restored['cash']), cash)
                    value = sum(fen(Decimal(str(self.feed.quotes[o['code']]['price'])) * o['quantity']) for o in orders)
                    self.assertEqual(cash + value, close)
                    last = restored['nav_curve'][-1]
                    self.assertEqual((last['date'], fen(last['equity']), fen(restored['equity'])), (DAY, close, close))
                    self.assertEqual((last['return_pct'], restored['total_return_pct']), (-dd, -dd))
                    self.assertEqual((restored['max_drawdown_pct'], restored['excess_return_pct']), (dd, excess))
                    self.assertEqual(settled['bots'][0]['peak_equity'], 100000)
                    new = [s for s in restored['signals'] if s['signal_date'] == DAY]
                    self.assertTrue(all(s['target_date'] == NEXT and s['available_at'] == DAY + ' 16:00:00' for s in new))
                    pending = {(s['code'], s['side']) for s in restored['pending_signals']}
                    self.assertEqual((ETF, 'sell') in pending, symbol == ETF and mode != 'default')
                    self.assertNotIn((STOCK, 'buy'), pending)
                    with self.connect() as db:
                        for retry in (False, True):
                            qa.sync_bot(db, late, feed=self.feed, force_rebalance=retry)
                            self.assertEqual(snapshot(db, late), settled)
                    self.assertEqual(tuple(self.db.execute('SELECT cash, (SELECT count(*) FROM v2_orders) FROM v2_account').fetchone()),
                                     (1000000, 0))
                    print('R1', self.schema or 'sqlite', strategy, mode, cash, close, dd, excess, sorted(pending))

    def test_open_does_not_set_nav_or_drawdown(self):
        bid = self.create()
        self.feed.now_dt = self.feed.now_dt.replace(hour=10)
        opened = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertEqual(len(opened['orders']), 2)
        self.assertEqual([p['date'] for p in opened['nav_curve']], [FIRST])
        self.assertEqual(opened['max_drawdown_pct'], 0)
        self.feed.now_dt = self.feed.now_dt.replace(hour=15)
        self.feed.quotes[ETF].update(price=5, quote_at=DAY + ' 15:00:00')
        closed = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertGreater(closed['equity'], 100000)
        self.assertEqual(snapshot(self.db, bid)['bots'][0]['peak_equity'], closed['equity'])
        self.assertEqual(closed['max_drawdown_pct'], 0)
        self.assertEqual(closed['nav_curve'][-1]['equity'], closed['equity'])

    def test_earlier_missing_order_keeps_priority_over_cash(self):
        bid = self.create()
        first, second = [s['code'] for s in qa.get_bot_detail(self.db, bid, feed=self.first)['pending_signals']]
        waiting = self.pending(bid, first)
        self.assertEqual(waiting['orders'], [])
        self.assertEqual([s['code'] for s in waiting['pending_signals']], [first, second])
        self.assertIn('前序', waiting['pending_signals'][1]['decision'])
        complete = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertEqual([o['code'] for o in reversed(complete['orders'])], [first, second])
        self.assertEqual(complete['cash'], 261.67)

    def test_detail_does_not_mix_snapshots_while_fetching_quotes(self):
        bid = self.create()
        prior = self.pending(bid, ETF)
        self.assertEqual(len(prior['orders']), 1)
        quotes = self.feed.batch_quotes
        later = QuantFakeFeed(extra_day=True)
        later.quotes[ETF]['price'] = 3.60
        later.bars_by_code[ETF][-1]['close'] = 3.60
        later.now_dt = later.now_dt.replace(hour=16, minute=0)

        def finish_on_other_connection(codes):
            with self.connect() as writer:
                settled = qa.sync_bot(writer, bid, feed=later)
                self.assertEqual(settled['last_run_date'], DAY)
            return quotes(codes)

        with patch.object(self.feed, 'batch_quotes', side_effect=finish_on_other_connection):
            detail = qa.get_bot_detail(self.db, bid, feed=self.feed)
        self.assertEqual(detail, prior)
        self.assertEqual(qa.get_bot_detail(self.db, bid, feed=later)['equity'], 96421.57)

    def test_interruption_after_signal_insert_rolls_back_entire_close(self):
        bid = self.create(rebalance_days=1)
        freeze = qa._freeze_next_signals

        def interrupt(*args):
            freeze(*args)
            raise InterruptedError('中断收盘事务')

        with patch.object(qa, '_freeze_next_signals', side_effect=interrupt):
            with self.assertRaises(InterruptedError):
                qa.sync_bot(self.db, bid, feed=self.feed)
        state = snapshot(self.db, bid)
        self.assertEqual(len(state['orders']), 2)
        self.assertEqual([n['day'] for n in state['nav']], [FIRST])
        self.assertEqual({s['signal_date'] for s in state['signals']}, {FIRST})
        self.assertEqual(state['bots'][0]['max_drawdown_pct'], 0)
        with self.connect() as db:
            closed = qa.sync_bot(db, bid, feed=self.feed)
            self.assertEqual(snapshot(db, bid)['orders'], state['orders'])
        self.assertEqual(len(closed['pending_signals']), 2)
        self.assertEqual(closed['nav_curve'][-1]['equity'], 96421.57)

    def test_no_late_fill_or_retroactive_close_after_expiry(self):
        bid = self.create()
        data = self.pending(bid, ETF, force=True)
        self.feed.now_dt = self.feed.now_dt.replace(day=18, hour=10)
        result = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertEqual(result['orders'], data['orders'])
        self.assertFalse(result['pending_signals'])
        self.assertIn('expired', {s['status'] for s in result['signals']})
        self.assertEqual(result['nav_curve'], data['nav_curve'])
        self.feed.now_dt = self.feed.now_dt.replace(hour=16)
        replay = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertEqual(replay['last_run_date'], FIRST)
        self.assertEqual(replay['signals'], result['signals'])
        # 落后一天的工作线程不能把已过期的组合重新拿来结算。
        self.feed.now_dt = self.feed.now_dt.replace(day=17)
        stale = qa.sync_bot(self.db, bid, feed=self.feed, force_rebalance=True)
        self.assertEqual(stale['nav_curve'], data['nav_curve'])
        self.assertEqual(stale['signals'], result['signals'])

    def test_unconfirmed_calendar_blocks_until_resolved(self):
        with patch.object(w, 'resolve_trade_date_offset', return_value=(DAY, False)):
            bid = self.create(rebalance_days=1)
            waiting = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertTrue(all(s['target_date'] is None for s in waiting['pending_signals']))
        self.assertEqual(waiting['last_run_date'], FIRST)
        self.assertFalse(waiting['orders'])
        settled = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertEqual(settled['nav_curve'][-1]['equity'], 96421.57)
        self.assertEqual(len(settled['pending_signals']), 2)

    def test_permanent_calendar_gap_expires_without_inventing_a_target(self):
        with patch.object(w, 'resolve_trade_date_offset', return_value=(DAY, False)):
            bid = self.create()
            qa.sync_bot(self.db, bid, feed=self.feed)
            self.feed.now_dt = self.feed.now_dt.replace(day=18, hour=10)
            result = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertEqual([(s['status'], s['target_date']) for s in result['signals']], [('expired', None)] * 2)
        self.assertFalse(result['orders'])
        self.assertEqual(result['last_run_date'], FIRST)

    def test_unfinished_point_from_prior_version_is_not_a_close(self):
        bid = self.create()
        self.feed.now_dt = self.feed.now_dt.replace(hour=10)
        qa.sync_bot(self.db, bid, feed=self.feed)
        with db_backend.transaction(self.db):
            self.db.execute('UPDATE v2_quant_bots SET peak_equity=101000, max_drawdown_pct=1.02 WHERE id=?', (bid,))
            self.db.execute("""INSERT INTO v2_quant_nav(bot_id, day, equity, cash, market_value, return_pct,
                               position_count, regime_note) VALUES(?,?,99975.07,261.67,99713.4,-0.02,2,'目标日开盘模拟')""",
                            (bid, DAY))
        before = snapshot(self.db, bid)
        self.assertEqual([n['date'] for n in qa.get_bot_detail(self.db, bid, feed=self.feed)['nav_curve']], [FIRST])
        self.assertEqual(before, snapshot(self.db, bid))
        self.feed.now_dt = self.feed.now_dt.replace(hour=16)
        final = qa.sync_bot(self.db, bid, feed=self.feed)
        self.assertEqual(final['nav_curve'][-1]['equity'], 96421.57)
        frozen = snapshot(self.db, bid)
        self.assertEqual((frozen['bots'][0]['peak_equity'], final['max_drawdown_pct']), (100000, 3.58))
        with patch.dict(self.feed.quotes[ETF], open=4.8, price=5):
            qa.sync_bot(self.db, bid, feed=self.feed, force_rebalance=True)
        self.assertEqual(frozen, snapshot(self.db, bid))

    def test_close_failure_retries_without_reopening_or_losing_force(self):
        bid = self.create()
        with patch.dict(self.feed.quotes[ETF], price=None):
            with self.assertRaises(market_feed.MarketDataError):
                qa.sync_bot(self.db, bid, feed=self.feed, force_rebalance=True)
        opened = snapshot(self.db, bid)
        self.assertEqual(len(opened['orders']), 2)
        self.assertEqual([n['day'] for n in opened['nav']], [FIRST])
        self.assertEqual(opened['bots'][0]['last_run_date'], FIRST)
        self.feed.now_dt = self.feed.now_dt.replace(hour=16, minute=0)
        with self.connect() as db:
            result = qa.sync_bot(db, bid, feed=self.feed)
            self.assertEqual(snapshot(db, bid)['orders'], opened['orders'])
        self.assertEqual(result['nav_curve'][-1]['equity'], 96421.57)
        self.assertIn((ETF, 'sell'), {(s['code'], s['side']) for s in result['pending_signals']})

    def test_competing_recovery_after_pending_force(self):
        bid = self.create()
        self.pending(bid, ETF, force=True)
        self.feed.now_dt = self.feed.now_dt.replace(hour=16, minute=0)
        barrier = Barrier(2)

        def recover(_):
            with self.connect() as db:
                barrier.wait(timeout=10)
                return qa.sync_bot(db, bid, feed=self.feed)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(recover, range(2)))
        state = snapshot(self.db, bid)
        self.assertEqual(len(state['orders']), 2)
        self.assertEqual([n['equity'] for n in state['nav']], [100000, 96421.57])
        for result in results:
            self.assertEqual(result['nav_curve'][-1]['equity'], 96421.57)
            self.assertEqual(len(result['pending_signals']), 2)
            self.assertIn((ETF, 'sell'), {(s['code'], s['side']) for s in result['pending_signals']})


class SQLiteSettlement(SettlementCases, unittest.TestCase):
    def database(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return root / 'settlement.db', None

    def test_scheduler_retries_unsettled_day(self):
        bid = self.create()
        with patch.dict(self.feed.quotes[ETF], open=None):
            stats = qa.run_scheduled_sync_all_users(self.target, feed=self.feed)
        self.assertEqual(stats, {'failed': 1, 'synced': 0})
        self.feed.now_dt = self.feed.now_dt.replace(hour=16, minute=0)
        stats = qa.run_scheduled_sync_all_users(self.target, feed=self.feed)
        self.assertEqual(stats, {'failed': 0, 'synced': 1})
        self.assertEqual(snapshot(self.db, bid)['nav'][-1]['equity'], 96421.57)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
class PostgresSettlement(SettlementCases, unittest.TestCase):

    def database(self):
        target = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(target)
        return target, temporary_workspace(self, target)
