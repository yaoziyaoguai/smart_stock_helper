"""只读行动时间线，用户处理记录与模拟订单、投递回执分别记账。"""
from datetime import date, datetime
import json
import re
import os
import secrets

import alert_delivery
import db_backend
import guanshi
import market_feed
import scheduler_health


TABLES = {
    'v2_action_settings': ('owner', 'settings_json', 'updated_at'),
    'v2_action_events': ('id','owner','kind','source_id','source_version','code','observed_at','source_at',
                         'valid_until','quality','reason','evidence_ref','priority','delivery_key','suppression','important'),
    'v2_action_decisions': ('event_id','version','action','reason','created_at','remind_at'),
    'v2_action_snoozes': ('event_id','version','due_at','target_hash','checked_at','reason','delivery_key'),
}
KEYS = {'v2_action_snoozes':'event_id,version', 'v2_action_settings':'owner', 'v2_action_events':'id', 'v2_action_decisions':'event_id,version'}
DEFAULTS = dict(enabled=True, external=False, daily_limit=4, quiet_start='21:00', quiet_end='08:30',
                evening='20:30', morning='08:45', closing=None, muted_codes=[])


def ddl(p):
    return (
        f'''CREATE TABLE IF NOT EXISTS {p}v2_action_settings(
            owner TEXT PRIMARY KEY, settings_json TEXT NOT NULL, updated_at TEXT NOT NULL)''',
        f'''CREATE TABLE IF NOT EXISTS {p}v2_action_events(
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL, source_id TEXT NOT NULL,
            source_version TEXT NOT NULL, code TEXT, observed_at TEXT NOT NULL, source_at TEXT,
            valid_until TEXT, quality TEXT NOT NULL, reason TEXT NOT NULL, evidence_ref TEXT NOT NULL,
            priority INTEGER NOT NULL, delivery_key TEXT, suppression TEXT, important INTEGER NOT NULL DEFAULT 0,
            UNIQUE(owner,kind,source_id,source_version))''',
        f'CREATE INDEX IF NOT EXISTS idx_v2_actions_seen ON {p}v2_action_events(owner,observed_at)',
        f'''CREATE TABLE IF NOT EXISTS {p}v2_action_decisions(
            event_id TEXT NOT NULL REFERENCES {p}v2_action_events(id), version INTEGER NOT NULL,
            action TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL, remind_at TEXT,
            PRIMARY KEY(event_id,version))''',
        f'''CREATE TABLE IF NOT EXISTS {p}v2_action_snoozes(
            event_id TEXT NOT NULL, version INTEGER NOT NULL, due_at TEXT NOT NULL, target_hash TEXT,
            checked_at TEXT, reason TEXT, delivery_key TEXT UNIQUE, PRIMARY KEY(event_id,version),
            FOREIGN KEY(event_id,version) REFERENCES {p}v2_action_decisions(event_id,version))''',
        f'CREATE INDEX IF NOT EXISTS idx_action_snoozes_due ON {p}v2_action_snoozes(due_at) WHERE checked_at IS NULL',
        f'CREATE INDEX IF NOT EXISTS idx_action_delivery ON {p}v2_action_events(delivery_key)',
    )


def workspace(db, user):
    if db_backend.is_postgres_conn(db) or user is None or user['role'] == 'admin':
        return 'local'
    return f"user:{user['id']}"


def preferences(db, owner='local'):
    row = db.execute('SELECT settings_json FROM v2_action_settings WHERE owner=?', (owner,)).fetchone()
    return dict(DEFAULTS) if row is None else json.loads(row[0])


