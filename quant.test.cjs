const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { runInNewContext } = require('node:vm');
const q = require('./quant.js');

test('market panel has aligned dates, valid OHLC, explicit simulation symbols and execution states', () => {
  assert.equal(q.stocks.length, 12);
  assert.deepEqual(q.horizons,{short:5,medium:20,long:250});
  assert.ok(q.start >= 1500);
  assert.equal(q.end - q.start, q.horizons.long + 1);
  assert.equal(q.dates[q.start], '2026-12-01');
  const locked = { up: 0, down: 0, suspended: 0 };
  for (const stock of q.stocks) {
    assert.match(stock.id, /^DEMO\d\d$/);
    for (let t = 0; t <= q.end; t++) {
      const b = q.bar(stock.id,t);
      assert.ok(b.low > 0 && b.high >= Math.max(b.open,b.close) && b.low <= Math.min(b.open,b.close));
      if (!b.tradable) {
        assert.equal(b.volume, 0);
        assert.equal(b.buyable || b.sellable, false);
        assert.equal(b.close, q.bar(stock.id,t-1).close);
        locked.suspended++;
      } else {
        if (!b.buyable) locked.up++;
        if (!b.sellable) locked.down++;
      }
      if (t > 0) assert.ok(q.dates[t] > q.dates[t-1]);
    }
  }
  assert.ok(Object.values(locked).every(n => n > 0));
});

test('financials enter the model only from their release date', () => {
  for (const {id} of q.stocks) {
    let prior = null, releases = 0;
    for (let t = 0; t <= q.end; t++) {
      const f = q.fundamentals(id,t);
      if (f === null) {
        assert.equal(prior, null);
        continue;
      }
      assert.ok(f.periodEnd < f.reported && f.reported <= q.dates[t]);
      if (!prior || f.reported !== prior.reported) {
        assert.equal(q.dates[t],f.reported);
        releases++;
      }
      prior = f;
    }
    assert.ok(releases >= 10);
  }
});

test('three fitted models and transparent rules generate horizon-specific signals', () => {
  const universe = q.stocks.map(s => s.id).sort();
  const leaders = new Set();
  for (const h of Object.keys(q.horizons)) {
    const info = q.modelInfo(h);
    assert.ok(info.samples > 2000);
    assert.ok(info.weights.every(Number.isFinite));
    assert.ok(info.weights.some(x => Math.abs(x) > 0.0001));
    assert.equal(info.weights.length,info.features.length);
    const model = q.rank(h,q.start);
    const rule = q.rank(h,q.start,'rule');
    assert.deepEqual(model.map(r => r.id).sort(),universe);
    assert.ok(model.every(r => Number.isFinite(r.expected) && r.reason && r.invalid));
    assert.ok(rule.every(r => r.expected === null));
    assert.notDeepEqual(rule.map(r => r.id),model.map(r => r.id));
    leaders.add(model[0].id);
  }
  assert.ok(leaders.size >= 2);
  assert.equal(q.rank('medium',35).length,0);
  const early = q.rank('long',250);
  assert.equal(early.length,12);
  assert.ok(early.every(r => r.expected === null && r.stance === '继续等'));
  const first = q.rank('long',60,'rule');
  const momentum = first.map(r => q.bar(r.id,60).close / q.bar(r.id,0).close - 1);
  const market = momentum.reduce((sum,r) => sum + r,0) / first.length;
  first.forEach((row,j) => {
    assert.equal(row.horizonDays,250);
    assert.ok(Math.abs(row.metrics.relativeMomentum - (momentum[j] - market)) < 1e-12);
  });
  const yearly = q.backtest('long',q.start);
  assert.ok(yearly.dates.length > 3 * 250);
  const yearLength = 250;
  const testStart = q.dates.indexOf(yearly.testStart);
  for (let t = testStart; t + yearLength < q.start; t += yearLength) {
    const signals = q.rank('long',t).filter(r => r.stance === '考虑买入');
    if (signals.length) assert.ok(yearly.ledger.some(fill => fill.signalDate === q.dates[t]));
  }
});

