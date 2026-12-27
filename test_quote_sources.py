"""P03：以独立的请求和交易所时钟驱动双源行情。"""
from datetime import datetime, timedelta, timezone
import json
import unittest
from urllib.parse import parse_qs, urlsplit

import market_feed as mf

CODE = 'sh.600519'
TODAY = '2026-12-11'
QUOTE_ENTRIES = ('_parse_qq_line', '_fetch_quote_chunk', 'stock_detail', 'pool_snapshot')


def qq_body(stamp, *, price, prev_close, volume, high, low, open_price=1500, change='', pct_change='', code=CODE):
    fields = [''] * 54
    fields[:7] = ['1', '样例', code[3:], price, prev_close, open_price, volume]
    fields[30:35] = [stamp, change, pct_change, high, low]
    return '~'.join('' if value is None else str(value) for value in fields)


def qq(stamp, *, volume='400'):
    body = qq_body(stamp, price=1610, prev_close=1520, volume=volume, high=1610, low=1500, change=90, pct_change=5.92)
    return ('v_sh600519="' + body + '";').encode('gbk')


class QuoteSourceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 11, 10, 0, tzinfo=mf.SHANGHAI)
        self.calls = []
        self.row = dict(f12='600519', f13=1, f14='样例', f2=1510, f5=998, f17=1500, f18=1520,
                        f124=int(self.now.timestamp()) - 10)
        self.detail = dict(f58='样例', f43=1510, f47=500, f46=1500, f60=1520)
        self.backup = None
        self.feed = self.new_feed()

    def new_feed(self, *, fundamentals=False):
        return mf.MarketFeed(http_get=self.fetch, clock=lambda: self.now, time_fn=lambda: self.now.timestamp(),
                             enable_datacenter_funda=fundamentals)

    def fetch(self, url, timeout):
        self.calls.append(url)
        if 'ulist.np/get' in url:
            return json.dumps({'data': {'diff': [self.row]}}).encode()
        if 'qt/stock/get' in url:
            return json.dumps({'data': dict(self.detail, f86=self.row.get('f124'))}).encode()
        if 'qt/clist/get' in url:
            rows = [self.row] if parse_qs(urlsplit(url).query)['pn'] == ['1'] else []
            return json.dumps({'data': {'diff': rows, 'total': 1}}).encode()
        if 'RPT_LICO_FN_CPD' in url:
            return json.dumps({'result': {'data': self.funda_rows}}).encode()
        if 'RPT_SHAREBONUS_DET' in url:
            return json.dumps({'result': {'data': self.bonus_rows}}).encode()
        if 'RPT_LIFT_STAGE' in url or 'RPT_PUBLIC_OP_NEWPREDICT' in url:
            return b'{"result":{"data":[]}}'
        if 'security/ann?' in url:
            return b'{"data":{"list":[]}}'
        if 'qt.gtimg.cn' in url:
            if self.backup is None:
                raise mf.MarketDataError('backup down')
            return self.backup
        raise AssertionError(url)

    def parse_quote(self, entry, *, code=CODE, price=1510, prev_close=1520, open_price=1500,
                    volume=400, high=1550, low=1490):
        # 每个反例使用独立缓存，缺失字段在腾讯留空、东财直接省略。
        feed = self.new_feed()
        if entry == '_parse_qq_line':
            body = qq_body('20261211095950', code=code, price=price, prev_close=prev_close, open_price=open_price,
                           volume=volume, high=high, low=low)
            return feed._parse_qq_line(code, body)
        if entry == 'stock_detail':
            row = dict(f58='样例', f43=price, f60=prev_close, f47=volume, f44=high, f45=low, f46=open_price)
            self.detail = {k: v for k, v in row.items() if v is not None}
            return feed.stock_detail(code)
        row = dict(self.row, f12=code[3:], f2=price, f18=prev_close, f17=open_price, f5=volume, f15=high, f16=low)
        self.row = {k: v for k, v in row.items() if v is not None}
        if entry == '_fetch_quote_chunk':
            return feed._fetch_quote_chunk([code])[code]
        self.assertEqual(entry, 'pool_snapshot')
        item, = feed.pool_snapshot('active')
        return item

    def test_waveh_exact_price_limits_across_all_entries(self):
        """G2 P0-03：股票涨停与 ETF 跌停各按自身刻度，只容许 1e-6 浮点误差。"""
        for entry in QUOTE_ENTRIES:
            for code, prev, limit, direction, outside in (
                (CODE, 10.40, 11.440, 1, 11.441),
                ('sh.510300', 11.45, 10.305, -1, 10.295),
            ):
                for price, valid in ((limit, True), (limit + direction * 1e-6, True),
                                     (limit + direction * 2e-6, False), (outside, False)):
                    with self.subTest(entry=entry, code=code, price=price):
                        # 现价始终在原始高低区间内，只有涨跌停能触发拒绝。
                        q = self.parse_quote(entry, code=code, prev_close=prev, price=price, open_price=prev,
                                             high=max(price, prev), low=min(price, prev))
                        self.assertIs(q['corrupt_quote'], not valid)
                        self.assertIs(q['tradable'], valid)
                        self.assertIs(q['price_backfilled'], False)
                        if valid:
                            self.assertEqual(q['price'], price)
                        self.assertIs(q['open_tradable'], True)
                        self.assertEqual(q['high' if direction > 0 else 'low'], price if valid else None)

                        q = self.parse_quote(entry, code=code, prev_close=prev, price=prev, open_price=price,
                                             high=max(price, prev), low=min(price, prev))
                        self.assertIs(q['tradable'], True)
                        self.assertEqual(q['open'], price if valid else None)
                        self.assertIs(q['open_tradable'], True if valid else None)

    def test_open_price_validation_across_all_entries(self):
        """R3-01 / R3-P0-05：今开按昨收和涨跌停边界校验，独立于盘中价量。"""
        bounds = dict(prev_close=10, high=10.6, low=9.8)
        for entry in QUOTE_ENTRIES:
            for invalid in (1040, 0.001):
                with self.subTest(entry=entry, open_price=invalid):
                    q = self.parse_quote(entry, open_price=invalid, price=10.5, **bounds)
                    self.assertIsNone(q['open'])
                    self.assertIsNone(q['open_tradable'])
                    self.assertIs(q['tradable'], True)
            for price, volume in ((10, 0), (1040, 400)):
                with self.subTest(entry=entry, price=price, volume=volume):
                    q = self.parse_quote(entry, open_price=10.4, price=price, volume=volume, **bounds)
                    self.assertEqual(q['open'], 10.4)
                    self.assertIs(q['open_tradable'], True)
                    self.assertIs(q['tradable'], False)

    def test_volume_states_across_all_entries(self):
        """R3-P1-05：即使有合法今开，缺量、负量和明确零量也不能视作有成交。"""
        for entry in QUOTE_ENTRIES:
            for volume in (None, '', '-', -1, 0):
                with self.subTest(entry=entry, volume=volume):
                    # 负量和零量时令现价等于昨收，排除价量矛盾单独触发坏行情的可能。
                    unknown = volume in (None, '', '-')
                    q = self.parse_quote(entry, volume=volume, price=1510 if unknown else 1520)
                    self.assertEqual(q['open'], 1500)
                    self.assertIs(q['tradable'], False)
                    self.assertIs(q['volume_unknown'], unknown)
                    self.assertIs(q['corrupt_quote'], volume == -1)
                    self.assertEqual(q['volume_lots'], 0 if volume == 0 else None)

    def test_corrupt_quote_across_all_entries(self):
        """P0-R2-02 / A-04：缺证据和价格矛盾各自独立，不能靠其他异常触发拦截。"""
        for entry in QUOTE_ENTRIES:
            for case, changes in (
                ('missing_prev_close', dict(prev_close=None)),
                ('zero_volume', dict(volume=0)),
                ('above_price_cap', dict(price=10_000_001, prev_close=10_000_000, high=None, low=None)),
                ('below_low', dict(price=1480)),
                ('above_high', dict(price=1560)),
                ('below_only_valid_low', dict(price=1480, high=999999)),
                ('above_only_valid_high', dict(price=1560, low=0)),
                ('no_reference_prices', dict(price=151000, prev_close=None, high=None, low=None)),
                ('zero_volume_outlier', dict(price=151000, volume=0)),
            ):
                with self.subTest(entry=entry, case=case):
                    q = self.parse_quote(entry, **changes)
                    self.assertIs(q['corrupt_quote'], True, f"tradable={q['tradable']}")
                    self.assertIs(q['tradable'], False)
                    self.assertIs(q['price_backfilled'], False)

    def test_only_polluted_extreme_is_removed_across_all_entries(self):
        for entry in QUOTE_ENTRIES:
            for high, low, expected in ((1550, 1490, (1550, 1490)), (999999, 1490, (None, 1490)),
                                        (1550, 1, (1550, None))):
                with self.subTest(entry=entry, high=high, low=low):
                    q = self.parse_quote(entry, high=high, low=low)
                    self.assertEqual((q['high'], q['low']), expected)
                    self.assertEqual(q['price'], 1510)
                    self.assertIs(q['corrupt_quote'], False)
                    self.assertIs(q['price_backfilled'], False)
                    self.assertIs(q['tradable'], True)

    def test_missing_price_is_backfilled_only_for_display_across_all_entries(self):
        for entry in QUOTE_ENTRIES:
            with self.subTest(entry=entry):
                q = self.parse_quote(entry, price=None)
                self.assertEqual((q['price'], q['prev_close']), (1520, 1520))
                self.assertIs(q['price_backfilled'], True)
                self.assertIs(q['tradable'], False)

    def test_fundamentals_and_pool_keep_report_and_publication_dates(self):
        self.row['f37'] = 8
        self.funda_rows = [dict(SECUCODE='600519.SH', REPORTDATE='2026-09-30 00:00:00',
                                NOTICE_DATE='2026-11-14', UPDATE_DATE='2026-11-16', WEIGHTAVG_ROE=35)]
        feed = self.new_feed(fundamentals=True)
        rec = feed._fetch_funda_chunk([CODE])[CODE]
        columns = parse_qs(urlsplit(self.calls[0]).query)['columns'][0].split(',')
        self.assertIn('REPORTDATE', columns)
        self.assertIn('NOTICE_DATE', columns)
        item, = feed.pool_snapshot('active')
        for source, row in (('fundamentals', rec), ('pool', item)):
            with self.subTest(source=source):
                self.assertEqual((row['fin_stat_date'], row['fin_pub_date'], row['roe']),
                                 ('2026-09-30', '2026-11-14', 35))
                self.assertFalse(row.get('roe_undated'))

    def test_pool_marks_roe_without_publication_date_as_undated(self):
        with self.subTest(source='snapshot_only'):
            self.row['f37'] = 35
            item, = self.feed.pool_snapshot('active')
            self.assertEqual((item['roe'], item['fin_stat_date'], item['fin_pub_date']), (35, None, None))
            self.assertIs(item['roe_undated'], True)
        for snapshot_roe, report_roe, expected in ((0, None, 0), (None, 35, 35)):
            with self.subTest(f37=snapshot_roe, report_roe=report_roe):
                self.row['f37'] = snapshot_roe
                self.funda_rows = [dict(SECUCODE='600519.SH', REPORTDATE='2026-09-30', WEIGHTAVG_ROE=report_roe)]
                item, = self.new_feed(fundamentals=True).pool_snapshot('active')
                self.assertEqual((item['roe'], item['fin_stat_date'], item['fin_pub_date']),
                                 (expected, '2026-09-30', None))
                self.assertIs(item['roe_undated'], True)

    def test_stock_events_keep_cash_payment_and_share_listing_dates(self):
        self.bonus_rows = [
            dict(EX_DIVIDEND_DATE='2026-12-07', EQUITY_RECORD_DATE='2026-12-04', BONUS_IT_RATIO=2,
                 PRETAX_BONUS_RMB=5, PAY_CASH_DATE='2026-12-08', BONUS_LISTING_DATE='2026-12-10'),
            dict(EX_DIVIDEND_DATE='2026-06-01', EQUITY_RECORD_DATE='2026-05-29', BONUS_IT_RATIO=1,
                 PRETAX_BONUS_RMB=3, PAY_DATE='2026-06-02 00:00:00', SHARE_LISTING_DATE='2026-06-03T00:00:00'),
        ]
        events = self.new_feed(fundamentals=True).stock_events(CODE)
        self.assertEqual([(a['ex_date'], a['pay_date'], a['share_listing_date']) for a in events['corporate_actions']], [
            ('2026-12-07', '2026-12-08', '2026-12-10'),
            ('2026-06-01', '2026-06-02', '2026-06-03'),
        ])

    def test_stale_quote_view_preserves_raw_tradable_without_mutating_cache(self):
        for tradable in (True, False):
            with self.subTest(tradable=tradable):
                original = dict(code=CODE, tradable=tradable, open_tradable=True, quote_at=TODAY + ' 09:59:50')
                before = original.copy()
                view = self.feed._quote_view(original, stale=True)
                self.assertIs(view['stale_quote'], True)
                self.assertIs(view['raw_tradable'], tradable)
                self.assertIs(view['tradable'], False)
                self.assertIsNone(view['open_tradable'])
                self.assertEqual(original, before)

    def test_boundary_and_exchange_time_are_not_fetch_time(self):
        q = self.feed.batch_quotes([CODE])[CODE]
        self.assertEqual(q['quote_at'], '2026-12-11 09:59:50')
        self.assertEqual(q['fetched_at'], '2026-12-11 10:00:00')
        self.assertEqual(q['trade_date'], TODAY)
        self.assertEqual(q['source'], 'eastmoney')
        self.assertTrue(mf.quote_is_fresh(q, self.now + timedelta(seconds=170)))
        self.assertFalse(mf.quote_is_fresh(q, self.now + timedelta(seconds=171)))
        self.assertFalse(mf.quote_is_fresh(q, self.now, max_age_seconds=9))
        self.now += timedelta(seconds=3)
        self.assertEqual(self.feed.batch_quotes([CODE])[CODE], q)
        self.assertEqual(len(self.calls), 1)
        detail = self.feed.stock_detail(CODE)
        self.assertEqual(detail['quote_at'], q['quote_at'])
        self.assertEqual(detail['fetched_at'], '2026-12-11 10:00:03')
        self.assertEqual(detail['source'], 'eastmoney')

    def test_missing_primary_only_accepts_backups_with_their_own_time(self):
        self.row.pop('f124')
        self.backup = qq('20261211095957')
        q = self.feed.batch_quotes([CODE])[CODE]
        self.assertEqual((q['quote_at'], q['trade_date'], q['source']), ('2026-12-11 09:59:57', TODAY, 'tencent'))
        self.assertTrue(mf.quote_is_fresh(q, self.now))
        self.assertEqual(self.feed.stock_detail(CODE)['quote_at'], q['quote_at'])
        for bad in ('', '20261211', '20261311100000', '20261211126001'):
            with self.subTest(stamp=bad):
                self.backup = qq(bad)
                self.assertNotIn(CODE, self.new_feed().batch_quotes([CODE]))
        self.backup = qq('20261210150000')
        old = self.new_feed().batch_quotes([CODE])[CODE]
        self.assertEqual(old['trade_date'], '2026-12-10')
        self.assertEqual(old['price'], 1610)
        self.assertFalse(mf.quote_is_fresh(old, self.now))
        self.backup = qq('20261211100000', volume='0')
        self.assertFalse(self.new_feed().batch_quotes([CODE])[CODE]['tradable'])
        self.backup = None
        with self.assertRaises(mf.MarketDataError):
            self.new_feed().batch_quotes([CODE])

    def test_mixed_response_does_not_lose_the_good_symbol(self):
        result = self.feed.batch_quotes([CODE, 'sh.600036'])
        self.assertEqual(list(result), [CODE])
        self.assertEqual(len(self.calls), 2)
        self.assertIn('sh600036', self.calls[-1])
        self.assertNotIn('sh600519', self.calls[-1])
        self.assertTrue(mf.quote_is_fresh(result[CODE], self.now))

    def test_prior_close_suspension_and_backwards_refresh(self):
        self.row['f5'] = 0
        self.assertFalse(self.new_feed().batch_quotes([CODE])[CODE]['tradable'])
        self.row['f5'] = 100
        self.row['f124'] = int(self.now.timestamp()) + 120
        future = self.new_feed().batch_quotes([CODE])[CODE]
        self.assertFalse(mf.quote_is_fresh(future, self.now))
        self.row['f124'] = int(self.now.timestamp()) - 10
        first = self.feed.batch_quotes([CODE])[CODE]
        self.assertTrue(mf.quote_is_fresh(first, self.now))
        self.now += timedelta(seconds=35)
        self.row['f124'] -= 20
        reversed_quote = self.feed.batch_quotes([CODE])[CODE]
        self.assertFalse(mf.quote_is_fresh(reversed_quote, self.now))
        self.now += timedelta(seconds=35)
        self.row['f124'] = int(self.now.timestamp()) - 5
        self.assertTrue(mf.quote_is_fresh(self.feed.batch_quotes([CODE])[CODE], self.now))
        yesterday = dict(first, quote_at='2026-12-10 15:00:00', trade_date='2026-12-10')
        self.feed._cache.set(f'q:{CODE}', yesterday, ttl=0, stale_ttl=30)
        cached = self.feed.batch_quotes([CODE])[CODE]
        self.assertEqual(cached['quote_at'], yesterday['quote_at'])
        self.assertEqual(cached['fetched_at'], yesterday['fetched_at'])
        self.assertFalse(mf.quote_is_fresh(cached, self.now))

    def test_invalid_time_or_nonpositive_price_cannot_activate_a_rule(self):
        q = dict(price=1600, tradable=True, trade_date=TODAY, quote_at=TODAY + ' 09:59:00')
        self.assertTrue(mf.quote_is_fresh(q, self.now))
        for changes in (dict(price=0), dict(price=float('nan')), dict(tradable=False), dict(quote_at=None),
                        dict(quote_at=TODAY + ' 10:00:01'), dict(fetched_at=TODAY + ' 09:58:59'),
                        dict(fetched_at=TODAY + ' 10:00:01'), dict(quote_at='broken'),
                        dict(trade_date='2026-12-10'), dict(quote_at='2026-12-10 10:00:00')):
            with self.subTest(changes=changes):
                self.assertFalse(mf.quote_is_fresh({**q, **changes}, self.now))
        for at, valid in (('09:29:59', False), ('09:30:00', True), ('11:30:00', True), ('11:30:01', False),
                          ('12:45:01', False), ('13:00:00', True), ('15:00:00', True), ('15:00:01', False)):
            stamp = TODAY + ' ' + at
            now = datetime.fromisoformat(stamp).replace(tzinfo=mf.SHANGHAI) + timedelta(seconds=10)
            self.assertEqual(mf.quote_is_fresh(dict(q, quote_at=stamp), now), valid, stamp)
        weekend = self.now + timedelta(days=1)
        self.assertFalse(mf.quote_is_fresh(dict(q, trade_date='2026-12-12', quote_at='2026-12-12 10:00:00'), weekend))

    def test_wavej_missing_price_rejects_out_of_range_prev_close_and_caps_prefix_epochs(self):
        """J2 P1 #4 / P2 #1：缺报现价时非法昨收须标脏且不回填；前缀失效记录受 4096 上限保护。"""
        import workbench_v2
        for bad_prev in (10_000_001.0, 0.0, -5.0):
            with self.subTest(bad_prev=bad_prev):
                parsed = mf._validate_parsed_quote(None, bad_prev, None, None, None, None, has_trades=False)
                self.assertTrue(parsed["corrupt_quote"])
                self.assertIsNone(parsed["price"])
                self.assertFalse(parsed["price_backfilled"])
                self.assertFalse(workbench_v2._usable_quote(parsed))
        ok = mf._validate_parsed_quote(None, 10.0, None, None, None, None, has_trades=False)
        self.assertFalse(ok["corrupt_quote"])
        self.assertEqual(ok["price"], 10.0)
        self.assertTrue(ok["price_backfilled"])

        cache = mf._TTLCache(max_entries=16)
        for i in range(4100):
            cache.delete_prefixes((f"p{i}:",))
        self.assertLessEqual(len(cache._prefix_inv_epoch), 4096)
        self.assertGreater(cache._clear_epoch, 0)

    def test_session_info_naive_clock_treated_as_shanghai_under_utc(self):
        """Fix-4 P2：TZ=UTC 下 naive clock 须直接按上海时间解释，不得偏移 +8h。"""
        naive_trading = datetime(2026, 12, 11, 10, 0, 0)
        info_naive = mf.session_info(naive_trading)
        self.assertEqual(info_naive["now"], "2026-12-11 10:00:00")
        self.assertEqual(info_naive["today"], "2026-12-11")
        self.assertEqual(info_naive["state"], "trading")
        self.assertTrue(info_naive["is_trading_hours"])

        # aware UTC 时钟仍须正确换算为上海时间（02:00 UTC == 10:00 +08:00）
        aware_utc = datetime(2026, 12, 11, 2, 0, 0, tzinfo=timezone.utc)
        info_utc = mf.session_info(aware_utc)
        self.assertEqual(info_utc["now"], "2026-12-11 10:00:00")
        self.assertEqual(info_utc["state"], "trading")
        self.assertTrue(info_utc["is_trading_hours"])

    def test_stock_detail_get_or_load_with_state_no_toctou(self):
        """Fix-4 P1：_TTLCache.get_or_load_with_state 单锁返回 (val, is_stale)，消除 stock_detail TOCTOU。"""
        mono = [100.0]
        cache = mf._TTLCache(time_fn=lambda: mono[0])
        val1, stale1 = cache.get_or_load_with_state("k", lambda: {"v": 1}, fresh_ttl=5.0, stale_ttl=20.0)
        self.assertEqual((val1, stale1), ({"v": 1}, False))

        mono[0] = 104.0
        val2, stale2 = cache.get_or_load_with_state("k", lambda: {"v": 2}, fresh_ttl=5.0, stale_ttl=20.0)
        self.assertEqual((val2, stale2), ({"v": 1}, False))

        # 过期但未超 stale_ttl：原子返回旧值且 is_stale=True
        mono[0] = 110.0
        done = mf.threading.Event()

        def _bg_loader():
            done.set()
            return {"v": 2}

        val3, stale3 = cache.get_or_load_with_state("k", _bg_loader, fresh_ttl=5.0, stale_ttl=20.0)
        self.assertEqual((val3, stale3), ({"v": 1}, True))
        self.assertTrue(done.wait(timeout=2.0))
        # 等待后台刷新完成写回后立即读取必为新鲜值且 is_stale=False
        deadline = mf.time.monotonic() + 2.0
        while mf.time.monotonic() < deadline:
            v_cur, st_cur = cache.get_or_load_with_state("k", lambda: {"v": 99}, fresh_ttl=5.0, stale_ttl=20.0)
            if v_cur == {"v": 2}:
                self.assertFalse(st_cur)
                break
            mf.time.sleep(0.005)
        else:
            self.fail("后台 SWR 刷新未及时写回")

        # stock_detail 在 fresh -> stale -> miss 切换时严格与返回值一致，且不调用多余 inspect()
        feed = self.new_feed()
        d_fresh = feed.stock_detail(CODE)
        self.assertFalse(d_fresh["stale_quote"])
        self.assertTrue(d_fresh["tradable"])

        # 推进到 stale 窗口（5s..45s）
        self.now += timedelta(seconds=10)
        d_stale = feed.stock_detail(CODE)
        self.assertTrue(d_stale["stale_quote"])
        self.assertFalse(d_stale["tradable"])

        # 推进超过 stale_ttl（45s）进入 miss 同步重拉：必须返回新鲜非 stale 视图
        self.now += timedelta(seconds=60)
        self.row["f124"] = int(self.now.timestamp()) - 2
        d_reloaded = feed.stock_detail(CODE)
        self.assertFalse(d_reloaded["stale_quote"])
        self.assertTrue(d_reloaded["tradable"])

    def test_cache_isolation_and_pool_snapshot_rev_across_all_endpoints(self):
        """Fix-4 P1 & 跨工位约定：全缓存接口隔离可变引用，PoolSnapshot 维护单调 _snapshot_rev。"""
        kline_rows = [
            f"2026-12-{i + 1:02d},1500.0,1510.0,1520.0,1495.0,1000,150000000,1.6,0.6,10.0,0.5"
            for i in range(10)
        ]

        def stub_all(url, timeout=5.0):
            if "ulist.np/get" in url:
                return json.dumps({
                    "data": {
                        "diff": [
                            {"f12": "000001", "f13": 1, "f14": "上证指数", "f2": 3600.0, "f3": 0.5, "f4": 18.0, "f6": 8e11,
                             "f104": 1500, "f105": 600, "f106": 50, "f124": int(self.now.timestamp()) - 10},
                            {"f12": "399001", "f13": 0, "f14": "深证成指", "f2": 10800.0, "f3": 0.8, "f4": 80.0, "f6": 9e11,
                             "f104": 1400, "f105": 700, "f106": 40, "f124": int(self.now.timestamp()) - 10},
                        ]
                    }
                }).encode()
            if "clist/get" in url and "m:90+s:4" in url:
                return json.dumps({
                    "data": {
                        "total": 2,
                        "diff": [
                            {"f12": "BK1001", "f14": "半导体", "f2": 100.0, "f3": 3.2, "f128": "寒武纪", "f140": "688256", "f141": 1, "f136": 5.0},
                            {"f12": "BK1002", "f14": "银行", "f2": 90.0, "f3": -1.1, "f128": "招行", "f140": "600036", "f141": 1, "f136": -0.5},
                        ],
                    }
                }).encode()
            if "searchapi.eastmoney.com" in url:
                return json.dumps({
                    "QuotationCodeTable": {
                        "Data": [{"Code": "600519", "MktNum": "1", "Name": "贵州茅台", "PinYin": "GZMT",
                                  "SecurityTypeName": "沪A", "Classify": "AStock"}]
                    }
                }).encode()
            if "RPT_LICO_FN_CPD" in url:
                return json.dumps({
                    "result": {
                        "data": [{"SECUCODE": "600519.SH", "BOARD_NAME": "白酒", "WEIGHTAVG_ROE": 32.0,
                                  "XSMLL": 91.0, "YSTZ": 15.0, "SJLTZ": 16.0, "REPORTDATE": "2026-09-30",
                                  "NOTICE_DATE": "2026-10-28"}]
                    }
                }).encode()
            if "stock/kline/get" in url:
                return json.dumps({"data": {"klines": kline_rows}}).encode()
            if "stock/trends2/get" in url:
                return json.dumps({
                    "data": {"prePrice": 1500.0, "trends": ["2026-12-11 09:30,1501,1502,1503,1500,100,150200,1501.5"]}
                }).encode()
            if "qt/clist/get" in url:
                q = parse_qs(urlsplit(url).query)
                if q["pn"] != ["1"]:
                    return json.dumps({"data": {"diff": [], "total": 1}}).encode()
                is_zz = "BK0701" in q.get("fs", [""])[0]
                code6 = "000001" if is_zz else "600519"
                mkt = 0 if is_zz else 1
                row = dict(self.row, f12=code6, f13=mkt, f14="平安银行" if is_zz else "贵州茅台")
                return json.dumps({"data": {"diff": [row], "total": 1}}).encode()
            if "oss-ch.csindex.com.cn" in url:
                raise mf.MarketDataError("backup unavailable in unit test")
            raise AssertionError(url)

        feed = mf.MarketFeed(
            http_get=stub_all,
            clock=lambda: self.now,
            time_fn=lambda: self.now.timestamp(),
            enable_datacenter_funda=True,
        )

        # 1. market_overview 嵌套 dict/list 隔离
        ov1 = feed.market_overview()
        ov1["session"]["state"] = "hacked"
        ov1["breadth"]["up_count"] = -999
        ov1["indices"][0]["name"] = "tampered"
        ov1["leading_sectors"][0]["name"] = "tampered"
        ov1["lagging_sectors"][0]["name"] = "tampered"
        ov2 = feed.market_overview()
        self.assertEqual(ov2["session"]["state"], "trading")
        self.assertEqual(ov2["breadth"]["up_count"], 2900)
        self.assertEqual(ov2["indices"][0]["name"], "上证指数")
        self.assertEqual(ov2["leading_sectors"][0]["name"], "半导体")
        self.assertEqual(ov2["lagging_sectors"][0]["name"], "银行")

        # 2. search_stocks 隔离
        s1 = feed.search_stocks("600519")
        s1[0]["name"] = "hacked"
        self.assertEqual(feed.search_stocks("600519")[0]["name"], "贵州茅台")

        # 3. batch_fundamentals 冷路径 + 热路径隔离
        f1 = feed.batch_fundamentals([CODE])
        f1[CODE]["industry"] = "hacked"
        f2 = feed.batch_fundamentals([CODE])
        self.assertEqual(f2[CODE]["industry"], "白酒")
        f2[CODE]["roe"] = -1.0
        self.assertEqual(feed.batch_fundamentals([CODE])[CODE]["roe"], 32.0)

        # 4. _fetch_raw_kline / stock_chart(day & intraday) / cached_day_chart / index_bars 隔离
        raw_k1 = feed._fetch_raw_kline(CODE, "day", 10)
        raw_k1[0]["close"] = -1.0
        self.assertEqual(feed._fetch_raw_kline(CODE, "day", 10)[0]["close"], 1510.0)

        c1 = feed.stock_chart(CODE, "day", 10)
        c1["bars"][0]["close"] = -2.0
        self.assertEqual(feed.stock_chart(CODE, "day", 10)["bars"][0]["close"], 1510.0)
        cached_c = feed.cached_day_chart(CODE, 10)
        self.assertIsNotNone(cached_c)
        cached_c["bars"][0]["close"] = -3.0
        self.assertEqual(feed.cached_day_chart(CODE, 10)["bars"][0]["close"], 1510.0)

        i1 = feed.stock_chart(CODE, "intraday")
        i1["points"][0]["price"] = -4.0
        self.assertEqual(feed.stock_chart(CODE, "intraday")["points"][0]["price"], 1502.0)

        idx1 = feed.index_bars("sh.000001", 10)
        idx1[0]["close"] = -5.0
        self.assertEqual(feed.index_bars("sh.000001", 10)[0]["close"], 1510.0)

        # 5. pool_snapshot 隔离 + PoolSnapshot._snapshot_rev 跨工位约定
        hs1 = feed.pool_snapshot("hs300")
        self.assertIsInstance(hs1, mf.PoolSnapshot)
        self.assertIsInstance(hs1._snapshot_rev, int)
        hs1[0]["name"] = "hacked"
        hs2 = feed.pool_snapshot("hs300")
        self.assertEqual(hs2[0]["name"], "贵州茅台")
        self.assertEqual(hs2._snapshot_rev, hs1._snapshot_rev)
        self.assertEqual((hs2.expected, hs2.sample), (hs1.expected, hs1.sample))

        zz1 = feed.pool_snapshot("zz500")
        self.assertGreater(zz1._snapshot_rev, hs1._snapshot_rev)

        csi1 = feed.pool_snapshot("csi800")
        self.assertEqual(csi1._snapshot_rev, (hs1._snapshot_rev, zz1._snapshot_rev))
        self.assertEqual(csi1.expected, 800)
        csi1[0]["name"] = "hacked-csi"
        csi2 = feed.pool_snapshot("csi800")
        self.assertEqual(csi2[0]["name"], "贵州茅台")
        self.assertEqual(csi2._snapshot_rev, (hs1._snapshot_rev, zz1._snapshot_rev))

        # 缓存清空重载后 _snapshot_rev 单调递增
        feed._cache.clear()
        hs3 = feed.pool_snapshot("hs300")
        self.assertGreater(hs3._snapshot_rev, zz1._snapshot_rev)
