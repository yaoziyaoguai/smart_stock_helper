"""在临时账户、模拟行情与回环 HTTP 上验收导入和计划核验双端流程。"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
from functools import partial
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def loopback_only(event, args):
    if event in ('socket.connect', 'socket.bind'):
        host = args[1][0]
    elif event == 'socket.getaddrinfo':
        host = args[0]
    else:
        return
    if host not in ('127.0.0.1', '::1', 'localhost'):
        raise PermissionError('浏览器测试仅允许本机回环请求')


def check_ledger(db, feed, browse, target: Path):
    import live_http
    from test_workbench_v2 import GuanshiV21CapabilitiesTests

    fixture = GuanshiV21CapabilitiesTests()
    sid = fixture._sc_insert_snap(db, '2026-12-02', 599)
    for day, side, price in ((3, 'buy', 599), (4, 'sell', 620)):
        fixture._sc_set_quote(feed, datetime.fromisoformat(f'2026-12-{day:02d}T10:10:00+08:00'), price)
        order = live_http.dispatch(db, 'POST', '/api/v2/orders', {}, {
            'code': 'sh.688256', 'side': side, 'quantity': 400, 'order_type': 'limit',
            'limit_price': price, 'source_snapshot_id': sid,
        }, feed=feed)['order']
        assert order['status'] == 'filled'

    def original():
        return dict(cash=db.execute('SELECT cash FROM v2_account').fetchone()[0],
                    orders=[dict(r) for r in db.execute('SELECT * FROM v2_orders ORDER BY id')])

    before = original()
    assert before['cash'] == 1008149.22
    assert [r['fee'] for r in before['orders']] == [62.30, 188.48]
    assert before['orders'][1]['realized_pnl'] == 8149.22
    browse('check_tours.cjs', 'ledger')
    assert original() == before
    target.write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding='utf-8')


def check_plan(db, feed, browse, target: Path):
    import market_feed
    import workbench_v2 as w

    code = 'sh.600519'
    day = '2026-12-09'
    feed.advance_clock(datetime.fromisoformat('2026-12-08T16:00:00+08:00'), '2026-12-08')
    w.save_trade_plan(db, dict(code=code, direction='buy_dip', trigger_price=1480, stop_price=1400,
                               quantity=100, target_date=day), feed=feed)
    feed.advance_clock(datetime.fromisoformat('2026-12-09T15:35:00+08:00'), day)
    feed.quotes[code].update(open=758, high=775, low=750, price=760, prev_close=760)
    bar = feed.stock_chart(code)['bars'][-1]
    stock_chart = feed.stock_chart

    def chart(symbol, period='day', limit=160):
        result = stock_chart(symbol, period, limit)
        if symbol == code and period == 'day' and feed.trade_date > day:
            result['bars'][-2] = bar
        return result

    def raw_source(url, timeout):
        rows = []
        if 'SHAREBONUS' in url and '600519' in url:
            if feed.trade_date == day:
                raise market_feed.MarketDataError('分红来源暂不可用')
            rows.append(dict(EX_DIVIDEND_DATE=day, EQUITY_RECORD_DATE='2026-12-08',
                             BONUS_IT_RATIO=10, PRETAX_BONUS_RMB=0))
        return json.dumps({'success': True, 'data': {'list': []}, 'result': {'data': rows}}).encode()

    events = market_feed.MarketFeed(http_get=raw_source, clock=feed._now, time_fn=lambda: feed._now().timestamp(),
                                    enable_datacenter_funda=True)
    observed = {}
    with (patch.object(feed, 'stock_events', events.stock_events), patch.object(feed, 'stock_chart', chart),
          patch.object(w, 'dispatch_alert_if_enabled', wraps=w.dispatch_alert_if_enabled) as alert):
        for phase, expected in [('pending', 'pending'), ('recovered', 'untriggered')]:
            if phase == 'recovered':
                feed.advance_clock(datetime.fromisoformat('2026-12-10T15:35:00+08:00'), '2026-12-10')
                w.reconcile_corporate_actions(db, feed.trade_date, feed=feed)
            browse('check_evidence.cjs', phase)
            plan = db.execute('SELECT * FROM v2_trade_plans').fetchone()
            observed[phase] = dict(status=plan['outcome_status'], history=json.loads(plan['verification_json']),
                                   notifications=db.execute('SELECT COUNT(*) FROM v2_alert_logs').fetchone()[0],
                                   orders=db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0],
                                   calls=alert.call_count)
            assert plan['outcome_status'] == expected, observed
            assert observed[phase]['orders'] == observed[phase]['notifications'] == 0, observed
            alert.assert_not_called()
    target.write_text(json.dumps(observed, ensure_ascii=False, indent=2), encoding='utf-8')


def check_risk(db, feed, browse, target: Path):
    import market_feed
    from test_risk_sources import lift, result

    def raw_source(url, timeout):
        assert 'LIFT_STAGE' in url
        if phase == 'unavailable':
            raise market_feed.MarketDataError('解禁来源中断')
        if phase == 'partial':
            return json.dumps(result(lift('sh.600519', cap=None))).encode()
        if phase == 'all-risk':
            return json.dumps(result(*(lift(c, day=12, ratio=0.05) for c in feed.quotes))).encode()
        return json.dumps(result()).encode()

    observed = {}
    for minute, phase in enumerate(('unavailable', 'partial', 'verified', 'all-risk'), start=35):
        day = '2026-12-10' if phase == 'all-risk' else '2026-12-09'
        feed.advance_clock(datetime.fromisoformat(f'{day}T15:{minute}:00+08:00'), day)
        events = market_feed.MarketFeed(http_get=raw_source, clock=feed._now, enable_datacenter_funda=True)
        with patch.object(feed, 'batch_event_risks', events.batch_event_risks):
            browse('check_evidence.cjs', phase)
        run = db.execute("SELECT * FROM v2_candidate_runs WHERE snapshot_date=? AND mode='swing'", (day,)).fetchone()
        observed[phase] = dict(status=run['status'], count=run['item_count'], history=json.loads(run['risk_history_json']))
        if phase == 'verified':
            assert run['item_count'] > 0 and run['status'] == 'succeeded'
            assert [h['status'] for h in observed[phase]['history']] == ['unavailable', 'partial', 'verified']
        elif phase == 'all-risk':
            assert run['item_count'] == 0 and run['status'] == 'empty_valid'
            prior = db.execute("SELECT risk_history_json FROM v2_candidate_runs WHERE snapshot_date='2026-12-09'").fetchone()
            assert json.loads(prior[0]) == observed['verified']['history']
        else:
            assert run['item_count'] == 0 and run['status'] == 'failed'
            assert db.execute('SELECT COUNT(*) FROM v2_candidate_snapshots').fetchone()[0] == 0
    target.write_text(json.dumps(observed, ensure_ascii=False, indent=2), encoding='utf-8')


def check_patrol(db, feed, browse, target: Path):
    import scheduler_health
    import workbench_v2 as w

    day, code = '2026-12-09', 'sh.600519'
    path = Path(db.execute('PRAGMA database_list').fetchone()[2])
    feed.advance_clock(datetime.fromisoformat(day + 'T09:15:00+08:00'), day)
    for threshold in (1600, 1630, 1650):
        w.create_price_alert(db, dict(code=code, rule_type='price_above', threshold=threshold), feed=feed)
    observed = {}
    for phase, hm, last, high, stamp, count in (
        ('normal', '10:00', 1510, 1520, day + ' 09:59:50', 0),
        ('stale', '10:03', 1610, 1610, day + ' 09:59:50', 0),
        ('outage', '10:06', 1610, 1610, None, 0),
        ('fresh', '10:09', 1610, 1610, day + ' 10:08:50', 1),
        ('close', '15:01', 1580, 1640, day + ' 15:00:00', 1),
    ):
        feed.advance_clock(datetime.fromisoformat(f'{day}T{hm}:00+08:00'), day)
        feed.quotes[code].update(quote_at=stamp, price=last, high=high)
        stats = w.run_scheduled_patrol_all_users(path, feed=feed)
        assert stats['triggered'] == count, stats
        if phase in ('outage', 'fresh', 'close'):
            browse('check_evidence.cjs', phase)
        alerts = w.list_price_alerts(db, feed=feed)
        observed[phase] = dict(quote=feed.quotes[code].copy(), jobs=scheduler_health.read(db)['jobs'], alerts=alerts)
        assert len([a for a in alerts if a['status'] == 'triggered']) == (2 if phase == 'close' else count)
        assert db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0] == 0
    target.write_text(json.dumps(observed, ensure_ascii=False, indent=2), encoding='utf-8')


def check_delivery(db, feed, browse, target: Path):
    import workbench_v2 as w

    def settings():
        return dict(db.execute('SELECT * FROM v2_alert_settings').fetchone())

    w.save_alert_settings(db, dict(enabled=True, channel_type='feishu', webhook_url='https://notify.invalid/original',
                                    secret_token='fixture-signature', notify_price_alert=False), feed=feed)
    original = settings()
    # 模拟升级前的原始日志和若干尚未完成的投递。试发走实际 HTTP、渠道判定与日志写入。
    with db:
        for status in ('sent', 'retry', 'cancelled', 'expired', 'queued', 'unsubscribed', 'sending', 'unknown'):
            db.execute('''INSERT INTO v2_alert_logs(dedup_key,category,title,body,status,created_at,next_attempt_at)
                          VALUES(?, 'order_fill', '模拟通知', 'private-history', ?, '2026-12-09 09:50:00', ?)''',
                       (status, status, '2026-12-09 09:51:00' if status == 'retry' else None))
    calls = []

    def receipt(url, payload, headers):
        assert url == 'https://draft.invalid/sample'
        assert 'sign' not in payload and 'Authorization' not in headers
        calls.append((19024, 0)[len(calls)])
        return 200, json.dumps(dict(code=calls[-1], msg='private-response'))

    # 独立试发连接使用同一模拟时钟，确保读回执时不会出现确认早于试发。
    trial = partial(w.send_test_alert_detached, feed=feed, http_post_fn=receipt)
    with patch.object(w, 'send_test_alert_detached', trial):
        browse('check_evidence.cjs', 'delivery')
        after_test = settings()
        assert original == after_test
        assert calls == [19024, 0]
        logs = w.get_alert_settings(db, feed=feed)['recent_logs']
        accepted, failed = [r for r in logs if r['category'] == 'test']
        assert (accepted['status'], failed['status']) == ('accepted', 'failed')
        assert accepted['read_at'] and accepted['handled_at']
        assert failed['read_at'] is None and failed['handled_at'] is None
        browse('check_evidence.cjs', 'subscriptions')
        assert calls == [19024, 0]
        assert all(value == 1 for k, value in settings().items() if k.startswith('notify_'))
    target.write_text(json.dumps(dict(receipts=calls, unchanged_fields=[k for k in original if original[k] == after_test[k]],
                                      statuses=[r['status'] for r in logs]), indent=2), encoding='utf-8')


def check_quant(db, feed, browse, target: Path):
    import guanshi
    import market_feed
    import quant_auto
    from test_quant_auto import QuantFakeFeed
    from test_upgrade_guard import make_legacy

    # 仅取旧夹具的策略四表，其他用户、通知和手动账户保持独立。
    tables = ('v2_quant_bots', 'v2_quant_positions', 'v2_quant_orders', 'v2_quant_nav')
    with closing(guanshi.connect(':memory:')) as old, db:
        make_legacy(old)
        for table in tables:
            sample = list(old.execute(f'SELECT * FROM {table}'))
            cols = ','.join(sample[0].keys())
            markers = ','.join('?' for _ in sample[0])
            db.executemany(f'INSERT INTO {table} ({cols}) VALUES ({markers})', sample)

    def old_records():
        return {table: [dict(r) for r in db.execute(f'SELECT * FROM {table} WHERE {key} IN (1,2) ORDER BY 1,2')]
                for table, key in zip(tables, ('id', 'bot_id', 'bot_id', 'bot_id'), strict=True)}

    before = old_records()
    assert len(before['v2_quant_orders']) == 7
    quant_auto.invalidate_quant_caches()
    first = QuantFakeFeed()
    first.now_dt = first.now_dt.replace(hour=20, minute=30)
    with patch.object(market_feed, 'default_feed', return_value=first):
        browse('check_evidence.cjs', 'signals')
    assert old_records() == before
    assert db.execute('SELECT COUNT(*) FROM v2_quant_orders').fetchone()[0] == 7
    tomorrow = QuantFakeFeed(extra_day=True)
    halted = db.execute("""SELECT s.code FROM v2_quant_signals s JOIN v2_quant_bots b ON s.bot_id=b.id
                           WHERE b.strategy_id='low_vol_value' AND s.status='pending' ORDER BY s.seq""").fetchone()[0]
    tomorrow.quotes[halted]['tradable'] = False
    with patch.object(market_feed, 'default_feed', return_value=tomorrow):
        browse('check_evidence.cjs', 'opens')
    assert old_records() == before
    assert db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0] == 0
    assert db.execute('SELECT cash FROM v2_account').fetchone()[0] == 1000000
    fills = [dict(r) for r in db.execute('SELECT * FROM v2_quant_orders WHERE bot_id>2 ORDER BY id')]
    assert len({r['code'] for r in fills}) == len(fills) > 0
    assert all(r['trade_date'] == '2026-11-17' and r['signal_date'] == '2026-11-16' for r in fills)
    assert all(r['exec_price'] == tomorrow.quotes[r['code']]['open'] for r in fills)
    view = target.name.split('-')[0]
    rendered = json.loads((target.parent / f'{view}-opens.json').read_text())['bots']
    for bot in rendered:
        rows = [row for row in fills if row['bot_id'] == bot['id']]
        assert len(rows) == len(bot['orders'])
        for row in rows:
            api = next(o for o in bot['orders'] if o['id'] == row['id'])
            for field in ('code', 'signal_date', 'trade_date', 'exec_price', 'quantity', 'amount', 'fee', 'side'):
                assert row[field] == api[field], (row['id'], field)
        cost = sum(round(r['amount'] * 100) + round(r['fee'] * 100) for r in rows)
        assert round(bot['cash'] * 100) == 10_000_000 - cost
    # 同时缺一只核心 ETF 的日线与一只持仓的报价。下一次请求恢复，用真实接口验证可重试。
    quant_auto.invalidate_quant_caches()
    chart = tomorrow.stock_chart
    quotes = tomorrow.batch_quotes
    fetched = False

    def fail_chart_once(code, *args, **kwargs):
        nonlocal fetched
        if code == 'sh.510880' and not fetched:
            fetched = True
            raise market_feed.MarketDataError('模拟单只 ETF 日线故障')
        return chart(code, *args, **kwargs)

    def partial(codes):
        batch = quotes(codes)
        batch.pop('sh.518880', None)
        return batch

    with patch.object(market_feed, 'default_feed', return_value=tomorrow), \
         patch.object(tomorrow, 'stock_chart', fail_chart_once), patch.object(tomorrow, 'batch_quotes', partial):
        browse('check_radar.cjs', 'outage')
    assert old_records() == before
    assert db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0] == 0
    assert db.execute('SELECT cash FROM v2_account').fetchone()[0] == 1000000
    evidence = dict(halted=halted, legacy_rows=7, legacy_unchanged=True, orders=fills,
                    signals=[dict(s) for s in db.execute('SELECT * FROM v2_quant_signals ORDER BY id')])
    target.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')


def check_ai(db, feed, browse, target: Path):
    from types import SimpleNamespace
    import market_feed
    from test_copilot_boundary import Recorder
    import workbench_v2 as w

    code, day = 'sh.600519', feed.trade_date
    model = Recorder()
    model.config = SimpleNamespace(model='echo', type='ollama')
    feed.events_by_code[code] = market_feed.failed_stock_events(code, day, fetch_error='offline')
    feed.quotes[code]['quote_at'] = day + ' 09:45:00'
    with patch.object(w, '_active_llm_adapter', return_value=None):
        browse('check_evidence.cjs', 'ai-local')
    feed.quotes[code]['quote_at'] = day + ' 09:59:50'
    calls = {}
    with patch.object(w, '_active_llm_adapter', return_value=model):
        w.import_broker_positions(db, dict(raw_text='600519 200 1480'), feed=feed)
        browse('check_evidence.cjs', 'ai-original')
        calls['original'] = len(model.requests)
        assert calls['original'] == 3, calls
        feed.quotes[code].update(price=1450, low=1440, pct_change=-3.33)
        events = market_feed.empty_stock_events(code, day)
        events['announcements'] = [dict(date=day, title='新风险事件 <b>保留原文</b>', category='风险')]
        feed.events_by_code[code] = events
        w.import_broker_positions(db, dict(raw_text='600519 200 1510'), feed=feed)
        browse('check_evidence.cjs', 'ai-changed')
        calls['changed'] = len(model.requests) - calls['original']
        assert calls['changed'] == 2, calls
        browse('check_evidence.cjs', 'ai-delay')
        calls['delayed'] = len(model.requests) - sum(calls.values())
        assert calls['delayed'] == 2, calls
    outbound = json.dumps(model.requests, ensure_ascii=False)
    for banned in ('avg_cost', 'pnl_pct', '持仓背景', 'one@example.com', 'two@example.com', '测试甲', '测试乙'):
        assert banned not in outbound
    assert db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0] == 0
    target.write_text(json.dumps(dict(model='fixture', calls=calls, requests=model.requests, result=model.last_text),
                                 ensure_ascii=False, indent=2), encoding='utf-8')


def run(view: str, home: Path, evidence: Path, case: str):
    import auth_service
    import guanshi
    import market_feed
    import workbench_v2
    from test_postgres_auth import _start_test_server
    from test_workbench_v2 import FakeMarketFeed

    path = home / f'{view}.sqlite3'
    feed = FakeMarketFeed(datetime.fromisoformat('2026-12-09T10:00:00+08:00'), '2026-12-09')
    password = secrets.token_hex(20)
    guanshi.initialize(path)
    with closing(guanshi.connect(path)) as db:
        auth_service.ensure_admin_user(db, email='one@example.com', display_name='测试甲', password=password)
        auth_service.register_user(db, email='two@example.com', display_name='测试乙', password=password,
                                   invite_code=auth_service.get_auth_settings(db)['invite_code'])
        workbench_v2.ensure_v2_schema(db, feed=feed)
        invite = auth_service.get_auth_settings(db)['invite_code'] if case == 'onboarding' else ''
        if case == 'onboarding':
            db.execute("UPDATE auth_onboarding SET progress=? WHERE user_id=(SELECT id FROM auth_users WHERE email=?)",
                       (json.dumps({"dismissed": True}), "two@example.com"))
            db.commit()

    def browse(script, *args):
        subprocess.run(['node', str(ROOT / 'scripts' / script), f'http://127.0.0.1:{port}', view, str(evidence), *args],
                       cwd=home, env=dict(os.environ, UI_TEST_PASSWORD=password, UI_TEST_INVITE=invite), check=True, timeout=120)

    with patch.object(market_feed, 'default_feed', return_value=feed):
        config = None
        if case == 'daily':
            from test_hithink_daily import observe, NOW
            from hithink_daily import LocalResearch
            from test_workday_experiment import seed_signals
            for d in (7, 8):
                observe(home / view, NOW.replace(day=d))
            config = LocalResearch(home / view)
            config.brief = partial(config.brief, clock=lambda: NOW.replace(day=8,hour=19))
            feed.advance_clock(NOW.replace(day=8), '2026-12-08')
            with closing(guanshi.connect(path)) as db, db:
                seed_signals(db, '2026-12-07', {'sh.688003':8})
                seed_signals(db, '2026-12-08', {'sh.600519':42})
                db.execute("UPDATE v2_candidate_snapshots SET min_lot=100, min_lot_cost=4200 WHERE code='sh.600519'")
                db.execute("DELETE FROM v2_watchlist")
                db.execute("INSERT INTO v2_watchlist(code,name,added_at) VALUES('sh.600519','样本','2026-12-08')")
        port, stop = _start_test_server(path, hithink=config)
        try:
            if case in ('tours', 'opportunities'):
                import live_http
                from test_quant_auto import QuantFakeFeed
                quant_feed = QuantFakeFeed()
                dispatch = live_http._dispatch_v2
                if case == 'opportunities':
                    from test_selection_lab import build_history
                    from test_workday_experiment import CODES, seed_signals
                    history = home / 'research.sqlite3'
                    if not history.exists():
                        build_history(history, 310)
                    # 为历史研究样本提供独立的当日报价，不能用回测收盘价冒充跟单参考价。
                    for i in range(1, 301):
                        code = f"sz.{i:06}"
                        quant_feed.quotes[code] = dict(quant_feed.quotes["sh.600036"], code=code,
                                                       name=f"示例{i}", price=10.0)
                    with closing(guanshi.connect(path)) as db, db:
                        seed_signals(db, '2026-12-07', {CODES[2]: 8})
                        seed_signals(db, '2026-12-08', dict(zip(CODES, (93.47, 25, 8))))
                        db.execute("UPDATE v2_candidate_snapshots SET entry_reason=?,invalidation_rule=?",
                                   ("收盘走强，近 20 日换手趋稳", "跌破观察位时重新核对走势"))


                def with_market(db, method, path, *args, **kwargs):
                    # 策略回测另需 ETF 与长历史；其余页面使用有盘口指标的看盘夹具。
                    if path.startswith('/api/v2/quant/') and path != '/api/v2/quant/tonight':
                        kwargs['feed'] = quant_feed
                    return dispatch(db, method, path, *args, **kwargs)

                with patch.object(live_http, '_dispatch_v2', with_market):
                    browse('check_tours.cjs' if case == 'tours' else 'check_opportunities.cjs')
                with closing(guanshi.connect(path)) as db:
                    for table in ('v2_orders','v2_quant_orders','v2_conditional_orders',
                                  'v2_trade_plans','v2_price_alerts','auth_ai_usage'):
                        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table
                    bots = [tuple(row) for row in db.execute('SELECT initial_cash, cash FROM v2_quant_bots')]
                    assert bots == ([(30001, 30001)] if case == 'opportunities' else [])
                    assert db.execute('SELECT cash FROM v2_account').fetchone()[0] == 1000000
            elif case == 'daily':
                before = config.path.read_bytes()
                browse('check_hithink_daily.cjs')
                assert config.path.read_bytes() == before
                with closing(guanshi.connect(path)) as db:
                    for table in ('v2_orders', 'v2_quant_orders', 'v2_quant_bots', 'v2_conditional_orders',
                                  'v2_trade_plans', 'v2_price_alerts', 'auth_ai_usage'):
                        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table
                    assert db.execute('SELECT cash FROM v2_account').fetchone()[0] == 1000000
            elif case == 'hithink':
                from hithink_observation import save
                from provider_hithink import write_report
                from test_hithink_observation import collect, NOW
                from test_provider_hithink import collect as sample
                from test_workday_experiment import seed_signals
                with closing(guanshi.connect(path)) as db, db:
                    seed_signals(db, '2026-12-07', {'sh.688003': 8})
                    seed_signals(db, '2026-12-08', {'sh.600519': 93.47, 'sh.688256': 25})
                    # seed_signals 的科创板样本默认 200 股，主板样本按 100 股和对应金额核验。
                    db.execute("UPDATE v2_candidate_snapshots SET min_lot=100, min_lot_cost=signal_close*100 "
                               "WHERE code='sh.600519'")
                report = collect(NOW.replace(day=8))
                report['rows'][0]['valuations']['name'] = '仅本机样本-7319'
                _, daily = save(home / view, report)
                detail = home / f'{view}-small.html'
                write_report(sample(), detail)
                browse('check_hithink.cjs', str(daily), str(detail))
                with closing(guanshi.connect(path)) as db:
                    for table in ('v2_orders', 'v2_quant_orders', 'v2_quant_bots', 'v2_conditional_orders',
                                  'v2_trade_plans', 'v2_price_alerts', 'auth_ai_usage'):
                        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table
                    assert db.execute('SELECT cash FROM v2_account').fetchone()[0] == 1000000
            elif case == 'onboarding':
                browse('check_onboarding.cjs')
                with closing(guanshi.connect(path)) as db:
                    for table in ('v2_orders', 'v2_quant_bots', 'v2_quant_orders', 'v2_conditional_orders', 'auth_ai_usage'):
                        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table
                    assert db.execute('SELECT COUNT(*) FROM v2_trade_plans').fetchone()[0] == 1
                    assert db.execute('SELECT COUNT(*) FROM v2_price_alerts').fetchone()[0] == 1
                    assert db.execute('SELECT cash FROM v2_account').fetchone()[0] == 1000000
            elif case == 'selection':
                from test_selection_lab import build_history
                history = home / 'research.sqlite3'
                if not history.exists():
                    build_history(history, 310)
                browse('check_selection.cjs')
                with closing(guanshi.connect(path)) as db:
                    for table in ('v2_orders', 'v2_quant_bots', 'v2_quant_orders', 'v2_conditional_orders'):
                        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table
            elif case == 'radar':
                check_radar(feed, browse)
            elif case == 'latency':
                browse('check_latency.cjs')
                with closing(guanshi.connect(path)) as db:
                    for table in ('v2_orders', 'v2_conditional_orders', 'v2_trade_plans', 'v2_price_alerts'):
                        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table
                    assert db.execute('SELECT cash FROM v2_account').fetchone()[0] == 1000000
            elif case == 'import':
                browse('check_import.cjs')
            else:
                with closing(guanshi.connect(path)) as db:
                    scenario = {'ledger': check_ledger, 'plan': check_plan, 'risk': check_risk, 'patrol': check_patrol,
                                'delivery': check_delivery, 'quant': check_quant, 'ai': check_ai}[case]
                    scenario(db, feed, browse, evidence / f'{view}-{case}-history.json')
        finally:
            stop()



def check_radar(feed, browse):
    import market_feed
    import quant_v2
    from test_workbench_v2 import _make_bars

    base = feed.pool_snapshot()
    sample = feed.quotes['sh.600519']
    pool = [dict(sample, code=f'sh.{601000+i}', name=f'测试{i:03d}', volume_ratio=2) for i in range(500)]
    missing = [dict(sample, code=f'sh.{603000+i}', name=f'缺日线{i}', volume_ratio=2) for i in range(6)]
    feed.quotes.update({r['code']: r for r in pool + missing})
    snapshot = feed.pool_snapshot
    chart = feed.stock_chart
    below, above = [quant_v2.enrich_bars(_make_bars(drift=d)) for d in (-0.3, 0.3)]

    def read_pool(key, **params):
        return {'hs300': base, 'zz500': pool, 'cyb': missing}.get(key) or snapshot(key, **params)

    def read_chart(code, *a, **kw):
        if code.startswith('sh.603'):
            raise market_feed.MarketDataError('模拟日线服务不可用')
        if code.startswith('sh.601'):
            return {'bars': below if code < 'sh.601120' else above}
        return chart(code, *a, **kw)

    with patch.object(feed, 'pool_snapshot', read_pool), patch.object(feed, 'stock_chart', read_chart):
        browse('check_radar.cjs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-dir', required=True, type=Path)
    parser.add_argument('--case', choices=('import', 'plan', 'risk', 'patrol', 'delivery', 'quant', 'ai', 'onboarding', 'selection', 'opportunities', 'hithink', 'daily', 'tours', 'ledger', 'latency', 'radar'), default='import')
    args = parser.parse_args()
    evidence = args.evidence_dir.resolve()
    evidence.mkdir(parents=True)
    env = {k: os.environ[k] for k in ('PATH', 'GUANSHI_AUDIT_PLAYWRIGHT', 'GUANSHI_AUDIT_CHROME')}
    env.update(LANG='en_US.UTF-8', TZ='Asia/Shanghai')
    sys.path.insert(0, str(ROOT))
    sys.addaudithook(loopback_only)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, dict(env, HOME=tmp, TMPDIR=tmp), clear=True):
        for view in ('desktop', 'mobile'):
            run(view, Path(tmp), evidence, args.case)


if __name__ == '__main__':
    main()
