"""P02：开盘能看到的事实与收盘后才知道的资料分开。"""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest

import guanshi
import market_feed
import quant_auto as qa
from test_quant_auto import QuantFakeFeed, _weekdays


class OpeningParity(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(guanshi.connect(root / 'parity.db')))
        qa.invalidate_quant_caches()
        self.addCleanup(qa.invalidate_quant_caches)

    def compare_first_open(self, strategy, *, shock=False, opening_scale=1):
        previous, opening = QuantFakeFeed(), QuantFakeFeed(extra_day=True)
        previous.now_dt = datetime.fromisoformat('2026-11-16T20:30:00+08:00')
        opening.now_dt = datetime.fromisoformat('2026-11-17T09:35:00+08:00')
        # 用同一份 11-16 历史和同一组原始开盘生成两条输入。后续 38 日仅供回测观察。
        replay = QuantFakeFeed()
        replay.days += _weekdays('2026-11-17', 39)
        replay.trade_date = replay.days[-1]
        replay.now_dt = datetime.fromisoformat(replay.trade_date + 'T16:00:00+08:00')
        for code, bars in replay.bars_by_code.items():
            prior = previous.quotes[code]
            bars[-1].update(pe_ttm=prior['pe_dynamic'], pb=prior['pb'], roe=prior['roe'])
            quote = opening.quotes[code]
            digits = 3 if market_feed.is_etf_code(code) else 2
            px = round(quote['open'] * opening_scale, digits)
            lo, hi = market_feed.calc_price_limits(code, prior['price'], day=opening.trade_date)
            quote.update(open=px, prev_close=prior['price'], limit_down=lo, limit_up=hi)
            if shock:
                quote.update(high=px * 3, low=px / 2, price=px * 2, volume_lots=0)
            first = dict(date=opening.trade_date, previous_close=prior['price'], open=px, tradable=True,
                         price_basis='raw', high=quote['high'], low=quote['low'], close=quote['price'],
                         volume=quote['volume_lots'], turnover_rate=quote['turnover_rate'])
            bars.append(first)
            for day in replay.days[-38:]:
                bars.append(dict(first, date=day, open=px, close=px, previous_close=px, volume=500))
        qa.invalidate_quant_caches()
        initial = 100000
        bot = qa.create_bot(self.db, dict(strategy_id=strategy, initial_cash=initial), feed=previous)
        result = qa.sync_bot(self.db, bot['id'], feed=opening)
        self.assertEqual(result['benchmark_code'], 'sh.000300')
        self.assertEqual(len(result['orders']), 2 if strategy == 'etf_rotation' else 5)
        history = qa.run_portfolio_backtest(self.db, strategy, params=result['params'], initial_cash=initial,
                                            lookback_days=40, slippage_bps=0, feed=replay)
        self.assertEqual(history['period_start'], previous.trade_date)
        self.assertEqual(history['benchmark_code'], 'sh.510300')
        self.assertEqual(history['slippage_bps'], 0)
        same_day = [o for o in reversed(history['recent_trades']) if o['trade_date'] == opening.trade_date]
        self.assertEqual(len(same_day), len(result['orders']))
        remaining = initial * 100
        fields = ('signal_date', 'trade_date', 'code', 'side', 'quantity', 'amount', 'fee')
        for trade, order in zip(same_day, reversed(result['orders']), strict=True):
            self.assertEqual([trade[k] for k in fields], [order[k] for k in fields])
            self.assertEqual(trade['open_evidence'], 'raw')
            self.assertEqual(trade['open_price'], opening.quotes[order['code']]['open'])
            self.assertEqual(trade['price'], order['exec_price'])
            self.assertEqual(trade['pnl'], order['realized_pnl'])
            sig = next(s for s in result['signals'] if s['order_id'] == order['id'])
            self.assertEqual(trade['budget_fen'], sig['budget_fen'])
            remaining -= round(order['amount'] * 100) + round(order['fee'] * 100)
            self.assertEqual(trade['cash_after_fen'], remaining)
        self.assertEqual(round(result['cash'] * 100), remaining)
        print(strategy, 'shock', shock, 'scale', opening_scale, json.dumps(same_day, ensure_ascii=False))
        return same_day

    def test_public_backtest_and_simulator_compare_like_for_like(self):
        for strategy in ('etf_rotation', 'low_vol_value'):
            with self.subTest(strategy=strategy):
                initial = self.compare_first_open(strategy)
                self.assertEqual(initial, self.compare_first_open(strategy, shock=True))
                repriced = self.compare_first_open(strategy, opening_scale=1.01)
                self.assertNotEqual([t['amount'] for t in initial], [t['amount'] for t in repriced])

    def test_rotation_uses_held_opening_values_and_does_not_borrow_close(self):
        prior = QuantFakeFeed()
        day_two = QuantFakeFeed(extra_day=True)
        days = _weekdays(prior.trade_date, 40)
        for code, q in day_two.quotes.items():
            yesterday = prior.quotes[code]['price']
            # 刻意保持黄金 ETF 在 MA20 上方，构造保留一仓、换一仓的场景。
            closing = round(yesterday * {'sh.510300': 0.93, 'sh.510500': 1.09, 'sh.518880': 1.04}.get(code, 1), 3)
            q.update(price=closing, prev_close=yesterday, tradable=True)
            day_two.bars_by_code[code] = prior.bars_by_code[code] + [dict(
                day_two.bars_by_code[code][-1], close=closing, previous_close=yesterday,
                price_basis='raw', tradable=True)]
        args = dict(strategy_id='etf_rotation', params=dict(rebalance_days=1), initial_cash=100000)
        for missing in (False, True):
            with self.subTest(missing=missing):
                qa.invalidate_quant_caches()
                bot = qa.create_bot(self.db, args, feed=prior)
                after_buy = qa.sync_bot(self.db, bot['id'], feed=day_two)
                self.assertEqual({(s['code'], s['side']) for s in after_buy['pending_signals']},
                                 {('sh.510300', 'sell'), ('sh.510500', 'buy')})
                later = QuantFakeFeed()
                later.trade_date = days[2]
                later.now_dt = datetime.fromisoformat(days[2] + 'T10:00:00+08:00')
                history = QuantFakeFeed()
                for code, q in later.quotes.items():
                    prev = day_two.quotes[code]['price']
                    price = round(prev * (1.03 if code == 'sh.518880' else 1), 3)
                    op = None if missing and code == 'sh.518880' else price
                    low, high = market_feed.calc_price_limits(code, prev, day=days[2])
                    q.update(quote_at=days[2] + ' 09:30:00', trade_date=days[2], open=op, prev_close=prev,
                             limit_up=high, limit_down=low, price=price * 3, high=price * 5, low=0.01)
                    bars = list(day_two.bars_by_code[code])
                    for date in days[2:]:
                        bars.append(dict(date=date, open=op, high=price * 5, low=0.01, close=price * 3,
                                         volume=12345, tradable=True, price_basis='raw', previous_close=prev))
                    history.bars_by_code[code] = bars
                observed = qa.sync_bot(self.db, bot['id'], feed=later)
                backtest = qa.run_portfolio_backtest(self.db, **args, slippage_bps=0, lookback_days=40, feed=history)
                fills = [t for t in reversed(backtest['recent_trades']) if t['trade_date'] == days[2]]
                trades = [o for o in reversed(observed['orders']) if o['trade_date'] == days[2]]
                self.assertEqual([o['side'] for o in trades], [] if missing else ['sell', 'buy'])
                self.assertEqual(len(fills), len(trades))
                for fill, order in zip(fills, trades, strict=True):
                    for key in ('trade_date', 'signal_date', 'side', 'code', 'quantity', 'fee', 'amount'):
                        self.assertEqual(fill[key], order[key])
                    self.assertEqual(fill['price'], order['exec_price'])
                    self.assertEqual(fill['pnl'], order['realized_pnl'])
                    sig = next(s for s in observed['signals'] if s['order_id'] == order['id'])
                    self.assertEqual(fill['budget_fen'], sig['budget_fen'])
                if fills:
                    self.assertEqual(fills[-1]['cash_after_fen'], round(observed['cash'] * 100))
                print('rotation missing', missing, json.dumps(fills, ensure_ascii=False))

    def test_default_slippage_and_chart_limitations_are_disclosed(self):
        feed = QuantFakeFeed()
        for bars in feed.bars_by_code.values():
            for row in bars:
                row['price_basis'] = 'qfq'
        result = qa.run_portfolio_backtest(self.db, 'etf_rotation', feed=feed)
        self.assertTrue(result['recent_trades'])
        self.assertEqual({row['open_evidence'] for row in result['recent_trades']}, {'adjusted_chart'})
        self.assertEqual(result['slippage_bps'], 5)
        no_slip = qa.run_portfolio_backtest(self.db, 'etf_rotation', feed=feed, slippage_bps=0)
        self.assertNotEqual(result['final_equity'], no_slip['final_equity'])
        with self.assertRaises(ValueError):
            qa.run_portfolio_backtest(self.db, 'etf_rotation', feed=feed, slippage_bps=-1)

    def test_open_status_is_independent_of_volume_close_or_later_extremes(self):
        day = '2026-06-17'  # 7 月 6 日前主板 ST 的涨跌幅限制为 5%。
        code = 'sh.600036'

        def observe(side, **changes):
            bar = dict(date=day, open=101, high=110, low=92, close=102, volume=100,
                       previous_close=100, price_basis='raw', tradable=True)
            bars = [dict(bar, date='2026-06-16', close=100), {**bar, **changes}]
            panel = qa._build_panel_from_charts({code: ('样本', bars, {})}, bench_code=code, data_source='history')
            return qa._can_fill_at_open(panel.series[code], 1, day, side)[0]

        self.assertTrue(observe('buy'))
        self.assertTrue(observe('buy', volume=0, low=0, high=500, close=None))
        self.assertFalse(observe('buy', tradable=False))
        self.assertFalse(observe('buy', open_tradable=False, tradable=True))
        self.assertFalse(observe('buy', open_tradable=None, tradable=True))
        self.assertTrue(observe('buy', open_tradable=True, tradable=False))
        self.assertFalse(observe('buy', open=None))
        self.assertFalse(observe('buy', open=0))
        self.assertFalse(observe('buy', open=110))
        self.assertTrue(observe('sell', open=110))
        self.assertTrue(observe('buy', open=90))
        self.assertFalse(observe('sell', open=90))
        self.assertFalse(observe('buy', open=105, is_st=True))
        self.assertFalse(observe('buy', open=55, previous_close=50))
