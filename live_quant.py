"""观市真实版的日线规则、逐期成交试算和前瞻证据门槛。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import mean

from live_ledger import FEE_BPS, _fee_cents, _min_buy_lot, _size_buy, _to_cents, open_trade_block

HORIZONS = (5, 20, 120)
STRATEGY_VERSION = 'relative-momentum-4'
SCORE_COUNT = 3
MAX_WEIGHT = 0.25
STARTING_CASH = 100_000.0
MIN_FORWARD_PERIODS = 20


@dataclass(frozen=True)
class _Trial:
    end: str
    kind: str
    returns: tuple[float | None, ...]
    conditions: tuple[tuple[bool, bool] | None, ...]


class _Backtest(dict):
    """页面可序列化的试算，加上只供进程内决策使用的逐期前瞻记录。"""

    def __init__(self, report, trials, universe, source):
        super().__init__(report)
        self.trials = trials
        self.universe = universe
        self.source = source


def _assess(records, rank, asof, condition):
    # 每一期使用同一固定名次，未成交按现金计；覆盖不明的期数不能当作零收益。
    matching = [trial for trial in records
                if trial.end < asof and trial.conditions[rank - 1] == condition]
    values = [trial.returns[rank - 1] for trial in matching]
    n = len(values)
    summary = dict(forward_periods=sum(t.kind == 'forward' for t in matching),
                   independent_periods=sum(t.kind == 'independent' for t in matching),
                   mean_net_return=mean(values) if n else None)
    if len(values) < MIN_FORWARD_PERIODS or None in values:
        return False, summary
    middle = len(values) // 2
    if min(mean(values[:middle]), mean(values[middle:])) <= 0:
        return False, summary
    # 平收益计入未胜，校正名次、期限和股票/市场方向组合共36项比较。
    wins = sum(v > 0 for v in values)
    tail = sum(math.comb(n, k) for k in range(wins, n + 1)) / (2 ** n)
    return tail < 0.05 / (SCORE_COUNT * len(HORIZONS) * 4), summary


def _momentum(stock, market_dates):
    if market_dates is not None:
        # 两端按交易所日历取价；端点缺失时该期限没有分数，不能向前多找一根K线。
        by_date = {bar['date']: bar['adjusted_close'] for bar in stock['history']}
        last = market_dates[-1]
        if last not in by_date:
            return {}
        return {str(h): (by_date[last] / by_date[market_dates[-h-1]] - 1) * 100
                for h in HORIZONS if len(market_dates) > h and market_dates[-h-1] in by_date}
    prices = stock['closes']
    return {str(h): (prices[-1] / prices[-h-1] - 1) * 100
            for h in HORIZONS if len(prices) > h}


def compact_day(snapshot):
    """轻量截面保留同一次计算的三档涨幅，历史日线由原始快照单独存档。"""
    result = {key: value for key, value in snapshot.items() if key not in ('market_dates', 'stocks', 'tracking_quotes')}
    if 'tracking_quotes' in snapshot:
        result['tracking_quotes'] = [{key: value for key, value in quote.items() if key not in ('history', 'closes')}
                                     for quote in snapshot['tracking_quotes']]
    result['stocks'] = []
    for stock in snapshot['stocks']:
        item = {key: value for key, value in stock.items() if key not in ('history', 'closes')}
        item['momentum_pct'] = _momentum(stock, snapshot.get('market_dates'))
        result['stocks'].append(item)
    return result


def rank_day(snapshot, evidence=None):
    """以各自回看期的复权涨幅排名，分数单位为百分点；同分按代码排序。"""
    if evidence is not None and not isinstance(evidence, _Backtest):
        raise ValueError('买入判断只能使用从归档重新计算的策略试算')
    if evidence is not None and evidence['through'] is not None and (evidence.universe, evidence.source) != (
        snapshot['universe'], snapshot['source']
    ):
        raise ValueError('证据与当前股票名单或数据来源不一致')
    results = {}
    scores = [(stock, stock['momentum_pct'] if 'momentum_pct' in stock else _momentum(stock, snapshot.get('market_dates')))
              for stock in snapshot['stocks'] if stock['tradable'] and not stock['is_st']]
    for horizon in HORIZONS:
        eligible = []
        for stock, by_horizon in scores:
            if str(horizon) not in by_horizon:
                continue
            change = by_horizon[str(horizon)]
            eligible.append((change, stock['code'], stock['name']))
        rows = []
        market_up = bool(eligible) and mean(row[0] for row in eligible) > 0
        gap = evidence['horizons'][str(horizon)]['coverage_lost_on'] if evidence is not None else None
        covered = gap is None or gap > snapshot['date']
        for rank, (score, code, name) in enumerate(
            sorted(eligible, key=lambda row: (-row[0], row[1])), start=1
        ):
            condition = (score > 0, market_up)
            passed, summary = False, None
            if rank <= SCORE_COUNT and evidence is not None and evidence['through'] is not None:
                passed, summary = _assess(evidence.trials[str(horizon)], rank, snapshot['date'], condition)
            passed = passed and covered
            decision = 'consider' if passed else 'watch'
            reason = (f'过去{horizon}个交易日复权涨幅{score:+.2f}%，'
                      f'在{len(eligible)}只可比较股票中排第{rank}。')
            if passed:
                reason += (f"同类信号有{summary['independent_periods']}期历史样本外、"
                           f"{summary['forward_periods']}期前瞻记录，平均扣费收益"
                           f"{summary['mean_net_return']:+.2%}（模拟）。")
            rows.append(dict(code=code, name=name, rank=rank, score=round(score, 6),
                             reason=reason, decision=decision, condition=condition, evidence=summary))
        results[str(horizon)] = rows
    return results


def _can_buy_at_open(bar, day=None):
    return open_trade_block(
        code=bar['code'],
        open_p=bar['open'],
        previous_close=bar['previous_close'],
        tradable=bar['tradable'],
        is_st=bar['is_st'],
        volume=bar['volume'],
        side='buy',
        day=day,
    ) is None


def _can_sell_at_open(bar, day=None):
    return open_trade_block(
        code=bar['code'],
        open_p=bar['open'],
        previous_close=bar['previous_close'],
        tradable=bar['tradable'],
        is_st=bar['is_st'],
        volume=bar['volume'],
        side='sell',
        day=day,
    ) is None


def _orders(picks, days, bars, signal, due, equity, weights):
    # 昨日收盘冻结每笔股数。跳空时按候选顺序占用今日可用现金。
    signal_cash = _to_cents(equity)
    available = signal_cash
    members = {s['code'] for s in days[signal+1]['stocks']}
    orders = []
    for pick, weight in zip(picks, weights):
        budget = equity * weight
        code = pick['code']
        close_cents = _to_cents(bars[signal][code]['close'])
        _, quantity = _size_buy(signal_cash, weight, close_cents, code)
        opening = bars[signal+1].get(code)
        reason = None
        if quantity < _min_buy_lot(code):
            reason = '整手预算不足'
        elif code not in members:
            reason = '开盘日已调出名单'
        elif not _can_buy_at_open(opening, days[signal+1]['date']):
            reason = '停牌、ST、无量或开盘触及涨停价'
        else:
            cents = quantity * _to_cents(opening['open'])
            fee = _fee_cents(cents)
            if cents + fee > available:
                reason = '开盘跳空后可用现金不足'
            else:
                available -= cents + fee
        base = dict(code=code, rank=pick['rank'], planned_quantity=quantity, quantity=0, marks=[])
        if reason is not None:
            orders.append(dict(base, status='unfilled', reason=reason, net_return=0.))
        else:
            base.update(quantity=quantity, entry_date=days[signal+1]['date'], entry_price=opening['open'])
            orders.append(_hold(base, days, bars, signal+1, due, budget, cents, fee))
    return orders


def _hold(leg, days, bars, entry, due, budget, purchase, buy_fee):
    code, qty = leg['code'], leg['quantity']
    previous = bars[entry][code]
    for i in range(entry, len(days)):
        bar = bars[i].get(code)
        if bar is None:
            return dict(leg, status='unresolved', reason='持有期间缺少报价', missing_date=days[i]['date'], net_return=None)
        if i > entry:
            changed = ('back_adjust_factor' in bar and 'back_adjust_factor' in previous
                       and abs(bar['back_adjust_factor']-previous['back_adjust_factor']) > 1e-6)
            if changed or _to_cents(bar['previous_close']) != _to_cents(previous['close']):
                return dict(leg, status='unresolved', reason='除权派息缺少可核对明细', missing_date=days[i]['date'], net_return=None)
        if i >= due and _can_sell_at_open(bar, days[i]['date']):
            gross = qty * _to_cents(bar['open'])
            sell_fee = _fee_cents(gross)
            profit = (gross - sell_fee - purchase - buy_fee) / 100
            leg['marks'].append(profit)
            return dict(leg, status='closed', exit_date=days[i]['date'], exit_price=bar['open'],
                        net_return=profit / budget, profit=profit, fees=(buy_fee + sell_fee)/100)
        leg['marks'].append((qty * _to_cents(bar['close']) - purchase - buy_fee) / 100)
        previous = bar
    return dict(leg, status='pending', reason='尚未到期或开盘卖出受阻，持仓延续', net_return=None)


def _marks(legs, days, signal, horizon, equity):
    paths = [leg.pop('marks') for leg in legs]
    curve = []
    count = min(len(days) - signal - 1, max([horizon] + [len(path) for path in paths]))
    for offset in range(1, count + 1):
        if any(leg['status'] == 'unresolved' and offset > len(path) for leg, path in zip(legs, paths)):
            break
        value = equity + sum(path[min(offset, len(path)) - 1] for path in paths if path)
        curve.append(dict(date=days[signal+offset]['date'], equity=value))
    return curve


def _run_horizon(days, rankings, bars, horizon, forward_dates, independent_dates):
    periods = []
    trials = []
    equity = STARTING_CASH
    peak = equity
    drawdown = 0.0
    equity_curve = []
    signal = 0
    date_indices = {day['date']: i for i, day in enumerate(days)}
    while signal + 1 < len(days):
        due = signal + horizon + 1
        picks = rankings[signal][str(horizon)][:SCORE_COUNT]
        expected_exit = days[due]['date'] if due < len(days) else None
        period = dict(signal_date=days[signal]['date'], entry_date=days[signal + 1]['date'],
                      due_date=expected_exit, exit_date=None, status='pending', legs=[], net_return=None)
        periods.append(period)
        # 期内先固定入选名单，退出受阻时顺延；下一期从最后一个退出日收盘起算。
        legs = _orders(picks, days, bars, signal, due, equity, [MAX_WEIGHT] * len(picks))
        period['legs'] = legs
        marks = _marks(legs, days, signal, horizon, equity)
        equity_curve.extend(marks)
        for mark in marks:
            peak = max(peak, mark['equity'])
            drawdown = max(drawdown, 1 - mark['equity'] / peak)
        if any(leg['status'] == 'unresolved' for leg in legs):
            period['status'] = 'unresolved'
            break
        if expected_exit is None or any(leg['status'] == 'pending' for leg in legs):
            break
        end = max([due] + [date_indices[leg['exit_date']] for leg in legs if leg['status'] == 'closed'])
        period_yield = sum(leg['net_return'] for leg in legs) * MAX_WEIGHT
        period.update(exit_date=days[end]['date'], status='complete', net_return=period_yield)
        equity *= 1 + period_yield
        span = {day['date'] for day in days[signal:end + 1]}
        if span <= forward_dates or span <= independent_dates:
            kind = 'forward' if span <= forward_dates else 'independent'
            period['evidence_type'] = kind
            by_rank = {leg['rank']: leg['net_return'] for leg in legs}
            trials.append(_Trial(days[end]['date'], kind,
                                 tuple(by_rank.get(rank) for rank in range(1, SCORE_COUNT + 1)),
                                 tuple(picks[i]['condition'] if i < len(picks) else None
                                       for i in range(SCORE_COUNT))))
        signal = end
    completed = sum(p['status'] == 'complete' for p in periods)
    missing_dates = [leg['missing_date'] for p in periods for leg in p['legs'] if leg['status'] == 'unresolved']
    return (dict(periods=periods, completed_periods=completed,
                 forward_periods=sum(t.kind == 'forward' for t in trials),
                 independent_periods=sum(t.kind == 'independent' for t in trials),
                 coverage_lost_on=min(missing_dates) if missing_dates else None,
                 net_return=equity / STARTING_CASH - 1 if completed else None,
                 max_drawdown=drawdown if equity_curve else None, equity_curve=equity_curve,
                 marked_net_return=equity_curve[-1]['equity'] / STARTING_CASH - 1 if equity_curve else None), trials)


def _buy_and_hold(days, bars):
    """同区间一次性等额买入参考，冻结首日范围，不替换后续调出或缺失证券。"""
    if len(days) < 3:
        return dict(status='pending', net_return=None, members=0)
    codes = [s['code'] for s in days[0]['stocks'] if s['tradable'] and not s['is_st']]
    if not codes:
        return dict(status='empty', net_return=None, members=0)
    # 逐股独立持有，按等额预算汇总。实际十万元分至全池后的整手限制仍然有效。
    picks = [dict(code=code, rank=r) for r, code in enumerate(codes, 1)]
    legs = _orders(picks, days, bars, 0, len(days)-1, STARTING_CASH, [1/len(codes)]*len(codes))
    unresolved = sum(leg['net_return'] is None for leg in legs)
    return dict(status='incomplete' if unresolved else 'complete', members=len(codes),
                filled=sum(leg['quantity'] > 0 for leg in legs),
                unresolved=unresolved,
                net_return=None if unresolved else mean(leg['net_return'] for leg in legs))


def _series(snapshots):
    days = sorted(snapshots, key=lambda day: day['date'])
    universe = days[0]['universe'] if days else None
    source = days[0]['source'] if days else None
    for day in days:
        if (day['universe'], day['source']) != (universe, source):
            raise ValueError('请按同一名单、同一来源分别回测')
    for prior, day in zip(days, days[1:]):
        if prior['date'] >= day['date'] or day['previous_trading_date'] != prior['date']:
            raise ValueError(f"交易日快照不连续或重复：{prior['date']} 至 {day['date']}")
    # 跟踪报价只用于持仓退出，不能使已调出的股票重新参与排名。
    bars = [{stock['code']: stock for stock in (*day.get('tracking_quotes', ()), *day['stocks'])}
            for day in days]
    return days, bars, universe, source


def backtest(snapshots, *, forward_dates=(), independent_dates=()):
    """回报用小数；可信调用方提供本策略真实前瞻、预登记且通过精确成分核验的独立历史日期。"""
    days, bars, universe, source = _series(snapshots)
    rankings = [{key: ranked[:SCORE_COUNT] for key, ranked in rank_day(day).items()} for day in days]
    horizons = {}
    trials = {}
    observed = frozenset(forward_dates)
    independent = frozenset(independent_dates)
    if observed & independent:
        raise ValueError('前瞻实绩和独立历史样本外日期不可重复归属')
    for h in HORIZONS:
        horizons[str(h)], trials[str(h)] = _run_horizon(days, rankings, bars, h, observed, independent)
    report = dict(strategy_version=STRATEGY_VERSION, through=days[-1]['date'] if days else None,
                  horizons=horizons, buy_and_hold=_buy_and_hold(days, bars), assumptions={
                      'method': '固定复权涨幅规则，试算对应期限排名前三的观察信号，起始资金10万元，每只等额25%，其余现金。',
                      'execution': f'次交易日开盘，持满5/20/120个交易日后于下一交易日开盘退出；仅按 09:25 已知停牌、无量、风险警示及板块/日期生效的涨跌停价校验（不读取日内最高或最低价），开盘触及涨停价留现、触及跌停价顺延。单边费用{FEE_BPS:g}基点，滑点未建模。日线无法还原排队与真实成交。',
                      'returns': '排序用后复权收益，模拟持仓用原始报价。发生除权而缺少分红送转明细时停止计价。费用为研究估计。net_return 为已结期间累计收益，marked_net_return 和回撤包含已知收盘浮盈亏。缺行情时停止计价。',
                      'benchmark': '首日可交易非ST股票等额分配10万元，次日开盘按整手买入、最后一天开盘卖出，无法买入的资金留作现金。与策略使用相同成交和费用假设。',
                      'evidence': '按来源区分冻结策略的前瞻归档与预登记的独立历史样本外。对同名次、股票与名单同类涨跌方向，至少20个不重叠周期，前后半段扣费均值均为正，单侧符号检验通过36项比较校正。门槛是初版研究约定，市场相关性及未来失效仍可能造成亏损。'
                  })
    return _Backtest(report, trials, universe, source)


def _target_weights(samples, count, fraction):
    """在同等总资金和单票上限内尝试一对仓位互换，约束历史组合方差不超过等权。"""
    if not count:
        return [], False
    equal = [min(fraction / count, MAX_WEIGHT)] * count
    if len(samples) < MIN_FORWARD_PERIODS:
        return equal, False
    means = [mean(row[i] for row in samples) for i in range(count)]
    baseline = [sum(w * value for w, value in zip(equal, row)) for row in samples]
    best_gain = 0.
    best = equal.copy()
    for dest in range(count):
        for src in range(count):
            edge = means[dest] - means[src]
            if edge <= 0:
                continue
            difference = [row[dest] - row[src] for row in samples]
            variance = mean((v-edge)**2 for v in difference)
            bound = min(equal[src], MAX_WEIGHT-equal[dest])
            if variance > 0:
                # Var(B+tD) = Var(B)+2t Cov(B,D)+t² Var(D)。
                average = mean(baseline)
                covariance = mean((b-average)*(d-edge) for b, d in zip(baseline, difference))
                bound = min(bound, max(0., -2 * covariance / variance))
            if bound * edge > best_gain:
                best_gain = bound * edge
                best = equal.copy()
                best[dest] += bound
                best[src] -= bound
    return best, True


def compare_allocation(snapshots, *, horizon=20, budget_fraction=.40, forward_dates=(), independent_dates=()):
    """对观察排名做研究比较，不可直接作为自动委托的配仓依据。"""
    return _allocation_replay(snapshots, horizon, budget_fraction, forward_dates, independent_dates)


def _confirmed(rankings, horizon):
    return sorted((row for row in rankings[str(horizon)] if row['rank'] <= SCORE_COUNT and row['decision'] == 'consider'),
                  key=lambda row: (row['rank'], row['code']))


def _conditions(picks):
    return tuple((row['rank'], *row['condition']) for row in picks)


def auto_allocation_plan(snapshots, frozen_rankings, current_rankings, *, budget_fraction,
                         forward_dates=(), independent_dates=()):
    """只按历史日报实际冻结的买入候选回放，此结果可以在当天收盘冻结供模拟下单使用。"""
    if type(budget_fraction) not in (float,int) or not 0 < budget_fraction <= 1:
        raise ValueError('自动策略投入比例应在(0,1]内')
    plans = {}
    for h in HORIZONS:
        picks = _confirmed(current_rankings, h)
        result = _allocation_replay(snapshots, h, budget_fraction, forward_dates, independent_dates,
                                    frozen_rankings=frozen_rankings, next_picks=picks)
        weights = result['next_weights']
        plans[str(h)] = dict(selected=result['next_policy'], weights={p['code']:w for p,w in zip(picks,weights)},
                             budget_fraction=budget_fraction, evaluated=result['evaluated'],
                             changed_periods=result['changed_periods'],
                             coverage_complete=result['coverage_complete'],
                             validation_net_return=result['validation_net_return'],
                             validation_max_drawdown=result['validation_max_drawdown'],
                             signal_source='frozen_consider')
    return plans


def _allocation_replay(snapshots, horizon, budget_fraction, forward_dates, independent_dates,
                       *, frozen_rankings=None, next_picks=None):
    if horizon not in HORIZONS or not 0 < budget_fraction <= 1:
        raise ValueError('比较仅支持5、20、120日，且可投入资金比例须在(0,1]内')
    days, bars, _, _ = _series(snapshots)
    forward, independent = frozenset(forward_dates), frozenset(independent_dates)
    if forward & independent:
        raise ValueError('前瞻实绩和独立历史样本外日期不可重复归属')
    models = ('equal', 'risk')
    capital = dict.fromkeys(models, STARTING_CASH)
    eval_nav = dict.fromkeys(models, 1.)
    peaks = dict.fromkeys(models, 1.)
    drawdown = dict.fromkeys(models, 0.)
    periods, differences = [], []
    history = {}
    evaluated = dict(forward=0, independent=0)
    indices = {d['date']: i for i, d in enumerate(days)}
    signal = 0
    changed_periods = 0
    unresolved = False
    while signal + 1 < len(days):
        if frozen_rankings is None:
            picks = rank_day(days[signal])[str(horizon)][:SCORE_COUNT]
        else:
            date = days[signal]['date']
            if date not in forward and date not in independent:
                signal += 1
                continue
            picks = _confirmed(frozen_rankings[date], horizon)
            if not picks:
                signal += 1
                continue
        conditions = _conditions(picks)
        samples = history.setdefault(conditions, [])
        risk, trained = _target_weights(samples, len(picks), budget_fraction)
        equal, _ = _target_weights([], len(picks), budget_fraction)
        weights = dict(equal=equal, risk=risk)
        due = signal + horizon + 1
        period = dict(signal_date=days[signal]['date'], codes=[p['code'] for p in picks],
                      weights=weights, prior_periods=len(samples), status='pending')
        periods.append(period)
        returns, marks, orders = {}, {}, {}
        for model in models:
            legs = _orders(picks, days, bars, signal, due, capital[model], weights[model])
            marks[model] = _marks(legs, days, signal, horizon, capital[model])
            orders[model] = legs
            if all(leg['net_return'] is not None for leg in legs):
                returns[model] = sum(w*leg['net_return'] for w, leg in zip(weights[model], legs))
        period['orders'] = orders
        unresolved = any(leg['status'] == 'unresolved' for legs in orders.values() for leg in legs)
        if unresolved:
            period['status'] = 'unresolved'
            break
        if len(returns) < 2:
            break
        if frozen_rankings is None:
            if due >= len(days):
                break
            end = max([due] + [indices[leg['exit_date']] for legs in orders.values()
                               for leg in legs if leg['status'] == 'closed'])
        else:
            # 若两套资金规模让后续可开新仓的日期分叉，这段不再具备同信号比较条件。
            exits = [max([signal+1] + [indices[leg['exit_date']] for leg in legs if leg['status'] == 'closed'])
                     for legs in orders.values()]
            if exits[0] != exits[1]:
                unresolved = True
                period['status'] = 'execution_schedule_diverged'
                break
            end = exits[0]
        span = {day['date'] for day in days[signal:end+1]}
        kind = 'forward' if span <= forward else 'independent' if span <= independent else None
        period.update(status='complete', exit_date=days[end]['date'], net_returns=returns,
                      evidence_type=kind, evaluated=trained and kind is not None)
        if kind is not None:
            if trained:
                # 评价只用尚未被拟合的随后窗口，重建同一验证窗口里的两条净值线。
                for model in models:
                    for point in marks[model]:
                        value = eval_nav[model] * point['equity'] / capital[model]
                        peaks[model] = max(peaks[model], value)
                        drawdown[model] = max(drawdown[model], 1 - value / peaks[model])
                    eval_nav[model] *= 1 + returns[model]
                differences.append(returns['risk'] - returns['equal'])
                evaluated[kind] += 1
                if risk != equal:
                    # 同一笔期初资金重放挑战方案，排除净值差异和整手取整造成的假分歧。
                    same_cash = _orders(picks, days, bars, signal, due, capital['equal'], risk)
                    changed = any(a['quantity'] != b['quantity'] for a, b in zip(same_cash, orders['equal']))
                    period['executed_allocation_differs'] = changed
                    changed_periods += changed
            if picks:
                samples.append([leg['net_return'] for leg in orders['equal']])
        for model in models:
            capital[model] *= 1 + returns[model]
        signal = end

    enough = len(differences) >= MIN_FORWARD_PERIODS and changed_periods >= MIN_FORWARD_PERIODS
    middle = len(differences) // 2
    better = (enough and not unresolved and min(mean(differences[:middle]), mean(differences[middle:])) > 0
              and eval_nav['risk'] > eval_nav['equal'] and drawdown['risk'] <= drawdown['equal'])
    next_equal = _target_weights([], 0 if next_picks is None else len(next_picks), budget_fraction)[0]
    next_weights, next_policy = next_equal, 'equal'
    if better and next_picks:
        fitted, trained = _target_weights(history.get(_conditions(next_picks), []), len(next_picks), budget_fraction)
        if trained and fitted != next_equal:
            next_policy, next_weights = 'risk', fitted
    return dict(horizon=horizon, budget_fraction=budget_fraction, cap=MAX_WEIGHT,
                next_policy=next_policy, next_weights=next_weights,
                selected='risk' if better else 'equal', evaluated=evaluated, changed_periods=changed_periods,
                coverage_complete=not unresolved, periods=periods,
                validation_net_return={m: eval_nav[m]-1 if differences else None for m in models},
                validation_max_drawdown={m: drawdown[m] if differences else None for m in models},
                policy='等权与候选使用相同股票、资金比例、单票上限、费用和成交规则。用过往同类样本的扣费回报与协方差估算调整空间。验证阶段至少20个相同本金实际成交股数有差别的非重叠期，前后半段扣费优势均为正、累计收益更高且收盘最大回撤未加深才优先候选。')
