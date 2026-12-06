"""针对实盘日历、排序、逐日市值、未成交及证据时点的回归测试。"""
import unittest
import json
from datetime import date, timedelta

from live_quant import backtest, compact_day, compare_allocation, auto_allocation_plan, rank_day, _target_weights


def stock(code='sh.600001', prices=None):
    closes = list(range(1, 122)) if prices is None else prices
    return dict(code=code, name=code, open=10., high=11., low=9., close=10.,
                volume=1000, previous_close=10., tradable=True, is_st=False, closes=closes)


def series(n):
    days = []
    for i in range(n):
        now = date(2020, 1, 1) + timedelta(days=i)
        days.append(dict(date=now.isoformat(), previous_trading_date=(now-timedelta(days=1)).isoformat(),
                         universe='测试', source='固定样本', stocks=[stock()]))
    return days


class RankingTests(unittest.TestCase):
    def test_calendar_anchors_are_not_replaced_with_earlier_trades(self):
        days = series(8)
        dates = [d['date'] for d in days]
        day = days[-1]
        day['market_dates'] = dates
        row = day['stocks'][0]
        row['history'] = [dict(date=d, adjusted_close=100+i) for i, d in enumerate(dates)]
        row['closes'] = [x['adjusted_close'] for x in row['history']]
        # 7日收盘与2日收盘相隔5个交易日，中途一根缺失不改变两端的日期。
        del row['history'][4]
        self.assertAlmostEqual(rank_day(day)['5'][0]['score'], (107/102-1)*100, places=5)
        del row['history'][2]
        self.assertEqual(rank_day(day)['5'], [])
        self.assertEqual(rank_day(compact_day(day))['5'], [])

    def test_eligible_and_deterministic_and_horizon_specific(self):
        day = series(1)[0]
        day['stocks'] = [stock('B'), stock('A'), stock('NEW', [2.] * 6),
                         dict(stock('STOP'), tradable=False), dict(stock('ST'), is_st=True)]
        ranks = rank_day(day)
        self.assertEqual([r['code'] for r in ranks['5']], ['A', 'B', 'NEW'])
        self.assertEqual([r['code'] for r in ranks['120']], ['A', 'B'])
        self.assertEqual(ranks['120'][0]['score'], 12000.)
        self.assertTrue(all(r['decision'] == 'watch' for rows in ranks.values() for r in rows))
        self.assertEqual(rank_day(day, backtest([])), ranks)
        with self.assertRaises(ValueError):
            rank_day(day, {'win_rate': 1})

    def test_nonconsecutive_dates_never_become_single_sessions(self):
        days = series(3)
        with self.assertRaisesRegex(ValueError, '不连续'):
            backtest([days[0], days[2]])
        with self.assertRaisesRegex(ValueError, '重复'):
            backtest([days[0], days[0]])
        days[2]['source'] = '其他'
        with self.assertRaisesRegex(ValueError, '来源'):
            backtest(days)


