import csv
import io
import json
import math
import sqlite3
import unittest
from zipfile import ZipFile

from research_history import COLUMNS, _setup
from research_model import (
    export_bundle, evaluate_predictions, walk_forward_summary, _replay_fold, _valuation_slices,
)
from test_research_strategy import sample


class ResearchModelTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        _setup(self.db)
        days,bars=sample(n=540)
        self.days = days
        stamps={b['date']:i for i,b in enumerate(bars[::5])}
        first, self.last = days[0]['date'],days[-1]['date']
        self.db.execute("INSERT INTO build_state(id,status,revision) VALUES(1,'ready','test')")
        self.db.execute("INSERT INTO span VALUES(?,?,?)",(first,self.last,bars[0]['date']))
        self.db.execute('INSERT INTO weeks VALUES(?,?,?)',(first,first,first))
        self.db.executemany('INSERT INTO calendar VALUES(?,?,?)',[(d['date'],d['previous_trading_date'],first) for d in days])
        self.db.executemany('INSERT INTO members VALUES(?,?,?)',[(first,s['code'],s['name']) for s in days[0]['stocks']])
        for b in bars:
            if b['code']!='sh.510300':
                i=stamps[b['date']]
                ix=int(b['code'][-1])
                p=b['close']*(1+.12*math.sin(i*.035*ix)+i*.0003*ix)
                b.update(close=p,open=p*.999,low=.98*p,high=p*1.02,previous_close=p*.998,adjusted_close=p,
                         amount=1e8*(ix+0.2*math.sin(i*.05)),turnover=1.0+0.3*ix+0.2*math.cos(i*.07),
                         pe_ttm=-12.5 if ix==1 else 10.0*ix,pb=1.2*ix)
            else:
                b.update(turnover=None,pe_ttm=None,pb=None)
        params=','.join('?' for _ in COLUMNS)
        self.db.executemany(f'INSERT INTO bars VALUES({params})',[tuple(b[k] for k in COLUMNS) for b in bars])
        self.db.commit()
        self.db.execute('PRAGMA query_only=1')
        with ZipFile(io.BytesIO(export_bundle(self.db,as_of=self.last,horizon=20))) as bundle:
            self.spec=json.loads(bundle.read('manifest.json'))
            self.train=list(csv.DictReader(io.StringIO(bundle.read('train.csv').decode())))
            self.predict=list(csv.DictReader(io.StringIO(bundle.read('predict.csv').decode())))
            self.assertIn('research_colab.ipynb',bundle.namelist())

    def artifact(self,scorer):
        spec=self.spec
        obj={k:spec[k] for k in ('format','as_of','horizon','dataset_sha256','train_label_through')}
        obj.update(model_name='自定义评分',scores=[[r['date'],r['code'],scorer(r)] for r in self.predict])
        return obj

    def test_heldout_no_labels_and_full_scoring_reproduces_reference(self):
        self.assertLess(max(r['label_end'] for r in self.train),self.spec['evaluation_start'])
        self.assertNotIn('label_end',self.predict[0])
        self.assertNotIn('target_excess',self.predict[0])
        equivalent=evaluate_predictions(self.db,self.artifact(lambda r:float(r['mom20'])))
        self.assertEqual(equivalent['metrics']['model'],equivalent['metrics']['momentum'])
        for point in equivalent['curve']:
            self.assertEqual(point['model_equity'],point['momentum_equity'])
        arbitrary=evaluate_predictions(self.db,self.artifact(lambda r:-float(r['mom20'])))
        self.assertNotEqual(arbitrary['rankings'][0]['code'],equivalent['rankings'][0]['code'])
        self.assertEqual(arbitrary['metrics']['benchmark'],equivalent['metrics']['benchmark'])
        self.assertEqual(arbitrary['rankings'][0]['rank'],1)
        self.assertEqual(arbitrary['forward_periods'],0)
        self.assertNotEqual(arbitrary['metrics']['model']['marked_net_return'],equivalent['metrics']['model']['marked_net_return'])

    def test_refuses_date_cherry_picking_code_execution_and_nonfinite_values(self):
        edits = [
            lambda p:p.update(dataset_sha256='0000'),
            lambda p:p.update(train_label_through=self.last),
            lambda p:p.update(source_code='import os'),
            lambda p:p['scores'].pop(),
            lambda p:p['scores'].__setitem__(1,p['scores'][0]),
            lambda p:p['scores'][0].__setitem__(2,float('nan')),
            lambda p:p['scores'][0].__setitem__(0,'2100-01-01'),
        ]
        for edit in edits:
            with self.subTest(edit=edit):
                payload=self.artifact(lambda r:0.)
                edit(payload)
                with self.assertRaises(ValueError):
                    evaluate_predictions(self.db,payload)

    def test_training_label_statuses_and_deferred_exit_reconcile_before_split(self):
        # 构造可验证的买入涨停、到期跌停顺延退出、以及跨切分日未结清样本，验证全量对账与零泄露。
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        _setup(db)
        days, bars = sample(n=334)
        first, last = days[0]['date'], days[-1]['date']
        db.execute("INSERT INTO build_state(id,status,revision) VALUES(1,'ready','test-labels')")
        db.execute("INSERT INTO span VALUES(?,?,?)", (first, last, bars[0]['date']))
        db.execute('INSERT INTO weeks VALUES(?,?,?)', (first, first, first))
        db.executemany('INSERT INTO calendar VALUES(?,?,?)', [(d['date'], d['previous_trading_date'], first) for d in days])
        db.executemany('INSERT INTO members VALUES(?,?,?)', [(first, s['code'], s['name']) for s in days[0]['stocks']])
        by_day = {d['date']: i for i, d in enumerate(days)}
        split = len(days) * 7 // 10
        # 第 0 期（days[0]）进场日 days[1] 让 sh.600001 一字涨停（entry_limit_up），到期日 days[21] 让 sh.600002 一字跌停（顺延至 days[22] 退出 -> delayed_exit）。
        # 最后一个训练样本（signal_idx 最大且 due < split）在到期日至 split-1 持续跌停 -> exit_unsettled_before_split。
        last_train_signal = max(i for i in range(0, split, 5) if i + 21 < split)
        last_due = last_train_signal + 21
        for b in bars:
            b.update(turnover=1.5 if b['code'] != 'sh.510300' else None, pe_ttm=15.0, pb=2.0)
            idx = by_day.get(b['date'])
            if idx == 1 and b['code'] == 'sh.600001':
                b.update(open=11.0, high=11.0, low=11.0, close=11.0, previous_close=10.0)
            elif idx == 21 and b['code'] == 'sh.600002':
                b.update(open=18.0, high=18.0, low=18.0, close=18.0, previous_close=20.0)
            elif idx is not None and last_due <= idx < split and b['code'] == 'sh.600003':
                b.update(open=27.0, high=27.0, low=27.0, close=27.0, previous_close=30.0)
        params = ','.join('?' for _ in COLUMNS)
        db.executemany(f'INSERT INTO bars VALUES({params})', [tuple(b[k] for k in COLUMNS) for b in bars])
        db.execute('PRAGMA query_only=1')

        with ZipFile(io.BytesIO(export_bundle(db, as_of=last, horizon=20))) as zf:
            spec = json.loads(zf.read('manifest.json'))
            train_rows = list(csv.DictReader(io.StringIO(zf.read('train.csv').decode())))
        counts = spec['label_status_counts']
        self.assertEqual(sum(counts.values()), spec['train_rows'])
        self.assertEqual(counts['settled'] + counts['delayed_exit'], spec['labeled_rows'])
        self.assertEqual(spec['train_rows'] - spec['labeled_rows'], spec['missing_labels'])
        self.assertGreaterEqual(counts['entry_limit_up'], 1)
        self.assertGreaterEqual(counts['delayed_exit'], 1)
        self.assertGreaterEqual(counts['exit_unsettled_before_split'], 1)
        self.assertLess(max(r['label_end'] for r in train_rows), spec['evaluation_start'])
        self.assertLess(spec['train_label_through'], spec['evaluation_start'])

    def test_single_period_tail_idle_shows_both_settled_and_end_endpoints(self):
        # 复现半年档尾部空仓反例：唯一留出期在 settled_end 跑输 ETF，随后尾部空仓期间 ETF 大跌使期末翻正。
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        _setup(db)
        # n=121+280=401 -> 280 个研究日，split=196，horizon=20 时 test_dates 须只有 1 期 -> 选 len=180 设 horizon=20?
        # 直接用 n=121+130=251（130 个研究日，split=91，剩余 39 日，horizon=20 恰有 1 个留出期：dates[91] 到 dates[112]，尾部空仓 17 日）。
        days, bars = sample(n=251)
        first, last = days[0]['date'], days[-1]['date']
        db.execute("INSERT INTO build_state(id,status,revision) VALUES(1,'ready','test-tail')")
        db.execute("INSERT INTO span VALUES(?,?,?)", (first, last, bars[0]['date']))
        db.execute('INSERT INTO weeks VALUES(?,?,?)', (first, first, first))
        db.executemany('INSERT INTO calendar VALUES(?,?,?)', [(d['date'], d['previous_trading_date'], first) for d in days])
        db.executemany('INSERT INTO members VALUES(?,?,?)', [(first, s['code'], s['name']) for s in days[0]['stocks']])
        by_day = {d['date']: i for i, d in enumerate(days)}
        for b in bars:
            b.update(turnover=1.5 if b['code'] != 'sh.510300' else None, pe_ttm=15.0, pb=2.0)
            idx = by_day.get(b['date'])
            if idx is None:
                continue
            # 唯一一期持有期内个股微跌（92..112），ETF 上涨 2%；112 日结清后 ETF 在 113..129 跌 12%。
            if b['code'] != 'sh.510300':
                if 92 <= idx <= 112:
                    p = b['close'] * 0.95
                    b.update(open=p, high=p*1.01, low=p*0.99, close=p, previous_close=p, adjusted_close=p)
            else:
                if 92 <= idx <= 112:
                    p = 4.200
                    b.update(open=p, high=p*1.01, low=p*0.99, close=p, previous_close=p, adjusted_close=p)
                elif idx > 112:
                    p = 3.600
                    b.update(open=p, high=p*1.01, low=p*0.99, close=p, previous_close=p, adjusted_close=p)
        params = ','.join('?' for _ in COLUMNS)
        db.executemany(f'INSERT INTO bars VALUES({params})', [tuple(b[k] for k in COLUMNS) for b in bars])
        db.execute('PRAGMA query_only=1')

        with ZipFile(io.BytesIO(export_bundle(db, as_of=last, horizon=20))) as zf:
            spec = json.loads(zf.read('manifest.json'))
            predict = list(csv.DictReader(io.StringIO(zf.read('predict.csv').decode())))
        self.assertEqual(len(spec['test_dates']), 1)
        payload = {k: spec[k] for k in ('format', 'as_of', 'horizon', 'dataset_sha256', 'train_label_through')}
        payload.update(model_name='单期测试', scores=[[r['date'], r['code'], float(r['mom20'])] for r in predict])
        res = evaluate_predictions(db, payload)
        self.assertEqual(res['sample_sufficiency'], 'insufficient')
        self.assertIn('样本不足', res['sample_note'])
        self.assertEqual(res['settled_end'], days[112]['date'])
        self.assertEqual(res['tail_idle_days'], len(days) - 1 - 112)
        self.assertLess(res['settled_metrics']['excess_return'], 0.0)
        self.assertGreater(res['metrics']['excess_return'], 0.0)

    def test_liquidity_turnover_features_explanatory_pe_and_walk_forward_future_invariance(self):
        # 1) 验证新特征列、协议口径与负 PE 解释性单列。
        self.assertEqual(self.spec['protocol_kind'], 'single_holdout_70_30')
        self.assertIn('amount_med20', self.spec['features'])
        self.assertIn('turnover_rel20', self.spec['features'])
        self.assertEqual(self.spec['explanatory_fields'], ['pe_ttm', 'pb', 'pe_negative'])
        neg_rows = [r for r in self.train if r['code'] == 'sh.600001']
        pos_rows = [r for r in self.train if r['code'] == 'sh.600002']
        self.assertTrue(all(r['pe_negative'] == '1' for r in neg_rows))
        self.assertTrue(all(r['pe_negative'] == '0' for r in pos_rows))
        self.assertGreater(float(pos_rows[0]['amount_med20']), 0.0)
        self.assertGreater(float(pos_rows[0]['turnover_rel20']), 0.0)

        # 2) 验证滚动样本外：每折训练标签严格早于测试起点、全部对比臂共用同一 ETF 终点、含预登记 Ridge 与诊断指标。
        wf1 = walk_forward_summary(self.db, as_of=self.last, horizon=20)
        self.assertEqual(wf1['protocol_kind'], 'anchored_walk_forward')
        self.assertGreaterEqual(len(wf1['folds']), 2)
        for fold in wf1['folds']:
            self.assertLess(fold['train_label_through'], fold['eval_start'])
            self.assertIn('·', fold['regime'])
            self.assertGreaterEqual(len(fold['signal_regimes']), 1)
            self.assertGreaterEqual(fold['fill_rate'], 0.0)
            self.assertLessEqual(fold['fill_rate'], 1.0)
            self.assertIsNotNone(fold['rank_ridge_return'])
            self.assertIsNotNone(fold['equal_weight_return'])
        arm_ids = {a['id'] for a in wf1['arms']}
        self.assertTrue({
            'full_6f', 'base_4f', 'only_amount_med20', 'only_turnover_rel20',
            'rank_ridge_6f', 'affordable_6f', 'momentum_raw',
        }.issubset(arm_ids))
        # 所有参与相同折数的臂必须有完全一致的折均 ETF 基准收益（共同估值终点）。
        bench_refs = {round(a['mean_benchmark_return'], 10) for a in wf1['arms'] if a['folds'] == len(wf1['folds'])}
        self.assertEqual(len(bench_refs), 1)
        self.assertEqual(wf1['valuation_slices'][0]['bucket'], 'PE<0（亏损单列）')
        self.assertGreater(wf1['valuation_slices'][0]['count'], 0)
        ec = wf1['exit_comparison']
        self.assertIsNotNone(ec['fixed_exit'])
        self.assertIsNotNone(ec['drawdown_stop_10pct'])
        self.assertEqual(ec['fixed_exit']['settled_end'], ec['common_end'])
        self.assertEqual(ec['drawdown_stop_10pct']['settled_end'], ec['common_end'])
        self.assertAlmostEqual(ec['fixed_exit']['benchmark_return'], ec['drawdown_stop_10pct']['benchmark_return'], places=10)
        diag = wf1['diagnostics']
        self.assertEqual(diag['independent_signals'], sum(f['signal_count'] for f in wf1['folds']))
        self.assertIn('rank_ridge_6f', diag['rank_ic_by_arm'])
        self.assertIsNotNone(diag['equal_weight_benchmark']['mean_fold_return'])
        self.assertEqual(diag['feature_coverage']['missing_liquidity_rows'], 0)

        # 3) 前缀不变性（P1-8）：样本量跨越 359 -> 360 -> 419 时第 1 折完全不变，绝不发生结构跳变。
        wf_359 = walk_forward_summary(self.db, as_of=self.days[358]['date'], horizon=20)
        wf_360 = walk_forward_summary(self.db, as_of=self.days[359]['date'], horizon=20)
        self.assertEqual(wf_359['folds'][0], wf_360['folds'][0])
        self.assertEqual(wf_359['folds'][0], wf1['folds'][0])

        # 4) 克隆内存库并剧烈篡改第 1 折 settled_end 之后的未来价格与换手率，确认第 1 折完全不变（零未来泄露）。
        fold1 = wf1['folds'][0]
        db_mut = sqlite3.connect(':memory:')
        self.addCleanup(db_mut.close)
        db_mut.row_factory = sqlite3.Row
        self.db.backup(db_mut)
        db_mut.execute('PRAGMA query_only=0')
        db_mut.execute(
            "UPDATE bars SET close=close*3, open=open*3, high=high*3, low=low*3, adjusted_close=adjusted_close*3, turnover=50.0 WHERE date > ?",
            (fold1['settled_end'],),
        )
        db_mut.commit()
        db_mut.execute('PRAGMA query_only=1')
        wf2 = walk_forward_summary(db_mut, as_of=self.last, horizon=20)
        self.assertEqual(wf2['folds'][0], fold1)

        # 5) 置空某日一只股票的 amount，验证特征缺失计数显式记录而非静默吞掉。
        db_liq = sqlite3.connect(':memory:')
        self.addCleanup(db_liq.close)
        db_liq.row_factory = sqlite3.Row
        self.db.backup(db_liq)
        db_liq.execute('PRAGMA query_only=0')
        db_liq.execute("UPDATE bars SET amount=NULL WHERE date=? AND code='sh.600002'", (self.days[252]['date'],))
        db_liq.commit()
        db_liq.execute('PRAGMA query_only=1')
        wf_liq = walk_forward_summary(db_liq, as_of=self.last, horizon=20)
        self.assertGreater(wf_liq['diagnostics']['feature_coverage']['missing_liquidity_rows'], 0)

    def test_drawdown_stop_exit_defers_on_consecutive_limit_down(self):
        # 收盘触发 10% 回撤止损后，若次日与后日连续开盘跌停，必须顺延至首个非跌停开盘才卖出。
        days, _bars = sample(n=135)
        days[2]['stocks'][0].update(open=9.5, high=9.6, low=8.8, close=8.8, previous_close=10.0, adjusted_close=8.8)
        days[3]['stocks'][0].update(open=7.92, high=7.92, low=7.92, close=7.92, previous_close=8.8, adjusted_close=7.92)
        days[4]['stocks'][0].update(open=7.13, high=7.13, low=7.13, close=7.13, previous_close=7.92, adjusted_close=7.13)
        days[5]['stocks'][0].update(open=7.00, high=7.20, low=6.90, close=7.10, previous_close=7.13, adjusted_close=7.10)
        days[6]['stocks'][0].update(previous_close=7.10)
        feats = {
            days[0]['date']: [
                dict(date=days[0]['date'], code=s['code'], name=s['name'],
                     mom5=0.1, mom20=0.1, mom120=0.1, drawdown20=0.01, amount_med20=1.0, turnover_rel20=1.0)
                for s in days[0]['stocks'][:1]
            ]
        }
        res_stop = _replay_fold(days, [days[0]['date']], feats, lambda _r: 1.0, 5, stop_drawdown=0.10)
        res_fixed = _replay_fold(days, [days[0]['date']], feats, lambda _r: 1.0, 5, stop_drawdown=None)
        self.assertEqual(res_stop['stopped_legs'], 1)
        self.assertEqual(res_stop['deferred_exit_events'], 2)
        self.assertEqual(res_stop['settled_end'], days[5]['date'])
        self.assertEqual(res_fixed['stopped_legs'], 0)
        self.assertEqual(res_fixed['settled_end'], days[6]['date'])

    def test_stop_loss_deferred_until_horizon_retains_stop_attribution(self):
        # 复现审计 P0-1：第 4 日收盘触发止损，第 5 日开盘跌停未卖，第 6 日恰逢到期日可卖，必须保留止损归因且顺延 1 次。
        days, _bars = sample(n=135)
        days[4]['stocks'][0].update(open=9.5, high=9.6, low=8.8, close=8.8, previous_close=10.0, adjusted_close=8.8)
        days[5]['stocks'][0].update(open=7.92, high=7.92, low=7.92, close=7.92, previous_close=8.8, adjusted_close=7.92)
        days[6]['stocks'][0].update(open=7.80, high=8.00, low=7.70, close=7.90, previous_close=7.92, adjusted_close=7.90)
        feats = {
            days[0]['date']: [
                dict(date=days[0]['date'], code=s['code'], name=s['name'],
                     mom5=0.1, mom20=0.1, mom120=0.1, drawdown20=0.01, amount_med20=1.0, turnover_rel20=1.0)
                for s in days[0]['stocks'][:1]
            ]
        }
        res_stop = _replay_fold(days, [days[0]['date']], feats, lambda _r: 1.0, 5, stop_drawdown=0.10)
        self.assertEqual(res_stop['status'], 'complete')
        self.assertEqual(res_stop['stopped_legs'], 1)
        self.assertEqual(res_stop['deferred_exit_events'], 1)
        self.assertEqual(res_stop['settled_end'], days[6]['date'])

    def test_incomplete_fold_when_held_quote_missing_never_fabricates_settled_return(self):
        # 复现审计 P0-1：持有期内某日缺失跟踪报价，禁止返回已结算收益或并入折均值。
        days, _bars = sample(n=135)
        # days[0] 信号 -> days[1] 买入 sh.600001 -> days[3] 移除 sh.600001 行情。
        days[3]['stocks'] = [s for s in days[3]['stocks'] if s['code'] != 'sh.600001']
        feats = {
            days[0]['date']: [
                dict(date=days[0]['date'], code=s['code'], name=s['name'],
                     mom5=0.1, mom20=0.1, mom120=0.1, drawdown20=0.01, amount_med20=1.0, turnover_rel20=1.0)
                for s in days[0]['stocks'][:1]
            ]
        }
        res = _replay_fold(days, [days[0]['date']], feats, lambda _r: 1.0, 5, eval_until=days[6]['date'])
        self.assertEqual(res['status'], 'incomplete')
        self.assertIsNone(res['net_return'])
        self.assertIsNone(res['benchmark_return'])
        self.assertIsNone(res['settled_end'])
        self.assertEqual(res['last_markable_date'], days[2]['date'])
        self.assertIn('sh.600001', res['incomplete_reason'])

    def test_valuation_slices_are_pre_label_and_invariant_to_missing_future_labels(self):
        # 复现审计 P1-8：事前按当日全部可见 PE 划定三分位，未来某只股票缺失收益标签不得改变其他股票的估值分桶。
        base_rows = [
            dict(date='2025-01-02', code='sh.600001', pe_ttm='-5.0', target_excess='0.01'),
            dict(date='2025-01-02', code='sh.600002', pe_ttm='10.0', target_excess='0.02'),
            dict(date='2025-01-02', code='sh.600003', pe_ttm='20.0', target_excess='0.04'),
            dict(date='2025-01-02', code='sh.600004', pe_ttm='30.0', target_excess='0.06'),
            dict(date='2025-01-02', code='sh.600005', pe_ttm='40.0', target_excess='0.08'),
            dict(date='2025-01-02', code='sh.600006', pe_ttm='50.0', target_excess='0.10'),
            dict(date='2025-01-02', code='sh.600007', pe_ttm='60.0', target_excess='0.12'),
        ]
        s_full = {s['bucket']: s for s in _valuation_slices(base_rows)}
        mut_rows = [dict(r) for r in base_rows]
        mut_rows[1]['target_excess'] = ''  # 清除低位组 sh.600002 的未来标签
        s_mut = {s['bucket']: s for s in _valuation_slices(mut_rows)}
        for bucket in s_full:
            self.assertEqual(s_full[bucket]['total_count'], s_mut[bucket]['total_count'])
        self.assertEqual(s_mut['正PE低位三分位']['missing_label_count'], 1)
        self.assertEqual(s_mut['正PE低位三分位']['matured_count'], s_full['正PE低位三分位']['matured_count'] - 1)
        self.assertEqual(s_mut['正PE中位三分位']['mean_excess'], s_full['正PE中位三分位']['mean_excess'])
        self.assertEqual(s_mut['正PE高位三分位']['mean_excess'], s_full['正PE高位三分位']['mean_excess'])

    def test_walk_forward_pooled_fill_rate_continuous_incomplete_ic_counts_and_scorecard(self):
        # P0-2 / P2-7a / Top 2A：同时核对折均与合计成交率、IC 样本量口径、全计划连续账户未完成披露及候选历史成绩单。
        wf20 = walk_forward_summary(self.db, as_of=self.last, horizon=20)
        for arm in wf20['arms']:
            expected_pooled = arm['filled_legs'] / arm['planned_legs'] if arm['planned_legs'] else 0.0
            self.assertAlmostEqual(arm['pooled_fill_rate'], expected_pooled, places=10)
            self.assertIn('mean_fill_rate', arm)

        sc = wf20['rank_scorecard']
        self.assertEqual([g['group'] for g in sc['groups']], ['1-3', '4-10', '11-30'])
        self.assertIn('不代表', sc['disclaimer'])
        self.assertEqual(sc['scheduled_periods'], wf20['diagnostics']['scheduled_signals'])
        self.assertIsNotNone(sc['last_matured_signal_date'])
        for p in sc['periods']:
            for pk in p['picks']:
                if pk['matured']:
                    self.assertLessEqual(pk['exit_date'], wf20['effective_end'])

        # 克隆内存库在 h=5 第 2 折中制造某持股缺报价（模拟中国重工退市周滞后），核对完整折条件口径与全计划连续口径并行披露。
        wf5_clean = walk_forward_summary(self.db, as_of=self.last, horizon=5)
        self.assertGreaterEqual(len(wf5_clean['folds']), 3)
        fold2 = wf5_clean['folds'][1]
        db_gap = sqlite3.connect(':memory:')
        self.addCleanup(db_gap.close)
        db_gap.row_factory = sqlite3.Row
        self.db.backup(db_gap)
        db_gap.execute('PRAGMA query_only=0')
        # 删除第 2 折第 3 个交易日的所有个股（不含 ETF）行情并标记退市，使第 2 折持仓缺报价转为 incomplete，而第 1/3 折完整。
        eval_idx = next(i for i, d in enumerate(self.days) if d['date'] == fold2['eval_start'])
        gap_day = self.days[eval_idx + 2]['date']
        db_gap.execute("DELETE FROM bars WHERE date=? AND code != 'sh.510300'", (gap_day,))
        for s in self.days[0]['stocks']:
            db_gap.execute(
                "INSERT OR REPLACE INTO securities VALUES(?,?,?,?,?,?)",
                (s['code'], s['name'], '2010-01-01', gap_day, '1', '0'),
            )
        # 仅在 gap_day 缺报价，下一日恢复（测试用），避免阻塞第 3 折：只删除 gap_day 当日某只必持股即可。
        db_gap.rollback()
        db_gap.execute('PRAGMA query_only=0')
        # 查第 2 折首个信号日 full_6f 必买的 3 只股票之一（直接把 3 只成分股中全部在 gap_day 删除，仅标记退市以通过 iter_sessions 缺口检查，后续交易日仍保留以便第 3 折运行）。
        # 更简洁：仅将其中 1 只股票（sh.600001..sh.600004 全部）在 gap_day 的 bars 中将 close 置为 NULL（iter_sessions 保留该行但 _usable=False -> _replay_fold 判 incomplete！）。
        db_gap.execute("UPDATE bars SET close=NULL WHERE date=? AND code != 'sh.510300'", (gap_day,))
        db_gap.commit()
        db_gap.execute('PRAGMA query_only=1')

        wf5_gap = walk_forward_summary(db_gap, as_of=self.last, horizon=5)
        self.assertGreaterEqual(len(wf5_gap['incomplete_folds']), 1)
        diag = wf5_gap['diagnostics']
        self.assertLess(diag['independent_signals'], diag['scheduled_signals'])
        self.assertLessEqual(diag['rank_ic_signal_counts']['full_6f'], diag['independent_signals'])
        self.assertLess(diag['rank_ic_signal_counts']['full_6f'], diag['rank_ic_all_scheduled_counts']['full_6f'])
        ec = wf5_gap['exit_comparison']
        self.assertEqual(ec['scope'], 'completed_folds_conditional')
        self.assertEqual(ec['fixed_exit']['status'], 'complete')
        cont = ec['all_scheduled_continuous']
        self.assertEqual(cont['scope'], 'all_scheduled_continuous')
        self.assertEqual(cont['signal_count'], diag['scheduled_signals'])
        self.assertEqual(cont['fixed_exit']['status'], 'incomplete')
        self.assertIsNone(cont['fixed_exit']['net_return'])
        self.assertEqual(cont['fixed_exit']['last_markable_date'], self.days[eval_idx + 1]['date'])


if __name__=='__main__':
    unittest.main()