def configure(db, settings, stamp, owner='local'):
    if not isinstance(settings, dict) or settings.keys() - DEFAULTS.keys():
        raise ValueError('无法识别的上班族模式选项')
    with db_backend.transaction(db):
        merged = preferences(db, owner) | settings
        if type(merged['enabled']) is not bool or type(merged['external']) is not bool:
            raise ValueError('开关必须是布尔值')
        if owner != 'local' and merged['external']:
            raise ValueError('当前空间没有独立的通知渠道')
        if type(merged['daily_limit']) is not int or not 0 <= merged['daily_limit'] <= 4:
            raise ValueError('普通通知每天最多 0 至 4 条')
        for key in ('evening','morning','closing','quiet_start','quiet_end'):
            value = merged[key]
            if value is None and key not in ('quiet_start','quiet_end'):
                continue
            if not isinstance(value, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value):
                raise ValueError('请使用上海时间 HH:MM')
        codes = merged['muted_codes']
        if not isinstance(codes, list) or len(codes) > 120:
            raise ValueError('请提供要关闭成本预警的证券代码列表')
        merged['muted_codes'] = sorted({market_feed.normalize_symbol(c) for c in codes})
        db.execute('''INSERT INTO v2_action_settings(owner,settings_json,updated_at) VALUES(?,?,?)
                      ON CONFLICT(owner) DO UPDATE SET settings_json=excluded.settings_json,updated_at=excluded.updated_at''',
                   (owner,json.dumps(merged),stamp))
        if not merged['external'] or not merged['enabled']:
            db.execute("""UPDATE v2_alert_logs SET status='cancelled',next_attempt_at=NULL,error_msg='用户已关闭通知'
                WHERE status IN ('queued','retry') AND dedup_key IN
                (SELECT delivery_key FROM v2_action_events WHERE owner=?)""", (owner,))
            db.execute("""UPDATE v2_action_snoozes SET checked_at=?,reason='已关闭外发，仅站内'
                          WHERE checked_at IS NULL AND event_id IN (SELECT id FROM v2_action_events WHERE owner=?)""",(stamp,owner))
            db.execute("""UPDATE v2_alert_logs SET status='cancelled',next_attempt_at=NULL,error_msg='用户已关闭通知'
                WHERE status IN ('queued','retry') AND dedup_key IN (SELECT s.delivery_key FROM v2_action_snoozes s
                    JOIN v2_action_events e ON e.id=s.event_id WHERE e.owner=?)""",(owner,))
    return merged


def emit(db, kind, source_id, version, *, observed_at, reason, code=None, source_at=None, valid_until=None,
         quality='verified', evidence_ref='', priority=3, owner='local', delivery_key=None):
    key = (owner, kind, str(source_id), str(version))
    event_id = secrets.token_hex(16)
    inserted = db.execute('''INSERT INTO v2_action_events(id,owner,kind,source_id,source_version,code,observed_at,
                source_at,valid_until,quality,reason,evidence_ref,priority,delivery_key)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner,kind,source_id,source_version) DO NOTHING''',
                (event_id,*key,code,observed_at,source_at,valid_until,quality,reason,evidence_ref,priority,delivery_key))
    if inserted.rowcount == 1:
        return event_id
    return db.execute('''SELECT id FROM v2_action_events WHERE owner=? AND kind=? AND source_id=? AND source_version=?''', key).fetchone()[0]


def _message(event_id):
    import live_http
    try:
        origin = live_http.parse_public_origin(os.environ.get("GUANSHI_PUBLIC_ORIGIN"))
    except ValueError:
        origin = None
    if origin and origin[0]=="https" and re.fullmatch(r"[a-z0-9.-]+(?::[0-9]{1,5})?",origin[1]):
        return f"请登录查看 https://{origin[1]}/live.html#actions?id={event_id}"
    return "请打开观市，在今日行动中查看。"


def _enqueue(db,event,stamp,identifier):
    key = alert_delivery.enqueue(db, 'action', identifier, stamp)
    if key is not None:
        db.execute("UPDATE v2_alert_logs SET body=? WHERE dedup_key=?",(_message(event['id']),key))
        if event['valid_until'] is not None:
            db.execute('UPDATE v2_alert_logs SET expires_at=? WHERE dedup_key=? AND expires_at>?',
                       (event['valid_until'],key,event['valid_until']))
    return key