class ExecutionTests(unittest.TestCase):
    def test_compact_roundtrip_preserves_replay_and_corporate_action_pause(self):
        days = series(11)
        for i, day in enumerate(days):
            stock_row = day['stocks'][0]
            stock_row['history'] = [{'date': day['date']}]
            # 分红时原始收盘不变，后复权序列含再投资收益。
            stock_row['adjusted_close'] = 20. if i < 3 else 22.
            stock_row['back_adjust_factor'] = 2. if i < 3 else 2.2
        compact = json.loads(json.dumps([compact_day(d) for d in days]))
        self.assertNotIn('history', compact[0]['stocks'][0])
        self.assertNotIn('closes', compact[0]['stocks'][0])
        self.assertEqual(rank_day(compact[0]), rank_day(days[0]))
        self.assertEqual(backtest(compact), backtest(days))
        self.assertEqual(backtest(compact)['horizons']['5']['coverage_lost_on'], days[3]['date'])
        self.assertIsNone(backtest(compact)['horizons']['5']['net_return'])

    def test_equal_cap_roundtrip_fee_and_daily_drawdown(self):
        days = series(7)
        days[2]['stocks'][0].update(close=8., low=7.)
        days[3]['stocks'][0].update(previous_close=8.)
        result = backtest(days)['horizons']['5']
        p = result['periods'][0]
        leg = p['legs'][0]
        self.assertEqual(p['status'], 'complete')
        self.assertEqual(leg['quantity'], 2400)
        self.assertEqual(leg['entry_date'], days[1]['date'])
        self.assertEqual(leg['exit_date'], days[6]['date'])
        self.assertAlmostEqual(leg['fees'], 48.)
        self.assertAlmostEqual(p['net_return'], -48/100000)
        self.assertGreater(result['max_drawdown'], 0.048)
        self.assertAlmostEqual(result['equity_curve'][-1]['equity'], 99952.)
        self.assertAlmostEqual(result['marked_net_return'], result['net_return'])

    def test_reference_close_handles_ex_rights(self):
        days = series(7)
        for day in days[2:]:
            day['stocks'][0].update(open=5., high=5.5, low=4.5, close=5., previous_close=5.)
        self.assertEqual(backtest(days)['horizons']['5']['periods'][0]['status'], 'unresolved')
        self.assertIsNone(backtest(days)['horizons']['5']['net_return'])

    def test_buy_lock_is_cash_and_sell_lock_defers_next_signal(self):
        days = series(12)
        days[1]['stocks'][0].update(open=11., high=11.)
        first = backtest(days)['horizons']['5']['periods'][0]
        self.assertEqual(first['legs'][0]['status'], 'unfilled')
        self.assertEqual(first['net_return'], 0)
        days[1]['stocks'][0].update(open=10.)
        days[6]['stocks'][0].update(open=9., low=9., previous_close=10.)
        periods = backtest(days)['horizons']['5']['periods']
        self.assertEqual(periods[0]['exit_date'], days[7]['date'])
        self.assertEqual(periods[1]['signal_date'], days[7]['date'])
        self.assertEqual(periods[1]['entry_date'], days[8]['date'])

    def test_same_open_different_afternoon_has_identical_execution(self):
        # 高开 1 分且全天最高即为开盘价（非涨停）时，买卖结果不受午后高低点影响。
        results = []
        for high_p, low_p in ((7.72, 7.65), (7.73, 7.65)):
            days = series(8)
            for d in days:
                d['stocks'][0].update(code='sh.600011', name='华能国际', open=7.71, high=7.80, low=7.65,
                                      close=7.71, previous_close=7.71)
            days[1]['stocks'][0].update(open=7.72, high=high_p, low=low_p, close=7.66, previous_close=7.71)
            days[2]['stocks'][0].update(previous_close=7.66)
            days[6]['stocks'][0].update(open=7.70, high=7.75, low=7.70, close=7.74, previous_close=7.71)
            results.append(backtest(days)['horizons']['5']['periods'][0])
        self.assertEqual(results[0]['status'], 'complete')
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]['legs'][0]['entry_price'], 7.72)
        self.assertEqual(results[0]['legs'][0]['exit_price'], 7.70)

    def test_entry_freezes_quantity_before_gap_and_exit_uses_next_open(self):
        from live_ledger import advance, auto_summary, init_ledger
        import sqlite3
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        init_ledger(db)
        days = series(7)
        days[1]['stocks'][0].update(open=10.5, high=11., low=9.5)
        days[-1]['stocks'][0].update(open=10.8, high=11., low=9.5)
        for i, day in enumerate(days):
            ranks = rank_day(day)
            if i == 0:
                ranks['5'][0]['decision'] = 'consider'
            advance(db, day, dict(date=day['date'],rankings=ranks), forward=True, consecutive=i > 0)
        live = auto_summary(db,5)
        replay = backtest(days)['horizons']['5']
        leg = replay['periods'][0]['legs'][0]
        self.assertEqual((leg['quantity'],leg['entry_price'],leg['exit_price']), (2400,10.5,10.8))
        self.assertEqual(live['completed'],1)
        self.assertAlmostEqual(replay['net_return'],live['net_return'],places=6)
        self.assertAlmostEqual(replay['max_drawdown'],live['max_drawdown'],places=6)

    def test_missing_held_name_cannot_disappear_from_results(self):
        days = series(10)
        days[3]['stocks'] = []
        report = backtest(days)
        h = report['horizons']['5']
        self.assertEqual(h['periods'][0]['status'], 'unresolved')
        self.assertEqual(h['coverage_lost_on'], days[3]['date'])
        self.assertIsNone(h['net_return'])
        self.assertEqual(len(h['periods']), 1)
        self.assertEqual(report['buy_and_hold']['status'], 'incomplete')

    def test_removed_member_can_exit_without_becoming_a_candidate(self):
        days = series(8)
        for day in days[3:]:
            day['tracking_quotes'] = day['stocks']
            day['stocks'] = []
        self.assertEqual(rank_day(days[3])['5'], [])
        for points in (days, [compact_day(d) for d in days]):
            leg = backtest(points)['horizons']['5']['periods'][0]['legs'][0]
            self.assertEqual(leg['status'], 'closed')
            self.assertEqual(leg['exit_date'], days[6]['date'])


