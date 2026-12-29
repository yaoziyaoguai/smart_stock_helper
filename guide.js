'use strict';

// 保留原始 URL 和页面身份。主导航只表达业务归属，不改写日期、账户或订单参数。
const Guide = (() => {
  const lessons = {
    watch: [
      ['.temp-card, .mobile-market-compact', '先看大盘温度', '涨跌家数和成交额说明今天的市场环境。缺行情时，先确认数据日期。'],
      ['.score-core', '看评分，也看短板', '比较四个分项，再看支撑带、压力和止损参考。分数不代表上涨概率，点位也不会自动下单。'],
      ['#kline-stage', '把参考位放回图中', '日 K 图可以打开点位线。有字母标记时，点日 K 柱查看当天的分红、财报或解禁事件。'],
      ['#open-palert-btn', '设提醒，或今天就看到这里', '核对股票代码，再选提醒方向和价格。保存后只发提醒，不占资金。想写观察条件，可以记明日计划。']
    ],
    brief: [
      ['#brief-traffic', '先看今日攻守红绿灯', '一眼判断今天偏暖可攻、震荡均衡还是偏冷防守，以及建议总仓位上限。'],
      ['#brief-alerts', '核对持仓与计划警报', '有待处理风险优先处理，无警报即刻确认安全。'],
      ['#brief-opps', '按本金算好手数与止损', '切换 20万/50万/100万 档位实时重算整手股数与含费止损预算。']
    ],
    screener: [
      ['[data-sc-preset="quality"]', '先选股票池，再试一个预设', '可点「高ROE低估值」筛选，也可以保留现有条件。无结果时先放宽条件。'],
      ['.rating-filter-btn:not(.active), .rating-filter-btn', '按关注的信号缩小范围', '点强势或回踩类别查看入选理由。盘口快评只做筛选，K线深评会补充历史走势。'],
      ['#screener-tbody [data-pk-toggle]:not(.primary), #screener-tbody [data-pk-toggle], .gs-candidates .gs-mobile-sort, .gs-candidates thead th', '把两只股票放在一起看', '点两行的「对比」，再点底部「开始并排 PK」。看趋势、估值和风险各有什么不同。候选不足时先清除筛选。']
    ],
    review: [
      ['#wrap-section h2', '先核对日期和市场主线', '看当天的市场温度和盘面综述。历史页只供回看，不能当作今天的新信号。'],
      ['#checkup-section [data-fill-plan], #checkup-section h2', '检查持仓和自选', '看支撑与风险。点「填入计划」可把这只股和参考价带到下一步。没有记录时可直接填代码。'],
      ['#pf-trig, #plan-section h2', '写下明天的观察条件', '确认股票、目标日和触发条件。保存计划不会下单。目标日后回这里看条件是否触及，成交另查模拟账本。']
    ],
    quant: [
      ['.quant-strategy-grid .q-card-head', '先看一套策略', '先看投资范围、持股数量和换仓条件。每个策略舱用自己的模拟资金，和手动账户分开。'],
      ['[data-qstrat-bt]', '用历史数据试跑', '下一步会打开这套策略的回测。对照基准收益和最大回撤，确认费用与区间。回测不会启动策略。'],
      ['#qbt-launch-btn', '确认后才会启动模拟舱', '先看下方回测结果。核对参数后由你点击启动。收盘信号要等开盘证据才能核对成交，随时可暂停。']
    ],
    selection: [
      ['.sl-form input[name=cash]', '先填模拟本金', '用相同预算比较四种规则。整手买不起和交易费用都会影响结果。'],
      ['.sl-form input[name=as_of]', '选一个截止日', '历史规则只用当时可用的名单。历史资料不齐时，仍可回到实时选股榜。'],
      ['.sl-form button[type=submit]', '比较收益与回撤', '先比较回撤和空闲资金，再看收益。当晚留存的记录需要等到期后再验证。']
    ],
    trade: [
      ['[data-trade-tab=manual]', '这里用的是模拟资金', '导入到这里的持仓用于演练，券商凭证请在实盘交割记账核对。'],
      ['[data-tmode=cond]', '普通委托还是条件单', '到价提醒只通知，条件单达标后可能产生模拟委托。先看可卖数量。'],
      ['#trade-ticket-form input[name=code], #tt-code, #trade-ticket-card h2', '提交前先核对', '核对股票、方向、数量与预计费用。提交后去原始委托查看状态和整单现金变化。']
    ],
    actions: [
      ['.ac-header h1', '今天需要处理什么', '看日期与范围。没有记录也可能是尚未检查。'],
      ['#ac-filter, .ac-header input', '查看依据', '打开一条行动核对来源和发生时间。标记已读不会下单。'],
      ['#ac-preferences summary, .ac-header h1', '上班族定时检查', '在上班族模式选择检查时间。想收到外部消息，还要绑定渠道并开启外发。']
    ],
    personal: [
      ['[data-trade-tab=personal]', '真实交割单单独记账', '记录你在券商完成的交易，不会改变模拟仓位。'],
      ['#pr-account', '核对账户别名', '先选要记账的账户。不同账户的流水、费用和持仓分开核算。'],
      ['#pr-import > summary', '预览后再确认', '导入前核对日期、股数、费用和疑似重复项。个人持仓检查需要另行开启。']
    ],
    personalNew: [
      ['[data-trade-tab=personal]', '先分清三本账', '这里核对你在券商完成的交易。体验手动模拟或自动策略，无需先建个人账本。'],
      ['#pr-new[open] #pr-alias, #pr-new > summary', '给账本取一个别名', '展开「新建个人账户」后只填别名，例如「长期投资」。不用填券商账号、姓名或联系方式。'],
      ['#pr-import-start', '准备好再导入', '选择实盘交割记账，建好账本后先预览脱敏凭证。今天只看教学，可以直接完成。']
    ],
    personalHistory: [
      ['#pr-as-of', '先看回看时间', '按上海时间查看当时已登记的记录。后来补登或更正的凭证不会改写这次回看。'],
      ['#pr-realized', '核对当时的已实现收益', '结合凭证流水核对已卖出的部分。回看金额可能与今天不同，请先确认登记时间。'],
      ['#pr-current', '需要修改时再返回最新', '当前为只读回看。点「完成」会留在这里。要导入或更正凭证，请自己点「返回最新」。']
    ],
    personalRetry: [
      ['#pr-account', '确认要查看的账户', '先核对账户别名。当前记录尚未读取成功。'],
      ['#pr-error', '查看读取失败的原因', '暂时读不到记录，不能据此判断账户为空或收益为零。'],
      ['#pr-retry', '重新读取', '点「重新加载」会按原来的账户和时间再查一次。结束教学不会发起请求。']
    ],
    periodic: [
      ['#pd-account', '选择真实记录', '查看个人记录需要凭证。只看模拟盘时切换上方来源。'],
      ['#pd-period', '按周或按月回看', '选截止日，将计划和实际执行放在同一期间。'],
      ['#pd-query', '找出差异', '先核对交割明细，再看买入、卖出和费用带来的差异。']
    ],
    periodicEmpty: [
      ['#periodic-empty h2', '还没有实盘凭证', '这里只汇总独立登记的券商记录。没有凭证也能复盘计划和手动模拟。'],
      ['#periodic-empty a[href="#personal"]', '准备好凭证再登记', '从个人记录建立账本，预览脱敏交割单。确认导入后再回来核对。'],
      ['#periodic-empty a[href*="source=simulation"]', '先看手动模拟盘', '这里可以直接查看模拟盘按周或按月的成交和费用。']
    ],
    periodicProof: [
      ['#pd-proof h2', '确认原始凭证版本', '核对账户别名、证券、业务时间和登记时间，确认这是你要查的那笔记录。'],
      ['#pd-proof [data-proof-amount]', '核对这笔钱的去向', '先看原始金额和净现金。成交凭证还会列出税费，下面的关联证据只说明分给了哪些计划。'],
      ['#pd-back', '回到刚才的复盘', '点「完成」会保留凭证。点「返回复盘」才回到原来的明细，筛选条件会保留。']
    ],
    simulation: [
      ['#sim-summary h2', '先看统计区间', '只汇总手动模拟账户已记录的成交。没有卖出时，没有已实现盈亏。'],
      ['#sim-summary .gs-tools', '按周或按月看', '按成交日查看买卖费用、卖出盈亏和净收付。买入未卖出时，现金减少并不代表亏损。'],
      ['#sim-summary a[href="#trade?tab=analytics"]', '再看持仓风险', '前往手动模拟盘看累计归因和当前持仓，打开时会照常刷新模拟账户。']
    ],
    analytics: [
      ['.metric-tile', '看手动模拟盘', '收益和风险只来自手动模拟账户。没有成交时不具备统计意义。'],
      ['.analytics-grid-2 h2, .metric-tile', '按范围核对', '周月总结按成交日整理原单。完整分析还可核对行业与持仓集中度。'],
      ['#ana-import-btn', '进一步看风险', '完整分析使用手动模拟账户。导入真实交割单对账，请单独选实盘交割记账。']
    ],
    settings: [
      ['#alert-settings-card h2', '先确认推送渠道', '这里设置推送渠道，未绑定时仍可查看站内行动。'],
      ['#al-channel, #alert-settings-card h2', '保护推送地址', '只填自己的群机器人地址。保存和试发是两个独立动作。'],
      ['#alert-settings-card a[href^="#actions"]', '设置检查时间', '转到今日待办，选择上班族模式的检查时间、静默期与限额。']
    ]
  };
  const links = {watch:'#watch', screener:'#screener', review:'#review', quant:'#trade?tab=quant'};
  const flows = {
    watch: ['看市场温度','读评分与点位','设提醒或记计划'],
    brief: ['看盘面红绿灯','核对持仓警报','按本金看手数'],
    screener: ['试预设筛选','按信号缩小范围','多股对比'],
    selection: ['填模拟本金','定截止日','比回撤与收益'],
    review: ['盘面综述','持仓与自选体检','制定与核验计划'],
    actions: ['找待办','看触发依据','设置定时摘要'],
    trade: ['看可用资金','选委托方式','核对成交与费用'],
    quant: ['选一套策略','回测与调参','启动独立模拟舱'],
    simulation: ['确认统计区间','核对成交与费用','再看累计归因'],
    analytics: ['看模拟表现','检查持仓风险','选择导入方式'],
    periodic: ['选个人账户','按周月筛选','核对执行差异'],
    periodicEmpty: ['确认来源','登记凭证','看模拟归因'],
    periodicProof: ['看版本','核对净现金','返回复盘'],
    personal: ['分清账本','选择账户','预览凭证'],
    personalNew: ['分清账本','填写别名','预览凭证'],
    personalHistory: ['看登记时间','核对收益','返回最新'],
    personalRetry: ['确认账户','查看原因','重新读取'],
    settings: ['确认渠道','配置通知','安排检查时间']
  };
  const terms = {
    oco: ['OCO 双边止盈止损', '给同一笔可卖股票同时挂止盈和止损两个退出条件。哪一边先触达并提交模拟委托，另一边就会自动撤销。'],
    t1: ['T+1 锁仓', '模拟盘按真实 A 股规则：当天买入的股票，下一个交易日才能卖出；可卖数量以账户里的「可卖股数」为准。'],
    score: ['盘口快评 / K线深评', '「盘口快评」用当前实时盘口与财务数据快速打分；开启「K线深评」或点进个股页、今日简报、盘后复盘时，会补算近 160 日 K 线趋势与真实波幅止损，分数和止损价会更贴近走势。'],
    evidence: ['两类历史记录', '「当晚存档」保留了当时看到的排名，可用来核对真实表现；「事后补算」仅作历史对照，不能当作当晚已经选中。'],
    alpha: ['同业阿尔法分级', '把股票放回所属行业里比性价比、盈利质量与资金动量：Alpha A 代表同业前 20% 优选，B 为前 50%，C/D 表示在同业中相对偏弱。'],
    rsrs: ['市场趋势择时 (RSRS)', '衡量大盘支撑与压力强弱的趋势温度计：数值偏高（如 > +0.7）表示大盘处于顺风上涨区间；偏低时策略会自动降仓防守。'],
    sharpe: ['夏普比率（收益性价比）', '每承担 1 份波动换来的超额收益。通常大于 1.0 说明赚钱过程更平稳，数值越高越“拿得住”。']
  };
  function term(key) {
    return `<button type="button" class="term-help" data-term="${escapeHtml(key)}" aria-label="解释${escapeHtml(terms[key][0])}" aria-expanded="false">?</button>`;
  }
  function identify(route, params) {
    if (route === 'screener' && params.get('view') === 'selection') return 'selection';
    if (route === 'periodic' && params.get('source') === 'simulation') return 'simulation';
    if (route === 'trade') return resolveTradeTab(params) === 'manual' ? 'trade' : resolveTradeTab(params);
    return route;
  }
  const parent = view => ({actions:'review',periodic:'review',simulation:'review',analytics:'trade',personal:'trade',quant:'trade',selection:'screener'})[view] || view;
  function tabs(view) {
    if (view === 'brief') {
      const items = [['brief','#brief','⚡ 3 分钟今日简报'],['watch','#watch','盯盘 · 看股'],['screener','#screener','选股雷达'],['review','#review','复盘 · 计划']];
      return `<nav aria-label="本栏功能" class="work-tabs">${items.map(([key,href,name]) =>
        `<a href="${escapeHtml(href)}"${key === 'brief' ? ' aria-current="page"' : ''}>${escapeHtml(name)}</a>`).join('')}</nav>`;
    }
    const root = parent(view);
    const group = root === 'review' ? [['review','#review','盘后 3 步复盘'],['actions','#actions','今日待办'],['periodic','#periodic?source=simulation','周月总结']]
      : root === 'screener' ? [['screener','#screener','实时选股榜'],['selection','#screener?view=selection','选股实验室 · 多规则回测']] : [];
    const summary = ['simulation','periodic'].includes(view);
    const row = (items, label, active) => `<nav aria-label="${escapeHtml(label)}" class="work-tabs">${items.map(([key,href,name]) =>
      `<a href="${escapeHtml(href)}"${key === active ? ' aria-current="page"' : ''}>${escapeHtml(name)}</a>`).join('')}</nav>`;
    return (group.length ? row(group,'本栏功能',summary ? 'periodic' : view) : '') +
      (summary ? row([['simulation','#periodic?source=simulation','模拟盘归因'],['periodic','#periodic?source=personal','实盘凭证复盘']],'复盘数据来源',view) : '');
  }
  let current, waiting, running, bubble, ring, tipButton, popup, frame;
  let tipPinned = false;
  let paintedHtml = '';
  function paint(view) {
    current = view;
    const host = byId('workspace-tools');
    const next = tabs(view) + Onboarding.tip(view);
    if (!host.childElementCount || paintedHtml !== next) {
      host.innerHTML = next;
      paintedHtml = next;
    }
    if (waiting && waiting.view !== view) waiting = null;
  }
  function ready() {
    if (waiting?.view !== current) return;
    const {step} = waiting;
    waiting = null;
    start(current, step);
  }
  function advanceFilter(step) {
    if (running?.view === 'screener' && running.index === step-1) waiting = {view:'screener',step};
  }
  // 同一路由内可切换到只读凭证。只换教学内容，保留本页的折叠偏好和返回焦点。
  function lessonKey(view) {
    if (view === 'personal') {
      if (byId('pr-current')) return 'personalHistory';
      if (byId('pr-retry')) return 'personalRetry';
      if (!byId('pr-account')) return 'personalNew';
    }
    if (view === 'periodic') {
      if (byId('pd-proof')?.hidden === false) return 'periodicProof';
      if (byId('periodic-empty')) return 'periodicEmpty';
    }
    return view;
  }
  function pathItems(view) {
    return flows[lessonKey(view)].map((t,i)=>`<span><b>${i+1}</b>${escapeHtml(t)}</span>`).join('') +
      `<button type="button" data-mute="${escapeHtml(view)}" aria-label="收起本页玩法">×</button>`;
  }
  function refreshPath() {
    const path = byId('workspace-tools').querySelector('.lesson-path');
    if (!path) return;
    stop(false);
    paintedHtml = '';
    path.innerHTML = pathItems(current);
  }
  function how(view, folded) {
    return `<div class="lesson-bar" data-lesson="${escapeHtml(view)}">
      <button class="lesson-handle" type="button" title="30 秒看懂本页" aria-expanded="${!folded}">📖 本页怎么用</button>
      <div class="lesson-path" ${folded ? 'hidden' : ''} data-tip="${escapeHtml(view)}">${pathItems(view)}</div>
      <button class="lesson-replay" type="button" data-tour="${escapeHtml(view)}">▶ 跟着走一遍</button></div>`;
  }
  function showTerm(button, pinned = false) {
    const entry = button && terms[button.dataset.term];
    if (!entry) return;
    if (tipButton === button && popup?.isConnected) {
      if (pinned) tipPinned = true;
      return;
    }
    hideTerm();
    tipButton = button;
    tipPinned = Boolean(pinned);
    popup = document.createElement('aside');
    popup.className = 'term-popup';
    popup.id = 'term-explanation';
    popup.role = 'tooltip';
    popup.textContent = entry[1];
    button.setAttribute('aria-expanded','true');
    button.setAttribute('aria-describedby',popup.id);
    document.body.append(popup);
    const r = button.getBoundingClientRect();
    popup.style.left = Math.min(innerWidth-popup.offsetWidth-10, Math.max(10,r.left-70))+'px';
    popup.style.top = (r.bottom+popup.offsetHeight+72 < innerHeight ? r.bottom+8 : Math.max(8,r.top-popup.offsetHeight-8))+'px';
  }
  function hideTerm() {
    tipPinned = false;
    if (!tipButton) return;
    tipButton.setAttribute('aria-expanded','false');
    tipButton.removeAttribute('aria-describedby');
    popup?.remove();
    popup = null;
    tipButton = null;
  }

  function stop(restore = true) {
    hideTerm();
    if (!running) return;
    const {origin, observer} = running;
    observer.disconnect();
    running.target?.removeAttribute("data-tour-focus");
    cancelAnimationFrame(frame);
    running = null;
    bubble.remove();
    ring.remove();
    if (restore) {
      const modal = getTopOpenModal();
      const focus = modal ? modal.querySelector('button:not(:disabled)')
        : origin?.isConnected && origin !== document.body && origin.getClientRects().length ? origin : byId('guide-toggle');
      focus?.focus({preventScroll:true});
    }
  }
  function start(view, step = 0) {
    const loading = '请等页面载入后再开始教学';
    if (hasOpenModal() || byId('screen').getAttribute('aria-busy') === 'true' ||
        (view === 'personal' && document.querySelector('#pr-body > [role=status]'))) {
      showToast(loading);
      return;
    }
    const toast = byId('toast');
    if (toast?.textContent === loading) toast.hidden = true;
    stop(false);
    ring = document.createElement('div');
    ring.className = 'lesson-ring';
    ring.setAttribute('aria-hidden','true');
    bubble = document.createElement('aside');
    bubble.className = 'lesson-coach';
    bubble.setAttribute('role','dialog');
    bubble.setAttribute('aria-labelledby','lesson-title');
    bubble.setAttribute('aria-describedby','lesson-body');
    bubble.tabIndex = -1;
    const observer = new ResizeObserver(schedule);
    running = {view, index:0, origin:document.activeElement, observer};
    document.body.append(ring,bubble);
    observer.observe(bubble);
    observer.observe(byId('screen'));
    move(step);
  }
  function find(targets) {
    for (const selector of targets.split(', ')) {
      for (const el of document.querySelectorAll(selector)) {
        if (el.getClientRects().length) return el;
      }
    }
    return null;
  }
  function move(index) {
    const {view} = running;
    if (view === 'screener' && index === 0 && byId('sc-adv-form')?.hidden) byId('sc-toggle-adv').click();
    if (view === 'quant' && index === 2 && !hasOpenModal()) {
      find('[data-qstrat-bt]')?.click();
    }
    if (view === 'quant' && index < 2 && !byId('quant-bt-modal').hidden) closeQuantBacktestModal();
    const key = lessonKey(view);
    const steps = lessons[key];
    let [selectors,title,words] = steps[index];
    if (view === 'screener' && index === 2 && byId('sc-pk-open')?.getClientRects().length && !byId('sc-pk-open').disabled) {
      selectors = '#sc-pk-open';
      title = '现在可以并排对比';
      words = '点「开始并排 PK」查看你选的股票。要是评分依据不同，请先看趋势、估值和风险各项。';
    }
    if (view === 'review' && byId('review-date-picker')?.parentElement.querySelector('a[href="#review"]') && index === 2) {
      selectors = '#review-date-picker + a';
      title = '回到最新日再记计划';
      words = '你在看历史记录。回到最新交易日，核对股票、目标日和触发条件。';
    }
    const target = find(selectors);
    if (!target) {
      stop();
      showToast('当前数据下此步骤不可用。请检查页面状态后重试。');
      return;
    }
    running.target?.removeAttribute("data-tour-focus");
    target.dataset.tourFocus = view;
    running.index = index;
    running.target = target;
    const modal = target.closest('.v2-modal');
    if (modal) running.observer.observe(modal);
    bubble.dataset.step = String(index+1);
    bubble.dataset.lesson = view;
    bubble.innerHTML = `<div class="coach-meta"><span>${index+1} / ${steps.length}　${escapeHtml(flows[key][view === 'watch' && index > 1 ? index-1 : index])}</span>
      <button type="button" data-skip>跳过</button></div>
      <h2 id="lesson-title">${escapeHtml(title)}</h2><p id="lesson-body">${escapeHtml(words)}</p>
      <div class="coach-controls"><button type="button" class="v2-btn sm" data-prev ${index ? '' : 'disabled'}>上一步</button>
      ${view === 'watch' && index === 3 ? '<button type="button" class="v2-btn sm" data-alert>设置提醒</button>' : ''}
      <button type="button" class="v2-btn sm primary" data-next>${index+1 === steps.length ? '完成' : view==='quant' && index===1 ? '下一步 · 回测' : '下一步'}</button></div>`;
    bubble.querySelector('[data-skip]').onclick = () => stop();
    bubble.querySelector('[data-prev]').onclick = () => move(index-1);
    bubble.querySelector('[data-next]').onclick = () => index+1 === steps.length ? stop() : move(index+1);
    const alert = bubble.querySelector('[data-alert]');
    if (alert) alert.onclick = () => { stop(false); target.focus({preventScroll:true}); target.click(); };
    target.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'});
    bubble.focus({preventScroll:true});
    place(true);
  }
  function schedule() {
    if (!running) return;
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => place(false));
  }
  function place(recenter) {
    if (!running) return;
    const {target} = running;
    if (!target.isConnected || !target.getClientRects().length) return stop(false);
    const modal = target.closest('.v2-modal');
    const header = document.querySelector('.v2-header');
    const nav = document.querySelector('.v2-nav');
    const dock = getComputedStyle(nav).position === 'fixed' ? nav.getBoundingClientRect().top : innerHeight;
    const top = modal ? 10 : header.getBoundingClientRect().bottom+10;
    const bottom = (modal ? innerHeight : dock)-10;
    const h = bubble.offsetHeight, w = bubble.offsetWidth;
    let r = target.getBoundingClientRect();
    const right = innerWidth-r.right > w+24;
    const left = r.left > w+24;
    const side = (left || right) && r.height+h+36 > bottom-top;
    if (recenter && !side && r.bottom+h+16>bottom && r.top-h-16<top) {
      const scroll = modal || window;
      scroll.scrollBy({top:r.top-top-3,behavior:'instant'});
      r = target.getBoundingClientRect();
    }
    // 页面滚动或软键盘改变可用空间时，卡片与高亮保持分离。
    const roomAbove = r.top-top, roomBelow = bottom-r.bottom;
    const below = roomAbove < h+14 ? roomBelow >= roomAbove : !modal && roomBelow >= h+14;
    const x = side ? (right ? r.right+14 : r.left-w-14) : Math.min(innerWidth-w-10,Math.max(10,(r.left+r.right-w)/2));
    const y = Math.min(Math.max(top,bottom-h), Math.max(top,side ? r.top : below ? r.bottom+14 : r.top-h-14));
    const l = Math.max(4,r.left-4), t = Math.max(top-4,r.top-4,side || below ? 0 : y+h+7);
    const b = Math.min(bottom+4,r.bottom+4,side || !below ? innerHeight : y-7);
    Object.assign(bubble.style,{left:x+'px',top:y+'px'});
    ring.hidden = b <= t;
    Object.assign(ring.style,{left:l+'px',top:t+'px',width:Math.max(0,Math.min(innerWidth-4,r.right+4)-l)+'px',height:Math.max(0,b-t)+'px'});
  }
  function init() {
    document.addEventListener('click', ev => {
      if (ev.isTrusted && running && !bubble.contains(ev.target) && !ev.target.closest('[data-tour-focus], [data-sc-preset], [data-rating]')) stop(false);
    }, true);
    document.addEventListener('click', ev => {
      const termBtn = ev.target.closest('[data-term]');
      if (termBtn) {
        // 即使鼠标移入时 pointerover 已预览展开，首次点击仍固定气泡；再次点击同一已固定按钮才收起。
        if (termBtn === tipButton && tipPinned) hideTerm();
        else showTerm(termBtn, true);
      } else if (!popup?.contains(ev.target)) {
        hideTerm();
      }
      if (ev.isTrusted && running?.target.contains(ev.target)) {
        if (ev.target.closest('[data-qstrat-bt], [data-fill-plan], [data-pk-toggle]')) move(2);
        else if (ev.target.closest('#qbt-launch-btn')) stop(false);
      }
      const btn = ev.target.closest('[data-tour]');
      if (!btn) return;
      const view = btn.dataset.tour;
      closeGuideModal();
      if (view === current) start(view);
      else if (links[view]) {
        waiting = {view,step:0};
        location.hash = links[view];
      }
    });
    document.addEventListener('pointerover', ev => {
      const button = ev.target.closest('[data-term]');
      if (ev.pointerType === 'mouse' && !tipPinned && button && button !== tipButton) showTerm(button, false);
    });
    document.addEventListener('pointerout', ev => {
      if (ev.pointerType === 'mouse' && !tipPinned && tipButton?.contains(ev.target) && !tipButton.contains(ev.relatedTarget)) hideTerm();
    });
    document.addEventListener('keydown', ev => {
      if (ev.isComposing || ev.keyCode === 229) return;
      if (ev.key === 'Escape' && (tipButton || running)) {
        ev.preventDefault();
        ev.stopPropagation();
        if (tipButton) hideTerm();
        else stop();
      } else if (running && ev.key === 'Tab' && bubble.contains(ev.target)) {
        ev.stopPropagation();
        const buttons = bubble.querySelectorAll('button:not(:disabled)');
        if (ev.shiftKey && (ev.target === buttons[0] || ev.target === bubble)) {
          ev.preventDefault(); buttons[buttons.length-1].focus();
        } else if (!ev.shiftKey && ev.target === buttons[buttons.length-1]) {
          ev.preventDefault(); buttons[0].focus();
        }
      }
    },true);
    window.addEventListener('resize', () => { hideTerm(); place(true); });
    window.addEventListener('scroll', () => { hideTerm(); schedule(); },true);
  }
  return {init,identify,parent,paint,ready,advanceFilter,how,refreshPath,term,stop,active:()=>Boolean(running)};
})();
