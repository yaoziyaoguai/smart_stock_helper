import unittest
import sqlite3
from datetime import date, timedelta

from research_strategy import ETF, INITIAL, _evaluate, evaluate


def bar(day, code, value):
    return dict(date=day,code=code,name=code,open=value,high=value*1.01,low=value*.99,
                close=value,previous_close=value,adjusted_close=value,back_adjust_factor=1.,
                amount=1e6,volume=10000,tradable=True,is_st=False)


def sample(n=130, first=121):
    dates, sessions, rows = [], [], []
    day = date(2020,1,1)
    for i in range(n):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        key = day.isoformat()
        dates.append(key)
        stocks = [bar(key,code,value) for code,value in (
            ('sh.600001',10.),('sh.600002',20.),('sh.600003',30.),('sh.600004',40.))]
        etf = bar(key,ETF,4.117)
        del etf['name']
        rows.extend([*stocks,etf])
        if i >= first:
            sessions.append(dict(date=key,previous_trading_date=dates[-2],snapshot_date=key,
                                 stocks=stocks,tracking_quotes=[],benchmark=etf,missing_members=[],
                                 delisted_members=[],delisted_details=[]))
        day += timedelta(days=1)
    return sessions, rows


def run(sessions, rows, h=5, method='candidate', cutoff=None):
    return _evaluate(sessions,rows,cutoff if cutoff else sessions[-1]['date'],h,method,None)


