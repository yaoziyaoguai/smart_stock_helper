"""可替换预测器的历史研究。服务端读取预测分数并从研究库独立撮合。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from datetime import date
from itertools import groupby
from math import fsum, isfinite, sqrt
from operator import itemgetter
from pathlib import Path
from statistics import StatisticsError, fmean, quantiles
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

_CANONICAL_JSON_ENCODE = json.JSONEncoder(
    sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False
).encode
_REPLAY_ROW_GETTER = itemgetter(
    'code', 'open', 'high', 'low', 'close', 'previous_close',
    'adjusted_close', 'back_adjust_factor', 'tradable', 'is_st', 'volume',
)
_CODE_GETTER = itemgetter('code')
_DATE_GETTER = itemgetter('date')


def _fast_median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    mid = n >> 1
    return s[mid] if (n & 1) else (s[mid - 1] + s[mid]) / 2.0


def _fast_pstdev(vals: list[float]) -> float:
    """高精度总体标准差计算（对齐 statistics.pstdev 空序列异常、常量零方差与 fsum 精确求和）。"""
    n = len(vals)
    if n == 0:
        raise StatisticsError('pstdev requires at least one data point')
    x0 = vals[0]
    if n == 1 or all(v == x0 for v in vals):
        return 0.0
    m = fsum(vals) / n
    return sqrt(fsum((v - m) * (v - m) for v in vals) / n)


def _csv(columns, rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(columns)
    if rows:
        if len(columns) == 1:
            col0 = columns[0]
            writer.writerows((r[col0],) for r in rows)
        else:
            getter = itemgetter(*columns)
            writer.writerows(map(getter, rows))
    return stream.getvalue().encode()


def _json(value):
    return _CANONICAL_JSON_ENCODE(value).encode()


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
    hist_idx = history.index
    slots = history._slots
    day = session['date']
    inc_tradable = 0
    inc_insuff = 0
    inc_miss_liq = 0
    inc_included = 0

    for bar in sorted(session['stocks'], key=_CODE_GETTER):
        if bar['is_st'] or not bar['tradable'] or bar['volume'] <= 0 or not _usable(bar):
            continue
        inc_tradable += 1
        code = bar['code']
        slot = slots.get(code)
        if slot is None or slot[3] != hist_idx or len(slot[0]) < 121:
            inc_insuff += 1
            continue
        amt_today = bar.get('amount')
        turn_today = bar.get('turnover')
        if not _positive(amt_today) or not _positive(turn_today):
            inc_miss_liq += 1
            continue
        a_dq = slot[1]
        t_dq = slot[2]
        if len(a_dq) < 20 or len(t_dq) < 20:
            inc_insuff += 1
            continue
        active_amounts = [x for x in a_dq if x is not None]
        active_turns = [x for x in t_dq if x is not None]
        # 20日窗口内至少需 10 个有效可交易日，避免刚复牌首日扭曲中位数基准。
        if len(active_amounts) < 10 or len(active_turns) < 10:
            inc_insuff += 1
            continue
        inc_included += 1
        p = slot[0]
        p_end = p[-1]
        pe_val = bar.get('pe_ttm')
        pb_val = bar.get('pb')
        rows.append({
            'date': day,
            'code': code,
            'name': bar['name'],
            'mom5': p_end / p[-6] - 1.0,
            'mom20': p_end / p[-21] - 1.0,
            'mom120': p_end / p[-121] - 1.0,
            'drawdown20': _drawdown(p[-21:]),
            'amount_med20': _fast_median(active_amounts) / 1e8,
            'turnover_rel20': turn_today / _fast_median(active_turns),
            'pe_ttm': '' if pe_val is None else pe_val,
            'pb': '' if pb_val is None else pb_val,
            'pe_negative': '' if pe_val is None else (1 if pe_val < 0 else 0),
        })

    if stats is not None:
        if inc_tradable:
            stats['tradable_non_st'] += inc_tradable
        if inc_insuff:
            stats['insufficient_history'] += inc_insuff
        if inc_miss_liq:
            stats['missing_liquidity'] += inc_miss_liq
        if inc_included:
            stats['included'] += inc_included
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
        for day_key, group in groupby(iter_bars(db, end=effective_end), key=_DATE_GETTER)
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
            replay_rows.sort(key=_CODE_GETTER)
            replay_digest.update(_json([_REPLAY_ROW_GETTER(b) for b in replay_rows]))
        if day < evaluation_start:
            ref_buy_ok = _usable(reference) and _open_block(reference, 'buy', day) is None
            for row, due in entries.pop(day, ()):
                code = row['code']
                stock = members.get(code)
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
                ref_adj_open = _adj_open(reference) if ref_sell_ok else 0.0
                still_open = []
                for row, due, price, base in carried_exits:
                    code = row['code']
                    stock = quotes.get(code)
                    if stock is None or not _usable(stock):
                        row['label_status'] = 'exit_missing_quote'
                    elif not ref_usable:
                        row['label_status'] = 'benchmark_blocked'
                    elif ref_sell_ok and _open_block(stock, 'sell', day) is None:
                        row['target_excess'] = (_adj_open(stock)/price - ref_adj_open/base)*.999/1.001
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
            day_entries = entries[entry]
            for row in rows:
                row['label_end'] = end
                row['label_status'] = ''
                row['target_excess'] = ''
                day_entries.append((row,end))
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
    mom_col = f"mom{manifest['horizon']}"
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
            day_scores = scores[day]
            day_feats = features[day]
            for name,b in books.items():
                is_model = name == 'model'
                reason_txt = '上传模型分数排序' if is_model else '同一合格名单的期限涨幅排序'
                picks = []
                for row in day_feats:
                    code = row['code']
                    value = day_scores[code] if is_model else row[mom_col]
                    picks.append(dict(
                        code=code, name=row['name'], score=value,
                        factors={k: row[k] for k in FEATURES}, reason=reason_txt,
                    ))
                picks.sort(key=lambda p:(-p['score'],p['code']))
                picks=[dict(p,rank=i) for i,p in enumerate(picks[:3],1)]
                if day in dates:
                    b.plan(day,picks,members,.25)
                if day==last and is_model:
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
    y_mean = fmean(y)
    yc = [t - y_mean for t in y]
    params = {}
    for name in feature_names:
        x = [float(r[name]) for r in train_rows]
        x0 = x[0]
        if all(v == x0 for v in x):
            params[name] = (x0, 0.0)
            continue
        center = fmean(x)
        var_acc = 0.0
        cov_acc = 0.0
        for v, t_c in zip(x, yc):
            dx = v - center
            var_acc += dx * dx
            cov_acc += dx * t_c
        slope = (cov_acc / var_acc) if var_acc > 0.0 else 0.0
        params[name] = (center, slope)
    return y_mean, params


def _average_ranks(values):
    """返回与 values 等长的平均秩（0-based），并列值取平均名次。"""
    n = len(values)
    order = sorted(range(n), key=values.__getitem__)
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        vi = values[order[i]]
        while j < n and values[order[j]] == vi:
            j += 1
        avg = (i + j - 1) * 0.5
        for k in range(i, j):
            ranks[order[k]] = avg
        i = j
    return ranks


def _rank_transform_6f_tuples(rows_by_date):
    """零哈希查找版截面百分位排名：按 FEATURES 顺序直接生成紧凑 6 元组 float。"""
    ranked_vecs = {}
    f0, f1, f2, f3, f4, f5 = FEATURES
    for day, rows in rows_by_date.items():
        m = len(rows)
        if m > 1:
            denom = float(m - 1)
            cols = []
            for fname in (f0, f1, f2, f3, f4, f5):
                avg_r = _average_ranks([float(r[fname]) for r in rows])
                cols.append([rv / denom - 0.5 for rv in avg_r])
            c0, c1, c2, c3, c4, c5 = cols
            for idx, r in enumerate(rows):
                ranked_vecs[(day, r['code'])] = (c0[idx], c1[idx], c2[idx], c3[idx], c4[idx], c5[idx])
        else:
            zero6 = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            for r in rows:
                ranked_vecs[(day, r['code'])] = zero6
    return ranked_vecs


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
        row_col = aug[col]
        for j in range(col, d + 1):
            row_col[j] /= piv_val
        for r in range(d):
            if r == col:
                continue
            row_r = aug[r]
            factor = row_r[col]
            if factor == 0.0:
                continue
            for j in range(col, d + 1):
                row_r[j] -= factor * row_col[j]
    return [aug[i][d] for i in range(d)]


def _fit_rank_ridge_6f_vec(train_rows, ranked_vecs, *, l2=RIDGE_LAMBDA):
    """展开式 6 维截面排名 Ridge 拟合：消除内层字典键哈希与临时列表分配。"""
    n = len(train_rows)
    y = [float(r['target_excess']) for r in train_rows]
    y_mean = fmean(y)
    xtx = [[0.0] * 6 for _ in range(6)]
    r0, r1, r2, r3, r4, r5 = xtx
    b0 = b1 = b2 = b3 = b4 = b5 = 0.0
    for r, yv in zip(train_rows, y):
        x0, x1, x2, x3, x4, x5 = ranked_vecs[(r['date'], r['code'])]
        yc = yv - y_mean
        b0 += x0 * yc
        b1 += x1 * yc
        b2 += x2 * yc
        b3 += x3 * yc
        b4 += x4 * yc
        b5 += x5 * yc
        r0[0] += x0 * x0; r0[1] += x0 * x1; r0[2] += x0 * x2; r0[3] += x0 * x3; r0[4] += x0 * x4; r0[5] += x0 * x5
        r1[1] += x1 * x1; r1[2] += x1 * x2; r1[3] += x1 * x3; r1[4] += x1 * x4; r1[5] += x1 * x5
        r2[2] += x2 * x2; r2[3] += x2 * x3; r2[4] += x2 * x4; r2[5] += x2 * x5
        r3[3] += x3 * x3; r3[4] += x3 * x4; r3[5] += x3 * x5
        r4[4] += x4 * x4; r4[5] += x4 * x5
        r5[5] += x5 * x5
    reg = l2 * n
    for i in range(6):
        xtx[i][i] += reg
        for j in range(i):
            xtx[i][j] = xtx[j][i]
    w = _solve_linear_system(xtx, [b0, b1, b2, b3, b4, b5])
    return y_mean, (w[0], w[1], w[2], w[3], w[4], w[5])


def _spearman_ic(scores_by_code, targets_by_code):
    codes = [c for c in scores_by_code if c in targets_by_code]
    if len(codes) < 3:
        return None
    rs = _average_ranks([scores_by_code[c] for c in codes])
    rt = _average_ranks([targets_by_code[c] for c in codes])
    ms, mt = fmean(rs), fmean(rt)
    num = 0.0
    ds2 = 0.0
    dt2 = 0.0
    for a, b in zip(rs, rt):
        da = a - ms
        db = b - mt
        num += da * db
        ds2 += da * da
        dt2 += db * db
    if ds2 == 0.0 or dt2 == 0.0:
        return None
    return num / sqrt(ds2 * dt2)


def _precompute_etf_regime_table(etf_series):
    """O(T) 一次性预计算 ETF 20 日涨幅与 20 日滚动日收益波动率序列，供各折 O(log T) 二分查找。"""
    etf_dates = [d for d, _ in etf_series]
    pxs = [px for _, px in etf_series]
    n = len(pxs)
    if n < 21:
        return etf_dates, None, None
    daily_rets = [pxs[i] / pxs[i - 1] - 1.0 for i in range(1, n)]
    ret20_arr = [0.0] * n
    vol20_arr = [0.0] * n
    for j in range(20, n):
        ret20_arr[j] = pxs[j] / pxs[j - 20] - 1.0
        vol20_arr[j] = _fast_pstdev(daily_rets[j - 20 : j])
    return etf_dates, ret20_arr, vol20_arr


def _lookup_etf_regime(etf_table, target_day):
    etf_dates, ret20_arr, vol20_arr = etf_table
    if ret20_arr is None:
        return '样本不足', None, None
    idx = bisect_right(etf_dates, target_day) - 1
    if idx < 20:
        return '样本不足', None, None
    ret20 = ret20_arr[idx]
    vol20 = vol20_arr[idx]
    med_vol = _fast_median(vol20_arr[20 : idx + 1])
    trend = '上涨' if ret20 > 0.02 else ('下跌' if ret20 < -0.02 else '震荡')
    vol_tag = '高波动' if vol20 > med_vol else '低波动'
    return f'{trend}·{vol_tag}', ret20, vol20


def _prepare_sessions_for_replay(sessions):
    """在多折多臂回放前一次性预构建每日字典与退市集合，消除百次重复构建开销。"""
    s_dates = []
    prepared = []
    for session in sessions:
        day = session['date']
        members = {r['code']: r for r in session['stocks']}
        if session['tracking_quotes']:
            quotes = {r['code']: r for r in session['tracking_quotes']}
            quotes.update(members)
        else:
            quotes = members
        etf = session['benchmark']
        etf_ok = _usable(etf)
        etfs = {ETF: etf} if etf_ok else None
        delisted_set = frozenset(session['delisted_members']) if session['delisted_members'] else frozenset()
        s_dates.append(day)
        prepared.append((day, members, quotes, etf_ok, etfs, delisted_set))
    return s_dates, prepared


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
    _prepared=None,
    _preranked=None,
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

    if _prepared is not None:
        s_dates, prep_list = _prepared
        start_pos = bisect_left(s_dates, first_day)
        iter_items = prep_list[start_pos:]
        use_prepared = True
    else:
        iter_items = sessions
        use_prepared = False

    for item in iter_items:
        if use_prepared:
            day, members, quotes, etf_ok, etfs, delisted_set = item
        else:
            day = item['date']
            if day < first_day:
                continue
            members = {r['code']: r for r in item['stocks']}
            if item['tracking_quotes']:
                quotes = {r['code']: r for r in item['tracking_quotes']}
                quotes.update(members)
            else:
                quotes = members
            etf = item['benchmark']
            etf_ok = _usable(etf)
            etfs = {ETF: etf} if etf_ok else None
            delisted_set = set(item['delisted_members'])

        missing_code = book.can_mark(quotes)
        if not etf_ok or missing_code is not None:
            incomplete_reason = f'{day} 持仓 {missing_code} 缺少有效跟踪报价' if missing_code is not None else f'{day} 缺少有效 ETF 基准报价'
            break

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
            if book.holdings:
                prev_events = sum(len(pos['leg']['events']) for pos in book.holdings.values())
                book.open(day, quotes, members, delisted_set)
                if book.holdings:
                    after_events = sum(len(pos['leg']['events']) for pos in book.holdings.values())
                    if after_events > prev_events:
                        deferred_exit_events += after_events - prev_events
            else:
                book.open(day, quotes, members, delisted_set)
            if prev_active is not None and book.active is None:
                last_exit_date = day

        benchmark.open(day, etfs, etfs)
        strat_eq = book.close(quotes)
        bench_eq = benchmark.close(etfs)
        curve.append(dict(date=day, strategy_equity=strat_eq, benchmark_equity=bench_eq))

        if stop_drawdown is not None and book.holdings:
            # 仅依据当日收盘后的后复权净值更新持仓高点并判定次日开盘止损触发，不读未来价格。
            for code in book.holdings:
                adj_c = quotes[code]['adjusted_close']
                prev_hi = peak_adj.get(code)
                hi = adj_c if (prev_hi is None or adj_c > prev_hi) else prev_hi
                peak_adj[code] = hi
                if hi > 0 and (1.0 - adj_c / hi) >= stop_drawdown and code not in stop_first_trigger:
                    stop_first_trigger[code] = day

        if day == first_day:
            benchmark.plan(day, [dict(code=ETF, rank=1, name='沪深300ETF', reason='75%预算买入持有')], etfs, .75)
        elif not benchmark.holdings:
            incomplete_reason = f'{day} 基准 ETF 首个开盘未能建仓'
            break

        if day in signal_set and day in feature_by_date:
            if _preranked is not None and day in _preranked:
                scored = _preranked[day]
            else:
                scored = [
                    dict(
                        code=row['code'],
                        name=row['name'],
                        score=scorer(row),
                        factors=row['_factors'] if '_factors' in row else {k: row[k] for k in FEATURES},
                        reason='滚动样本外模型评分',
                    )
                    for row in feature_by_date[day]
                ]
                scored.sort(key=lambda p: (-p['score'], p['code']))
            if affordable_only:
                chosen = []
                cash_cents = _to_cents(book.cash)
                for cand in scored:
                    c = cand['code']
                    m_bar = members.get(c)
                    if m_bar is None:
                        continue
                    _, q = _size_buy(cash_cents, 0.25, _to_cents(m_bar['close']), c)
                    if q >= _min_buy_lot(c):
                        chosen.append(cand)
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
    neg_stat = stats['PE<0（亏损单列）']
    for r in rows:
        raw_pe = r['pe_ttm']
        if raw_pe == '':
            continue
        pe = float(raw_pe)
        raw_y = r['target_excess']
        y = float(raw_y) if raw_y != '' else None
        if pe < 0:
            neg_stat['total'] += 1
            if y is None:
                neg_stat['missing'] += 1
            else:
                neg_stat['matured'].append(y)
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
            st_b = stats[bucket_name]
            for _pe, _code, y in chunk:
                st_b['total'] += 1
                if y is None:
                    st_b['missing'] += 1
                else:
                    st_b['matured'].append(y)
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
            mean_excess=fmean(vals) if vals else None,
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
        rows = feature_by_date.get(sig_d)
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
                clone = clones_for_day.get(code)
                matured = (
                    clone is not None
                    and clone['target_excess'] != ''
                    and clone['label_end'] != ''
                    and clone['label_end'] <= effective_end
                )
                sig_bar = sig_members.get(code)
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
                p_mean = fmean(period_excesses)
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
            median_excess=round(_fast_median(p_vals), 6) if p_vals else None,
            q25_excess=round(q25, 6) if q25 is not None else None,
            mean_excess=round(fmean(p_vals), 6) if p_vals else None,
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
        for day_key, group in groupby(iter_bars(db, end=effective_end), key=_DATE_GETTER)
    }
    etf_series = []
    for day_key, day_bars in bars_by_date.items():
        for b in day_bars:
            if b['code'] == ETF and _positive(b['adjusted_close']):
                etf_series.append((day_key, b['adjusted_close']))
                break
    etf_table = _precompute_etf_regime_table(etf_series)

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
        if session['tracking_quotes']:
            quotes = {b['code']: b for b in session['tracking_quotes']}
            members = {b['code']: b for b in session['stocks']}
            quotes.update(members)
        else:
            members = {b['code']: b for b in session['stocks']}
            quotes = members

        ref_buy_ok = _usable(reference) and _open_block(reference, 'buy', day) is None
        ref_buy_adj_open = _adj_open(reference) if ref_buy_ok else 0.0
        for row, due in entries.pop(day, ()):
            code = row['code']
            stock = members.get(code)
            if ref_buy_ok and stock is not None and _usable(stock) and _open_block(stock, 'buy', day) is None:
                exits[due].append((row, due, _adj_open(stock), ref_buy_adj_open))
        due_now = exits.pop(day, [])
        if due_now:
            carried_exits.extend(due_now)
        if carried_exits:
            ref_usable = _usable(reference)
            ref_sell_ok = ref_usable and _open_block(reference, 'sell', day) is None
            ref_sell_adj_open = _adj_open(reference) if ref_sell_ok else 0.0
            still_open = []
            for row, due, price, base in carried_exits:
                code = row['code']
                stock = quotes.get(code)
                if stock is None or not _usable(stock) or not ref_usable:
                    continue
                if ref_sell_ok and _open_block(stock, 'sell', day) is None:
                    stock_ret = (_adj_open(stock) / price) * .999 / 1.001 - 1.0
                    ref_ret = (ref_sell_adj_open / base) * .999 / 1.001 - 1.0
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
        # 预先绑定每行只读 factors 字典，避免 10 个消融/挑战臂在回放时重复构造字典。
        for r in rows:
            r['_factors'] = {
                'mom5': r['mom5'],
                'mom20': r['mom20'],
                'mom120': r['mom120'],
                'drawdown20': r['drawdown20'],
                'amount_med20': r['amount_med20'],
                'turnover_rel20': r['turnover_rel20'],
            }
        feature_by_date[day] = rows
        idx = date_index[day]
        if idx + horizon + 1 < len(dates):
            entry_day = dates[idx + 1]
            due_day = dates[idx + horizon + 1]
            in_train_stride = day in train_stride_dates
            in_all_test = day in all_test_dates
            day_entries = entries[entry_day]
            day_clones = test_clones_by_date[day] if in_all_test else None
            for row in rows:
                clone = {
                    'date': row['date'],
                    'code': row['code'],
                    'name': row['name'],
                    'mom5': row['mom5'],
                    'mom20': row['mom20'],
                    'mom120': row['mom120'],
                    'drawdown20': row['drawdown20'],
                    'amount_med20': row['amount_med20'],
                    'turnover_rel20': row['turnover_rel20'],
                    'pe_ttm': row['pe_ttm'],
                    'pb': row['pb'],
                    'pe_negative': row['pe_negative'],
                    'label_end': '',
                    'target_excess': '',
                    'raw_net_return': '',
                }
                day_entries.append((clone, due_day))
                if in_train_stride:
                    labeled_train_rows.append(clone)
                if in_all_test:
                    labeled_test_rows.append(clone)
                    day_clones[clone['code']] = clone

    for row in labeled_test_rows:
        if row['target_excess'] != '':
            test_targets_by_date[row['date']][row['code']] = float(row['target_excess'])
            test_raw_returns_by_date[row['date']].append(float(row['raw_net_return']))

    sessions_by_date = {s['date']: s for s in sessions}
    prepared_sessions = _prepare_sessions_for_replay(sessions)
    ranked_vecs = _rank_transform_6f_tuples(feature_by_date)
    matured_train_rows = [r for r in labeled_train_rows if r['target_excess'] != '']
    # 按实际结算日排序以便每折通过二分切片 O(log N) 提取 label_end < eval_start 的成熟样本。
    matured_train_rows.sort(key=itemgetter('label_end'))
    matured_train_ends = [r['label_end'] for r in matured_train_rows]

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
    combined_preranked_6f = {}
    combined_test_dates = []
    all_scheduled_preranked_6f = {}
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
        cut_pos = bisect_left(matured_train_ends, eval_start)
        if cut_pos == 0:
            continue
        train_k = matured_train_rows[:cut_pos]
        train_through = matured_train_ends[cut_pos - 1]
        if all_scheduled_max_end is None or nominal_end > all_scheduled_max_end:
            all_scheduled_max_end = nominal_end
        start_regime, etf_ret20, etf_vol20 = _lookup_etf_regime(etf_table, eval_start)
        signal_regimes = []
        regime_counter = Counter()
        for sig_d in test_dates:
            sig_reg, _, _ = _lookup_etf_regime(etf_table, sig_d)
            signal_regimes.append(dict(date=sig_d, regime=sig_reg))
            regime_counter[sig_reg] += 1
        regime_summary = ' / '.join(f'{k}×{v}' for k, v in regime_counter.most_common())

        # 单变量 OLS 各特征彼此独立：仅对 FEATURES 6 个特征拟合 1 次，7 个消融臂直接切片复用参数（22 遍降至 6 遍）。
        y_m_all, full_params = _fit_linear(train_k, FEATURES)
        rr_mean, (rw0, rw1, rw2, rw3, rw4, rw5) = _fit_rank_ridge_6f_vec(train_k, ranked_vecs, l2=RIDGE_LAMBDA)

        arm_preranked = {arm_id: {} for arm_id in all_arm_labels}
        fold_ic_vals = {'full_6f': [], 'rank_ridge_6f': [], 'momentum_raw': []}

        arm_specs_tuples = [
            (arm_id, tuple((f, full_params[f][0], full_params[f][1]) for f in feats))
            for arm_id, _lbl, feats in ABLATION_ARMS
        ]

        for d in test_dates:
            day_rows = feature_by_date[d]
            # 1) 一次性计算各消融臂分数与预排序列表
            scores_6f = {}
            for arm_id, param_tuples in arm_specs_tuples:
                is_full = arm_id == 'full_6f'
                scored_list = []
                for r in day_rows:
                    sc = y_m_all
                    for fname, center, slope in param_tuples:
                        sc += (r[fname] - center) * slope
                    code = r['code']
                    if is_full:
                        scores_6f[code] = sc
                    scored_list.append({
                        'code': code,
                        'name': r['name'],
                        'score': sc,
                        'factors': r['_factors'],
                        'reason': '滚动样本外模型评分',
                    })
                scored_list.sort(key=lambda p: (-p['score'], p['code']))
                arm_preranked[arm_id][d] = scored_list

            # affordable_6f 与 full_6f 评分及排序完全相同，零拷贝复用同一预排序列表
            arm_preranked['affordable_6f'][d] = arm_preranked['full_6f'][d]
            all_scheduled_preranked_6f[d] = arm_preranked['full_6f'][d]
            all_scheduled_dates.append(d)

            # 2) Rank-Ridge 与原始动量预排序列表
            scores_rr = {}
            rr_list = []
            scores_mom = {}
            mom_list = []
            for r in day_rows:
                code = r['code']
                x0, x1, x2, x3, x4, x5 = ranked_vecs[(d, code)]
                sc_rr = rr_mean + x0 * rw0 + x1 * rw1 + x2 * rw2 + x3 * rw3 + x4 * rw4 + x5 * rw5
                scores_rr[code] = sc_rr
                rr_list.append({
                    'code': code,
                    'name': r['name'],
                    'score': sc_rr,
                    'factors': r['_factors'],
                    'reason': '滚动样本外模型评分',
                })
                sc_mom = float(r[mom_key])
                scores_mom[code] = sc_mom
                mom_list.append({
                    'code': code,
                    'name': r['name'],
                    'score': sc_mom,
                    'factors': r['_factors'],
                    'reason': '滚动样本外模型评分',
                })
            rr_list.sort(key=lambda p: (-p['score'], p['code']))
            mom_list.sort(key=lambda p: (-p['score'], p['code']))
            arm_preranked['rank_ridge_6f'][d] = rr_list
            arm_preranked['momentum_raw'][d] = mom_list

            targets = test_targets_by_date[d]
            if targets:
                for key_ic, sc_map in (('full_6f', scores_6f), ('rank_ridge_6f', scores_rr), ('momentum_raw', scores_mom)):
                    ic_val = _spearman_ic(sc_map, targets)
                    if ic_val is not None:
                        ic_all_scheduled[key_ic].append(ic_val)
                        fold_ic_vals[key_ic].append(ic_val)

        pass1 = {
            arm_id: _replay_fold(
                sessions, test_dates, feature_by_date, None, horizon,
                affordable_only=(arm_id == 'affordable_6f'), eval_until=nominal_end,
                _prepared=prepared_sessions, _preranked=arm_preranked[arm_id],
            )
            for arm_id in all_arm_labels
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
                aligned[arm_id] = _replay_fold(
                    sessions, test_dates, feature_by_date, None, horizon,
                    affordable_only=(arm_id == 'affordable_6f'), eval_until=common_end,
                    _prepared=prepared_sessions, _preranked=arm_preranked[arm_id],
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
            combined_preranked_6f[d] = arm_preranked['full_6f'][d]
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
                ew_factor *= 1.0 + fmean(vals)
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
            mean_net_return=fmean([x['net_return'] for x in items]),
            mean_benchmark_return=fmean([x['benchmark_return'] for x in items]),
            mean_excess_return=fmean([x['excess_return'] for x in items]),
            worst_drawdown=max(x['max_drawdown'] for x in items),
            mean_fill_rate=fmean([x['fill_rate'] for x in items]),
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
        None, horizon, stop_drawdown=None, eval_until=max_nominal_end,
        _prepared=prepared_sessions, _preranked=combined_preranked_6f,
    )
    exit_stop = _replay_fold(
        sessions, combined_test_dates, feature_by_date,
        None, horizon, stop_drawdown=0.10, eval_until=max_nominal_end,
        _prepared=prepared_sessions, _preranked=combined_preranked_6f,
    )
    if (exit_fixed['status'] != 'incomplete' and exit_stop['status'] != 'incomplete'
            and exit_fixed['settled_end'] is not None and exit_stop['settled_end'] is not None):
        common_exit_end = max(exit_fixed['settled_end'], exit_stop['settled_end'])
        if exit_fixed['settled_end'] != common_exit_end:
            exit_fixed = _replay_fold(
                sessions, combined_test_dates, feature_by_date,
                None, horizon, stop_drawdown=None, eval_until=common_exit_end,
                _prepared=prepared_sessions, _preranked=combined_preranked_6f,
            )
        if exit_stop['settled_end'] != common_exit_end:
            exit_stop = _replay_fold(
                sessions, combined_test_dates, feature_by_date,
                None, horizon, stop_drawdown=0.10, eval_until=common_exit_end,
                _prepared=prepared_sessions, _preranked=combined_preranked_6f,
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
            None, horizon, stop_drawdown=None, eval_until=all_scheduled_max_end,
            _prepared=prepared_sessions, _preranked=all_scheduled_preranked_6f,
        )
        all_sched_stop = _replay_fold(
            sessions, all_scheduled_dates_sorted, feature_by_date,
            None, horizon, stop_drawdown=0.10, eval_until=all_scheduled_max_end,
            _prepared=prepared_sessions, _preranked=all_scheduled_preranked_6f,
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
            k: (round(fmean(v), 6) if v else None) for k, v in ic_completed_folds.items()
        },
        rank_ic_signal_counts={k: len(v) for k, v in ic_completed_folds.items()},
        rank_ic_all_scheduled={
            k: (round(fmean(v), 6) if v else None) for k, v in ic_all_scheduled.items()
        },
        rank_ic_all_scheduled_counts={k: len(v) for k, v in ic_all_scheduled.items()},
        equal_weight_benchmark=dict(
            label='本地计算的当期合格成分等权（每期全额等权复利）',
            mean_fold_return=fmean(ew_fold_rets) if ew_fold_rets else None,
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
