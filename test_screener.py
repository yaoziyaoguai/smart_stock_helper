"""候选、筛选计数与异常行情隔离。只读模拟行情、内存账户。"""
import json
import os
import unittest
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import db_backend
import guanshi
import live_http
import market_feed
import quant_v2
import screener
import workbench_v2 as wb
from test_workbench_v2 import FakeMarketFeed, SHANGHAI, _make_bars


class RadarTests(unittest.TestCase):
    def setUp(self):
        self.db = db_backend.connect_sqlite(':memory:')
        self.addCleanup(self.db.close)
        self.feed = FakeMarketFeed(datetime(2026, 12, 4, 15, 5, tzinfo=SHANGHAI), '2026-12-04')
        self.offline = self.enterContext(patch.object(market_feed, '_default_http_get', side_effect=AssertionError('禁止外联')))

    def read(self, **filters):
        return wb.screen_pool(self.db, feed=self.feed, **filters)

    def test_rating_and_minimum_apply_to_final_scores_only(self):
        result = self.read(enrich_bars=True)
        top = {r['code'] for r in result['rows'] if r['total_score'] >= 70}
        self.assertEqual(len(top), 5)
        self.assertEqual({r['code'] for r in self.read(enrich_bars=True, min_score=70)['rows']}, top)
        self.assertEqual(self.read(enrich_bars=True, min_score=80)['matched_count'], 1)
        group = self.read(enrich_bars=True, rating_filter='strong_bull')
        self.assertEqual(group['matched_count'], 5)
        self.assertEqual(sum(group['counts'].values()), 6)
        self.assertEqual(group['counts']['strong_bull'], 5)
        self.assertEqual(sum(self.read(q='寒武')['counts'].values()), 1)
        self.assertEqual(sum(self.read(q='无此股票')['counts'].values()), 0)

    def test_screen_pool_returns_authoritative_session_and_trade_date(self):
        result = self.read()
        self.assertEqual(result['trade_date'], '2026-12-04')
        self.assertEqual(result['session']['today'], '2026-12-04')
        self.assertEqual(result['session']['state'], 'closed')
        self.assertFalse(result['session']['is_trading_hours'])
        self.assertIn('now', result['session'])

        # 快照缺少 trade_date 时回退到会话当天；旧交易日则识别为休市日
        rows = self.feed.pool_snapshot()
        stripped = [{k: v for k, v in row.items() if k != 'trade_date'} for row in rows]
        with patch.object(self.feed, 'pool_snapshot', return_value=market_feed.PoolSnapshot(stripped, expected=len(stripped))):
            fallback = self.read()
        self.assertEqual(fallback['trade_date'], '2026-12-04')
        self.assertEqual(fallback['session']['today'], '2026-12-04')
        self.assertEqual(fallback['session']['state'], 'closed')
        stale = [dict(row, trade_date='2026-12-03') for row in stripped]
        with patch.object(self.feed, 'pool_snapshot', return_value=market_feed.PoolSnapshot(stale, expected=len(stale))):
            holiday = self.read()
        self.assertEqual(holiday['trade_date'], '2026-12-03')
        self.assertEqual(holiday['session']['state'], 'holiday')
        self.assertFalse(holiday['session']['is_trading_hours'])

        # scan_id 续扫分页同样携带权威 session 与 trade_date
        token = self.api(interactive='1', enrich_bars='1', limit='5')['scan_id']
        first = self.api(scan_id=token, advance='0')
        self.assertEqual(first['trade_date'], '2026-12-04')
        self.assertEqual(first['session']['today'], '2026-12-04')
        self.assertEqual(first['session']['state'], 'closed')
        self.assertFalse(first['session']['is_trading_hours'])

    def test_ma20_no_truncation(self):
        sample = self.feed.quotes['sh.600519']
        self.feed.quotes = {f'sh.{601000+i}':dict(sample, code=f'sh.{601000+i}') for i in range(300)}
        expected = list(self.feed.quotes)[120:]
        up = quant_v2.enrich_bars(_make_bars(start_price=100, days=80, drift=0.3))
        down = quant_v2.enrich_bars(_make_bars(start_price=100, days=80, drift=-0.3))
        self.assertLess(down[-1]['close'], down[-1]['ma20'])
        self.assertGreater(up[-1]['close'], up[-1]['ma20'])
        self.feed.stock_chart = lambda c, *args: {'bars': up if c in expected else down}
        for order in ('desc', 'asc'):
            pages = [self.read(above_ma20=True, sort_dir=order, offset=offset) for offset in (0, 120)]
            self.assertEqual([p['matched_count'] for p in pages], [180, 180])
            self.assertEqual([p['has_more'] for p in pages], [True, False])
            self.assertCountEqual([r['code'] for p in pages for r in p['rows']], expected)

    def test_zz500_primary_coverage(self):
        calls = []
        def remote(url, timeout):
            q = parse_qs(urlsplit(url).query)
            p, n = int(q['pn'][0]), int(q['pz'][0])
            calls.append(p)
            diff = [dict(f12=str(600000+i), f13=1, f14='测试', f2=10, f5=200)
                    for i in range((p-1)*n, min(500, p*n))]
            return json.dumps(dict(data=dict(total=500, diff=diff))).encode()
        feed = market_feed.MarketFeed(http_get=remote, clock=self.feed._now, enable_datacenter_funda=False)
        rows = feed.pool_snapshot('zz500')
        self.assertEqual(len({r['code'] for r in rows}), 500)
        self.assertEqual(sorted(calls), [1, 2, 3, 4, 5])

    def test_no_invented_sector(self):
        feed = market_feed.MarketFeed(http_get=self.offline, clock=self.feed._now)
        feed._sector_name_map['BK1036'] = '半导体'
        codes = [f'sh.{600000+i}' for i in range(100)]
        with patch.object(feed, '_get_csindex_codes', return_value=codes), \
             patch.object(feed, '_enrich_items_meta'), \
             patch.object(feed, 'batch_quotes', return_value={c:dict(code=c, industry='银行', price=10, prev_close=10) for c in codes}):
            with self.assertRaises(market_feed.MarketDataError):
                feed._load_pool_tencent('sector:BK1036')

    def test_sample_limit_is_not_the_full_exchange_count(self):
        def remote(url, timeout):
            q = parse_qs(urlsplit(url).query)
            p, n = int(q['pn'][0]), int(q['pz'][0])
            total = 1350 if 't:80' in q['fs'][0] else 68
            diff = [dict(f12=str(300000+i), f13=0, f14='测试', f2=10, f5=200)
                    for i in range((p-1)*n, min(total, p*n))]
            return json.dumps(dict(data=dict(total=total, diff=diff))).encode()
        feed = market_feed.MarketFeed(http_get=remote, clock=self.feed._now, enable_datacenter_funda=False)
        sample = feed.pool_snapshot('cyb')
        self.assertEqual((len(sample), sample.expected, sample.sample), (200, 200, True))
        sector = feed.pool_snapshot('sector:BK1036')
        self.assertEqual((len(sector), sector.expected, sector.sample), (68, 68, False))

    def api(self, uid=1, **params):
        return live_http._dispatch_v2(self.db, 'GET', '/api/v2/screener', params, {},
                                      feed=self.feed, user={'id': uid})

    def test_scan_progress_no_duplicates_or_cross_user_reads(self):
        sample = self.feed.quotes['sh.600519']
        self.feed.quotes = {f'sh.{601000+i}':dict(sample, code=f'sh.{601000+i}') for i in range(37)}
        with patch.object(self.feed, 'stock_chart', wraps=self.feed.stock_chart) as charts:
            first = self.api(interactive='1', enrich_bars='1', limit='5')
            token = first['scan_id']
            self.assertEqual(charts.call_count, 0)
            with self.assertRaises(ValueError):
                self.api(uid=2, scan_id=token, advance='0')
            progress = self.api(scan_id=token, advance='0')
            self.assertEqual(self.api(scan_id=token, advance='0'), progress)
            self.assertEqual(progress['scan']['checked'], charts.call_count)
            self.assertLess(charts.call_count, 37)
            while progress['scan']['pending']:
                progress = self.api(scan_id=token, advance=str(progress['scan']['checked']))
            self.assertEqual(progress['matched_count'], 37)
            self.assertTrue(all(r['bar_scored'] for r in progress['rows']))
            self.assertEqual(charts.call_count, 37)
            self.feed.quotes.clear()
            group = self.api(scan_id=token, rating='strong_bull')
            self.assertEqual(group['matched_count'], progress['counts']['strong_bull'])
            self.assertEqual(self.api(scan_id=token, sort_dir='asc')['matched_count'], 37)
            self.assertEqual(charts.call_count, 37)

    def test_recent_scans_survive_another_users_search_and_expire_after_inactivity(self):
        with patch.object(screener, '_scans', OrderedDict()), patch.object(screener, 'time') as clock:
            clock.monotonic.return_value = 0
            one = screener.remember('第一张榜', (1,))
            for i in range(60):
                screener.remember(i, (2,))
            clock.monotonic.return_value = 590
            two = screener.remember('第二张榜', (1,))
            self.assertEqual(screener.recall(one, (1,)), '第一张榜')
            clock.monotonic.return_value = 601
            self.assertEqual(screener.recall(one, (1,)), '第一张榜')
            self.assertEqual(screener.recall(two, (1,)), '第二张榜')
            clock.monotonic.return_value = 1202
            with self.assertRaises(screener.ScanExpired):
                screener.recall(one, (1,))

    def test_absence_is_not_a_negative_result(self):
        self.feed.quotes['sh.600519']['roe'] = None
        self.assertEqual(self.read(min_roe=5)['scan']['missing_metrics'], 1)
        with patch.object(self.feed, 'stock_chart', side_effect=market_feed.MarketDataError("501")):
            for opt in [{'above_ma20': True}, {'enrich_bars': True}]:
                result = self.read(**opt)
                self.assertEqual(result['rows'], [])
                self.assertEqual(result['scan']['unavailable'], 6)

    def test_outage_stops_at_first_batch_and_can_resume(self):
        sample = self.feed.quotes['sh.600519']
        self.feed.quotes = {f'sh.{601000+i}': dict(sample, code=f'sh.{601000+i}') for i in range(19)}
        token = self.api(interactive='1', enrich_bars='1')['scan_id']
        with patch.object(self.feed, 'stock_chart', side_effect=market_feed.MarketDataError('上游异常')) as chart:
            paused = self.api(scan_id=token, advance='0')
            self.assertTrue(paused['scan']['paused'])
            self.assertEqual(paused['scan']['checked'], 0)
            self.assertEqual(live_http._market_gaps('/api/v2/screener', paused), ['scan_day'])
            self.assertEqual(chart.call_count, 12)
            with self.assertRaises(ValueError):
                self.api(scan_id=token, advance='12')
        first = self.api(scan_id=token, advance='0')
        self.assertFalse(first['scan']['paused'])
        self.assertEqual(first['scan']['checked'], 12)
        result = self.api(scan_id=token, advance='12')
        self.assertEqual(result['matched_count'], 19)
        self.assertEqual(result['scan']['unavailable'], 0)

    def test_freeze_uses_the_verified_snapshot_and_records_partial_coverage(self):
        rows = self.feed.pool_snapshot()
        with patch.object(self.feed, 'pool_snapshot', return_value=market_feed.PoolSnapshot(rows, expected=300)):
            with self.assertRaisesRegex(market_feed.MarketDataError, '6/300'):
                wb.freeze_closing_candidates(self.db, feed=self.feed)
        run = self.db.execute('SELECT status, item_count FROM v2_candidate_runs').fetchone()
        self.assertEqual(tuple(run), ('failed', 0))
        with patch.object(self.feed, 'pool_snapshot', side_effect=[rows, rows[:1]]) as read:
            self.assertGreater(len(wb.freeze_closing_candidates(self.db, feed=self.feed)), 1)
        self.assertEqual(read.call_count, 1)

    @unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), '需要独立测试 PostgreSQL')
    def test_scan_reconnect_only_in_original_schema(self):
        dsn = os.environ['TEST_DATABASE_URL']
        guanshi.initialize(dsn)
        with closing(guanshi.connect(dsn)) as db:
            for schema in ['user_4621', 'user_4622']:
                db_backend.init_pg_user_schema(db, schema)

        def call(schema, **params):
            with closing(db_backend.connect(dsn, user_schema=schema)) as db:
                return live_http._dispatch_v2(db, 'GET', '/api/v2/screener', params, {},
                                              feed=self.feed, user={'id': 4621})
        token = call('user_4621', interactive='1', enrich_bars='1')['scan_id']
        with self.assertRaisesRegex(ValueError, '过期'):
            call('user_4622', scan_id=token)
        self.assertEqual(call('user_4621', scan_id=token, advance='0')['matched_count'], 6)

    def test_stock_chart_outage_is_local_and_retryable(self):
        code = 'sh.688256'
        def fetch(route):
            return live_http._dispatch_v2(self.db, 'GET', '/api/v2/'+route, dict(code=code, period='day',
                                          include_stock='1'), {}, feed=self.feed)
        with patch.object(self.feed, 'stock_chart', side_effect=market_feed.MarketDataError('501')) as chart:
            boot = fetch('bootstrap')
            self.assertEqual(chart.call_count, 1)
            self.assertTrue(boot['watchlist'])
            self.assertEqual(boot['account']['summary']['available_cash'], 1000000)
            for stock in (boot['stock'], fetch('stock')):
                self.assertEqual(stock['unavailable'], 'day')
                self.assertEqual(stock['detail']['code'], code)
                self.assertIsNone(stock['score'])
                self.assertIsNone(stock['chart'])
            with self.assertRaises(market_feed.MarketDataError):
                wb.inspect_stock_workspace(self.db, code, feed=self.feed)
        self.assertTrue(fetch('stock')['chart']['bars'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM v2_orders').fetchone()[0], 0)

    def test_overview_outage_is_not_refetched_or_persisted(self):
        with patch.object(self.feed, 'market_overview', side_effect=market_feed.MarketDataError('大盘暂无')) as market:
            boot = live_http._dispatch_v2(self.db, 'GET', '/api/v2/bootstrap',
                                          dict(code='sh.600519', include_stock='1'), {}, feed=self.feed)
        self.assertTrue(boot['stock']['chart']['bars'])
        self.assertTrue(boot['overview']['unavailable'])
        self.assertEqual(market.call_count, 1)
        for table in ('v2_equity_curve', 'v2_orders'):
            self.assertEqual(self.db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)

    def test_scan_page_clones_nested_mutable_fields_and_respects_missing_volume_turnover(self):
        """Scan.page 必须隔离 metrics_ext/highlights/risks 等嵌套可变字段；缺失换手率与量比不编造默认值。"""
        token = self.api(interactive='1', enrich_bars='1', limit='6')['scan_id']
        page1 = self.api(scan_id=token, advance='0')
        while page1['scan']['pending']:
            page1 = self.api(scan_id=token, advance=str(page1['scan']['checked']))
        r0 = page1['rows'][0]
        orig_ext = dict(r0['metrics_ext'])
        orig_hl = list(r0['highlights'])
        orig_rk = list(r0['risks'])

        r0['metrics_ext']['bias20_pct'] = -9999.0
        r0['highlights'].append('poison_hl')
        r0['risks'].append('poison_rk')
        r0['dimensions']['trend'] = -1
        r0['levels']['support_price'] = -1
        r0['event_risks'].append('poison_ev')

        page2 = self.api(scan_id=token, limit='6')
        r0_again = next(x for x in page2['rows'] if x['code'] == r0['code'])
        self.assertEqual(r0_again['metrics_ext'], orig_ext)
        self.assertEqual(r0_again['highlights'], orig_hl)
        self.assertEqual(r0_again['risks'], orig_rk)
        self.assertNotIn('poison_ev', r0_again['event_risks'])

        # 缺失 turnover_rate / volume_ratio 在筛选器中被诚实识别为 missing_metrics，不再回填 1.5 / 1.0
        self.feed.quotes['sh.600519']['turnover_rate'] = None
        self.feed.quotes['sh.600519']['volume_ratio'] = None
        self.assertEqual(self.read(min_turnover=1.0)['scan']['missing_metrics'], 1)
        self.assertEqual(self.read(min_vol_ratio=1.0)['scan']['missing_metrics'], 1)
        plain = self.read()
        row_519 = next(r for r in plain['rows'] if r['code'] == 'sh.600519')
        self.assertIsNone(row_519['turnover_rate'])
        self.assertIsNone(row_519['volume_ratio'])
