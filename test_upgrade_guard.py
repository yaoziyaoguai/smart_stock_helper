"""模拟历史升级保护。旧列和样本在这里独立定义，不依赖外部交接包或线上库。"""
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import auth_service
import action_center
import briefings
import plan_reminders
import personal_records
import db_backend
import guanshi
import quant_auto
import scheduler_health
from scripts import migrate_sqlite_to_pg
from test_quant_auto import QuantFakeFeed
from test_workbench_v2 import FakeMarketFeed
import workbench_v2 as w


# 每张表只列旧版契约。直接建立旧结构，不在当前数据库上删除列或回写历史。
OLD_COLUMNS = {
    'v2_quant_bots': '''id {serial} PRIMARY KEY, name TEXT, strategy_id TEXT, status TEXT, pool TEXT,
        initial_cash DOUBLE PRECISION, cash DOUBLE PRECISION, params_json TEXT, started_date TEXT,
        last_run_date TEXT, last_rebalance_date TEXT, last_synced_at TEXT, regime_state TEXT, regime_note TEXT,
        realized_pnl DOUBLE PRECISION, peak_equity DOUBLE PRECISION, max_drawdown_pct DOUBLE PRECISION,
        total_trades INTEGER, win_trades INTEGER, closed_trades INTEGER, created_at TEXT''',
    'v2_quant_positions': '''bot_id BIGINT, code TEXT, name TEXT, quantity INTEGER, avg_cost DOUBLE PRECISION,
        opened_date TEXT, last_buy_date TEXT, highest_price DOUBLE PRECISION, stop_price DOUBLE PRECISION,
        entry_reason TEXT, PRIMARY KEY(bot_id, code)''',
    'v2_quant_orders': '''id {serial} PRIMARY KEY, bot_id BIGINT, trade_date TEXT, signal_date TEXT, code TEXT,
        name TEXT, side TEXT, quantity INTEGER, exec_price DOUBLE PRECISION, amount DOUBLE PRECISION,
        fee DOUBLE PRECISION, status TEXT, realized_pnl DOUBLE PRECISION, reason TEXT, created_at TEXT''',
    'v2_quant_nav': '''bot_id BIGINT, day TEXT, equity DOUBLE PRECISION, cash DOUBLE PRECISION,
        market_value DOUBLE PRECISION, return_pct DOUBLE PRECISION, benchmark_close DOUBLE PRECISION,
        benchmark_return_pct DOUBLE PRECISION, position_count INTEGER, regime_note TEXT, PRIMARY KEY(bot_id, day)''',
    'v2_trade_plans': '''id {serial} PRIMARY KEY, plan_date TEXT, target_date TEXT, price_basis_date TEXT,
        source_snapshot_id BIGINT, code TEXT, name TEXT, direction TEXT, trigger_price DOUBLE PRECISION,
        stop_price DOUBLE PRECISION, quantity INTEGER, rationale TEXT, linked_order_id BIGINT,
        outcome_status TEXT, outcome_note TEXT, created_at TEXT''',
    'v2_candidate_runs': '''snapshot_date TEXT, mode TEXT, pool TEXT, provenance TEXT, status TEXT, item_count INTEGER,
        universe_source TEXT, coverage_note TEXT, error_message TEXT, recorded_at TEXT, updated_at TEXT,
        PRIMARY KEY(snapshot_date, mode)''',
    'v2_price_alerts': '''id {serial} PRIMARY KEY, code TEXT, name TEXT, rule_type TEXT, threshold DOUBLE PRECISION,
        corp_adjusted_date TEXT, note TEXT, status TEXT, triggered_value DOUBLE PRECISION, triggered_at TEXT,
        created_at TEXT, updated_at TEXT''',
    'v2_alert_settings': '''id INTEGER PRIMARY KEY, enabled INTEGER, channel_type TEXT, webhook_url TEXT, secret_token TEXT,
        notify_order_fill INTEGER, notify_cond_trigger INTEGER, notify_stop_warning INTEGER,
        notify_quant_rebalance INTEGER, updated_at TEXT''',
    'v2_alert_logs': '''id {serial} PRIMARY KEY, dedup_key TEXT UNIQUE, category TEXT, title TEXT, body TEXT,
        status TEXT, error_msg TEXT, created_at TEXT''',
}


