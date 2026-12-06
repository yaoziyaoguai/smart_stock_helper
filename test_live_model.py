"""归档 → 可复现的离线模型实验 → 回导。固定行情均为测试样本。"""
import csv
import io
import json
import sqlite3
import unittest
from copy import deepcopy
from datetime import date, timedelta

from guanshi import encoded, NotFound
from live_model import fit_challenger, get_challenger, import_challenger, init_model, training_csv


class ChallengerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE archives (day TEXT PRIMARY KEY, compact BLOB, verified INTEGER, origin TEXT)')
        init_model(self.db)

    def fill(self, count):
        days = [(date(2019,1,1)+timedelta(days=i)).isoformat() for i in range(count)]
        for i, day in enumerate(days):
            stocks = []
            for j in range(4):
                stocks.append(dict(code=f'sh.{600000+j}', name=f'测试{j}', tradable=True, is_st=False,
                                   momentum_pct={'5':j,'20':j+1.,'120':j*2.},
                                   adjusted_close=10+(j+1)*i*.01))
            self.db.execute('INSERT INTO archives VALUES(?,?,1,"provider")',
                            (day, encoded(dict(previous_trading_date=days[i-1] if i else None, stocks=stocks))))
        return days

    def test_rolling_features_mature_labels_and_membership_coverage(self):
        days = self.fill(10)
        self.db.execute("UPDATE archives SET verified=0 WHERE day=?", (days[6],))
        self.db.execute("UPDATE archives SET origin='import' WHERE day=?", (days[8],))
        data = training_csv(self.db, days[8])
        rows = list(csv.DictReader(io.StringIO(data.decode())))
        self.assertEqual(max(row['date'] for row in rows), days[8])
        self.assertEqual(rows[-1]['verified'], '0')
        self.assertEqual(rows[0]['end5'], days[5])
        self.assertTrue(all(row['end5'] == '' for row in rows[4:]))
        self.assertTrue(all(row['end20'] == '' for row in rows))
        self.assertEqual(fit_challenger(data)['horizons']['5']['status'], 'insufficient')
        with self.assertRaisesRegex(ValueError,'没有足够'):
            import_challenger(self.db,fit_challenger(data))
        with self.assertRaises(NotFound):
            training_csv(self.db, '2018-12-31')
        self.db.execute('DELETE FROM archives WHERE day=?', (days[3],))
        with self.assertRaisesRegex(ValueError,'缺少交易日'):
            training_csv(self.db, days[-1])

    def test_three_horizons_fit_and_verify_without_future_labels(self):
        days = self.fill(1210)
        through = days[-2]
        data = training_csv(self.db, through)
        artifact = fit_challenger(data, features=['mom5','mom120'],ridge=.1)
        for h in ('5','20','120'):
            model = artifact['horizons'][h]
            self.assertEqual(model['status'],'ready')
            valid = model['validation']
            self.assertLess(valid['train_last_label'], valid['validation_start'])
            self.assertLessEqual(valid['validation_end'],through)
            self.assertGreaterEqual(valid['validation_periods'],3)
            windows = valid['periods']
            self.assertTrue(all(a['end'] < b['date'] for a,b in zip(windows,windows[1:])))
        fake = deepcopy(artifact)
        fake['horizons']['5']['validation']['model_mean_excess'] = 5.
        with self.assertRaisesRegex(ValueError,'重算'):
            import_challenger(self.db, fake)
        fake = dict(artifact, dataset_sha256='0'*64)
        with self.assertRaisesRegex(ValueError,'指纹'):
            import_challenger(self.db,fake)
        self.assertEqual(get_challenger(self.db,days[-3],5)['status'],'missing')
        import_challenger(self.db, json.loads(json.dumps(artifact)))
        model = get_challenger(self.db,days[-1],120)
        self.assertEqual(model['status'],'ready')
        self.assertEqual(model['dataset_through'],through)
        self.assertLess(model['trained_through'],through)
        self.assertEqual(sorted(r['model_rank'] for r in model['rows']), [1,2,3,4])
        self.assertTrue(all('decision' not in r for r in model['rows']))
        # 同一期研究模型可换参数；已冻结的交易日报始终从另一个表读取。
        alternative = fit_challenger(data, features=['mom20'],ridge=.5)
        import_challenger(self.db,alternative)
        stored = json.loads(self.db.execute('SELECT artifact FROM challengers').fetchone()[0])
        self.assertEqual(stored['ridge'],.5)
        self.assertEqual(stored['features'],['mom20'])

    def test_invalid_parameters(self):
        for bad in (float('nan'), True, 0, 101):
            with self.assertRaisesRegex(ValueError,'岭系数'):
                fit_challenger(b'', ridge=bad)
        for bad in ([], ['mom5','mom5'], ['target']):
            with self.assertRaisesRegex(ValueError,'动量特征'):
                fit_challenger(b'', features=bad)
