from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import db_backend
import guanshi
import live_http
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


class ImportCases:
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 12, 9, 10, tzinfo=SHANGHAI), '2026-12-09')
        self.db, self.other = self.databases()
        for db in (self.db, self.other):
            self.addCleanup(db.close)
            w.ensure_v2_schema(db, feed=self.feed)

    def preview(self, raw):
        return w.import_broker_positions(self.db, dict(raw_text=raw, dry_run=True), feed=self.feed)

    def state(self, db):
        tables = ('account', 'positions', 'orders', 'conditional_orders', 'position_events', 'equity_curve',
                  'corp_actions_applied', 'quant_bots', 'quant_positions', 'quant_orders', 'quant_nav', 'candidate_snapshots')
        return {name: sorted((tuple(r) for r in db.execute(f'SELECT * FROM v2_{name}')), key=repr) for name in tables}

    def request(self, payload, *, user=1, op='import'):
        return live_http.dispatch(self.db, 'POST', '/api/v2/account/' + op, {}, payload,
                                  feed=self.feed, user={'id': user}, external=True)

    def test_confirm_binds_input_account_and_actor_and_rolls_back(self):
        before, other = self.state(self.db), self.state(self.other)
        body = dict(raw_text='600519 200 1480', mode='merge', cash=500000.01)
        preview = self.request(dict(body, dry_run=True))
        self.assertEqual(preview['mapping'], dict(code=1, quantity=2, avg_cost=3))
        self.assertEqual(preview['items'][0]['change'], 'add')
        self.assertEqual((preview['cash_before'], preview['cash_after']), (1000000, 500000.01))
        confirm = dict(body, preview_token=preview['preview_token'])
        for change in (dict(cash=0), dict(raw_text='600519 300 1480'), dict(mode='replace'), dict(preview_token='')):
            with self.assertRaises(ValueError):
                self.request({**confirm, **change})
        with self.assertRaises(ValueError):
            self.request(confirm, user=2)
        with patch.object(w, '_record_position_events', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.request(confirm)
        self.assertEqual(self.state(self.db), before)
        self.request(confirm)
        after = self.state(self.db)
        self.assertEqual(after['positions'][0][0], 'sh.600519')
        with self.assertRaises(ValueError):
            self.request(confirm)
        self.assertEqual(after, self.state(self.db))
        self.assertEqual(other, self.state(self.other))
        self.assertEqual(after['quant_orders'], before['quant_orders'])
        reset = self.request(dict(dry_run=True, initial_cash=100000), op='reset')
        self.assertEqual(reset['counts']['positions'], 1)
        payload = dict(initial_cash=100000, preview_token=reset['preview_token'])
        with self.assertRaises(ValueError):
            self.request(payload, op='reset')
        self.assertEqual(self.state(self.db), after)
        self.request(dict(payload, confirm_reset=True), op='reset')
        self.assertFalse(self.state(self.db)['positions'])
        with self.assertRaises(ValueError):
            self.request(dict(payload, confirm_reset=True), op='reset')

    def test_invalid_or_duplicate_rows_block_whole_batch(self):
        before = self.state(self.db)
        for bad in ('600519,100,15', 'garbage,200,10', '000001,2.01,10', '000001,-5,10',
                    '000001,100,-5', '000001,,100', '000001,200,'):
            text = '600519,200,1480\n' + bad
            report = self.preview(text)
            self.assertIn('第 2 行', report['warnings'][0])
            self.assertIsNone(report['preview_token'])
            with self.assertRaises(ValueError):
                w.import_broker_positions(self.db, dict(raw_text=text), feed=self.feed)
        with self.assertRaisesRegex(ValueError, '列冲突'):
            self.preview('代码,数量,持有数量,成本\n600519,100,200,1480')
        self.assertEqual(before, self.state(self.db))

    def test_preview_preserves_columns_and_distinguishes_missing_from_zero(self):
        before = self.state(self.db)
        for raw, expected in [('600519 200 1480.00', 8000), ('600519 200 1480.01', 7998),
                              ('600519 贵州茅台 200 1520', 0), ('成本价,股票余额,证券代码,名称\n1480,200,600519,贵州茅台', 8000)]:
            with self.subTest(raw=raw):
                row, = self.preview(raw)['items']
                self.assertEqual((row['quantity'], row['market_value'], row['pnl']), (200, 304000, expected))
        row, = self.preview('证券代码\t证券简称\t成本价\t持仓数量\n000001\t平安银行\t10.21\t100')['items']
        self.assertEqual((row['code'], row['avg_cost'], row['quantity']), ('sz.000001', 10.21, 100))
        with patch.object(self.feed, 'batch_quotes', return_value={}):
            report = self.preview('600519 200 1480')
            self.assertIsNone(report['total_market_value'])
            row, = report['items']
            self.assertEqual(row['avg_cost'], 1480)
            for key in ('confirmed_price', 'market_value', 'pnl', 'pnl_pct'):
                self.assertIsNone(row[key])
        for raw in ('证券代码,持仓数量\n600519,200', '600519\t200\t'):
            report = self.preview(raw)
            row, = report['items']
            self.assertEqual(row['market_value'], 304000)
            for key in ('avg_cost', 'pnl', 'pnl_pct'):
                self.assertIsNone(row[key])
            self.assertIsNone(report['preview_token'])
        self.assertEqual(self.state(self.db), before)


class SQLiteImport(ImportCases, unittest.TestCase):
    def databases(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return tuple(guanshi.connect(root / name) for name in ('one.db', 'two.db'))


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
class PostgresImport(ImportCases, unittest.TestCase):
    def databases(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        schemas = ('user_4101', 'user_4102')
        with closing(guanshi.connect(dsn)) as db:
            for schema in schemas:
                db_backend.init_pg_user_schema(db, schema)
        return tuple(guanshi.connect(dsn, user_schema=s) for s in schemas)
