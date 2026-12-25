"""在策略舱行锁和调用方事务内，按冻结权重与目标日未复权开盘证据撮合。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
import math

import db_backend
import market_feed
from quant_auto import SAFE_HAVEN_ETF, _funded_buy, _round_buy_qty
import workbench_v2 as w


# 仅当前策略池中明确可当日回转的国债、黄金 ETF；不对所有基金放宽 T+1。
SAME_DAY_ETFS = {SAFE_HAVEN_ETF, 'sh.518880'}


def _observation(code: str, quote: dict, stamp: str) -> dict | None:
    """行情可以事后取得，但时点必须可追溯；不读取该日收盘、最高、最低或累计量。"""
    day = stamp[:10]
    if quote.get('trade_date') != day or not quote.get('source') or quote.get('out_of_order'):
        return None
    when = quote.get('quote_at')
    try:
        datetime.strptime(when, '%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError):
        return None
    if not day + ' 09:30:00' <= when <= stamp:
        return None
    fetched = quote.get('fetched_at')
    if fetched is not None and not when <= fetched <= stamp:
        return None
    # 旧版行情桩直接给出交易状态；若来源已明确开盘状态未知，不得用盘中状态补齐。
    tradable = quote['open_tradable'] if 'open_tradable' in quote else quote.get('tradable')
    px = quote.get('open')
    if type(tradable) is not bool or px is None or not math.isfinite(px) or px <= 0:
        return None
    if round(px, w._price_decimals(code)) != px:
        return None
    down, up = quote.get('limit_down'), quote.get('limit_up')
    if any(limit is not None and (not math.isfinite(limit) or limit <= 0) for limit in (down, up)):
        return None
    if down is None or up is None:
        prev = quote.get('prev_close')
        if prev is not None and 'is_st' in quote:
            lo, hi = market_feed.calc_price_limits(code, prev, is_st=quote['is_st'], day=day)
            if down is None:
                down = lo
            if up is None:
                up = hi
    return dict(open=px, trade_date=day, quote_at=when, fetched_at=fetched, source=quote['source'],
                open_tradable=tradable, limit_down=down, limit_up=up)


def _decide(db, signal, evidence, status, reason, *, order_id=None, budget=None):
    if status == 'pending' and signal['decision'] == reason:
        return
    evidence.update(status=status, decision=reason, budget_fen=budget)
    result = db.execute("""UPDATE v2_quant_signals SET status=?, decision=?, order_id=?, budget_fen=?,
                           evidence_json=?, processed_at=? WHERE id=? AND bot_id=? AND status='pending'""",
                        (status, reason, order_id, budget, json.dumps(evidence, ensure_ascii=False, allow_nan=False),
                         evidence['observed_at'], signal['id'], signal['bot_id']))
    if result.rowcount != 1:
        raise RuntimeError('策略信号状态已变，撤销本次模拟撮合')


def _record_fill(db, bot, signal, evidence, qty, amount, fee, pnl, budget):
    day, stamp = signal['target_date'], evidence['observed_at']
    label = '事后模拟撮合' if stamp > day + ' 09:30:00' else '开盘模拟撮合'
    reason = f"{label} · {signal['reason']}"[:180]
    sql = '''INSERT INTO v2_quant_orders(bot_id, trade_date, signal_date, code, name, side, quantity,
             exec_price, amount, fee, status, realized_pnl, reason, created_at)
             VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', ?, ?, ?)'''
    pg = db_backend.is_postgres_conn(db)
    cur = db.execute(sql + (' RETURNING id' if pg else ''), (
        bot['id'], day, signal['signal_date'], signal['code'], signal['name'], signal['side'], qty,
        evidence['open'], amount / 100, fee / 100, None if pnl is None else pnl / 100, reason, stamp))
    order_id = cur.fetchone()[0] if pg else cur.lastrowid
    delta = (amount if signal['side'] == 'sell' else -amount) - fee
    evidence["fee_version"] = w.FEE_VERSION if day >= w.FEE_V2_START else "legacy-v1"
    evidence.update(quantity=qty, amount_fen=amount, fee_fen=fee, net_cash_fen=delta, realized_pnl_fen=pnl,
                    cash_after_fen=evidence['cash_before_fen'] + delta)
    bot['cash'] = evidence['cash_after_fen'] / 100
    bot['total_trades'] += 1
    _decide(db, signal, evidence, 'filled', reason, order_id=order_id, budget=budget)


def _buy(db, bot, positions, signal, evidence, equity):
    params = json.loads(signal['params_json'])
    code, px = signal['code'], evidence['open']
    safe = bot['strategy_id'] == 'etf_rotation' and code == SAFE_HAVEN_ETF
    existing = positions.get(code)
    occupied = sum(1 for c in positions if c != SAFE_HAVEN_ETF) if bot['strategy_id'] == 'etf_rotation' else len(positions)
    if existing is None and not safe and occupied >= params['max_positions']:
        return _decide(db, signal, evidence, 'rejected', '持仓席位已满')
    if existing is not None and not safe:
        return _decide(db, signal, evidence, 'rejected', '已有持仓，不重复建仓')
    cap = 1 if safe else Decimal(str(params['single_cap_pct'])) / 100
    weight = Decimal(str(signal['weight']))
    cash = evidence['cash_before_fen']
    allocated = round(px * existing['quantity'] * 100) if existing is not None else 0
    gap = max(0, int(equity * min(cap, weight)) - allocated)
    if existing is not None and gap * 100 <= equity * 8:
        return _decide(db, signal, evidence, 'rejected', '开盘偏离目标仓位不超过 8%，不补仓', budget=gap)
    price_mills = round(px * 1000)
    if signal['target_date'] >= w.FEE_V2_START:
        budget = min(gap, cash)
        qty, amount, fee = _funded_buy(code, price_mills, gap, cash, signal['target_date'])
    else:
        budget = min(gap, cash * 996 // 1000)
        # 预算、价格均换成厘后整除，避免浮点数整除恰好少一手。
        def size(fen):
            shares = _round_buy_qty(code, fen * 10, price_mills)
            gross = shares * price_mills // 10
            return shares, gross, round(w.ledger_fee(code, 'buy', gross / 100, signal['target_date']) * 100)

        qty, amount, fee = size(budget)
        if amount + fee > cash:
            # 与组合回测一致：最低佣金超过预留现金时，扣除本笔费用并另留 10 元后重算。
            budget = max(0, cash - fee - 1000)
            qty, amount, fee = size(budget)
    if not qty or amount + fee > cash:
        return _decide(db, signal, evidence, 'rejected', '开盘预算不足以支付整手及费用', budget=budget)
    day = signal['target_date']
    if existing is None:
        stop = round(px * (1 - params['stop_loss_pct'] / 100), w._price_decimals(code))
        avg = (amount + fee) / 100 / qty
        db.execute('''INSERT INTO v2_quant_positions(bot_id,code,name,quantity,avg_cost,opened_date,last_buy_date,
                      highest_price,stop_price,entry_reason) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                   (bot['id'], code, signal['name'], qty, avg, day, day, px, stop, signal['reason']))
        positions[code] = dict(bot_id=bot['id'], code=code, name=signal['name'], quantity=qty, avg_cost=avg,
                               opened_date=day, last_buy_date=day, highest_price=px, stop_price=stop,
                               entry_reason=signal['reason'])
    else:
        total = existing['quantity'] + qty
        cost = round(existing['avg_cost'] * existing['quantity'] * 100) + amount + fee
        existing.update(quantity=total, avg_cost=cost / 100 / total, last_buy_date=day,
                        highest_price=max(existing['highest_price'], px))
        db.execute('''UPDATE v2_quant_positions SET quantity=?, avg_cost=?, last_buy_date=?, highest_price=?
                      WHERE bot_id=? AND code=?''',
                   (total, existing['avg_cost'], day, existing['highest_price'], bot['id'], code))
    _record_fill(db, bot, signal, evidence, qty, amount, fee, None, budget)


def _sell(db, bot, positions, signal, evidence, equity):
    code, px = signal['code'], evidence['open']
    pos = positions.get(code)
    if pos is None:
        return _decide(db, signal, evidence, 'rejected', '已无可卖持仓')
    if pos['last_buy_date'] >= signal['target_date'] and code not in SAME_DAY_ETFS:
        return _decide(db, signal, evidence, 'rejected', 'T+1 锁仓，开盘无可卖份额')
    qty = pos['quantity']
    budget = round(px * qty * 100)
    if signal['weight'] > 0:
        budget = max(0, budget - int(equity * Decimal(str(signal['weight']))))
        qty = _round_buy_qty(code, budget * 10, round(px * 1000))
        if budget * 100 <= equity * 8 or not qty:
            return _decide(db, signal, evidence, 'rejected', '无需减仓或不足一手', budget=budget)
    amount = round(px * qty * 100)
    fee = round(w.ledger_fee(code, 'sell', amount / 100, signal['target_date']) * 100)
    cost = round(pos['avg_cost'] * pos['quantity'] * 100)
    allocated = w._prorate_cents(cost, qty, pos['quantity'])
    pnl = amount - fee - allocated
    bot['realized_pnl'] = (round(bot['realized_pnl'] * 100) + pnl) / 100
    bot['closed_trades'] += 1
    bot['win_trades'] += int(pnl > 0)
    if qty == pos['quantity']:
        db.execute('DELETE FROM v2_quant_positions WHERE bot_id=? AND code=?', (bot['id'], code))
        del positions[code]
    else:
        pos['quantity'] -= qty
        pos['avg_cost'] = (cost - allocated) / 100 / pos['quantity']
        db.execute('UPDATE v2_quant_positions SET quantity=?, avg_cost=? WHERE bot_id=? AND code=?',
                   (pos['quantity'], pos['avg_cost'], bot['id'], code))
    evidence['cost_fen'] = allocated
    _record_fill(db, bot, signal, evidence, qty, amount, fee, pnl, budget)


def execute(db, bot, positions, signals, quotes, actions, *, stamp):
    """按卖出优先与冻结序号撮合。调用方在同一事务保存余额与通知，日终另行估值。"""
    day = stamp[:10]
    if stamp[11:] < '09:30:00' or not signals:
        return bot
    bot['cash'] = w.apply_quant_bot_corporate_actions_locked(
        db, bot['id'], positions, bot['cash'], day, actions_by_code=actions, stamp=stamp)
    opening = {code: _observation(code, q, stamp) for code, q in quotes.items()}
    blocked = False
    for signal in sorted(signals, key=lambda s: (s['side'] == 'buy', s['seq'])):
        target, code = signal['target_date'], signal['code']
        evidence = dict(observed_at=stamp, cash_before_fen=round(bot['cash'] * 100))
        if target is None:
            _decide(db, signal, evidence, 'pending', '等待交易所日历确认')
            blocked = True
            continue
        if target > day:
            continue
        if target < day or target <= signal['signal_date'] or signal['available_at'] >= target + ' 09:30:00':
            _decide(db, signal, evidence, 'expired', '错过可执行开盘，不追单')
            continue
        if signal['available_at'] < signal['signal_date'] + ' 15:00:00':
            _decide(db, signal, evidence, 'rejected', '信号形成时间早于信号日收盘')
            continue
        observation = opening.get(code)
        if observation is None:
            _decide(db, signal, evidence, 'pending', '缺少目标交易日可核验的开盘证据')
            blocked = True
            continue
        evidence.update(observation)
        if not observation['open_tradable']:
            _decide(db, signal, evidence, 'rejected', '停牌或不可交易')
            continue
        buy = signal['side'] == 'buy'
        limit = observation['limit_up' if buy else 'limit_down']
        if limit is None:
            _decide(db, signal, evidence, 'pending', '缺少涨跌停价依据')
            blocked = True
            continue
        if (buy and observation['open'] >= limit) or (not buy and observation['open'] <= limit):
            _decide(db, signal, evidence, 'rejected', '开盘涨停无法买入' if buy else '开盘跌停无法卖出')
            continue
        if any(c not in actions and not market_feed.is_etf_code(c) for c in [code, *positions]):
            _decide(db, signal, evidence, 'pending', '持仓或标的权益待核验')
            blocked = True
            continue
        if any(opening.get(c) is None for c in positions):
            _decide(db, signal, evidence, 'pending', '缺少组合持仓开盘价，无法核算预算')
            blocked = True
            continue
        # 后序订单不能抢先使用前序订单的现金或仓位。停牌、封板等独立结论仍可确认。
        if blocked:
            _decide(db, signal, evidence, 'pending', '等待前序开盘信号核验后核算预算')
            continue
        equity = evidence['cash_before_fen'] + sum(round(opening[c]['open'] * p['quantity'] * 100)
                                                  for c, p in positions.items())
        if buy:
            _buy(db, bot, positions, signal, evidence, equity)
        else:
            _sell(db, bot, positions, signal, evidence, equity)
    return bot
