"""每个用户的通知发件箱。业务事务只入队；接收未知不能当作可重试。"""
from datetime import datetime, timedelta
import hashlib
import json

import db_backend


COLUMNS = {
    'event_key': 'TEXT', 'target_hash': 'TEXT', 'attempts': 'INTEGER NOT NULL DEFAULT 0',
    'attempted_at': 'TEXT', 'lease_until': 'TEXT', 'next_attempt_at': 'TEXT', 'expires_at': 'TEXT',
    'attempt_history': 'TEXT', 'read_at': 'TEXT', 'handled_at': 'TEXT',
}
TITLES = {'action': '今日行动有更新', 'order_fill': '模拟委托有新成交', 'price_alert': '到价提醒已触及', 'cond_trigger': '模拟条件单已触发',
          'stop_warning': '持仓成本预警', 'quant_rebalance': '策略舱模拟调仓'}
BACKOFF = (1, 5, 15)


def _later(stamp, **duration):
    return (datetime.fromisoformat(stamp) + timedelta(**duration)).isoformat(sep=' ')


def _target(settings):
    encoded = json.dumps([settings['channel_type'], settings['webhook_url'], settings['secret_token']]).encode()
    return hashlib.sha256(encoded).hexdigest()


def _subscribed(settings, category):
    return settings is not None and settings['enabled'] and settings['webhook_url'] and (
        category == 'action' or settings['notify_' + category])


def enqueue(db, category, key, stamp):
    if category not in TITLES:
        raise ValueError('未定义的订阅类型')
    settings = db.execute('SELECT * FROM v2_alert_settings WHERE id=1').fetchone()
    if settings is None:
        return None
    target = _target(settings)
    event = f'v1:{category}:{key}'
    # 历史 dedup_key 仍可逐单查回；同一业务号在不同类型/目标下另分配唯一键。
    fallback_key = hashlib.sha256(f'{event}:{target}'.encode()).hexdigest()
    prior = db.execute('SELECT event_key,target_hash FROM v2_alert_logs WHERE dedup_key=?', (key,)).fetchone()
    if prior is not None:
        if prior['event_key'] is None or (prior['event_key'], prior['target_hash']) == (event, target):
            return None
        key = fallback_key
    status = 'queued' if _subscribed(settings, category) else 'unsubscribed'
    expires_at = _later(stamp, minutes=30)
    cur = db.execute('''INSERT INTO v2_alert_logs
        (dedup_key,event_key,target_hash,category,title,body,status,created_at,expires_at)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(dedup_key) DO NOTHING''',
        (key, event, target, category, TITLES[category], '请登录观市，在通知记录中核对详情。',
         status, stamp, expires_at))
    if cur.rowcount == 0 and key != fallback_key:
        # 并发写冲突时回查已占键记录：若归属不同事件或目标，回退到组合哈希键重试。
        conflict = db.execute('SELECT event_key,target_hash FROM v2_alert_logs WHERE dedup_key=?', (key,)).fetchone()
        if (
            conflict is not None
            and conflict['event_key'] is not None
            and (conflict['event_key'], conflict['target_hash']) != (event, target)
        ):
            key = fallback_key
            cur = db.execute('''INSERT INTO v2_alert_logs
                (dedup_key,event_key,target_hash,category,title,body,status,created_at,expires_at)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(dedup_key) DO NOTHING''',
                (key, event, target, category, TITLES[category], '请登录观市，在通知记录中核对详情。',
                 status, stamp, expires_at))
    return key if cur.rowcount == 1 and status == 'queued' else None


