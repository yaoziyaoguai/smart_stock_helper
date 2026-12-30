'use strict';

const PeriodicReview = (() => {
  const phases = {changes:'看异动 · 2 分钟', candidates:'核候选 · 3 分钟', plans:'处理计划 · 2 分钟', fills:'回看成交 · 3 分钟'};
  const states = {immature:'未到期', insufficient:'资料不足', unverified:'未验证', skipped:'主动不做', missed:'错过', matched:'已匹配'};
  const choices = {read:'已读', keep:'保留计划', later:'稍后提醒', skip:'未操作', pending_reconcile:'待对账'};
  const reports = {reported:'已操作', partial:'部分执行', skipped:'未做', changed_mind:'改主意', busy:'没时间', unfilled:'未成交', revoked:'已撤销'};
  const variants = {original:'只看原排名', cash:'买不起就留现金', substitute:'按预算顺延买入'};
  const timings = {next_open:'下一交易日开盘', late_open:'再晚一个交易日开盘', skip:'明确跳过'};
  const periodStates = {verified:'已核对', skipped:'明确跳过', pending:'未到期', insufficient:'资料不足',
    calendar_unknown:'交易日历待核验', no_t1_window:'未满足 T+1', late_signal:'信号形成过晚'};
  const fen = PersonalRecords.fen;
  const number = value => value === null ? '未知' : escapeHtml(value);
  const pct = value => value === null ? '未知' : `${value}%`;
  const notes = rows => rows.map(text => `<p class="pd-note">${escapeHtml(text)}</p>`).join('');
  const options = (labels, selected) => Object.entries(labels).map(([key, label]) =>
    `<option value="${key}" ${key === selected ? 'selected' : ''}>${label}</option>`).join('');
  const facts = rows => `<dl class="ac-facts">${rows.map(([k,v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;

  // 只在当页内存中留住回看位置；切换登录身份或账户绝不沿用原账户展开的证据。
  let state;
  let summary = null;
  function reset() { state = null; summary = null; }
  function select(id, day) {
    state = {owner:currentUser?.id, id, day, period:'month', horizon:5, reference:'gross', mode:currentMode,
      phase:'changes', filter:'all', expanded:new Set(), variant:'substitute', timing:'next_open', provenance:'live_frozen'};
  }

  function originButton(key, side, label) {
    return `<button class="v2-btn sm" data-key="${escapeHtml(key)}" data-origin="${side}">${label}</button>`;
  }

  function actionLink(id, day, label, attribute='') {
    return `<a ${attribute} href="#actions?id=${encodeURIComponent(id)}&amp;as_of=${encodeURIComponent(day)}">${label}</a>`;
  }

  function moneyRow(row) {
    return `${row.quantity} 股 × ${number(row.price)} 元 · 金额 ${fen(row.amount_fen)} 元 · 税费 ${fen(row.fee_fen)} 元 · 净现金 ${fen(row.net_cash_fen)} 元`;
  }

  function plan(item, day) {
    const key = `${item.plan_id}:${item.version}`;
    return `<details class="pd-plan" data-plan="${key}" ${state.expanded.has(key) ? 'open' : ''}>
      <summary>${escapeHtml(item.code)} · ${item.target_date} · ${states[item.state]} <small>计划 #${item.plan_id} / 第 ${item.version} 版</small></summary>
      <p>${item.id === null ? '原计划记录不足' : actionLink(item.id, day, '原计划')} · ${item.plan_date} · ${escapeHtml(item.reason)}</p>
      <p>触发价 ${number(item.trigger_price)} 元 · ${number(item.quantity)} 股 · 观察至 ${number(item.observation_end)}</p>
      <p><b>当时风险</b> ${item.risks.length ? item.risks.map(r => actionLink(r.id, day, escapeHtml(r.reason))+' · '+r.observed_at).join('<br>') : '没有对应记录，不代表没有风险'}</p>
      <p><b>提醒</b> ${item.alerts.length ? item.alerts.map(a => actionLink(a.id, day, escapeHtml(a.reason), 'data-alert')+' · '+a.observed_at+
        (a.quality === 'verified' ? ' 核验通过' : ' 盘中未确认')).join('<br>') : '缺少提醒证据'}</p>
      <p><b>我的选择</b> ${item.decision ? `${choices[item.decision.action]} · ${item.decision.created_at} ${escapeHtml(item.decision.reason)}` : '未记录原因'}
        ${item.report ? ` · 随手记：${escapeHtml(reports[item.report.status])} ${escapeHtml(item.report.note)}` : ''}</p>
      ${item.fills.map(f => `<div class="pd-fill"><b>${f.side === 'buy' ? '买入' : '卖出'} · ${escapeHtml(f.business_at)}</b>
        <div>${moneyRow(f)}</div>${originButton(f.entry_key,'paired','核对原始凭证')}</div>`).join('')}
      ${notes(item.gaps)}
    </details>`;
  }

  function receiptHeadline(r) {
    const rs = r.receipt_summary;
    if (!rs || !rs.trade_count) return '';
    const pnlTxt = rs.period_realized_pnl_fen !== null
      ? `本期已平仓净收益 <b>${fen(rs.period_realized_pnl_fen)} 元</b>`
      : (rs.sell_count ? '本期已平仓净收益待核对' : '本期暂无卖出平仓');
    const feeTxt = rs.period_fee_fen !== null ? ` · 本期税费 ${fen(rs.period_fee_fen)} 元` : '';
    const accTxt = rs.account_realized_pnl_fen !== null ? ` · 账户累计已实现 ${fen(rs.account_realized_pnl_fen)} 元` : '';
    return `<div class="pd-note" data-receipt-headline style="margin:8px 0 12px;border-left:3px solid var(--brand-c);padding:8px 12px;border-radius:6px;background:var(--surface-2);color:var(--text)">
      <b>实盘交割账本汇总（独立于计划关联）：</b>本期成交 ${rs.trade_count} 笔（买 ${rs.buy_count} / 卖 ${rs.sell_count}） · ${pnlTxt}${feeTxt}${accTxt}。
      <a href="#personal">查看实盘凭证流水 →</a></div>`;
  }

  function changes(r) {
    const riskItems = r.items.flatMap(i => i.risks);
    return `<h2>本期重点</h2>${receiptHeadline(r)}<ol class="pd-highlights">${r.highlights.slice(0,3).map(h => `<li data-highlight>${escapeHtml(h)}</li>`).join('')}</ol>
      <p>计划 ${r.counts.total} 项 · ${Object.entries(states).map(([key,name]) => `${name} ${r.counts[key]}`).join(' · ')}</p>
      <h3>提醒前已看到的变化</h3>
      ${riskItems.length ? riskItems.map(risk => `<p>${actionLink(risk.id,r.end,escapeHtml(risk.reason))} · ${risk.observed_at}</p>`).join('') : '<p>暂无对应记录，未替你推断原因。</p>'}
      ${r.later.length ? `<h3>后来核实 · 不回写本期</h3>${r.later.map(e => `<p>${escapeHtml(e.code)} · ${e.business_at} · ${escapeHtml(e.reason)} · ${e.recorded_at} 登记</p>`).join('')}` : ''}
      ${r.gaps.length ? `<h3>待核对</h3>${notes(r.gaps)}` : ''}`;
  }

  function signalResults(r) {
    return `<h2>原选股成绩 <small>不随个人观察期改变</small></h2>
      ${[5,20].map(n => {
        const signal = r.signals[n];
        return `<p>${n} 日 · ${signal.total} 项 · 已成熟 ${signal.mature} · 未到期 ${signal.unmatured} · 未知 ${signal.unknown} · 信号均值 ${pct(signal.avg_return_pct)}</p>`;
      }).join('')}
      <h3>上班族执行实验</h3>
      <p>同一批信号分别计算整手预算和开盘成交。不模拟日线无法证明的盘中价格，也不更换默认策略。</p>
      <div id="pd-experiment" role="status">读取历史快照…</div>`;
  }

  function samplePeriod(p) {
    return `<div class="pd-sample"><b>${p.signal_date} · ${periodStates[p.status]}</b>
      <p>信号形成 ${number(p.available_at)} · 计划开盘 ${p.status === 'skipped' ? '已跳过' : number(p.target_date)} · 退出 ${number(p.exit_date)}</p>
      <div data-candidates>${p.candidates.map(c => `<div class="pd-fill">
        <b>第 ${c.rank} 名 · ${escapeHtml(c.code)} · ${c.affordable ? '收盘预算足够' : '不足一手'}</b>
        <div>收盘 ${number(c.price)} 元 × ${c.min_lot} 股 · 最低 ${fen(c.min_cost_fen)} 元</div>
        <small>当时行业 ${number(c.industry)} · 板块 ${number(c.board)} · 冻结编号 ${c.snapshot_id} · ${escapeHtml(c.rule_version)}</small>
      </div>`).join('')}</div>
      ${p.excluded.map(ex => `<p>${escapeHtml(ex.code)} · ${escapeHtml(ex.reason)}</p>`).join('')}
      ${p.trades.map(t => `<div class="pd-fill"><b>${escapeHtml(t.code)} · 模拟 ${t.quantity} 股</b>
        <div>开盘 ${number(t.entry_price)} 元 · 买费 ${fen(t.buy_fee_fen)} 元</div>
        <div>退出 ${number(t.exit_price)} 元 · 卖费 ${fen(t.sell_fee_fen)} 元</div>
        <div>费用合计 ${fen(t.fee_fen)} 元 · 净收益 ${fen(t.net_pnl_fen)} 元</div></div>`).join('')}
      <p>本期净收益 ${fen(p.net_pnl_fen)} 元 · 闲置资金 ${fen(p.idle_fen)} 元 · 对照基准 ${pct(p.benchmark_pct)}</p>
    </div>`;
  }

  function experiment(node, report) {
    const p = report.params;
    node.innerHTML = `<details class="pd-advanced"><summary>高级实验参数</summary><div class="pd-controls">
      <label>信号来源<select id="pd-provenance">${options({live_frozen:'当晚存档', backfill:'事后补算'},state.provenance)}</select></label>
      <label>预算规则<select id="pd-variant">${options(variants,state.variant)}</select></label>
      <label>执行选择<select id="pd-timing">${options(timings,state.timing)}</select></label>
      </div></details><div id="pd-samples"></div>
      <details><summary>实验口径及参数 · ${escapeHtml(report.version)}</summary>
        <p>上限前 ${p.top_n} 名 · 单票 ${p.cap_pct}% · 基准 ${escapeHtml(p.benchmark)} · 滑点 ${p.slippage_bps} 基点</p>
        <p>${escapeHtml(p.price_basis)} · ${escapeHtml(p.fees)} · ${escapeHtml(p.horizon)}</p>
        <p>${escapeHtml(p.return_basis)} · ${escapeHtml(p.exposure_basis)}</p></details>`;
    function draw() {
      const group = report.groups.find(g => g.provenance === state.provenance);
      const rows = group.rows.filter(row => row.timing === state.timing && row.variant === state.variant);
      byId('pd-samples').innerHTML = `<b>${escapeHtml(state.provenance === 'live_frozen' ? '当晚存档' : '事后补算')} · ${escapeHtml(variants[state.variant])} · ${escapeHtml(timings[state.timing])}</b><p>信号 ${escapeHtml(group.sample_count)} 期 · 共同可核 ${escapeHtml(group.common_dates.length)} 期 · 单票上限 ${escapeHtml(p.cap_pct)}% · 观察 ${escapeHtml(report.horizon)} 日</p>
        ${group.common_dates.length ? `<p>共同信号日：${escapeHtml(group.common_dates.join('、'))}</p>` : ''}
        ${notes(group.issues)}${group.common_dates.length < 2 ? '<p class="pd-note">共同样本不足，不判断哪个方案更好。</p>' : ''}
        <div class="pd-budgets">${rows.map(r => `<article class="pd-budget" data-budget="${r.budget}">
          <h3>${r.budget/10000} 万元预算</h3>
          ${facts([['收盘可负担',`<span data-affordable>${r.affordable_count} / ${r.candidate_count}</span>`],['开盘模拟成交',`${r.executed_count} 笔`],
            ['成交率',pct(r.filled_pct)],['覆盖率',pct(r.coverage_pct)],['有效期数',r.valid_periods],['净收益率',pct(r.net_return_pct)],
            ['最大回撤',pct(r.max_drawdown_pct)],['现金闲置',pct(r.idle_pct)],['最大行业占比',pct(r.industry_max_pct)],
            ['最大板块占比',pct(r.board_max_pct)],['行业未知',pct(r.unknown_industry_pct)],['基准收益率',pct(r.benchmark_pct)],['超额',pct(r.excess_pct)]])}
          <details><summary>逐期核算 · ${r.periods.length}</summary>${r.periods.map(samplePeriod).join('')}</details>
        </article>`).join('')}</div>`;
    }
    for (const key of ['provenance','variant','timing']) byId('pd-'+key).onchange = e => { state[key] = e.target.value; draw(); };
    draw();
  }

  function attribution(item, names) {
    const labels = {reference_pnl_fen:'触发价对照', actual_pnl_fen:'实际净收益', buy_gap_fen:'买入价差',sell_gap_fen:'卖出价差',
      reference_fee_fen:'参考扣费',actual_fee_fen:'凭证费用',fee_gap_fen:'费用差',residual_fen:'其余未拆分差额'};
    const nm = names && item.code ? names[item.code] : '';
    return `<article class="pd-attribution" data-attribution><h3>${nm ? escapeHtml(nm) + ' · ' : ''}${escapeHtml(item.code)} · ${item.quantity} 股</h3>
      <p>${escapeHtml(item.reason)}</p>
      ${item.status === 'verified' ? facts(Object.entries(labels).map(([key,label]) => [label, `<span data-money="${key}">${fen(item[key])}</span>`]))
          : '<p class="pd-note">未关联提前制定的站内计划卡，不作“计划触发价偏离归因”（实际成交盈亏已计入上方实盘交割账本汇总）。</p>'}
      <div class="ac-buttons">${item.buy_keys.map((key,i) => originButton(key,'buy','买入凭证 '+(i+1))).join('')}
        ${item.sell_keys.map((key,i) => originButton(key,'sell','卖出凭证 '+(i+1))).join('')}</div></article>`;
  }

  function fills(r) {
    const verified = Array.isArray(r.attributions) ? r.attributions.filter(a => a && a.status === 'verified') : [];
    const plannedWin = verified.filter(a => Number(a.actual_pnl_fen) > 0).length;
    const plannedPnlFen = verified.reduce((s, a) => s + Number(a.actual_pnl_fen || 0), 0);
    const unpairedTrades = Array.isArray(r.unpaired) ? r.unpaired : [];
    const unBuyQty = unpairedTrades.filter(t => t.side === 'buy').reduce((s, t) => s + Number(t.quantity || 0), 0);
    const unSellQty = unpairedTrades.filter(t => t.side === 'sell').reduce((s, t) => s + Number(t.quantity || 0), 0);
    const unParts = [];
    if (unBuyQty) unParts.push(`买 ${unBuyQty} 股`);
    if (unSellQty) unParts.push(`卖 ${unSellQty} 股`);
    const unDetail = unParts.length ? unParts.join(' / ') : `合计流水 ${r.unmatched_qty} 股`;
    const disciplineHtml = (verified.length || unpairedTrades.length)
      ? `<div class="pd-note" data-discipline-summary><b>交易纪律对照：</b>计划内闭环 ${verified.length} 组（盈利 ${plannedWin} 组 · 计划内净盈亏 ${fen(plannedPnlFen)} 元） · 未关联站内计划的自主成交 ${unpairedTrades.length} 笔（${unDetail}${unpairedTrades.length ? '，实盘盈亏已在上方汇总，此处仅核对是否按计划执行' : ''}）。</div>`
      : '';
    return `<h2>实际与参考 <small>金额单位：元</small></h2>
      ${receiptHeadline(r)}
      <p>按计划触发价作假设对照，不是成交。${r.reference === 'gross' ? '参考为毛收益，未扣费。' : '参考按标准费率扣费，仅比较费用差。'}实际只扣交割凭证费用。</p>
      ${disciplineHtml}
      ${r.attributions.length ? `<div class="pd-breakdown">${r.attributions.map(it => attribution(it, r.code_names)).join('')}</div>` : '<p class="pd-note">本期没有可比较的完整交易。</p>'}
      <h3>不并入价差</h3>
      ${facts([['外部资金',fen(r.external_flow_fen)],['分红与税款',fen(r.income_fen)],['未关联计划流水',unDetail],['期末现金记录',fen(r.idle_cash_fen)]])}
      ${[...r.unpaired,...r.capital_events].map(row => { const nm = r.code_names && row.code ? r.code_names[row.code] : ''; return `<p>${nm ? escapeHtml(nm) + ' · ' : ''}${number(row.code)} ${escapeHtml(row.business_at)} ${originButton(row.entry_key,'other','原始记录')}</p>`; }).join('')}
      ${r.carry.length ? `<h3>跨期持有</h3>${r.carry.map(i => plan(i,r.end)).join('')}` : ''}
      ${notes(r.gaps)}`;
  }

  function proof(row, data) {
    const linked = data.links.filter(l => l.entry_key === row.entry_key);
    const feeParts = {commission:'佣金', transfer:'过户费', stamp:'印花税', other:'其他费用'};
    const nm = data.code_names && row.code ? data.code_names[row.code] : '';
    return `<button id="pd-back" class="v2-btn">← 返回复盘</button>
      <h2>个人原始凭证 · 第 ${row.version} 版</h2>
      <p>${escapeHtml(data.account.alias)} · ${nm ? escapeHtml(nm) + ' ' : ''}${escapeHtml(row.code)} · ${escapeHtml(row.business_at)}</p>
      <p>${escapeHtml(row.recorded_at)} 登记 · ${escapeHtml(row.reason)}</p>
      ${row.kind === 'trade' ? `<div class="pd-fill"><b>${row.side === 'buy' ? '买入' : '卖出'}</b><p data-proof-amount>${moneyRow(row)}</p>
         ${facts(Object.entries(feeParts).map(([key, label]) => [label,fen(row.fees[key])]))}</div>`
        : `<div data-proof-amount>金额 ${fen(row.amount_fen)} 元 · 净现金 ${fen(row.net_cash_fen)} 元 · 数量 ${number(row.quantity)}</div>`}
      <h3>关联证据</h3>${linked.map(l => `<p>${l.quantity} 股 · 金额 ${fen(l.amount_fen)} 元 · 分摊费 ${fen(l.fee_fen)} 元 · ${actionLink(l.event_id,data.as_of.slice(0,10),'当时行动')}</p>`).join('')}
      <small>原始行摘要 ${escapeHtml(row.entry_key)} · 批次 ${escapeHtml(row.batch_digest)}</small>`;
  }

  function controls(accounts) {
    return `<header class="ac-line"><h1>周月复盘</h1><a href="#personal">个人记录 →</a></header>
      <form class="pd-controls" id="pd-form">
        <label>个人账户<select id="pd-account">${accounts.map(a => `<option value="${a.id}" ${a.id===state.id ? 'selected' : ''}>${escapeHtml(a.alias)}</option>`).join('')}</select></label>
        <label>周期<select id="pd-period">${options({month:'按月',week:'按周'},state.period)}</select></label>
        <label>截止日<input type="date" id="pd-as-of" value="${escapeHtml(state.day)}"></label>
        <label>个人观察期（交易日）<input id="pd-days" type="number" min="1" max="60" required value="${state.horizon}"></label>
        <label>计划对照口径<select id="pd-reference">${options({gross:'触发价毛收益',net:'标准费率扣费对照'},state.reference)}</select></label>
        <button class="v2-btn primary" id="pd-query">查看复盘</button>
      </form>`;
  }

  async function simulation(screen, seq) {
    const requested = parseRoute().params.get('period');
    const period = ['week','month'].includes(requested) ? requested :
      summary?.owner===currentUser?.id ? summary?.period || 'week' : 'week';
    const data = await api('/api/v2/simulation/review?period='+period);
    if (seq !== navGeneration || !await ActionCenter.sameSession(seq)) return;
    const money = value => value == null ? '待核对' : escapeHtml(fen(value))+' 元';
    const nameByCode = new Map(data.fills.filter(f => f && f.code && f.name).map(f => [f.code, f.name]));
    summary = {owner:currentUser?.id, period};
    const periods = [['week','本周'],['month','本月']];
    screen.innerHTML = `<section id="sim-summary" class="v2-card ac-panel">
      <div class="ac-line"><h2>手动模拟盘 · ${escapeHtml(data.start)} 至 ${escapeHtml(data.end)}</h2>
        <div class="gs-tools">${periods.map(([key,label])=>`<a class="v2-btn sm${period===key?' primary':''}" href="#periodic?source=simulation&period=${escapeHtml(key)}">${escapeHtml(label)}</a>`).join('')}</div>
      </div>
      ${data.fills.length ? `<dl class="ac-facts">
        <dt>成交</dt><dd>${escapeHtml(data.fills.length)} 笔</dd>
        <dt>已实现盈亏</dt><dd>${data.sales ? money(data.profit) : '没有卖出'}</dd>
        <dt>买卖费用</dt><dd>${money(data.fees)}</dd>
        <dt>交易净现金</dt><dd>${money(data.cash)}</dd></dl>
        <p>按成交日统计。已实现盈亏沿用卖单记录，不含未卖持仓的浮动盈亏。费用已计入，不再重复扣除。</p>
        ${data.fills.some(r=>r.estimated_day) ? '<p class="ac-warn">部分旧委托没有单独的成交日，按结算日或提交日推定，请展开逐笔核对。</p>' : ''}
        ${data.sales ? `<h3>哪些股票贡献了已实现盈亏</h3><dl class="ac-facts" id="sim-contributions">
          ${data.contributions.map(row=>{ const nm = nameByCode.get(row.code); return `<dt>${nm ? escapeHtml(nm) + ' ' : ''}${escapeHtml(row.code)} · 卖出 ${escapeHtml(row.sales)} 笔</dt><dd>${money(row.profit)}</dd>`; }).join('')}</dl>` : ''}
        <details><summary>查看逐笔原单与费用</summary>${data.fills.map(r=>`<div class="pr-item">
          <a href="#trade?tab=manual&order_id=${escapeHtml(r.id)}">${escapeHtml(r.day)}${r.estimated_day?'（推定）':''} · ${escapeHtml(r.name)} ${escapeHtml(r.code)} · ${r.side==='sell'?'卖出':'买入'} #${escapeHtml(r.id)}</a>
          <p>整单净现金 ${money(r.cash)} · 费用 ${money(r.fee)}${r.side==='sell'?' · 已实现盈亏 '+money(r.profit):''}</p></div>`).join('')}</details>`
        : '<p>这段时间还没有手动模拟成交。可以先核对计划，不需要导入真实账户。</p>'}
      <div class="gs-tools"><a class="v2-btn" href="#review?view=plans">核对我的计划</a>
        <a class="v2-btn" href="#trade?tab=analytics">看累计归因与持仓风险 →</a></div>
      <small>打开原单或完整分析时，模拟盘会照常更新挂单与持仓。本页只汇总已记录的成交。</small>
    </section>`;
  }

  async function open(screen, seq) {
    const {accounts} = await api('/api/v2/personal/accounts');
    if (!await ActionCenter.sameSession(seq)) return;
    if (!accounts.length) {
      state = null;
      if (parseRoute().params.get('source') !== 'personal') return simulation(screen,seq);
      screen.innerHTML = '<section class="v2-card ac-panel" id="periodic-empty"><h2>周月复盘</h2><p>尚未登记真实凭证。只核对计划无需开户。</p><a href="#personal">前往个人记录 →</a>　<a href="#review?view=plans">核对计划</a>　<a href="#periodic?source=simulation">看模拟盘归因</a></section>';
      return;
    }
    if (state?.owner !== currentUser?.id || !accounts.some(a => a.id === state?.id)) select(accounts[0].id,null);
    state.mode = currentMode;
    const params = {account_id:state.id, period:state.period, mode:state.mode, reference:state.reference, horizon:state.horizon};
    if (state.day) params.as_of = state.day;
    const r = await api('/api/v2/personal/review?'+new URLSearchParams(params));
    if (!await ActionCenter.sameSession(seq)) return;
    state.day = r.end;
    params.as_of = r.end;
    screen.innerHTML = `<div id="periodic-report" data-period="${escapeHtml(r.period)}" data-horizon="${escapeHtml(r.horizon)}" data-day="${escapeHtml(r.end)}" data-reference="${escapeHtml(r.reference)}">
      <div id="pd-body">${controls(accounts)}
        <nav aria-label="十分钟复盘" class="pd-stages">${Object.entries(phases).map(([key, label]) => `<button data-stage="${key}" class="v2-btn">${label}</button>`).join('')}</nav>
        <p class="pd-scope">${escapeHtml(r.start)} 至 ${escapeHtml(r.end)} · 上海时间截至 ${escapeHtml(r.cutoff)} · ${r.mode === 'swing' ? '短线波段' : '中线趋势'} · ${escapeHtml(r.horizon)} 日观察</p>
        <section class="ac-panel v2-card" id="pd-changes" data-pane="changes">${changes(r)}</section>
        <section class="ac-panel v2-card" id="pd-candidates" data-pane="candidates">${signalResults(r)}</section>
        <section class="ac-panel v2-card" id="pd-plans" data-pane="plans">
          <div class="ac-line"><h2>从计划到成交</h2><select id="pd-filter" aria-label="筛选计划">${options({all:'全部',...states},state.filter)}</select></div>
          <div id="pd-plan-list"></div></section>
        <section class="ac-panel v2-card" id="pd-fills" data-pane="fills">${fills(r)}
          ${r.issues.map((i,k) => `<a class="pr-jump" href="#personal" data-pd-check="${k}">${escapeHtml(i.kind)} · ${escapeHtml(i.reason)} →</a>`).join('')}</section>
        <section class="ac-panel v2-card" id="pd-helper"><h2>问这份复盘 <small>只查本地证据</small></h2>
          <div class="ac-buttons">${['本月为什么没跟上方案','我哪些计划被风险挡住','少看盘会怎样'].map(q => `<button class="v2-btn sm" data-question>${q}</button>`).join('')}</div>
          <form id="pd-ask-form"><input id="pd-question" required maxlength="300" aria-label="复盘问题" placeholder="仅依据本期记录回答，不发送给外部模型"><button class="v2-btn" id="pd-ask">核对</button></form>
          <div id="pd-answer" role="status"></div></section>
      </div><section class="v2-card ac-panel" id="pd-proof" hidden></section></div>`;
    const center = byId('periodic-report');
    byId('pd-form').onsubmit = event => {
      event.preventDefault();
      const previous = state;
      select(byId('pd-account').value,byId('pd-as-of').value);
      Object.assign(state,{period:byId('pd-period').value, horizon:byId('pd-days').valueAsNumber,
                           reference:byId('pd-reference').value, phase:previous.phase});
      if (previous.id === state.id) state.filter = previous.filter;
      renderRoute(true);
    };
    byId('pd-account').onchange = () => byId('pd-form').requestSubmit();
    const filter = byId('pd-filter');
    for (const link of screen.querySelectorAll('[data-pd-check]')) {
      link.onclick = () => PersonalRecords.locate(r.issues[Number(link.dataset.pdCheck)],r.cutoff);
    }
    function displayPlans() {
      state.filter = filter.value;
      const items = state.filter === 'all' ? r.items : r.items.filter(i => i.state === state.filter);
      byId('pd-plan-list').innerHTML = items.length ? items.map(i => plan(i,r.end)).join('') : '<p>没有此类计划记录。</p>';
      for (const item of center.querySelectorAll('[data-plan]')) item.ontoggle = () => {
        if (seq !== navGeneration) return;
        if (item.open) state.expanded.add(item.dataset.plan);
        else state.expanded.delete(item.dataset.plan);
      };
    }
    filter.onchange = displayPlans;
    displayPlans();
    let requested = false;
    async function show(phase) {
      state.phase = phase;
      for (const b of center.querySelectorAll('[data-stage]')) b.setAttribute('aria-pressed',String(b.dataset.stage===phase));
      for (const p of center.querySelectorAll('[data-pane]')) p.hidden = p.dataset.pane !== phase;
      if (phase !== 'candidates' || requested) return;
      requested = true;
      const panel = byId('pd-experiment');
      try {
        const query = new URLSearchParams({as_of:r.end,mode:r.mode,horizon:r.horizon});
        const exp = await api('/api/v2/experiments/workday?'+query);
        if (await ActionCenter.sameSession(seq)) experiment(panel,exp);
      } catch (error) {
        if (seq !== navGeneration) return;
        requested = false;
        panel.innerHTML = `<p class="pd-note">${escapeHtml(displayError(error))}</p><button class="v2-btn">重新读取实验</button>`;
        panel.querySelector('button').onclick = () => show('candidates');
      }
    }
    for (const button of center.querySelectorAll('[data-stage]')) button.onclick = () => show(button.dataset.stage);
    await show(state.phase);
    if (seq !== navGeneration) return;
    let proofToken = 0;
    center.onclick = async event => {
      const source = event.target.closest('[data-key]');
      if (!source) return;
      const ticket = ++proofToken;
      const body = byId('pd-body'), panel = byId('pd-proof');
      try {
        const data = await api('/api/v2/personal/book?'+new URLSearchParams({account_id:state.id, as_of:r.cutoff}));
        if (!await ActionCenter.sameSession(seq) || ticket !== proofToken) return;
        const raw = data.entries.find(row => row.entry_key === source.dataset.key);
        if (!raw) { showToast('该时点没有可核对的原始记录'); return; }
        panel.innerHTML = proof(raw,data);
        panel.hidden = false;
        body.hidden = true;
        Guide.refreshPath();
        byId('pd-back').focus();
        window.scrollTo(0,0);
        byId('pd-back').onclick = () => {
          panel.hidden = true;
          body.hidden = false;
          Guide.refreshPath();
          source.focus();
          source.scrollIntoView({block:'center'});
        };
      } catch (error) { if (seq===navGeneration) showToast(displayError(error)); }
    };
    const answer = byId('pd-answer');
    const question = byId('pd-question');
    const ask = byId('pd-ask');
    byId('pd-ask-form').onsubmit = async event => {
      event.preventDefault();
      if (ask.disabled) return;
      answer.textContent = '正在核对证据…';
      ask.disabled = true;
      try {
        const result = await api('/api/v2/personal/review/ask','POST',{...params,question:question.value.trim()});
        if (!await ActionCenter.sameSession(seq)) return;
        const links = result.evidence_ids.map(key => {
          const item = r.items.find(i => i.id===key);
          return item ? actionLink(key,r.end,'计划 #'+item.plan_id) : originButton(key,'answer','凭证 '+escapeHtml(key.slice(0,8)));
        });
        answer.innerHTML = `<p>样本 ${result.sample_count} 项 · ${escapeHtml(r.start)} 至 ${escapeHtml(r.end)} · 缺口 ${result.gaps.length} 处</p>
          <div class="ac-buttons">${links.join(' ')}</div>${notes(result.gaps)}<p data-answer>${escapeHtml(result.answer)}</p>`;
      } catch (error) { if (seq===navGeneration) answer.textContent=displayError(error); }
      finally { ask.disabled=false; }
    };
    for (const b of center.querySelectorAll('[data-question]')) b.onclick = () => {
      if (ask.disabled) return;
      question.value=b.textContent;
      byId('pd-ask-form').requestSubmit();
    };
    window.scrollTo(0,0);
  }

  return {open, select, reset, simulation};
})();