def make_legacy(db):
    day, stamp = '2026-11-16', '2026-11-16 20:30:00'
    serial = 'BIGSERIAL' if db_backend.is_postgres_conn(db) else 'INTEGER'
    with db_backend.transaction(db):
        for name, ddl in OLD_COLUMNS.items():
            db.execute(f'CREATE TABLE {name} ({ddl.format(serial=serial)})')
        for strategy, pool, codes, fee in (
            ('etf_rotation', 'etf_core', ('sh.510300', 'sh.518880'), 5),
            ('low_vol_value', 'hs300', ('sh.600036', 'sh.601318', 'sz.000333', 'sh.600900', 'sz.000858'), 5.01),
        ):
            n = len(codes)
            cash = round(100000 - n * (1000 + fee), 2)
            bid = db.execute('''INSERT INTO v2_quant_bots(name, strategy_id, status, pool, initial_cash, cash, params_json,
                started_date, last_run_date, last_rebalance_date, last_synced_at, regime_state, regime_note, realized_pnl,
                peak_equity, max_drawdown_pct, total_trades, win_trades, closed_trades, created_at)
                VALUES(?,?,'active',?,100000,?,'{}',?,?,?,?,'risk_on','旧信号',0,100000,0,?,0,0,?) RETURNING id''',
                             (strategy, strategy, pool, cash, day, day, day, stamp, n, stamp)).fetchone()[0]
            for code in codes:
                db.execute('''INSERT INTO v2_quant_positions VALUES(?,?,?,100,?,?,?,10,9,'旧持仓')''',
                           (bid, code, code, (1000 + fee) / 100, day, day))
                db.execute('''INSERT INTO v2_quant_orders(bot_id, trade_date, signal_date, code, name, side, quantity,
                    exec_price, amount, fee, status, realized_pnl, reason, created_at)
                    VALUES(?,?,?,?,?,'buy',100,10,1000,?,'filled',NULL,'旧成交',?)''', (bid, day, day, code, code, fee, stamp))
            db.execute('''INSERT INTO v2_quant_nav VALUES(?,?,?,?,?,?,4.76,0,?,'旧净值')''',
                       (bid, day, cash + 1000 * n, cash, 1000 * n, round(-fee * n / 1000, 2), n))
        db.execute("""INSERT INTO v2_candidate_runs VALUES(?,'swing','hs300','live_frozen','empty_valid',0,
                    'live_pool','旧范围','',?,?)""", (day, stamp, stamp))
        db.execute("""INSERT INTO v2_trade_plans VALUES(1,?,'2026-11-17',?,NULL,'sh.600036','样本','watch',
                    40,38,100,'旧计划',NULL,'pending','',?)""", (day, day, stamp))
        db.execute("""INSERT INTO v2_price_alerts VALUES(1,'sh.600036','样本','price_above',40,'','旧提醒',
                    'triggered',41,?,?,?)""", (stamp, stamp, stamp))
        db.execute("INSERT INTO v2_alert_settings VALUES(1,0,'feishu','','',1,0,1,0,?)", (stamp,))
        db.execute("INSERT INTO v2_alert_logs VALUES(1,'old:1','order_fill','样本','旧通知','sent','',?)", (stamp,))


def rows(db, table, fields='*'):
    return sorted([dict(row) for row in db.execute(f'SELECT {fields} FROM {table}')], key=repr)