def _suppression(db,event,settings,stamp,important,*,claim=False):
    if not settings['enabled'] or not settings['external'] or event['owner']!='local':
        return '仅站内，未订阅外发'
    if event['valid_until'] is not None and event['valid_until']<=stamp:
        return '错过有效期，仅供回看'
    start, end, at = settings['quiet_start'], settings['quiet_end'], stamp[11:16]
    if (start <= at < end if start <= end else at >= start or at < end):
        return '静默期，合入下次摘要'
    if not important:
        count = db.execute("""SELECT COUNT(*) FROM v2_alert_logs l
            LEFT JOIN v2_action_snoozes s ON s.delivery_key=l.dedup_key
            JOIN v2_action_events e ON e.id=s.event_id OR e.delivery_key=l.dedup_key
            WHERE e.owner=? AND e.important=0 AND l.created_at LIKE ?""",(event['owner'],stamp[:10]+'%')).fetchone()[0]
        if count - int(claim) >= settings['daily_limit']:
            return '普通通知已达当日上限'
    return None


def _authorized_target(db,owner):
    prefs = preferences(db,owner)
    if owner!='local' or not prefs['external'] or not prefs['enabled']:
        return None
    settings = db.execute("SELECT * FROM v2_alert_settings WHERE id=1").fetchone()
    return alert_delivery._target(settings) if alert_delivery._subscribed(settings,'action') else None


def queue_external(db, event_id, stamp, *, important=False):
    # 在产生事件的同一事务中串行核对当天额度，静默或限流均保留完整站内事件。
    if db_backend.is_postgres_conn(db):
        db.execute('SELECT cash FROM v2_account WHERE id=1 FOR UPDATE').fetchone()
    event = db.execute('SELECT * FROM v2_action_events WHERE id=?', (event_id,)).fetchone()
    if event['delivery_key'] is not None or event['suppression'] is not None:
        return None
    owner = event['owner']
    settings = preferences(db, owner)
    reason = _suppression(db,event,settings,stamp,important)
    key = None
    if not reason:
        key = _enqueue(db,event,stamp,'action:'+event_id)
        if not key:
            reason = '未启用渠道，仅站内'
    db.execute('UPDATE v2_action_events SET delivery_key=?,suppression=?,important=? WHERE id=?',
               (key,reason,int(important),event_id))
    return key


# 退休版本只在当时已知失效后才标记；不回写原始卡片。
_RULE_JOIN = """LEFT JOIN v2_plan_reminders m ON m.owner=e.owner AND e.evidence_ref LIKE 'plan:%'
                 AND CAST(m.plan_id AS TEXT)=e.source_id AND CAST(m.version AS TEXT)=e.source_version"""


def delivery_block(db, key, stamp):
    if key.startswith(('action:', 'later:')):
        event = db.execute("""SELECT e.*,s.version AS reminder_version,m.retired_at,m.status AS plan_status
            FROM v2_action_events e """+_RULE_JOIN+"""
            LEFT JOIN v2_action_snoozes s ON s.event_id=e.id AND s.delivery_key=?
            WHERE e.delivery_key=? OR s.delivery_key=?""",(key,key,key)).fetchone()
        if not event:
            return '来源事件不存在'
        if event['retired_at'] or event['plan_status'] in ('paused','cancelled','expired'):
            return '计划版本已失效'
        reason = _suppression(db,event,preferences(db,event['owner']),stamp,event['important'],claim=True)
        if reason:
            return reason
        if event['reminder_version'] is not None:
            active = db.execute("""SELECT MAX(version) FROM v2_action_decisions
                WHERE event_id=? AND action!='read'""",(event['id'],)).fetchone()[0]
            return None if active==event['reminder_version'] else '提醒时间或处理决定已变更'
    # 决定与已读分开，已读不能恢复此前取消的消息。
    row = db.execute("""SELECT d.action FROM v2_action_events e
        JOIN v2_action_decisions d ON d.event_id=e.id
        WHERE e.delivery_key=? AND d.created_at<=? AND d.action!='read'
        ORDER BY d.version DESC LIMIT 1""",(key,stamp)).fetchone()
    if row is not None:
        return '已推迟，停止原通知' if row[0]=='later' else '用户已处理，停止原通知'
    return None


