"""沪深300周名单历史研究；账户、前瞻证据和模型采纳均由独立模块管理。"""
from __future__ import annotations

from collections import deque
from datetime import date
from itertools import groupby
from math import floor, fsum, isfinite, sqrt
from operator import itemgetter

from live_ledger import FEE_BPS, _fee_cents, _min_buy_lot, _size_buy, _to_cents, open_trade_block

INITIAL = 100_000.0
ETF = 'sh.510300'
RULE_VERSION = 'weekly-horizon-3'
RULES = {
    'momentum': '按过去本期限的后复权收盘涨幅降序取前三，同分时按股票代码。',
    'candidate': {
        5: '5日涨幅减去近5次日收益的总体标准差，衡量短线涨势与日收益波动。',
        20: '20日涨幅减去同期最大收盘回撤，优先选择涨势较平稳的股票。',
        120: '过去120日至20日前的涨幅减去该100日最大收盘回撤，跳过最近一个月。',
    },
}
ASSUMPTIONS = (
    '收盘用当时可见的最近一期历史周名单排名。每个席位用期初现金的25%，最多三只，同等十万元起步（主板/创业板按100股整手，科创板200股起按1股递增）。'
    '下一交易日开盘按冻结股数尝试成交，采用日线开盘价保守模拟（依据停牌状态、日成交量非零、个股 ST 状态及按板块和生效日计算的涨跌停价，含 2026-07-06 起主板 ST 10% 新规；不读取日内最高或最低价），'
    '不足最低股数、触及涨停价或调出名单时留现。持满所选交易日后下一可卖开盘退出，停牌或触及跌停价时顺延。'
    '基准在相同起点把75%初始资金按整手买入沪深300ETF（510300），其余留现，持续持有。'
    '510300是上交所基金。股票 isST 过滤用于个股；ETF开盘以供应商交易状态、日成交量非零、有效前收盘与 ±10% 涨跌停价（0.001 元最小价位）核验。'
    '两端统一按实际日线报价、单边10基点费用，末日按收盘估值，持仓不虚拟清仓。'
    '个股和 ETF 均用 BaoStock 涨跌幅后复权代理跨权息表现。它假设除权前卖出、按除权参考价买回，'
    '实际分红入账、税费与配股缴款会产生差异。复权假设中的换手不另计模拟费用。'
    '日线不能单独拆分集合竞价成交量、涨跌停排队先后和滑点。历史数据回放，真实前瞻期为0。'
)


def _positive(value):
    return value is not None and isfinite(value) and value > 0.0


def _usable(bar):
    if bar is None:
        return False
    c = bar['close']
    ac = bar['adjusted_close']
    baf = bar['back_adjust_factor']
    op = bar['open']
    return (
        c is not None and c > 0.0 and isfinite(c)
        and ac is not None and ac > 0.0 and isfinite(ac)
        and baf is not None and baf > 0.0 and isfinite(baf)
        and op is not None and op > 0.0 and isfinite(op)
    )


def _drawdown(values):
    peak = values[0]
    worst = 0.0
    for value in values:
        if value > peak:
            peak = value
        else:
            dd = 1.0 - value / peak
            if dd > worst:
                worst = dd
    return worst


def _pstdev5(p0: float, p1: float, p2: float, p3: float, p4: float, p5: float) -> float:
    """5日次日收益高精度总体标准差计算（fsum 精确累加 + 等值短路防浮点残差）。"""
    r0 = p1 / p0 - 1.0
    r1 = p2 / p1 - 1.0
    r2 = p3 / p2 - 1.0
    r3 = p4 / p3 - 1.0
    r4 = p5 / p4 - 1.0
    if r0 == r1 == r2 == r3 == r4:
        return 0.0
    m = fsum((r0, r1, r2, r3, r4)) / 5.0
    d0 = r0 - m
    d1 = r1 - m
    d2 = r2 - m
    d3 = r3 - m
    d4 = r4 - m
    return sqrt(fsum((d0 * d0, d1 * d1, d2 * d2, d3 * d3, d4 * d4)) / 5.0)


