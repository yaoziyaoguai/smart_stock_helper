"""P03：以独立的请求和交易所时钟驱动双源行情。"""
from datetime import datetime, timedelta
import json
import unittest

import market_feed as mf

CODE = 'sh.600519'
TODAY = '2026-12-11'


def qq(stamp, *, volume='400'):
    fields = [''] * 54
    fields[:7] = ['1', '样例', '600519', '1610', '1520', '1500', volume]
    fields[30:35] = [stamp, '90', '5.92', '1610', '1500']
    return ('v_sh600519="' + '~'.join(fields) + '";').encode('gbk')


class QuoteSourceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 11, 10, 0, tzinfo=mf.SHANGHAI)
        self.calls = []
        self.row = dict(f12='600519', f13=1, f14='样例', f2=1510, f5=998, f17=1500, f18=1520,
                        f124=int(self.now.timestamp()) - 10)
        self.backup = None
        self.feed = self.new_feed()

    def new_feed(self):
        return mf.MarketFeed(http_get=self.fetch, clock=lambda: self.now, time_fn=lambda: self.now.timestamp())

    def fetch(self, url, timeout):
        self.calls.append(url)
        if 'ulist.np/get' in url:
            return json.dumps({'data': {'diff': [self.row]}}).encode()
        if 'qt/stock/get' in url:
            return json.dumps({'data': dict(f58='样例', f43=1510, f47=500, f46=1500,
                                            f60=1520, f86=self.row.get('f124'))}).encode()
        if 'qt.gtimg.cn' in url:
            if self.backup is None:
                raise mf.MarketDataError('backup down')
            return self.backup
        raise AssertionError(url)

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