class ResearchStrategyTests(unittest.TestCase):
    def test_same_calendar_lots_fees_and_completed_vs_marked(self):
        days, bars = sample()
        etf_gross = 18100 * 4.117
        entry_fee = round(etf_gross*.001,2)
        # 分红再投资代理使该ETF除权后的经济价值保持连续，保留基金三位小数报价。
        for d in days[3:]:
            q=d['benchmark']
            for field in ('open','close','high','low','previous_close'):
                q[field] /= 2
            q['back_adjust_factor'] = 2.
        rep = run(days,bars)
        self.assertEqual(rep['status'],'ready')
        self.assertEqual([p['date'] for p in rep['curve']],[d['date'] for d in days])
        self.assertAlmostEqual(rep['curve'][1]['strategy_equity'], INITIAL-72)
        self.assertAlmostEqual(rep['curve'][6]['strategy_equity'], INITIAL-144)
        self.assertAlmostEqual(rep['curve'][-1]['benchmark_equity'],INITIAL-entry_fee)
        self.assertEqual(rep['periods'][0]['legs'][0]['quantity'],2400)
        self.assertEqual(rep['periods'][0]['exit_date'],days[6]['date'])
        self.assertEqual(rep['metrics']['strategy']['completed'],1)
        self.assertAlmostEqual(rep['metrics']['strategy']['realized_net_return'],-144/INITIAL)
        self.assertLess(rep['metrics']['strategy']['net_return'],rep['metrics']['strategy']['realized_net_return'])
        self.assertAlmostEqual(rep['metrics']['strategy']['max_drawdown'],-rep['metrics']['strategy']['net_return'])
        self.assertAlmostEqual(rep['metrics']['excess_return'],
                               rep['metrics']['strategy']['net_return']-rep['metrics']['benchmark']['net_return'])
        self.assertEqual(rep['benchmark_trade']['legs'][0]['entry_price'],4.117)

    def test_missing_etf_shortens_both_and_incomplete_result_never_reports_zero_gain(self):
        days, bars = sample()
        days[4]['benchmark']=None
        rep = run(days,bars)
        self.assertEqual((rep['status'],rep['end']),('partial',days[3]['date']))
        self.assertIn('ETF',rep['issues'][0])
        days[1]['benchmark']['back_adjust_factor']=None
        rep = run(days,bars)
        self.assertEqual(rep['status'],'unavailable')
        self.assertIsNone(rep['metrics']['excess_return'])

    def test_lost_tracking_and_limit_down_have_explicit_history(self):
        days,bars = sample()
        q = days[6]['stocks'][0]
        q.update(open=9.,low=9.,previous_close=10.)
        rep = run(days,bars)
        first=rep['periods'][0]
        self.assertEqual(first['exit_date'],days[7]['date'])
        self.assertIn('顺延',first['legs'][0]['events'][0]['reason'])
        removed = days[4]['stocks'].pop(0)
        rep = run(days,bars)
        self.assertEqual(rep['end'],days[3]['date'])
        self.assertIn(removed['code'],rep['issues'][0])
        days[4]['tracking_quotes']=[removed]
        self.assertEqual(run(days,bars)['status'],'ready')

    def test_etf_uses_its_trading_status_and_syncs_start_if_the_first_open_is_blocked(self):
        days,bars=sample()
        for d in days:
            d['benchmark']['is_st']=True
        report=run(days,bars)
        self.assertEqual(report['status'],'ready')
        self.assertEqual(report['benchmark_metadata']['provider_is_st_days'],len(days))
        days[1]['benchmark'].update(tradable=False,volume=0)
        report=run(days,bars)
        self.assertEqual(report['status'],'partial')
        self.assertEqual(report['start'],days[1]['date'])
        self.assertEqual(report['periods'][0]['entry_date'],days[2]['date'])
        self.assertEqual(report['benchmark_trade']['entry_date'],days[2]['date'])
        self.assertEqual(report['curve'][0]['strategy_equity'],INITIAL)
        self.assertIn('同步顺延',report['issues'][0])

    def test_features_use_only_available_bars_and_horizon_specific_window(self):
        days,bars = sample(n=132)
        first_key=days[0]['date']
        for b in bars:
            if b['code']=='sh.600004' and b['date'] >= first_key:
                b.update(adjusted_close=b['close']*3,back_adjust_factor=3.)
        before=run(days,bars,h=120,cutoff=first_key)
        trend = run(days,bars,h=120,method='momentum',cutoff=first_key)
        self.assertNotIn('sh.600004',[r['code'] for r in before['rankings']])
        self.assertEqual(trend['rankings'][0]['code'],'sh.600004')
        self.assertIn('120日前至20日前',before['rankings'][0]['reason'])
        for b in bars:
            if b['date'] > first_key:
                b['adjusted_close'] *= 20
        self.assertEqual(before,run(days,bars,h=120,cutoff=first_key))
        short=run(days,bars,h=5,cutoff=first_key)
        self.assertIn('daily_volatility',short['rankings'][0]['factors'])
        month=run(days,bars,h=20,cutoff=first_key)
        self.assertIn('max_drawdown',month['rankings'][0]['factors'])

    def test_historical_membership_cannot_arrive_from_future(self):
        days,bars=sample()
        days[3]['snapshot_date']=days[4]['date']
        rep=run(days,bars)
        self.assertEqual(rep['end'],days[2]['date'])
        self.assertIn('名单快照',rep['issues'][0])
        self.assertEqual(rep['forward_periods'],0)

    def test_frozen_order_not_replaced_when_entry_is_blocked_or_membership_changes(self):
        days,bars = sample()
        day = days[1]
        removed = day['stocks'].pop(0)
        day['tracking_quotes'] = [removed]
        blocked = day['stocks'][0]
        blocked.update(open=22.,high=22.,previous_close=20.)
        report = run(days,bars,cutoff=day['date'])
        first = report['periods'][0]
        self.assertEqual([leg['quantity'] for leg in first['legs']], [0,0,800])
        self.assertIn('调出名单',first['legs'][0]['reason'])
        self.assertIn('排队',first['legs'][1]['reason'])
        self.assertEqual(first['legs'][2]['target_budget'],25000)
        self.assertAlmostEqual(report['curve'][-1]['strategy_equity'],INITIAL-24)

    def test_at_a_new_start_features_are_warmed_but_all_accounts_restart_together(self):
        days,bars=sample()
        start=days[2]['date']
        report=_evaluate(days,bars,days[-1]['date'],120,'candidate',start)
        self.assertEqual(report['start'],start)
        for key in ('strategy_equity','momentum_equity','benchmark_equity'):
            self.assertEqual(report['curve'][0][key],INITIAL)
        self.assertEqual(report['periods'][0]['signal_date'],start)
        self.assertEqual(report['periods'][0]['entry_date'],days[3]['date'])

    def test_public_api_reads_only_the_frozen_database_window(self):
        from research_history import _setup, COLUMNS
        days, bars = sample()
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        _setup(db)
        first, last = days[0]['date'], days[-1]['date']
        db.execute("INSERT INTO build_state(id,status,revision) VALUES(1,'ready','test')")
        db.execute('INSERT INTO span VALUES(?,?,?)', (first,last,bars[0]['date']))
        db.execute('INSERT INTO weeks VALUES(?,?,?)', (first,first,first))
        db.executemany('INSERT INTO calendar VALUES(?,?,?)',
                       [(d['date'],d['previous_trading_date'],first) for d in days])
        db.executemany('INSERT INTO members VALUES(?,?,?)',
                       [(first,s['code'],s['name']) for s in days[0]['stocks']])
        for b in bars:
            b.update(turnover=None, pe_ttm=None, pb=None)
        placeholders=','.join('?' for _ in COLUMNS)
        db.executemany(f'INSERT INTO bars VALUES({placeholders})', [tuple(b[k] for k in COLUMNS) for b in bars])
        db.execute('PRAGMA query_only=1')
        cutoff = days[4]['date']
        public = evaluate(db,as_of=cutoff,horizon=120,strategy='momentum')
        reference = run(days,bars,h=120,method='momentum',cutoff=cutoff)
        self.assertEqual(public['curve'],reference['curve'])
        self.assertEqual(public['rankings'],reference['rankings'])
        self.assertEqual(public['end'],cutoff)

    def test_delisted_non_holding_keeps_valuation_while_missing_pauses_open_and_held_stops(self):
        # 1) 持仓期内未持有的周名单成分终止上市：不截断估值，且在 data_notes 透明披露。
        days, bars = sample()
        days[4]['stocks'] = [s for s in days[4]['stocks'] if s['code'] != 'sh.600004']
        days[4]['delisted_members'] = ['sh.600004']
        days[4]['delisted_details'] = [dict(code='sh.600004', name='退市样本', out_date=days[4]['date'])]
        rep = run(days, bars)
        self.assertEqual(rep['status'], 'ready')
        self.assertEqual(rep['end'], days[-1]['date'])
        self.assertTrue(any('sh.600004' in note for note in rep['data_notes']))

        # 2) 空仓选股日（days[6] 刚于开盘平仓完成）遇到未查明缺报：暂停当日新开仓，不截断基准和曲线估值。
        days2, bars2 = sample()
        days2[6]['stocks'] = [s for s in days2[6]['stocks'] if s['code'] != 'sh.600004']
        days2[6]['missing_members'] = ['sh.600004']
        rep2 = run(days2, bars2)
        self.assertEqual(rep2['status'], 'partial')
        self.assertEqual(rep2['end'], days2[-1]['date'])
        self.assertTrue(any('暂停新开仓' in msg for msg in rep2['issues']))
        self.assertNotIn(days2[6]['date'], [p['signal_date'] for p in rep2['periods']])

        # 3) 已有持仓（sh.600001）在持有期终止上市/缺价：立即停止估值，绝不把损失记成零。
        days3, bars3 = sample()
        days3[4]['stocks'] = [s for s in days3[4]['stocks'] if s['code'] != 'sh.600001']
        days3[4]['delisted_members'] = ['sh.600001']
        days3[4]['delisted_details'] = [dict(code='sh.600001', name='已持退市股', out_date=days3[4]['date'])]
        rep3 = run(days3, bars3)
        self.assertEqual(rep3['status'], 'partial')
        self.assertEqual(rep3['end'], days3[3]['date'])
        self.assertIn('sh.600001', rep3['issues'][0])
        self.assertIn('终止上市', rep3['issues'][0])

    def test_same_open_different_afternoon_and_ipo_unbounded_rule(self):
        # 相同开盘价、不同午后最高/最低价，回放结果必须完全一致（零盘后未来信息泄露）。
        outputs = []
        for high_p, exit_low in ((7.72, 7.70), (7.73, 7.65)):
            days, bars = sample()
            for b in bars:
                if b['code'] == 'sh.600001':
                    b.update(open=7.71, high=7.80, low=7.65, close=7.71, previous_close=7.71, adjusted_close=7.71)
            days[1]['stocks'][0].update(open=7.72, high=high_p, low=7.65, close=7.66, previous_close=7.71, adjusted_close=7.66)
            days[6]['stocks'][0].update(open=7.70, high=7.80, low=exit_low, close=7.75, previous_close=7.71, adjusted_close=7.75)
            outputs.append(run(days, bars))
        self.assertEqual(outputs[0]['periods'], outputs[1]['periods'])
        self.assertEqual(outputs[0]['periods'][0]['legs'][0]['status'], 'closed')
        self.assertEqual(outputs[0]['periods'][0]['legs'][0]['entry_price'], 7.72)
        self.assertEqual(outputs[0]['periods'][0]['legs'][0]['exit_price'], 7.70)

        # 注册制新股前 5 个交易日无涨跌幅限制，高开超过 10% 仍可买入；非新股触及涨停价则阻塞。
        days2, bars2 = sample()
        days2[1]['stocks'][0].update(open=11.5, high=12.0, low=11.0, close=11.5, previous_close=10.0, unbounded_ipo=True)
        rep_ipo = run(days2, bars2, cutoff=days2[1]['date'])
        self.assertEqual(rep_ipo['periods'][0]['legs'][0]['status'], 'holding')

    def test_single_pass_sql_count_and_dual_strategy_cache(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import live_research
        from research_history import _setup, COLUMNS

        days, bars = sample(n=140)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'research.sqlite3'
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            _setup(db)
            first, last = days[0]['date'], days[-1]['date']
            db.execute("INSERT INTO build_state(id,status,revision) VALUES(1,'ready','rev-1')")
            db.execute('INSERT INTO span VALUES(?,?,?)', (first, last, bars[0]['date']))
            db.execute('INSERT INTO weeks VALUES(?,?,?)', (first, first, first))
            db.executemany('INSERT INTO calendar VALUES(?,?,?)',
                           [(d['date'], d['previous_trading_date'], first) for d in days])
            db.executemany('INSERT INTO members VALUES(?,?,?)',
                           [(first, s['code'], s['name']) for s in days[0]['stocks']])
            for b in bars:
                b.update(turnover=None, pe_ttm=None, pb=None)
            placeholders = ','.join('?' for _ in COLUMNS)
            db.executemany(f'INSERT INTO bars VALUES({placeholders})', [tuple(b[k] for k in COLUMNS) for b in bars])
            db.commit()

            selects = []
            db.set_trace_callback(lambda sql: selects.append(sql) if sql.lstrip().upper().startswith('SELECT') else None)
            direct_mom = evaluate(db, as_of=last, horizon=5, strategy='momentum')
            self.assertLessEqual(len(selects), 10)
            db.set_trace_callback(None)
            direct_cand = evaluate(db, as_of=last, horizon=5, strategy='candidate')
            db.close()

            # live_research 切换 momentum / horizon 复用同一次双策略回放，且 revision 变化自动失效缓存。
            live_research._replay_pair.cache_clear()
            info1 = dict(status='ready', revision='rev-1')
            with patch('research_strategy.evaluate', wraps=evaluate) as wrapped:
                m_res = live_research.comparison(path, info1, last, 5, 'momentum')
                h_res = live_research.comparison(path, info1, last, 5, 'horizon')
                self.assertEqual(wrapped.call_count, 1)
                self.assertEqual(m_res['strategy_return'], direct_mom['metrics']['strategy']['marked_net_return'])
                self.assertEqual(h_res['strategy_return'], direct_cand['metrics']['strategy']['marked_net_return'])
                self.assertEqual(m_res['rankings'], direct_mom['rankings'])
                self.assertEqual(h_res['rankings'], direct_cand['rankings'])
                # 更新 revision 后自动重算，不复用旧版本缓存。
                db2 = sqlite3.connect(path)
                db2.execute("UPDATE build_state SET revision='rev-2' WHERE id=1")
                db2.commit()
                db2.close()
                info2 = dict(status='ready', revision='rev-2')
                h_res2 = live_research.comparison(path, info2, last, 5, 'horizon')
                self.assertEqual(wrapped.call_count, 2)
                self.assertEqual(h_res2['revision'], 'rev-2')


if __name__ == '__main__':
    unittest.main()