def decide(db, payload, stamp, owner='local'):
    event_id, version, action = payload.get('id'), payload.get('version'), payload.get('action')
    reason = payload.get('reason','')
    if not isinstance(event_id,str) or type(version) is not int or version < 0:
        raise ValueError('请提供行动编号及决策版本')
    if action not in ('read','later','skip','pending_reconcile','keep'):
        raise ValueError('不支持的行动处理方式')
    if not isinstance(reason,str) or len(reason)>240 or action=='skip' and not reason.strip():
        raise ValueError('跳过需填写原因，最多 240 字')
    due = None
    if action=='later':
        due = payload.get('remind_at')
        if not isinstance(due,str) or datetime.strptime(due,'%Y-%m-%d %H:%M:%S').isoformat(sep=' ') != due or due<=stamp:
            raise ValueError('请选择未来的提醒时间')
    lock = ' FOR UPDATE OF e' if db_backend.is_postgres_conn(db) else ''
    with db_backend.transaction(db):
        event = db.execute('SELECT e.*,m.retired_at FROM v2_action_events e '+_RULE_JOIN+' WHERE e.id=? AND e.owner=? AND e.observed_at<=?'+lock,
                           (event_id,owner,stamp)).fetchone()
        if event is None:
            raise guanshi.NotFound('行动不存在')
        current = db.execute('SELECT MAX(version) FROM v2_action_decisions WHERE event_id=?',(event_id,)).fetchone()[0]
        if version != (0 if current is None else current):
            raise ValueError('处理记录已变化，请刷新后重试')
        limits = [limit for limit in (event['valid_until'], event['retired_at']) if limit is not None]
        if limits and min(limits) <= (due or stamp):
            # 旧站内事件可补登记。已外发的回卡到期后，直接提交也只允许回看。
            if action in ('keep','later') or event['delivery_key'] or db.execute(
                'SELECT 1 FROM v2_action_snoozes WHERE event_id=? AND delivery_key IS NOT NULL LIMIT 1',
                (event_id,),
            ).fetchone():
                raise ValueError('已超过行动有效期')
        db.execute('''INSERT INTO v2_action_decisions(event_id,version,action,reason,created_at,remind_at)
                      VALUES(?,?,?,?,?,?)''', (event_id,version+1,action,reason.strip(),stamp,due))
        if action!='read':
            db.execute("""UPDATE v2_action_snoozes SET checked_at=?,reason='处理决定已变更'
                          WHERE event_id=? AND checked_at IS NULL""",(stamp,event_id))
            db.execute("""UPDATE v2_alert_logs SET status='cancelled',next_attempt_at=NULL,error_msg='处理决定已变更'
                    WHERE status IN ('queued','retry') AND dedup_key IN
                    (SELECT delivery_key FROM v2_action_snoozes WHERE event_id=?)""",(event_id,))
        if due:
            db.execute("""INSERT INTO v2_action_snoozes(event_id,version,due_at,target_hash)
                          VALUES(?,?,?,?)""",(event_id,version+1,due,_authorized_target(db,owner)))
        if action!='read' and event['delivery_key']:
            key = event['delivery_key']
            db.execute("""UPDATE v2_alert_logs SET status='cancelled',next_attempt_at=NULL,error_msg=?
                          WHERE dedup_key=? AND status IN ('queued','retry')""",
                       (delivery_block(db,key,stamp),key))
    return dict(ok=True,id=event_id,version=version+1,action=action)


