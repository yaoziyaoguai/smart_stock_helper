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
  const stockCount = stocks.length;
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
  const pct = (n, digits = 1) => (100 * n).toFixed(digits) + '%';
  const cent = n => Math.round(n * 100) / 100;

  // Howard Hinnant civil-from-days 纯整数公历算法：彻底消除 4500+ 次 Date 对象分配与 ISO 字符串切片
  function formatUtcDay(epochDays) {
    const zz = epochDays + 719468;
    const era = Math.floor(zz / 146097);
    const doe = zz - era * 146097;
    const yoe = Math.floor(
      (doe - Math.floor(doe / 1460) + Math.floor(doe / 36524) - Math.floor(doe / 146096)) / 365
    );
    const y = yoe + era * 400;
    const doy = doe - (365 * yoe + Math.floor(yoe / 4) - Math.floor(yoe / 100));
    const mp = Math.floor((5 * doy + 2) / 153);
    const d = doy - Math.floor((153 * mp + 2) / 5) + 1;
    const m = mp + (mp < 10 ? 3 : -9);
    const yr = y + (m <= 2 ? 1 : 0);
    return yr + '-' + (m < 10 ? '0' + m : m) + '-' + (d < 10 ? '0' + d : d);
  }

  function weekdays() {
    const centerDays = Math.floor(Date.UTC(2026, 11, 1) / 86400000);
    const out = Array(end + 1);
    for (const direction of [-1, 1]) {
      let dayNum = centerDays;
      for (let i = start; i >= 0 && i <= end; i += direction) {
        out[i] = formatUtcDay(dayNum);
        do {
          dayNum += direction;
        } while (((dayNum + 4) % 7 + 7) % 7 === 0 || ((dayNum + 4) % 7 + 7) % 7 === 6);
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
    const series = Array.from({ length: stockCount }, () => Array(end + 1));
    const priorReturns = new Float64Array(stockCount);
    for (let t = 0; t <= end; t++) {
      const market = noise() * 0.022 + Math.sin(t / 43) * 0.0014;
      for (let j = 0; j < stockCount; j++) {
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
        series[j][t] = Object.freeze({
          open, high, low, close, volume,
          tradable: !suspended,
          buyable: !suspended && !upLocked,
          sellable: !suspended && !downLocked,
        });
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
    const j = slot.get(id);
    if (j === undefined) throw new RangeError('无此模拟证券');
    return prices[j][index];
  }

  // O(T) 预展开每只标的在任意交易日 t 可见的最新财报快照，将 fundamentals 查询由 O(Q) findLast 降至 O(1)
  const reportAtDay = stocks.map((_, j) => {
    const timeline = Array(end + 1).fill(null);
    const releases = [];
    for (let q = 0; ; q++) {
      const periodIndex = q * 63;
      const releaseIndex = periodIndex + 15 + (j * 5 + q * 3) % 16;
      if (releaseIndex > end) break;
      const growth = 0.07 + 0.12 * Math.sin(q * 0.61 + j * 0.83) + 0.09 * Math.sin(q * 0.33 - j);
      const cashConversion = 0.93 + 0.24 * Math.sin(q * 0.68 + j * 0.9);
      const debtRatio = 0.41 + 0.16 * Math.sin(q * 0.39 + j * 0.5);
      releases.push({
        releaseIndex,
        data: Object.freeze({ reported: dates[releaseIndex], periodEnd: dates[periodIndex], growth, cashConversion, debtRatio }),
      });
    }
    let ptr = 0;
    let current = null;
    for (let t = 0; t <= end; t++) {
      while (ptr < releases.length && releases[ptr].releaseIndex <= t) {
        current = releases[ptr++].data;
      }
      timeline[t] = current;
    }
    return timeline;
  });

  function fundamentals(id, index) {
    checkIndex(index);
    const j = slot.get(id);
    if (j === undefined) throw new RangeError('无此模拟证券');
    return reportAtDay[j][index];
  }
  function span(horizon) {
    if (!Object.hasOwn(horizons, horizon)) throw new RangeError('未知投资周期');
    return horizons[horizon];
  }
  function checkMethod(method) {
    if (method !== 'model' && method !== 'rule') throw new RangeError('未知策略');
  }

  // 跨周期共享基础日度滚动统计缓存（dailyReturn / quarterReturn / shortMomentum / volatility / volumeRatio）
  // 复用静态 Float64Array(20) 消除 324,000+ 次 slice/map 临时数组分配，同时严格保持与原左结合求和完全一致的 IEEE-754 浮点顺序
  const baseFrames = Array(end + 1);
  let baseBuiltThrough = warmup - 1;
  const _retScratch = new Float64Array(20);

  function ensureBaseStats(through) {
    for (let t = baseBuiltThrough + 1; t <= through; t++) {
      const dayStats = Array(stockCount);
      for (let j = 0; j < stockCount; j++) {
        const bars = prices[j];
        const b = bars[t];
        const close = b.close;
        let retSum = 0;
        for (let k = 0; k < 20; k++) {
          const r = bars[t - 19 + k].close / bars[t - 20 + k].close - 1;
          _retScratch[k] = r;
          retSum += r;
        }
        const avg = retSum / 20;
        let sqSum = 0;
        for (let k = 0; k < 20; k++) {
          const diff = _retScratch[k] - avg;
          sqSum += diff * diff;
        }
        let volSum = 0;
        for (let k = t - 20; k < t; k++) {
          volSum += bars[k].volume;
        }
        dayStats[j] = {
          dailyReturn: close / bars[t - 1].close - 1,
          quarterReturn: close / bars[t - 60].close - 1,
          shortMomentum: close / bars[t - 5].close - 1,
          mediumMomentum: close / bars[t - 20].close - 1,
          volatility: Math.sqrt(sqSum / 20),
          volumeRatio: b.volume / (volSum / 20),
          report: reportAtDay[j][t],
        };
      }
      baseFrames[t] = dayStats;
    }
    if (through > baseBuiltThrough) baseBuiltThrough = through;
  }

  const featuresByHorizon = { short: null, medium: null, long: null };
  const featuresThrough = { short: warmup - 1, medium: warmup - 1, long: warmup - 1 };

  function features(horizon, through) {
    span(horizon);
    if (!featuresByHorizon[horizon]) featuresByHorizon[horizon] = Array(end + 1);
    const frames = featuresByHorizon[horizon];
    const built = featuresThrough[horizon];
    if (through <= built) return frames;
    ensureBaseStats(through);
    const isShort = horizon === 'short';
    const isMedium = horizon === 'medium';

    for (let t = built + 1; t <= through; t++) {
      const base = baseFrames[t];
      let momSum = 0;
      for (let j = 0; j < stockCount; j++) {
        const s = base[j];
        momSum += isShort ? s.shortMomentum : isMedium ? s.mediumMomentum : s.quarterReturn;
      }
      const peerReturn = momSum / stockCount;
      const dayFrame = Array(stockCount);
      for (let j = 0; j < stockCount; j++) {
        const s = base[j];
        const momentum = isShort ? s.shortMomentum : isMedium ? s.mediumMomentum : s.quarterReturn;
        const relativeMomentum = momentum - peerReturn;
        let x, ruleSignal;
        if (isShort) {
          x = [relativeMomentum, s.dailyReturn, s.volatility, Math.log(0.1 + s.volumeRatio)];
          ruleSignal = relativeMomentum + 0.008 * (Math.min(2, s.volumeRatio) - 1);
        } else if (isMedium) {
          x = [relativeMomentum, s.quarterReturn, s.volatility, s.shortMomentum];
          ruleSignal = relativeMomentum + 0.25 * s.quarterReturn - s.volatility;
        } else {
          const f = s.report;
          x = [f.growth, f.cashConversion, f.debtRatio, relativeMomentum];
          ruleSignal = 0.55 * f.growth + 0.17 * (f.cashConversion - 1) + 0.15 * (0.5 - f.debtRatio) + 0.15 * relativeMomentum;
        }
        dayFrame[j] = {
          metrics: Object.freeze({
            momentum,
            dailyReturn: s.dailyReturn,
            quarterReturn: s.quarterReturn,
            report: s.report,
            shortMomentum: s.shortMomentum,
            volatility: s.volatility,
            volumeRatio: s.volumeRatio,
            relativeMomentum,
            ruleSignal,
          }),
          x,
          ruleSignal,
        };
      }
      frames[t] = dayFrame;
    }
    featuresThrough[horizon] = through;
    return frames;
  }

  const _eligIdx = new Int32Array(stockCount);
  const _eligRet = new Float64Array(stockCount);

  // 样本仅在下一日开盘可买、持有期末开盘可卖且已到达训练截止日时计入。
  function fit(horizon, cut) {
    const window = span(horizon);
    const maxSignal = cut - window - 1;
    if (maxSignal < warmup) return null;
    const frame = features(horizon, maxSignal);
    const xs = [];
    const ys = [];
    for (let t = warmup; t <= maxSignal; t++) {
      let eCount = 0;
      let eSum = 0;
      const dayFrame = frame[t];
      for (let j = 0; j < stockCount; j++) {
        const bars = prices[j];
        const enter = bars[t + 1];
        const exit = bars[t + 1 + window];
        if (bars[t].tradable && enter.buyable && exit.sellable) {
          const ret = exit.open / enter.open - 1;
          _eligIdx[eCount] = j;
          _eligRet[eCount] = ret;
          eCount++;
          eSum += ret;
        }
      }
      if (eCount < 2) continue;
      const peer = eSum / eCount;
      for (let k = 0; k < eCount; k++) {
        xs.push(dayFrame[_eligIdx[k]].x);
        ys.push(_eligRet[k] - peer);
      }
    }
    const n = xs.length;
    if (n < 120) return null;

    // 4 维特征单遍均值、单遍标准差与展开式正规方程累加（彻底消除 8 次全样本 map 与 9,000 个标准化临时数组）
    let sum0 = 0, sum1 = 0, sum2 = 0, sum3 = 0, ySum = 0;
    for (let ix = 0; ix < n; ix++) {
      const x = xs[ix];
      sum0 += x[0];
      sum1 += x[1];
      sum2 += x[2];
      sum3 += x[3];
      ySum += ys[ix];
    }
    const m0 = sum0 / n, m1 = sum1 / n, m2 = sum2 / n, m3 = sum3 / n;
    const intercept = ySum / n;

    let v0 = 0, v1 = 0, v2 = 0, v3 = 0;
    for (let ix = 0; ix < n; ix++) {
      const x = xs[ix];
      const d0 = x[0] - m0, d1 = x[1] - m1, d2 = x[2] - m2, d3 = x[3] - m3;
      v0 += d0 * d0;
      v1 += d1 * d1;
      v2 += d2 * d2;
      v3 += d3 * d3;
    }
    const s0 = Math.max(1e-12, Math.sqrt(v0 / n));
    const s1 = Math.max(1e-12, Math.sqrt(v1 / n));
    const s2 = Math.max(1e-12, Math.sqrt(v2 / n));
    const s3 = Math.max(1e-12, Math.sqrt(v3 / n));
    const offsets = [m0, m1, m2, m3];
    const scales = [s0, s1, s2, s3];

    const ridge = 0.8 * n;
    const matrix = [
      [ridge, 0, 0, 0, 0],
      [0, ridge, 0, 0, 0],
      [0, 0, ridge, 0, 0],
      [0, 0, 0, ridge, 0],
    ];
    const r0 = matrix[0], r1 = matrix[1], r2 = matrix[2], r3 = matrix[3];
    for (let ix = 0; ix < n; ix++) {
      const x = xs[ix];
      const z0 = (x[0] - m0) / s0;
      const z1 = (x[1] - m1) / s1;
      const z2 = (x[2] - m2) / s2;
      const z3 = (x[3] - m3) / s3;
      const yc = ys[ix] - intercept;

      r0[0] += z0 * z0; r0[1] += z0 * z1; r0[2] += z0 * z2; r0[3] += z0 * z3; r0[4] += z0 * yc;
      r1[0] += z1 * z0; r1[1] += z1 * z1; r1[2] += z1 * z2; r1[3] += z1 * z3; r1[4] += z1 * yc;
      r2[0] += z2 * z0; r2[1] += z2 * z1; r2[2] += z2 * z2; r2[3] += z2 * z3; r2[4] += z2 * yc;
      r3[0] += z3 * z0; r3[1] += z3 * z1; r3[2] += z3 * z2; r3[3] += z3 * z3; r3[4] += z3 * yc;
    }

    // 正岭惩罚保证系数矩阵正定。消元仅针对四个指标。
    for (let i = 0; i < 4; i++) {
      const rowI = matrix[i];
      const diag = rowI[i];
      for (let k = i; k <= 4; k++) rowI[k] /= diag;
      for (let j = 0; j < 4; j++) {
        if (j !== i) {
          const rowJ = matrix[j];
          const a = rowJ[i];
          for (let k = i; k <= 4; k++) rowJ[k] -= a * rowI[k];
        }
      }
    }
    return { offsets, scales, intercept, weights: [r0[4], r1[4], r2[4], r3[4]], samples: n, cut };
  }

  const models = new Map();
  function modelAt(horizon, cut) {
    const key = horizon + ':' + cut;
    let cached = models.get(key);
    if (cached === undefined) {
      cached = fit(horizon, cut);
      models.set(key, cached);
    }
    return cached;
  }
  function modelInfo(horizon) {
    span(horizon);
    const m = modelAt(horizon, trainCut);
    return {
      type: '岭回归',
      trainStart: dates[warmup],
      trainEnd: dates[trainCut],
      samples: m.samples,
      features: [...featureNames[horizon]],
      weights: [...m.weights],
    };
  }

  function explainPrediction(model, values, labels) {
    const offsets = model.offsets;
    const scales = model.scales;
    const weights = model.weights;
    const interceptPp = 100 * model.intercept;
    let totalPp = interceptPp;
    const terms = Array(4);
    for (let k = 0; k < 4; k++) {
      const raw = values[k];
      const meanVal = offsets[k];
      const scale = scales[k];
      const weight = weights[k];
      const standardized = (raw - meanVal) / scale;
      const contributionPp = 100 * standardized * weight;
      totalPp += contributionPp;
      terms[k] = Object.freeze({
        label: labels[k],
        raw,
        mean: meanVal,
        scale,
        standardized,
        weight,
        contributionPp,
      });
    }
    return Object.freeze({ interceptPp, totalPp, terms: Object.freeze(terms) });
  }

  function compareRankRows(a, b) {
    const va = a.value === null ? -Infinity : a.value;
    const vb = b.value === null ? -Infinity : b.value;
    if (vb !== va) return vb - va;
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
  }

  const EMPTY_RANK = Object.freeze([]);
  const ranks = new Map();
  function rank(horizon, index, method = 'model') {
    const window = span(horizon);
    checkIndex(index);
    checkMethod(method);
    if (index < warmup) return EMPTY_RANK;
    const key = horizon + ':' + index + ':' + method;
    const cached = ranks.get(key);
    if (cached !== undefined) return cached;

    const isRule = method === 'rule';
    const m = isRule ? null : modelAt(horizon, index < trainCut ? index : trainCut);
    const threshold = isRule ? 0.01 : Math.round(15 * Math.sqrt(window / 5)) / 10000;
    const thresholdNote = isRule
      ? '规则分数的演示门槛为 0.010。'
      : '演示门槛以5日的15基点为起点，按观察天数比的平方根放大并取整到基点。这个选择未经获利验证。';
    const label = isRule ? '综合规则指标' : '预测相对收益';
    const boundary = isRule ? threshold.toFixed(3) : pct(threshold, 2);
    const invNull = '待训练样本达到要求后，再按当日预测和交易状态评估。';
    const invBuy = label + '回到' + boundary + '及以下，或当日不可买，就退出「考虑买入」。';
    const invSkip = label + '回升到-' + boundary + '或以上就退出「放弃本次」。当日可买且超过' + boundary + '时转为「考虑买入」。';
    const invWait = label + '低于-' + boundary + '时改为「放弃本次」，当日可买且超过' + boundary + '时改为「考虑买入」。';

    const labels = featureNames[horizon];
    const isLong = horizon === 'long';
    const isShort = horizon === 'short';
    const asOf = dates[index];
    const dayFrame = features(horizon, index)[index];
    const rows = Array(stockCount);

    for (let j = 0; j < stockCount; j++) {
      const item = dayFrame[j];
      const metrics = item.metrics;
      const bars = prices[j][index];
      const attribution = m ? explainPrediction(m, item.x, labels) : null;
      const expected = attribution ? attribution.totalPp / 100 : null;
      const value = isRule ? item.ruleSignal : expected;
      let stance = '继续等';
      if (value !== null) {
        if (bars.buyable && value > threshold) stance = '考虑买入';
        if (value < -threshold) stance = '放弃本次';
      }

      let reason;
      if (isRule) {
        if (isLong) {
          reason = '最新模拟披露的营收同比' + pct(metrics.report.growth) +
            '，经营现金流为净利润的' + metrics.report.cashConversion.toFixed(2) + '倍，负债率' + pct(metrics.report.debtRatio) +
            '，近60个演示日相对股票池涨跌幅为' + pct(metrics.relativeMomentum) + '。';
        } else {
          reason = '近' + window + '个演示日的涨幅比同期股票池' + (metrics.relativeMomentum >= 0 ? '高' : '低') +
            pct(Math.abs(metrics.relativeMomentum)) + '，' +
            (isShort ? '量比' + metrics.volumeRatio.toFixed(2) : '日波动' + pct(metrics.volatility)) + '。';
        }
      } else if (expected === null) {
        reason = '此时可用的完整训练样本不足。';
      } else {
        reason = '模型估计未来' + window + '个演示日相对股票池的收益为' + pct(expected, 2) + '。';
      }
      if (!bars.tradable) reason += ' 当日模拟停牌。';
      else if (!bars.buyable) reason += ' 当日模拟涨停封板。';

      const invalid = value === null ? invNull : stance === '考虑买入' ? invBuy : stance === '放弃本次' ? invSkip : invWait;
      rows[j] = {
        id: stocks[j].id,
        expected,
        attribution,
        threshold,
        thresholdNote,
        value,
        stance,
        reason,
        invalid,
        metrics,
        asOf,
        horizonDays: window,
        method,
        score: 0,
      };
    }

    rows.sort(compareRankRows);
    const denom = stockCount - 1;
    for (let j = 0; j < stockCount; j++) {
      const row = rows[j];
      row.score = row.value === null ? 0 : Math.round(100 * (denom - j) / denom);
      Object.freeze(row);
    }
    Object.freeze(rows);
    ranks.set(key, rows);
    return rows;
  }

  const seriesCache = new Map();
  function simulate(horizon, until, method, count, feeBps) {
    const key = horizon + ':' + until + ':' + method + ':' + count + ':' + feeBps;
    const cached = seriesCache.get(key);
    if (cached !== undefined) return cached;

    const test = trainCut + 1;
    const window = span(horizon);
    const feeRate = feeBps / 10000;
    const onePlusFee = 1 + feeRate;
    const isBenchmark = method === 'benchmark';
    const holdings = new Float64Array(stockCount);
    const targets = new Float64Array(stockCount);
    const demand = new Float64Array(stockCount);
    const pickedMask = new Uint8Array(stockCount);
    const newPosMask = new Uint8Array(stockCount);
    const priority = new Int32Array(stockCount);
    let priorityLen = 0;
    let cash = cashAtStart;
    let signal = test;

    const equity = Array(until - test + 1);
    equity[0] = 1;
    const ledger = [];

    function total(t) {
      let held = 0;
      for (let j = 0; j < stockCount; j++) {
        const qty = holdings[j];
        if (qty !== 0) held += qty * prices[j][t].close;
      }
      return cash + held;
    }

    function plan(t) {
      pickedMask.fill(0);
      priorityLen = 0;
      if (isBenchmark) {
        for (let j = 0; j < stockCount; j++) {
          priority[priorityLen++] = j;
          pickedMask[j] = 1;
        }
      } else {
        const ranked = rank(horizon, t, method);
        for (let i = 0; i < ranked.length && priorityLen < count; i++) {
          if (ranked[i].stance === '考虑买入') {
            const j = slot.get(ranked[i].id);
            priority[priorityLen++] = j;
            pickedMask[j] = 1;
          }
        }
      }
      const budget = total(t) / (isBenchmark ? stockCount : count);
      for (let j = 0; j < stockCount; j++) {
        targets[j] = pickedMask[j]
          ? 100 * Math.floor(budget / (prices[j][t].close * onePlusFee * 100))
          : 0;
      }
      signal = t;
    }

    function trade(t, j, qty) {
      const price = prices[j][t].open;
      const notional = qty * price;
      const absQty = qty > 0 ? qty : -qty;
      const fee = Math.abs(notional) * feeRate;
      cash -= notional + fee;
      holdings[j] += qty;
      ledger.push({
        date: dates[t],
        signalDate: dates[signal],
        id: stocks[j].id,
        side: qty > 0 ? 'buy' : 'sell',
        quantity: absQty,
        qty: absQty,
        price,
        fee,
      });
    }

    plan(test);
    for (let t = test + 1; t <= until; t++) {
      let heldCount = 0;
      for (let j = 0; j < stockCount; j++) {
        let qty = holdings[j];
        if (qty > targets[j] && prices[j][t].sellable) {
          trade(t, j, targets[j] - qty);
          qty = holdings[j];
        }
        if (qty > 0) heldCount++;
      }

      // 无法卖出的旧仓仍占名额，剩余名额按收盘时的选股排名分配。
      const availableSlots = count - heldCount;
      newPosMask.fill(0);
      if (availableSlots > 0) {
        let taken = 0;
        for (let p = 0; p < priorityLen && taken < availableSlots; p++) {
          const j = priority[p];
          if (holdings[j] === 0 && targets[j] > 0 && prices[j][t].buyable) {
            newPosMask[j] = 1;
            taken++;
          }
        }
      }

      let required = 0;
      for (let j = 0; j < stockCount; j++) {
        const qty = holdings[j];
        if (prices[j][t].buyable && (qty > 0 || newPosMask[j] === 1) && targets[j] > qty) {
          const diff = targets[j] - qty;
          demand[j] = diff;
          required += diff * prices[j][t].open * onePlusFee;
        } else {
          demand[j] = 0;
        }
      }

      const fraction = required > cash ? (cash > 0 ? cash : 0) / required : 1;
      for (let j = 0; j < stockCount; j++) {
        const d = demand[j];
        if (d > 0) {
          const fill = Math.floor(d * fraction / 100) * 100;
          if (fill > 0) trade(t, j, fill);
        }
      }

      equity[t - test] = total(t) / cashAtStart;
      if (!isBenchmark && (t - test) % window === 0 && t < until) plan(t);
    }

    const result = { equity, ledger };
    seriesCache.set(key, result);
    return result;
  }

  function backtest(horizon, index, method = 'model', count = 3, feeBps = 10) {
    const window = span(horizon);
    checkIndex(index);
    checkMethod(method);
    if (index <= trainCut) throw new RangeError('该日期尚无样本外模拟区间');
    if (!Number.isInteger(count) || count < 1 || count > stockCount) throw new RangeError('持仓数量应为1至12');
    if (!Number.isFinite(feeBps) || feeBps < 0 || feeBps > 100) throw new RangeError('单边费用应为0至100个基点');
    const bet = simulate(horizon, index, method, count, feeBps);
    const rule = method === 'rule' ? bet : simulate(horizon, index, 'rule', count, feeBps);
    const benchmark = simulate(horizon, index, 'benchmark', stockCount, feeBps);

    let scheduled = 0, completed = 0, pending = 0, noCandidate = 0;
    for (let t = trainCut + 1; t <= index; t += window) {
      scheduled++;
      if (t + 1 + window <= index) completed++;
      else pending++;
      const ranked = rank(horizon, t, method);
      let hasBuy = false;
      for (let i = 0; i < ranked.length; i++) {
        if (ranked[i].stance === '考虑买入') {
          hasBuy = true;
          break;
        }
      }
      if (!hasBuy) noCandidate++;
    }
    const sampleSummary = { scheduled, completed, pending, noCandidate };

    let peak = 1;
    let maxDrawdown = 0;
    const eq = bet.equity;
    for (let i = 0; i < eq.length; i++) {
      const point = eq[i];
      if (point > peak) peak = point;
      const dd = 1 - point / peak;
      if (dd > maxDrawdown) maxDrawdown = dd;
    }
    return {
      dates: dates.slice(trainCut + 1, index + 1),
      equity: eq,
      rule: rule.equity,
      benchmark: benchmark.equity,
      totalReturn: eq[eq.length - 1] - 1,
      maxDrawdown,
      trades: bet.ledger.length,
      ledger: bet.ledger,
      trainEnd: dates[trainCut],
      testStart: dates[trainCut + 1],
      sampleSummary,
      details: '固定模拟股票池12只，演示日历仅跳过周末。模型在' + dates[trainCut] + '冻结。' +
        '仅使用截止时已披露的数据和已走完持有期的标签。每' + window + '个演示日收盘选最多' + count + '只满足买入条件的股票，未用名额保留现金；目标按收盘价和100股一手计算。' +
        '下一可成交日开盘先卖后买，无法卖出的旧仓仍占名额，新仓按信号排名等候。遇停牌或单向封板顺延至目标更新。单边费率' + feeBps +
        '基点，滑点为零；期末未卖持仓按收盘计价。基准为同池等额买入持有，使用相同费用、成交约束。',
    };
  }

  const api = Object.freeze({
    stocks: Object.freeze(stocks),
    dates,
    start,
    end,
    horizons,
    bar,
    rank,
    backtest,
    modelInfo,
    fundamentals,
  });
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.Quant = api;
})(globalThis);
