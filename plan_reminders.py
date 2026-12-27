"""用户勾选的到价规则独立于复盘结论、普通盯盘提醒和模拟委托。"""
from __future__ import annotations

import math

import db_backend
import market_feed


TABLES = {
    'v2_plan_reminders': ('plan_id', 'version', 'owner', 'code', 'direction', 'target_date', 'trigger_price',
                          'stop_price', 'notify_on_hit', 'created_at', 'valid_until', 'retired_at', 'status',
                          'observed_at', 'source_at', 'event_id'),
    'v2_price_alert_owners': ('alert_id', 'owner'),
}
KEYS = {'v2_plan_reminders': 'plan_id, version', 'v2_price_alert_owners': 'alert_id'}


def ddl(p: str) -> tuple[str, ...]:
    # 保留已删除计划的版本和到价证据，不做级联删除。
    return (
        f'''CREATE TABLE IF NOT EXISTS {p}v2_plan_reminders(
            plan_id BIGINT NOT NULL, version INTEGER NOT NULL, owner TEXT NOT NULL, code TEXT NOT NULL,
            direction TEXT NOT NULL, target_date TEXT NOT NULL, trigger_price DOUBLE PRECISION,
            stop_price DOUBLE PRECISION, notify_on_hit INTEGER NOT NULL CHECK(notify_on_hit IN (0,1)),
            created_at TEXT NOT NULL, valid_until TEXT NOT NULL, retired_at TEXT, status TEXT NOT NULL,
            observed_at TEXT, source_at TEXT, event_id TEXT, PRIMARY KEY(plan_id, version))''',
        f'''CREATE INDEX IF NOT EXISTS idx_plan_reminders_due ON {p}v2_plan_reminders(target_date,status)
            WHERE retired_at IS NULL''',
        f'''CREATE TABLE IF NOT EXISTS {p}v2_price_alert_owners(alert_id BIGINT PRIMARY KEY, owner TEXT NOT NULL)''',
    )


