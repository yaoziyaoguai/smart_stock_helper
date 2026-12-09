(() => {
  'use strict';

  const initialCash = 10000000;
  const storageKey = 'guanshi.paper.account.v1';
  const fee = gross => Math.round(gross * 0.001);
  const cents = value => Math.round(value * 100);
  const _MONEY_FMT = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const money = value => _MONEY_FMT.format(value / 100);
  const signed = value => value > 0 ? '+' + money(value) : money(value);
  const percent = value => (value > 0 ? '+' : '') + (value * 100).toFixed(2) + '%';
  const isPending = order => order.status === 'pending';

  const _PERIOD_TO_HORIZON = { 短期: 'short', 中期: 'medium', 长期: 'long' };
  const _METHOD_TO_KEY = { 透明规则: 'rule', 预测模型: 'model' };
  const _MARKET_STOCK_SETS = new WeakMap();

  function _marketStockSet(m) {
    const stocksRef = m.stocks;
    const canCache = Object.isFrozen(stocksRef);
    let set = canCache ? _MARKET_STOCK_SETS.get(stocksRef) : undefined;
    if (!set) {
      set = new Set();
      for (let i = 0; i < stocksRef.length; i++) set.add(stocksRef[i].id);
      if (canCache) _MARKET_STOCK_SETS.set(stocksRef, set);
    }
    return set;
  }

  class OrderError extends Error {}
  function ensure(condition, message) {
    if (!condition) throw new OrderError(message);
  }

  function createLedger(day) {
    return { day, cash: initialCash, positionCap: 25, lots: [], orders: [], curve: [{ day, equity: initialCash }] };
  }

  function setPositionCap(state, value) {
    ensure(Number.isInteger(value) && value >= 1 && value <= 100, '单只股票的仓位上限须为 1 至 100 之间的整数。');
    state.positionCap = value;
  }

  function reservedCash(state) {
    let total = 0;
    const orders = state.orders;
    for (let i = 0; i < orders.length; i++) {
      const o = orders[i];
      if (o.status === 'pending' && o.side === 'buy') {
        const gross = o.qty * o.limit;
        total += gross + fee(gross);
      }
    }
    return total;
  }

  function nextSellable(state, id) {
    let owned = 0;
    const nextDay = state.day + 1;
    const lots = state.lots;
    for (let i = 0; i < lots.length; i++) {
      const l = lots[i];
      if (l.id === id && l.day < nextDay) owned += l.qty;
    }
    let reserved = 0;
    const orders = state.orders;
    for (let i = 0; i < orders.length; i++) {
      const o = orders[i];
      if (o.status === 'pending' && o.side === 'sell' && o.id === id) reserved += o.qty;
    }
    return owned - reserved;
  }

  function positionsOf(state) {
    const positions = {};
    const lots = state.lots;
    for (let i = 0; i < lots.length; i++) {
      const lot = lots[i];
      positions[lot.id] = (positions[lot.id] ?? 0) + lot.qty;
    }
    return positions;
  }

  function totalEquity(state, market) {
    const lots = state.lots;
    const len = lots.length;
    if (len === 0) return state.cash;
    const day = state.day;
    if (len === 1) {
      const lot = lots[0];
      return state.cash + lot.qty * cents(market.bar(lot.id, day).close);
    }
    const qtyById = new Map();
    for (let i = 0; i < len; i++) {
      const lot = lots[i];
      qtyById.set(lot.id, (qtyById.get(lot.id) ?? 0) + lot.qty);
    }
    let nav = state.cash;
    for (const [id, qty] of qtyById) {
      nav += qty * cents(market.bar(id, day).close);
    }
    return nav;
  }

  function estimatedWeight(state, market, id, side, qty, limit) {
    let held = 0;
    const lots = state.lots;
    for (let i = 0; i < lots.length; i++) {
      const l = lots[i];
      if (l.id === id) held += l.qty;
    }
    let pendingBuys = 0;
    const orders = state.orders;
    for (let i = 0; i < orders.length; i++) {
      const o = orders[i];
      if (o.status === 'pending' && o.side === 'buy' && o.id === id) {
        pendingBuys += o.qty * o.limit;
      }
    }
    // 防止卖单落空，买入检查时保留全部现有持仓。
    const shares = side === 'buy' ? held : Math.max(0, nextSellable(state, id) - qty);
    const value = shares * cents(market.bar(id, state.day).close) + pendingBuys + (side === 'buy' ? qty * limit : 0);
    return 100 * value / totalEquity(state, market);
  }

  function capMessage(weight, cap) {
    return '预计单票仓位 ' + weight.toFixed(2) + '%，超出个人上限 ' + cap + '%。请减少股数或撤销同只股票的待买委托。';
  }

  function place(state, market, id, side, qty, limit, asOf, signal = null, mode = 'open') {
    ensure(asOf === state.day, '交易日已改变，请按当前行情重新确认委托。');
    ensure(state.day < market.end, '已到演示行情最后一天，没有后续开盘可撮合。');
    ensure(_marketStockSet(market).has(id), '没有这只股票的演示行情。');
    ensure(side === 'buy' || side === 'sell', '交易方向无效。');
    ensure(mode === 'open' || mode === 'day', '请选择开盘一次或全天限价。');
    ensure(Number.isSafeInteger(qty) && qty > 0 && qty % 100 === 0, '股数须为 100 的正整数倍。');
    ensure(Number.isSafeInteger(limit) && limit > 0 && Number.isSafeInteger(qty * limit), '请输入有效的正数限价。');
    if (side === 'buy') {
      const gross = qty * limit;
      ensure(gross + fee(gross) <= state.cash - reservedCash(state), '可用现金不足，试试调低数量或先撤销待成交买单。');
      const weight = estimatedWeight(state, market, id, side, qty, limit);
      ensure(state.positionCap === 100 || weight <= state.positionCap, capMessage(weight, state.positionCap));
    } else {
      ensure(qty <= nextSellable(state, id), '可卖数量不足，已挂出的卖单会占用对应股票。');
    }
    state.orders.push({ number: state.orders.length + 1, id, side, qty, limit, day: state.day, status: 'pending', signal, mode });
  }

  function cancel(state, number) {
    ensure(Number.isInteger(number), '这笔委托已处理，请查看最新记录。');
    const orders = state.orders;
    let order = null;
    for (let i = 0; i < orders.length; i++) {
      if (orders[i].number === number) {
        order = orders[i];
        break;
      }
    }
    ensure(order && isPending(order), '这笔委托已处理，请查看最新记录。');
    order.status = 'cancelled';
    order.done = state.day;
  }

  function _fillSeq(order) {
    return order.fillSequence === undefined ? order.number : order.fillSequence;
  }

  function holdingBatchesOf(state) {
    const remaining = positionsOf(state);
    const buys = [];
    const orders = state.orders;
    for (let i = 0; i < orders.length; i++) {
      const o = orders[i];
      if (o.side === 'buy' && o.status === 'filled' && remaining[o.id] > 0) {
        buys.push(o);
      }
    }
    // 旧账本按委托编号结算，保留其原始成本和批次归属。
    buys.sort((a, b) => b.done - a.done || _fillSeq(b) - _fillSeq(a));
    const batches = [];
    for (let i = 0; i < buys.length; i++) {
      const order = buys[i];
      const rem = remaining[order.id];
      if (!rem) continue;
      const qty = order.qty < rem ? order.qty : rem;
      remaining[order.id] = rem - qty;
      const s = order.signal;
      const horizon = s ? (s.horizon ?? _PERIOD_TO_HORIZON[s.period] ?? null) : null;
      const method = s ? (s.methodKey ?? _METHOD_TO_KEY[s.method] ?? null) : null;
      batches.push({ id: order.id, horizon, method, before: s?.stance, buyDay: order.done, qty });
    }
    return batches;
  }

  function holdingSignalsOf(state, market) {
    const batches = holdingBatchesOf(state);
    const out = [];
    for (let i = 0; i < batches.length; i++) {
      const batch = batches[i];
      if (!batch.horizon || !batch.method) continue;
      const ranked = market.rank(batch.horizon, state.day, batch.method);
      let current = null;
      for (let k = 0; k < ranked.length; k++) {
        if (ranked[k].id === batch.id) {
          current = ranked[k];
          break;
        }
      }
      if (!current) throw new TypeError('当前日期缺少持仓标的的研究信号: ' + batch.id);
      out.push({
        ...batch,
        after: current.stance,
        daysLeft: batch.buyDay + market.horizons[batch.horizon] - state.day,
      });
    }
    return out;
  }

  function _settleOrder(state, day, summary, order, fillPrice, fillPoint) {
    const gross = order.qty * fillPrice;
    const fees = fee(gross);
    if (order.side === 'buy') {
      state.cash -= gross + fees;
      state.lots.push({ id: order.id, day, qty: order.qty, cost: gross + fees });
    } else {
      let remaining = order.qty;
      let basis = 0;
      const lots = state.lots;
      let needCompact = false;
      for (let i = 0; i < lots.length; i++) {
        const lot = lots[i];
        if (lot.id !== order.id || lot.day >= day) continue;
        const quantity = remaining < lot.qty ? remaining : lot.qty;
        const costPortion = Math.round(lot.cost * quantity / lot.qty);
        lot.qty -= quantity;
        lot.cost -= costPortion;
        if (lot.qty === 0) needCompact = true;
        remaining -= quantity;
        basis += costPortion;
        if (remaining === 0) break;
      }
      ensure(remaining === 0, '账本中没有足够的可交割持仓。');
      if (needCompact) {
        let w = 0;
        for (let i = 0; i < lots.length; i++) {
          if (lots[i].qty > 0) lots[w++] = lots[i];
        }
        lots.length = w;
      }
      state.cash += gross - fees;
      order.realized = gross - fees - basis;
    }
    order.status = 'filled';
    order.price = fillPrice;
    order.fee = fees;
    order.fillPoint = fillPoint;
    order.fillSequence = summary.filled + 1;
    summary.filled++;
  }

  function advance(state, market, asOf) {
    ensure(state.day === asOf, '交易日已改变，请核对最新账户状态。');
    ensure(asOf < market.end, '演示行情已全部回放。');
    const day = asOf + 1;
    const summary = { filled: 0, expired: 0 };
    const orders = state.orders;
    let openingOrders = null, openingPrices = null;
    let intradayOrders = null, intradayPrices = null;

    for (let i = 0; i < orders.length; i++) {
      const order = orders[i];
      if (order.status !== 'pending') continue;
      const bar = market.bar(order.id, day);
      const open = cents(bar.open);
      order.done = day;
      const isBuy = order.side === 'buy';
      const outsideLimit = isBuy ? open > order.limit : open < order.limit;
      const canFill = bar.tradable && (isBuy ? bar.buyable : bar.sellable);
      const fullDay = order.mode === 'day';
      const touched = fullDay && (isBuy ? cents(bar.low) <= order.limit : cents(bar.high) >= order.limit);
      if (!canFill || (outsideLimit && !touched)) {
        order.status = 'expired';
        order.note = !canFill ? '停牌或该方向无可成交报价' : fullDay ? '全天价格未触及委托限价' : '开盘价超出委托限价';
        summary.expired++;
        continue;
      }
      if (outsideLimit) {
        if (!intradayOrders) { intradayOrders = []; intradayPrices = []; }
        intradayOrders.push(order);
        intradayPrices.push(order.limit);
      } else {
        if (!openingOrders) { openingOrders = []; openingPrices = []; }
        openingOrders.push(order);
        openingPrices.push(open);
      }
    }

    // 日线能区分开盘与盘中，不能确定盘中逐笔先后。同一时段按委托编号结算。
    if (openingOrders) {
      for (let i = 0; i < openingOrders.length; i++) {
        _settleOrder(state, day, summary, openingOrders[i], openingPrices[i], '开盘');
      }
    }
    if (intradayOrders) {
      for (let i = 0; i < intradayOrders.length; i++) {
        _settleOrder(state, day, summary, intradayOrders[i], intradayPrices[i], '盘中触价');
      }
    }
    state.day = day;
    state.curve.push({ day, equity: totalEquity(state, market) });
    return summary;
  }

  function advanceBy(state, market, asOf, days) {
    ensure(Number.isInteger(days) && days >= 1 && asOf + days <= market.end, '快进范围超出了演示日历。');
    const result = { filled: 0, expired: 0 };
    for (let offset = 0; offset < days; offset++) {
      const daily = advance(state, market, asOf + offset);
      result.filled += daily.filled;
      result.expired += daily.expired;
    }
    return result;
  }

  if (typeof module === 'object' && module.exports) {
    module.exports = { createLedger, place, cancel, advance, advanceBy, totalEquity, positionsOf, reservedCash, nextSellable, estimatedWeight, setPositionCap, holdingSignalsOf };
    return;
  }

  const market = () => window.Quant;
  let _symbolMap = null;
  let _symbolStocks = null;
  function symbol(id) {
    const stocksRef = market().stocks;
    if (!_symbolMap || _symbolStocks !== stocksRef || !Object.isFrozen(stocksRef)) {
      _symbolMap = new Map();
      for (const s of stocksRef) _symbolMap.set(s.id, s);
      _symbolStocks = Object.isFrozen(stocksRef) ? stocksRef : null;
    }
    return _symbolMap.get(id);
  }

  function storageError(error) {
    if (error.name === 'QuotaExceededError') return new OrderError('浏览器本地存储空间已满，此次操作未保存。请释放空间后重试。');
    if (error.name === 'NotAllowedError' || error.name === 'SecurityError') return new OrderError('浏览器阻止了本地账户读写，请允许此站点保存数据，或从 localhost 打开后重试。');
    if (error.name === 'AbortError') return new OrderError('账户写入已中断，请重新提交。');
    return error;
  }
  const read = () => {
    let value;
    try {
      value = localStorage.getItem(storageKey);
    } catch (error) {
      throw storageError(error);
    }
    if (value === null) return createLedger(market().start);
    const state = JSON.parse(value);
    if (!Object.hasOwn(state, 'positionCap')) state.positionCap = 25;
    return state;
  };
  let lastContext;
  async function update(context, change) {
    let result;
    try {
      if (!navigator.locks) throw new OrderError('当前浏览器无法安全保存账户，请用新版浏览器或 localhost 打开。');
      result = await navigator.locks.request(storageKey, () => {
        const state = read();
        const outcome = change(state);
        localStorage.setItem(storageKey, JSON.stringify(state));
        return outcome;
      });
    } catch (error) {
      throw storageError(error);
    }
    context.refresh();
    return result;
  }
  window.addEventListener('storage', e => {
    if (e.key === storageKey && lastContext) lastContext.refresh();
  });

  const dates = day => market().dates[day];
  const tone = value => value > 0 ? 'pap-gain' : value < 0 ? 'pap-loss' : '';
  const statusNames = { pending: '待撮合', filled: '已成交', expired: '未成交', cancelled: '已撤销' };
  const horizonNames = { short: '短期', medium: '中期', long: '长期' };
  const methodNames = { model: '预测模型', rule: '透明规则' };
  const _HTML_ESC_TEST = /[&<>"']/;
  const _HTML_ESC_RE = /[&<>"']/g;
  const _HTML_ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  const _escReplacer = c => _HTML_ESC_MAP[c];
  function escapeHtml(s) {
    const str = String(s);
    return _HTML_ESC_TEST.test(str) ? str.replace(_HTML_ESC_RE, _escReplacer) : str;
  }
  const dateShort = day => dates(day).slice(5).replace('-', '.');

  function accountCurve(state) {
    const curve = state.curve;
    const len = curve.length;
    if (len === 1) {
      return '<div class="pap-curve-empty"><span></span><small>首次推进后绘制资产曲线</small></div>';
    }
    let min = Infinity, max = -Infinity;
    for (let i = 0; i < len; i++) {
      const eq = curve[i].equity;
      if (eq < min) min = eq;
      if (eq > max) max = eq;
    }
    const span = max - min;
    const denom = len - 1;
    const pts = Array(len);
    for (let i = 0; i < len; i++) {
      const x = 3 + 234 * i / denom;
      const y = span === 0 ? 28 : 51 - (curve[i].equity - min) / span * 46;
      pts[i] = x + ',' + y;
    }
    return '<svg class="pap-spark" viewBox="0 0 240 58" role="img" aria-label="模拟账户总资产曲线"><path d="M0 6H240 M0 29H240 M0 53H240" stroke="#485776" fill="none" stroke-dasharray="3 5"/><polyline fill="none" stroke="#91b9ff" stroke-width="2.7" stroke-linejoin="round" points="' + pts.join(' ') + '"/></svg><div class="pap-axis"><span>' + dateShort(curve[0].day) + '</span><span>' + dateShort(state.day) + '</span></div>';
  }

  function holdingsMarkup(state, equity) {
    const mkt = market();
    const holdings = Object.entries(positionsOf(state));
    if (!holdings.length) return '<div class="pap-empty"><strong>还没有模拟持仓</strong><p>选一家公司提交委托，再推进一个交易日查看成交。</p><button class="pap-text" data-act="buy">选择股票试一笔 <span aria-hidden="true">→</span></button></div>';
    const signals = holdingSignalsOf(state, mkt);
    const costById = new Map();
    for (let i = 0; i < state.lots.length; i++) {
      const l = state.lots[i];
      costById.set(l.id, (costById.get(l.id) ?? 0) + l.cost);
    }
    return '<table class="pap-table pap-holdings"><thead><tr><th>股票</th><th>持有 / 次日可卖</th><th>市值 / 持仓成本</th><th>浮动盈亏</th><th><span class="pap-sr">操作</span></th></tr></thead><tbody>' +
      holdings.map(([id, qty]) => {
        const stock = symbol(id);
        const value = qty * cents(mkt.bar(id, state.day).close);
        const cost = costById.get(id) ?? 0;
        const batches = signals.filter(s => s.id === id);
        const alerts = batches.map(s => {
          const span = horizonNames[s.horizon];
          const left = s.daysLeft < 0 ? '已过期 ' + (-s.daysLeft) + ' 日' : s.daysLeft === 0 ? '今天到期' : '距到期 ' + s.daysLeft + ' 日';
          const change = s.before === s.after ? '判断维持「' + s.after + '」' : '由「' + s.before + '」改为「' + s.after + '」';
          return '<small class="pap-batch">' + dates(s.buyDay) + ' · ' + s.qty + ' 股 · ' + span + ' · ' + (s.method === 'rule' ? '透明规则' : '预测模型') + '<br>' + left + '，' + escapeHtml(change) + '</small>';
        }).join('');
        return '<tr><td><button class="pap-link" data-act="stock" data-id="' + id + '">' + escapeHtml(stock.name) + '</button><small>' + escapeHtml(id) + '</small>' + alerts + '</td><td>' + qty + '<small>' + nextSellable(state, id) + ' 股</small></td><td>' + money(value) + '<small>' + money(cost) + ' 元 · 占账户 ' + (value / equity * 100).toFixed(1) + '%</small></td><td class="' + tone(value - cost) + '">' + signed(value - cost) + '</td><td><button class="pap-outline" data-act="sell" data-id="' + id + '">卖出</button></td></tr>';
      }).join('') + '</tbody></table>';
  }

  function ordersMarkup(state) {
    const orders = state.orders;
    if (!orders.length) return '<div class="pap-empty pap-empty-small">提交后，可在这里查看委托的成交价格、费用和处理结果。</div>';
    const rows = Array(orders.length);
    for (let idx = orders.length - 1, outIdx = 0; idx >= 0; idx--, outIdx++) {
      const o = orders[idx];
      const stock = symbol(o.id);
      const timing = o.mode === 'day' ? '全天限价' : '开盘一次';
      const fillPoint = Object.hasOwn(o, 'fillPoint') ? o.fillPoint : '开盘';
      const detail = o.status === 'filled' ? dates(o.done) + ' ' + fillPoint + '成交 ' + money(o.price) + ' · 费用 ' + money(o.fee) + (o.realized === undefined ? '' : ' · 已实现 ' + signed(o.realized)) : o.status === 'expired' ? dates(o.done) + ' · ' + o.note : o.status === 'pending' ? dates(o.day + 1) + ' · ' + timing : dates(o.done);
      const source = o.signal ? '<details class="pap-signal"><summary>下单时的判断</summary><small>' + escapeHtml(o.signal.period + ' · ' + o.signal.method + ' · ' + o.signal.stance) + '</small><small>' + escapeHtml(o.signal.reason) + '</small><small>改判条件：' + escapeHtml(o.signal.invalid) + '</small></details>' : '';
      rows[outIdx] = '<tr><td><strong>' + escapeHtml(stock.name) + '</strong><small>' + dates(o.day) + ' · <span class="pap-direction-' + o.side + '">' + (o.side === 'buy' ? '买入' : '卖出') + '</span> · ' + timing + '</small></td><td>' + o.qty + ' 股</td><td>' + money(o.limit) + '</td><td><span class="pap-status pap-' + o.status + '">' + statusNames[o.status] + '</span><small>' + escapeHtml(detail) + '</small>' + source + '</td><td>' + (isPending(o) ? '<button class="pap-text" data-act="cancel" data-number="' + o.number + '">撤单</button>' : '—') + '</td></tr>';
    }
    return '<table class="pap-table pap-orders"><thead><tr><th>股票 / 方向</th><th>委托数量</th><th>委托限价</th><th>状态 / 结果</th><th>操作</th></tr></thead><tbody>' + rows.join('') + '</tbody></table>';
  }

  let activeTab = 'holdings';
  function render(container, context) {
    lastContext = context;
    const state = read();
    const mkt = market();
    const equity = totalEquity(state, mkt);
    const frozen = reservedCash(state);
    const gain = equity - initialCash;
    let pending = 0;
    let realized = 0;
    for (let i = 0; i < state.orders.length; i++) {
      const o = state.orders[i];
      if (o.status === 'pending') pending++;
      if (o.realized !== undefined) realized += o.realized;
    }
    const finished = state.day === mkt.end;
    const unrealized = gain - realized;
    const holdingCount = Object.keys(positionsOf(state)).length;
    container.innerHTML = '<div class="pap-page"><div class="pap-overview"><section class="pap-summary"><div><div class="pap-eyebrow">账户总资产 · 元</div><div class="pap-equity">' + money(equity) + '</div><div class="pap-total">累计盈亏 <strong class="' + tone(gain) + '">' + signed(gain) + '（' + percent(gain / initialCash) + '）</strong></div></div><div class="pap-curve">' + accountCurve(state) + '</div></section><section class="pap-balances" aria-label="账户资金"><div><small>可用现金</small><strong>' + money(state.cash - frozen) + '</strong></div><div><small>持仓市值</small><strong>' + money(equity - state.cash) + '</strong></div><div><small>买单预留</small><strong>' + money(frozen) + '</strong></div><div><small>已卖出盈亏</small><strong class="' + tone(realized) + '">' + signed(realized) + '</strong></div><div><small>持仓浮动盈亏</small><strong class="' + tone(unrealized) + '">' + signed(unrealized) + '</strong></div></section></div><aside class="pap-desk" aria-label="交易设置"><section class="pap-time"><div><strong>模拟交易日 <time>' + dates(state.day) + '</time></strong><small>' + (finished ? '已到本次演示行情末尾。' : pending ? '有 ' + pending + ' 笔委托将在 ' + dates(state.day + 1) + ' 按各自的有效时段尝试成交。' : '推进后按下一个演示交易日的收盘价更新账户。') + '</small></div><div class="pap-actions"><button type="button" class="pap-outline" data-act="advance" ' + (finished ? 'disabled' : '') + '>推进一个交易日 <span aria-hidden="true">→</span></button><button type="button" class="pap-primary" data-act="buy" ' + (finished ? 'disabled' : '') + '>模拟下单</button></div></section></aside><section class="pap-book"><div class="pap-book-nav"><button class="' + (activeTab === 'holdings' ? 'active' : '') + '" data-act="holdings" aria-pressed="' + (activeTab === 'holdings') + '">我的持仓 <i>' + holdingCount + '</i></button><button class="' + (activeTab === 'orders' ? 'active' : '') + '" data-act="orders" aria-pressed="' + (activeTab === 'orders') + '">委托记录 <i>' + state.orders.length + '</i></button></div><div class="pap-scroll">' + (activeTab === 'holdings' ? holdingsMarkup(state, equity) : ordersMarkup(state)) + '</div></section><details class="pap-rules"><summary>模拟账户如何成交和计费？</summary><p>收盘后提交，可在推进前撤单。开盘一次仅检查次日开盘价。全天限价先检查开盘，未成交时根据日内最低价（买入）或最高价（卖出）判断是否触价，假设触价即按限价全额成交，忽略排队和滑点。卖出成本先计最早买入的批次，每日先计开盘成交。日线无法确定盘中逐笔先后，同一时段按委托顺序结算。买入不高于限价，卖出不低于限价。停牌、该方向封板或时段内未触价的委托自动失效。每手 100 股，当日买入的股票最早次一交易日卖出。买卖均按成交金额的 0.10% 计入示例费用。初始模拟资金 100,000 元，账本保存在本浏览器。</p></details></div>';
    const capForm = document.createElement('form');
    capForm.className = 'pap-cap';
    capForm.innerHTML = '<div><label for="pap-cap-input">单只股票最高仓位</label><small id="pap-cap-help">只检查新买单。调低后，已有委托仍按原计划撮合，已持有的股票由你决定何时卖出。</small></div><div class="pap-cap-controls"><label><span class="pap-sr">占账户总资产的百分比</span><input id="pap-cap-input" name="cap" type="number" min="1" max="100" step="1" required aria-describedby="pap-cap-help" value="' + state.positionCap + '"> %</label><button type="submit" class="pap-outline">保存上限</button></div>';
    container.querySelector('.pap-desk').append(capForm);
    const daysLeft = mkt.end - state.day;
    if (daysLeft > 1) {
      const jumps = [...new Set([5, 21, 251].map(n => Math.min(n, daysLeft)))];
      const replay = document.createElement('details');
      replay.className = 'pap-replay pap-rules';
      replay.innerHTML = '<summary>快进多个交易日</summary><form><label>目标日期<select name="days">' + jumps.map(n => '<option value="' + n + '">' + dates(state.day + n) + ' · ' + n + ' 个交易日</option>').join('') + '</select></label><button type="submit" class="pap-outline">快进至所选日期</button></form><p>期间会自动经过每一个交易日，按日结算已挂委托、记录收盘资产，并同步推进工作台日期。</p>';
      capForm.before(replay);
      replay.querySelector('form').onsubmit = async event => {
        event.preventDefault();
        const form = event.currentTarget;
        const button = form.querySelector('button'), days = Number(form.elements.days.value);
        button.disabled = true;
        try {
          const result = await update(context, ledger => advanceBy(ledger, market(), state.day, days));
          context.toast('已回放 ' + days + ' 个交易日至 ' + dates(state.day + days) + '，成交 ' + result.filled + ' 笔，未成交 ' + result.expired + ' 笔。');
        } catch (error) {
          if (!(error instanceof OrderError)) throw error;
          context.toast(error.message);
          button.disabled = false;
        }
      };
    }
    capForm.onsubmit = async event => {
      event.preventDefault();
      const button = capForm.querySelector('button');
      button.disabled = true;
      const value = Number(capForm.elements.cap.value);
      try {
        await update(context, ledger => setPositionCap(ledger, value));
        context.toast('单只股票的仓位上限已设为 ' + value + '%。');
      } catch (error) {
        if (!(error instanceof OrderError)) throw error;
        context.toast(error.message);
        button.disabled = false;
      }
    };
    container.onclick = async event => {
      const button = event.target.closest('button[data-act]');
      if (!button || !button.closest('.pap-page') || !container.contains(button)) return;
      const { act, id, number } = button.dataset;
      if (act === 'buy' || act === 'sell') return openOrder(id ?? context.id ?? market().stocks[0].id, context, act, act === 'sell' ? 'holding' : 'research');
      if (act === 'stock') return context.openStock(id);
      if (act === 'holdings' || act === 'orders') { activeTab = act; render(container, context); container.querySelector('[data-act="' + act + '"]').focus(); return; }
      button.disabled = true;
      try {
        if (act === 'advance') {
          const result = await update(context, ledger => advance(ledger, market(), state.day));
          context.toast('已推进至 ' + dates(state.day + 1) + ' · 成交 ' + result.filled + ' 笔，未成交 ' + result.expired + ' 笔');
        } else if (act === 'cancel') {
          await update(context, ledger => cancel(ledger, Number(number)));
          context.toast('委托已撤销，预留数量或资金已释放。');
        }
      } catch (error) {
        if (!(error instanceof OrderError)) throw error;
        context.toast(error.message);
        button.disabled = false;
      }
    };
  }

  function openOrder(stockId, context, side = 'buy', origin = 'research') {
    lastContext = context;
    let state;
    try {
      state = read();
    } catch (error) {
      if (!(error instanceof OrderError)) throw error;
      context.toast(error.message);
      return;
    }
    if (state.day === market().end) { context.toast('已到演示行情最后一天。'); return; }
    const existing = document.getElementById('pap-ticket');
    if (existing) existing.close();
    const dialog = document.createElement('dialog');
    dialog.id = 'pap-ticket';
    dialog.className = 'pap-dialog';
    dialog.setAttribute('aria-labelledby', 'pap-order-title');
    const focusTarget = document.activeElement;
    dialog.innerHTML = '<form class="pap-form"><header><div><h2 id="pap-order-title">模拟限价委托</h2></div><button type="button" class="pap-close" aria-label="关闭委托窗口">×</button></header><div class="pap-ticket-body"><div class="pap-side"><button type="button" data-side="buy">买入</button><button type="button" data-side="sell">卖出</button></div><label>股票<select name="asset">' + market().stocks.map(s => '<option value="' + s.id + '">' + escapeHtml(s.name) + ' · ' + escapeHtml(s.id) + '</option>').join('') + '</select></label><div class="pap-reference"></div><label>有效时段<select name="timing"><option value="open">次日开盘一次</option><option value="day">次日全天限价</option></select></label><div class="pap-fields"><label>委托限价（元）<input type="number" name="price" min="0.01" step="0.01" required></label><label>数量（股）<input type="number" name="qty" min="100" step="100" value="100" required></label></div><div class="pap-estimate"></div><small class="pap-attempt">' + dates(state.day + 1) + ' 开盘尝试一次。届时无法成交，委托自动失效。</small></div><footer class="pap-ticket-foot"><div class="pap-error" role="alert"></div><button type="submit" class="pap-primary pap-submit">提交模拟委托</button></footer></form>';
    document.body.append(dialog);
    const form = dialog.querySelector('form');
    const signalFields = document.createElement('fieldset');
    signalFields.className = 'pap-source-fields';
    signalFields.innerHTML = '<legend>随委托保存的判断</legend><div class="pap-fields"><label>观察期<select name="horizon">' + Object.entries(horizonNames).map(([k, name]) => '<option value="' + k + '">' + name + ' · ' + market().horizons[k] + ' 日</option>').join('') + '</select></label><label>选股依据<select name="method">' + Object.entries(methodNames).map(([k, name]) => '<option value="' + k + '">' + name + '</option>').join('') + '</select></label></div><p class="pap-signal-preview" aria-live="polite"></p>';
    form.querySelector('.pap-reference').after(signalFields);
    const asset = form.elements.asset, price = form.elements.price, qty = form.elements.qty;
    const submit = form.querySelector('[type="submit"]'), errorBox = form.querySelector('.pap-error');
    asset.value = stockId;
    const horizonField = form.elements.horizon, methodField = form.elements.method;
    const originNote = document.createElement('p');
    originNote.className = 'pap-signal-origin';
    signalFields.querySelector('legend').after(originNote);
    for (const field of [horizonField, methodField]) field.add(new Option('未指定', ''), 0);
    function selectSource(keepResearchSelection = false) {
      const batches = side === 'sell' && origin === 'holding' ? holdingBatchesOf(state).filter(b => b.id === asset.value) : [];
      const oldest = batches.at(-1);
      const hasSource = oldest && oldest.horizon !== null && oldest.method !== null;
      for (const field of [horizonField, methodField]) {
        field.options[0].hidden = !oldest || Boolean(hasSource);
        field.options[0].disabled = field.options[0].hidden;
      }
      if (oldest) {
        horizonField.value = hasSource ? oldest.horizon : '';
        methodField.value = hasSource ? oldest.method : '';
        const mixed = batches.some(b => b.horizon !== oldest.horizon || b.method !== oldest.method);
        originNote.textContent = (hasSource ? '沿用 ' + dates(oldest.buyDay) + ' 最早剩余买入批次的观察期与方法，判断按当前日期计算。' :
          '最早剩余买入批次没有完整的研究来源。可直接卖出，或自行选择本次依据。') +
          (mixed ? ' 其余批次的依据不同，成交成本仍按先买先卖结算。' : '');
      } else {
        if (!keepResearchSelection) {
          horizonField.value = context.horizon ?? 'medium';
          methodField.value = context.method ?? 'model';
        }
        originNote.textContent = side === 'sell' && origin === 'research' ? '观察期与方法来自本次研究，成交成本按持仓先买先卖结算。' : '';
      }
      originNote.hidden = !originNote.textContent;
    }
    let signal;
    function showSignal() {
      const horizon = horizonField.value, methodKey = methodField.value;
      horizonField.required = Boolean(methodKey);
      methodField.required = Boolean(horizon);
      if (!horizon || !methodKey) {
        signal = null;
        form.querySelector('.pap-signal-preview').textContent = horizon || methodKey ? '请选择完整的观察期与方法。' : '本次委托将不附研究判断。';
        return;
      }
      const rec = market().rank(horizon, state.day, methodKey).find(r => r.id === asset.value);
      signal = {
        horizon, methodKey, period: horizonNames[horizon], method: methodNames[methodKey],
        stance: rec.stance, reason: rec.reason, invalid: rec.invalid,
      };
      form.querySelector('.pap-signal-preview').textContent = symbol(asset.value).name + ' · ' + dates(state.day) + ' · ' + signal.period + ' / ' + signal.method + ' · ' + signal.stance;
    }
    function estimate() {
      let current;
      try {
        current = read();
      } catch (error) {
        if (!(error instanceof OrderError)) throw error;
        errorBox.textContent = error.message;
        submit.disabled = false;
        return;
      }
      const limit = cents(Number(price.value)), quantity = Number(qty.value);
      const gross = limit * quantity;
      const fees = fee(gross);
      const available = side === 'buy' ? '可用现金 ' + money(current.cash - reservedCash(current)) + ' 元' : '次日可卖 ' + nextSellable(current, asset.value) + ' 股';
      const valid = limit > 0 && Number.isSafeInteger(gross) && Number.isInteger(quantity) && quantity > 0 && quantity % 100 === 0;
      const weight = valid ? estimatedWeight(current, market(), asset.value, side, quantity, limit) : null;
      const cap = current.positionCap;
      const overCap = side === 'buy' && cap < 100 && weight !== null && weight > cap;
      const weightText = weight === null ? '—' : weight.toFixed(2) + '%';
      const basis = side === 'buy' ? '现有持仓按收盘价，同股待买和本单按各自限价。待卖股票仍算持仓。' : '按收盘价估算卖出后的剩余持仓，同时计入同股待买和待卖委托。';
      form.querySelector('.pap-estimate').innerHTML = '<span>' + (side === 'buy' ? '最多占用' : '按限价估算净额') + '</span><strong>' + (valid ? '¥ ' + money(side === 'buy' ? gross + fees : gross - fees) : '—') + '</strong><small>' + available + ' · 示例费用 ' + (valid ? money(fees) : '—') + ' 元</small><span class="pap-weight">预计单票仓位 <b>' + weightText + '</b> / 上限 ' + cap + '%</span><small>' + basis + ' 以当前账户总资产为分母。</small>';
      errorBox.textContent = current.day !== state.day ? '交易日已改变，请关闭后重新确认委托。' : overCap ? capMessage(weight, cap) : '';
      submit.disabled = Boolean(errorBox.textContent);
    }
    function setPrice() {
      const bar = market().bar(asset.value, state.day);
      price.value = bar.close.toFixed(2);
      form.querySelector('.pap-reference').textContent = '当日收盘 ' + bar.close.toFixed(2) + ' 元 · ' + dates(state.day);
      for (const b of form.querySelectorAll('[data-side]')) b.setAttribute('aria-pressed', String(b.dataset.side === side));
      showSignal();
      estimate();
    }
    selectSource();
    setPrice();
    asset.onchange = () => {
      if (side === 'sell' && origin === 'holding') selectSource();
      setPrice();
    };
    horizonField.onchange = methodField.onchange = showSignal;
    qty.oninput = price.oninput = estimate;
    form.elements.timing.onchange = () => {
      form.querySelector('.pap-attempt').textContent = dates(state.day + 1) + (form.elements.timing.value === 'day' ? ' 全天有效。开盘未成交时按日线高低判断，触价即按限价全部成交，忽略排队；未触价则自动失效。' : ' 开盘尝试一次。届时无法成交，委托自动失效。');
    };
    for (const b of form.querySelectorAll('[data-side]')) b.onclick = () => {
      if (side === b.dataset.side) return;
      side = b.dataset.side;
      selectSource(origin === 'research');
      setPrice();
    };
    form.querySelector('.pap-close').onclick = () => dialog.close();
    const updateEstimate = e => { if (e.key === storageKey) estimate(); };
    window.addEventListener('storage', updateEstimate);
    dialog.onclick = e => { if (e.target === dialog) dialog.close(); };
    dialog.addEventListener('close', () => { window.removeEventListener('storage', updateEstimate); dialog.remove(); if (focusTarget?.isConnected) focusTarget.focus(); }, { once: true });
    form.onsubmit = async event => {
      event.preventDefault();
      if (form.inert) return;
      // 排队等待其他标签页释放账户锁时，只保存点击提交那一刻确认的委托。
      const order = {
        id: asset.value, side, qty: Number(qty.value), limit: cents(Number(price.value)),
        mode: form.elements.timing.value, signal,
      };
      form.inert = true;
      submit.disabled = true;
      try {
        await update(context, ledger => place(ledger, market(), order.id, order.side, order.qty, order.limit, state.day, order.signal, order.mode));
        activeTab = 'orders';
        dialog.close();
        context.refresh();
        context.toast('模拟委托已提交，前往模拟账户可推进交易日或撤单。');
      } catch (error) {
        if (!(error instanceof OrderError)) throw error;
        form.inert = false;
        estimate();
        errorBox.textContent = error.message;
      }
    };
    dialog.showModal();
    asset.focus();
  }

  window.Paper = { render, openOrder, getDay: () => read().day, positions: () => positionsOf(read()), holdingSignals: () => holdingSignalsOf(read(), market()) };
})();