class EvidenceTests(unittest.TestCase):
    def test_forward_only_nonoverlapping_matured_and_same_regime(self):
        days = series(122)
        for i, day in enumerate(days):
            if i:
                price = 10 * 1.01 ** i
                day['stocks'][0].update(open=price / 1.005, close=price, high=price*1.01,
                                        low=price/1.01, previous_close=price/1.01)
        latest = days[-1]
        retro = backtest(days)
        self.assertEqual(rank_day(latest, retro)['5'][0]['decision'], 'watch')
        forward = backtest(days, forward_dates=[d['date'] for d in days])
        self.assertEqual(forward['horizons']['5']['forward_periods'], 20)
        self.assertEqual(rank_day(days[120], forward)['5'][0]['decision'], 'watch')
        self.assertEqual(rank_day(latest, forward)['5'][0]['decision'], 'consider')
        independent = backtest(days, independent_dates=[d['date'] for d in days])
        self.assertEqual(independent['horizons']['5']['independent_periods'], 20)
        self.assertEqual(independent['horizons']['5']['forward_periods'], 0)
        row = rank_day(latest, independent)['5'][0]
        self.assertEqual(row['decision'], 'consider')
        self.assertEqual(row['evidence']['independent_periods'], 20)
        mixed = backtest(days, independent_dates=[d['date'] for d in days[:61]],
                          forward_dates=[d['date'] for d in days[61:]])
        self.assertEqual(mixed['horizons']['5']['independent_periods'], 10)
        self.assertEqual(mixed['horizons']['5']['forward_periods'], 9)
        self.assertEqual(rank_day(latest, mixed)['5'][0]['decision'], 'watch')
        with self.assertRaisesRegex(ValueError, '重复归属'):
            backtest(days[:2], independent_dates=[days[0]['date']], forward_dates=[days[0]['date']])
        self.assertEqual(rank_day(latest, forward)['20'][0]['decision'], 'watch')
        down = dict(latest, stocks=[stock(prices=list(range(121, 0, -1)))])
        self.assertEqual(rank_day(down, forward)['5'][0]['decision'], 'watch')
        foreign = dict(latest, universe='另一份名单')
        with self.assertRaisesRegex(ValueError, '不一致'):
            rank_day(foreign, forward)


