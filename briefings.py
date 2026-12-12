"""按上海交易日记录不可变的收盘、晚间、次晨检查。这里不调用账户刷新、撮合或模型。"""
from contextlib import closing
from datetime import date, datetime, timedelta
import json
import logging

import ai_facts
import db_backend
import market_feed
import personal_checks
import personal_records


TABLES = {
    'v2_briefing_runs': ('id', 'owner', 'day', 'job', 'window_at', 'valid_until', 'attempt', 'checked_at',
                         'requested', 'valid', 'missing', 'next_attempt_at', 'status', 'reason', 'event_id',
                         'digest', 'snapshot_json'),
    'v2_briefing_evidence': ('id', 'owner', 'code', 'source', 'source_id', 'version', 'source_at', 'observed_at',
                            'quality', 'evidence_ref', 'payload_json', 'event_id'),
}
KEYS = {table: 'id' for table in TABLES}
WINDOWS = {'morning': '晨间变化', 'closing': '收盘小结', 'evening': '盘后摘要'}


def ddl(p: str) -> tuple[str, ...]:
    return (
        f'''CREATE TABLE IF NOT EXISTS {p}v2_briefing_runs(
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, day TEXT NOT NULL, job TEXT NOT NULL,
            window_at TEXT NOT NULL, valid_until TEXT NOT NULL, attempt INTEGER NOT NULL, checked_at TEXT NOT NULL,
            requested INTEGER NOT NULL, valid INTEGER NOT NULL, missing INTEGER NOT NULL, next_attempt_at TEXT,
            status TEXT NOT NULL, reason TEXT NOT NULL, event_id TEXT, digest TEXT, snapshot_json TEXT NOT NULL,
            UNIQUE(owner,day,job,attempt))''',
        f'''CREATE TABLE IF NOT EXISTS {p}v2_briefing_evidence(
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, code TEXT NOT NULL, source TEXT NOT NULL, source_id TEXT NOT NULL,
            version INTEGER NOT NULL, source_at TEXT, observed_at TEXT NOT NULL, quality TEXT NOT NULL,
            evidence_ref TEXT NOT NULL, payload_json TEXT NOT NULL, event_id TEXT NOT NULL,
            UNIQUE(owner,source_id,version))''',
    )


def status(db, as_of: str, owner='local') -> list[dict]:
    if not db_backend.has_table(db, 'v2_briefing_runs', current_schema_only=True):
        return []
    rows = db.execute('''SELECT r.day,r.job,r.window_at,r.valid_until,r.attempt,r.checked_at,r.requested,
            r.valid,r.missing,r.next_attempt_at,r.status,r.reason,r.event_id,e.delivery_key,e.suppression,
            l.status AS delivery_status,l.attempted_at,l.attempt_history,
            (SELECT MAX(s.checked_at) FROM v2_briefing_runs s WHERE s.owner=r.owner AND s.job=r.job
             AND s.checked_at<=r.checked_at AND s.status IN ('ok','unchanged')) AS last_success_at
        FROM v2_briefing_runs r
        LEFT JOIN v2_action_events e ON e.id=r.event_id AND e.owner=r.owner
        LEFT JOIN v2_alert_logs l ON l.dedup_key=e.delivery_key
        WHERE r.owner=? AND r.checked_at<=? AND NOT EXISTS (
            SELECT 1 FROM v2_briefing_runs newer WHERE newer.owner=r.owner AND newer.day=r.day AND newer.job=r.job
            AND newer.attempt>r.attempt AND newer.checked_at<=?) ORDER BY r.window_at DESC LIMIT 12''',
        (owner, as_of, as_of))
    result = []
    for row in rows:
        item = dict(row)
        history = item.pop('attempt_history')
        if history is not None:
            # 不能用今天的接受状态回填到当时仍在排队或等待回执的窗口。
            all_attempts = json.loads(history)
            attempts = [a for a in all_attempts if a['started_at'] <= as_of]
            if not attempts:
                item.update(delivery_status='queued', attempted_at=None)
            else:
                last = attempts[-1]
                item['attempted_at'] = last['started_at']
                if 'finished_at' not in last:
                    item['delivery_status'] = 'sending' if last['lease_until'] > as_of else 'unknown'
                elif last['finished_at'] > as_of:
                    item['delivery_status'] = 'sending'
                elif len(attempts) < len(all_attempts):
                    item['delivery_status'] = last['status']
                if item['delivery_status'] == 'retry':
                    item['next_attempt_at'] = last['next_attempt_at']
        result.append(item)
    return result