def _insert(db, plan, owner, version, stamp, enabled, status, reason):
    import action_center
    end = plan['target_date'] + ' 15:00:00'
    if end < stamp and status != 'cancelled':
        status = 'expired'
    db.execute('''INSERT INTO v2_plan_reminders(plan_id,version,owner,code,direction,target_date,trigger_price,
                  stop_price,notify_on_hit,created_at,valid_until,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
               (plan['id'], version, owner, plan['code'], plan['direction'], plan['target_date'], plan['trigger_price'],
                plan['stop_price'], int(enabled), stamp, end, status))
    hint = f"目标价 {plan['trigger_price']:g} 元 · " if plan['trigger_price'] is not None else ''
    action_center.emit(db, 'plan', str(plan['id']), version, observed_at=stamp, source_at=stamp, code=plan['code'],
                       valid_until=end, owner=owner, priority=2, evidence_ref=f"plan:{plan['id']}:{version}",
                       reason=f"{plan['target_date']} · {hint}{reason}")
    return dict(plan_id=plan['id'], plan_version=version, notify_on_hit=enabled, rule_status=status)


def attach(db, plan_id, enabled, owner):
    plan = db.execute('SELECT * FROM v2_trade_plans WHERE id=?', (plan_id,)).fetchone()
    if enabled and (plan['trigger_price'] is None or plan['trigger_price'] <= 0):
        raise ValueError('请为到价提醒填写有效的目标价')
    return _insert(db, plan, owner, 1, plan['created_at'], enabled, 'active' if enabled else 'disabled', plan['rationale'])


def summary(db, plan_ids: list[int], as_of: str | None) -> dict[int, dict]:
    if not plan_ids:
        return {}
    placeholders = ','.join('?' for _ in plan_ids)
    where = 'retired_at IS NULL' if as_of is None else 'created_at <= ? AND (retired_at IS NULL OR retired_at > ?)'
    args = plan_ids if as_of is None else [*plan_ids, as_of, as_of]
    result = {}
    for row in db.execute(
        f'SELECT * FROM v2_plan_reminders WHERE plan_id IN ({placeholders}) AND {where} ORDER BY version ASC',
        args,
    ):
        status = row['status']
        if as_of is not None and row['observed_at'] is not None and row['observed_at'] > as_of:
            status = 'active'
        result[row['plan_id']] = dict(plan_version=row['version'], notify_on_hit=bool(row['notify_on_hit']),
                                      rule_status=status, trigger_price=row['trigger_price'], stop_price=row['stop_price'],
                                      owner=row['owner'], created_at=row['created_at'])
    return result


def owners(db, plan_ids: list[int]) -> dict[int, str]:
    """查询计划在 v2_plan_reminders 中的真实归属（不限版本或时点），供历史回看严格隔离跨用户计划。"""
    if not plan_ids:
        return {}
    placeholders = ','.join('?' for _ in plan_ids)
    return {
        int(row['plan_id']): str(row['owner'])
        for row in db.execute(
            f'SELECT plan_id, owner FROM v2_plan_reminders WHERE plan_id IN ({placeholders}) ORDER BY version ASC',
            plan_ids,
        )
    }


def _current(db, plan_id):
    lock = ' FOR UPDATE' if db_backend.is_postgres_conn(db) else ''
    return db.execute(f'SELECT * FROM v2_plan_reminders WHERE plan_id=? AND retired_at IS NULL{lock}',
                      (plan_id,)).fetchone()


def _revoke_delivery(db, event_id):
    if event_id is not None:
        db.execute("""UPDATE v2_alert_logs SET status='cancelled',next_attempt_at=NULL,error_msg='计划版本已失效'
                      WHERE dedup_key=(SELECT delivery_key FROM v2_action_events WHERE id=?)
                      AND status IN ('queued','retry')""", (event_id,))


def _retire(db, row, stamp):
    db.execute('UPDATE v2_plan_reminders SET retired_at=? WHERE plan_id=? AND version=?',
               (stamp, row['plan_id'], row['version']))
    _revoke_delivery(db, row['event_id'])


def adjusted(db, plan_id, stamp):
    prior = _current(db, plan_id)
    if prior is None or prior['status'] in ('cancelled', 'expired'):
        return
    _retire(db, prior, stamp)
    plan = db.execute('SELECT * FROM v2_trade_plans WHERE id=?', (plan_id,)).fetchone()
    status = 'active' if prior['status'] == 'triggered' else prior['status']
    _insert(db, plan, prior['owner'], prior['version'] + 1, stamp, bool(prior['notify_on_hit']),
            status, '除权后重新核定计划价')


def remove(db, plan_id, owner, stamp):
    lock = ' FOR UPDATE' if db_backend.is_postgres_conn(db) else ''
    db.execute(f'SELECT id FROM v2_trade_plans WHERE id=?{lock}', (plan_id,)).fetchone()
    row = _current(db, plan_id)
    if row is not None:
        if row['owner'] != owner:
            raise ValueError('计划不存在')
        _retire(db, row, stamp)


def change(db, payload, *, feed, owner='local'):
    import workbench_v2 as w
    plan_id, action = payload.get('plan_id'), payload.get('action')
    if type(plan_id) is not int or not 0 < plan_id < 2**63 or action not in ('reprice', 'pause', 'resume', 'cancel'):
        raise ValueError('请指定计划编号及改价、暂停、恢复或取消操作')
    w.ensure_v2_schema(db, feed=feed)
    stamp = w._now_iso(feed)
    lock = ' FOR UPDATE' if db_backend.is_postgres_conn(db) else ''
    with db_backend.transaction(db):
        plan = db.execute(f'SELECT * FROM v2_trade_plans WHERE id=?{lock}', (plan_id,)).fetchone()
        row = _current(db, plan_id)
        if plan is None or row is None or row['owner'] != owner:
            raise ValueError('计划不存在或为旧版只读记录')
        if row['valid_until'] < stamp or row['status'] == 'cancelled':
            raise ValueError('计划已失效')
        if 'plan_version' in payload and payload['plan_version'] != row['version']:
            raise ValueError('计划版本已更新，请重新查看')
        enabled = bool(row['notify_on_hit'])
        if action == 'reprice':
            price = payload.get('trigger_price')
            if type(price) not in (int, float) or not math.isfinite(price) or not 0 < price <= 1_000_000:
                raise ValueError('目标价必须为正数且不超过 100 万元')
            price = round(price, w._price_decimals(plan['code']))
            if price <= 0 or (plan['stop_price'] is not None and plan['direction'] in ('buy_dip', 'buy_breakout', 'take_profit')
                              and price <= plan['stop_price']):
                raise ValueError('请核对目标价和止损价')
            db.execute("UPDATE v2_trade_plans SET trigger_price=?,outcome_status='pending',outcome_note='' WHERE id=?",
                       (price, plan_id))
            plan = dict(plan, trigger_price=price)
            status = 'paused' if row['status'] == 'paused' else 'active' if enabled else 'disabled'
            reason = '已更新目标价'
        elif action == 'cancel':
            enabled, status, reason = False, 'cancelled', '已取消计划提醒'
        elif action == 'pause':
            if not enabled or row['status'] == 'paused':
                raise ValueError('提醒未在运行')
            status, reason = 'paused', '已暂停到价提醒'
        else:
            if row['status'] not in ('paused', 'disabled') or plan['trigger_price'] is None:
                raise ValueError('只有已暂停或未启用且有目标价的计划可启用')
            enabled, status, reason = True, 'active', '已启用到价提醒'
        _retire(db, row, stamp)
        return dict(ok=True, **_insert(db, plan, owner, row['version'] + 1, stamp, enabled, status, reason))


def _condition(rule, low, high):
    price = rule['trigger_price']
    stop = rule['stop_price']
    below = rule['direction'] in ('buy_dip', 'stop_loss')
    hit = low <= price if below else high >= price
    stopped = stop is not None and low <= stop
    if stopped and hit and low <= price <= high:
        return f'同时覆盖目标 {price:g} 元与止损 {stop:g} 元，先后未知'
    if stopped:
        return f'触及止损参考价 {stop:g} 元'
    if hit:
        return f'触及目标价 {price:g} 元'
    return None


def _daily_range(feed, code, day, quote):
    if (quote is not None and quote.get('trade_date') == day and quote.get('quote_at') == day + ' 15:00:00'
            and quote.get('tradable') and quote.get('low') is not None and quote.get('high') is not None
            and 0 < quote['low'] <= quote['high']):
        return quote['low'], quote['high'], quote['quote_at']
    try:
        bars = feed.stock_raw_day_bars(code, limit=5)
    except market_feed.MarketDataError:
        return None
    for bar in bars:
        if (bar.get('date') == day and bar.get('price_basis') == 'raw'
                and bar.get('low') is not None and bar.get('high') is not None and 0 < bar['low'] <= bar['high']):
            return bar['low'], bar['high'], day
    return None


def evaluate(db, quotes, verified, actions, *, stamp, intraday, opened, feed):
    """交易时段只用新鲜现价；日高低仅能证明全日区间，不能倒推触达时分。"""
    import action_center
    day = stamp[:10]
    closing = stamp[11:] > '15:00:00'
    if not opened or not (intraday or closing):
        return []
    due = "FROM v2_plan_reminders WHERE retired_at IS NULL AND status='active' AND target_date<=?"
    targets = db.execute('SELECT DISTINCT code,target_date ' + due, (day,)).fetchall()
    if not targets:
        return []
    # 日线查询不占用账户锁；同一证券的多份计划共享一次取证。
    ranges = {code: _daily_range(feed, code, day, quotes.get(code)) for code, target in targets
              if closing and target == day and (market_feed.is_etf_code(code) or code in actions)}
    deliveries = []
    lock = ' FOR UPDATE' if db_backend.is_postgres_conn(db) else ''
    with db_backend.transaction(db):
        if lock:
            # 与除权和投递额度检查保持相同锁顺序。
            db.execute('SELECT cash FROM v2_account WHERE id=1 FOR UPDATE').fetchone()
        rows = db.execute(f'SELECT * {due} ORDER BY plan_id{lock}', (day,)).fetchall()
        for row in rows:
            code = row['code']
            status = 'expired'
            reason = None
            source_at = None
            if row['target_date'] == day and intraday:
                quote = verified.get(code)
                if quote is None or quote['quote_at'] < row['created_at']:
                    continue
                price = quote['price']
                condition = _condition(row, price, price)
                if condition is None:
                    continue
                source_at = quote['quote_at']
                reason = f'报价 {price:g} 元，{condition}；提醒不代表成交'
                status = 'triggered'
            elif row['target_date'] == day:
                interval = ranges.get(code)
                if interval is None:
                    status, reason = 'pending', '收盘行情或权益资料不足，盘中未确认，待核验'
                else:
                    low, high, source_at = interval
                    condition = _condition(row, low, high)
                    if condition is not None:
                        if row['created_at'] > day + ' 09:30:00':
                            status, reason = 'pending', '日内区间覆盖目标价，但触及与规则生效先后未知，盘中未确认'
                        else:
                            status = 'retrospective'
                            reason = f'日线显示曾触及，盘中未确认（{low:g}–{high:g} 元，{condition}）'
            event_id = None
            if reason is not None:
                event_id = action_center.emit(db, 'pending' if status == 'pending' else 'price',
                    str(row['plan_id']), row['version'], owner=row['owner'], code=code,
                    observed_at=stamp, source_at=source_at, valid_until=row['valid_until'], priority=1,
                    quality='verified' if status == 'triggered' else status, reason=reason,
                    evidence_ref=f"plan:{row['plan_id']}:{row['version']}")
                if status == 'triggered':
                    key = action_center.queue_external(db, event_id, stamp, important=True)
                    deliveries.append(key)
            db.execute('''UPDATE v2_plan_reminders SET status=?,observed_at=?,source_at=?,event_id=?
                          WHERE plan_id=? AND version=?''',
                       (status, stamp, source_at, event_id, row['plan_id'], row['version']))
    return deliveries
