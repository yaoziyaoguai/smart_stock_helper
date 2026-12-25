"""下一开盘执行：以临时实库的订单、信号和现金验证决策，不读取收盘行情。"""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import random
import tempfile
import unittest

import db_backend
import guanshi
import market_feed
import quant_auto as qa
import quant_open
from test_quant_auto import QuantFakeFeed
import workbench_v2 as w


DAY = '2026-11-17'
STAMP = DAY + ' 15:35:00'
ETF = 'sh.510300'
STOCK = 'sh.600036'


def quote(open_px, prev, **changes):
    return dict(dict(trade_date=DAY, quote_at=DAY+' 15:00:00', fetched_at=STAMP, source='fixture',
                     open=open_px, prev_close=prev, tradable=True, is_st=False), **changes)


class OpeningSources(unittest.TestCase):
    def test_eastmoney_open_is_independent_of_last_and_volume(self):
        now = datetime.fromisoformat(DAY + 'T15:35:00+08:00')
        venue_time = int(now.replace(hour=15, minute=0).timestamp())
        for last, volume, opened, stamp, expected in (
            (35.4, 1000, 35, venue_time, True), (None, 0, 35, venue_time, True),
            (40.5, 999999, None, venue_time, None), (34, 4000, 0, venue_time, None),
            (34, 4000, 35, int(now.replace(hour=9, minute=15).timestamp()), None),
            (34, 4000, 35, int(now.timestamp()) + 1, None),
        ):
            def fetch(url, timeout):
                if 'ulist.np/get' in url:
                    return json.dumps({'data': {'diff': [dict(f12='600036', f13=1, f14='样例', f2=last,
                                                         f5=volume, f17=opened, f18=34, f124=stamp)]}}).encode()
                if 'qt/stock/get' in url:
                    return json.dumps({'data': dict(f58='样例', f43=last, f47=volume,
                                                    f46=opened, f60=34, f86=stamp)}).encode()
                raise AssertionError(url)
            with self.subTest(opened=opened, volume=volume, stamp=stamp):
                feed = market_feed.MarketFeed(http_get=fetch, clock=lambda: now, enable_datacenter_funda=False)
                for q in (feed.batch_quotes([STOCK])[STOCK], feed.stock_detail(STOCK)):
                    self.assertIs(q['open_tradable'], expected)
                    self.assertEqual(q['open'], opened)
                    if volume == 0:
                        self.assertFalse(q['tradable'])

    def test_tencent_open_and_intraday_status_are_separate(self):
        from test_quote_sources import qq
        now = datetime.fromisoformat(DAY + 'T15:35:00+08:00')
        def fetch(url, timeout):
            if 'ulist.np/get' in url:
                raise market_feed.MarketDataError('primary unavailable')
            if 'qt.gtimg.cn' in url:
                return qq('20261117150000', volume='0')
            raise AssertionError(url)
        feed = market_feed.MarketFeed(http_get=fetch, clock=lambda: now, enable_datacenter_funda=False)
        item = feed.batch_quotes(['sh.600519'])['sh.600519']
        self.assertEqual((item['source'], item['open']), ('tencent', 1500))
        self.assertTrue(item['open_tradable'])
        self.assertFalse(item['tradable'])