def dispatch_due(db, stamp, owner):
    # 在同一事务内领取当前版本和创建唯一投递；重启只需恢复发件箱。
    pending = db.execute("""SELECT s.event_id,s.version FROM v2_action_snoozes s
        JOIN v2_action_events e ON e.id=s.event_id
        WHERE s.checked_at IS NULL AND s.due_at<=? AND e.owner=? ORDER BY s.due_at,s.event_id LIMIT 100""",
        (stamp,owner)).fetchall()
    for eid,version in pending:
        with db_backend.transaction(db):
            lock = ''
            if db_backend.is_postgres_conn(db):
                db.execute('SELECT cash FROM v2_account WHERE id=1 FOR UPDATE').fetchone()
                lock = ' FOR UPDATE OF e'
            event = db.execute("""SELECT e.*,m.retired_at,m.status AS plan_status FROM v2_action_events e """+
                _RULE_JOIN+' WHERE e.id=? AND e.owner=?'+lock,(eid,owner)).fetchone()
            task = db.execute("""SELECT target_hash FROM v2_action_snoozes WHERE event_id=? AND version=?
                        AND checked_at IS NULL""",(eid,version)).fetchone()
            if not task or not event:
                continue
            key = None
            reason = _suppression(db,event,preferences(db,owner),stamp,event['important'])
            if event['retired_at'] or event['plan_status'] in ('paused','cancelled','expired'):
                reason = '计划版本已失效'
            elif not reason and (not task[0] or task[0]!=_authorized_target(db,owner)):
                reason = '仅站内，未授权或渠道已变化'
            if not reason:
                key = _enqueue(db,event,stamp,f'later:{eid}:{version}')
                if not key:
                    reason = '未启用渠道，仅站内'
            db.execute("""UPDATE v2_action_snoozes SET delivery_key=?,checked_at=?,reason=?
                          WHERE event_id=? AND version=?""",(key,stamp,reason,eid,version))


def _next_window(db, stamp, settings):
    import workbench_v2 as w
    if not settings['enabled']:
        return None
    day = stamp[:10]
    times = sorted(s for s in (settings['morning'],settings['closing'],settings['evening']) if s is not None)
    if not times:
        return None
    if w._is_exchange_trading_day(db,day)==(True,True):
        for value in times:
            if value>stamp[11:16]:
                return f'{day} {value}'
    next_day, verified = w.resolve_trade_date_offset(db,day)
    return f'{next_day} {times[0]}' if verified else None


