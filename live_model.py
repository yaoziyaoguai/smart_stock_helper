"""真实版对照模型。标准库训练函数也供个人 Colab 笔记本调用。"""
import csv
import hashlib
import io
import json
import math
from collections import deque
from statistics import mean

HORIZONS = (5, 20, 120)
FEATURES = ('mom5', 'mom20', 'mom120')
VERSION = 'ridge-relative-v2'
RIDGE = .01


def init_model(db):
    db.execute('''CREATE TABLE IF NOT EXISTS challengers (
        through TEXT PRIMARY KEY, dataset_sha256 TEXT NOT NULL, artifact TEXT NOT NULL)''')


def _frames(db, through):
    from guanshi import decoded
    previous = None
    for date, packed, verified, origin in db.execute(
        'SELECT day,compact,verified,origin FROM archives WHERE day<=? ORDER BY day', (through,)
    ):
        day = decoded(packed)
        if previous is not None and day['previous_trading_date'] != previous:
            raise ValueError(f'{previous} 到 {date} 之间缺少交易日，无法导出连续训练样本')
        previous = date
        members = [s for s in day['stocks'] if s['tradable'] and not s['is_st']]
        prices = {s['code']: s['adjusted_close'] for s in (*day.get('tracking_quotes', ()), *day['stocks'])
                  if 'adjusted_close' in s}
        yield date, members, prices, bool(verified) and origin == 'provider'


def _write_frame(writer, window):
    day, members, prices, exact = window[0]
    labels = {}
    for h in HORIZONS:
        if h >= len(window) or not all(window[i][3] for i in range(h+1)):
            continue
        end, _, final, _ = window[h]
        # 冻结当日股票池。调出缺价时整组相对标签留空，不用幸存股票替换基准。
        if not members or any(s['code'] not in final or s['code'] not in prices for s in members):
            continue
        returns = {s['code']: final[s['code']]/prices[s['code']]-1 for s in members}
        reference = mean(returns.values())
        labels[h] = end, {code: r-reference for code, r in returns.items()}
    for s in sorted(members, key=lambda item: item['code']):
        momentum = s['momentum_pct']
        row = [day, s['code'], s['name'], int(exact)]
        row.extend(momentum[str(h)] / 100 if str(h) in momentum else '' for h in HORIZONS)
        for h in HORIZONS:
            if h in labels:
                end, excess = labels[h]
                row.extend((end, excess[s['code']]))
            else:
                row.extend(('', ''))
        writer.writerow(row)


def training_csv(db, through):
    """导出截至指定归档日可见的特征和成熟标签。暂不可核验的行保留特征、留空标签。"""
    from guanshi import iso_day, NotFound
    iso_day(through)
    if db.execute('SELECT 1 FROM archives WHERE day=?', (through,)).fetchone() is None:
        raise NotFound('请选择已经归档的截止日')
    output = io.StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(['date', 'code', 'name', 'verified', *FEATURES,
                     *(name for h in HORIZONS for name in (f'end{h}', f'excess{h}'))])
    window = deque()
    for frame in _frames(db, through):
        window.append(frame)
        if len(window) > max(HORIZONS):
            _write_frame(writer, window)
            window.popleft()
    while window:
        _write_frame(writer, window)
        window.popleft()
    return output.getvalue().encode('utf-8')


def _rows(data):
    return csv.DictReader(io.TextIOWrapper(io.BytesIO(data), encoding='utf-8'))


def _solve(gram, cross):
    # 小型正定岭回归方程，用部分选主元的消元求权重。
    n = len(cross)
    matrix = [row[:] + [value] for row, value in zip(gram, cross)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda i: abs(matrix[i][col]))
        matrix[col], matrix[pivot] = matrix[pivot], matrix[col]
        divisor = matrix[col][col]
        matrix[col] = [v/divisor for v in matrix[col]]
        for i in range(n):
            if i != col:
                scale = matrix[i][col]
                matrix[i] = [a-scale*b for a, b in zip(matrix[i], matrix[col])]
    return [row[-1] for row in matrix]


