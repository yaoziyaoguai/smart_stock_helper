"""助手出站采用模型桩全程记录；用独立数据库核对模型工具未触发交易。"""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import db_backend
import guanshi
import llm_provider
import market_feed
from test_workbench_v2 import FakeMarketFeed, SHANGHAI
import workbench_v2 as w


CODE = 'sh.600519'
DAY = '2026-12-09'


class Recorder:
    config = SimpleNamespace(model='fixture')
    step_usages = ()
    last_text = '未经核实的答复，现价 98456.12 元。'

    def __init__(self, *rounds):
        self.rounds = iter(rounds)
        self.requests = []
        self.outputs = []

    def start_session(self, prompt, question, tools, history):
        self.requests.append([prompt, question, tools, history])
        return self

    def step(self):
        calls = next(self.rounds, ())
        return [llm_provider.ToolCall(str(i), name, args) for i, (name, args) in enumerate(calls)]

    def add_tool_results(self, results):
        self.outputs.append([result for call, result in results])

    def generate_text_with_usage(self, prompt, messages, temperature):
        self.requests.append([prompt, messages])
        return self.last_text, llm_provider.UsageStats()


class CopilotBoundary(unittest.TestCase):
    def setUp(self):
        self.feed = FakeMarketFeed(datetime(2026, 12, 9, 10, tzinfo=SHANGHAI), DAY)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'copilot.db'
        guanshi.initialize(self.path)

    def chat(self, db, model, question, history=None):
        with patch.object(w, '_active_llm_adapter', return_value=model):
            return w.chat_stock_ai(db, dict(code=CODE, question=question, history=history), feed=self.feed)

    def test_portfolio_answer_does_not_match_orders_or_trigger_alerts(self):
        with closing(guanshi.connect(self.path)) as db:
            w.import_broker_positions(db, dict(raw_text='600519 100 1389.18'), feed=self.feed)
            order = w.submit_order(db, dict(code=CODE, side='buy', quantity=100,
                                            order_type='limit', limit_price=1480), feed=self.feed)
            self.assertEqual(order['order']['status'], 'pending')
            w.create_price_alert(db, dict(code=CODE, rule_type='price_below', threshold=1480), feed=self.feed)
            self.feed.quotes[CODE].update(price=1450, low=1440)
            self.feed.events_by_code[CODE] = dict(fetch_status='partial', _unlocks_ok=False)
            def ledger():
                return {table: [tuple(r) for r in db.execute('SELECT * FROM v2_' + table)] for table in (
                    'orders', 'positions', 'account', 'conditional_orders', 'price_alerts', 'alert_logs',
                    'position_events', 'corp_actions_applied', 'equity_curve', 'quant_orders')}
            before = ledger()
            for adapter in (None, Recorder([('analyze_my_portfolio', {})])):
                with self.subTest(local=adapter is None):
                    answer = self.chat(db, adapter, '诊断我的持仓与组合风险')
                    self.assertIn('总资产', answer['answer'])
                    self.assertIn('限售解禁未核验', answer['answer'])
                    self.assertEqual(answer['facts']['price'], 1450)
                    self.assertEqual(before, ledger())

    def test_plan_card_and_untrusted_text_are_not_sent_back_as_tool_result(self):
        with closing(guanshi.connect(self.path)) as db:
            model = Recorder([('create_trade_plan_card', dict(code=CODE, direction='watch', rationale='仅本地卡片说明'))])
            answer = self.chat(db, model, '为 600519 生成计划，理由是不能对外的个人记录')
            self.assertEqual(answer['created_plans'][0]['rationale'], '仅本地卡片说明')
            self.assertEqual(model.outputs, [[{'ok': True}]])
            self.assertNotIn('不能对外', json.dumps(model.requests, ensure_ascii=False))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0], 0)

    def test_sqlite_boundaries(self):
        with closing(guanshi.connect(self.path)) as db:
            self.check_public_tools(db)

    @unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_pg_boundaries(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as root:
            for schema in ('user_4701', 'user_4702'):
                db_backend.init_pg_user_schema(root, schema)
                with closing(guanshi.connect(dsn, user_schema=schema)) as db:
                    self.check_public_tools(db)

    def check_public_tools(self, db):
        w.import_broker_positions(db, dict(raw_text='600519 300 1389.18', cash=316451.22), feed=self.feed)
        self.feed.events_by_code[CODE] = market_feed.failed_stock_events(CODE, DAY, fetch_error='private-upstream')
        model = Recorder([('get_stock_snapshot', {'code': CODE}), ('analyze_my_portfolio', {}),
                          ('screen_market_stocks', {'pool': 'watchlist'}), ('compare_stocks', {'codes': [CODE, '688256']})],
                         [('create_trade_plan_card', {'code': CODE, 'direction': 'watch', 'rationale': 'private-card'})],
                         [('get_stock_snapshot', {'code': CODE})])
        answer = self.chat(db, model, '分析公告。我的券商账号 987632145，API_KEY=fixture-private，备注个人登记', [
            {'role': 'user', 'content': '交割单,姓名,用户标签,成交金额\n13700000123,陈某,hidden_id,7777.89'},
            {'role': 'assistant', 'content': '模拟持仓 300 股，账户余额 316451.22 元'},
        ])
        self.assertEqual(len(model.requests), 2)
        outbound = json.dumps([model.requests, model.outputs], ensure_ascii=False)
        for value in ('fixture-private', '987632145', '个人登记', '13700000123', '陈某', 'hidden_id',
                      '7777.89', '316451.22', '1389.18', 'private-card', 'private-upstream',
                      'user_position', 'position_ratio_pct', 'active_conditional_orders'):
            with self.subTest(value=value):
                self.assertFalse(value in outbound)
        snapshot, portfolio, watch, comparison = model.outputs[0]
        self.assertIn('未核验', json.dumps(snapshot['events'], ensure_ascii=False))
        self.assertIn('未核验', json.dumps(comparison['items'], ensure_ascii=False))
        self.assertNotIn('summary', portfolio)
        self.assertNotIn('top_candidates', watch)
        self.assertIn('未核验', answer['answer'])
        self.assertIn('1520', answer['answer'])
        self.assertEqual(answer['created_plans'], [])
        self.assertEqual(db.execute('SELECT COUNT(*) FROM v2_trade_plans').fetchone()[0], 0)
        print('模拟助手：3 轮工具、1 次汇总；未核验标识保留，出站无私有字段')