def read(db, query, stamp, owner='local'):
    import briefings
    cutoff = stamp
    if 'as_of' in query:
        value = query['as_of']
        if len(value)==10:
            cutoff = date.fromisoformat(value).isoformat()+' 23:59:59'
        else:
            cutoff = datetime.strptime(value, '%Y-%m-%d %H:%M:%S').isoformat(sep=' ')
        cutoff = min(stamp,cutoff)
    initialized = db_backend.has_table(db,'v2_action_events',current_schema_only=True)
    event_id = query.get('id')
    conditions = ['e.owner=?','e.observed_at<=?']
    args = [cutoff,cutoff,owner,cutoff]
    for key in ('id','kind'):
        if key in query:
            conditions.append('e.'+key+'=?')
            args.append(query[key])
    items = []
    with db_backend.read_snapshot(db):
        import personal_records
        checks = personal_records.overview(db,owner,cutoff) if initialized and not event_id else None
        settings = preferences(db,owner) if initialized else dict(DEFAULTS)
        windows = briefings.status(db,cutoff,owner) if initialized else []
        health = scheduler_health.read(db) if owner=='local' else dict(jobs=dict.fromkeys(scheduler_health.JOBS),delivery={})
        if initialized:
            reminders = ('v2_action_snoozes' if db_backend.has_table(db,'v2_action_snoozes',current_schema_only=True)
                         else "(SELECT event_id,version,reason,created_at AS checked_at,event_id AS delivery_key FROM v2_action_decisions WHERE 1=0)")
            rows = db.execute('''WITH decisions AS (
                    SELECT *, MAX(version) OVER (PARTITION BY event_id) AS last_version,
                    ROW_NUMBER() OVER (PARTITION BY event_id ORDER BY CASE WHEN action='read' THEN 1 ELSE 0 END,version DESC) AS n
                    FROM v2_action_decisions WHERE created_at<=?),
                    sent AS (SELECT DISTINCT event_id FROM '''+reminders+''' r
                             WHERE r.delivery_key IS NOT NULL AND r.checked_at<=?)
                SELECT e.*,d.action,d.version,d.last_version,d.reason AS choice_reason,d.created_at AS decision_at,d.remind_at,
                       l.status AS delivery_status,l.error_msg AS delivery_error,m.retired_at,sent.event_id AS reminded,
                       s.reason AS later_reason,s.checked_at AS later_checked,
                       sl.status AS later_status,sl.error_msg AS later_error
                       FROM v2_action_events e
                '''+_RULE_JOIN+''' LEFT JOIN decisions d ON d.event_id=e.id AND d.n=1
                LEFT JOIN v2_alert_logs l ON l.dedup_key=e.delivery_key
                LEFT JOIN sent ON sent.event_id=e.id
                LEFT JOIN '''+reminders+''' s ON s.event_id=e.id AND s.version=d.version
                LEFT JOIN v2_alert_logs sl ON sl.dedup_key=s.delivery_key
                WHERE '''+' AND '.join(conditions)+' ORDER BY e.priority,e.observed_at DESC,e.id',tuple(args))
            for row in rows:
                item = {k:row[k] for k in TABLES['v2_action_events'] if k not in ('delivery_key','owner')}
                item['decision_version'] = row['last_version'] or 0
                item['decision'] = None if row['action'] is None else dict(version=row['version'], action=row['action'],
                    reason=row['choice_reason'], created_at=row['decision_at'], remind_at=row['remind_at'])
                if item['kind']=='reconcile' and item['valid_until'] is not None and item['valid_until']>cutoff:
                    item['valid_until'] = None
                if row['retired_at'] is not None and row['retired_at'] <= cutoff:
                    item['valid_until'] = row['retired_at']
                item['expired'] = item['valid_until'] is not None and item['valid_until'] <= cutoff
                item['delivery_status'] = row['delivery_status'] if cutoff==stamp else None
                if item['expired'] and (row['delivery_key'] or row['reminded']):
                    item['receipt_only'] = True
                item['deferred'] = row['remind_at'] is not None and row['remind_at']>cutoff
                if cutoff==stamp and (row["later_status"] or row["later_reason"] or row["delivery_error"]):
                    item['reminder_status'] = row['later_status']
                    item['reminder_reason'] = row['later_reason'] or row['later_error']
                    item['delivery_error'] = row['delivery_error']
                items.append(item)
    if event_id is not None and not items:
        raise guanshi.NotFound('行动不存在')
    items.sort(key=lambda it: (it['expired'],it['deferred'],it['decision'] is not None and it['decision']['action'] in ('read','skip','keep')))
    if cutoff<stamp:
        health['jobs'] = {k: v if v is not None and v['checked_at']<=cutoff else None for k,v in health['jobs'].items()}
        health['delivery'] = {}
    patrol = health['jobs']['patrol']
    refs = []
    if event_id is not None:
        item = items[0]
        if item.get("receipt_only") and item["kind"] == "price" and cutoff == stamp:
            item["receipt_account"] = personal_records.receipt_account(db, owner, event_id, stamp)
        refs = briefings.evidence(db,event_id,cutoff,owner)
        plan = None
        if item['evidence_ref'].startswith('plan:'):
            plan = db.execute("""SELECT reason FROM v2_action_events WHERE owner=? AND kind='plan'
                               AND source_id=? AND source_version=? AND observed_at<=?""",
                              (owner,item['source_id'],item['source_version'],item['observed_at'])).fetchone()
        risk = db.execute("""SELECT reason FROM v2_action_events WHERE owner=? AND code=? AND observed_at<=?
                          AND kind IN ('risk','holding_risk','pending') ORDER BY observed_at DESC,priority,id LIMIT 1""",
                          (owner,item['code'],item['observed_at'])).fetchone()
        item['plan_reason'] = plan[0] if plan is not None else None
        item['risk_note'] = risk[0] if risk is not None else None
    return dict(checks=checks,items=items,evidence=refs,total=len(items),remaining=max(0,len(items)-3),settings=settings,as_of=cutoff,
                last_success_at=None if patrol is None else patrol['last_success_at'],health=health,windows=windows,
                next_window=_next_window(db,stamp,settings) if initialized and stamp==cutoff else None)