def _score(x, model):
    return model['intercept'] + sum(w * (value-center)/scale for w, value, center, scale in zip(
        model['weights'], x, model['centers'], model['scales']
    ))


def _fit(data, horizon, dates, features, ridge):
    if not dates:
        return dict(status='insufficient', message='尚无名单精确、已走完观察期的有效标签')
    split = sorted(dates)[len(dates)*7//10]
    train = {d for d, end in dates.items() if end < split}
    valid = []
    for d in sorted(dates):
        if d >= split and (not valid or d > dates[valid[-1]]):
            valid.append(d)
    if len(train) < 20 or len(valid) < 3:
        return dict(status='insufficient', message='清除跨界标签后，至少需要20个训练日期及3个不重叠验证期',
                    train_days=len(train), validation_periods=len(valid))
    size = len(features)
    sums = [0.] * size
    products = [[0.] * size for _ in features]
    xty = [0.] * size
    count, total = 0, 0.
    held = {d: [] for d in valid}
    for row in _rows(data):
        d = row['date']
        if (d not in train and d not in held) or not row[f'end{horizon}'] or any(not row[f] for f in (*features, f'mom{horizon}')):
            continue
        x = tuple(float(row[f]) for f in features)
        y = float(row[f'excess{horizon}'])
        if d in held:
            held[d].append((x, y, row['code'], float(row[f'mom{horizon}'])))
            continue
        count += 1
        total += y
        for i, xi in enumerate(x):
            sums[i] += xi
            xty[i] += xi*y
            for j, xj in enumerate(x):
                products[i][j] += xi*xj
    centers = [s/count for s in sums]
    scales = [math.sqrt(max(0., products[i][i]/count-c*c)) for i, c in enumerate(centers)]
    scales = [s if s > 1e-10 else 1. for s in scales]
    intercept = total/count
    gram = [[(products[i][j]/count-centers[i]*centers[j])/(scales[i]*scales[j])
             + (ridge if i == j else 0.) for j in range(size)] for i in range(size)]
    cross = [(xty[i]/count-centers[i]*intercept)/scales[i] for i in range(size)]
    model = dict(status='ready', weights=_solve(gram, cross), centers=centers,
                 scales=scales, intercept=intercept)
    details = []
    for d, sample in held.items():
        order = sorted(sample, key=lambda v: (-_score(v[0], model), v[2]))[:3]
        baseline = sorted(sample, key=lambda v: (-v[3], v[2]))[:3]
        details.append(dict(date=d, end=dates[d], model_excess=mean(v[1] for v in order),
                            baseline_excess=mean(v[1] for v in baseline)))
    model['validation'] = dict(train_rows=count, train_days=len(train), train_start=min(train),
                               train_last_signal=max(train), train_last_label=max(dates[d] for d in train),
                               validation_periods=len(details), validation_start=valid[0],
                               validation_end=dates[valid[-1]], periods=details,
                               model_mean_excess=mean(p['model_excess'] for p in details),
                               baseline_mean_excess=mean(p['baseline_excess'] for p in details))
    return model


def fit_challenger(data, *, features=FEATURES, ridge=RIDGE):
    """训练确定性、按日期切分的三档研究模型，输入 training_csv 的 UTF-8 字节。"""
    if not isinstance(features, (tuple,list)) or not features or any(f not in FEATURES for f in features) or len(set(features)) != len(features):
        raise ValueError('请选择不重复的动量特征 mom5、mom20、mom120')
    if type(ridge) not in (int,float) or not math.isfinite(ridge) or ridge < 1e-8 or ridge > 100:
        raise ValueError('岭系数应是 1e-8 至 100 之间的有限数值')
    dates = {h: {} for h in HORIZONS}
    through = None
    for row in _rows(data):
        through = row['date']
        if any(not row[f] for f in features):
            continue
        for h in HORIZONS:
            if row[f'end{h}'] and row[f'mom{h}']:
                dates[h][row['date']] = row[f'end{h}']
    if through is None:
        raise ValueError('这个文件没有可用股票行')
    return dict(version=VERSION, through=through, dataset_sha256=hashlib.sha256(data).hexdigest(),
                features=list(features), ridge=ridge, horizons={str(h): _fit(data, h, dates[h], features, ridge) for h in HORIZONS})


def _reproduces(upload, expected):
    # 本地与 Colab 的 Python 浮点求和实现可能有末位差异，最终只保存本机重算结果。
    if isinstance(expected, float):
        return type(upload) in (float, int) and math.isclose(upload, expected, rel_tol=1e-9, abs_tol=1e-12)
    if isinstance(expected, dict):
        return isinstance(upload, dict) and upload.keys() == expected.keys() and all(
            _reproduces(upload[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(upload, list) and len(upload) == len(expected) and all(
            _reproduces(item, value) for item, value in zip(upload, expected))
    return type(upload) is type(expected) and upload == expected


def import_challenger(db, payload):
    """仅激活能在受控归档重现的模型；回测表现来自重算。"""
    if not isinstance(payload, dict) or payload.get('version') != VERSION or not isinstance(payload.get('through'), str):
        raise ValueError('请选择观市真实模型笔记本生成的模型 JSON')
    data = training_csv(db, payload['through'])
    if hashlib.sha256(data).hexdigest() != payload.get('dataset_sha256'):
        raise ValueError('模型数据指纹与本机截止日归档不符')
    if 'features' not in payload or 'ridge' not in payload:
        raise ValueError('模型文件缺少特征清单或岭系数')
    verified = fit_challenger(data, features=payload['features'], ridge=payload['ridge'])
    if not _reproduces(payload, verified):
        raise ValueError('上传参数或验证记录与独立重算结果不符')
    if all(m['status'] != 'ready' for m in verified['horizons'].values()):
        raise ValueError('三个期限暂时都没有足够的训练及验证样本')
    body = json.dumps(verified, allow_nan=False, ensure_ascii=False)
    db.execute('INSERT INTO challengers(through,dataset_sha256,artifact) VALUES(?,?,?) ON CONFLICT(through) DO UPDATE SET dataset_sha256=excluded.dataset_sha256, artifact=excluded.artifact',
               (verified['through'], verified['dataset_sha256'], body))
    return dict(through=verified['through'], dataset_sha256=verified['dataset_sha256'],
                horizons={h: m['status'] for h, m in verified['horizons'].items()})


def get_challenger(db, day, horizon):
    from guanshi import get_blob, iso_day
    day = iso_day(day)
    if horizon not in HORIZONS:
        raise ValueError('模型期限须为5、20或120个交易日')
    row = db.execute('SELECT through,artifact FROM challengers WHERE through<=? ORDER BY through DESC LIMIT 1',
                     (day,)).fetchone()
    result = dict(day=day, horizon=horizon, trained_through=None, rows=[], validation=None)
    if row is None:
        return dict(result, status='missing', message='该日还没有已验证的个人对照模型')
    through, body = row
    artifact = json.loads(body)
    model = artifact['horizons'][str(horizon)]
    result['dataset_through'] = through
    if model['status'] != 'ready':
        return dict(result, status='insufficient', message=model['message'])
    compact = get_blob(db, day, 'compact')
    features = [name.removeprefix('mom') for name in artifact['features']]
    result['trained_through'] = model['validation']['train_last_label']
    eligible = [s for s in compact['stocks'] if s['tradable'] and not s['is_st']
                and all(key in s['momentum_pct'] for key in (*features, str(horizon)))]
    baseline = sorted(eligible, key=lambda s: (-s['momentum_pct'][str(horizon)], s['code']))
    ranked = []
    for rank, stock in enumerate(baseline, 1):
        x = tuple(stock['momentum_pct'][key]/100 for key in features)
        ranked.append(dict(code=stock['code'], name=stock['name'], baseline_rank=rank, score=100*_score(x, model)))
    ranked.sort(key=lambda s: (-s['score'], s['code']))
    for i, stock in enumerate(ranked, 1):
        stock['model_rank'] = i
    return dict(result, status='ready', rows=ranked, validation=model['validation'],
                message='岭回归仅供对照。分数为预计相对同名单收益（百分点），验证采用收盘到收盘，未扣费。')
