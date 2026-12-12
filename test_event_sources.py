"""P06：从原始 HTTP 回包核查公司事件分支与缓存证据。"""
from datetime import datetime, timedelta
import json
import unittest

import market_feed as mf


CODE = 'sh.600519'
SOURCES = {'bonus': 'SHAREBONUS', 'announcements': 'np-anotice', 'unlocks': 'LIFT_STAGE', 'earnings': 'NEWPREDICT'}


class EventSourceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 9, 15, 35, tzinfo=mf.SHANGHAI)
        self.calls = []
        self.failures = set()
        self.replies = {name: {'result': {'data': []}} for name in SOURCES}
        self.replies['announcements'] = {'data': {'list': []}}
        self.feed = self.new_feed()

    def new_feed(self):
        return mf.MarketFeed(http_get=self.fetch, enable_datacenter_funda=True,
                             clock=lambda: self.now, time_fn=lambda: self.now.timestamp())

    def fetch(self, url, timeout):
        key = next(name for name, part in SOURCES.items() if part in url)
        self.calls.append(key)
        if key in self.failures:
            raise mf.MarketDataError('source unavailable')
        return json.dumps(self.replies[key]).encode()

    def test_bad_payload_is_not_a_verified_empty_result(self):
        for source in SOURCES:
            for bad in ({}, {'success': False, 'result': {'data': []}, 'data': {'list': []}},
                        {'result': {'data': [{}]}, 'data': {'list': [{}]}}):
                with self.subTest(source=source, payload=bad):
                    original = self.replies[source]
                    self.replies[source] = bad
                    result = self.new_feed().stock_events(CODE)
                    self.replies[source] = original
                    self.assertEqual(result['fetch_status'], 'partial')
                    self.assertFalse(result['sources'][source]['ok'])
                    self.assertTrue(result['sources'][source]['error'])
        for row in ({'EX_DIVIDEND_DATE': '2026-12-09', 'BONUS_IT_RATIO': 'n/a', 'PRETAX_BONUS_RMB': 1},
                    {'EX_DIVIDEND_DATE': '2026-12-09', 'BONUS_IT_RATIO': -1},
                    {'EX_DIVIDEND_DATE': 'bad', 'BONUS_IT_RATIO': 10}):
            self.replies['bonus'] = {'result': {'data': [row]}}
            self.assertFalse(self.new_feed().stock_events(CODE)['_bonus_ok'])

    def test_all_failed_disabled_and_verified_empty_are_distinct(self):
        self.failures = set(SOURCES)
        failed = self.feed.stock_events(CODE)
        self.assertEqual(failed['fetch_status'], 'failed')
        self.assertFalse(failed['_bonus_ok'])
        self.assertEqual(set(failed['sources']), set(SOURCES))
        self.assertTrue(all(s['error'] and s['fetched_at'] for s in failed['sources'].values()))
        disabled = mf.MarketFeed(http_get=self.fetch, enable_datacenter_funda=False).stock_events(CODE)
        self.assertEqual(disabled['fetch_status'], 'not_applicable')
        self.assertFalse(disabled['_bonus_ok'])
        self.assertIsNone(disabled['sources']['bonus']['fetched_at'])
        self.assertCountEqual(self.calls, SOURCES)
        self.failures.clear()
        complete = self.new_feed().stock_events(CODE)
        self.assertTrue(complete['_all_ok'])
        self.assertEqual(complete['corporate_actions'], [])
        self.assertEqual(complete['sources']['bonus']['through_date'], '2026-12-09')
        self.assertEqual(complete['sources']['unlocks']['from_date'], '2026-10-10')
        self.assertEqual(complete['sources']['unlocks']['through_date'], '2027-06-07')
        self.assertFalse(mf.failed_stock_events(CODE, fetch_error='timeout')['_bonus_ok'])
        self.assertTrue(mf.empty_stock_events(CODE, fetch_status='ok')['_bonus_ok'])

    def test_expiration_preserves_last_complete_separately_then_recovers(self):
        self.replies['bonus']['result']['data'] = [
            {'EX_DIVIDEND_DATE': '2026-12-09', 'BONUS_IT_RATIO': 10, 'PRETAX_BONUS_RMB': 0}]
        complete = self.feed.stock_events(CODE)
        self.assertEqual(complete['corporate_actions'][0]['bonus_share_per_10'], 10)
        self.now += timedelta(seconds=1801)
        self.failures.add('bonus')
        self.assertIsNone(self.feed.cached_stock_events(CODE))
        failed = self.feed.stock_events(CODE)
        self.assertFalse(failed['_bonus_ok'])
        self.assertEqual(failed['corporate_actions'], [])
        self.assertEqual(failed['last_complete'], complete)
        failed['last_complete']['corporate_actions'].clear()
        self.assertEqual(self.feed.stock_events(CODE)['last_complete'], complete)
        self.now += timedelta(seconds=21)
        self.failures.clear()
        recovered = self.feed.stock_events(CODE)
        self.assertTrue(recovered['_bonus_ok'])
        self.assertEqual(recovered['corporate_actions'], complete['corporate_actions'])
        self.assertEqual(self.calls.count('bonus'), 3)
        self.assertEqual(self.new_feed().stock_events(CODE), recovered)
        self.assertEqual(self.calls.count('bonus'), 4)

    def test_old_entries_and_previous_day_cannot_claim_coverage(self):
        key = f'events:{CODE}'
        for missing in ('_bonus_ok', '_all_ok', 'sources'):
            old = mf.empty_stock_events(CODE, '2026-12-09')
            del old[missing]
            self.feed._funda_cache.set(key, old, 1800)
            self.assertIsNone(self.feed.cached_stock_events(CODE))
            self.feed._funda_cache.set(key, old, 1800)
            self.calls.clear()
            self.assertTrue(self.feed.stock_events(CODE)['_all_ok'])
            self.assertCountEqual(self.calls, SOURCES)
        self.now = self.now.replace(hour=23, minute=59)
        self.feed.stock_events(CODE)
        self.now += timedelta(minutes=2)
        self.assertIsNone(self.feed.cached_stock_events(CODE))
        self.assertEqual(self.feed.stock_events(CODE)['sources']['bonus']['through_date'], '2026-12-10')

    def test_isolated_failure_and_mutation_do_not_change_cached_proof(self):
        for failed in SOURCES:
            with self.subTest(failed=failed):
                feed = self.new_feed()
                self.failures = {failed}
                self.calls.clear()
                first = feed.stock_events(CODE)
                self.assertEqual(first['fetch_status'], 'partial')
                self.assertIs(first.get(f'_{failed}_ok'), False)
                self.assertIs(first['_all_ok'], False)
                first['sources'][failed]['ok'] = True
                first['corporate_actions'].append({'ex_date': '2026-12-09'})
                result = feed.stock_events(CODE)
                self.assertCountEqual(self.calls, SOURCES)
                self.assertEqual(result['corporate_actions'], [])
                for name, source in result['sources'].items():
                    self.assertEqual(source['ok'], name != failed)
                    self.assertEqual(result[f'_{name}_ok'], source['ok'])
                    self.assertEqual(bool(source['error']), name == failed)
                    self.assertEqual(source['as_of'], '2026-12-09')
                    self.assertEqual(datetime.fromisoformat(source['fetched_at']), self.now)
                self.assertIsNone(feed.cached_stock_events(CODE))
                self.assertEqual(feed.cached_stock_events(CODE, require_bonus_only=True) is None, failed == 'bonus')