class NextOpenCases:
    def setUp(self):
        self.db = self.connect()
        self.addCleanup(self.db.close)
        w.ensure_v2_schema(self.db)
        self.params = json.dumps(dict(single_cap_pct=55, max_positions=2, stop_loss_pct=8))
        self.new_bot()

    def new_bot(self):
        with db_backend.transaction(self.db):
            self.db.execute('''INSERT INTO v2_quant_bots(
                name,strategy_id,status,pool,initial_cash,cash,params_json,started_date,last_synced_at,
                peak_equity,created_at,execution_version)
                VALUES('隔离策略','etf_rotation','active','etf_core',100000,100000,?,'2026-11-16',?,100000,?,'open-v2')''',
                (self.params, STAMP, '2026-11-16 20:30:00'))
        self.bot = dict(self.db.execute('SELECT * FROM v2_quant_bots ORDER BY id DESC LIMIT 1').fetchone())
        self.positions = {}

    def signal(self, code, *, side='buy', weight=0.5, seq=1, available='2026-11-16 20:30:00', target=DAY):
        with db_backend.transaction(self.db):
            self.db.execute('''INSERT INTO v2_quant_signals(
                bot_id,version,signal_date,available_at,target_date,code,name,side,seq,rank_num,weight,
                params_json,reason,status,decision)
                VALUES(?,'open-v2','2026-11-16',?,?,?,?,?,?,?,?,?,'收盘入选','pending','')''',
                (self.bot['id'], available, target, code, code, side, seq, seq, weight, self.params))

    def rows(self, table):
        return [dict(r) for r in self.db.execute(f'SELECT * FROM v2_quant_{table} WHERE bot_id=? ORDER BY id',
                                                (self.bot['id'],))]

    def run_open(self, quotes, actions, stamp=STAMP):
        with db_backend.transaction(self.db):
            signals = [r for r in self.rows('signals') if r['status'] == 'pending']
            self.bot = quant_open.execute(self.db, self.bot, self.positions, signals, quotes, actions, stamp=stamp)

    def position(self, code, qty, cost, last_buy='2026-11-13'):
        with db_backend.transaction(self.db):
            self.db.execute('''INSERT INTO v2_quant_positions(
                bot_id,code,name,quantity,avg_cost,opened_date,last_buy_date,highest_price,stop_price)
                VALUES(?,?,?,?,?,'2026-11-13',?,?,?)''', (self.bot['id'], code, code, qty, cost, last_buy, cost, cost * 0.9))
        self.positions[code] = dict(self.db.execute('SELECT * FROM v2_quant_positions WHERE bot_id=? AND code=?',
                                                    (self.bot['id'], code)).fetchone())

    def test_missing_evidence_stays_unknown_until_expiry(self):
        self.signal(STOCK)
        for changes in (dict(open=None), dict(open=0), dict(open=float('nan')), dict(quote_at=None),
                        dict(quote_at=DAY+' 08:59:00'), dict(quote_at=DAY+' 15:45:00'), dict(source=None),
                        dict(trade_date='2026-11-16'), dict(tradable=None), dict(prev_close=None)):
            with self.subTest(changes=changes):
                self.run_open({STOCK: quote(35, 34, **changes)}, {STOCK: []})
                self.assertEqual(self.rows('signals')[0]['status'], 'pending')
        self.run_open({STOCK: quote(35, 34)}, {})
        self.assertIn('权益', self.rows('signals')[0]['decision'])
        self.run_open({STOCK: quote(35, 34)}, {STOCK: []}, '2026-11-18 10:00:00')
        self.assertEqual(self.rows('signals')[0]['status'], 'expired')
        self.assertFalse(self.rows('orders'))
        self.assertEqual(self.bot['cash'], 100000)

    def test_unknown_at_open_never_uses_end_of_day_tradability(self):
        self.signal(STOCK)
        self.signal(ETF, seq=2)
        self.run_open({STOCK: quote(35, 34, open_tradable=None),
                       ETF: quote(4.746, 4.76, open_tradable=False)}, {STOCK: []})
        self.assertEqual([r['status'] for r in self.rows('signals')], ['pending', 'rejected'])
        self.assertFalse(self.rows('orders'))
        self.run_open({STOCK: quote(35, 34, open_tradable=True, tradable=False)}, {STOCK: []})
        order, = self.rows('orders')
        self.assertEqual((order['code'], order['exec_price']), (STOCK, 35))

    def test_signal_cannot_arrive_after_open_or_guess_a_trading_day(self):
        self.signal(ETF, available=DAY+' 09:30:01')
        self.signal(STOCK, target=None)
        self.signal('sh.510500', target='2026-11-16')
        self.run_open({ETF: quote(4.746, 4.76), STOCK: quote(35, 34)}, {STOCK: []})
        delayed, unknown, same_day = self.rows('signals')
        self.assertEqual((delayed['status'], unknown['status'], same_day['status']), ('expired', 'pending', 'expired'))
        self.assertIn('日历', unknown['decision'])
        self.assertFalse(self.rows('orders'))

    def test_limit_halt_budget_and_current_shares(self):
        for code in (STOCK, ETF, 'sh.688256'):
            self.signal(code)
        self.position('sz.000333', 100, 20, DAY)
        self.position('sh.600519', 200, 1600)
        self.signal('sz.000333', side='sell', weight=0)
        self.signal('sh.600519', side='sell', weight=0)
        quotes = {STOCK: quote(37.4, 34), ETF: quote(5, 5, tradable=False), 'sh.688256': quote(600, 590),
                  'sz.000333': quote(20, 20), 'sh.600519': quote(1350, 1500)}
        self.run_open(quotes, {c: [] for c in quotes})
        results = {s['code']: s for s in self.rows('signals')}
        for code, reason in ((STOCK, '涨停'), (ETF, '停牌'), ('sz.000333', 'T+1'), ('sh.600519', '跌停')):
            self.assertEqual(results[code]['status'], 'rejected')
            self.assertIn(reason, results[code]['decision'])
        self.assertEqual(results['sh.688256']['status'], 'rejected')
        self.assertFalse(self.rows('orders'))
        self.assertEqual(len(self.positions), 2)

    def test_insufficient_budget_and_cap_are_not_redistributed(self):
        self.signal('sh.688256', weight=0.1)
        self.signal(ETF, weight=0.9, seq=2)
        self.run_open({'sh.688256': quote(600, 590), ETF: quote(5, 5)}, {'sh.688256': []})
        rejected, filled = self.rows('signals')
        self.assertEqual((rejected['status'], rejected['budget_fen']), ('rejected', 1000000))
        self.assertEqual((filled['status'], filled['budget_fen']), ('filled', 5500000))
        self.assertEqual(self.positions[ETF]['quantity'], 11000)
        self.assertEqual(self.bot['cash'], 44986.25)

    def test_backtest_and_simulation_follow_same_public_basket_at_open(self):
        feed = QuantFakeFeed(extra_day=True)
        params = {'max_positions': 2, 'single_cap_pct': 40.0}
        qa.invalidate_quant_caches()
        self.addCleanup(qa.invalidate_quant_caches)
        bt = qa.run_portfolio_backtest(self.db, 'etf_rotation', params=params, initial_cash=100000,
                                       lookback_days=40, feed=feed)
        day, tomorrow = feed.days[-40:-38]
        past = QuantFakeFeed(extra_day=True)
        past.now_dt = datetime.fromisoformat(day+'T20:30:00+08:00')
        past.trade_date = day
        for code, bars in past.bars_by_code.items():
            del bars[-39:]
            past.quotes[code].update(trade_date=day, price=bars[-1]['close'], quote_at=day+' 15:00:00')
        live = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=100000, params=params), feed=past)
        feed.now_dt = datetime.fromisoformat(tomorrow+'T10:00:00+08:00')
        feed.trade_date = tomorrow
        for code, bars in feed.bars_by_code.items():
            feed.quotes[code].update(trade_date=tomorrow, open=bars[-39]['open'], prev_close=bars[-40]['close'],
                                     quote_at=tomorrow+' 09:30:00', limit_up=None, limit_down=None)
        result = qa.sync_bot(self.db, live['id'], feed=feed)
        actual = [(r['code'], r['side'], r['quantity'], r['exec_price'], r['fee']) for r in result['orders']]
        historical = [(r['code'], r['side'], r['quantity'], r['price'], r['fee'])
                      for r in bt['recent_trades'] if r['signal_date'] == day]
        print('comparison', day, tomorrow, 'backtest', historical, 'open-v2', actual)
        self.assertEqual([(r['signal_date'], r['trade_date']) for r in result['orders']], [(day, tomorrow)] * 3)
        # single_cap_pct=40% 下两只风险 ETF 各占 40%，余仓 20% 自动切入国债 ETF（511010）；回测计入万五滑点。
        self.assertEqual(actual, [
            ('sh.511010', 'buy', 100, 143.85, 5.0),
            ('sh.510500', 'buy', 5200, 7.583, 9.86),
            ('sh.518880', 'buy', 4200, 9.411, 9.88),
        ])
        self.assertEqual(historical, [
            ('sh.511010', 'buy', 100, 143.922, 5.0),
            ('sh.510500', 'buy', 5200, 7.587, 9.86),
            ('sh.518880', 'buy', 4200, 9.416, 9.89),
        ])
        self.assertEqual(result['cash'], 6632.46)
        self.assertEqual((qa.BENCHMARK_CODE, result['benchmark_code']), ('sh.510300', 'sh.000300'))
        for code, side, qty, px, fee in historical:
            self.assertEqual(side, 'buy')
            raw = feed.quotes[code]['open']
            self.assertEqual(px, round(raw * 1.0005, 3))
            self.assertEqual(fee, max(5, round(raw * 1.0005 * qty * 0.00025, 2)))
        for code, side, qty, px, fee in actual:
            self.assertEqual(px, feed.quotes[code]['open'])
            self.assertEqual(fee, max(5, round(px * qty * 0.00025, 2)))

    def test_sells_release_cash_before_buys_and_use_book_cost(self):
        self.bot['cash'] = 2000
        self.position(STOCK, 200, 30.025)
        self.signal(ETF, weight=0.55)
        self.signal(STOCK, side='sell', weight=0, seq=2)
        self.run_open({STOCK: quote(35, 34), ETF: quote(4.746, 4.76)}, {STOCK: []})
        sold, bought = self.rows('orders')
        self.assertEqual((sold['side'], sold['amount'], sold['fee'], sold['realized_pnl']), ('sell', 7000, 8.57, 986.43))
        self.assertEqual((bought['side'], bought['quantity'], bought['amount'], bought['fee']), ('buy', 1000, 4746, 5))
        self.assertEqual((self.bot['cash'], self.bot['realized_pnl']), (4240.43, 986.43))
        self.assertEqual((self.bot['win_trades'], self.bot['closed_trades'], self.bot['total_trades']), (1, 1, 2))
        self.assertEqual(list(self.positions), [ETF])
        print('sell-then-buy', [r['evidence_json'] for r in self.rows('signals')])

    def test_verified_bonus_precedes_sale_and_applies_once(self):
        self.position(STOCK, 200, 60)
        self.signal(STOCK, side='sell', weight=0)
        actions = {STOCK: [dict(ex_date=DAY, bonus_share_per_10=10, cash_div_per_10=10)]}
        quote_map = {STOCK: quote(31, 30)}
        self.run_open(quote_map, {})
        self.assertFalse(self.rows('orders'))
        self.run_open(quote_map, actions)
        self.run_open(quote_map, actions)
        order, = self.rows('orders')
        self.assertEqual((order['quantity'], order['amount'], order['fee'], order['realized_pnl']), (400, 12400, 11.32, 588.68))
        self.assertEqual(self.bot['cash'], 112588.68)
        action, = self.db.execute('SELECT post_qty, cash_credited FROM v2_corp_actions_applied WHERE scope_key=?',
                                  (f"bot:{self.bot['id']}",))
        self.assertEqual(tuple(action), (400, 200))

    def test_minimum_commission_reduces_quantity_when_cash_is_tight(self):
        self.bot['cash'] = 1000
        self.signal('sh.511010', weight=1)
        self.run_open({'sh.511010': quote(0.996, 1)}, {})
        order, = self.rows('orders')
        self.assertEqual((order['quantity'], order['amount'], order['fee'], self.bot['cash']), (900, 896.4, 5, 98.6))

    def test_bond_etf_preserves_target_weight_and_can_release_funds(self):
        code = 'sh.511010'
        self.bot['cash'] = 0
        self.position(code, 1000, 99.50, DAY)
        self.signal(code, side='sell', weight=0.60)
        self.run_open({code: quote(100, 100)}, {})
        order, = self.rows('orders')
        self.assertEqual((order['quantity'], order['fee'], order['realized_pnl']), (400, 10, 190))
        self.assertEqual(self.bot['cash'], 39990)
        self.assertEqual(self.positions[code]['quantity'], 600)
        self.assertEqual(self.positions[code]['avg_cost'], 99.50)

    def test_bond_etf_buy_targets_total_not_an_additional_weight(self):
        code = 'sh.511010'
        self.bot['cash'] = 80000
        self.position(code, 200, 99.50)
        self.signal(code, weight=0.70)
        self.run_open({code: quote(100, 100)}, {})
        order, = self.rows('orders')
        self.assertEqual((order['quantity'], order['fee']), (500, 12.50))
        self.assertEqual(self.bot['cash'], 29987.50)
        self.assertEqual(self.positions[code]['quantity'], 700)
        self.assertAlmostEqual(self.positions[code]['avg_cost'] * 700, 69912.5)

    def test_future_quotes_do_not_change_open_while_new_open_changes_size(self):
        rng = random.Random(20261117)
        for open_px, expected in ((4.746, (10500, 49833, 12.46, 50154.54)), (4.8, (10400, 49920, 12.48, 50067.52))):
            for _ in range(4):
                self.new_bot()
                self.signal(ETF)
                raw = quote(open_px, 4.76, high=rng.uniform(5, 50), low=rng.uniform(0.1, 4),
                            price=rng.uniform(0.1, 50), volume_lots=rng.randint(0, 1000000))
                self.run_open({ETF: raw}, {})
                order, = self.rows('orders')
                self.assertEqual((order['quantity'], order['amount'], order['fee'], self.bot['cash']), expected)

    def test_premature_signal_and_partial_limits_cannot_authorize_a_trade(self):
        self.signal(ETF, available='2026-11-16 14:59:59')
        self.signal(STOCK, seq=2)
        self.run_open({ETF: quote(4.746, 4.76), STOCK: quote(35, 34, limit_up=0)}, {STOCK: []})
        early, incomplete = self.rows('signals')
        self.assertEqual(early['status'], 'rejected')
        self.assertEqual(incomplete['status'], 'pending')
        self.assertFalse(self.rows('orders'))

    def test_next_open_uses_raw_price_and_preserves_balance(self):
        self.signal(ETF)
        raw = quote(4.746, 4.76, high=5000, low=0.001, price=1234, volume_lots=0)
        self.run_open({ETF: raw}, {}, DAY+' 09:29:59')
        self.assertEqual(self.rows('orders'), [])
        self.run_open({ETF: raw}, {})
        self.run_open({ETF: quote(4.66, 4.76)}, {})
        order, = self.rows('orders')
        signal, = self.rows('signals')
        self.assertEqual((order['signal_date'], order['trade_date'], order['created_at']), ('2026-11-16', DAY, STAMP))
        self.assertEqual((order['exec_price'], order['quantity'], order['amount'], order['fee']), (4.746, 10500, 49833, 12.46))
        self.assertEqual((self.bot['cash'], self.bot['total_trades']), (50154.54, 1))
        self.assertAlmostEqual(self.positions[ETF]['avg_cost'] * 10500, 49845.46)
        self.assertEqual((signal['status'], signal['order_id'], signal['budget_fen']), ('filled', order['id'], 5000000))
        self.assertIn('事后模拟撮合', signal['decision'])
        evidence = json.loads(signal['evidence_json'])
        self.assertEqual((evidence['cash_before_fen'], evidence['cash_after_fen']), (10000000, 5015454))
        self.assertEqual(self.db.execute('SELECT count(*) FROM v2_orders').fetchone()[0], 0)
        print('next-open', signal['evidence_json'])


class SQLiteOpen(NextOpenCases, unittest.TestCase):
    def connect(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return guanshi.connect(root / 'next-open.db')


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
class PostgresOpen(NextOpenCases, unittest.TestCase):
    def connect(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            db_backend.init_pg_user_schema(db, 'user_4207')
        return guanshi.connect(dsn, user_schema='user_4207')