def evidence(db, event_id: str, as_of: str, owner='local') -> list[dict]:
    window = db.execute('''SELECT snapshot_json FROM v2_briefing_runs WHERE owner=? AND event_id=?
                           AND checked_at<=? ORDER BY attempt LIMIT 1''', (owner, event_id, as_of)).fetchone()
    ids = [event_id]
    if window is not None:
        snapshot = json.loads(window['snapshot_json'])
        if snapshot is None or not snapshot['changes']:
            return []
        ids = snapshot['changes']
    slots = ','.join('?' for _ in ids)
    rows = db.execute(f'''SELECT code,source,version,source_at,observed_at,quality,evidence_ref,payload_json,event_id
                          FROM v2_briefing_evidence WHERE owner=? AND observed_at<=? AND event_id IN ({slots})
                          ORDER BY observed_at,version,event_id''', (owner, as_of, *ids))
    return [dict(row) for row in rows]


def _scope(db, owner, stamp):
    held, codes = set(), set()
    if owner == 'local':
        held = {r[0] for r in db.execute('SELECT code FROM v2_positions WHERE quantity>0')}
        codes = held.union(r[0] for r in db.execute('SELECT code FROM v2_watchlist WHERE added_at<=?', (stamp,)))
    first_target = date.fromisoformat(stamp[:10])
    if stamp[11:] > '15:00:00':
        first_target += timedelta(days=1)
    plans = [dict(r) for r in db.execute('''SELECT p.id,p.code,p.target_date,p.direction,p.trigger_price,m.version
        FROM v2_trade_plans p LEFT JOIN v2_plan_reminders m ON p.id=m.plan_id AND m.retired_at IS NULL
        WHERE p.created_at<=? AND p.target_date>=? AND p.outcome_status='pending'
          AND ((m.owner=? AND m.status NOT IN ('paused','cancelled','expired')) OR
               (m.plan_id IS NULL AND ?='local' AND NOT EXISTS (
                   SELECT 1 FROM v2_plan_reminders m2 WHERE m2.plan_id=p.id))) ORDER BY p.id''',
        (stamp, first_target.isoformat(), owner, owner))]
    codes.update(p['code'] for p in plans)
    return held, sorted(codes), plans


def _source_items(code, events, stamp):
    day = stamp[:10]
    for key, field, label in (('announcements', 'announcements', '公告'), ('bonus', 'corporate_actions', '权益'),
                              ('unlocks', 'unlocks', '解禁')):
        source = events['sources'][key] if 'sources' in events else None
        if (events.get('fetch_status') not in ('ok', 'partial') or events.get(f'_{key}_ok') is not True
                or source is None or not source['ok'] or source['as_of'] != day):
            yield key, day, None, '', {'title': label + '来源未核验，请对照原始公告'}, 'pending'
            continue
        for row in events[field]:
            published = row.get('published_at')
            ref = row.get('url')
            if ref is None:
                ref = ''
            if key == 'announcements':
                if published is None:
                    published = row['date']
                if published > stamp:
                    continue
                data = {'title': ai_facts.public_text(row['title'])}
                identity = ref if ref else (published, data['title'])
            elif key == 'bonus':
                identity = row['ex_date']
                if identity < day:
                    continue
                data = dict(title=identity + ' 除权除息资料', bonus=row['bonus_share_per_10'], cash=row['cash_div_per_10'])
            else:
                identity = row['free_date']
                days = (date.fromisoformat(identity) - date.fromisoformat(day)).days
                if not 0 <= days <= 45:
                    continue
                ratio, cap = row.get('ratio_pct'), row.get('market_cap_yi')
                if not ((ratio is not None and ratio >= 3) or (cap is not None and cap >= 8)):
                    continue
                data = dict(title=identity + ' 大额限售解禁', ratio_pct=ratio, market_cap_yi=cap)
            yield key, identity, published, ref, data, 'verified'