def claim(db, key, stamp):
    lock = ' FOR UPDATE' if db_backend.is_postgres_conn(db) else ''
    with db_backend.transaction(db):
        row = db.execute('SELECT * FROM v2_alert_logs WHERE dedup_key=?' + lock, (key,)).fetchone()
        if row is None or row['status'] not in ('queued', 'retry'):
            return None
        if row['next_attempt_at'] is not None and row['next_attempt_at'] > stamp:
            return None
        settings = db.execute('SELECT * FROM v2_alert_settings WHERE id=1').fetchone()
        import action_center
        reason = action_center.delivery_block(db,key,stamp)
        status = 'sending'
        if row['expires_at'] <= stamp:
            status = 'expired'
        elif reason:
            status = 'cancelled'
        elif not _subscribed(settings, row['category']) or _target(settings) != row['target_hash']:
            status = 'cancelled'
        elif row['category'] == 'price_alert':
            rule_id = int(row['event_key'].rsplit(':', 1)[1])
            if db.execute("SELECT 1 FROM v2_price_alerts WHERE id=? AND status='triggered'", (rule_id,)).fetchone() is None:
                status = 'cancelled'
        if status != 'sending':
            db.execute("UPDATE v2_alert_logs SET status=?, next_attempt_at=NULL,error_msg=? WHERE id=?",
                       (status, reason or ('通知过期' if status=='expired' else '订阅或目标已变化'), row['id']))
            return None
        attempt = row['attempts'] + 1
        lease = _later(stamp, seconds=30)
        history = json.loads(row['attempt_history']) if row['attempt_history'] is not None else []
        history.append(dict(attempt=attempt, started_at=stamp, lease_until=lease))
        db.execute("""UPDATE v2_alert_logs SET status='sending', attempts=?, attempted_at=?, lease_until=?,
                      next_attempt_at=NULL, attempt_history=? WHERE id=?""",
                   (attempt, stamp, lease, json.dumps(history), row['id']))
        return dict(row), settings, history


def finish(db, row, history, status, error, stamp):
    attempt = history[-1]['attempt']
    retry_at = None
    if status == 'retry':
        if row['dedup_key'].startswith('later:'):
            status = 'failed'
        elif attempt > len(BACKOFF):
            status = 'failed'
        else:
            next_try = _later(stamp, minutes=BACKOFF[attempt - 1])
            if next_try >= row['expires_at']:
                status = 'expired'
            else:
                retry_at = next_try
    with db_backend.transaction(db):
        if retry_at:
            import action_center
            reason = action_center.delivery_block(db,row['dedup_key'],stamp)
            if reason:
                status, error, retry_at = 'cancelled', reason, None
        history[-1].update(finished_at=stamp, status=status, error=error, next_attempt_at=retry_at)
        cur = db.execute("""UPDATE v2_alert_logs SET status=?, error_msg=?, next_attempt_at=?,
                        lease_until=NULL, attempt_history=? WHERE id=? AND attempts=? AND status='sending' AND lease_until>?""",
                         (status, error, retry_at, json.dumps(history), row['id'], attempt, stamp))
    return cur.rowcount == 1 and status == 'accepted'


def due(db, stamp):
    # 未知回执不可自动重发。旧版 sending 无租约，重启后同样转为未知。
    with db_backend.transaction(db):
        db.execute("""UPDATE v2_alert_logs SET status='unknown', error_msg='未取得渠道回执，请人工核对', lease_until=NULL
                      WHERE status='sending' AND (lease_until IS NULL OR lease_until<=?)""", (stamp,))
        # 先收口已过期的待发/重试任务，防止过期积压占满 LIMIT 100 导致队尾新通知饿死。
        db.execute("""UPDATE v2_alert_logs SET status='expired', next_attempt_at=NULL, error_msg='通知过期'
                      WHERE status IN ('queued', 'retry') AND expires_at IS NOT NULL AND expires_at<=?""", (stamp,))
        return [r[0] for r in db.execute("""SELECT dedup_key FROM v2_alert_logs
                WHERE (expires_at IS NULL OR expires_at>?)
                  AND (status='queued' OR (status='retry' AND next_attempt_at<=?))
                ORDER BY id LIMIT 100""", (stamp, stamp))]
