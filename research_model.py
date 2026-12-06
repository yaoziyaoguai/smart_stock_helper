"""可替换预测器的历史研究。服务端读取预测分数并从研究库独立撮合。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from datetime import date
from itertools import groupby
from math import isfinite
from operator import itemgetter
from pathlib import Path
from statistics import mean, median, pstdev, quantiles
from zipfile import ZipFile, ZIP_DEFLATED

from live_ledger import _min_buy_lot, _size_buy, _to_cents
from research_history import iter_bars, iter_sessions
from research_strategy import ETF, INITIAL, RULE_VERSION, _Book, _History, _drawdown, _fee, _open_block, _positive, _usable

FORMAT = 'guanshi-research-scores-v1'
FEATURES = ('mom5','mom20','mom120','drawdown20','amount_med20','turnover_rel20')
EXPLANATORY = ('pe_ttm','pb','pe_negative')
IDENTITY = ('date','code','name')
RIDGE_LAMBDA = 0.1
FEATURE_DEFINITIONS = {
    'mom5': '过去5个交易日后复权收盘涨幅',
    'mom20': '过去20个交易日后复权收盘涨幅',
    'mom120': '过去120个交易日后复权收盘涨幅',
    'drawdown20': '过去20个交易日后复权收盘最大回撤',
    'amount_med20': '过去20个交易日内可交易日成交额中位数（亿元）',
    'turnover_rel20': '当日换手率相对过去20个交易日可交易日换手率中位数的倍数',
}
VALUATION_NOTE = (
    'pe_ttm、pb 来自 BaoStock 当前保存的历史日线（未还原历史财报原始修订版本），'
    '仅作解释性字段，负 PE 在 pe_negative 中单列，默认线性模型不直接加权原始 PE/PB。'
)
ABLATION_ARMS = (
    ('full_6f', '6因子线性（含成交额与相对换手）', FEATURES),
    ('base_4f', '原4因子线性（仅动量与回撤）', ('mom5', 'mom20', 'mom120', 'drawdown20')),
    ('drop_amount_med20', '消融：去20日成交额', ('mom5', 'mom20', 'mom120', 'drawdown20', 'turnover_rel20')),
    ('drop_turnover_rel20', '消融：去相对换手率', ('mom5', 'mom20', 'mom120', 'drawdown20', 'amount_med20')),
    ('only_mom20', '单因子：20日动量', ('mom20',)),
    ('only_amount_med20', '单因子：20日成交额中位数', ('amount_med20',)),
    ('only_turnover_rel20', '单因子：相对20日换手率', ('turnover_rel20',)),
)
NOTES = (
    '按当时可见的沪深300周名单进行历史研究。训练和评估按时间分开，所有训练标签必须在评估首日前成熟。'
    '预测须覆盖每个指定日期全部特征齐全、非ST且可交易的成员。历史评分文件不能证明模型训练时没有查看后来已公开的价格。'
    '只复核上传分数及其对应的本地成交表现，不执行模型代码。个股和ETF都用涨跌幅后复权近似跨权息变化，实际分红、税费与配股现金会有差异。真实前瞻记录为0。'
)


def _csv(columns, rows):
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream,fieldnames=columns,lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode()


def _json(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()


def _window(db, as_of, horizon):
    if type(horizon) is not int or horizon not in (5,20,120):
        raise ValueError('仅支持5、20、120日模型')
    if not isinstance(as_of,str) or date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError('截止日期无效')
    dates = [r[0] for r in db.execute('SELECT date FROM calendar,span WHERE date >= span.start AND date <= span."end" AND date <= ? ORDER BY date',(as_of,))]
    split = len(dates)*7//10
    # 训练期每5个交易日取一个截面；测试期各笔交易的可买开盘至到期卖出开盘互不重叠。
    train = {dates[i]:(dates[i+1],dates[i+horizon+1]) for i in range(0,split,5) if i+horizon+1<split}
    test = dates[split:len(dates)-horizon-1:horizon+1]
    if not train or not test:
        raise ValueError('截止日前还没有可完整分开的训练标签和样本外评估期')
    return dates, train, test


def _feature_rows(session, history, *, stats=None):
    rows = []
    for bar in sorted(session['stocks'], key=itemgetter('code')):
        code = bar['code']
        if bar['is_st'] or not bar['tradable'] or bar['volume'] <= 0 or not _usable(bar):
            continue
        if stats is not None:
            stats['tradable_non_st'] += 1
        if history.last.get(code) != history.index or len(history.prices[code]) < 121:
            if stats is not None:
                stats['insufficient_history'] += 1
            continue
        amt_today = bar['amount'] if 'amount' in bar else None
        turn_today = bar['turnover'] if 'turnover' in bar else None
        if not _positive(amt_today) or not _positive(turn_today):
            if stats is not None:
                stats['missing_liquidity'] += 1
            continue
        if len(history.amounts[code]) < 20 or len(history.turnovers[code]) < 20:
            if stats is not None:
                stats['insufficient_history'] += 1
            continue
        active_amounts = [x for x in history.amounts[code] if x is not None]
        active_turns = [x for x in history.turnovers[code] if x is not None]
        # 20日窗口内至少需 10 个有效可交易日，避免刚复牌首日扭曲中位数基准。
        if len(active_amounts) < 10 or len(active_turns) < 10:
            if stats is not None:
                stats['insufficient_history'] += 1
            continue
        if stats is not None:
            stats['included'] += 1
        p = list(history.prices[code])
        pe_val = bar['pe_ttm'] if 'pe_ttm' in bar else None
        pb_val = bar['pb'] if 'pb' in bar else None
        rows.append(dict(
            date=session['date'],
            code=code,
            name=bar['name'],
            mom5=p[-1]/p[-6]-1,
            mom20=p[-1]/p[-21]-1,
            mom120=p[-1]/p[-121]-1,
            drawdown20=_drawdown(p[-21:]),
            amount_med20=median(active_amounts) / 1e8,
            turnover_rel20=turn_today / median(active_turns),
            pe_ttm='' if pe_val is None else pe_val,
            pb='' if pb_val is None else pb_val,
            pe_negative='' if pe_val is None else (1 if pe_val < 0 else 0),
        ))
    return rows


def _adj_open(bar):
    return bar['adjusted_close']*bar['open']/bar['close']


def _entry_failure_status(stock, code, members, delisted_set):
    if code in delisted_set or code not in members:
        return 'entry_removed'
    if not _usable(stock) or not _positive(stock['previous_close']):
        return 'entry_missing_quote'
    if not stock['tradable'] or stock['volume'] <= 0:
        return 'entry_halted'
    if stock['is_st']:
        return 'entry_st'
    return 'entry_limit_up'


def _build(db, as_of, horizon):
    dates, train, test = _window(db,as_of,horizon)
    effective_end = dates[-1]
    evaluation_start = test[0]
    prediction_dates = {*test,effective_end}
    history = _History()
    bars_by_date = {
        day_key: list(group)
        for day_key, group in groupby(iter_bars(db, end=effective_end), key=itemgetter('date'))
    }
    bar_days = iter(bars_by_date.items())
    group = next(bar_days, None)
    training, predictions = [], []
    entries, exits = defaultdict(list), defaultdict(list)
    carried_exits = []
    excluded = 0
    delisted_slots = 0
    feature_stats = Counter()
    replay_digest = hashlib.sha256()
    replay_digest.update(_json([RULE_VERSION]))
    for session in iter_sessions(db, end=effective_end, bars_by_date=bars_by_date):
        day = session['date']
        while group is not None and group[0] <= day:
            history.append_day(*group)
            group = next(bar_days, None)
        if session['missing_members'] or session['snapshot_date']>day:
            raise ValueError(f'{day} 名单或成分行情有缺口，模型样本不能完整核对')
        delisted_set = set(session['delisted_members'])
        delisted_slots += len(delisted_set)
        reference = session['benchmark']
        quotes = {b['code']:b for b in session['tracking_quotes']}
        members = {b['code']:b for b in session['stocks']}
        quotes.update(members)
        if day >= evaluation_start:
            # 到达样本外评估首日时，截断任何尚未卖出的训练标签，确保训练标签严格早于评估首日。
            if carried_exits:
                for row, _due, _price, _base in carried_exits:
                    row['label_status'] = 'exit_unsettled_before_split'
                carried_exits.clear()
            # 截止日前用于独立撮合的原始开盘价和交易状态同样参与签名，避免修订后误称可复现。
            replay_digest.update(_json([day,session['previous_trading_date'],session['snapshot_date'],sorted(members)]))
            replay_rows = list(quotes.values())
            if reference is not None:
                replay_rows.append(reference)
            fields = ('code','open','high','low','close','previous_close','adjusted_close','back_adjust_factor',
                      'tradable','is_st','volume')
            replay_digest.update(_json([[b[k] for k in fields] for b in sorted(replay_rows,key=itemgetter('code'))]))
        if day < evaluation_start:
            ref_buy_ok = _usable(reference) and _open_block(reference, 'buy', day) is None
            for row, due in entries.pop(day, ()):
                code = row['code']
                stock = members[code] if code in members else None
                if not ref_buy_ok:
                    row['label_status'] = 'benchmark_blocked'
                elif stock is not None and _usable(stock) and _open_block(stock, 'buy', day) is None:
                    exits[due].append((row, due, _adj_open(stock), _adj_open(reference)))
                else:
                    row['label_status'] = _entry_failure_status(stock, code, members, delisted_set)
            due_now = exits.pop(day, [])
            if due_now:
                carried_exits.extend(due_now)
            if carried_exits:
                ref_usable = _usable(reference)
                ref_sell_ok = ref_usable and _open_block(reference, 'sell', day) is None
                still_open = []
                for row, due, price, base in carried_exits:
                    code = row['code']
                    stock = quotes[code] if code in quotes else None
                    if stock is None or not _usable(stock):
                        row['label_status'] = 'exit_missing_quote'
                    elif not ref_usable:
                        row['label_status'] = 'benchmark_blocked'
                    elif ref_sell_ok and _open_block(stock, 'sell', day) is None:
                        row['target_excess'] = (_adj_open(stock)/price - _adj_open(reference)/base)*.999/1.001
                        row['label_end'] = day
                        row['label_status'] = 'settled' if day == due else 'delayed_exit'
                    else:
                        still_open.append((row, due, price, base))
                carried_exits = still_open
        if day not in train and day not in prediction_dates:
            continue
        if history.date != day:
            raise ValueError(f'{day} 缺少特征行情')
        rows = _feature_rows(session, history, stats=feature_stats)
        excluded += len(members) + len(delisted_set) - len(rows)
        if not rows:
            raise ValueError(f'{day} 无完整的当时可得特征')
        if day in train:
            entry,end = train[day]
            for row in rows:
                row.update(label_end=end,label_status='',target_excess='')
                entries[entry].append((row,end))
            training.extend(rows)
        else:
            predictions.extend(rows)
    for row, _due, _price, _base in carried_exits:
        row['label_status'] = 'exit_unsettled_before_split'
    status_counts = Counter(r['label_status'] for r in training)
    if '' in status_counts:
        raise RuntimeError('存在未归类的训练标签行')
    mature = [r for r in training if r['target_excess'] != '']
    if not mature:
        raise ValueError('没有可确认开盘成交并按期结算的训练标签')
    train_bytes = _csv((*IDENTITY,*FEATURES,*EXPLANATORY,'label_end','label_status','target_excess'),training)
    predict_bytes = _csv((*IDENTITY,*FEATURES,*EXPLANATORY),predictions)
    manifest = dict(format=FORMAT,protocol_kind='single_holdout_70_30',
                    protocol_note='研究训练包采用单次 70/30 时间切分（6 因子），与服务端锚定逐折滚动评估及日报 3 动量挑战模型分开标注对照。',
                    rule_version=RULE_VERSION,as_of=as_of,effective_end=effective_end,horizon=horizon,
                    features=list(FEATURES),feature_definitions=FEATURE_DEFINITIONS,
                    explanatory_fields=list(EXPLANATORY),valuation_note=VALUATION_NOTE,
                    train_label_through=max(r['label_end'] for r in mature),
                    evaluation_start=evaluation_start,test_dates=test,prediction_dates=sorted(prediction_dates),
                    train_rows=len(training),labeled_rows=len(mature),missing_labels=len(training)-len(mature),
                    label_status_counts=dict(sorted(status_counts.items())),
                    feature_coverage=dict(
                        tradable_non_st=feature_stats['tradable_non_st'],
                        included=feature_stats['included'],
                        missing_liquidity_rows=feature_stats['missing_liquidity'],
                        insufficient_history_rows=feature_stats['insufficient_history'],
                    ),
                    prediction_rows=len(predictions),excluded_feature_rows=excluded,delisted_member_slots=delisted_slots,
                    notes=NOTES,replay_sha256=replay_digest.hexdigest(),
                    label_definition='次交易日开盘到持满H日后的首个可卖开盘（严格早于样本外起点），按板块与生效日涨跌停日线规则保守核验，后复权且双边各10基点的个股收益减510300同期收益；顺延退出标记为 delayed_exit，无法买入或评估日前未结清者留空并在 label_status 中逐类记录原因。')
    digest = hashlib.sha256(_json(manifest)+b'\0'+train_bytes+b'\0'+predict_bytes).hexdigest()
    manifest['dataset_sha256'] = digest
    return manifest,train_bytes,predict_bytes,predictions


def export_bundle(db, *, as_of, horizon=20):
    manifest, train, predict, _ = _build(db,as_of,horizon)
    output = io.BytesIO()
    with ZipFile(output,'w',compression=ZIP_DEFLATED) as archive:
        for name, content in (('manifest.json',_json(manifest)),('train.csv',train),('predict.csv',predict),
                              ('research_colab.ipynb',Path(__file__).with_name('research_colab.ipynb').read_bytes())):
            archive.writestr(name,content)
    return output.getvalue()


def _validated_scores(payload, manifest, rows):
    if set(payload) != {'format','model_name','as_of','horizon','dataset_sha256','train_label_through','scores'}:
        raise ValueError('预测 JSON 仅接受声明字段和数值分数')
    if any(payload[k]!=manifest[k] for k in ('format','dataset_sha256','train_label_through')):
        raise ValueError('预测格式、数据指纹或训练标签截止日与本机研究库不符')
    if not isinstance(payload['model_name'],str) or not 1<=len(payload['model_name'].strip())<=80:
        raise ValueError('模型名称须在1至80个字符之间')
    scores = payload['scores']
    if not isinstance(scores,list) or len(scores)!=len(rows):
        raise ValueError('必须覆盖每个指定评估日期及期末的全部合格股票')
    expected = {(r['date'],r['code']) for r in rows}
    result = defaultdict(dict)
    for entry in scores:
        if (not isinstance(entry,list) or len(entry)!=3 or not all(isinstance(s,str) for s in entry[:2])
                or type(entry[2]) not in (int,float) or not -1e100<=entry[2]<=1e100 or not isfinite(entry[2])):
            raise ValueError('每行预测须包含日期、代码和有限数值分数')
        day,code,score = entry
        if (day,code) not in expected:
            raise ValueError('预测日期或股票重复、越界或不在当时合格名单')
        expected.remove((day,code))
        result[day][code] = score
    return result


def evaluate_predictions(db, payload):
    if not isinstance(payload,dict) or payload.get('format')!=FORMAT or 'as_of' not in payload or 'horizon' not in payload:
        raise ValueError('不支持的研究预测文件')
    manifest,_,_,rows = _build(db,payload['as_of'],payload['horizon'])
    scores = _validated_scores(payload,manifest,rows)
    dates = set(manifest['test_dates'])
    features = defaultdict(list)
    for row in rows:
        features[row['date']].append(row)
    books = {name:_Book(manifest['horizon']) for name in ('model','momentum')}
    benchmark = _Book(None)
    curve = []
    latest = []
    first,last=manifest['evaluation_start'],manifest['effective_end']
    for session in iter_sessions(db,start=first,end=last):
        day = session['date']
        members = {r['code']:r for r in session['stocks']}
        quotes = {r['code']:r for r in session['tracking_quotes']}
        quotes.update(members)
        etf = session['benchmark']
        if not _usable(etf) or any(b.can_mark(quotes) for b in books.values()):
            raise ValueError(f'{day} 持仓或基准报价不完整，无法核对验证表现')
        etfs = {ETF:etf}
        delisted_set = set(session['delisted_members'])
        for book in books.values():
            book.open(day,quotes,members,delisted_set)
        benchmark.open(day,etfs,etfs)
        values = {name:b.close(quotes) for name,b in books.items()}
        reference = benchmark.close(etfs)
        curve.append(dict(date=day,model_equity=values['model'],momentum_equity=values['momentum'],
                          benchmark_equity=reference,excess_return=(values['model']-reference)/INITIAL))
        if day == first:
            benchmark.plan(day,[dict(code=ETF,rank=1,name='沪深300ETF',reason='75%预算买入持有')],etfs,.75)
        elif not benchmark.holdings:
            raise ValueError('验证期首个开盘无法按冻结预算买入ETF基准')
        if day in dates or day == last:
            for name,b in books.items():
                picks = []
                for row in features[day]:
                    code=row['code']
                    value=scores[day][code] if name=='model' else row[f"mom{manifest['horizon']}"]
                    picks.append(dict(code=code,name=row['name'],score=value,factors={k:row[k] for k in FEATURES},
                                      reason='上传模型分数排序' if name=='model' else '同一合格名单的期限涨幅排序'))
                picks.sort(key=lambda p:(-p['score'],p['code']))
                picks=[dict(p,rank=i) for i,p in enumerate(picks[:3],1)]
                if day in dates:
                    b.plan(day,picks,members,.25)
                if day==last and name=='model':
                    latest = picks
    final = curve[-1]
    metrics = {n:b.metrics(final[n+'_equity']) for n,b in books.items()}
    metrics.update(benchmark=benchmark.metrics(final['benchmark_equity']),excess_return=final['excess_return'])

    # 同步给出最后共同完成期口径与截至查看日账户净值，避免尾部空仓现金漂移掩盖单期选股盈亏。
    done_by = {
        n: [p for p in b.periods if p['status'] in ('closed', 'unfilled') and p['exit_date'] is not None]
        for n, b in books.items()
    }
    common_count = min(len(done_by['model']), len(done_by['momentum']))
    settled_end = (
        max(done_by['model'][common_count - 1]['exit_date'], done_by['momentum'][common_count - 1]['exit_date'])
        if common_count > 0
        else None
    )
    tail_idle_days = (
        sum(1 for p in curve if p['date'] > settled_end)
        if settled_end is not None and books['model'].active is None
        else 0
    )
    settled_metrics = None
    if settled_end is not None:
        settled_curve = [p for p in curve if p['date'] <= settled_end]
        sp = settled_curve[-1]
        settled_metrics = dict(
            settled_end=settled_end,
            model=dict(
                net_return=sp['model_equity']/INITIAL - 1,
                equity=sp['model_equity'],
                max_drawdown=_drawdown([INITIAL, *(p['model_equity'] for p in settled_curve)]),
                completed=sum(p['status'] == 'closed' and p['exit_date'] is not None and p['exit_date'] <= settled_end
                              for p in books['model'].periods),
            ),
            momentum=dict(
                net_return=sp['momentum_equity']/INITIAL - 1,
                equity=sp['momentum_equity'],
                max_drawdown=_drawdown([INITIAL, *(p['momentum_equity'] for p in settled_curve)]),
                completed=sum(p['status'] == 'closed' and p['exit_date'] is not None and p['exit_date'] <= settled_end
                              for p in books['momentum'].periods),
            ),
            benchmark=dict(
                net_return=sp['benchmark_equity']/INITIAL - 1,
                equity=sp['benchmark_equity'],
                max_drawdown=_drawdown([INITIAL, *(p['benchmark_equity'] for p in settled_curve)]),
            ),
            excess_return=(sp['model_equity'] - sp['benchmark_equity'])/INITIAL,
            momentum_excess_return=(sp['momentum_equity'] - sp['benchmark_equity'])/INITIAL,
        )
    completed_periods = metrics['model']['completed']
    insufficient = completed_periods < 2 or len(manifest['test_dates']) < 2
    sample_sufficiency = 'insufficient' if insufficient else 'sufficient'
    if insufficient:
        tail_txt = f'，且尾部空仓 {tail_idle_days} 个交易日' if tail_idle_days > 0 else ''
        sample_note = f'样本不足：本次留出评估仅完成 {completed_periods} 期（共 {len(manifest["test_dates"])} 个留出信号日）{tail_txt}，不足以据此判断策略优劣。'
    else:
        settled_txt = f'最后共同完成期截至 {settled_end}，尾部空仓 {tail_idle_days} 个交易日' if settled_end else ''
        sample_note = f'留出评估已完成 {completed_periods} 期（{settled_txt}）。' if settled_txt else f'留出评估已完成 {completed_periods} 期。'

    return dict(status='ready',rule_version=RULE_VERSION,as_of=manifest['as_of'],end=last,horizon=manifest['horizon'],
                model_name=payload['model_name'],dataset_sha256=manifest['dataset_sha256'],
                replay_sha256=manifest['replay_sha256'],train_label_through=manifest['train_label_through'],
                evaluation_start=first,test_dates=manifest['test_dates'],prediction_rows=manifest['prediction_rows'],
                labeled_rows=manifest['labeled_rows'],label_status_counts=manifest['label_status_counts'],
                settled_end=settled_end,tail_idle_days=tail_idle_days,settled_metrics=settled_metrics,
                sample_sufficiency=sample_sufficiency,sample_note=sample_note,
                curve=curve,metrics=metrics,rankings=latest,notes=NOTES,
                forward_periods=0,periods=books['model'].periods)


def _walk_forward_folds(dates, horizon):
    """锚定 252 日最小训练窗与固定步长的滚动折切分：追加新交易日只追加或完善末折，绝不改写已完成折。"""
    n = len(dates)
    init_split = 252
    if horizon == 5:
        step = 10 * (horizon + 1)
    elif horizon == 20:
        step = 5 * (horizon + 1)
    else:
        step = horizon + 1
    folds = []
    split = init_split
    while split + horizon + 1 < n:
        test_idxs = [i for i in range(split, split + step, horizon + 1) if i + horizon + 1 < n]
        if test_idxs:
            nominal_end_idx = min(n - 1, test_idxs[-1] + horizon + 1)
            folds.append((split, test_idxs, dates[nominal_end_idx]))
        split += step
    return folds


def _fit_linear(train_rows, feature_names):
    y = [float(r['target_excess']) for r in train_rows]
    y_mean = mean(y)
    params = {}
    for name in feature_names:
        x = [float(r[name]) for r in train_rows]
        center = mean(x)
        var = mean((v - center) ** 2 for v in x)
        slope = mean((v - center) * (t - y_mean) for v, t in zip(x, y)) / var if var > 0 else 0.0
        params[name] = (center, slope)
    return y_mean, params


def _predict_linear(row, y_mean, params):
    return y_mean + sum((float(row[name]) - center) * slope for name, (center, slope) in params.items())


def _average_ranks(values):
    """返回与 values 等长的平均秩（0-based），并列值取平均名次。"""
    n = len(values)
    order = sorted(range(n), key=values.__getitem__)
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and values[order[j]] == values[order[i]]:
            j += 1
        avg = (i + j - 1) / 2.0
        for k in range(i, j):
            ranks[order[k]] = avg
        i = j
    return ranks


def _rank_transform_by_date(rows_by_date, feature_names):
    """仅用当日截面将每个特征映射为居中百分位排名 [-0.5, +0.5]，不跨日借用分布。"""
    ranked = {}
    for day, rows in rows_by_date.items():
        m = len(rows)
        per_row = [{} for _ in range(m)]
        denom = float(m - 1) if m > 1 else 1.0
        for name in feature_names:
            vals = [float(r[name]) for r in rows]
            avg_r = _average_ranks(vals)
            for idx in range(m):
                per_row[idx][name] = (avg_r[idx] / denom - 0.5) if m > 1 else 0.0
        for r, feat_map in zip(rows, per_row):
            ranked[(day, r['code'])] = feat_map
    return ranked


def _solve_linear_system(matrix, rhs):
    d = len(rhs)
    aug = [list(matrix[i]) + [rhs[i]] for i in range(d)]
    for col in range(d):
        pivot = max(range(col, d), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-15:
            return [0.0] * d
        if pivot != col:
            aug[col], aug[pivot] = aug[pivot], aug[col]
        piv_val = aug[col][col]
        for j in range(col, d + 1):
            aug[col][j] /= piv_val
        for r in range(d):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, d + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][d] for i in range(d)]


def _fit_rank_ridge(train_rows, ranked_map, feature_names, *, l2=RIDGE_LAMBDA):
    """预登记挑战模型：在训练折截面百分位排名特征上拟合联合 Ridge（固定 λ=0.1）。"""
    n = len(train_rows)
    d = len(feature_names)
    y = [float(r['target_excess']) for r in train_rows]
    y_mean = mean(y)
    xtx = [[0.0] * d for _ in range(d)]
    xty = [0.0] * d
    for r, yv in zip(train_rows, y):
        fmap = ranked_map[(r['date'], r['code'])]
        xv = [fmap[name] for name in feature_names]
        yc = yv - y_mean
        for i in range(d):
            xty[i] += xv[i] * yc
            xi = xv[i]
            for j in range(i, d):
                xtx[i][j] += xi * xv[j]
    reg = l2 * n
    for i in range(d):
        xtx[i][i] += reg
        for j in range(i):
            xtx[i][j] = xtx[j][i]
    weights = _solve_linear_system(xtx, xty)
    return y_mean, tuple(zip(feature_names, weights))


def _predict_rank_ridge(row, ranked_map, y_mean, weighted_features):
    fmap = ranked_map[(row['date'], row['code'])]
    return y_mean + sum(fmap[name] * w for name, w in weighted_features)


def _spearman_ic(scores_by_code, targets_by_code):
    codes = [c for c in scores_by_code if c in targets_by_code]
    if len(codes) < 3:
        return None
    rs = _average_ranks([scores_by_code[c] for c in codes])
    rt = _average_ranks([targets_by_code[c] for c in codes])
    ms, mt = mean(rs), mean(rt)
    num = sum((a - ms) * (b - mt) for a, b in zip(rs, rt))
    ds = sum((a - ms) ** 2 for a in rs) ** 0.5
    dt = sum((b - mt) ** 2 for b in rt) ** 0.5
    if ds == 0.0 or dt == 0.0:
        return None
    return num / (ds * dt)


def _etf_regime(etf_series, eval_start):
    upto = [px for d, px in etf_series if d <= eval_start]
    if len(upto) < 21:
        return '样本不足', None, None
    ret20 = upto[-1] / upto[-21] - 1
    vol20 = pstdev(b / a - 1 for a, b in zip(upto[-21:-1], upto[-20:]))
    hist_vols = [
        pstdev(b / a - 1 for a, b in zip(upto[j - 20 : j], upto[j - 19 : j + 1]))
        for j in range(20, len(upto))
    ]
    trend = '上涨' if ret20 > 0.02 else ('下跌' if ret20 < -0.02 else '震荡')
    vol_tag = '高波动' if vol20 > median(hist_vols) else '低波动'
    return f'{trend}·{vol_tag}', ret20, vol20


def _replay_fold(
    sessions,
    test_dates,
    feature_by_date,
    scorer,
    horizon,
    *,
    stop_drawdown=None,
    affordable_only=False,
    eval_until=None,
):
    """在单折或连续样本外信号上独立回放，严格保持共同估值终点、完整缺价状态与首次止损触发归因。"""
    book = _Book(horizon)
    benchmark = _Book(None)
    signal_set = set(test_dates)
    last_signal = max(test_dates)
    first_day = test_dates[0]
    curve = []
    peak_adj = {}
    stop_first_trigger = {}
    stopped_legs = 0
    deferred_exit_events = 0
    incomplete_reason = None
    last_exit_date = None

    for session in sessions:
        day = session['date']
        if day < first_day:
            continue
        members = {r['code']: r for r in session['stocks']}
        quotes = {r['code']: r for r in session['tracking_quotes']}
        quotes.update(members)
        etf = session['benchmark']
        missing_code = book.can_mark(quotes)
        if not _usable(etf) or missing_code is not None:
            incomplete_reason = f'{day} 持仓 {missing_code} 缺少有效跟踪报价' if missing_code is not None else f'{day} 缺少有效 ETF 基准报价'
            break
        etfs = {ETF: etf}
        delisted_set = set(session['delisted_members'])

        if stop_drawdown is not None and book.active is not None and book.active['status'] != 'pending':
            for code, pos in list(book.holdings.items()):
                due_by_horizon = pos['sessions'] >= horizon
                triggered_by_stop = code in stop_first_trigger
                if not due_by_horizon and not triggered_by_stop:
                    continue
                bar, leg = quotes[code], pos['leg']
                reason = _open_block(bar, 'sell', day)
                if reason is not None:
                    leg['events'].append(dict(date=day, reason=reason))
                    deferred_exit_events += 1
                    continue
                gross = round(pos['units'] * bar['adjusted_close'] * bar['open'] / bar['close'], 2)
                fee = _fee(gross)
                profit = round(gross - fee - pos['cost'], 2)
                book.cash = round(book.cash + gross - fee, 2)
                # 首次触发止损后即使遇连续跌停顺延至到期日才卖出，仍保留首次止损触发归因与触发日。
                trigger_kind = 'drawdown_stop' if triggered_by_stop else 'horizon'
                trigger_day = stop_first_trigger[code] if triggered_by_stop else day
                leg.update(
                    status='closed', exit_date=day, exit_price=bar['open'], sell_fee=fee,
                    profit=profit, net_return=profit / pos['cost'],
                    first_trigger_date=trigger_day, exit_trigger=trigger_kind,
                )
                if triggered_by_stop:
                    stopped_legs += 1
                del book.holdings[code]
                peak_adj.pop(code, None)
                stop_first_trigger.pop(code, None)
            if not book.holdings:
                book.realized = book.cash
                book.active.update(status='closed' if book.active['entry_date'] else 'unfilled', exit_date=day,
                                   end_equity=book.cash, net_return=book.cash / book.active['start_equity'] - 1)
                last_exit_date = day
                book.active = None
        else:
            prev_active = book.active
            prev_events = sum(len(pos['leg']['events']) for pos in book.holdings.values())
            book.open(day, quotes, members, delisted_set)
            after_events = sum(len(pos['leg']['events']) for pos in book.holdings.values())
            deferred_exit_events += max(0, after_events - prev_events)
            if prev_active is not None and book.active is None:
                last_exit_date = day

        benchmark.open(day, etfs, etfs)
        strat_eq = book.close(quotes)
        bench_eq = benchmark.close(etfs)
        curve.append(dict(date=day, strategy_equity=strat_eq, benchmark_equity=bench_eq))

        if stop_drawdown is not None:
            # 仅依据当日收盘后的后复权净值更新持仓高点并判定次日开盘止损触发，不读未来价格。
            for code in list(book.holdings):
                adj_c = quotes[code]['adjusted_close']
                hi = max(peak_adj[code], adj_c) if code in peak_adj else adj_c
                peak_adj[code] = hi
                if hi > 0 and (1.0 - adj_c / hi) >= stop_drawdown and code not in stop_first_trigger:
                    stop_first_trigger[code] = day

        if day == first_day:
            benchmark.plan(day, [dict(code=ETF, rank=1, name='沪深300ETF', reason='75%预算买入持有')], etfs, .75)
        elif not benchmark.holdings:
            incomplete_reason = f'{day} 基准 ETF 首个开盘未能建仓'
            break

        if day in signal_set and day in feature_by_date:
            scored = []
            for row in feature_by_date[day]:
                scored.append(dict(code=row['code'], name=row['name'], score=scorer(row),
                                   factors={k: row[k] for k in FEATURES}, reason='滚动样本外模型评分'))
            scored.sort(key=lambda p: (-p['score'], p['code']))
            if affordable_only:
                chosen = []
                cash_cents = _to_cents(book.cash)
                for item in scored:
                    c = item['code']
                    if c not in members:
                        continue
                    _, q = _size_buy(cash_cents, 0.25, _to_cents(members[c]['close']), c)
                    if q >= _min_buy_lot(c):
                        chosen.append(item)
                        if len(chosen) == 3:
                            break
                picks = [dict(p, rank=i) for i, p in enumerate(chosen, 1)]
            else:
                picks = [dict(p, rank=i) for i, p in enumerate(scored[:3], 1)]
            book.plan(day, picks, members, .25)

        if day >= last_signal and book.active is None and (eval_until is None or day >= eval_until):
            break

    if not curve:
        return dict(
            status='incomplete',
            incomplete_reason=incomplete_reason if incomplete_reason is not None else '评估期内无可用交易日',
            eval_start=first_day,
            settled_end=None,
            exit_date=last_exit_date,
            last_markable_date=None,
            completed_periods=0,
            planned_legs=0,
            filled_legs=0,
            fill_rate=0.0,
            net_return=None,
            benchmark_return=None,
            excess_return=None,
            max_drawdown=None,
            stopped_legs=stopped_legs,
            deferred_exit_events=deferred_exit_events,
        )

    final = curve[-1]
    planned_legs = sum(len(p['legs']) for p in book.periods)
    filled_legs = sum(1 for p in book.periods for leg in p['legs'] if leg['quantity'] > 0)
    bm = book.metrics(final['strategy_equity'])
    bench_m = benchmark.metrics(final['benchmark_equity'])
    if incomplete_reason is not None:
        return dict(
            status='incomplete',
            incomplete_reason=incomplete_reason,
            eval_start=first_day,
            settled_end=None,
            exit_date=last_exit_date,
            last_markable_date=final['date'],
            completed_periods=bm['completed'],
            planned_legs=planned_legs,
            filled_legs=filled_legs,
            fill_rate=filled_legs / planned_legs if planned_legs else 0.0,
            net_return=None,
            benchmark_return=None,
            excess_return=None,
            max_drawdown=None,
            stopped_legs=stopped_legs,
            deferred_exit_events=deferred_exit_events,
        )
    if eval_until is not None and final['date'] < eval_until:
        return dict(
            status='incomplete',
            incomplete_reason=f'有效行情截断于 {final["date"]}，早于共同估值日 {eval_until}',
            eval_start=first_day,
            settled_end=None,
            exit_date=last_exit_date,
            last_markable_date=final['date'],
            completed_periods=bm['completed'],
            planned_legs=planned_legs,
            filled_legs=filled_legs,
            fill_rate=filled_legs / planned_legs if planned_legs else 0.0,
            net_return=None,
            benchmark_return=None,
            excess_return=None,
            max_drawdown=None,
            stopped_legs=stopped_legs,
            deferred_exit_events=deferred_exit_events,
        )
    status = 'complete' if book.active is None else 'unsettled_at_end'
    return dict(
        status=status,
        incomplete_reason=None if status == 'complete' else f'截至 {final["date"]} 仍有延期持仓未平仓，按收盘市值列示',
        eval_start=first_day,
        settled_end=final['date'],
        exit_date=last_exit_date if last_exit_date is not None else final['date'],
        last_markable_date=final['date'],
        completed_periods=bm['completed'],
        planned_legs=planned_legs,
        filled_legs=filled_legs,
        fill_rate=filled_legs / planned_legs if planned_legs else 0.0,
        net_return=bm['marked_net_return'],
        benchmark_return=bench_m['marked_net_return'],
        excess_return=(final['strategy_equity'] - final['benchmark_equity']) / INITIAL,
        max_drawdown=bm['max_drawdown'],
        stopped_legs=stopped_legs,
        deferred_exit_events=deferred_exit_events,
    )


def _valuation_slices(rows):
    """按信号日当时可见 PE(TTM) 截面先定组，再附成熟收益标签与缺失数，避免未来缺标签改变其他股票分桶。"""
    bucket_order = ('PE<0（亏损单列）', '正PE低位三分位', '正PE中位三分位', '正PE高位三分位')
    stats = {b: {'total': 0, 'matured': [], 'missing': 0} for b in bucket_order}
    pos_by_day = defaultdict(list)
    for r in rows:
        if r['pe_ttm'] == '':
            continue
        pe = float(r['pe_ttm'])
        y = float(r['target_excess']) if r['target_excess'] != '' else None
        if pe < 0:
            stats['PE<0（亏损单列）']['total'] += 1
            if y is None:
                stats['PE<0（亏损单列）']['missing'] += 1
            else:
                stats['PE<0（亏损单列）']['matured'].append(y)
        elif pe > 0:
            pos_by_day[r['date']].append((pe, r['code'], y))
    for items in pos_by_day.values():
        items.sort(key=lambda t: (t[0], t[1]))
        n = len(items)
        if n < 3:
            continue
        c1, c2 = n // 3, (2 * n) // 3
        for bucket_name, chunk in (
            ('正PE低位三分位', items[:c1]),
            ('正PE中位三分位', items[c1:c2]),
            ('正PE高位三分位', items[c2:]),
        ):
            for _pe, _code, y in chunk:
                stats[bucket_name]['total'] += 1
                if y is None:
                    stats[bucket_name]['missing'] += 1
                else:
                    stats[bucket_name]['matured'].append(y)
    out = []
    for label in bucket_order:
        s = stats[label]
        vals = s['matured']
        out.append(dict(
            bucket=label,
            count=len(vals),
            total_count=s['total'],
            matured_count=len(vals),
            missing_label_count=s['missing'],
            mean_excess=mean(vals) if vals else None,
        ))
    return out


def _q25(vals):
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    return quantiles(vals, n=4, method='inclusive')[0]


def _build_rank_scorecard(
    dates, date_index, sessions_by_date, feature_by_date, test_clones_by_date,
    all_scheduled_dates, horizon, effective_end,
):
    """按信号日原始期限动量名次分组统计已到期样本表现与 10 万元账户可执行性，严格截止于 effective_end。"""
    mom_key = f'mom{horizon}'
    group_specs = (
        ('1-3', '第 1–3 名', 1, 3),
        ('4-10', '第 4–10 名', 4, 10),
        ('11-30', '第 11–30 名', 11, 30),
    )
    acc = {
        gid: dict(
            group=gid,
            label=glabel,
            rank_min=lo,
            rank_max=hi,
            scheduled_periods=0,
            matured_periods=0,
            unmatured_periods=0,
            total_slots=0,
            matured_count=0,
            period_beat_etf_count=0,
            stock_beat_etf_count=0,
            executable_100k_count=0,
            excess_values=[],
            period_means=[],
        )
        for gid, glabel, lo, hi in group_specs
    }
    top3_periods = []
    last_matured_signal = None

    for sig_d in all_scheduled_dates:
        rows = feature_by_date[sig_d] if sig_d in feature_by_date else []
        if not rows:
            continue
        ranked = sorted(rows, key=lambda r: (-float(r[mom_key]), r['code']))
        sig_members = {b['code']: b for b in sessions_by_date[sig_d]['stocks']}
        sig_idx = date_index[sig_d]
        entry_date = dates[sig_idx + 1] if sig_idx + 1 < len(dates) else None
        clones_for_day = test_clones_by_date[sig_d]

        for gid, _glabel, lo, hi in group_specs:
            st = acc[gid]
            st['scheduled_periods'] += 1
            chunk = ranked[lo - 1 : hi]
            period_excesses = []
            period_exec_100k = 0
            period_exit_dates = []
            picks = []
            for rank_no, row in enumerate(chunk, start=lo):
                code = row['code']
                st['total_slots'] += 1
                clone = clones_for_day[code] if code in clones_for_day else None
                matured = (
                    clone is not None
                    and clone['target_excess'] != ''
                    and clone['label_end'] != ''
                    and clone['label_end'] <= effective_end
                )
                sig_bar = sig_members[code] if code in sig_members else None
                qty_100k = 0
                if sig_bar is not None:
                    _, qty_100k = _size_buy(10_000_000, 0.25, _to_cents(sig_bar['close']), code)
                affordable_100k = qty_100k >= _min_buy_lot(code)
                exec_100k = bool(matured and affordable_100k)
                if exec_100k:
                    st['executable_100k_count'] += 1
                    period_exec_100k += 1
                if matured:
                    ex_val = float(clone['target_excess'])
                    st['matured_count'] += 1
                    st['excess_values'].append(ex_val)
                    period_excesses.append(ex_val)
                    period_exit_dates.append(clone['label_end'])
                    if ex_val > 0.0:
                        st['stock_beat_etf_count'] += 1
                if gid == '1-3':
                    picks.append(dict(
                        rank=rank_no,
                        code=code,
                        name=row['name'],
                        mom=round(float(row[mom_key]), 6),
                        matured=matured,
                        exit_date=clone['label_end'] if matured else None,
                        raw_net_return=round(float(clone['raw_net_return']), 6) if matured else None,
                        excess_return=round(float(clone['target_excess']), 6) if matured else None,
                        affordable_100k=affordable_100k,
                        executable_100k=exec_100k,
                    ))
            if period_excesses:
                st['matured_periods'] += 1
                p_mean = mean(period_excesses)
                st['period_means'].append(p_mean)
                if p_mean > 0.0:
                    st['period_beat_etf_count'] += 1
                if gid == '1-3':
                    if last_matured_signal is None or sig_d > last_matured_signal:
                        last_matured_signal = sig_d
            else:
                st['unmatured_periods'] += 1
                p_mean = None
            if gid == '1-3':
                top3_periods.append(dict(
                    signal_date=sig_d,
                    entry_date=entry_date,
                    exit_date=max(period_exit_dates) if period_exit_dates else None,
                    total_slots=len(chunk),
                    matured_count=len(period_excesses),
                    executable_100k_count=period_exec_100k,
                    mean_excess=round(p_mean, 6) if p_mean is not None else None,
                    beat_etf=(p_mean > 0.0) if p_mean is not None else None,
                    picks=picks,
                ))

    groups = []
    for gid, _glabel, _lo, _hi in group_specs:
        st = acc[gid]
        p_vals = st['period_means']
        q25 = _q25(p_vals)
        groups.append(dict(
            group=st['group'],
            label=st['label'],
            rank_min=st['rank_min'],
            rank_max=st['rank_max'],
            scheduled_periods=st['scheduled_periods'],
            matured_periods=st['matured_periods'],
            unmatured_periods=st['unmatured_periods'],
            total_slots=st['total_slots'],
            matured_count=st['matured_count'],
            period_beat_etf_count=st['period_beat_etf_count'],
            stock_beat_etf_count=st['stock_beat_etf_count'],
            executable_100k_count=st['executable_100k_count'],
            median_excess=round(median(p_vals), 6) if p_vals else None,
            q25_excess=round(q25, 6) if q25 is not None else None,
            mean_excess=round(mean(p_vals), 6) if p_vals else None,
        ))
    return dict(
        as_of=effective_end,
        horizon=horizon,
        scheduled_periods=len(all_scheduled_dates),
        matured_periods=groups[0]['matured_periods'] if groups else 0,
        last_matured_signal_date=last_matured_signal,
        groups=groups,
        periods=top3_periods,
        disclaimer='历史分组统计仅供核对同类排名过去表现与波动分布（相对同期 510300 ETF 扣费超额），不代表明日或单次推荐的上涨概率。',
    )


def walk_forward_summary(db, *, as_of, horizon=20):
    """锚定滚动样本外评估：每折统一共同估值终点与 ETF 基准、事前信号日环境、事前 PE 分桶、截面排名 Ridge 挑战与止损对照。"""
    if type(horizon) is not int or horizon not in (5, 20, 120):
        raise ValueError('仅支持5、20、120日模型')
    if not isinstance(as_of, str) or date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError('截止日期无效')
    dates = [r[0] for r in db.execute(
        'SELECT date FROM calendar,span WHERE date >= span.start AND date <= span."end" AND date <= ? ORDER BY date',
        (as_of,),
    )]
    if not dates:
        raise ValueError('截止日前没有可用的研究交易日')
    effective_end = dates[-1]
    fold_defs = _walk_forward_folds(dates, horizon)
    if not fold_defs:
        raise ValueError('截止日前还没有满 1 年（252个交易日）训练窗及至少 1 个完整滚动样本外评估期')

    date_index = {d: i for i, d in enumerate(dates)}
    all_test_dates = {dates[idx] for _, idxs, _ in fold_defs for idx in idxs}
    train_stride_dates = {dates[i] for i in range(0, len(dates) - horizon - 1, 5)}
    sample_dates = train_stride_dates | all_test_dates

    bars_by_date = {
        day_key: list(group)
        for day_key, group in groupby(iter_bars(db, end=effective_end), key=itemgetter('date'))
    }
    etf_series = []
    for day_key, day_bars in bars_by_date.items():
        for b in day_bars:
            if b['code'] == ETF and _positive(b['adjusted_close']):
                etf_series.append((day_key, b['adjusted_close']))
                break

    history = _History()
    bar_days = iter(bars_by_date.items())
    group = next(bar_days, None)
    sessions = []
    feature_by_date = {}
    labeled_train_rows = []
    labeled_test_rows = []
    test_clones_by_date = defaultdict(dict)
    test_targets_by_date = defaultdict(dict)
    test_raw_returns_by_date = defaultdict(list)
    entries = defaultdict(list)
    exits = defaultdict(list)
    carried_exits = []
    feature_stats = Counter()

    for session in iter_sessions(db, end=effective_end, bars_by_date=bars_by_date):
        day = session['date']
        sessions.append(session)
        while group is not None and group[0] <= day:
            history.append_day(*group)
            group = next(bar_days, None)
        if session['missing_members'] or session['snapshot_date'] > day:
            raise ValueError(f'{day} 名单或成分行情有缺口，无法运行滚动样本外评估')
        reference = session['benchmark']
        quotes = {b['code']: b for b in session['tracking_quotes']}
        members = {b['code']: b for b in session['stocks']}
        quotes.update(members)

        ref_buy_ok = _usable(reference) and _open_block(reference, 'buy', day) is None
        for row, due in entries.pop(day, ()):
            code = row['code']
            stock = members[code] if code in members else None
            if ref_buy_ok and stock is not None and _usable(stock) and _open_block(stock, 'buy', day) is None:
                exits[due].append((row, due, _adj_open(stock), _adj_open(reference)))
        due_now = exits.pop(day, [])
        if due_now:
            carried_exits.extend(due_now)
        if carried_exits:
            ref_usable = _usable(reference)
            ref_sell_ok = ref_usable and _open_block(reference, 'sell', day) is None
            still_open = []
            for row, due, price, base in carried_exits:
                code = row['code']
                stock = quotes[code] if code in quotes else None
                if stock is None or not _usable(stock) or not ref_usable:
                    continue
                if ref_sell_ok and _open_block(stock, 'sell', day) is None:
                    stock_ret = (_adj_open(stock) / price) * .999 / 1.001 - 1.0
                    ref_ret = (_adj_open(reference) / base) * .999 / 1.001 - 1.0
                    row['target_excess'] = stock_ret - ref_ret
                    row['raw_net_return'] = stock_ret
                    row['label_end'] = day
                else:
                    still_open.append((row, due, price, base))
            carried_exits = still_open

        if day not in sample_dates:
            continue
        if history.date != day:
            raise ValueError(f'{day} 缺少特征行情')
        rows = _feature_rows(session, history, stats=feature_stats)
        if not rows:
            continue
        feature_by_date[day] = rows
        idx = date_index[day]
        if idx + horizon + 1 < len(dates):
            entry_day = dates[idx + 1]
            due_day = dates[idx + horizon + 1]
            for row in rows:
                clone = dict(row, label_end='', target_excess='', raw_net_return='')
                entries[entry_day].append((clone, due_day))
                if day in train_stride_dates:
                    labeled_train_rows.append(clone)
                if day in all_test_dates:
                    labeled_test_rows.append(clone)
                    test_clones_by_date[day][clone['code']] = clone

    for row in labeled_test_rows:
        if row['target_excess'] != '':
            test_targets_by_date[row['date']][row['code']] = float(row['target_excess'])
            test_raw_returns_by_date[row['date']].append(float(row['raw_net_return']))

    sessions_by_date = {s['date']: s for s in sessions}
    ranked_map = _rank_transform_by_date(feature_by_date, FEATURES)

    extra_arm_specs = (
        ('rank_ridge_6f', f'预登记挑战：截面百分位排名+联合Ridge(λ={RIDGE_LAMBDA})'),
        ('affordable_6f', '6因子同分按25%上限收盘可买递补'),
        ('momentum_raw', f'基线：{horizon}日价格动量'),
    )
    all_arm_labels = {arm_id: label for arm_id, label, _ in ABLATION_ARMS}
    for arm_id, label in extra_arm_specs:
        all_arm_labels[arm_id] = label

    arm_fold_results = {arm_id: [] for arm_id in all_arm_labels}
    ic_completed_folds = {'full_6f': [], 'rank_ridge_6f': [], 'momentum_raw': []}
    ic_all_scheduled = {'full_6f': [], 'rank_ridge_6f': [], 'momentum_raw': []}
    fold_reports = []
    incomplete_folds = []
    combined_scores = {}
    combined_test_dates = []
    all_scheduled_scores_6f = {}
    all_scheduled_dates = []
    all_scheduled_max_end = None
    mom_key = f'mom{horizon}'
    max_nominal_end = None

    for fold_no, (split_idx, test_idxs, nominal_end) in enumerate(fold_defs, start=1):
        eval_start = dates[split_idx]
        test_dates = [dates[i] for i in test_idxs if dates[i] in feature_by_date]
        if not test_dates:
            continue
        # 严格过滤：仅使用实际卖出结算日 label_end < eval_start 的训练行，标准化与排名参数只在当前训练折内估算。
        train_k = [r for r in labeled_train_rows if r['target_excess'] != '' and r['label_end'] < eval_start]
        if not train_k:
            continue
        train_through = max(r['label_end'] for r in train_k)
        if all_scheduled_max_end is None or nominal_end > all_scheduled_max_end:
            all_scheduled_max_end = nominal_end
        start_regime, etf_ret20, etf_vol20 = _etf_regime(etf_series, eval_start)
        signal_regimes = []
        regime_counter = Counter()
        for sig_d in test_dates:
            sig_reg, _, _ = _etf_regime(etf_series, sig_d)
            signal_regimes.append(dict(date=sig_d, regime=sig_reg))
            regime_counter[sig_reg] += 1
        regime_summary = ' / '.join(f'{k}×{v}' for k, v in regime_counter.most_common())

        fitted_arms = {arm_id: _fit_linear(train_k, feats) for arm_id, _, feats in ABLATION_ARMS}
        y_m6, p6 = fitted_arms['full_6f']
        rr_mean, rr_weights = _fit_rank_ridge(train_k, ranked_map, FEATURES, l2=RIDGE_LAMBDA)

        fold_scores_6f = {}
        fold_ic_vals = {'full_6f': [], 'rank_ridge_6f': [], 'momentum_raw': []}
        for d in test_dates:
            scores_6f = {r['code']: _predict_linear(r, y_m6, p6) for r in feature_by_date[d]}
            scores_rr = {r['code']: _predict_rank_ridge(r, ranked_map, rr_mean, rr_weights) for r in feature_by_date[d]}
            scores_mom = {r['code']: float(r[mom_key]) for r in feature_by_date[d]}
            fold_scores_6f[d] = scores_6f
            all_scheduled_scores_6f[d] = scores_6f
            all_scheduled_dates.append(d)
            targets = test_targets_by_date[d]
            if targets:
                for key_ic, sc_map in (('full_6f', scores_6f), ('rank_ridge_6f', scores_rr), ('momentum_raw', scores_mom)):
                    ic_val = _spearman_ic(sc_map, targets)
                    if ic_val is not None:
                        ic_all_scheduled[key_ic].append(ic_val)
                        fold_ic_vals[key_ic].append(ic_val)

        scorers = {}
        for arm_id, _label, _feats in ABLATION_ARMS:
            ym, pm = fitted_arms[arm_id]
            scorers[arm_id] = (lambda r, y0=ym, p0=pm: _predict_linear(r, y0, p0), False)
        scorers['rank_ridge_6f'] = (lambda r, rm=rr_mean, rw=rr_weights: _predict_rank_ridge(r, ranked_map, rm, rw), False)
        scorers['affordable_6f'] = (lambda r, y0=y_m6, p0=p6: _predict_linear(r, y0, p0), True)
        scorers['momentum_raw'] = (lambda r: float(r[mom_key]), False)

        pass1 = {
            arm_id: _replay_fold(
                sessions, test_dates, feature_by_date, fn, horizon,
                affordable_only=aff, eval_until=nominal_end,
            )
            for arm_id, (fn, aff) in scorers.items()
        }
        valid_ends = [
            res['settled_end'] for res in pass1.values()
            if res['status'] != 'incomplete' and res['settled_end'] is not None
        ]
        if not valid_ends or pass1['full_6f']['status'] == 'incomplete' or pass1['momentum_raw']['status'] == 'incomplete':
            if pass1['full_6f']['incomplete_reason'] is not None:
                reason = pass1['full_6f']['incomplete_reason']
            elif pass1['momentum_raw']['incomplete_reason'] is not None:
                reason = pass1['momentum_raw']['incomplete_reason']
            else:
                reason = '折内行情不完整'
            incomplete_folds.append(dict(
                fold=fold_no,
                eval_start=eval_start,
                signal_count=len(test_dates),
                last_markable_date=pass1['full_6f']['last_markable_date'],
                reason=reason,
            ))
            continue

        # 同一折内所有方案严格对齐到同一个共同估值日 common_end，确保同期 ETF 基准逐分一致。
        common_end = max([nominal_end, *valid_ends])
        if max_nominal_end is None or common_end > max_nominal_end:
            max_nominal_end = common_end
        if all_scheduled_max_end is None or common_end > all_scheduled_max_end:
            all_scheduled_max_end = common_end
        aligned = {}
        for arm_id, res in pass1.items():
            if res['status'] == 'incomplete':
                aligned[arm_id] = res
            elif res['settled_end'] != common_end:
                fn, aff = scorers[arm_id]
                aligned[arm_id] = _replay_fold(
                    sessions, test_dates, feature_by_date, fn, horizon,
                    affordable_only=aff, eval_until=common_end,
                )
            else:
                aligned[arm_id] = res

        if aligned['full_6f']['status'] == 'incomplete' or aligned['momentum_raw']['status'] == 'incomplete':
            if aligned['full_6f']['incomplete_reason'] is not None:
                reason = aligned['full_6f']['incomplete_reason']
            elif aligned['momentum_raw']['incomplete_reason'] is not None:
                reason = aligned['momentum_raw']['incomplete_reason']
            else:
                reason = '延长至共同终点期间缺报价'
            incomplete_folds.append(dict(
                fold=fold_no,
                eval_start=eval_start,
                signal_count=len(test_dates),
                last_markable_date=aligned['full_6f']['last_markable_date'],
                reason=reason,
            ))
            continue

        for d in test_dates:
            combined_scores[d] = fold_scores_6f[d]
            combined_test_dates.append(d)
        for key_ic, vals in fold_ic_vals.items():
            ic_completed_folds[key_ic].extend(vals)

        for arm_id, res in aligned.items():
            if res['status'] != 'incomplete':
                arm_fold_results[arm_id].append(res)

        ew_factor = 1.0
        ew_periods = 0
        for d in test_dates:
            vals = test_raw_returns_by_date[d]
            if vals:
                ew_factor *= 1.0 + mean(vals)
                ew_periods += 1
        equal_weight_ret = (ew_factor - 1.0) if ew_periods > 0 else None

        full_fold = aligned['full_6f']
        mom_fold = aligned['momentum_raw']
        rr_fold = aligned['rank_ridge_6f']
        aff_fold = aligned['affordable_6f']
        fold_reports.append(dict(
            fold=fold_no,
            status=full_fold['status'],
            train_rows=len(train_k),
            train_label_through=train_through,
            eval_start=eval_start,
            settled_end=common_end,
            last_markable_date=full_fold['last_markable_date'],
            regime=regime_summary,
            start_regime=start_regime,
            signal_regimes=signal_regimes,
            etf_ret20=etf_ret20,
            etf_vol20=etf_vol20,
            signal_count=len(test_dates),
            completed_periods=full_fold['completed_periods'],
            planned_legs=full_fold['planned_legs'],
            filled_legs=full_fold['filled_legs'],
            fill_rate=full_fold['fill_rate'],
            net_return=full_fold['net_return'],
            rank_ridge_return=rr_fold['net_return'] if rr_fold['status'] != 'incomplete' else None,
            affordable_return=aff_fold['net_return'] if aff_fold['status'] != 'incomplete' else None,
            equal_weight_return=equal_weight_ret,
            benchmark_return=full_fold['benchmark_return'],
            excess_return=full_fold['excess_return'],
            momentum_return=mom_fold['net_return'],
            max_drawdown=full_fold['max_drawdown'],
            positive_net=full_fold['net_return'] > 0,
            beat_benchmark=full_fold['excess_return'] > 0,
        ))

    if not fold_reports:
        raise ValueError('截止日前没有可完成的滚动样本外评估折')

    def _summarize_arm(arm_id, label, items):
        planned = sum(x['planned_legs'] for x in items)
        filled = sum(x['filled_legs'] for x in items)
        return dict(
            id=arm_id,
            label=label,
            folds=len(items),
            completed_periods=sum(x['completed_periods'] for x in items),
            planned_legs=planned,
            filled_legs=filled,
            positive_folds=sum(1 for x in items if x['net_return'] > 0),
            beat_benchmark_folds=sum(1 for x in items if x['excess_return'] > 0),
            mean_net_return=mean(x['net_return'] for x in items),
            mean_benchmark_return=mean(x['benchmark_return'] for x in items),
            mean_excess_return=mean(x['excess_return'] for x in items),
            worst_drawdown=max(x['max_drawdown'] for x in items),
            mean_fill_rate=mean(x['fill_rate'] for x in items),
            pooled_fill_rate=(filled / planned) if planned else 0.0,
        )

    ordered_arm_ids = [arm_id for arm_id, _, _ in ABLATION_ARMS] + [arm_id for arm_id, _ in extra_arm_specs]
    arms = [_summarize_arm(arm_id, all_arm_labels[arm_id], arm_fold_results[arm_id])
            for arm_id in ordered_arm_ids if arm_fold_results[arm_id]]

    # 同步给出「完整折条件口径」与「全计划信号连续账户口径」退出对比，防止跳过缺报价未完成折造成连续账户完整错觉。
    combined_test_dates = sorted(set(combined_test_dates))
    all_scheduled_dates_sorted = sorted(set(all_scheduled_dates))
    exit_fixed = _replay_fold(
        sessions, combined_test_dates, feature_by_date,
        lambda r: combined_scores[r['date']][r['code']], horizon, stop_drawdown=None, eval_until=max_nominal_end,
    )
    exit_stop = _replay_fold(
        sessions, combined_test_dates, feature_by_date,
        lambda r: combined_scores[r['date']][r['code']], horizon, stop_drawdown=0.10, eval_until=max_nominal_end,
    )
    if (exit_fixed['status'] != 'incomplete' and exit_stop['status'] != 'incomplete'
            and exit_fixed['settled_end'] is not None and exit_stop['settled_end'] is not None):
        common_exit_end = max(exit_fixed['settled_end'], exit_stop['settled_end'])
        if exit_fixed['settled_end'] != common_exit_end:
            exit_fixed = _replay_fold(
                sessions, combined_test_dates, feature_by_date,
                lambda r: combined_scores[r['date']][r['code']], horizon, stop_drawdown=None, eval_until=common_exit_end,
            )
        if exit_stop['settled_end'] != common_exit_end:
            exit_stop = _replay_fold(
                sessions, combined_test_dates, feature_by_date,
                lambda r: combined_scores[r['date']][r['code']], horizon, stop_drawdown=0.10, eval_until=common_exit_end,
            )
    else:
        common_exit_end = max_nominal_end

    if all_scheduled_dates_sorted == combined_test_dates:
        all_sched_fixed = exit_fixed
        all_sched_stop = exit_stop
        all_sched_end = common_exit_end
    else:
        all_sched_fixed = _replay_fold(
            sessions, all_scheduled_dates_sorted, feature_by_date,
            lambda r: all_scheduled_scores_6f[r['date']][r['code']], horizon, stop_drawdown=None, eval_until=all_scheduled_max_end,
        )
        all_sched_stop = _replay_fold(
            sessions, all_scheduled_dates_sorted, feature_by_date,
            lambda r: all_scheduled_scores_6f[r['date']][r['code']], horizon, stop_drawdown=0.10, eval_until=all_scheduled_max_end,
        )
        all_sched_end = all_scheduled_max_end

    exit_comparison = dict(
        signal_source='walk_forward_full_6f',
        scope='completed_folds_conditional',
        signal_count=len(combined_test_dates),
        common_end=common_exit_end,
        fixed_exit=exit_fixed,
        drawdown_stop_10pct=exit_stop,
        all_scheduled_continuous=dict(
            scope='all_scheduled_continuous',
            signal_count=len(all_scheduled_dates_sorted),
            target_end=all_sched_end,
            fixed_exit=all_sched_fixed,
            drawdown_stop_10pct=all_sched_stop,
        ),
        note='完整折条件口径与全计划连续账户口径并列披露：固定到期在持满观察期后次日开盘退出；止损规则仅在当日收盘自持仓最高后复权收盘回撤满10%后，于次个可卖开盘执行（停牌或跌停顺延且保留首次触发归因），提前卖出后的资金按零收益现金持有至共同估值日。',
    )

    rank_scorecard = _build_rank_scorecard(
        dates, date_index, sessions_by_date, feature_by_date, test_clones_by_date,
        all_scheduled_dates_sorted, horizon, effective_end,
    )

    matured_test_rows = sum(1 for r in labeled_test_rows if r['target_excess'] != '')
    ew_fold_rets = [f['equal_weight_return'] for f in fold_reports if f['equal_weight_return'] is not None]
    diagnostics = dict(
        protocol_kind='anchored_walk_forward',
        protocol_note='锚定 252 日最小训练窗逐折重训，与导出训练包的单次 70/30 留出及日报 3 动量挑战模型分开标注。',
        scheduled_signals=len(all_scheduled_dates_sorted),
        independent_signals=len(combined_test_dates),
        test_rows_total=len(labeled_test_rows),
        matured_label_rows=matured_test_rows,
        missing_label_rows=len(labeled_test_rows) - matured_test_rows,
        rank_ic_by_arm={
            k: (round(mean(v), 6) if v else None) for k, v in ic_completed_folds.items()
        },
        rank_ic_signal_counts={k: len(v) for k, v in ic_completed_folds.items()},
        rank_ic_all_scheduled={
            k: (round(mean(v), 6) if v else None) for k, v in ic_all_scheduled.items()
        },
        rank_ic_all_scheduled_counts={k: len(v) for k, v in ic_all_scheduled.items()},
        equal_weight_benchmark=dict(
            label='本地计算的当期合格成分等权（每期全额等权复利）',
            mean_fold_return=mean(ew_fold_rets) if ew_fold_rets else None,
        ),
        feature_coverage=dict(
            tradable_non_st=feature_stats['tradable_non_st'],
            included=feature_stats['included'],
            missing_liquidity_rows=feature_stats['missing_liquidity'],
            insufficient_history_rows=feature_stats['insufficient_history'],
        ),
    )

    return dict(
        status='ready',
        protocol_kind='anchored_walk_forward',
        rule_version=RULE_VERSION,
        as_of=as_of,
        effective_end=effective_end,
        horizon=horizon,
        features=list(FEATURES),
        feature_definitions=FEATURE_DEFINITIONS,
        folds=fold_reports,
        incomplete_folds=incomplete_folds,
        arms=arms,
        rank_scorecard=rank_scorecard,
        valuation_slices=_valuation_slices(labeled_test_rows),
        valuation_note=VALUATION_NOTE,
        exit_comparison=exit_comparison,
        diagnostics=diagnostics,
        forward_periods=0,
    )
