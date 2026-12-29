"""交互选股快照。列表分页不改变核验范围，单次请求只推进一批。"""
from __future__ import annotations

from collections import Counter, OrderedDict
import math
import secrets
import threading
import time

import quant_v2


RATINGS = ('strong_bull', 'pullback_watch', 'neutral', 'avoid')
SORT_FIELDS = frozenset(('total_score', 'price', 'pct_change', 'chg_5d', 'chg_60d', 'roe',
                         'pe_dynamic', 'turnover_rate', 'volume_ratio', 'total_mv_yi'))
BATCH_SIZE = 12
_TTL = 600
_scans = OrderedDict()
_lock = threading.Lock()


class ScanExpired(ValueError):
    """页面可重新获取快照，但旧游标不能用于新一批股票。"""


def _prune(now):
    while _scans and next(iter(_scans.values()))[0] <= now:
        _scans.popitem(last=False)


def remember(scan, owner):
    token = secrets.token_urlsafe(24)
    with _lock:
        now = time.monotonic()
        _prune(now)
        if len(_scans) >= 48:
            # 大量搜索不得把其他账户正在看的名单全挤掉。
            usage = Counter(scope for _, scope, _ in _scans.values())
            largest = max(usage.values())
            oldest = next(k for k, (_, scope, _) in _scans.items() if usage[scope] == largest)
            del _scans[oldest]
        _scans[token] = (now + _TTL, owner, scan)
    return token


def recall(token, owner):
    with _lock:
        now = time.monotonic()
        _prune(now)
        item = _scans.get(token)
        if item is None or item[1] != owner:
            raise ScanExpired('本次筛选已过期，请刷新名单')
        _scans[token] = (now + _TTL, owner, item[2])
        _scans.move_to_end(token)
        return item[2]


def validate_view(rating, sort, direction):
    if rating != 'all' and rating not in RATINGS:
        raise ValueError('未知的选股分类')
    if sort not in SORT_FIELDS or direction not in ('asc', 'desc'):
        raise ValueError('选股排序参数无效')


def sort_key(row, field, direction):
    value = row.get(field)
    valid = value is not None and math.isfinite(value)
    primary = 0 if not valid else (-value if direction == 'desc' else value)
    return (not valid, primary, -row['total_score'], row['code'])


class Scan:
    def __init__(self, info, rows, raw, *, deep, above, min_score, missing):
        self.info = info
        self.basic = rows
        self.raw = raw
        self.above = above
        self.minimum = min_score
        self.missing = missing
        self.size = len(rows) if deep or above else 0
        self.next = 0
        self.paused = False
        self.verified = []
        self.failed = 0
        self.short = 0
        self.lock = threading.Lock()

    def _batch(self, loader, *, interactive, closing):
        batch = self.basic[self.next:self.next + BATCH_SIZE]
        bars_by_code = loader([r['code'] for r in batch])
        if not bars_by_code and interactive and self.next + len(batch) < self.size:
            self.paused = True
            return
        verified = []
        failed = short = 0
        for row in batch:
            code = row['code']
            bars = bars_by_code.get(code)
            if not bars:
                failed += 1
                if closing:
                    verified.append(row)
                continue
            last = bars[-1]
            close, ma = last.get('close'), last.get('ma20')
            above = None if close is None or ma is None else close >= ma
            if self.above and above is None:
                short += 1
                continue
            if self.above and not above:
                continue
            score = quant_v2.score_stock_with_bars(self.raw[code], bars, mode=self.info['mode'])
            if row.get('alpha_blended'):
                score = quant_v2.blend_bar_score_with_alpha(
                    score,
                    row,
                    mode=self.info['mode'],
                    is_st=bool(self.raw[code].get('is_st')),
                    tradable=quant_v2.effective_tradable(self.raw[code]),
                    bars=bars,
                )
            verified.append({
                **row, **score, 'bar_scored': True, 'above_ma20': above,
                'highlight': (score.get('highlights') or [row['highlight']])[0],
                'risk': (score.get('risks') or [row['risk']])[0],
            })
        # 一批全部完成才推进游标，重试同一游标不会漏股或累加两次。
        self.verified.extend(verified)
        self.failed += failed
        self.short += short
        self.next += len(batch)
        self.paused = False

    def progress(self):
        return dict(size=self.size, checked=self.next, paused=self.paused, missing_metrics=self.missing,
                    unavailable=self.failed, insufficient=self.short, pending=self.next < self.size)

    def run(self, loader, *, closing=False):
        while self.next < self.size:
            self._batch(loader, interactive=False, closing=closing)

    def resume(self, loader, cursor, view):
        with self.lock:
            if cursor is not None:
                if cursor < 0 or cursor > self.next:
                    raise ValueError('选股核验位置无效，请刷新名单')
                if cursor == self.next and self.next < self.size:
                    self._batch(loader, interactive=True, closing=False)
                if self.next < self.size:
                    return {'scan': self.progress()}
            return self.page(**view)

    def page(self, *, rating, sort, direction, offset, limit, watch, token=None):
        deep = self.size > 0 and self.next == self.size
        rows = self.verified if deep else self.basic
        if self.minimum is not None:
            rows = [r for r in rows if r['total_score'] >= self.minimum]
        counts = dict.fromkeys(RATINGS, 0)
        for row in rows:
            counts[row['rating']] += 1
        selected = rows if rating == 'all' else [r for r in rows if r['rating'] == rating]
        if deep or (sort, direction) != ('total_score', 'desc'):
            selected = sorted(selected, key=lambda r: sort_key(r, sort, direction))
        page = []
        for r in selected[offset:offset + limit]:
            item = {
                **r,
                'dimensions': dict(r['dimensions']),
                'levels': dict(r['levels']),
                'event_risks': list(r['event_risks']),
                'in_watchlist': r['code'] in watch,
            }
            item.pop('_alpha_ctx_id', None)
            if isinstance(r.get('metrics_ext'), dict):
                item['metrics_ext'] = dict(r['metrics_ext'])
            if isinstance(r.get('alpha_factors'), dict):
                item['alpha_factors'] = dict(r['alpha_factors'])
            if isinstance(r.get('highlights'), list):
                item['highlights'] = list(r['highlights'])
            if isinstance(r.get('risks'), list):
                item['risks'] = list(r['risks'])
            page.append(item)
        return dict(self.info, counts=counts, filtered_count=len(rows), matched_count=len(selected),
                    sort_by=sort, sort_dir=direction, rows=page, offset=offset, limit=limit,
                    has_more=offset + len(page) < len(selected), scan=self.progress(), scan_id=token)
