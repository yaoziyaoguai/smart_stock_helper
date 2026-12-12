"""P05：大额解禁来源覆盖的反例及边界。"""
from datetime import datetime, timedelta
import json
import unittest

import market_feed as mf


A, B, C, D = 'sh.600519', 'sh.600036', 'sh.688256', 'sz.002594'
ETF = 'sh.510300'


def lift(code=A, *, day=0, ratio=0.0299, cap=799000000):
    return dict(SECUCODE=code[3:] + '.' + code[:2].upper(),
                FREE_DATE=(datetime(2026, 12, 9) + timedelta(days=day)).date().isoformat(),
                TOTAL_RATIO=ratio, LIFT_MARKET_CAP=cap)


def result(*rows, **meta):
    return {'success': True, 'result': {'data': rows, **meta}}


class RiskSourceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 9, 15, 35, tzinfo=mf.SHANGHAI)
        self.calls = []
        self.replies = []
        self.feed = self.new_feed()

    def new_feed(self, enabled=True):
        return mf.MarketFeed(http_get=self.fetch, clock=lambda: self.now,
                             time_fn=lambda: self.now.timestamp(), enable_datacenter_funda=enabled)

    def fetch(self, url, timeout):
        self.calls.append(url)
        item = self.replies.pop(0)
        if item is None:
            raise mf.MarketDataError('test outage')
        return json.dumps(item).encode()

    def test_partial_second_chunk_retry_and_cold_restart(self):
        codes = [f'sh.{600000 + i}' for i in range(77)]
        self.replies = [result(lift(codes[0], ratio=0.05)), None, result(), result(), result()]
        first = self.feed.batch_event_risks([*codes, ETF, codes[20]])
        self.assertEqual(first['status'], 'partial')
        self.assertEqual(first['checked'], codes[:75])
        self.assertEqual(list(first['unknown']), codes[75:])
        self.assertEqual(first['excluded'], [ETF])
        self.assertEqual(list(first['flags']), [codes[0]])
        self.assertEqual(first['sources']['unlocks']['unknown'], first['unknown'])
        self.assertEqual(len(self.calls), 2)
        retry = self.feed.batch_event_risks(codes)
        self.assertEqual(retry['status'], 'verified')
        self.assertEqual(retry['checked'], codes)
        self.assertEqual(list(retry['flags']), [codes[0]])
        self.assertNotIn('600000.SH', self.calls[-1])
        self.assertEqual(len(self.calls), 3)
        restarted = self.new_feed().batch_event_risks(codes)
        self.assertEqual(restarted['status'], 'verified')
        self.assertFalse(restarted['flags'])
        self.assertEqual(len(self.calls), 5)

    def test_http_success_requires_positive_business_status_and_rows(self):
        for payload in (None, {}, {'result': {'data': []}}, {'success': False, 'result': {'data': []}},
                        {'success': True, 'result': {}}, {'success': True, 'result': {'data': None}},
                        result({}), result({'SECUCODE': '600519.SH', 'TOTAL_RATIO': 0.04}),
                        result(lift(ratio=3.0)), result(lift(ratio=None, cap=None))):
            with self.subTest(payload=payload):
                self.replies = [payload]
                r = self.new_feed().batch_event_risks([A])
                self.assertEqual(r['status'], 'unavailable')
                self.assertEqual(r['checked'], [])
                self.assertTrue(r['unknown'][A])
        disabled = self.new_feed(False).batch_event_risks([A, ETF])
        self.assertEqual(disabled['status'], 'unavailable')
        self.assertIn('未启用', disabled['unknown'][A])
        self.assertEqual(disabled['excluded'], [ETF])

    def test_incomplete_pages_never_cache_clear_or_partial_hits(self):
        full = result(*([lift(A, ratio=0.04)] * 200))
        for replies in ([result(lift(A), pages=2), None], [full, None], [full] * 5,
                        [result(lift(A), pages=1, count=3)], [result(pages=6)],
                        [result(pageNumber=2)], [result(pages='bad')]):
            with self.subTest(pages=len(replies)):
                feed = self.new_feed()
                self.replies = list(replies)
                reply = feed.batch_event_risks([A, B])
                self.assertEqual(reply['status'], 'unavailable')
                self.assertEqual(list(reply['unknown']), [A, B])
                self.assertFalse(reply['flags'])
                self.replies = [result()]
                self.assertEqual(feed.batch_event_risks([A, B])['status'], 'verified')
                self.assertFalse(self.replies)
        self.replies = [result(lift(A), pages=2, count=2), result(lift(B, ratio=0.04), pages=2, count=2)]
        report = self.new_feed().batch_event_risks([A, B])
        self.assertEqual(list(report['flags']), [B])
        self.assertIn('pageNumber=2', self.calls[-1])

    def test_cached_announcement_is_independent_of_unlock_coverage(self):
        def wire(url, timeout):
            self.calls.append(url)
            if 'np-anotice' in url:
                return json.dumps({'data': {'list': [{'title': '股东减持计划', 'notice_date': '2026-12-09'}]}}).encode()
            if 'LIFT_STAGE' in url and 'pageSize=20&' in url:
                raise mf.MarketDataError('outage')
            return json.dumps(result()).encode()

        feed = mf.MarketFeed(http_get=wire, clock=lambda: self.now,
                             time_fn=lambda: self.now.timestamp(), enable_datacenter_funda=True)
        event = feed.stock_events(A)
        self.assertFalse(event['_unlocks_ok'])
        self.assertTrue(event['_announcements_ok'])
        report = feed.batch_event_risks([A, B])
        self.assertEqual(report['cached_announcements'], [A])
        self.assertEqual(report['flags'][A], ['近期减持计划'])
        self.assertIn(B, report['sources']['announcements']['unknown'])
        self.assertEqual(report['checked'], [A, B])
        self.assertEqual(len(self.calls), 5)
        self.now += timedelta(seconds=21)
        expired = feed.batch_event_risks([A, B])
        self.assertEqual(expired['cached_announcements'], [])
        self.assertFalse(expired['flags'])
        self.assertEqual(len(self.calls), 5)

    def test_current_event_evidence_covers_only_its_own_security(self):
        def wire(url, timeout):
            self.calls.append(url)
            if 'np-anotice' in url:
                return b'{"data":{"list":[]}}'
            if 'LIFT_STAGE' in url and 'pageSize=20&' in url:
                return json.dumps(result(lift(A, day=45, ratio=0.035))).encode()
            return json.dumps(result()).encode()

        feed = mf.MarketFeed(http_get=wire, clock=lambda: self.now,
                             time_fn=lambda: self.now.timestamp(), enable_datacenter_funda=True)
        feed.stock_events(A)
        report = feed.batch_event_risks([A, B])
        self.assertEqual(report['cached_announcements'], [A])
        self.assertEqual(list(report['flags']), [A])
        self.assertIn('解禁', report['flags'][A][0])
        self.assertEqual(report['sources']['unlocks']['cached'], [A])
        self.assertNotIn('600519.SH', self.calls[-1])
        self.assertEqual(len(self.calls), 5)

    def test_legacy_and_expired_entries_require_revalidation(self):
        self.feed._funda_cache.set(f'events:{A}', {'risk_flags': ['legacy']}, ttl=1800)
        self.feed._funda_cache.set(f'lift45:{B}', (), ttl=20, stale_ttl=600)
        self.replies = [result(), None]
        self.now += timedelta(seconds=21)
        checked = self.feed.batch_event_risks([A, B])
        self.assertEqual(checked['status'], 'verified')
        self.assertFalse(checked['flags'])
        self.assertEqual(len(self.calls), 1)
        self.assertIn('600519.SH', self.calls[0])
        self.assertIn('600036.SH', self.calls[0])
        self.now += timedelta(hours=6, seconds=1)
        unavailable = self.feed.batch_event_risks([A, B])
        self.assertEqual(unavailable['status'], 'unavailable')
        self.assertEqual(len(self.calls), 2)

    def test_inclusive_dates_and_units_do_not_round_up_before_comparison(self):
        self.replies = [result(lift(A, ratio=0.03), lift(B, day=45, cap=800000000),
                               lift(C, day=46, ratio=0.5), lift(C, day=-1, cap=9e8),
                               lift(D), lift(D, ratio=0.029999, cap=799999999))]
        r = self.feed.batch_event_risks([A, B, C, D, ETF])
        self.assertEqual(r['status'], 'verified')
        self.assertEqual(r['checked'], [A, B, C, D])
        self.assertEqual(set(r['flags']), {A, B})
        self.assertIn('3%', r['rule'])
        self.assertIn('8 亿', r['rule'])
        self.assertIn('45', r['rule'])
        self.assertIn('8', r['flags'][B][0])
        self.assertEqual(r['sources']['unlocks']['through_date'], '2027-01-23')
        self.assertEqual(datetime.fromisoformat(r['fetched_at']), self.now)