def _observe(db, feed, owner, stamp, job, *, private_only=False):
    import workbench_v2 as w
    with db_backend.read_snapshot(db):
        held, public, plans = _scope(db, owner, stamp)
        checks = personal_records.overview(db,owner,stamp,observing=True)
        scope = checks["coverage"]
        scope["owner"]=owner
        plan_codes = {p["code"] for p in plans}
        watch = {r[0] for r in db.execute("SELECT code FROM v2_watchlist WHERE added_at<=?",(stamp,))} if owner=="local" else set()
        triggered = {r[0] for r in db.execute("""SELECT code FROM v2_action_events WHERE owner=? AND kind='price'
                AND observed_at<=? AND observed_at>=?""",(owner,stamp,stamp[:10]))}
    online = set() if private_only else set(public)
    private = set()
    for a in scope["accounts"]:
        for item in a["items"]:
            code=item["code"]
            item["sources"] = [label for label,pool in (("自选",watch),("模拟",held),("计划",plan_codes)) if code in pool]+["个人"]
            if not item["problem"]:
                private.add(code)
                if a["allow_query"]:
                    online.add(code)
    codes = sorted(online|private)
    cached = private-online
    try:
        quotes = feed.batch_quotes(sorted(online)) if online else {}
    except market_feed.MarketDataError:
        quotes = {}
    if cached and hasattr(feed,"cached_quotes"):
        quotes.update(feed.cached_quotes(sorted(cached)))
    day = stamp[:10]
    facts, missing, times = [], set(), {}
    quote_days = {}
    for code in codes:
        q = quotes.get(code)
        if q is not None and q.get('trade_date') and q.get('quote_at') and q.get('price') is not None and q['price'] > 0:
            qday = q['trade_date']
            when = q['quote_at']
            if qday not in quote_days:
                quote_days[qday] = w.resolve_trade_date_offset(db, qday) == (day, True) if job == 'morning' else qday == day
            if quote_days[qday] and qday + ' 15:00:00' <= when <= stamp and when[:10] == qday:
                times[code] = when
        if code not in times:
            missing.add(code)
        if market_feed.is_etf_code(code):
            continue
        try:
            if code in cached:
                events = feed.cached_stock_events(code) if hasattr(feed,"cached_stock_events") else None
                if events is None:
                    events=market_feed.failed_stock_events(code, day)
            else:
                events = feed.stock_events(code)
        except market_feed.MarketDataError:
            events = market_feed.failed_stock_events(code, day)
        for source, identity, published, ref, data, quality in _source_items(code, events, stamp):
            if quality == 'pending':
                missing.add(code)
            sid = ai_facts.digest([code, source, identity, quality])
            payload = ai_facts.canonical(data)
            facts.append(dict(code=code, source=source, source_id=sid, source_at=published,
                              quality=quality, evidence_ref=ref, payload_json=payload, title=data['title']))
    by_code = {}
    for fact in facts:
        by_code.setdefault(fact["code"],[]).append(fact)
    for a in scope["accounts"]:
        for item in a["items"]:
            if item["problem"]:
                continue
            code=item["code"]
            item["quote_at"] = times.get(code)
            if code not in times:
                item["problem"]="缺价或报价过期"
            elif code in missing:
                item["problem"]="公开事件来源未核验"
            if code in triggered:
                item["events"].append(dict(title="已有到价记录，请回看原行动",source="price"))
            for f in by_code.get(code,[]):
                if f["quality"]=="verified":
                    item["events"].append(dict(title=f["title"],source=f["source"],ref=f["evidence_ref"],at=f["source_at"]))
                    if f["source"]=="bonus" and json.loads(f["payload_json"]).get("bonus"):
                        item["problem"]="送转数量待核"
    outstanding=checks["total"]
    quiet = [row[0] for row in db.execute('''SELECT id FROM v2_action_events e WHERE owner=?
             AND suppression='静默期，合入下次摘要' AND observed_at<=?
             AND NOT EXISTS (SELECT 1 FROM v2_action_events later WHERE later.owner=e.owner
                             AND later.kind='summary' AND later.delivery_key IS NOT NULL
                             AND later.observed_at>=e.observed_at) ORDER BY id''', (owner, stamp))]
    return dict(held=sorted(held), codes=codes, public=public, coverage=personal_checks.totals(scope),
                plans=plans, missing=sorted(missing), quotes=times, facts=facts,
                outstanding=outstanding, quiet=quiet)