test('predictions reconcile from signed per-feature percentage points, with independent horizon gates', () => {
  const thresholds = {short:0.0015,medium:0.003,long:0.0106};
  for (const horizon of Object.keys(thresholds)) {
    const labels = q.modelInfo(horizon).features;
    for (const row of q.rank(horizon,q.start)) {
      assert.equal(row.threshold,thresholds[horizon]);
      assert.match(row.thresholdNote,/演示门槛/);
      const {interceptPp,terms,totalPp}=row.attribution;
      assert.deepEqual(terms.map(t => t.label),labels);
      let sum = interceptPp;
      for (const term of terms) {
        assert.equal(term.standardized,(term.raw - term.mean) / term.scale);
        assert.ok(term.scale > 0);
        assert.ok(Math.abs(term.contributionPp - 100 * term.standardized * term.weight) < 1e-12);
        sum += term.contributionPp;
      }
      assert.ok(Math.abs(sum - totalPp) < 1e-12);
      assert.ok(Math.abs(sum - 100 * row.expected) < 1e-12);
      const enter = q.bar(row.id,q.start).buyable && row.expected > row.threshold;
      assert.equal(row.stance,enter ? '考虑买入' : row.expected < -row.threshold ? '放弃本次' : '继续等');
    }
    assert.ok(q.rank(horizon,q.start,'rule').every(r => r.threshold === 0.01 && r.attribution === null));
    assert.ok(q.rank(horizon,60).every(r => r.attribution === null));
  }
});

test('all daily net values reconcile to trades, fees and same-day closing marks', () => {
  for (const horizon of Object.keys(q.horizons)) {
    for (const method of ['model','rule']) {
      const b = q.backtest(horizon,q.start,method,3,17);
      assert.ok(b.trainEnd < b.testStart);
      assert.equal(b.dates[0],b.testStart);
      assert.equal(b.equity[0],1);
      assert.equal(b.trades,b.ledger.length);
      const holdings = new Map(q.stocks.map(s => [s.id,0]));
      let cash = 1_000_000, tradePtr = 0, peak = 1, maxDrawdown = 0;
      b.dates.forEach((day,i) => {
        const dateIndex = q.dates.indexOf(day);
        while (tradePtr < b.trades && b.ledger[tradePtr].date === day) {
          const fill = b.ledger[tradePtr++];
          const bar = q.bar(fill.id,dateIndex);
          assert.ok(fill.signalDate < day);
          assert.ok(fill.side === 'buy' ? bar.buyable : bar.sellable);
          assert.equal(fill.price,bar.open);
          assert.ok(fill.qty > 0 && fill.qty % 100 === 0);
          const signed = fill.qty * (fill.side === 'buy' ? 1 : -1);
          assert.ok(Math.abs(fill.fee - fill.price * fill.qty * 0.0017) < 0.00001);
          cash -= signed * fill.price + fill.fee;
          holdings.set(fill.id,holdings.get(fill.id) + signed);
          assert.ok(cash > -1e-6 && holdings.get(fill.id) >= 0);
        }
        let nav = cash;
        for (const [id,qty] of holdings) nav += qty * q.bar(id,dateIndex).close;
        assert.ok(Math.abs(nav / 1_000_000 - b.equity[i]) < 1e-10);
        peak = Math.max(peak,b.equity[i]);
        maxDrawdown = Math.max(maxDrawdown,1 - b.equity[i] / peak);
      });
      assert.equal(tradePtr,b.trades);
      assert.equal(b.maxDrawdown,maxDrawdown);
      assert.equal(b.totalReturn,b.equity.at(-1) - 1);
      assert.ok(b.equity.length === b.rule.length && b.rule.length === b.benchmark.length);
      if (method === 'rule') assert.deepEqual(b.equity,b.rule);
    }
  }
});

test('future price shocks cannot change the current ranking, fitted model or evaluated history', () => {
  const source = readFileSync(join(__dirname,'quant.js'),'utf8');
  const altered = source.replace('const market = noise() * 0.022', 'const market = (t > start ? 0.09 : 0) + noise() * 0.022');
  assert.notEqual(altered,source);
  const context = {};
  runInNewContext(altered,context);
  const alternate = context.Quant;
  const id = q.stocks[0].id;
  assert.notEqual(alternate.bar(id,q.end).close,q.bar(id,q.end).close);
  for (const h of Object.keys(q.horizons)) {
    assert.equal(JSON.stringify(alternate.modelInfo(h)),JSON.stringify(q.modelInfo(h)));
    assert.equal(JSON.stringify(alternate.rank(h,q.start)),JSON.stringify(q.rank(h,q.start)));
    assert.equal(JSON.stringify(alternate.backtest(h,q.start)),JSON.stringify(q.backtest(h,q.start)));
    const longer = q.backtest(h,q.start+1);
    assert.deepEqual(longer.equity.slice(0,-1),q.backtest(h,q.start).equity);
    assert.deepEqual(longer.ledger.filter(x => x.date <= q.dates[q.start]),q.backtest(h,q.start).ledger);
  }
});

