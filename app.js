(() => {
  'use strict';
  const paths = {
    discover: '<path d="m3 16 6-7 4 4 7-9m-5 0h5v5"/><path d="M3 21h18"/>',
    watch: '<path d="M6 4h12v17l-6-4-6 4z"/>',
    lab: '<path d="M9 3h6m-5 0v7L4 19a1.3 1.3 0 0 0 1.1 2h13.8a1.3 1.3 0 0 0 1.1-2l-6-9V3M8 15h8"/>',
    paper: '<rect x="3" y="6" width="18" height="14" rx="3"/><path d="M4 7V5l13-3v4m4 6h-5v4h5"/>',
    data: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v13c0 4 16 4 16 0V5M4 11c0 4 16 4 16 0"/>',
    search: '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',
    agent: '<path d="m12 2 2.4 6.6L21 11l-6.6 2.4L12 20l-2.4-6.6L3 11l6.6-2.4zM19 16l.9 2.1L22 19l-2.1.9L19 22l-.9-2.1L16 19l2.1-.9z"/>',
    down: '<path d="m6 9 6 6 6-6"/>', calendar: '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v5m10-5v5M3 11h18"/>',
    bars: '<path d="M4 20V10m5 10V5m6 15V9m5 11V3"/>', arrow: '<path d="M4 12h15m-6-6 6 6-6 6"/>',
    risk: '<path d="M12 3 3 7v5c0 4 4 7 9 10 5-3 9-6 9-10V7z"/><path d="M12 8v5m0 3v.5"/>',
    doc: '<path d="M5 3h10l4 4v14H5zM15 3v5h4M8 12h8m-8 4h6"/>', close: '<path d="m6 6 12 12M18 6 6 18"/>', check: '<path d="m4 12 5 5 11-11"/>',
  };
  const icoCache = Object.fromEntries(
    Object.entries(paths).map(([k, v]) => [
      k,
      '<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + v + '</svg>',
    ])
  );
  const ico = name => icoCache[name];
  const _WEEKDAY_FMT = new Intl.DateTimeFormat('zh-CN', { weekday: 'long', timeZone: 'UTC' });
  const _STORAGE_ERRS = new Set(['SecurityError', 'QuotaExceededError', 'NotAllowedError']);
  const storageError = e => e instanceof DOMException && _STORAGE_ERRS.has(e.name);
  let storageAvailable = true;
  try { localStorage.getItem('guanshi.access'); } catch (e) { if (!storageError(e)) throw e; storageAvailable = false; }
  const dayNow = () => storageAvailable ? Paper.getDay() : Quant.start;
  const storageHelp = '本浏览器限制了本地保存。请允许此站点保存数据，或从 localhost 打开原型。';
  const pages = {
    discover: ['机会发现', '按持有期限筛选候选，核对信号与走势。'],
    watch: ['自选与复盘', '看当时为什么关注，等观察期结束，再回来核对结果。'],
    lab: ['量化实验室', '用同一段历史比较模型、简单规则和平均水平，看看收益和代价。'],
    paper: ['模拟账户', '用 10 万元虚拟资金提交委托，逐日核对成交与盈亏。'],
    data: ['数据与模型', '查看每个判断用到哪些数据，或把同一份数据带去 Colab。'],
  };
  const labels = { short: '短期', medium: '中期', long: '长期' };
  const stockById = new Map(Quant.stocks.map(s => [s.id, s]));
  const stockSearchIndex = new Map(
    Quant.stocks.map(s => [s.id, (s.name + '\0' + s.id + '\0' + s.sector).toLowerCase()])
  );
  const byId = id => stockById.get(id);
  const signed = (n, d = 2) => (n > 0 ? '+' : '') + (n * 100).toFixed(d) + '%';
  const _STANCE_CLS = { 考虑买入: 'buy', 继续等: 'wait', 放弃本次: 'skiptag' };
  const pill = stance => '<span class="state-tag ' + (_STANCE_CLS[stance] || 'wait') + '">' + stance + '</span>';
  const el = id => document.getElementById(id);
  const _trendScratch = new Float64Array(20);

  let page = 'discover', horizon = 'medium', method = 'model', selected, span = 60, detail = 'proof', toastTimer;
  function toast(message) { clearTimeout(toastTimer); el('toast').textContent = message; el('toast').classList.add('show'); toastTimer = setTimeout(() => el('toast').classList.remove('show'), 3500); }
  function navigate(target) { if (!pages[target]) return; if (location.hash === '#' + target) { refresh(); return; } location.hash = target; }
  function openStock(id, h, m) { if (!byId(id)) return; if (labels[h] && h !== horizon) { horizon = h; span = { short: 20, medium: 60, long: 250 }[h]; } if (m === 'model' || m === 'rule') method = m; selected = id; navigate('discover'); }
  function ctx() { return { page, id: selected, horizon, method, storageAvailable, day: dayNow(), refresh, toast, navigate, openStock, openAssistant: (id, q) => Research.open(ctx(), id || selected, q) }; }
  function nav() {
    const shortNames = { discover: '发现', watch: '自选', lab: '回测', paper: '账户', data: '数据' };
    el('railnav').innerHTML = Object.entries(pages).map(([id, [name]]) => '<a class="navitem ' + (page === id ? 'active' : '') + '" href="#' + id + '" aria-label="' + name + '" ' + (page === id ? 'aria-current="page"' : '') + '>' + ico(id) + '<span class="full-nav">' + name + '</span><span class="short-nav">' + shortNames[id] + '</span></a>').join('');
    document.title = pages[page][0] + ' · 观市';
  }
  function brief(out, c) {
    if (!storageAvailable) return;
    const changes = Watch.dailyChanges(c.day);
    const held = Object.entries(Paper.positions());
    if (!changes.length && !held.length) return;
    const section = document.createElement('section'); section.className = 'panel daily-brief';
    const txt = changes.length ? '有 ' + changes.length + ' 条自选已改判或到期，可以复盘。' : '自选里暂时没有改判或到期的记录。';
    section.innerHTML = `<div class="section-title"><h2>我的盘后提醒</h2><span class="small">${Quant.dates[c.day]}</span></div><p>${txt}</p><div class="brief-list"></div>`;
    const list = section.querySelector('.brief-list');
    for (const change of changes) {
      const b = document.createElement('button'); b.className = 'btn';
      const verdict = change.before === change.after ? '仍为「' + change.after + '」' : '加入时「' + change.before + '」，当前「' + change.after + '」';
      b.textContent = byId(change.id).name + ' · ' + labels[change.horizon] + ' · ' + (change.method === 'model' ? '模型' : '规则') + ' · ' + verdict + (change.due ? ' · 已到期' : '');
      b.onclick = () => { Watch.focusRecord(change.id, change.horizon, change.method); navigate('watch'); }; list.append(b);
    }
    if (held.length) for (const position of Paper.holdingSignals()) {
      if (position.before === position.after && position.daysLeft > 0) continue;
      const b = document.createElement('button'); b.className = 'btn';
      const phase = position.daysLeft <= 0 ? '已到观察期末' : '还剩 ' + position.daysLeft + ' 日';
      b.textContent = '持仓 ' + byId(position.id).name + ' · ' + labels[position.horizon] + ' · ' + (position.method === 'rule' ? '规则' : '模型') + ' · ' + phase + ' · 买入时「' + position.before + '」，目前「' + position.after + '」';
      b.onclick = () => openStock(position.id, position.horizon, position.method); list.append(b);
    }
    if (held.length) { const b = document.createElement('button'); b.className = 'btn linkish'; b.textContent = '查看 ' + held.length + ' 只模拟持仓和盈亏 →'; b.onclick = () => navigate('paper'); list.append(b); }
    out.querySelector('.horizonbar').before(section);
  }
  function explainFactors(out, rec, c) {
    const box = out.querySelector('.evidence-list');
    const alternateMethod = method === 'model' ? 'rule' : 'model';
    const alternate = Quant.rank(horizon, c.day, alternateMethod).find(r => r.id === selected);
    if (alternate.stance !== rec.stance) {
      const line = document.createElement('div'); line.className = 'evidence-line contrast-note';
      line.innerHTML = ico('risk') + '<div><h3>两种方法意见不同</h3><p>' + (alternateMethod === 'rule' ? '透明规则' : '预测模型') + '给出「' + alternate.stance + '」。' + alternate.reason + '</p></div>'; box.append(line);
    }
    if (!rec.attribution) return;
    const detailEl = document.createElement('details'); detailEl.className = 'factor-note';
    const fmt = n => (n > 0 ? '+' : '') + n.toFixed(2);
    const a = rec.attribution;
    detailEl.innerHTML = '<summary>展开模型计算与判断门槛</summary><p>' + rec.thresholdNote + '</p><dl>' + a.terms.map(t => '<div><dt>' + t.label + '</dt><dd>' + fmt(t.contributionPp) + ' 个百分点</dd></div>').join('') + '<div><dt>模型起始值</dt><dd>' + fmt(a.interceptPp) + ' 个百分点</dd></div><div><dt>合计预估相对收益</dt><dd>' + fmt(a.totalPp) + '%</dd></div></dl><p>每项数字是它在这次计算里拉高或拉低预测的幅度。显示值经四舍五入。模型从虚构样本学到的关系可能与财务直觉冲突。</p>'; box.append(detailEl);
  }
  function trendline(id, day) {
    let min = Infinity, max = -Infinity;
    const base = day - 19;
    for (let i = 0; i < 20; i++) {
      const c = Quant.bar(id, base + i).close;
      _trendScratch[i] = c;
      if (c < min) min = c;
      if (c > max) max = c;
    }
    const range = max - min;
    const pts = Array(20);
    for (let i = 0; i < 20; i++) {
      pts[i] = (2 + i * 70 / 19).toFixed(1) + ',' + (range ? 23 - (_trendScratch[i] - min) * 18 / range : 14).toFixed(1);
    }
    return '<svg class="microtrend" viewBox="0 0 74 28" aria-hidden="true"><polyline points="' + pts.join(' ') + '" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }
  function sampleBreadth(day) {
    let up = 0, down = 0;
    for (const stock of Quant.stocks) {
      const move = Quant.bar(stock.id, day).close - Quant.bar(stock.id, day - 1).close;
      if (move > 0) up++; else if (move < 0) down++;
    }
    const total = Quant.stocks.length, flat = total - up - down;
    return `<div class="breadth"><span class="breadth-title">样本涨跌 <strong>${total} 只</strong></span><div><div class="breadth-scale" aria-hidden="true"><i style="flex:${up}"></i><i style="flex:${flat}"></i><i style="flex:${down}"></i></div><div class="breadth-key"><span>涨 ${up}</span><span>平 ${flat}</span><span>跌 ${down}</span></div></div></div>`;
  }
  function renderDiscover(out, c) {
    const ranked = Quant.rank(horizon, c.day, method);
    let rankPos = -1;
    for (let i = 0; i < ranked.length; i++) {
      if (ranked[i].id === selected) { rankPos = i; break; }
    }
    if (rankPos === -1) throw new RangeError('当前日期缺少所选股票的候选排名: ' + selected);
    const rec = ranked[rankPos];
    const stock = byId(selected);
    const bar = Quant.bar(selected, c.day), prior = Quant.bar(selected, c.day - 1);
    const dayChange = bar.close / prior.close - 1;
    const raw = rec.metrics, report = raw.report;
    const rankIndex = rankPos + 1;
    const days = Quant.horizons[horizon];
    const basis = method === 'model' ? '模型' : '规则';
    const opinion = rec.value === null ? '当前训练样本不足，暂无预估' : method === 'model'
      ? `预计 ${days} 日${rec.expected >= 0 ? '跑赢' : '跑输'}样本 ${Math.abs(rec.expected * 100).toFixed(2)} 个百分点`
      : `按${{ short: '量价', medium: '趋势', long: '基本面' }[horizon]}规则，在 ${ranked.length} 只样本中排第 ${rankIndex}`;
    let evidence;
    if (horizon === 'short') evidence = '近 5 日累计涨跌 ' + signed(raw.shortMomentum) + '，近期相对成交量 ' + raw.volumeRatio.toFixed(2) + ' 倍。';
    else if (horizon === 'medium') evidence = '近 ' + days + ' 日涨跌 ' + signed(raw.momentum) + '，同期相对样本平均 ' + signed(raw.relativeMomentum) + '。';
    else evidence = report ? '营收同比 ' + signed(report.growth, 1) + '，经营现金流为净利润的 ' + report.cashConversion.toFixed(2) + ' 倍，资产负债率 ' + signed(report.debtRatio, 1).replace('+', '') + '。披露日 ' + report.reported + '。近一季度相对样本平均 ' + signed(raw.relativeMomentum) + '。' : '截至当前模拟日还没有财务披露。';
    const watched = storageAvailable && Watch.has(selected, horizon, method);
    let buyCount = 0;
    for (let i = 0; i < ranked.length; i++) if (ranked[i].stance === '考虑买入') buyCount++;
    out.innerHTML = `<div class="horizonbar"><div class="filter-group"><span class="filter-label">持有期限</span><div class="seg" aria-label="推荐观察期">${Object.entries(labels).map(([key, name]) => `<button type="button" data-h="${key}" aria-pressed="${key === horizon}" class="${key === horizon ? 'active' : ''}">${name}<small>${Quant.horizons[key]}日</small></button>`).join('')}</div></div><label class="research-method">选股依据<select id="method"><option value="model">预测模型</option><option value="rule">透明规则</option></select></label></div>
    <div class="discover-grid" data-detail="${detail}">
      <section class="focus-panel" aria-label="个股行情与判断">
        <div class="focus-top">
          <div class="stock-head">
            <div><button type="button" class="company-select" data-all aria-label="${stock.name}，切换研究股票"><strong class="company-name">${stock.name}</strong>${ico('down')}</button>
            <div class="stock-meta"><b>${stock.id}</b><span>${stock.sector}</span><span>${labels[horizon]}第 ${rankIndex} 名</span></div></div>
            <div class="quote-block"><div class="quoteline"><span class="quote">${bar.close.toFixed(2)}</span><span class="units">元</span></div><span class="change ${dayChange >= 0 ? 'rising' : 'falling'}">${signed(dayChange)}<small> 今日</small></span></div>
          </div>
          <div class="signal-line">${pill(rec.stance)}<span>${opinion}</span></div>
          <button type="button" class="signal-risk" data-proof aria-label="查看完整判断依据与改判条件"><span>改判条件</span><span>${rec.invalid.split('。')[0]}。</span>${ico('arrow')}</button>
          <div class="chart-tools"><div class="legend"><span><i></i>个股历史涨跌</span><span><i class="base"></i>样本平均</span></div><div class="mini-seg" aria-label="图表区间">${[20, 60, 120, 250].map(n => `<button type="button" data-span="${n}" aria-pressed="${span === n}" class="${span === n ? 'active' : ''}">${n}日</button>`).join('')}</div></div>
        </div>
        <div class="chart-wrap" id="price-chart"></div>
        <div class="focus-actions"><div class="actrow"><button type="button" class="btn primary" data-watch>${ico(watched ? 'check' : 'watch')}${watched ? '已加入自选' : '加入自选'}</button><button type="button" class="btn" data-order>模拟委托</button></div><button type="button" class="btn linkish" data-ask>${ico('agent')} 问助手</button></div>
      </section>
      <div class="detail-switch" role="group" aria-label="个股与候选详情">${[['proof', '判断依据'], ['rank', '候选榜'], ['periods', '各期限判断']].map(([key, name]) => `<button type="button" data-detail-view="${key}" aria-pressed="${key === detail}">${name}</button>`).join('')}</div>
      <section class="panel rank-panel"><header class="section-title"><h2>${labels[horizon]}候选榜</h2><button type="button" class="text-btn" data-all>全部 ${ranked.length} 只 ${ico('arrow')}</button></header>
        <div class="rank-columns" aria-hidden="true"><span>排名 / 股票</span><span>近20日走势</span><span>${method === 'model' ? '预估相对收益' : '规则指标'}</span></div>
        <div class="ranklist">${ranked.slice(0, 5).map((r, i) => { const s = byId(r.id); return `<button type="button" data-stock="${r.id}" aria-pressed="${r.id === selected}" class="rankrow ${r.id === selected ? 'selected' : ''}"><span class="rankno">${String(i + 1).padStart(2, '0')}</span><span class="rank-name"><strong>${s.name}</strong><small>${s.id}</small></span>${trendline(s.id, c.day)}<span class="rank-tail"><strong class="rank-score">${r.value === null ? '暂无' : method === 'model' ? signed(r.expected) : r.value.toFixed(3)}</strong><small class="rank-stance">${r.stance}</small></span></button>`; }).join('')}</div>
        <footer>本期 ${buyCount} 只符合「考虑买入」条件</footer>
      </section>
      <section class="panel research-block proof-panel" aria-labelledby="proof-title"><header class="section-title"><h2 id="proof-title" tabindex="-1">判断依据</h2><span class="small">${stock.name} · ${labels[horizon]}</span></header><div class="evidence-list">${[['doc', '已知数据', evidence], ['discover', basis + '判断', rec.reason], ['risk', '改判条件', rec.invalid]].map(([i, h, t]) => `<div class="evidence-line">${ico(i)}<div><h3>${h}</h3><p>${t}</p></div></div>`).join('')}</div></section>
      <section class="panel research-block periods-panel"><header class="section-title"><h2>各期限判断</h2><span class="small">${stock.name}</span></header><div class="period-check">${Object.entries(labels).map(([key, label]) => { const a = Quant.rank(key, c.day, method).find(r => r.id === selected); return `<button type="button" data-keep-h="${key}" aria-pressed="${key === horizon}"><span>${label}<small>${Quant.horizons[key]} 个交易日</small></span>${pill(a.stance)}</button>`; }).join('')}</div><button type="button" class="text-btn period-lab" data-lab>用${labels[horizon]}策略做回测 ${ico('arrow')}</button></section>
    </div>
    <details class="help-details"><summary>排名与收益怎么算？</summary><p>模型估算相对同一观察期内可比较股票的平均表现，跑赢样本时也可能亏损。透明规则按该期限的综合指标排序。走势图显示的是已发生的涨跌，样本线是每天对 12 只股票等权计算。全部行情与财务数据均为虚构。</p></details>`;
    el('method').value = method;
    el('method').onchange = e => { method = e.target.value; refresh(); el('method').focus(); };
    brief(out, c);
    explainFactors(out, rec, c);
    PriceChart.draw(el('price-chart'), selected, c.day, span);
    out.onclick = e => {
      const b = e.target.closest('button'); if (!b) return;
      const a = b.dataset;
      if (a.h) { horizon = a.h; span = { short: 20, medium: 60, long: 250 }[horizon]; selected = Quant.rank(horizon, c.day, method)[0].id; refresh(); el('view').querySelector('[data-h="' + horizon + '"]').focus({ preventScroll: true }); }
      else if (a.keepH) { horizon = a.keepH; span = { short: 20, medium: 60, long: 250 }[horizon]; refresh(); el('view').querySelector('[data-keep-h="' + horizon + '"]').focus({ preventScroll: true }); }
      else if (a.stock) {
        selected = a.stock; refresh();
        if (matchMedia('(max-width:650px)').matches) {
          el('view').querySelector('.company-select').focus({ preventScroll: true });
          el('view').querySelector('.focus-panel').scrollIntoView({ block: 'start' });
        } else el('view').querySelector('[data-stock="' + selected + '"]').focus({ preventScroll: true });
      }
      else if (a.span) { span = Number(a.span); PriceChart.draw(el('price-chart'), selected, c.day, span); for (const btn of out.querySelectorAll('[data-span]')) { const active = Number(btn.dataset.span) === span; btn.classList.toggle('active', active); btn.setAttribute('aria-pressed', String(active)); } }
      else if ('watch' in a) { if (!storageAvailable) { toast(storageHelp); return; } let added; try { added = Watch.toggle(selected, horizon, method, c.day); } catch (err) { if (!storageError(err)) throw err; toast(storageHelp); return; } refresh(); el('view').querySelector('[data-watch]').focus({ preventScroll: true }); toast(added ? '已加入自选，可在「自选与复盘」核对后续表现。' : '已从此周期的自选移除。'); }
      else if ('proof' in a || a.detailView) {
        detail = a.detailView || 'proof';
        out.querySelector('.discover-grid').dataset.detail = detail;
        for (const tab of out.querySelectorAll('[data-detail-view]')) tab.setAttribute('aria-pressed', String(tab.dataset.detailView === detail));
        if ('proof' in a) { el('proof-title').focus({ preventScroll: true }); out.querySelector('.proof-panel').scrollIntoView({ block: 'start' }); }
      }
      else if ('order' in a) { if (storageAvailable) Paper.openOrder(selected, ctx()); else toast(storageHelp); }
      else if ('ask' in a) Research.open(ctx(), selected);
      else if ('all' in a) searchStocks(true);
      else if ('lab' in a) { Lab.setPreset(horizon, 3, method); navigate('lab'); }
    };
  }
  function searchStocks(showRank = false) {
    const origin = document.activeElement, c = ctx(), ranked = Quant.rank(horizon, c.day, method);
    const dialog = document.createElement('dialog'); dialog.className = 'modal'; dialog.setAttribute('aria-labelledby', 'search-title');
    dialog.innerHTML = '<header><h2 id="search-title">' + (showRank ? labels[horizon] + '全部候选' : '查找股票') + '</h2><button class="icon-btn" aria-label="关闭搜索">' + ico('close') + '</button></header><input class="query" type="search" placeholder="输入股票名、模拟代码或行业" aria-label="查找股票"><div class="search-results"></div>';
    el('overlay').append(dialog); const input = dialog.querySelector('input'), list = dialog.querySelector('.search-results');
    function matches() {
      const value = input.value.trim().toLowerCase();
      const rows = [];
      for (let i = 0; i < ranked.length; i++) {
        const r = ranked[i];
        if (!value || stockSearchIndex.get(r.id).includes(value)) {
          rows.push({ s: byId(r.id), r, i });
        }
      }
      list.innerHTML = rows.length ? rows.map(({ s, r, i }) => `<button data-id="${s.id}"><div><strong>${s.name}</strong> <span>${s.id} · ${s.sector}</span></div><span>${i + 1} / ${ranked.length} · ${r.stance}</span></button>`).join('') : '<p class="empty">没有匹配的模拟股票。</p>';
    }
    input.oninput = matches; dialog.querySelector('header button').onclick = () => dialog.close();
    list.onclick = e => { const b = e.target.closest('[data-id]'); if (b) { dialog.close(); openStock(b.dataset.id); } };
    input.onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); list.querySelector('button')?.click(); } };
    dialog.addEventListener('close', () => { dialog.remove(); if (origin?.isConnected) origin.focus({ preventScroll: true }); }, { once: true });
    matches(); dialog.showModal(); input.focus();
  }
  function refresh() {
    const day = dayNow(); if (!selected) selected = Quant.rank(horizon, day, method)[0].id;
    nav();
    const date = Quant.dates[day];
    const weekday = _WEEKDAY_FMT.format(new Date(date + 'T00:00:00Z'));
    el('view').innerHTML = `<header class="page-head"><div><h1>${page === 'discover' ? '盘后选股' : pages[page][0]}</h1><div class="date-stamp"><span class="sim-label">虚构行情</span><time datetime="${date}">${date}</time><span>${weekday}</span></div></div>${page === 'discover' ? sampleBreadth(day) : '<p class="page-intro">' + pages[page][1] + '</p>'}</header><div id="page-content"></div>`;
    const out = el('page-content'); if (!storageAvailable && (page === 'watch' || page === 'paper')) { out.innerHTML = '<section class="panel data-panel"><h2>本地保存不可用</h2><p>' + storageHelp + '</p><a href="#discover">返回机会发现</a></section>'; return; } ({ discover: renderDiscover, watch: Watch.render, lab: Lab.render, paper: Paper.render, data: DataPage.render })[page](out, ctx());
  }
  function route() { const hash = location.hash.slice(1); page = Object.hasOwn(pages, hash) ? hash : 'discover'; refresh(); window.scrollTo(0, 0); }
  const searchKey = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K';
  el('searchBtn').innerHTML = ico('search') + '<span class="ctrl-label">查找股票</span><kbd>' + searchKey + '</kbd>'; el('searchBtn').setAttribute('aria-label', '查找股票'); el('searchBtn').onclick = () => searchStocks();
  el('assistantBtn').innerHTML = ico('agent') + '研究助手'; el('assistantBtn').onclick = () => Research.open(ctx(), selected);
  document.addEventListener('keydown', e => { if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k' && !document.querySelector('dialog[open]')) { e.preventDefault(); searchStocks(); } });
  document.querySelector('.skip').onclick = e => { e.preventDefault(); el('view').focus(); };
  const chartMode = matchMedia('(max-width:680px)'); chartMode.addEventListener('change', () => { if (page === 'discover' && el('price-chart')) PriceChart.draw(el('price-chart'), selected, dayNow(), span); });
  window.addEventListener('hashchange', route); route();
})();