def _save_facts(db, owner, snapshot, stamp, until):
    import action_center as center
    new_ids = []
    for fact in snapshot['facts']:
        sid, payload = fact['source_id'], fact['payload_json']
        previous = db.execute('''SELECT version,payload_json,source_at FROM v2_briefing_evidence
                              WHERE owner=? AND source_id=? ORDER BY version DESC LIMIT 1''', (owner, sid)).fetchone()
        if previous is not None and (previous['payload_json'], previous['source_at']) == (payload, fact['source_at']):
            continue
        version = 1 if previous is None else previous['version'] + 1
        code, quality = fact['code'], fact['quality']
        held = code in snapshot['held']
        if quality == 'pending':
            kind, prefix, priority = 'pending', '', 0 if held else 1
        elif fact['source'] == 'unlocks':
            kind, prefix, priority = 'risk', '新增' if previous is None else '更新', 0 if held else 1
        else:
            kind, prefix, priority = 'change', '新增' if previous is None else '更新', 3
        event = center.emit(db, kind, sid, version, observed_at=stamp, code=code, source_at=fact['source_at'],
                            valid_until=until, quality=quality, evidence_ref=fact['evidence_ref'], owner=owner,
                            priority=priority, reason=prefix + fact['title'])
        db.execute('''INSERT INTO v2_briefing_evidence(id,owner,code,source,source_id,version,source_at,observed_at,
                    quality,evidence_ref,payload_json,event_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (ai_facts.digest([owner,sid,version]), owner, code, fact['source'], sid, version, fact['source_at'],
                    stamp, quality, fact['evidence_ref'], payload, event))
        new_ids.append(event)
    return new_ids


def _latest(db, owner, day, job):
    return db.execute('''SELECT * FROM v2_briefing_runs WHERE owner=? AND day=? AND job=?
                         ORDER BY attempt DESC LIMIT 1''', (owner, day, job)).fetchone()


def _due(row, stamp):
    return row is None or row['status'] == 'retry' and row['next_attempt_at'] <= stamp


def _changed_overnight(db, owner, day, current):
    if current['changes'] or current['quiet']:
        return True
    previous = db.execute('''SELECT snapshot_json FROM v2_briefing_runs WHERE owner=? AND day<?
        AND job IN ('closing','evening') AND status IN ('ok','unchanged')
        ORDER BY window_at DESC LIMIT 1''', (owner, day)).fetchone()
    if previous is None:
        return bool(current['plans'] or current['outstanding'])
    baseline = json.loads(previous['snapshot_json'])
    return any(current[k] != baseline[k] for k in ('plans','outstanding','held','missing'))


def _retry_private(db,feed,owner,stamp,job,end):
    import workbench_v2 as w
    # 公开窗口已成功时，个人证据缺失不重复发送摘要，只在原窗口内补查。
    deadline=(datetime.fromisoformat(stamp)-timedelta(minutes=5)).isoformat(sep=" ")
    with db_backend.read_snapshot(db):
        active = db.execute("""SELECT 1 FROM personal_coverage c JOIN personal_accounts a ON c.account_id=a.id
            WHERE a.owner=? AND c.enabled=1 AND NOT EXISTS (SELECT 1 FROM personal_coverage n
              WHERE n.account_id=c.account_id AND n.version>c.version) LIMIT 1""",(owner,)).fetchone()
        if not active:
            return
        scope=personal_records.overview(db,owner,stamp)["coverage"]
        if not any(a["checked_at"] and a["checked_at"]<=deadline and
                   any(i["problem"] in ("缺价或报价过期","公开事件来源未核验") for i in a["items"])
                   for a in scope["accounts"]):
            return
    fresh=_observe(db,feed,owner,stamp,job,private_only=True)
    when=w._now_iso(feed)
    if when<end:
        with db_backend.transaction(db):
            personal_checks.save_inspections(db,fresh["coverage"],when)


def _window(db, feed, owner, job, start, end, stamp, http_post_fn):
    import action_center as center
    import workbench_v2 as w
    day = start[:10]
    previous = _latest(db,owner,day,job)
    if not _due(previous, stamp):
        if stamp<end and previous["status"] in ("ok","unchanged"):
            _retry_private(db,feed,owner,stamp,job,end)
        return
    # 仅窗口内获取事实，错过的时段只记缺口，决不补造早先的来源或送达时间。
    snapshot = _observe(db, feed, owner, stamp, job) if stamp < end else None
    stamp = w._now_iso(feed)
    key = None
    with db_backend.transaction(db):
        if db_backend.is_postgres_conn(db):
            db.execute('SELECT id FROM v2_account WHERE id=1 FOR UPDATE').fetchone()
        prior = _latest(db, owner, day, job)
        if not _due(prior, stamp):
            return
        attempt = 1 if prior is None else prior['attempt'] + 1
        digest = event = retry_at = None
        requested = missing = 0
        label = WINDOWS[job]
        if stamp >= end:
            state = 'expired'
            reason = f'{day} {label}已错过窗口，未补发'
            if prior is not None:
                requested, missing = prior['requested'], prior['missing']
        else:
            private = snapshot.pop('coverage')
            personal_checks.save_inspections(db,private,stamp)
            # 账户级核验结果仅保存在可撤销、可删除的个人范围，不让专属事件触发外发。
            public = snapshot.pop('public')
            snapshot.update(codes=public,quotes={k:v for k,v in snapshot['quotes'].items() if k in public},
                            facts=[f for f in snapshot['facts'] if f['code'] in public],
                            missing=[c for c in snapshot['missing'] if c in public])
            requested, missing = len(snapshot['codes']), len(snapshot['missing'])
            changes = _save_facts(db, owner, snapshot, stamp, end)
            snapshot['changes'] = changes
            risk = sum(f['source'] == 'unlocks' and f['quality'] == 'verified' and f['code'] in snapshot['held']
                       for f in snapshot['facts'])
            digest = ai_facts.digest({k: v for k, v in snapshot.items() if k not in ('changes', 'quotes')})
            reason = (f'{label}：持仓风险 {risk} 项，待执行计划 {len(snapshot["plans"])} 项，'
                      f'资料缺口 {missing} 只，待对账 {snapshot["outstanding"]} 项，新增或变化 {len(changes)} 项')
            if snapshot['quiet']:
                reason += f'；合并静默期通知 {len(snapshot["quiet"])} 条'
            if missing:
                reason += '；行情或事件未核验'
                state = 'retry'
                retry_at = min(end, (datetime.fromisoformat(stamp) + timedelta(minutes=5)).isoformat(sep=' '))
            elif job == 'morning' and prior is None and not _changed_overnight(db, owner, day, snapshot):
                state, reason = 'unchanged', '晨间检查未发现新增或变化，不重复推送'
            elif job == 'evening' and db.execute('''SELECT 1 FROM v2_briefing_runs WHERE owner=? AND day=?
                    AND job='closing' AND status='ok' AND digest=?''', (owner, day, digest)).fetchone():
                state, reason = 'unchanged', '与收盘小结内容一致，已合并'
            else:
                state = 'ok'
                if prior is not None:
                    reason += '；此前缺失的资料已恢复'
        if state != 'unchanged':
            if prior is not None and state == 'retry' and prior['digest'] == digest:
                event = prior['event_id']
            else:
                event = center.emit(db, 'summary', f'{day}:{job}', attempt, owner=owner, observed_at=stamp,
                                    quality='verified' if state == 'ok' else 'pending', reason=reason,
                                    evidence_ref=f'briefing:{job}:{day}', valid_until=end,
                                    priority=3 if state == 'ok' else 1)
                if state == 'ok':
                    key = center.queue_external(db, event, stamp, important=False)
        db.execute('''INSERT INTO v2_briefing_runs(id,owner,day,job,window_at,valid_until,attempt,checked_at,
            requested,valid,missing,next_attempt_at,status,reason,event_id,digest,snapshot_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (ai_facts.digest([owner,day,job,attempt]),owner,day,job,start,end,attempt,stamp,requested,
             requested-missing,missing,retry_at,state,reason,event,digest,ai_facts.canonical(snapshot)))
    if key is not None:
        w.start_delivery(db, key, feed, http_post_fn=http_post_fn)


def tick(db, feed, *, http_post_fn=None, owner='local'):
    import action_center as center
    import workbench_v2 as w
    stamp = w._now_iso(feed)
    today = date.fromisoformat(stamp[:10])
    center.dispatch_due(db,stamp,owner)
    if owner == 'local':
        w.resume_alerts(db, feed, http_post_fn=http_post_fn)
    prefs = center.preferences(db, owner=owner)
    if not prefs['enabled']:
        return
    last, first_window = db.execute('SELECT MAX(day), MIN(window_at) FROM v2_briefing_runs WHERE owner=?',
                                    (owner,)).fetchone()
    current = date.fromisoformat(last) if last is not None else today
    calendar = w._load_db_calendar_state(db, current.isoformat())
    while current <= today:
        if w._classify_calendar_day(current, *calendar) == (True, True):
            for job in WINDOWS:
                if prefs[job] is None:
                    continue
                start = f'{current} {prefs[job]}:00'
                end = (datetime.fromisoformat(start) + timedelta(minutes=30)).isoformat(sep=' ')
                # 首次启用以前的窗口并非漏跑。之后的真实断档保留过期原因。
                if start <= stamp and (stamp < end or first_window is not None and start >= first_window):
                    _window(db, feed, owner, job, start, end, stamp, http_post_fn)
        current += timedelta(days=1)


def run_scheduled(db_target, *, feed=None, http_post_fn=None):
    import workbench_v2 as w
    feed = market_feed.default_feed() if feed is None else feed
    with closing(db_backend.connect(db_target)) as db:
        pg = db_backend.is_postgres_conn(db)
        schemas = ['public']
        if pg and db_backend.has_table(db, 'auth_users'):
            schemas.extend(r[0] for r in db.execute('SELECT schema_name FROM public.auth_users WHERE schema_name IS NOT NULL'))
        for schema in schemas:
            try:
                if pg:
                    db.set_search_path(schema, 'public')
                if not db_backend.has_table(db, 'v2_account', current_schema_only=True):
                    continue
                w.ensure_v2_schema(db, feed=feed)
                owners = {'local'}
                if not pg:
                    owners.update(r[0] for r in db.execute('''SELECT owner FROM v2_action_settings
                                                         UNION SELECT owner FROM v2_plan_reminders
                                                         UNION SELECT owner FROM personal_accounts
                                                         UNION SELECT owner FROM v2_action_events'''))
                for owner in owners:
                    tick(db, feed, http_post_fn=http_post_fn, owner=owner)
            except (*db_backend.OperationalError, *db_backend.IntegrityError, market_feed.MarketDataError, ValueError):
                db.rollback()
                logging.getLogger('guanshi.http').warning('行动摘要巡检未完成，下轮按窗口恢复')