class _History:
    def __init__(self):
        # 每个槽位保存 [prices_list, amounts_deque20, turnovers_deque20, last_seen_idx]，超过 256 项摊还 O(1) 截断。
        self._slots = {}
        self.index = -1
        self.date = None

    def append_day(self, day, bars):
        self.index += 1
        idx = self.index
        prev_idx = idx - 1
        self.date = day
        slots = self._slots
        for b in bars:
            ac = b['adjusted_close']
            if ac is None or ac <= 0.0 or not isfinite(ac):
                continue
            code = b['code']
            slot = slots.get(code)
            if slot is None or slot[3] != prev_idx:
                p_list = [ac]
                a_dq = deque(maxlen=20)
                t_dq = deque(maxlen=20)
                slot = [p_list, a_dq, t_dq, idx]
                slots[code] = slot
            else:
                p_list = slot[0]
                p_list.append(ac)
                if len(p_list) > 256:
                    del p_list[:-121]
                a_dq = slot[1]
                t_dq = slot[2]
                slot[3] = idx
            if b['tradable'] and b['volume'] > 0:
                amt = b.get('amount')
                turn = b.get('turnover')
                a_dq.append(amt if (amt is not None and amt > 0.0 and isfinite(amt)) else None)
                t_dq.append(turn if (turn is not None and turn > 0.0 and isfinite(turn)) else None)
            else:
                a_dq.append(None)
                t_dq.append(None)

    def rank(self, session, horizon):
        mom_rows = []
        cand_rows = []
        excl_halt = 0
        excl_quote = 0
        excl_hist = 0
        idx = self.index
        same_date = self.date == session['date']
        slots = self._slots
        need_len = horizon + 1

        for bar in session['stocks']:
            if bar['is_st'] or not bar['tradable'] or bar['volume'] <= 0:
                excl_halt += 1
                continue
            if not _usable(bar):
                excl_quote += 1
                continue
            code = bar['code']
            slot = slots.get(code)
            if not same_date or slot is None or slot[3] != idx or len(slot[0]) < need_len:
                excl_hist += 1
                continue
            p_all = slot[0]
            p_end = p_all[-1]
            p_base = p_all[-need_len]
            momentum = p_end / p_base - 1.0
            name = bar['name']
            mom_rows.append({
                'code': code,
                'name': name,
                'score': momentum,
                'factors': {'momentum': momentum},
                'reason': f'{horizon}日后复权涨幅 {momentum:+.2%}',
            })
            if horizon == 5:
                vol = _pstdev5(p_all[-6], p_all[-5], p_all[-4], p_all[-3], p_all[-2], p_end)
                cand_rows.append({
                    'code': code,
                    'name': name,
                    'score': momentum - vol,
                    'factors': {'momentum': momentum, 'daily_volatility': vol},
                    'reason': f'5日涨幅 {momentum:+.2%}，日收益波动 {vol:.2%}',
                })
            elif horizon == 20:
                dd = _drawdown(p_all[-21:])
                cand_rows.append({
                    'code': code,
                    'name': name,
                    'score': momentum - dd,
                    'factors': {'momentum': momentum, 'max_drawdown': dd},
                    'reason': f'20日涨幅 {momentum:+.2%}，区间收盘最大回撤 {dd:.2%}',
                })
            else:
                window = p_all[-121:-20]
                trend = window[-1] / window[0] - 1.0
                dd = _drawdown(window)
                cand_rows.append({
                    'code': code,
                    'name': name,
                    'score': trend - dd,
                    'factors': {'momentum': trend, 'max_drawdown': dd},
                    'reason': f'120日前至20日前涨幅 {trend:+.2%}，区间收盘最大回撤 {dd:.2%}',
                })

        excluded = {}
        if excl_halt:
            excluded['风险警示、停牌或无成交量'] = excl_halt
        if excl_quote:
            excluded['当日报价或复权缺失'] = excl_quote
        if excl_hist:
            excluded['截至信号日连续复权收盘不足'] = excl_hist
        delisted = session['delisted_members']
        if delisted:
            excluded['已终止上市（周快照待调出）'] = len(delisted)

        mom_rows.sort(key=lambda row: (-row['score'], row['code']))
        cand_rows.sort(key=lambda row: (-row['score'], row['code']))
        ranked = {
            'momentum': [dict(row, rank=i) for i, row in enumerate(mom_rows[:3], 1)],
            'candidate': [dict(row, rank=i) for i, row in enumerate(cand_rows[:3], 1)],
        }
        total_members = len(session['stocks']) + len(session['missing_members']) + len(delisted)
        eligible = len(session['stocks']) - (excl_halt + excl_quote + excl_hist)
        return ranked, {'members': total_members, 'eligible': eligible, 'excluded': excluded}


