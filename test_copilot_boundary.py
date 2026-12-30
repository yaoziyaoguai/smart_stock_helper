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

    def test_chinese_and_arabic_personal_lots_buy_price_and_history_never_leak_while_public_queries_pass(self):
        with closing(guanshi.connect(self.path)) as db:
            dirty_history = [
                {'role': 'user', 'content': '昨天我在1523买了两百股茅台，补仓价1498.5'},
                {'role': 'assistant', 'content': '记录：买价是1523，数量为200股，总计五手'},
            ]
            # 1) 混合个人数量（阿拉伯数字 / 中文数字 / 手）与买价 + 公开走势/估值提问：出站必须 0 私人数字与原文
            for q_mix, forbidden in (
                ('我有600519共300股，买价1588.20，走势怎么样？', ('300股', '1588', '我有', '1523', '200股', '两百', '1498', '五手')),
                ('我持有600519两百股，买入价1501，帮我看看走势', ('两百', '1501', '我持有', '1523', '200股', '1498', '五手')),
                ('我刚加仓五手，均价 1512.8，600519 财报与估值怎么看？', ('五手', '1512', '加仓', '1523', '200股', '两百')),
                ('600519 的估值呢？', ('1523', '200股', '两百', '1498', '五手')),
            ):
                rec = Recorder()
                self.chat(db, rec, q_mix, dirty_history)
                self.assertTrue(rec.requests)
                prompt_and_hist = json.dumps([rec.requests[0][1].splitlines()[0], rec.requests[0][3]], ensure_ascii=False)
                self.assertNotIn('300', prompt_and_hist)
                outbound = json.dumps([rec.requests, rec.outputs], ensure_ascii=False)
                for tok in forbidden:
                    self.assertNotIn(tok, outbound, f'{tok} leaked in {q_mix}')

            # 2) 纯个人买卖/盈亏问题（不含公开行情研究意图）：直接本地处理，0 次模型出站调用
            rec_local = Recorder()
            ans_local = self.chat(db, rec_local, '我持有600519两百股，买入价1500，现在亏多少', dirty_history)
            self.assertEqual(rec_local.requests, [])
            self.assertEqual(ans_local['source'], 'quant_rule')

            # 3) 普通公开投研提问（券商板块、200 股最低手续费）不被误拦
            for pub_q in ('券商板块近期走势怎么样？', '200 股最低手续费怎么算？'):
                rec_pub = Recorder()
                self.chat(db, rec_pub, pub_q, [])
                self.assertTrue(rec_pub.requests)
                self.assertIn(pub_q, rec_pub.requests[0][1])

            # 4) 盲测回归：看盘停在另一只股票（sh.688256）时，本地副驾正确切换到提问点名的代码/简称、算清口述持仓成本盈亏并保留混合术语百科，且一般分仓/T+1 提问不误落入空模拟组合
            with patch.object(w, '_active_llm_adapter', return_value=None):
                mix_ans = w.chat_stock_ai(
                    db,
                    dict(code='sh.688256', question='我有600519共300股，买价1588.20，帮我看看走势和最大回撤是什么意思？'),
                    feed=self.feed,
                )
                self.assertEqual(mix_ans['facts']['code'], 'sh.688256')
                self.assertIn('本地核验** · sh.600519', mix_ans['answer'])
                self.assertIn('贵州茅台（sh.600519）', mix_ans['answer'])
                self.assertIn('300 股', mix_ans['answer'])
                self.assertIn('1588.20 元', mix_ans['answer'])
                self.assertIn('最大回撤', mix_ans['answer'])
                self.assertNotIn('寒武纪', mix_ans['answer'])

                t1_alloc = w.chat_stock_ai(
                    db,
                    dict(code='sh.688256', question='明天能卖吗？单只股票一般买几成仓位比较稳妥？'),
                    feed=self.feed,
                )
                self.assertIn('T+1', t1_alloc['answer'])
                self.assertIn('10%–20%', t1_alloc['answer'])
                self.assertNotIn('本地模拟组合', t1_alloc['answer'])

            rec_alias = Recorder()
            with patch.object(w, '_active_llm_adapter', return_value=rec_alias):
                alias_ans = w.chat_stock_ai(
                    db,
                    dict(code='sh.688256', question='我买了200股茅台成本1550，现在风险大吗？'),
                    feed=self.feed,
                )
            self.assertEqual(rec_alias.requests, [])
            self.assertEqual(alias_ans['facts']['code'], 'sh.688256')
            self.assertIn('本地核验** · sh.600519', alias_ans['answer'])
            self.assertIn('贵州茅台（sh.600519）', alias_ans['answer'])
            self.assertIn('200 股', alias_ans['answer'])
            self.assertIn('1550.00 元', alias_ans['answer'])
            self.assertNotIn('本地模拟组合', alias_ans['answer'])