class UpgradeGuard(unittest.TestCase):
    def setUp(self):
        self.source = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'old.sqlite3'
        self.feed = QuantFakeFeed(extra_day=True)

    def assert_history(self, db, original):
        for table, saved in original.items():
            self.assertEqual(rows(db, table, ','.join(saved[0])), saved, table)
        self.assertEqual(db.execute('SELECT count(*) FROM v2_quant_signals').fetchone()[0], 0)
        self.assertEqual(db.execute('SELECT count(*) FROM v2_quant_orders').fetchone()[0], 7)
        self.assertEqual(db.execute('SELECT count(*) FROM v2_quant_positions').fetchone()[0], 7)
        self.assertEqual(db.execute('SELECT count(*) FROM v2_quant_nav').fetchone()[0], 2)
        for table, column in [('v2_trade_plans', 'verification_json'), ('v2_candidate_runs', 'risk_history_json'),
                              ('v2_price_alerts', 'evidence_json'), ('v2_alert_logs', 'event_key')]:
            self.assertIsNone(db.execute(f'SELECT {column} FROM {table}').fetchone()[0], table)
        self.assertEqual(db.execute('SELECT attempts FROM v2_alert_logs').fetchone()[0], 0)
        self.assertEqual(db.execute('SELECT notify_price_alert FROM v2_alert_settings').fetchone()[0], 1)

    def check_upgrade(self, target, schema=None):
        with closing(guanshi.connect(target, user_schema=schema)) as db:
            make_legacy(db)
            original = {table: rows(db, table) for table in OLD_COLUMNS}
            with self.assertRaises(InterruptedError), db_backend.transaction(db):
                w.ensure_v2_schema(db, feed=self.feed)
                raise InterruptedError('中断迁移，回滚到旧结构')
            self.assertEqual({table: rows(db, table) for table in OLD_COLUMNS}, original)
            self.assertFalse(db_backend.has_table(db, 'v2_quant_signals', current_schema_only=True))
        for _ in range(2):
            w.invalidate_v2_schema_cache(target, schema)
            with closing(guanshi.connect(target, user_schema=schema)) as db:
                w.ensure_v2_schema(db, feed=self.feed)
                self.assertEqual([r[0] for r in db.execute('SELECT execution_version FROM v2_quant_bots ORDER BY id')],
                                 ['legacy-v1', 'legacy-v1'])
                self.assert_history(db, original)
                if schema is None:
                    db.execute('PRAGMA query_only=1')
                with db_backend.read_snapshot(db):
                    for bid, count in ((1, 2), (2, 5)):
                        detail = quant_auto.get_bot_detail(db, bid, feed=self.feed)
                        self.assertEqual(detail['execution_version'], 'legacy-v1')
                        self.assertEqual((len(detail['orders']), len(detail['positions'])), (count, count))
                        self.assertEqual(len(detail['nav_curve']), 1)
                        for force in (False, True):
                            self.assertEqual(quant_auto.sync_bot(db, bid, force_rebalance=force, feed=self.feed), detail)
                self.assert_history(db, original)

    def test_sqlite_legacy_rollback_reopen_and_read_only(self):
        self.check_upgrade(self.source)

    def test_sqlite_second_connection_retries_after_busy_upgrade(self):
        with closing(guanshi.connect(self.source)) as owner, closing(guanshi.connect(self.source)) as waiter:
            make_legacy(owner)
            before = {name: rows(owner, name) for name in OLD_COLUMNS}
            waiter.execute('PRAGMA busy_timeout=0')
            with db_backend.transaction(owner):
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    w.ensure_v2_schema(waiter, feed=self.feed)
                self.assertEqual({name: rows(owner, name) for name in OLD_COLUMNS}, before)
            w.ensure_v2_schema(waiter, feed=self.feed)
            self.assert_history(owner, before)

    def migration_source(self):
        stamp = '2026-11-17 15:35:00'
        feed = FakeMarketFeed(datetime.fromisoformat('2026-11-17T15:35:00+08:00'), '2026-11-17')
        with closing(guanshi.connect(self.source)) as db:
            make_legacy(db)
            w.ensure_v2_schema(db, feed=feed)
            w.import_broker_positions(db, dict(raw_text='600519 200 1480', cash=500000.01), feed=feed)
            scheduler_health.record(db, 'patrol', stamp, 3, 2, '漏查一只')
            with db_backend.transaction(db):
                db.execute("""UPDATE v2_trade_plans SET verification_json='{"version":1,"checks":[],"adjustments":[]}'""")
                db.execute("""UPDATE v2_candidate_runs SET risk_history_json='[{"status":"verified"}]'""")
                db.execute("""UPDATE v2_price_alerts SET evidence_json='{"quote_at":"2026-11-16 15:00:00"}'""")
                db.execute('UPDATE v2_alert_settings SET notify_price_alert=0')
                db.execute("""INSERT INTO v2_quant_bots(id, name, strategy_id, status, pool, initial_cash, cash, params_json,
                    started_date, last_synced_at, regime_state, regime_note, realized_pnl, peak_equity, max_drawdown_pct,
                    total_trades, win_trades, closed_trades, created_at, execution_version, predecessor_id)
                    VALUES(3,'新舱','etf_rotation','active','etf_core',100000,100000,'{}','2026-11-17',?,
                           'risk_on','新信号',0,100000,0,0,0,0,?,'open-v2',1)""", (stamp, stamp))
                db.execute("""INSERT INTO v2_quant_signals(bot_id, version, signal_date, available_at, target_date,
                    code, name, side, seq, rank_num, weight, params_json, reason, status)
                    VALUES(3,'open-v2','2026-11-17',?,'2026-11-18','sh.510300','模拟','buy',1,1,0.5,'{}','新意图','pending')""",
                           (stamp,))
            action_center.configure(db, dict(daily_limit=2), stamp)
            with db_backend.transaction(db):
                plan_reminders.attach(db, 1, False, 'local')
                db.execute("INSERT INTO v2_price_alert_owners(alert_id,owner) VALUES(1,'local')")
                event = action_center.emit(db, 'price', 'alert:1', 1, code='sh.600036', observed_at=stamp,
                                           reason='迁移样例：到价，未成交')
            action_center.decide(db, dict(id=event, version=0, action='pending_reconcile'), stamp)
            feed.advance_clock(datetime.fromisoformat('2026-11-17T20:30:00+08:00'), '2026-11-17')
            feed.events_by_code['sh.600519'] = dict(announcements=[dict(date='2026-11-17', title='合成公告', category='其他')])
            # 先记录窗口，再注入待迁出的重试任务，避免调度器在采样过程中领取该任务。
            briefings.tick(db,feed)
            with db_backend.transaction(db):
                db.execute("""INSERT INTO v2_alert_logs(id, dedup_key, category, title, body, status, error_msg,
                    created_at, event_key, target_hash, attempts, attempted_at, next_attempt_at, expires_at, attempt_history)
                    VALUES (2,'fixture:2','price_alert','模拟','模拟','retry','临时失败',?,'price_alert:1','fixture',1,?,
                            '2026-11-17 15:36:00','2026-11-18 15:35:00','[{"status":"retry"}]')""", (stamp, stamp))
            def post(op, **body):
                return personal_records.dispatch(db,'POST',op,body,stamp,None)
            temp=post('accounts',alias='待移除')['account']['id']
            preview=post('delete',account_id=temp,dry_run=True)
            post('delete',account_id=temp,preview_token=preview['preview_token'],confirm_delete=True)
            aid=post('accounts',alias='个人迁移样例')['account']['id']
            post('report',account_id=aid,event_id=event,version=0,status='reported',business_at='2026-11-17',
                 code='sh.600036',side='buy',note='手工自报')
            text='日期,方向,证券代码,成交编号,股数,成交价,成交额,费用合计,净发生额\n2026-11-17,买入,600036,F03,100,10,1000,5,-1005'
            request=dict(account_id=aid,kind='statement',raw_text=text)
            check=post('preview',**request)
            post('confirm',**request,preview_token=check['preview_token'])
            post('link',account_id=aid,event_id=event,entry_key=check['items'][0]['entry_key'],quantity=100)
            # 让新增表同样参与原有逐列迁移校验，不能用空表绕过校验。
            post('checkpoint', account_id=aid, as_at='2026-11-17 15:00:00', source='盘后样例',
                 scope='full', positions={'600036':100}, cash='0', revision=0)
            post('coverage', account_id=aid, enabled=True, allow_query=False, version=0)
            with db_backend.transaction(db):
                import personal_checks
                snapshot = briefings._observe(db,feed,'local',w._now_iso(feed),'evening')
                personal_checks.save_inspections(db,snapshot['coverage'],w._now_iso(feed))
                other = action_center.emit(db,'summary','later',1,observed_at=stamp,reason='核验到时提醒')
            action_center.decide(db,dict(id=other,version=0,action='later',remind_at='2026-11-18 09:00:00'),stamp)
            names = (*OLD_COLUMNS, 'v2_job_health', 'v2_quant_signals', 'v2_account', 'v2_positions', 'v2_position_events',
                     *action_center.TABLES, *plan_reminders.TABLES, *briefings.TABLES, *personal_records.TABLES)
            return {name: rows(db, name) for name in names}

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_migration_after_signal_write_rolls_back_then_replays_twice(self):
        dsn = os.environ['TEST_DATABASE_URL']
        original = self.migration_source()
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            accounts = [auth_service.ensure_admin_user(db, email=f'upgrade-{secrets.token_hex(5)}@example.test',
                                                       password=secrets.token_hex(22)) for _ in range(2)]
            public = {name: rows(db, name) for name in original}
        first, second = accounts
        args = dict(personal_db=self.source, admin_email=first['email'], admin_password=secrets.token_hex(22))
        bulk = db_backend.PgConnection.executemany

        def interrupt(db, sql, records):
            result = bulk(db, sql, records)
            if '.v2_quant_signals(' in sql:
                raise InterruptedError('信号迁入后、事务提交前中断')
            return result

        with patch.object(db_backend.PgConnection, 'executemany', interrupt), self.assertRaises(InterruptedError):
            migrate_sqlite_to_pg.migrate(dsn, **args)
        with closing(guanshi.connect(dsn, user_schema=first['schema_name'])) as db:
            for table in original:
                self.assertEqual(rows(db, table), [], table)
        for n in range(2):
            report = migrate_sqlite_to_pg.migrate(dsn, **args)
            self.assertEqual(report['user_schema'], first['schema_name'])
            if n == 1:
                self.assertEqual(report['v2_account_ledger'], 'target_preserved')
            db_backend.clear_pg_pool(dsn)
            with closing(guanshi.connect(dsn, user_schema=first['schema_name'])) as db:
                for name, saved in original.items():
                    self.assertEqual(rows(db, name, ','.join(saved[0])), saved, name)
            with closing(guanshi.connect(dsn, user_schema=second['schema_name'])) as other:
                for table in original:
                    self.assertEqual(rows(other, table), [], table)
            with closing(guanshi.connect(dsn)) as db:
                self.assertEqual({name: rows(db, name) for name in original}, public)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_postgres_old_schema_rollback_reopen_and_read_only(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        schema = f'user_97{secrets.randbelow(10 ** 10)}'
        with closing(guanshi.connect(dsn)) as db:
            db.execute(f'CREATE SCHEMA {schema}')
        self.check_upgrade(dsn, schema)
