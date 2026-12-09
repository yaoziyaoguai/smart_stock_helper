(() => {
  'use strict';
  const prefix = 'guanshi.watch.v1.';
  const horizons = { short: '短线', medium: '中线', long: '长线' };
  const methods = { model: '预测模型', rule: '透明规则' };
  const validStances = new Set(['考虑买入', '继续等', '放弃本次']);
  const percent = n => (n > 0 ? '+' : '') + (100 * n).toFixed(2) + '%';
  const key = (id, horizon, method) => prefix + id + '.' + horizon + '.' + method;
  const stockMap = new Map(Quant.stocks.map(s => [s.id, s]));
  const dateIndexMap = new Map(Quant.dates.map((d, i) => [d, i]));
  const stock = id => stockMap.get(id);
  const horizonLabel = h => horizons[h] + ' · ' + Quant.horizons[h] + ' 日';
  const has = (id, horizon, method) => localStorage.getItem(key(id, horizon, method)) !== null;
  let requestedRecord = null;

  function toggle(id, horizon, method, day) {
    const name = key(id, horizon, method);
    if (has(id, horizon, method)) { localStorage.removeItem(name); return false; }
    return add(id, horizon, method, day);
  }

  function add(id, horizon, method, day) {
    const name = key(id, horizon, method);
    if (has(id, horizon, method)) return false;
    const ranking = Quant.rank(horizon, day, method);
    let index = -1;
    for (let i = 0; i < ranking.length; i++) {
      if (ranking[i].id === id) { index = i; break; }
    }
    if (index === -1) throw new RangeError('所选日期没有该股票的信号');
    const r = ranking[index];
    const snapshot = capture(r, horizon, method, day);
    localStorage.setItem(name, JSON.stringify({ id, horizon, method, date: Quant.dates[day], rank: index + 1, stance: r.stance, snapshot }));
    return true;
  }

  function capture(signal, horizon, method, day) {
    const price = Quant.bar(signal.id, day).close;
    let facts = '当日收盘 ' + price.toFixed(2) + ' 元。';
    if (method === 'model') {
      const rules = Quant.rank(horizon, day, 'rule');
      let matchedRule = null;
      for (let i = 0; i < rules.length; i++) {
        if (rules[i].id === signal.id) { matchedRule = rules[i]; break; }
      }
      if (!matchedRule) throw new TypeError('所选日期缺少透明规则信号: ' + signal.id);
      facts += matchedRule.reason;
    }
    if (horizon === 'long') facts += '财务数据在 ' + signal.metrics.report.reported + ' 模拟披露。';
    return { reason: signal.reason, invalid: signal.invalid, facts };
  }

  function entries() {
    const out = [];
    const total = localStorage.length;
    const stockLen = Quant.stocks.length;
    for (let i = 0; i < total; i++) {
      const name = localStorage.key(i);
      if (!name.startsWith(prefix)) continue;
      const item = JSON.parse(localStorage.getItem(name));
      const day = dateIndexMap.get(item.date);
      if (
        !stockMap.has(item.id) ||
        !Object.hasOwn(horizons, item.horizon) ||
        !Object.hasOwn(methods, item.method) ||
        day === undefined ||
        !Number.isInteger(item.rank) || item.rank < 1 || item.rank > stockLen ||
        !validStances.has(item.stance) ||
        name !== key(item.id, item.horizon, item.method)
      ) {
        throw new Error('自选记录格式与当前模拟样本不一致');
      }
      if (Object.hasOwn(item, 'snapshot')) {
        const snap = item.snapshot;
        if (!snap || typeof snap.reason !== 'string' || typeof snap.invalid !== 'string' || typeof snap.facts !== 'string') {
          throw new Error('自选记录中的原始依据格式不正确');
        }
      }
      out.push({ ...item, day });
    }
    return out.sort((a, b) =>
      b.day - a.day ||
      (a.id < b.id ? -1 : a.id > b.id ? 1 : 0) ||
      Quant.horizons[a.horizon] - Quant.horizons[b.horizon] ||
      (a.method < b.method ? -1 : a.method > b.method ? 1 : 0)
    );
  }

  function outcome(id, horizon, signal, now) {
    const entry = signal + 1, exit = entry + Quant.horizons[horizon];
    if (now < entry) return { status: '待验证', message: '下一演示日开盘开始观察' };
    if (!Quant.bar(id, entry).buyable) return { status: '无法验证', message: '次日开盘无法买入' };
    if (exit > Quant.end) return { status: now === Quant.end ? '样本已结束' : '观察中', message: '本次演示结束时仍未满 ' + Quant.horizons[horizon] + ' 日' };
    if (now < exit) return { status: '观察中', message: '还有 ' + (exit - now) + ' 个演示日到期' };
    if (!Quant.bar(id, exit).sellable) return { status: '无法验证', message: '到期开盘无法卖出' };

    let peerSum = 0, peerCount = 0;
    const allStocks = Quant.stocks;
    for (let i = 0; i < allStocks.length; i++) {
      const sid = allStocks[i].id;
      if (Quant.bar(sid, signal).tradable && Quant.bar(sid, entry).buyable && Quant.bar(sid, exit).sellable) {
        peerSum += Quant.bar(sid, exit).open / Quant.bar(sid, entry).open - 1;
        peerCount++;
      }
    }
    const average = peerSum / peerCount;
    const value = Quant.bar(id, exit).open / Quant.bar(id, entry).open - 1;
    return {
      status: value > average ? '跑赢样本' : value < average ? '跑输样本' : '持平',
      message: '个股 ' + percent(value) + ' · 样本 ' + percent(average),
      detail: Quant.dates[entry] + ' 至 ' + Quant.dates[exit] + '，可比较样本 ' + peerCount + ' 只',
    };
  }

  function verdict(item) {
    const state = item.status === '跑赢样本' ? 'ahead' : item.status === '跑输样本' ? 'behind' : 'pending';
    return '<strong class="wt-status" data-state="' + state + '">' + item.status + '</strong><small>' + item.message + '</small>' + (item.detail ? '<small>' + item.detail + '</small>' : '');
  }
  const options = (labels, selected) => Object.entries(labels).map(([v, n]) => '<option value="' + v + '"' + (selected === v ? ' selected' : '') + '>' + n + '</option>').join('');

  function openRecord(record, source, context, trigger) {
    const { id, horizon, method, day, rank, stance } = record;
    const current = Quant.rank(horizon, context.day, method);
    const nowIndex = current.findIndex(r => r.id === id);
    const reviewed = outcome(id, horizon, day, context.day);
    let evidence = record.snapshot;
    if (!evidence) {
      const signal = Quant.rank(horizon, day, method).find(r => r.id === id);
      evidence = capture(signal, horizon, method, day);
    }
    const dialog = document.createElement('dialog');
    dialog.className = 'modal wt-dialog';
    dialog.setAttribute('aria-labelledby', 'wt-record-title');
    dialog.innerHTML = '<header><h2 id="wt-record-title"></h2><button class="btn" type="button" data-dismiss>关闭</button></header>' +
      '<p class="wt-context"></p><section><h3>信号日的判断</h3><p class="wt-origin"></p><dl class="wt-facts"></dl></section>' +
      '<section><h3>到期结果</h3><div class="wt-outcome"></div></section>' +
      '<section><h3>当前判断</h3><p class="wt-now"></p><button type="button" class="btn" data-current>查看当前个股</button></section>';
    dialog.querySelector('h2').textContent = stock(id).name + ' · 信号复盘';
    dialog.querySelector('.wt-context').textContent = horizonLabel(horizon) + ' · ' + methods[method] + ' · 虚构行情';
    const description = source === 'history' ? '按信号日可见数据重建的模拟历史。' :
      record.snapshot ? '加入自选时保存的原始依据。' : '旧记录保留了加入时的意见和名次。以下依据由当前版本按当日数据重建。';
    dialog.querySelector('.wt-origin').textContent = Quant.dates[day] + ' · ' + stance + ' · 第 ' + rank + ' 名。' + description;
    const details = dialog.querySelector('.wt-facts');
    for (const [label, value] of [['判断依据', evidence.reason], ['当时可见的数据', evidence.facts], ['改判条件', evidence.invalid]]) {
      const term = document.createElement('dt'), definition = document.createElement('dd');
      term.textContent = label; definition.textContent = value; details.append(term, definition);
    }
    dialog.querySelector('.wt-outcome').innerHTML = verdict(reviewed);
    if (reviewed.detail) dialog.querySelector('.wt-outcome').insertAdjacentHTML('beforeend', '<small>按次日开盘至到期开盘计算，未扣交易费用。</small>');
    dialog.querySelector('.wt-now').textContent = Quant.dates[context.day] + ' · ' + current[nowIndex].stance + ' · 第 ' + (nowIndex + 1) + ' 名。' + current[nowIndex].reason;
    dialog.querySelector('[data-dismiss]').onclick = () => dialog.close();
    dialog.querySelector('[data-current]').onclick = () => {
      dialog.close();
      context.openStock(id, horizon, method);
    };
    const dismissOnNavigation = () => dialog.close();
    dialog.addEventListener('close', () => {
      window.removeEventListener('hashchange', dismissOnNavigation);
      dialog.remove();
      if (trigger.isConnected) trigger.focus({ preventScroll: true });
    }, { once: true });
    window.addEventListener('hashchange', dismissOnNavigation, { once: true });
    document.body.append(dialog); dialog.showModal();
  }

  function dailyChanges(day) {
    const changes = [];
    const saved = entries();
    for (let i = 0; i < saved.length; i++) {
      const { id, horizon, method, day: added, stance: before } = saved[i];
      if (added >= day) continue;
      const ranked = Quant.rank(horizon, day, method);
      let matched = null;
      for (let k = 0; k < ranked.length; k++) {
        if (ranked[k].id === id) { matched = ranked[k]; break; }
      }
      if (!matched) throw new TypeError('当前日期缺少自选股票的信号: ' + id);
      const after = matched.stance;
      const daysLeft = added + 1 + Quant.horizons[horizon] - day;
      const due = daysLeft <= 0;
      if (before !== after || due) changes.push({ id, horizon, method, before, after, due, daysLeft });
    }
    return changes;
  }

  function render(container, context) {
    const saved = entries();
    const rows = saved.map((item, i) => {
      const rank = Quant.rank(item.horizon, context.day, item.method);
      const index = rank.findIndex(r => r.id === item.id);
      return '<tr><td><button type="button" class="wt-symbol" data-open="' + i + '" aria-label="复盘' + stock(item.id).name + '的自选记录">' + stock(item.id).name + '</button><small>' + horizonLabel(item.horizon) + ' · ' + methods[item.method] + '</small></td>' +
        '<td data-label="加入时"><strong>' + item.stance + ' · 第 ' + item.rank + ' 名</strong><small>' + item.date + '</small></td>' +
        '<td data-label="当前信号"><strong>' + rank[index].stance + ' · 第 ' + (index + 1) + ' 名</strong><small>' + Quant.dates[context.day] + '</small></td>' +
        '<td data-label="到期验证">' + verdict(outcome(item.id, item.horizon, item.day, context.day)) + '</td>' +
        '<td class="wt-actions"><button class="btn" type="button" data-order="' + i + '">模拟委托</button><button class="btn linkish" type="button" data-remove="' + i + '">移除</button></td></tr>';
    });
    container.innerHTML = `<div class="wt-root">
      <section class="panel watch-panel">
        <header class="section-title"><h2>我的观察记录</h2><span class="wt-count">${saved.length} 条记录</span></header>
        ${rows.length ? '<div class="tablewrap"><table class="watch-table wt-table"><thead><tr><th>股票与策略</th><th>加入时</th><th>当前信号</th><th>到期验证</th><th>操作</th></tr></thead><tbody>' + rows.join('') + '</tbody></table></div>' : '<div class="wt-empty"><span class="wt-empty-icon" aria-hidden="true"><svg width="25" height="25" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 4.5A1.5 1.5 0 0 1 7.5 3h9A1.5 1.5 0 0 1 18 4.5v16l-6-4-6 4z"/><path d="M9.5 8h5"/></svg></span><div><h3>还没有加入自选的股票</h3><p>把感兴趣的候选加入自选，保留当时的判断，到期再看结果。</p></div><button type="button" class="btn primary" data-discover>去看候选股</button></div>'}
      </section>
      <details class="panel wt-history" ${saved.length ? '' : 'open'}><summary>历史推荐验证 <span>最近四期模拟样例</span></summary>
        <div class="wt-history-body"><p>每期展示当时排名最靠前、符合“考虑买入”的股票。以下记录按模拟数据重建。</p>
          <div class="wt-filters"><label>观察周期<select class="basic-select" name="horizon">${options(horizons, context.horizon)}</select></label>
            <label>选股方式<select class="basic-select" name="method">${options(methods, context.method)}</select></label></div>
          <div class="wt-history-list"></div>
        </div>
      </details>
      <details class="panel wt-terms"><summary>到期验证怎么算？</summary><p>从信号次日开盘价算起，持有所选周期，到期开盘核对个股收益和同期可比较股票的等权平均收益，均未扣费。如果次日买不到或到期卖不出，单独标记。样本平均取信号日有交易且按时能买卖的股票。回测里的组合净值另计资金分配、费用和成交约束。</p></details>
    </div>`;
    const history = container.querySelector('.wt-history');
    const filters = history.querySelector('.wt-filters');
    const list = history.querySelector('.wt-history-list');
    function drawHistory() {
      const horizon = filters.querySelector('[name=horizon]').value, method = filters.querySelector('[name=method]').value;
      const span = Quant.horizons[horizon];
      const latest = Quant.start + Math.floor((context.day - Quant.start) / span) * span;
      const lines = [];
      for (let offset = 0; offset < 4; offset++) {
        const day = latest - span * offset;
        if (day < 0) break;
        const ranking = Quant.rank(horizon, day, method);
        const i = ranking.findIndex(r => r.stance === '考虑买入');
        const label = '<td class="wt-date"><time>' + Quant.dates[day] + '</time></td>';
        if (i < 0) {
          const insufficient = !ranking.length || (method === 'model' && ranking.every(r => r.expected === null));
          const reason = insufficient ? '历史样本不足，尚未形成候选' : '没有满足条件的股票';
          lines.push('<tr>' + label + '<td data-label="当期候选">' + reason + '</td><td data-label="到期验证">本期空仓</td></tr>');
        } else {
          const rec = ranking[i];
          lines.push('<tr>' + label + '<td data-label="当期候选"><button class="wt-symbol" type="button" data-history-stock="' + rec.id + '" data-day="' + day + '" aria-label="复盘' + Quant.dates[day] + '的' + stock(rec.id).name + '">' + stock(rec.id).name + '</button><small>第 ' + (i + 1) + ' 名 · ' + rec.stance + '</small></td><td data-label="到期验证">' + verdict(outcome(rec.id, horizon, day, context.day)) + '</td></tr>');
        }
      }
      list.innerHTML = '<div class="tablewrap"><table class="watch-table wt-table"><thead><tr><th>信号日期</th><th>当期候选</th><th>到期验证</th></tr></thead><tbody>' + lines.join('') + '</tbody></table></div>';
    }
    history.ontoggle = () => { if (history.open) drawHistory(); };
    filters.onchange = drawHistory;
    container.onclick = e => {
      const button = e.target.closest('button');
      if (!button || !container.contains(button)) return;
      const data = button.dataset;
      if ('discover' in data) return context.navigate('discover');
      if ('historyStock' in data) {
        const horizon = filters.querySelector('[name=horizon]').value, method = filters.querySelector('[name=method]').value;
        const day = Number(data.day), ranking = Quant.rank(horizon, day, method), index = ranking.findIndex(r => r.id === data.historyStock);
        return openRecord({ id: data.historyStock, horizon, method, day, rank: index + 1, stance: ranking[index].stance }, 'history', context, button);
      }
      if ('open' in data) return openRecord(saved[data.open], 'saved', context, button);
      if ('order' in data) { const item = saved[data.order]; return Paper.openOrder(item.id, { ...context, horizon: item.horizon, method: item.method }); }
      if ('remove' in data) {
        const r = saved[data.remove];
        localStorage.removeItem(key(r.id, r.horizon, r.method));
        context.refresh(); context.toast('已移除这条观察记录');
      }
    };
    if (requestedRecord) {
      const i = saved.findIndex(item => key(item.id, item.horizon, item.method) === requestedRecord);
      requestedRecord = null;
      if (i !== -1) openRecord(saved[i], 'saved', context, container.querySelector('[data-open="' + i + '"]'));
    }
  }
  window.Watch = { render, toggle, add, has, dailyChanges, focusRecord(id, horizon, method) { requestedRecord = key(id, horizon, method); } };
})();