def _open_block(bar, side, day=None):
    if bar is None:
        return '缺少开盘行情'
    if not _positive(bar['previous_close']) or not _positive(bar['open']):
        return '缺少有效开盘或前收盘参考价，保守不成交'
    effective_day = day if day is not None else bar['date']
    unbounded_ipo = bool(bar['unbounded_ipo']) if 'unbounded_ipo' in bar else False
    return open_trade_block(
        code=bar['code'],
        open_p=bar['open'],
        previous_close=bar['previous_close'],
        tradable=bar['tradable'],
        is_st=bar['is_st'],
        volume=bar['volume'],
        side=side,
        day=effective_day,
        unbounded_ipo=unbounded_ipo,
    )


def _fee(amount):
    return _fee_cents(round(amount*100))/100


class _Book:
    def __init__(self, horizon):
        self.horizon = horizon
        self.cash = INITIAL
        self.holdings = {}
        self.periods = []
        self.active = None
        self.realized = INITIAL
        self.peak = INITIAL
        self.drawdown = 0.

    def plan(self, day, picks, members, slot):
        if self.active is not None or not picks:
            return
        legs = []
        for p in picks:
            code = p['code']
            price = members[code]['close']
            budget_cents, quantity = _size_buy(_to_cents(self.cash), slot, _to_cents(price), code)
            budget = budget_cents / 100
            leg = dict(code=code,name=p['name'],rank=p['rank'],signal_price=price,target_budget=budget,
                       planned_quantity=quantity,quantity=0,status='pending',reason=p['reason'],
                       selection_reason=p['reason'],events=[])
            if self.horizon is not None:
                leg.update(score=p['score'], factors=p['factors'])
            if quantity < _min_buy_lot(code):
                leg.update(status='unfilled',reason='冻结预算不足最小买入股数')
            legs.append(leg)
        self.active = dict(signal_date=day,entry_date=None,exit_date=None,status='pending',
                           start_equity=self.cash,end_equity=None,net_return=None,legs=legs)
        self.periods.append(self.active)

    def can_mark(self, quotes):
        return next((code for code in self.holdings if not _usable(quotes.get(code))),None)

    def open(self, day, quotes, members, delisted=()):
        if self.active is None:
            return
        if self.active['status'] == 'pending':
            for leg in self.active['legs']:
                if leg['status'] != 'pending':
                    continue
                code = leg['code']
                bar = quotes.get(code)
                if code in delisted:
                    reason = '开盘前已终止上市'
                else:
                    reason = '开盘时已调出名单' if code not in members else _open_block(bar, 'buy', day)
                if reason is None:
                    gross = round(leg['planned_quantity']*bar['open'],2)
                    fee = _fee(gross)
                    if gross + fee > self.cash:
                        reason = '开盘跳空后可用现金不足'
                if reason is not None:
                    leg.update(status='unfilled',reason=reason)
                    continue
                self.cash = round(self.cash-gross-fee,2)
                self.holdings[code] = dict(leg=leg,units=gross/(bar['adjusted_close']*bar['open']/bar['close']),
                                           cost=gross+fee,sessions=0)
                leg.update(status='holding',quantity=leg['planned_quantity'],entry_date=day,
                           entry_price=bar['open'],buy_fee=fee)
                self.active['entry_date'] = day
            self.active['status'] = 'holding'
        else:
            for code,pos in list(self.holdings.items()):
                if self.horizon is None or pos['sessions'] < self.horizon:
                    continue
                bar, leg = quotes[code], pos['leg']
                reason = _open_block(bar, 'sell', day)
                if reason is not None:
                    leg['events'].append(dict(date=day,reason=reason))
                    continue
                gross = round(pos['units']*bar['adjusted_close']*bar['open']/bar['close'],2)
                fee = _fee(gross)
                profit = round(gross-fee-pos['cost'],2)
                self.cash = round(self.cash+gross-fee,2)
                leg.update(status='closed',exit_date=day,exit_price=bar['open'],sell_fee=fee,
                           profit=profit,net_return=profit/pos['cost'])
                del self.holdings[code]
        if not self.holdings:
            self.realized = self.cash
            self.active.update(status='closed' if self.active['entry_date'] else 'unfilled',exit_date=day,
                               end_equity=self.cash,net_return=self.cash/self.active['start_equity']-1)
            self.active = None

    def close(self, quotes):
        value = self.cash
        for code, pos in self.holdings.items():
            pos['sessions'] += 1
            value += pos['units'] * quotes[code]['adjusted_close']
        value = round(value,2)
        self.peak = max(self.peak,value)
        self.drawdown = max(self.drawdown,1-value/self.peak)
        return value

    def metrics(self, value):
        completed = sum(p['status']=='closed' for p in self.periods)
        return dict(net_return=value/INITIAL-1,marked_net_return=value/INITIAL-1,
                    realized_net_return=self.realized/INITIAL-1, max_drawdown=self.drawdown,
                    completed=completed,completed_periods=completed,
                    unfilled_periods=sum(p['status']=='unfilled' for p in self.periods))