test('holdout shocks cannot enter any frozen fit, attribution, gate or training-period signal', () => {
  const source = readFileSync(join(__dirname,'quant.js'),'utf8');
  const marketLine = 'const market = noise() * 0.022';
  const altered = source.replace(marketLine, 'const market = (t > trainCut ? 0.002 : 0) + noise() * 0.022');
  assert.notEqual(altered,source);
  const other = {};
  runInNewContext(altered,other);
  const trainDay = q.dates.indexOf(q.modelInfo('long').trainEnd);
  for (const h of Object.keys(q.horizons)) {
    assert.equal(JSON.stringify(other.Quant.modelInfo(h)),JSON.stringify(q.modelInfo(h)));
    for (const day of [trainDay - 40,trainDay]) {
      const rows = q.rank(h,day);
      assert.ok(rows.every(r => r.attribution !== null));
      assert.equal(JSON.stringify(other.Quant.rank(h,day)),JSON.stringify(rows));
    }
  }
  assert.notEqual(other.Quant.bar('DEMO01',q.start).close,q.bar('DEMO01',q.start).close);
});

test('inputs at the simulation boundary reject unknown values', () => {
  assert.throws(() => q.bar('DEMO00',q.start),RangeError);
  assert.throws(() => q.bar('DEMO01',q.end+1),RangeError);
  assert.throws(() => q.rank('year',q.start),RangeError);
  assert.throws(() => q.rank('long',q.start,'llm'),RangeError);
  assert.throws(() => q.backtest('short',q.start,'model',0),RangeError);
  assert.throws(() => q.backtest('short',q.start,'model',3,-1),RangeError);
  assert.throws(() => q.backtest('short',10),RangeError);
});

test('an unsellable position occupies a slot; new buys follow signal rank when slots are scarce', () => {
  for (const method of ['model','rule']) {
    for (const count of [1,3,5]) {
      const run = q.backtest('short',q.end,method,count);
      const held = new Map();
      for (const fill of run.ledger) {
        const quantity = (held.get(fill.id) || 0) + (fill.side === 'buy' ? fill.qty : -fill.qty);
        if (quantity > 0) held.set(fill.id,quantity);
        else held.delete(fill.id);
        assert.ok(held.size <= count,fill.date+' '+method+' holds '+held.size+' with limit '+count);
      }
    }
  }
  const date = q.dates.indexOf('2026-02-26');
  const run = q.backtest('short',date,'model',3);
  assert.equal(q.bar('DEMO09',date).sellable,false);
  const picks = q.rank('short',date-1).filter(r => r.stance === '考虑买入').slice(0,3);
  const bought = run.ledger.filter(f => f.date === q.dates[date] && f.side === 'buy').map(f => f.id);
  assert.deepEqual(bought.sort(),picks.slice(0,2).map(r => r.id).sort());
});

test('reconsideration text reflects both buy and abandon transitions, including the intermediate wait', () => {
  const current = q.rank('medium',q.start).find(r => r.id === 'DEMO11');
  const next = q.rank('medium',q.start+1).find(r => r.id === current.id);
  assert.equal(current.stance,'放弃本次');
  assert.equal(next.stance,'继续等');
  assert.ok(next.value >= -current.threshold && next.value <= current.threshold);
  assert.match(current.invalid,/-0\.30%/);
  assert.match(next.invalid,/-0\.30%/);
  assert.match(next.invalid,/考虑买入/);
  assert.match(next.invalid,/放弃本次/);
});

test('sample counts only mature after the last holding-period open, and empty signals still count', () => {
  const first = q.dates.indexOf(q.backtest('long',q.start).testStart);
  for (const [offset,scheduled,completed] of [[0,1,0],[250,2,0],[251,2,1],[500,3,1],[501,3,2]]) {
    const report = q.backtest('long',first+offset);
    assert.equal(report.sampleSummary.scheduled,scheduled);
    assert.equal(report.sampleSummary.completed,completed);
    assert.equal(report.sampleSummary.pending,scheduled-completed);
  }
  for (const method of ['model','rule']) {
    const horizon = 'medium', window = q.horizons[horizon];
    const plans = q.dates.slice(first,q.start+1).filter((_,i) => i % window === 0);
    const empty = plans.filter(date => q.rank(horizon,q.dates.indexOf(date),method).every(r => r.stance !== '考虑买入'));
    const s = q.backtest(horizon,q.start,method,1).sampleSummary;
    assert.deepEqual(s,{scheduled:plans.length,completed:Math.floor((q.start - first - 1) / window),
      pending:plans.length - Math.floor((q.start - first - 1) / window),noCandidate:empty.length});
    assert.deepEqual(s,q.backtest(horizon,q.start,method,5,20).sampleSummary);
    if (method === 'model') assert.ok(s.noCandidate > 0);
  }
});
