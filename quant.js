(function (root) {
  'use strict';

  const stocks = [
    ['DEMO01', '岚海智造', '智能制造'], ['DEMO02', '澄川新能', '清洁能源'],
    ['DEMO03', '青禾材料', '先进材料'], ['DEMO04', '云桥计算', '信息技术'],
    ['DEMO05', '景行医疗', '医疗健康'], ['DEMO06', '松原食品', '消费零售'],
    ['DEMO07', '越岭光电', '电子器件'], ['DEMO08', '泊港物流', '交通运输'],
    ['DEMO09', '恒野装备', '智能制造'], ['DEMO10', '星峡储能', '清洁能源'],
    ['DEMO11', '鸣溪软件', '信息技术'], ['DEMO12', '衡通器械', '医疗健康'],
  ].map(([id, name, sector]) => Object.freeze({ id, name, sector }));
  const horizons = Object.freeze({ short: 5, medium: 20, long: 250 });
  const start = 1599;
  const end = start + horizons.long + 1;
  const trainCut = 829;
  const warmup = 60;
  const cashAtStart = 1_000_000;
  const featureNames = {
    short: ['相对动量', '单日涨幅', '波动水平', '相对成交量'],
    medium: ['相对动量', '季度趋势', '波动水平', '短线动量'],
    long: ['营收同比增长', '经营现金流与净利之比', '资产负债率', '季度相对动量'],
  };
  const mean = values => values.reduce((a, b) => a + b, 0) / values.length;
  const pct = (n, digits = 1) => (100 * n).toFixed(digits) + '%';
  const cent = n => Math.round(n * 100) / 100;

  function weekdays() {
    const center = Date.UTC(2026, 11, 1);
    const step = 86400000;
    const out = Array(end + 1);
    for (const direction of [-1, 1]) {
      let time = center;
      for (let i = start; i >= 0 && i <= end; i += direction) {
        out[i] = new Date(time).toISOString().slice(0, 10);
        do { time += direction * step; } while ([0, 6].includes(new Date(time).getUTCDay()));
      }
    }
    return out;
  }
  const dates = Object.freeze(weekdays());

  function dailyBars() {
    let seed = 24931;
    function noise() {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 4294967296 - 0.5;
    }
    const series = stocks.map(() => []);
    const priorReturns = stocks.map(() => 0);
    for (let t = 0; t <= end; t++) {
      const market = noise() * 0.022 + Math.sin(t / 43) * 0.0014;
      for (let j = 0; j < stocks.length; j++) {
        const prior = t === 0 ? 12 + 3.7 * j : series[j][t - 1].close;
        const gap = noise() * 0.009;
        const wave = Math.sin(t / (9 + j % 4) + j * 1.25) + Math.sin(t / 47 + j * 1.6);
        const move = 0.00028 + market * (0.6 + 0.04 * j) + wave * 0.0018 +
          (0.07 - (j % 3) * 0.055) * priorReturns[j] + noise() * (0.027 + j * 0.0009);
        let open = cent(prior * (1 + gap));
        let close = cent(prior * (1 + move));
        let high = cent(Math.max(close, open) * (1.002 + Math.abs(noise()) * 0.012));
        let low = cent(Math.min(close, open) * (0.998 - Math.abs(noise()) * 0.012));
        let volume = Math.round((1.2e6 + j * 1.1e5) * (0.85 + Math.abs(noise()) + Math.abs(move) * 17));
        const suspended = t > 0 && (t * 3 + j * 83) % 433 === 7;
        const upLocked = t > 0 && !suspended && (t + j * 107) % 499 === 13;
        const downLocked = t > 0 && !suspended && (t + j * 89) % 523 === 21;
        if (suspended || upLocked || downLocked) {
          close = cent(prior * (upLocked ? 1.1 : downLocked ? 0.9 : 1));
          open = high = low = close;
          if (suspended) volume = 0;
        }
        priorReturns[j] = close / prior - 1;
        series[j].push(Object.freeze({ open, high, low, close, volume, tradable: !suspended,
          buyable: !suspended && !upLocked, sellable: !suspended && !downLocked }));
      }
    }
    return series;
  }
  const prices = dailyBars();
  const slot = new Map(stocks.map(({ id }, j) => [id, j]));
  function checkIndex(index) {
    if (!Number.isInteger(index) || index < 0 || index > end) throw new RangeError('模拟行情日期越界');
  }
  function bar(id, index) {
    checkIndex(index);
    if (!slot.has(id)) throw new RangeError('无此模拟证券');
    return prices[slot.get(id)][index];
  }
  const reports = stocks.map((_, j) => {
    const history = [];
    for (let q = 0; ; q++) {
      const periodIndex = q * 63;
      const releaseIndex = periodIndex + 15 + (j * 5 + q * 3) % 16;
      if (releaseIndex > end) break;
      const growth = 0.07 + 0.12 * Math.sin(q * 0.61 + j * 0.83) + 0.09 * Math.sin(q * 0.33 - j);
      const cashConversion = 0.93 + 0.24 * Math.sin(q * 0.68 + j * 0.9);
      const debtRatio = 0.41 + 0.16 * Math.sin(q * 0.39 + j * 0.5);
      history.push({ releaseIndex, data:Object.freeze({reported:dates[releaseIndex],periodEnd:dates[periodIndex],growth,cashConversion,debtRatio}) });
    }
    return history;
  });
  function fundamentals(id, index) {
    checkIndex(index);
    if (!slot.has(id)) throw new RangeError('无此模拟证券');
    const visible = reports[slot.get(id)].findLast(r => r.releaseIndex <= index);
    return visible ? visible.data : null;
  }
  function span(horizon) {
    if (!Object.hasOwn(horizons, horizon)) throw new RangeError('未知投资周期');
    return horizons[horizon];
  }
  function checkMethod(method) {
    if (method !== 'model' && method !== 'rule') throw new RangeError('未知策略');
  }

  const featuresByHorizon = {};
  function features(horizon, through) {
    // 年度预测标签与其输入的季度回看窗口彼此独立。
    const lookback = horizon === 'long' ? 60 : span(horizon);
    if (!featuresByHorizon[horizon]) featuresByHorizon[horizon] = Array(warmup);
    const frames = featuresByHorizon[horizon];
    for (let t = frames.length; t <= through; t++) {
      const metrics = prices.map((bars,j) => {
        const b = bars[t];
        const recent = bars.slice(t - 19, t + 1);
        const dailyReturns = recent.map((day, k) => day.close / bars[t - 20 + k].close - 1);
        const avg = mean(dailyReturns);
        return { momentum: b.close / bars[t - lookback].close - 1,
          dailyReturn: b.close / bars[t-1].close - 1, quarterReturn:b.close / bars[t-60].close - 1,
          report: fundamentals(stocks[j].id,t),
          shortMomentum: b.close / bars[t - 5].close - 1,
          volatility: Math.sqrt(mean(dailyReturns.map(n => (n - avg) ** 2))),
          volumeRatio: b.volume / mean(bars.slice(t - 20, t).map(x => x.volume)) };
      });
      const peerReturn = mean(metrics.map(x => x.momentum));
      frames[t] = metrics.map(m => {
        m.relativeMomentum = m.momentum - peerReturn;
        let x, ruleSignal;
        if (horizon === 'short') {
          x = [m.relativeMomentum,m.dailyReturn,m.volatility,Math.log(0.1 + m.volumeRatio)];
          ruleSignal = m.relativeMomentum + 0.008 * (Math.min(2,m.volumeRatio) - 1);
        } else if (horizon === 'medium') {
          x = [m.relativeMomentum,m.quarterReturn,m.volatility,m.shortMomentum];
          ruleSignal = m.relativeMomentum + 0.25 * m.quarterReturn - m.volatility;
        } else {
          const f = m.report;
          x = [f.growth,f.cashConversion,f.debtRatio,m.relativeMomentum];
          ruleSignal = 0.55 * f.growth + 0.17 * (f.cashConversion - 1) + 0.15 * (0.5 - f.debtRatio) + 0.15 * m.relativeMomentum;
        }
        return { metrics: Object.freeze({...m,ruleSignal}), x, ruleSignal };
      });
    }
    return frames;
  }

  // 样本仅在下一日开盘可买、持有期末开盘可卖且已到达训练截止日时计入。
  function fit(horizon, cut) {
    const window = span(horizon);
    const frame = features(horizon, cut - window - 1);
    const xs = [], ys = [];
    for (let t = warmup; t + window + 1 <= cut; t++) {
      const eligible = [];
      prices.forEach((bars, j) => {
        const enter = bars[t + 1], exit = bars[t + 1 + window];
        if (bars[t].tradable && enter.buyable && exit.sellable) {
          eligible.push([j, exit.open / enter.open - 1]);
        }
      });
      if (eligible.length < 2) continue;
      const peer = mean(eligible.map(pair => pair[1]));
      for (const [j, value] of eligible) {
        xs.push(frame[t][j].x);
        ys.push(value - peer);
      }
    }
    if (xs.length < 120) return null;
    const n = xs.length, d = featureNames[horizon].length;
    const offsets = Array.from({length: d}, (_, k) => mean(xs.map(x => x[k])));
    const scales = offsets.map((m, k) => Math.max(1e-12, Math.sqrt(mean(xs.map(x => (x[k] - m) ** 2)))));
    const intercept = mean(ys);
    const matrix = Array.from({length:d}, (_, i) => Array.from({length:d + 1}, (_, j) => i === j ? 0.8 * n : 0));
    xs.forEach((x, ix) => {
      const z = x.map((a, k) => (a - offsets[k]) / scales[k]);
      for (let i = 0; i < d; i++) {
        for (let j = 0; j < d; j++) matrix[i][j] += z[i] * z[j];
        matrix[i][d] += z[i] * (ys[ix] - intercept);
      }
    });
    // 正岭惩罚保证系数矩阵正定。消元仅针对四个指标。
    for (let i = 0; i < d; i++) {
      const diag = matrix[i][i];
      for (let k = i; k <= d; k++) matrix[i][k] /= diag;
      for (let j = 0; j < d; j++) if (j !== i) {
        const a = matrix[j][i];
        for (let k = i; k <= d; k++) matrix[j][k] -= a * matrix[i][k];
      }
    }
    return { offsets, scales, intercept, weights:matrix.map(row => row[d]), samples:n, cut };
  }
  const models = new Map();
  function modelAt(horizon, cut) {
    const key = horizon + cut;
    if (!models.has(key)) models.set(key, fit(horizon, cut));
    return models.get(key);
  }
  function modelInfo(horizon) {
    span(horizon);
    const m = modelAt(horizon, trainCut);
    return { type: '岭回归', trainStart:dates[warmup], trainEnd:dates[trainCut], samples:m.samples,
      features:[...featureNames[horizon]], weights:[...m.weights] };
  }
  function explainPrediction(model, values, horizon) {
    const terms = values.map((raw,k) => {
      const mean = model.offsets[k], scale = model.scales[k], weight = model.weights[k];
      const standardized = (raw - mean) / scale;
      return Object.freeze({label:featureNames[horizon][k], raw, mean, scale, standardized, weight,
        contributionPp:100 * standardized * weight});
    });
    const interceptPp = 100 * model.intercept;
    const totalPp = terms.reduce((sum,term) => sum + term.contributionPp,interceptPp);
    return Object.freeze({interceptPp,totalPp,terms:Object.freeze(terms)});
  }
  const ranks = new Map();
  function rank(horizon, index, method = 'model') {
    const window = span(horizon);
    checkIndex(index);
    checkMethod(method);
    if (index < warmup) return [];
    const key = [horizon,index,method].join(':');
    if (ranks.has(key)) return ranks.get(key);
    const m = method === 'model' ? modelAt(horizon, Math.min(trainCut, index)) : null;
    const threshold = method === 'rule' ? 0.01 : Math.round(15 * Math.sqrt(window / 5)) / 10000;
    const thresholdNote = method === 'rule' ? '规则分数的演示门槛为 0.010。' :
      '演示门槛以5日的15基点为起点，按观察天数比的平方根放大并取整到基点。这个选择未经获利验证。';
    const rows = features(horizon, index)[index].map(({metrics,x,ruleSignal}, j) => {
      const bars = prices[j][index];
      const attribution = m ? explainPrediction(m,x,horizon) : null;
      const expected = attribution ? attribution.totalPp / 100 : null;
      const value = method === 'rule' ? ruleSignal : expected;
      let stance = '继续等';
      if (value !== null && bars.buyable && value > threshold) stance = '考虑买入';
      if (value !== null && value < -threshold) stance = '放弃本次';
      const ruleText = horizon === 'long' ? '最新模拟披露的营收同比' + pct(metrics.report.growth) +
        '，经营现金流为净利润的' + metrics.report.cashConversion.toFixed(2) + '倍，负债率' + pct(metrics.report.debtRatio) +
        '，近60个演示日相对股票池涨跌幅为' + pct(metrics.relativeMomentum) + '。' :
        '近' + window + '个演示日的涨幅比同期股票池' + (metrics.relativeMomentum >= 0 ? '高' : '低') +
        pct(Math.abs(metrics.relativeMomentum)) + '，' + (horizon === 'short' ? '量比' + metrics.volumeRatio.toFixed(2) :
          '日波动' + pct(metrics.volatility)) + '。';
      let reason = method === 'rule' ? ruleText :
        (expected === null ? '此时可用的完整训练样本不足。' :
          '模型估计未来' + window + '个演示日相对股票池的收益为' + pct(expected, 2) + '。');
      if (!bars.tradable) reason += ' 当日模拟停牌。';
      else if (!bars.buyable) reason += ' 当日模拟涨停封板。';
      const label = method === 'rule' ? '综合规则指标' : '预测相对收益';
      const boundary = method === 'rule' ? threshold.toFixed(3) : pct(threshold, 2);
      let invalid;
      if (value === null) invalid = '待训练样本达到要求后，再按当日预测和交易状态评估。';
      else if (stance === '考虑买入') invalid = label + '回到' + boundary + '及以下，或当日不可买，就退出「考虑买入」。';
      else if (stance === '放弃本次') invalid = label + '回升到-' + boundary + '或以上就退出「放弃本次」。当日可买且超过' + boundary + '时转为「考虑买入」。';
      else invalid = label + '低于-' + boundary + '时改为「放弃本次」，当日可买且超过' + boundary + '时改为「考虑买入」。';
      return { id: stocks[j].id, expected, attribution, threshold, thresholdNote, value, stance, reason, invalid, metrics, asOf:dates[index], horizonDays:window, method };
    });
    rows.sort((a,b) => (b.value ?? -Infinity) - (a.value ?? -Infinity) || a.id.localeCompare(b.id));
    const result = rows.map((row,j) => Object.freeze({ ...row, score:row.value === null ? 0 : Math.round(100 * (rows.length - 1 - j) / (rows.length - 1)) }));
    ranks.set(key, result);
    return result;
  }
  const seriesCache = new Map();
  function simulate(horizon, until, method, count, feeBps) {
    const key = [horizon,until,method,count,feeBps].join(':');
    if (seriesCache.has(key)) return seriesCache.get(key);
    const test = trainCut + 1;
    const window = span(horizon);
    const feeRate = feeBps / 10000;
    const holdings = stocks.map(() => 0);
    let cash = cashAtStart, targets = Array(stocks.length).fill(0), priority, signal = test;
    const equity = [1], ledger = [];
    const total = t => cash + holdings.reduce((sum,qty,j) => sum + qty * prices[j][t].close, 0);
    function plan(t) {
      const picks = method === 'benchmark' ? stocks.map(s => s.id) :
        rank(horizon,t,method).filter(x => x.stance === '考虑买入').slice(0,count).map(x => x.id);
      priority = picks.map(id => slot.get(id));
      const budget = total(t) / (method === 'benchmark' ? stocks.length : count);
      targets = stocks.map(({id},j) => picks.includes(id) ?
        100 * Math.floor(budget / (prices[j][t].close * (1 + feeRate) * 100)) : 0);
      signal = t;
    }
    function trade(t,j,qty) {
      const price = prices[j][t].open, notional = qty * price;
      const fee = Math.abs(notional) * feeRate;
      cash -= notional + fee;
      holdings[j] += qty;
      ledger.push({date:dates[t],signalDate:dates[signal],id:stocks[j].id,side:qty > 0 ? 'buy' : 'sell',
        quantity:Math.abs(qty),qty:Math.abs(qty),price,fee});
    }
    plan(test);
    for (let t = test + 1; t <= until; t++) {
      holdings.forEach((qty,j) => {
        if (qty > targets[j] && prices[j][t].sellable) trade(t,j,targets[j] - qty);
      });
      // 无法卖出的旧仓仍占名额，剩余名额按收盘时的选股排名分配。
      const availableSlots = count - holdings.filter(qty => qty > 0).length;
      const newPositions = priority.filter(j => holdings[j] === 0 && targets[j] > 0 && prices[j][t].buyable)
        .slice(0,availableSlots);
      const demand = holdings.map((qty,j) => prices[j][t].buyable && (qty > 0 || newPositions.includes(j))
        ? Math.max(0, targets[j] - qty) : 0);
      const required = demand.reduce((sum,qty,j) => sum + qty * prices[j][t].open * (1 + feeRate),0);
      const fraction = required > cash ? Math.max(cash,0) / required : 1;
      demand.forEach((qty,j) => {
        const fill = Math.floor(qty * fraction / 100) * 100;
        if (fill > 0) trade(t,j,fill);
      });
      equity.push(total(t) / cashAtStart);
      if (method !== 'benchmark' && (t - test) % window === 0 && t < until) plan(t);
    }
    const result = {equity,ledger};
    seriesCache.set(key,result);
    return result;
  }

  function backtest(horizon, index, method = 'model', count = 3, feeBps = 10) {
    const window = span(horizon);
    checkIndex(index);
    checkMethod(method);
    if (index <= trainCut) throw new RangeError('该日期尚无样本外模拟区间');
    if (!Number.isInteger(count) || count < 1 || count > stocks.length) throw new RangeError('持仓数量应为1至12');
    if (!Number.isFinite(feeBps) || feeBps < 0 || feeBps > 100) throw new RangeError('单边费用应为0至100个基点');
    const bet = simulate(horizon,index,method,count,feeBps);
    const rule = simulate(horizon,index,'rule',count,feeBps);
    const benchmark = simulate(horizon,index,'benchmark',stocks.length,feeBps);
    const sampleSummary = {scheduled:0, completed:0, pending:0, noCandidate:0};
    for (let t = trainCut + 1; t <= index; t += window) {
      sampleSummary.scheduled++;
      if (t + 1 + window <= index) sampleSummary.completed++;
      else sampleSummary.pending++;
      if (!rank(horizon,t,method).some(row => row.stance === '考虑买入')) sampleSummary.noCandidate++;
    }
    let peak = 1, maxDrawdown = 0;
    for (const point of bet.equity) {
      peak = Math.max(peak,point);
      maxDrawdown = Math.max(maxDrawdown,1 - point / peak);
    }
    return { dates:dates.slice(trainCut + 1,index + 1),equity:bet.equity,rule:rule.equity,benchmark:benchmark.equity,
      totalReturn:bet.equity.at(-1) - 1,maxDrawdown,trades:bet.ledger.length,ledger:bet.ledger,
      trainEnd:dates[trainCut],testStart:dates[trainCut + 1],sampleSummary,
      details:'固定模拟股票池12只，演示日历仅跳过周末。模型在' + dates[trainCut] + '冻结。' +
        '仅使用截止时已披露的数据和已走完持有期的标签。每' + window + '个演示日收盘选最多' + count + '只满足买入条件的股票，未用名额保留现金；目标按收盘价和100股一手计算。' +
        '下一可成交日开盘先卖后买，无法卖出的旧仓仍占名额，新仓按信号排名等候。遇停牌或单向封板顺延至目标更新。单边费率' + feeBps +
        '基点，滑点为零；期末未卖持仓按收盘计价。基准为同池等额买入持有，使用相同费用、成交约束。' };
  }
  const api = Object.freeze({stocks:Object.freeze(stocks),dates,start,end,horizons,bar,rank,backtest,modelInfo,fundamentals});
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.Quant = api;
})(globalThis);