def _evaluate(sessions, bars, as_of, horizon, strategy, start):
    books = {name:_Book(horizon) for name in ('candidate','momentum')}
    bench = _Book(None)
    history = _History()
    grouped = groupby(bars,key=itemgetter('date'))
    group = next(grouped,None)
    previous = None
    curve, issues = [], []
    latest_ranks = {'candidate':[], 'momentum':[]}
    coverage = None
    latest_membership = None
    last_session = None
    skipped_start = None
    flags = []
    delisted_events = {}
    unexplained_missing_days = 0
    for session in sessions:
        day = session['date']
        if day > as_of:
            break
        if start is not None and day < start:
            continue
        etf = session['benchmark']
        members = {b['code']:b for b in session['stocks']}
        quotes = {b['code']:b for b in session['tracking_quotes']}
        quotes.update(members)
        delisted = session['delisted_members']
        delisted_set = set(delisted)
        error = None
        if previous is not None and session['previous_trading_date'] != previous:
            error = f'交易日不连续，上一期为 {previous}'
        elif session['snapshot_date'] > day:
            error = '该名单快照晚于信号日'
        elif not _usable(etf) or etf['code'] != ETF:
            error = '沪深300ETF（510300）缺少可核对的原始和后复权报价'
        if error is None:
            for b in books.values():
                missing = b.can_mark(quotes)
                if missing is not None:
                    if missing in delisted_set:
                        error = f'持有的 {missing} 已终止上市或换股退出，缺少换股交割明细，无法继续估值'
                    else:
                        error = f'持有的 {missing} 缺少当日原始/后复权报价'
                    break
                if b.active is not None and b.active['status']=='pending':
                    missing = next((leg['code'] for leg in b.active['legs'] if leg['status']=='pending'
                                    and (leg['code'] in session['missing_members']
                                         or (leg['code'] in members and not _usable(members[leg['code']])))), None)
                    if missing is not None:
                        error = f'{missing} 的计划买入日缺少原始/后复权报价'
                        break
        if error is None and previous is not None and not bench.holdings:
            reason = _open_block(etf, 'buy', day)
            leg = bench.periods[0]['legs'][0]
            gross = round(leg['planned_quantity']*etf['open'],2)
            if leg['status'] == 'unfilled' or gross+_fee(gross) > INITIAL:
                reason = '冻结整手数或开盘现金不足'
            if reason is not None:
                # 尚无任何可比成交。从本日收盘重定三套相同的本金，保留起点被顺延的原因。
                issues.append(f'{day} 基准首次开盘未成交（{reason}），三组账户同步顺延起点。')
                books = {name:_Book(horizon) for name in books}
                bench = _Book(None)
                previous, curve, flags = None, [], []
                delisted_events, unexplained_missing_days = {}, 0
        if error is not None:
            if previous is None:
                if skipped_start is None:
                    skipped_start = f'{day} {error}'
                continue
            issues.append(f'{day} {error}；对照截止上一完整交易日 {previous}。')
            break
        # 已有持仓与 ETF 报价齐全时仍可估值，但周名单缺报或周内退市待替补时暂停新开仓。
        pause_reason = None
        if session['missing_members']:
            pause_reason = f'历史名单有 {len(session["missing_members"])} 只缺报价'
        elif delisted:
            pause_reason = f'周名单含已终止上市证券（{"、".join(delisted)}），替补成分待下周快照更新'
        if previous is None and pause_reason is not None:
            if skipped_start is None:
                skipped_start = f'{day} {pause_reason}'
            continue
        while group is not None and group[0] <= day:
            history.append_day(*group)
            group = next(grouped,None)
        etf_quotes = {ETF:etf}
        for b in books.values():
            b.open(day,quotes,members,delisted_set)
        bench.open(day,etf_quotes,etf_quotes)
        # 持有期内不因新的排名换仓；仅在能开仓或输出截止日候选时计算排名。
        latest_ranks = None
        if any(book.active is None for book in books.values()):
            if pause_reason is not None:
                issues.append(f'{day} {pause_reason}，当日暂停新开仓。')
            else:
                latest_ranks, coverage = history.rank(session, horizon)
                if previous is None and not latest_ranks['momentum']:
                    if skipped_start is None:
                        skipped_start = f'{day} 没有具备{horizon}日连续特征的候选'
                    continue
        if previous is None and skipped_start is not None:
            issues.append(f'开头缺少完整可比数据（{skipped_start}），共同起点顺延到 {day}。')
            skipped_start = None
        if etf['is_st']:
            flags.append(day)
        for info in session['delisted_details']:
            entry = delisted_events.setdefault(info['code'], dict(code=info['code'], name=info['name'], out_date=info['out_date'], dates=[]))
            entry['dates'].append(day)
        if session['missing_members']:
            unexplained_missing_days += 1
        values = {name:b.close(quotes) for name,b in books.items()}
        reference = bench.close(etf_quotes)
        curve.append(dict(date=day,strategy_equity=values[strategy],candidate_equity=values['candidate'],
                          momentum_equity=values['momentum'],benchmark_equity=reference,
                          excess_return=(values[strategy]-reference)/INITIAL))
        if latest_ranks is not None:
            for name,b in books.items():
                b.plan(day,latest_ranks[name],members,.25)
        if previous is None:
            bench.plan(day,[dict(code=ETF,name='沪深300ETF',rank=1,reason='一次买入持续持有')],etf_quotes,.75)
        previous = day
        last_session, latest_membership = session, session['snapshot_date']

    if latest_ranks is None:
        if last_session is not None:
            latest_ranks, coverage = history.rank(last_session,horizon)
        else:
            latest_ranks = {'candidate':[], 'momentum':[]}
    data_notes = [
        '周名单精度：沪深300成分采用 BaoStock 每周一快照，周内临时调样或终止上市存在滞后。',
        '复权近似：个股与 510300 均按截至各交易日生效的涨跌幅后复权因子连续估值，实际分红税费与配股缴款会有差异。',
    ]
    if delisted_events:
        parts = []
        for ev in sorted(delisted_events.values(), key=lambda x: (x['dates'][0], x['code'])):
            span_txt = ev['dates'][0] if len(ev['dates']) == 1 else f"{ev['dates'][0]} 至 {ev['dates'][-1]}"
            parts.append(f"{ev['name']}（{ev['code']}，退市日 {ev['out_date']}，周快照滞后于 {span_txt}）")
        total_slots = sum(len(e['dates']) for e in delisted_events.values())
        data_notes.append(f"数据缺口核查：区间内检出周名单已终止上市滞后 {total_slots} 处（{'；'.join(parts)}），未查明成分缺报 {unexplained_missing_days} 日，510300 缺口 0 日。")
    elif unexplained_missing_days:
        data_notes.append(f"数据缺口核查：区间内存在 {unexplained_missing_days} 个交易日成分缺报（已暂停当日新开仓），510300 缺口 0 日。")
    else:
        data_notes.append('数据缺口核查：本区间内成分周快照与 510300 日线缺口均为 0。')
    metrics = dict(strategy=None,momentum=None,candidate=None,benchmark=None,excess_return=None)
    status = 'partial' if issues else 'ready'
    if len(curve) < 2 or not bench.holdings:
        status = 'unavailable'
        issues.append('至少需要一个共同信号收盘和一个可成交的基准开盘，当前没有可评价区间。')
        if skipped_start and not curve:
            issues.append(skipped_start)
    else:
        final = curve[-1]
        for name,b in books.items():
            metrics[name] = b.metrics(final[name+'_equity'])
        metrics.update(strategy=metrics[strategy],benchmark=bench.metrics(final['benchmark_equity']),
                       excess_return=final['excess_return'])
    return dict(status=status,as_of=as_of,start=curve[0]['date'] if curve else None,end=previous,horizon=horizon,
                strategy=strategy,source='BaoStock 股票与510300原始及后复权日线、沪深300历史周名单',
                sample_type='historical_research',forward_periods=0,rule_version=RULE_VERSION,
                rules=dict(momentum=RULES['momentum'],candidate=RULES['candidate'][horizon]),assumptions=ASSUMPTIONS,
                data_notes=data_notes,benchmark_code=ETF,initial_equity=INITIAL,curve=curve,metrics=metrics,
                benchmark_metadata=dict(provider_is_st_days=len(flags),first_flagged_date=flags[0] if flags else None,
                                        last_flagged_date=flags[-1] if flags else None,
                                        source='https://www.sse.com.cn/assortment/fund/list/etfinfo/basic/index.shtml?FUNDID=510300',
                                        stock_rule='https://www.sse.com.cn/disclosure/listedinfo/riskplate/'),
                periods=books[strategy].periods,benchmark_trade=bench.periods[0] if bench.periods else None,
                rankings=latest_ranks[strategy],rankings_date=previous,rank_coverage=coverage,
                membership_date=latest_membership,issues=issues,
                by_strategy={name: dict(periods=books[name].periods, rankings=latest_ranks[name])
                             for name in ('momentum', 'candidate')})


def evaluate(db, *, as_of, horizon=20, start=None, strategy='candidate'):
    """使用独立研究库只读连接。起止日期均包含，非交易截止日取此前最后一根归档日线。"""
    from research_history import iter_bars, iter_sessions
    if strategy not in ('momentum','candidate') or type(horizon) is not int or horizon not in (5,20,120):
        raise ValueError('研究策略仅支持 candidate、momentum 和 5/20/120 个交易日')
    if date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError('研究截止日期须使用 YYYY-MM-DD')
    if start is not None and (date.fromisoformat(start).isoformat() != start or start > as_of):
        raise ValueError('研究起点须为有效日期且不晚于截止日')
    # 单次区间扫描并按交易日分组，特征窗口与逐日撮合复用同一份行情缓存。
    bars_by_date = {
        day_key: list(group)
        for day_key, group in groupby(iter_bars(db, end=as_of), key=itemgetter('date'))
    }
    all_bars = (bar for day_bars in bars_by_date.values() for bar in day_bars)
    sessions = iter_sessions(db, start=start, end=as_of, bars_by_date=bars_by_date)
    return _evaluate(sessions, all_bars, as_of, horizon, strategy, start)
