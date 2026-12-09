(() => {
  'use strict';
  const histories = new Map();
  const horizons = { short: '短线', medium: '中线', long: '长线' };
  const methods = { model: '预测模型', rule: '透明规则' };
  const percent = n => (n > 0 ? '+' : '') + (n * 100).toFixed(2) + '%';
  let activeDialog = null;
  const icon = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="m12 3 1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3Z"/><path d="m19 14 1 2.7 2.7 1-2.7 1L19 21.4l-1-2.7-2.7-1 2.7-1L19 14Z"/></svg>';
  const candidateQuestion = '帮我找一个长线候选，看看只买第一名会怎样';

  const _RE_SRC_LIVE = /实时行情|真实行情|联网|新闻|公告原文|财报原文/;
  const _RE_CANDIDATE = /(?:找|挑|筛|选出|推荐).{0,14}(?:候选|股票|标的|一[只个]|第一名)|(?:候选|股票).{0,8}(?:榜首|第一名)|(?:只买|只选|只持有).{0,3}(?:第一名|首位|榜首)/;
  const _RE_ORDER = /仓位|份额|股数|多少股|买多少|买几手|多少手|一手|限价|委托|下单|撤单|挂单|卖出|怎么卖|能卖|该卖|什么时候卖/;
  const _RE_METHODS = /分歧|意见.{0,4}(不同|相反)|判断.{0,4}(不同|相反)|模型.{0,10}规则|规则.{0,10}模型/;
  const _RE_METHODS_BT = /回测|组合|收益曲线/;
  const _RE_REASON_WHY = /(?:为什么|为何|什么原因|理由).{0,10}(?:放弃|不买|等|考虑买)|(?:放弃|继续等|考虑买入).{0,8}(?:理由|依据|原因)/;
  const _RE_RISK_SINGLE = /(?:这只|个股|这家|它|单押).{0,10}(?:风险|亏|危险)|(?:单押|全仓).{0,5}(?:这只|这家|它)/;
  const _RE_TEST = /回测|测试期|费用|最大回撤|策略表现|历史表现|累计收益|组合|单押|分散|集中|几只|基准|几期|多少期|多少个观察期/;
  const _RE_COMPARE = /对比|比较|比较下|和.{1,20}(哪个|哪只|谁|差别|排)|相比/;
  const _RE_RISK = /风险|跌|亏|失效|改判|改口|放弃|反例|看错|改变|转弱|反对|反方/;
  const _RE_SOURCE = /数据|真实|实盘|联网|来源|更新|新闻|公告原文|财报原文|训练|模型怎么/;
  const _RE_SCORE = /排序|得分|分数|概率|胜率|排名/;
  const _RE_REASON = /推荐|理由|为什么|依据|看好|信号|考虑买|现在买|能买吗|能不能买|该买吗|继续等|等什么|怎么样|值不值|研究|分析一下|怎么选|(?:按|用|改成|换成|切换到).{0,5}(?:规则|模型)/;
  const _RE_STATED_METHOD = /(不要用|别用|不用|不按|改用|换成|改成|切换到|按照|使用|按|用)\s*(?:透明|预测)?(规则|模型)/g;
  const _RE_NEG_VERB = /^(?:不|别)/;
  const _RE_TICKERS = /DEMO\d+|(?<!\d)(?:SH|SZ|BJ)?[034689]\d{5}(?!\d)/g;
  const _RE_POS_SIZE = /仓位|份额|股数|多少股|买多少|买几手|多少手|一手/;
  const _RE_COUNT_1 = /单押|单只|一只|1\s*只/;
  const _RE_COUNT_5 = /五只|5\s*只/;
  const _RE_COUNT_3 = /三只|3\s*只/;

  const _stockById = new Map(Quant.stocks.map(s => [s.id, s]));

  function classify(q) {
    if (_RE_SRC_LIVE.test(q)) return 'source';
    if (_RE_CANDIDATE.test(q)) return 'candidate';
    if (_RE_ORDER.test(q)) return 'order';
    if (_RE_METHODS.test(q) && !_RE_METHODS_BT.test(q)) return 'methods';
    if (_RE_REASON_WHY.test(q)) return 'reason';
    if (_RE_RISK_SINGLE.test(q)) return 'risk';
    if (_RE_TEST.test(q)) return 'test';
    if (_RE_COMPARE.test(q)) return 'compare';
    if (_RE_RISK.test(q)) return 'risk';
    if (_RE_SOURCE.test(q)) return 'source';
    if (_RE_SCORE.test(q)) return 'score';
    if (_RE_REASON.test(q)) return 'reason';
    return 'unknown';
  }

  function respond(question, context, selectedId) {
    const q = question.trim();
    const qUpper = q.toUpperCase();
    const horizon = /中线|中期/.test(q) ? 'medium' : /长线|长期/.test(q) ? 'long' : /短线|短期/.test(q) ? 'short' : context.horizon;
    const asksRule = q.includes('规则'), asksModel = q.includes('模型');
    let lastStated = null;
    for (const m of q.matchAll(_RE_STATED_METHOD)) lastStated = m;
    let method = context.method;
    if (lastStated) {
      const [, verb, name] = lastStated;
      const useRule = _RE_NEG_VERB.test(verb) ? name === '模型' : name === '规则';
      method = useRule ? 'rule' : 'model';
    } else if (asksRule !== asksModel) {
      method = asksRule ? 'rule' : 'model';
    }
    const ranking = Quant.rank(horizon, context.day, method);
    const namedHits = [];
    for (let i = 0; i < Quant.stocks.length; i++) {
      const s = Quant.stocks[i];
      const namePos = q.indexOf(s.name);
      if (namePos !== -1) {
        namedHits.push({ pos: namePos, s });
      } else {
        const idPos = qUpper.indexOf(s.id);
        if (idPos !== -1) namedHits.push({ pos: idPos, s });
      }
    }
    namedHits.sort((a, b) => a.pos - b.pos);
    const named = namedHits.map(h => h.s);

    const h = horizons[horizon] + '（' + Quant.horizons[horizon] + ' 个交易日）';
    const date = Quant.dates[context.day];
    const id = named.length ? named[0].id : selectedId;
    const result = (title, lines, action) => ({ title, lines, action, stockId: id, horizon, method });
    const tickers = qUpper.match(_RE_TICKERS);
    if (tickers && tickers.some(ticker => !_stockById.has(ticker))) {
      return result('这个代码不在模拟股票池中', ['当前覆盖 ' + ranking.length + ' 只虚构股票。可以选一个研究对象，查看它的依据、风险和同期比较。']);
    }
    const intent = classify(q);
    if (intent === 'candidate') {
      const first = ranking.find(r => r.stance === '考虑买入');
      const fee = context.fee;
      const single = Quant.backtest(horizon, context.day, method, 1, fee);
      const spread = Quant.backtest(horizon, context.day, method, 3, fee);
      const lines = [date + ' · ' + h + ' · ' + methods[method] + '。'];
      if (first) {
        lines.push('在 ' + ranking.length + ' 只模拟股票里，它位列第 ' + (ranking.indexOf(first) + 1) + '，符合“考虑买入”条件。' + first.reason);
        if (method === 'model') { const rule = Quant.rank(horizon, context.day, 'rule').find(r => r.id === first.id); lines.push('透明规则给出「' + rule.stance + '」。' + rule.reason); }
        lines.push(first.invalid);
      } else {
        lines.push('当日没有股票达到“考虑买入”条件，本期保留现金。');
      }
      lines.push(Lab.sampleText(horizon, single.sampleSummary));
      return {
        task: 'candidate',
        title: first ? horizons[horizon] + '候选 · ' + _stockById.get(first.id).name : horizons[horizon] + ' · 本期没有合格候选',
        lines, stockId: first ? first.id : null, horizon, method,
        comparison: {
          start: single.testStart, end: single.dates.at(-1), fee,
          rows: [single, spread].map(r => ({ total: r.totalReturn, drawdown: r.maxDrawdown })),
        },
        actions: [...(first ? [{ target: 'stock', label: '查看这只股票' }, { target: 'watch', label: '加入这个周期的自选' }] : []),
          { target: 'lab', label: '打开组合回测', count: 1 }],
      };
    }
    if (!id && ['reason', 'risk', 'score', 'compare', 'methods'].includes(intent)) {
      return result('本期没有可以继续解读的候选', ['可以在上方选一只具体的股票，或让我再查另一个持有周期。']);
    }
    const stock = _stockById.get(id);
    const rank = ranking.findIndex(r => r.id === id), rec = ranking[rank];
    const observation = method === 'model' && stock ? Quant.rank(horizon, context.day, 'rule').find(r => r.id === id).reason : null;
    switch (intent) {
      case 'methods': {
        const model = Quant.rank(horizon, context.day, 'model').find(r => r.id === id);
        const rule = Quant.rank(horizon, context.day, 'rule').find(r => r.id === id);
        return result(stock.name + ' · 两种方法的判断', [
          date + ' · ' + h + '。预测模型根据历史样本估计相对收益，透明规则按预设指标打分。',
          '预测模型「' + model.stance + '」。' + model.reason,
          '透明规则「' + rule.stance + '」。' + rule.reason,
        ], { target: 'stock', label: '核对个股数据' });
      }
      case 'reason':
        return result(stock.name + ' · ' + rec.stance, [h + ' · ' + methods[method] + '。' + rec.reason, ...(method === 'model' ? [observation] : []), '需要重新判断的条件是，' + rec.invalid], { target: 'stock', label: '查看股票依据' });
      case 'risk':
        return result(stock.name + '需要留意什么', [rec.invalid, '当前' + h + '在 ' + ranking.length + ' 只虚构标的中排第 ' + (rank + 1) + '，近期日收益的波动约 ' + (rec.metrics.volatility * 100).toFixed(2) + '%。如果全部资金集中在它身上，账户将直接承担这只股票的涨跌。'], { target: 'stock', label: '查看信号和价格' });
      case 'order': {
        const position = _RE_POS_SIZE.test(q);
        const sell = q.includes('卖');
        const lines = position ? [
          '在本地模拟账户，每手 100 股。填入股数和限价后，表单会估算它占账户总资产的比例，并检查可用现金和你设置的单只股票仓位上限。',
        ] : sell ? [
          '在本地模拟账户，买入的股票最早在下一演示交易日卖出。卖单不能超过可卖数量，已挂出的卖单会占用相应股数。',
          '卖出限价是你接受的最低价。选「次日开盘一次」，只看开盘价；选「次日全天限价」，开盘没成交还会检查当日最高价是否达到限价。停牌或该方向封板时无法成交。',
        ] : [
          '买入限价是你愿付的最高价，卖出限价是你接受的最低价。「次日开盘一次」只看开盘价。「次日全天限价」开盘没成交时，继续用当日最低价或最高价判断是否触及限价。',
          '全天模式假设可交易时触价整笔成交，忽略排队。两种委托都可以在推进模拟日期前撤回。',
        ];
        const action = id ? { target: 'ticket', side: sell ? 'sell' : 'buy', label: '填写模拟' + (sell ? '卖出' : '买入') + '委托' } : { target: 'paper', label: '打开模拟账户' };
        return result(position ? '股数和仓位怎么定' : sell ? '模拟账户怎样卖出' : '限价委托怎样成交', lines, action);
      }
      case 'compare': {
        const usesSelection = selectedId !== null && named.length === 1 && named[0].id !== selectedId;
        const base = usesSelection ? selectedId : id;
        const otherId = named.length > 1 ? named[1].id : usesSelection ? named[0].id : ranking.find(r => r.id !== base).id;
        const a = _stockById.get(base), b = _stockById.get(otherId);
        const ar = ranking.findIndex(r => r.id === base), br = ranking.findIndex(r => r.id === otherId);
        const ac = ranking[ar], bc = ranking[br];
        const comparison = result(a.name + ' 和 ' + b.name + ' · ' + horizons[horizon], [
          a.name + '排第 ' + (ar + 1) + '，当前「' + ac.stance + '」。' + ac.reason,
          b.name + '排第 ' + (br + 1) + '，当前「' + bc.stance + '」。' + bc.reason,
          '两者使用 ' + date + ' 的同一份模拟数据、' + methods[method] + '和相同持有周期。',
        ], { target: 'stock', label: '查看' + b.name, stockId: otherId });
        comparison.stockId = base;
        return comparison;
      }
      case 'test': {
        const count = _RE_COUNT_1.test(q) ? 1 : _RE_COUNT_5.test(q) ? 5 : _RE_COUNT_3.test(q) ? 3 : context.count;
        const fee = context.fee;
        const r = Quant.backtest(horizon, context.day, method, count, fee);
        const model = method === 'model' ? r : Quant.backtest(horizon, context.day, 'model', count, fee);
        return result(horizons[horizon] + methods[method] + '组合 · ' + count + '只', [
          '从 ' + r.testStart + ' 到 ' + r.dates.at(-1) + '，模型组合累计' + percent(model.totalReturn) + '，同区间的规则组合' + percent(r.rule.at(-1) - 1) + '，等权基准' + percent(r.benchmark.at(-1) - 1) + '。',
          '所选' + methods[method] + '组合最大回撤 ' + (r.maxDrawdown * 100).toFixed(2) + '%，以单边 ' + (fee / 100).toFixed(2) + '% 的费用模拟。这里统计整个模拟组合的表现。',
          Lab.sampleText(horizon, r.sampleSummary),
        ], { target: 'lab', count, horizon, method, fee, label: '调整参数重新验证' });
      }
      case 'source':
        return result('本地数据与可核实范围', [
          '本次截至 ' + date + '，覆盖 ' + ranking.length + ' 只虚构股票。行情与财务数据均为演示样本，排序和回测由浏览器现场计算。',
          '这里没有接入实时行情或公告检索。你可以对照信号、方法、样本与模拟成交，查看模型在保留测试区间的表现。',
        ], { target: 'lab', label: '查看回测口径' });
      case 'score':
        return result(stock.name + '的排名说明', [
          '在' + h + '的 ' + ranking.length + ' 只股票中，它排第 ' + (rank + 1) + '，得分 ' + Number(rec.score).toFixed(0) + '。分数用于同周期比较，不代表上涨概率。',
          method === 'rule' ? '规则按同一组指标排序。' + rec.reason : rec.expected === null ? '这个信号没有给出相对收益估计。' : '模型估计相对样本池的收益为 ' + percent(rec.expected) + '。这是预测值，实际结果只能事后验证。',
        ], { target: 'stock', label: '打开信号依据' });
      default:
        return result('这个问题超出本地解读范围', [
          '我能用当前模拟样本找候选，说明理由、失效条件、同周期比较和组合回测。可以选择下面的问题继续。',
        ]);
    }
  }

  function open(context, stockId, initialQuestion) {
    if (activeDialog) activeDialog.close();
    const settings = context.page === 'lab' ? Lab.getSettings() : { horizon: context.horizon, method: context.method, count: 3, fee: 10 };
    context = { ...context, ...settings };
    const origin = document.activeElement;
    const id = stockId || context.id || Quant.rank(context.horizon, context.day, context.method)[0].id;
    let selectedId = id;
    const dialog = document.createElement('dialog'); activeDialog = dialog;
    dialog.className = 'rs-drawer';
    dialog.setAttribute('aria-label', '研究助手');
    dialog.innerHTML = '<div class="rs-shell"><header class="rs-head"><div class="rs-emblem">' + icon + '</div><div><h2>研究助手</h2><p>本地模拟数据解读</p></div><button type="button" class="rs-close" aria-label="关闭研究助手"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="m5 5 10 10m0-10L5 15"/></svg></button></header><div class="rs-context"><label for="rs-stock">研究对象</label><select id="rs-stock"></select><span class="rs-period"></span></div><div class="rs-scroll"><div class="rs-conversation" role="log" aria-live="polite" aria-relevant="additions"></div></div><footer><div class="rs-suggestions"></div><form class="rs-compose"><label for="rs-question" class="rs-sr">输入研究问题</label><input id="rs-question" maxlength="240" autocomplete="off" placeholder="问依据、风险或同周期表现…"/><button type="submit" aria-label="发送问题" disabled><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="M10 15V5m-5 5 5-5 5 5"/></svg></button></form></footer></div>';
    document.body.append(dialog);
    const selector = dialog.querySelector('select'), scope = dialog.querySelector('.rs-period'), log = dialog.querySelector('.rs-conversation'), scroll = dialog.querySelector('.rs-scroll'), form = dialog.querySelector('form'), input = form.querySelector('input'), send = form.querySelector('button'), prompts = dialog.querySelector('.rs-suggestions');
    const emptyOption = new Option('本期无候选', ''); emptyOption.disabled = true; selector.add(emptyOption);
    Quant.stocks.forEach(s => selector.add(new Option(s.name + ' · ' + s.id, s.id)));
    selector.value = selectedId;
    scope.textContent = horizons[context.horizon] + ' · ' + methods[context.method] + ' · ' + Quant.dates[context.day];
    function history() {
      const key = [context.day, context.horizon, context.method, context.count, context.fee, selectedId].join('/');
      if (!histories.has(key)) histories.set(key, []);
      return histories.get(key);
    }
    function subject() {
      const task = history().findLast(m => m.role === 'assistant');
      return task ? task.answer : { stockId: selectedId, horizon: context.horizon, method: context.method };
    }
    function showSubject() {
      const active = subject();
      selector.value = active.stockId === null ? '' : active.stockId;
      scope.textContent = horizons[active.horizon] + ' · ' + methods[active.method] + ' · ' + Quant.dates[context.day];
    }
    function navigate(action, answer) {
      dialog.close();
      if (action.target === 'stock') context.openStock(action.stockId || answer.stockId, answer.horizon, answer.method);
      else if (action.target === 'ticket') {
        if (!context.storageAvailable) { context.navigate('paper'); return; }
        Paper.openOrder(answer.stockId, { ...context, id: answer.stockId, horizon: answer.horizon, method: answer.method }, action.side);
      }
      else if (action.target === 'paper') context.navigate('paper');
      else {
        Lab.setPreset(answer.horizon, action.count || context.count, answer.method, context.fee);
        context.navigate('lab');
      }
    }
    const storageError = e => e.name === 'SecurityError' || e.name === 'QuotaExceededError';
    function saveControl(answer, button) {
      const { stockId, horizon, method } = answer;
      const unavailable = '请允许本地存储，或释放空间后重试。';
      const key = [stockId, horizon, method].join('/');
      button.dataset.save = key;
      function markUnavailable() { button.disabled = true; button.textContent = '无法保存自选。' + unavailable; }
      try {
        if (!context.storageAvailable) { markUnavailable(); return; }
        if (Watch.has(stockId, horizon, method)) { button.disabled = true; button.textContent = '已加入这个周期的自选'; return; }
      } catch (e) {
        if (!storageError(e)) throw e;
        markUnavailable(); return;
      }
      button.onclick = () => {
        try {
          Watch.add(stockId, horizon, method, context.day);
        } catch (e) {
          if (!storageError(e)) throw e;
          button.textContent = '保存失败。' + unavailable; context.toast(unavailable); return;
        }
        dialog.querySelectorAll('button[data-save]').forEach(b => {
          if (b.dataset.save === key) { b.disabled = true; b.textContent = '已加入这个周期的自选'; }
        });
        context.refresh(); context.toast('已保存这个周期和策略的观察记录');
      };
    }
    function appendMessage(msg) {
      const box = document.createElement('div'); box.className = 'rs-message rs-' + msg.role;
      if (msg.role === 'user') { box.textContent = msg.text; } else {
        const mark = document.createElement('div'); mark.className = 'rs-identity'; mark.innerHTML = icon + '<span>研究助手</span>'; box.append(mark);
        const answer = document.createElement('h3'); answer.textContent = msg.answer.title; box.append(answer);
        msg.answer.lines.forEach(text => { const p = document.createElement('p'); p.textContent = text; box.append(p); });
        if (msg.answer.comparison) {
          const { start, end, fee, rows } = msg.answer.comparison;
          const group = document.createElement('div'); group.className = 'rs-comparison';
          const label = document.createElement('h4'); label.textContent = '每期取第一名，和分散持有相比'; group.append(label);
          const table = document.createElement('table');
          table.innerHTML = '<thead><tr><th scope="col">模拟组合</th><th scope="col">累计收益</th><th scope="col">最大回撤</th></tr></thead><tbody>' +
            rows.map((r, i) => '<tr><th scope="row">' + (i === 0 ? '至多 1 只' : '至多 3 只') + '</th><td>' + percent(r.total) + '</td><td>' + (r.drawdown * 100).toFixed(2) + '%</td></tr>').join('') + '</tbody>';
          group.append(table);
          const note = document.createElement('p'); note.textContent = start + ' 至 ' + end + '，单边费用 ' + (fee / 100).toFixed(2) + '%。两组都在各期重新选股。'; group.append(note); box.append(group);
        }
        const actions = msg.answer.actions || (msg.answer.action ? [msg.answer.action] : []);
        if (actions.length) {
          const group = document.createElement('div'); group.className = 'rs-actions';
          actions.forEach(action => {
            const button = document.createElement('button'); button.type = 'button'; button.className = 'rs-action';
            button.textContent = action.label + (action.target === 'watch' ? '' : ' ↗');
            if (action.target === 'watch') saveControl(msg.answer, button);
            else button.onclick = () => navigate(action, msg.answer);
            group.append(button);
          });
          box.append(group);
        }
      }
      log.append(box);
    }
    function ask(raw) {
      const question = raw.trim(); if (!question) return;
      const active = subject();
      const answer = respond(question, { ...context, horizon: active.horizon, method: active.method }, active.stockId);
      if (!history().length) log.replaceChildren();
      const msg = { role: 'user', text: question }, reply = { role: 'assistant', answer };
      history().push(msg, reply); appendMessage(msg); appendMessage(reply); showSubject();
      input.value = ''; send.disabled = true; scroll.scrollTop = scroll.scrollHeight; input.focus({ preventScroll: true });
    }
    function drawConversation() {
      log.replaceChildren(); prompts.replaceChildren();
      const stock = _stockById.get(selectedId), entry = Quant.rank(context.horizon, context.day, context.method).find(r => r.id === selectedId);
      if (!history().length) {
        const intro = document.createElement('div'); intro.className = 'rs-intro';
        const heading = document.createElement('h3'); heading.textContent = stock.name + ' · ' + entry.stance;
        const p = document.createElement('p'); p.textContent = entry.reason;
        const start = document.createElement('button'); start.type = 'button'; start.className = 'rs-start-task';
        start.innerHTML = '找一个长线候选，对比只买第一名和分散持有<svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M3 10h13m-5-5 5 5-5 5"/></svg>'; start.onclick = () => ask(candidateQuestion);
        intro.append(heading, p, start); log.append(intro);
      } else history().forEach(appendMessage);
      const suggestions = [['看判断依据', '为什么是这个意见？'], ['看改判条件', '什么情况会改判？'], ['比较候选', '和另一个候选对比'], ['看周期回测', '这个周期的回测表现']];
      suggestions.forEach(([label, question]) => { const b = document.createElement('button'); b.type = 'button'; b.textContent = label; b.title = question; b.onclick = () => ask(question); prompts.append(b); });
      showSubject(); scroll.scrollTop = scroll.scrollHeight;
    }
    selector.onchange = () => { selectedId = selector.value; drawConversation(); };
    input.oninput = () => { send.disabled = !input.value.trim(); };
    form.onsubmit = e => { e.preventDefault(); ask(input.value); };
    dialog.querySelector('.rs-close').onclick = () => dialog.close();
    dialog.onclick = e => { if (e.target === dialog) { const b = dialog.getBoundingClientRect(); if (e.clientX < b.left || e.clientX > b.right || e.clientY < b.top || e.clientY > b.bottom) dialog.close(); } };
    dialog.addEventListener('close', () => { dialog.remove(); if (activeDialog === dialog) { activeDialog = null; const target = origin?.isConnected ? origin : document.getElementById('assistantBtn'); if (target) target.focus({ preventScroll: true }); } }, { once: true });
    drawConversation(); dialog.showModal();
    if (initialQuestion) ask(initialQuestion);
    else dialog.querySelector('.rs-close').focus({ preventScroll: true });
  }
  window.Research = { open };
})();