class AllocationTests(unittest.TestCase):
    def test_expected_net_and_joint_risk_constrain_weights(self):
        sample = [[.03, -.12 if i % 2 else .12] for i in range(20)]
        weights, trained = _target_weights(sample, 2, .4)
        self.assertTrue(trained)
        self.assertAlmostEqual(weights[0], .25)
        self.assertAlmostEqual(weights[1], .15)
        self.assertAlmostEqual(sum(weights), .4)
        self.assertEqual(_target_weights(sample, 2, 1)[0], [.25, .25])
        self.assertEqual(_target_weights(sample[:19], 2, .4), ([.2, .2], False))

    def test_weight_changes_with_identical_fills_are_not_changed_periods(self):
        from unittest.mock import patch
        days = series(16)
        for day in days:
            day['stocks'] = [stock('sh.600001'),stock('sh.600002')]
        def tiny_tilt(samples,count,fraction):
            if samples:
                return [.19999,.20001], True
            return [.2,.2], False
        with patch('live_quant._target_weights', side_effect=tiny_tilt):
            report = compare_allocation(days, horizon=5, independent_dates=[d['date'] for d in days])
        self.assertGreater(report['evaluated']['independent'],0)
        self.assertEqual(report['changed_periods'],0)

    def test_walkforward_compares_identical_signals_and_no_backfill_promotion(self):
        days = series(261)
        prices = [10., 10.]
        for i, d in enumerate(days):
            d['stocks'] = []
            for k, code in enumerate(('sh.600001', 'sh.600002')):
                previous = prices[k]
                growth = .003 if k == 0 else (.013 if ((i-1)//6) % 2 else -.013)
                prices[k] *= 1 + growth
                quote = stock(code)
                quote.update(open=previous, previous_close=previous, close=prices[k],
                             high=max(previous, prices[k])*1.01, low=min(previous, prices[k])*.99)
                d['stocks'].append(quote)
        raw = compare_allocation(days, horizon=5)
        self.assertEqual((raw['selected'], raw['changed_periods']), ('equal', 0))
        locked = compare_allocation(days, horizon=5, independent_dates=[d['date'] for d in days])
        self.assertGreaterEqual(locked['changed_periods'], 20)
        self.assertGreater(locked['validation_net_return']['risk'], locked['validation_net_return']['equal'])
        self.assertEqual(locked['selected'], 'risk')
        historical = days[:-1]
        signals = {day['date']:rank_day(day) for day in historical}
        today = rank_day(days[-1])
        for row in today['5']:
            row['decision'] = 'consider'
        dates = [d['date'] for d in historical]
        no_signals = auto_allocation_plan(historical,signals,today,budget_fraction=.4,forward_dates=dates)
        self.assertEqual(no_signals['5']['selected'], 'equal')
        self.assertEqual(no_signals['5']['evaluated']['forward'], 0)
        self.assertEqual(no_signals['5']['weights'], {r['code']:.2 for r in today['5']})
        for signed in signals.values():
            for row in signed['5']:
                row['decision'] = 'consider'
        plan = auto_allocation_plan(historical, signals, today, budget_fraction=.4, forward_dates=dates)
        self.assertEqual(plan['5']['selected'], 'risk')
        self.assertGreaterEqual(plan['5']['changed_periods'], 20)
        self.assertAlmostEqual(sum(plan['5']['weights'].values()), .4)
        self.assertGreater(max(plan['5']['weights'].values()), .20)
        self.assertEqual(plan['20']['weights'],{})
        from live_ledger import advance, init_ledger, planned_buys
        import sqlite3
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        init_ledger(db)
        report = dict(date=days[-1]['date'],rankings=today,auto_allocation=plan)
        advance(db, days[-1], report, forward=True, consecutive=False)
        orders = planned_buys(db,days[-1]['date'])
        self.assertEqual(len(orders['5']),2)
        for order in orders['5']:
            budget = order['target_budget']
            self.assertAlmostEqual(budget,100000*plan['5']['weights'][order['code']],places=2)
            self.assertEqual(order['quantity'],int(budget/(order['signal_close']*1.001*100))*100)
            self.assertAlmostEqual(order['cash_at_signal'],100000)
        advance(db,days[-1],report,forward=True,consecutive=False)
        self.assertEqual(orders,planned_buys(db,days[-1]['date']))
        for p in locked['periods']:
            self.assertEqual([l['code'] for l in p['orders']['risk']], [l['code'] for l in p['orders']['equal']])
            self.assertAlmostEqual(sum(p['weights']['risk']), sum(p['weights']['equal']))
        self.assertEqual(locked['evaluated']['forward'], 0)


if __name__ == '__main__':
    unittest.main()
