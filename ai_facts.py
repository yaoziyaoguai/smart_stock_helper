"""解读证据：公开行情与本地账户分栏；缓存指纹不包含生成请求的时钟。"""
import hashlib
import json
import re

import market_feed


SOURCES = {'announcements': '公告', 'unlocks': '限售解禁', 'bonus': '分红送转', 'earnings': '财报披露'}


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def public_text(text: str) -> str:
    # 上游标题按不可信数据编码，永远不把链接、凭证片段或换行拼进指令段。
    return re.sub(r'https?://\S+|(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S+|\bsk-[\w-]{8,}',
                  '[已隐藏]', ' '.join(text.split()), flags=re.I)[:160]


def event_lines(events: dict, day: str) -> dict[str, str]:
    lines = {}
    for key, label in SOURCES.items():
        name = 'corporate_actions' if key == 'bonus' else key
        source = events['sources'][key] if 'sources' in events else None
        verified = (events.get('fetch_status') in ('ok', 'partial') and events.get(f'_{key}_ok') is True
                    and source is not None and source['ok'] and source['as_of'] == day and name in events)
        if not verified:
            if events.get('fetch_status') == 'not_applicable':
                reason = '来源未启用或不适用'
            elif source is not None and source['as_of'] != day:
                reason = '未覆盖该交易日'
            else:
                reason = '来源失败或缺少核验依据'
            lines[key] = f'{label}未核验（{reason}）'
            continue
        records = events[name]
        if not records:
            lines[key] = f'{day} 本次{label}查询范围内查无记录'
            continue
        if key == 'announcements':
            items = [dict(date=r['date'], title=public_text(r['title'])) for r in records[:4] if r['date'] <= day]
        else:
            fields = {'unlocks': ('free_date', 'ratio_pct', 'market_cap_yi'),
                      'bonus': ('ex_date', 'bonus_share_per_10', 'cash_div_per_10'),
                      'earnings': ('publish_date', 'is_actual')}[key]
            items = [{field: r[field] for field in fields if field in r} for r in records[:4]]
        lines[key] = canonical(items) if items else f'{label}未核验（日期不符）'
    return lines


def stock(detail, pos, events, now):
    day = detail['trade_date']
    when = detail.get('quote_at')
    status = 'current' if market_feed.quote_is_fresh(detail, now) else 'stale'
    if when is None or detail['price'] is None:
        status = 'unverified'
    position = None
    if pos is not None:
        position = {k: pos[k] for k in ('quantity', 'avg_cost', 'pnl_pct')}
        if pos['valuation_status'] != 'live' or pos['avg_cost'] is None or pos['avg_cost'] <= 0:
            position['pnl_pct'] = None
    return dict(code=detail['code'], trade_date=day, price=detail['price'], quote_at=when, quote_status=status,
                source=detail.get('source'), position=position, events=event_lines(events, day))
