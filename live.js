'use strict';

const byId = id => document.getElementById(id);
const horizons = {5: '一周', 20: '一个月', 120: '半年'};
const pages = {
  report: ['盘后日报', '回看每个交易日的入选理由与当时的判断。'],
  watch: ['我的自选', '回到加入时的日报，核对当时为什么关注。'],
  backtest: ['历史回测', '用过去的交易记录，比较一套策略和买入后持有的实际表现。'],
  auto: ['自动模拟', '从启用日起，查看策略在每个交易日留下的决定。'],
  account: ['手动模拟', '用自己的虚拟资金提交委托，查看持仓与成交记录。'],
  models: ['模型配置', '配置 Gemini、OpenAI 兼容接口或本机 Ollama，随时切换并测试连接。']
};
const orderStatus = {pending:'待成交', filled:'已成交', expired:'已失效', cancelled:'已撤单'};
const getParams = () => {
  const params = new URLSearchParams(location.search);
  const [, hashQuery] = location.hash.split('?');
  if (hashQuery) new URLSearchParams(hashQuery).forEach((value, key) => params.set(key, value));
  return params;
};
const methods = {momentum:'价格动量',horizon:'分期限规则'};
const methodParam = () => getParams().get('method') === 'horizon' ? 'horizon' : 'momentum';
let method = methodParam();
const requestedHorizon = Number(getParams().get('horizon'));
let horizon = Object.hasOwn(horizons, requestedHorizon) ? requestedHorizon : 20;
let selectedDate = getParams().get('date');
let researchStart = getParams().get('start');
let selectedCode = getParams().get('stock');
let orderCode = '', orderSide = 'buy', appStatus, generation = 0, noticeTimer;
let currentUser = null, csrfToken = null, sessionChecked = false;
const page = () => Object.hasOwn(pages, location.hash.slice(1).split('?')[0]) ? location.hash.slice(1).split('?')[0] : 'report';
const escape = value => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
const currency = new Intl.NumberFormat('zh-CN', {style:'currency', currency:'CNY'});
const money = n => n === null ? '暂无估值' : currency.format(n);
const pct = n => n === null ? '待验证' : (n > 0 ? '+' : '') + (n * 100).toFixed(2) + '%';
const empty = (title, text) => `<section class="live-card empty"><h2>${escape(title)}</h2><p class="empty-copy">${escape(text)}</p></section>`;
const stats = entries => `<dl class="ledger-stats">${entries.map(([title,value]) => `<div><dt>${escape(title)}</dt><dd>${escape(value)}</dd></div>`).join('')}</dl>`;
const table = (heads, rows) => `<div class="table-scroll"><table><thead><tr>${heads.map(h => `<th scope="col">${escape(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(cells => `<tr>${cells.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
const rowTable = (heads, entries) => `<div class="table-scroll"><table><thead><tr>${heads.map(h => `<th scope="col">${escape(h)}</th>`).join('')}</tr></thead><tbody>${entries.map(entry => `<tr${entry.attrs !== undefined ? entry.attrs : ''}>${entry.cells.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
function notice(message) {
  clearTimeout(noticeTimer);
  byId('notice').textContent = message;
  noticeTimer = setTimeout(() => byId('notice').textContent = '', 5000);
}
function setParam(key, value) {
  const url = new URL(location.href);
  if (url.hash.includes('?')) {url.search = getParams();url.hash = page();}
  if (value === null) url.searchParams.delete(key);
  else url.searchParams.set(key, value);
  history.replaceState(null, '', url);
}
function panelUrl(panel, date, term, options = {}) {
  const params = new URLSearchParams({date,horizon:term,...options});
  return 'live.html?' + params + '#' + panel;
}
function redirectToAuth() {
  const next = encodeURIComponent(location.pathname + location.search + location.hash);
  location.replace('/auth.html?next=' + next);
}
async function ensureSession() {
  if (sessionChecked) return true;
  if (location.protocol === 'file:') {
    sessionChecked = true;
    return true;
  }
  const res = await fetch('/api/auth/session', {cache: 'no-store'});
  if (!res.headers.get('content-type')?.includes('application/json')) {
    sessionChecked = true;
    return true;
  }
  const session = await res.json();
  sessionChecked = true;
  if (session.auth_required && !session.authenticated) {
    redirectToAuth();
    return false;
  }
  if (session.authenticated && session.user) {
    currentUser = session.user;
    csrfToken = session.csrf_token || null;
    const badge = byId('user-badge');
    const logoutBtn = byId('logout-btn');
    if (badge) {
      const roleTag = currentUser.role === 'admin' ? '<span class="user-role-tag">管理员</span>' : '';
      badge.innerHTML = `${escape(currentUser.display_name)}${roleTag}`;
      badge.title = currentUser.email;
      badge.hidden = false;
    }
    if (logoutBtn) logoutBtn.hidden = false;
  }
  return true;
}
async function api(path, method = 'GET', body) {
  if (location.protocol === 'file:') throw new Error('请从运行观市服务的网页地址打开真实工作台。');
  const headers = {};
  const options = {method, cache:'no-store', headers};
  if (csrfToken && method !== 'GET') headers['X-CSRF-Token'] = csrfToken;
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const res = await fetch(path, options);
  if (res.status === 401) {
    redirectToAuth();
    throw new Error('会话已失效，正在跳转至登录页…');
  }
  if (!res.headers.get('content-type')?.includes('application/json')) {
    throw new Error('当前地址没有连接观市数据服务。演示工作台仍可通过右上角访问。');
  }
  const data = await res.json();
  if (!res.ok) throw new Error(typeof data.error === 'string' ? data.error : `请求失败（${res.status}）`);
  return data;
}
function displayError(err) {
  return err instanceof TypeError && err.message === 'Failed to fetch' ? '连接失败，请检查网络后刷新。' : err.message;
}
function toolbar(currentPage) {
  const bar = byId('toolbar');
  bar.hidden = !['report','backtest','auto'].includes(currentPage);
  if (bar.hidden) return;
  const dates = currentPage === 'backtest'
    ? `<form class="asof-picker" id="asof-form"><label>研究截至<input id="research-date" type="date" ${selectedDate ? `value="${escape(selectedDate)}"` : ''}></label><details class="custom-start" ${researchStart ? 'open' : ''}><summary>自定义起点</summary><label>研究起点<input id="research-start" type="date" ${researchStart ? `value="${escape(researchStart)}"` : ''}></label></details><button class="btn" type="submit">查看</button></form>`
    : currentPage === 'report' && appStatus.dates.length ? `<label>归档日期<select id="report-date">${appStatus.dates.map(d => `<option value="${escape(d)}" ${d === selectedDate ? 'selected' : ''}>${escape(d)}</option>`).join('')}</select></label>` : '';
  bar.innerHTML = `<div class="horizons"><span>观察期</span><div class="seg">${Object.entries(horizons).map(([h,caption]) => `<button type="button" data-horizon="${h}" aria-pressed="${Number(h) === horizon}" class="${Number(h) === horizon ? 'active' : ''}">${caption}<small>${h}日</small></button>`).join('')}</div></div>${dates}`;
  for (const button of bar.querySelectorAll('[data-horizon]')) {
    button.onclick = () => { horizon = Number(button.dataset.horizon); setParam('horizon', horizon); render(); };
  }
  if (currentPage === 'backtest') {
    const from = byId('research-start'), through = byId('research-date');
    const checkInterval = () => from.setCustomValidity(from.value && through.value && from.value > through.value ? '研究起点应早于或等于截止日。' : '');
    from.oninput = through.oninput = checkInterval;
    byId('asof-form').onsubmit = event => {
      event.preventDefault();
      researchStart = from.value || null;
      selectedDate = through.value || null;
      setParam('start',researchStart);setParam('date',selectedDate);render();
    };
  }
  if (byId('report-date')) byId('report-date').onchange = event => {
    selectedDate = event.target.value; selectedCode = null;
    setParam('date', selectedDate); setParam('stock', null); render();
  };
}
function selectStock(code) {
  const row = currentReport.rankings[String(horizon)].find(s => s.code === code);
  if (selectedCode !== code) clearAssistant();
  selectedCode = code;
  if (byId('ask-scope')) byId('ask-scope').textContent = currentReport.date+' · '+horizons[horizon]+' · '+row.name;
  setParam('stock', code);
  document.querySelectorAll('.rank-choice').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.code === code)));
  renderStock(currentReport, row);
}
let currentReport;
let currentDigest = null;
let digestSeq = 0;
let healthSeq = 0;
let scorecardSeq = 0;
let previewSeq = 0;
const decisionTags = ['买不起整手','同板块已持有','刚除权待核对','短期涨幅过大','计划模拟跟进','仅作观察对照','其他'];

function paintStockDigest(code) {
  const slot = byId('detail-digest');
  if (!slot) return;
  if (!currentDigest || !Array.isArray(currentDigest.shortlist)) {
    slot.replaceChildren();
    return;
  }
  const item = currentDigest.shortlist.find(x => x.code === code);
  if (!item) {
    slot.replaceChildren();
    return;
  }
  slot.innerHTML = `<p class="detail-digest-line"><strong>整手门槛</strong> ${escape(item.budget_label)}</p><p class="detail-digest-line"><strong>复核条件</strong> ${escape(item.recheck_rule)}</p>`;
}

async function showScorecard(container, report, term) {
  const id = ++scorecardSeq;
  try {
    const sc = await api('/api/research/scorecard?' + new URLSearchParams({date: report.date, horizon: term}));
    if (!container.isConnected || id !== scorecardSeq || !currentReport || currentReport.date !== report.date || horizon !== term) return;
    const fmtPp = v => v === null ? '—' : `${v > 0 ? '+' : ''}${(v * 100).toFixed(2)}pp`;
    const groupRows = sc.groups.map(g => [
      `<strong>${escape(g.label)}</strong>`,
      escape(`${g.matured_count}/${g.total_slots}`),
      escape(`${g.period_beat_etf_count}/${g.matured_periods}`),
      escape(`${g.stock_beat_etf_count}/${g.matured_count}`),
      escape(fmtPp(g.median_excess)),
      escape(fmtPp(g.q25_excess)),
      g.group === '1-3' ? escape(`${g.executable_100k_count}/${g.matured_count}`) : '—',
    ]);
    const periodRows = sc.periods.slice().reverse().map(p => [
      escape(p.signal_date),
      escape(p.entry_date !== null ? p.entry_date : '—'),
      escape(p.exit_date !== null ? p.exit_date : '—'),
      escape(fmtPp(p.mean_excess)),
      escape(`${p.executable_100k_count}/${p.total_slots}`),
      p.picks.map(pk => `${escape(pk.name)}(${pk.excess_return === null ? '未到期' : fmtPp(pk.excess_return)})`).join('、'),
    ]);
    container.innerHTML = `<section class="live-card live-section scorecard-card">
      <div class="compare-title"><h2>候选历史成绩单</h2><span class="dim">${escape(horizons[term])}档 · 截至 ${escape(sc.as_of)} · ${escape(sc.matured_periods)} 期已到期</span></div>
      ${table(['排名分组','已到期席位','跑赢ETF期数','个股跑赢','超额中位数','下四分位(Q25)','10万可执行'], groupRows)}
      <details class="scorecard-periods"><summary>核对第 1–3 名逐期明细（${escape(sc.periods.length)} 期）</summary>${table(['信号日','进场日','退出日','组均超额','10万可执行','当期前三超额'], periodRows)}</details>
      <p class="dim">${escape(sc.disclaimer)}</p>
    </section>`;
  } catch (error) {
    if (container.isConnected && id === scorecardSeq) {
      container.replaceChildren();
    }
  }
}

async function showHealth(container, report) {
  const id = ++healthSeq;
  try {
    const h = await api('/api/health?' + new URLSearchParams({date: report.date}));
    if (!container.isConnected || id !== healthSeq || !currentReport || currentReport.date !== report.date) return;
    const modeTag = h.archive_mode === 'forward' ? '收盘前瞻' : '历史回填';
    const membTag = h.membership_verified ? '当日名单已核对' : '未核对当日名单';
    const jumpTag = h.ex_rights_jumps.length ? `除权待核对 ${h.ex_rights_jumps.length} 只` : '除权正常';
    const nextTag = h.calendar_ready ? `下个交易日 ${h.next_trade_date}` : '次日历待确认';
    const jsonUrl = '/api/reports/' + encodeURIComponent(report.date);
    container.innerHTML = `<div class="health-strip" role="status">
      <span class="health-chip ${h.archive_mode === 'forward' ? 'ok' : ''}">${escape(modeTag)} · 前瞻 ${escape(h.forward_count)} / 回填 ${escape(h.backfill_count)}</span>
      <span class="health-chip ${h.membership_verified ? 'ok' : ''}">${escape(membTag)}</span>
      <span class="health-chip ${h.ex_rights_jumps.length ? 'warn' : 'ok'}">${escape(jumpTag)}</span>
      <span class="health-chip ${h.calendar_ready ? 'ok' : 'warn'}">${escape(nextTag)}</span>
      <a class="health-json" href="${escape(jsonUrl)}" download="guanshi-report-${escape(report.date)}.json">导出 JSON</a>
    </div>`;
  } catch (error) {
    if (container.isConnected && id === healthSeq) {
      container.innerHTML = `<p class="secondary-status">健康状态暂不可读。${escape(displayError(error))}</p>`;
    }
  }
}

async function showDigest(container, report, term) {
  const id = ++digestSeq;
  try {
    const data = await api('/api/digest?' + new URLSearchParams({date:report.date,horizon:term}));
    if (!container.isConnected || id !== digestSeq || !currentReport || currentReport.date !== report.date || horizon !== term) return;
    currentDigest = data;
    const c = data.cards;
    const cards = [
      {...c.why_watch, href: panelUrl('backtest', report.date, term, {method}), cta: '核对历史检验 →'},
      {...c.budget_fit, href: panelUrl('account', report.date, term), cta: '查看模拟资金 →'},
      {...c.since_last, href: panelUrl('watch', report.date, term), cta: '查看自选与变动 →'},
    ];
    const tagMap = {
      affordable: '可买',
      exceeds_cap: '超上限',
      exceeds_cash: '超现金',
      cap_occupied: '占满上限',
      unresolved: '待核对',
      st_blocked: 'ST',
      not_in_universe: '不在池内',
    };
    const rawRows = data.shortlist.map(it => [
      escape(it.rank),
      `<strong>${escape(it.name)}</strong> <small>${escape(it.code)}</small>`,
      `${escape(it.board)} · ${escape(it.industry)}`,
      `${escape(it.min_lot)}股 / ${escape(money(it.min_amount))}`,
      escape(it.max_affordable_shares + ' 股'),
      escape(Object.hasOwn(tagMap, it.budget_status) ? tagMap[it.budget_status] : it.budget_status),
    ]);
    const affRows = Array.isArray(data.affordable_shortlist) ? data.affordable_shortlist.map(it => [
      escape(it.affordable_rank),
      `原第${escape(it.raw_rank)}名${it.replaced ? '（递补）' : ''}`,
      `<strong>${escape(it.name)}</strong> <small>${escape(it.code)}</small>`,
      escape(it.board),
      escape(it.max_affordable_shares + ' 股'),
    ]) : [];
    const boardSummary = data.concentration && data.concentration.candidate_boards
      ? Object.entries(data.concentration.candidate_boards).map(([k, v]) => `${k} ${v}只`).join(' · ')
      : '';
    const pv = data.portfolio_preview;
    const fmtCorrRange = grp => grp && grp.min_corr !== null && grp.max_corr !== null
      ? `${grp.min_corr.toFixed(3)}–${grp.max_corr.toFixed(3)}` : '—';
    const corrPill = pv
      ? `<p class="corr-pill">60日收益两两相关：原始前三 <strong>${escape(fmtCorrRange(pv.raw_top3))}</strong> · 可买前三 <strong>${escape(fmtCorrRange(pv.affordable_top3))}</strong></p>`
      : '';
    const cc = data.closing_changes;
    let closingHtml = '';
    if (cc) {
      if (cc.status === 'ok' && cc.items.length) {
        const rowsHtml = cc.items.map(it => {
          const inner = `<span class="change-kind">${escape(it.kind)}</span><div><strong>${escape(it.title)}</strong><p>${escape(it.detail)}</p></div>`;
          return it.code
            ? `<li><button type="button" class="change-row" data-change-code="${escape(it.code)}">${inner}</button></li>`
            : `<li><div class="change-row static">${inner}</div></li>`;
        }).join('');
        closingHtml = `<section class="live-card closing-changes" aria-label="收盘变化清单"><div class="compare-title"><h2>今晚值得知道的变化</h2><span class="dim">对照 ${escape(cc.prior_date)} · ${escape(horizons[term])}档</span></div><ul class="closing-list">${rowsHtml}</ul></section>`;
      } else {
        closingHtml = `<section class="live-card closing-changes" aria-label="收盘变化清单"><div class="compare-title"><h2>今晚值得知道的变化</h2><span class="dim">${escape(horizons[term])}档</span></div><p class="dim">${escape(cc.summary)}</p></section>`;
      }
    }
    const compareDetails = rawRows.length ? `<details class="live-card digest-compare">
      <summary>原前三 vs 收盘可买递补与板块分布${boardSummary ? `（${escape(boardSummary)}）` : ''}</summary>
      ${corrPill}
      ${table(['原名次','股票','板块/行业','最低门槛','上限内可买','状态'], rawRows)}
      ${affRows.length ? `<h3>收盘静态可买前三</h3>${table(['可买序','来源','股票','板块','最多可买'], affRows)}` : ''}
      <p class="dim">${escape(data.replacement_note)}</p>
    </details>` : '';
    container.innerHTML = `${closingHtml}<section class="digest-trio" aria-label="盘后核对摘要">${cards.map(card => `<article class="live-card digest-card"><h3>${escape(card.title)}</h3><p>${escape(card.summary)}</p><a class="digest-link" href="${escape(card.href)}">${escape(card.cta)}</a></article>`).join('')}</section>${compareDetails}`;
    for (const btn of container.querySelectorAll('[data-change-code]')) {
      btn.onclick = () => {
        const target = btn.dataset.changeCode;
        if (currentReport.rankings[String(horizon)].some(r => r.code === target)) {
          selectStock(target);
          const det = byId('detail');
          if (det) { det.scrollIntoView({behavior:'smooth', block:'nearest'}); det.focus(); }
        }
      };
    }
    const byCode = new Map(data.shortlist.map(item => [item.code, item]));
    for (const btn of document.querySelectorAll('.ranking .rank-choice')) {
      const info = byCode.get(btn.dataset.code);
      if (!info) continue;
      const old = btn.querySelector('.budget-pill');
      if (old) old.remove();
      const labelBox = btn.querySelector('span:nth-child(2)');
      if (labelBox) {
        const pill = document.createElement('small');
        pill.className = 'budget-pill ' + info.budget_status;
        const statusTxt = info.budget_status === 'affordable'
          ? `最多${info.max_affordable_shares}股`
          : (Object.hasOwn(tagMap, info.budget_status) ? tagMap[info.budget_status] : info.budget_status);
        pill.textContent = `${info.min_lot}股约${Math.round(info.min_amount).toLocaleString('zh-CN')}元 · ${statusTxt}`;
        labelBox.append(pill);
      }
    }
    paintStockDigest(selectedCode);
  } catch (error) {
    if (container.isConnected && id === digestSeq) {
      container.innerHTML = `<p class="secondary-status">盘后摘要暂时无法读取。${escape(displayError(error))}</p>`;
    }
  }
}

function stockButtons(rows, startRank, isShortlist) {
  return rows.map((row, i) => {
    const decision = isShortlist ? (row.decision === 'consider' ? '考虑买入' : '观察') : '仅排名';
    return `<li><button class="rank-choice" type="button" data-code="${escape(row.code)}" aria-pressed="${row.code === selectedCode}"><span class="index">${startRank+i}</span><span><strong>${escape(row.name)}</strong><small>${escape(row.code)}</small></span><span class="decision ${row.decision === 'consider' ? 'consider' : ''}">${decision}</span></button></li>`;
  }).join('');
}
function renderReport(report) {
  currentReport = report;
  currentDigest = null;
  const rows = report.rankings[String(horizon)];
  const shortlist = rows.slice(0,3);
  const buys = shortlist.filter(item => item.decision === 'consider').length;
  const observations = shortlist.length - buys;
  const reason = buys ? '入选理由和判断依据已随本期日报归档。' : observations ? '当前靠前的股票进入观察名单。已有证据还不足以给出新买入意见。' : '本期数据已完成筛选，当前观察期没有符合条件的股票。';
  const modeLabel = report.mode === 'forward' ? '收盘归档' : '历史回填';
  const snapshotLabel = report.universe_precision === 'weekly_snapshot' ? `${report.source} 周名单快照` : '本次采集所用名单日期';
  const check = report.membership;
  const verified = typeof check?.source === 'string' && check.source.trim() !== '' && check.date === report.date;
  let membershipLabel = '未单独核对当日名单';
  if (verified) {
    const source = check.source === '本地指定的带日期中证格式文件' ? '本地提供的中证格式文件'
      : check.source.startsWith('https://oss-ch.csindex.com.cn/') ? '中证指数名单文件' : check.source;
    membershipLabel = `${check.date} · ${report.stock_count} 个股票代码一致（${source}）`;
  }
  const attempt = appStatus.last_attempt;
  const pastFailure = attempt && attempt.status === 'failed' && appStatus.latest && attempt.date < report.date
    ? `<p class="dim">最近一次历史采集失败（${escape(attempt.date)}） · ${escape(attempt.message)}</p>` : '';
  const exportUrl = '/api/export?' + new URLSearchParams({date:report.date});
  byId('screen').innerHTML = `<div class="live-digest"><section class="cover"><div class="kicker"><time>${escape(report.date)}</time> ${modeLabel} · ${escape(report.universe)}</div><h2>${buys ? `${buys} 只股票可考虑买入` : '暂无新买入候选'}</h2><p>${reason}</p><dl><div><dt>筛选范围</dt><dd>${escape(report.stock_count)} 只</dd></div><div><dt>列入观察</dt><dd>${observations} 只</dd></div><div><dt>观察期</dt><dd>${horizon} 日</dd></div></dl></section>
    <section class="live-card"><h2>这份日报的依据</h2><dl class="rule-meta"><dt>行情来源</dt><dd>${escape(report.source)}</dd><dt>${escape(snapshotLabel)}</dt><dd>${escape(report.snapshot_date)}</dd><dt>当日名单核对</dt><dd>${escape(membershipLabel)}</dd><dt>策略版本</dt><dd>${escape(report.strategy_version)}</dd></dl><details><summary>查看验证依据</summary><p class="dim">${escape(report.evidence_note)}</p>${verified ? `<p class="source-id">名单文件 SHA-256 · ${escape(check.sha256)}</p>` : ''}${pastFailure}</details><div class="link-row"><a href="${escape(panelUrl('backtest',report.date,horizon,{method}))}">查看当日历史检验</a><a href="${escape(exportUrl)}" download>导出当期数据</a></div></section></div>
    ${rows.length ? `<div class="research-grid"><section class="live-card"><h2>本期候选</h2><ol class="ranking">${stockButtons(shortlist,1,true)}</ol>${rows.length>3 ? `<details id="other-ranks"><summary>查看其余 ${rows.length-3} 只股票的排名</summary><label class="rank-search">查找股票<input id="rank-search" type="search" placeholder="输入名称或代码"></label><p class="dim" role="status" id="match-count"></p><ol class="ranking" id="other-list">${stockButtons(rows.slice(3),4,false)}</ol></details>` : ''}</section><section class="live-card" id="detail" tabindex="-1" aria-label="当前候选的研究详情"></section></div>` : ''}`;
  const screen = byId('screen');
  const health = document.createElement('div');
  const changes = document.createElement('div');
  const digest = document.createElement('div');
  const scorecardSlot = document.createElement('div');
  const extra = document.createElement('div');
  health.className = 'health-slot';
  changes.className = 'changes-slot';
  digest.className = 'digest-slot';
  scorecardSlot.className = 'scorecard-slot';
  extra.className = 'pools-slot';
  screen.prepend(digest);
  screen.prepend(changes);
  screen.prepend(health);
  screen.append(scorecardSlot);
  screen.append(extra);
  showHealth(health,report);
  showChanges(changes,report);
  showDigest(digest,report,horizon);
  showScorecard(scorecardSlot,report,horizon);
  showPools(extra,report,horizon);
  addAssistant(report);
  modelLab(report);
  if (!rows.length) return;
  for (const btn of document.querySelectorAll('.rank-choice')) btn.onclick = () => {
    selectStock(btn.dataset.code);
    if (matchMedia('(max-width:700px)').matches) byId('detail').focus();
  };
  if (rows.length>3) {
    const details = byId('other-ranks');
    if (rows.slice(3).some(row => row.code === selectedCode)) details.open = true;
    byId('rank-search').oninput = event => {
      const term = event.target.value.trim().toLowerCase();
      let matches = 0;
      for (const item of byId('other-list').children) {
        item.hidden = !item.textContent.toLowerCase().includes(term);
        if (!item.hidden) matches++;
      }
      byId('match-count').textContent = term ? ('匹配 ' + matches + ' 只') : '';
    };
  }
  selectStock(rows.some(s => s.code === selectedCode) ? selectedCode : rows[0].code);
}

async function showChanges(container, report) {
  try {
    const data = await api('/api/changes?' + new URLSearchParams({date:report.date}));
    if (!container.isConnected) return;
    if (!data.items.length) {container.replaceChildren();return;}
    const items = data.items.map(item => `<li><strong>${escape(item.name)}</strong><small>${escape(item.code)} · ${escape(item.horizon)}日 · ${escape(item.kind)}</small><p>${escape(item.detail)}</p></li>`).join('');
    const historical = report.mode === 'backfill' || report.date !== appStatus.latest;
    const title = historical ? report.date + ' · 关注变化回看' : '我的工作台提醒';
    container.innerHTML = `<section class="live-card report-changes"><h2>${escape(title)}</h2><p class="dim">${escape(data.description)}</p><ul>${items}</ul></section>`;
  } catch (error) {
    if (container.isConnected) container.innerHTML = `<p class="secondary-status">关注变化暂时无法读取。${escape(displayError(error))}</p>`;
  }
}

async function showPools(container, report, term) {
  try {
    const data = await api('/api/pools?' + new URLSearchParams({date:report.date}));
    if (!container.isConnected) return;
    const pools = data.pools.map(pool => {
      const rows = pool.rankings[String(term)].slice(0,3);
      const picks = rows.map((row,i) => `<li><span>${i+1}.</span><div><strong>${escape(row.name)}</strong> <small>${escape(row.code)}</small><p>${escape(row.reason)}</p></div></li>`).join('');
      return `<details><summary>${escape(pool.name)} <small>${escape(pool.stock_count)} 只 · ${escape(term)} 日</small></summary>${picks ? `<ol>${picks}</ol>` : '<p>这个观察期没有可比较的股票。</p>'}</details>`;
    });
    container.innerHTML = pools.length ? `<section class="live-card live-section pool-summary"><h2>扩展名单</h2>${pools.join('')}</section>` : '';
    poolSetup(container, data.configured);
    subscriptionSetup(container, [...new Set(['沪深300', ...data.pools.map(p=>p.name), ...data.configured.map(p=>p.name)])], report);
  } catch (error) {
    if (container.isConnected) container.innerHTML = `<p class="secondary-status">扩展名单暂时无法读取。${escape(displayError(error))}</p>`;
  }
}

function subscriptionSetup(container, available, report) {
  const panel=document.createElement('details');
  panel.className='live-card live-section pool-setup';
  panel.innerHTML='<summary>订阅名单入榜提醒</summary><p class="dim">勾选后，收盘归档中每个观察期新进前三的股票会出现在工作台。历史回填不会触发入榜提醒。</p><fieldset class="sub-list" hidden><legend>订阅的选股名单</legend></fieldset><p class="sub-status" role="status"></p>';
  container.append(panel);
  const list=panel.querySelector('fieldset'), status=panel.querySelector('.sub-status');
  let loaded=false;
  function option(name, checked) {
    return `<label><input type="checkbox" value="${escape(name)}"${checked?' checked':''}> ${escape(name)}</label>`;
  }
  container.addEventListener('pool-enabled',event=>{
    const name=event.detail;
    if(available.includes(name))return;
    available.push(name);
    if(!list.hidden)list.insertAdjacentHTML('beforeend',option(name,false));
  });
  panel.ontoggle=async()=>{
    if(!panel.open || loaded)return;
    loaded=true;status.textContent='正在读取订阅…';
    try {
      const data=await api('/api/subscriptions');
      if(!panel.isConnected)return;
      const names=new Set([...available,...data.names]);
      list.innerHTML='<legend>订阅的选股名单</legend>'+[...names].map(name=>option(name,data.names.includes(name))).join('');
      list.hidden=false;status.textContent='';
    }catch(error){status.textContent=displayError(error)+' 收起后可重新读取。';loaded=false;}
  };
  list.onchange=async event=>{
    const input=event.target, enabled=input.checked;
    list.disabled=true;
    try{
      const saved=await api('/api/subscriptions','POST',{name:input.value,enabled});
      if(!panel.isConnected)return;
      for(const cb of list.querySelectorAll('input'))cb.checked=saved.names.includes(cb.value);
      status.textContent=`已${enabled?'开启':'关闭'}「${input.value}」入榜提醒。`;
      const area=byId('screen').querySelector('.changes-slot');
      if(area){
        const next=document.createElement('div');next.className='changes-slot';
        area.replaceWith(next);showChanges(next,report);
      }
    }catch(error){input.checked=!enabled;status.textContent=displayError(error);}
    finally{list.disabled=false;}
  };
}

function poolSetup(container, configured) {
  const panel = document.createElement('details');
  panel.className = 'live-card live-section pool-setup';
  const today = new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());
  panel.innerHTML = `<summary>添加整份选股名单</summary><div class="configured-pools"></div>
    <form class="pool-form">
      <label>名单名称<input required name="pool" maxlength="60" placeholder="例如：我的消费股名单"></label>
      <label>生效日期<input required type="date" name="effective" value="${today}" min="${today}"></label>
      <label>股票名单 CSV 文件<input required type="file" accept=".csv,text/csv" name="members"></label>
      <p class="dim">表头填 date,code,name。每行的日期与生效日相同，代码示例 sh.600000。到相应交易日收盘后，这份名单会单独排名。</p>
      <button class="btn" type="submit">启用名单</button><p class="pool-feedback" role="status"></p>
    </form>`;
  container.append(panel);
  const form = panel.querySelector('form'), note = panel.querySelector('.pool-feedback');
  function showConfigured(list) {
    const box = panel.querySelector('.configured-pools');
    if (!list.length) {box.replaceChildren();return;}
    box.innerHTML = '<h3>已启用的名单</h3>' + table(['名称','生效日'],list.map(p=>[escape(p.name),escape(p.effective_date)]));
  }
  showConfigured(configured);
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button'), file = form.elements.members.files[0];
    if (button.disabled || !file) return;
    if (file.size>512000) {note.textContent='名单内容超过 500 KiB，请减少文件中的额外列。';return;}
    button.disabled = true;
    const name = form.elements.pool.value.trim(), effective = form.elements.effective.value;
    try {
      const csv = await file.text();
      const upload = {name,effective_date:effective,csv};
      if (new TextEncoder().encode(JSON.stringify(upload)).length>512000) {
        note.textContent='提交内容超过 500 KiB，请减少文件中的额外列。';return;
      }
      await api('/api/pools','POST',upload);
      form.reset();note.textContent = `已启用「${name}」，生效日 ${effective}。`;
      const existing = configured.find(p => p.name === name);
      if (!existing) configured.push({name,effective_date:effective});
      else if (effective > existing.effective_date) existing.effective_date = effective;
      showConfigured(configured);
      container.dispatchEvent(new CustomEvent('pool-enabled',{detail:name}));
    } catch(error) {note.textContent = displayError(error);}
    finally {button.disabled = false;}
  };
}

function modelLab(report) {
  const area = document.createElement('details');
  area.className = 'live-card live-section';
  area.innerHTML = `
    <summary>自己的模型</summary>
    <div class="model-lab">
      <p>在 Colab 训练后，可把模型带回来，与这份日报的规则排名并排比较。</p>
      <div class="link-row">
        <a href="${escape('/api/training?'+new URLSearchParams({date:report.date}))}" download>下载逐日训练数据</a>
        <a href="live_colab.ipynb" download>下载训练笔记本</a>
        <a href="live_model.py" download>下载模型代码</a>
      </div>
      <form class="model-form">
        <label>Colab 导出的模型文件<input type="file" name="model" accept=".json,application/json" required></label>
        <button class="btn" type="submit">导入并对照</button>
      </form>
      <div class="model-result" role="status"></div>
    </div>`;
  byId('screen').append(area);
  const box = area.querySelector('.model-result');
  const form = area.querySelector('form');
  const url = '/api/model?' + new URLSearchParams({date:report.date,horizon});
  let loaded=false;
  let refreshId=0;
  async function showModel(reqId) {
    const data=await api(url);
    if (!box.isConnected || reqId!==refreshId) return;
    if(data.status!=='ready'){box.textContent=data.message;return;}
    const rows=data.rows.slice(0,10).map(r=>[
      escape(r.model_rank),`${escape(r.name)}<br><small>${escape(r.code)}</small>`,escape(r.baseline_rank),escape(r.score.toFixed(2))
    ]);
    const validation = data.validation;
    const comparison = [
      ['模型选出的前三名',pct(validation.model_mean_excess)],
      ['规则选出的前三名',pct(validation.baseline_mean_excess)]
    ];
    box.innerHTML = `<h3>模型与规则排名</h3><p class="dim">${escape(data.day)} · ${escape(horizons[data.horizon])}观察期 · 训练标签截至 ${escape(validation.train_last_label)}</p><p>${escape(data.message)}</p>${table(['模型名次','股票','规则名次','预计相对收益（百分点）'],rows)}<h3>留出样本验证</h3><p class="dim">${escape(validation.validation_start)} 至 ${escape(validation.validation_end)} · ${escape(validation.validation_periods)} 期</p>${table(['选股方法','平均相对收益'],comparison)}`;
  }
  area.ontoggle=async()=>{
    if(!area.open || loaded) return;
    loaded=true;
    const id=++refreshId;
    box.textContent='正在读取本地模型…';
    try{await showModel(id);}
    catch(err){if(box.isConnected && id===refreshId){box.textContent=displayError(err)+' 收起后可重新展开。';loaded=false;}}
  };
  form.onsubmit=async event=>{
    event.preventDefault();
    const button=form.querySelector('button'), file=form.elements.model.files[0];
    if(!file || button.disabled)return;
    button.disabled=true;
    const id=++refreshId;
    try {
      const model=JSON.parse(await file.text());
      await api('/api/model','POST',model);
      if (!box.isConnected || id!==refreshId) return;
      form.reset();
      await showModel(id);
    } catch(err) {
      if (box.isConnected && id===refreshId) box.textContent=err instanceof SyntaxError?'文件不是有效的模型 JSON。':displayError(err);
    } finally {
      if (button.isConnected && id===refreshId) button.disabled=false;
    }
  };
}
function financeDetails(report, stock) {
  const area=document.createElement('details');
  area.innerHTML='<summary>最近已披露财报</summary><div class="finance-result" role="status"></div>';
  byId('detail').append(area);
  const box=area.querySelector('.finance-result');
  let loaded=false;
  area.ontoggle=async()=>{
    if(!area.open || loaded)return;
    loaded=true;box.textContent='正在核对披露日期…';
    try{
      const data=await api('/api/finance/'+encodeURIComponent(stock.code)+'?'+new URLSearchParams({date:report.date}));
      if(!box.isConnected)return;
      const financial=data.report;
      if(financial===null){
        box.textContent='截至 '+data.asof+'，暂未查到可用的已披露财报。';
        return;
      }
      const ratio=n=>n===null?'未披露':(n*100).toFixed(2)+'%';
      const profit=financial.net_profit_yuan===null?'未披露':(financial.net_profit_yuan/100000000).toFixed(2)+' 亿元';
      box.innerHTML=`<dl class="rule-meta">
        <dt>报告期末</dt><dd>${escape(financial.period_end)}</dd>
        <dt>发布日期</dt><dd>${escape(financial.publication_date)}</dd>
        <dt>本次取数时间</dt><dd>${escape(data.fetched_at)}</dd>
        <dt>净利润</dt><dd>${escape(profit)}</dd>
        <dt>平均净资产收益率</dt><dd>${escape(ratio(financial.roe_avg_ratio))}</dd>
        <dt>毛利率</dt><dd>${escape(ratio(financial.gross_margin_ratio))}</dd>
      </dl><p class="dim">${escape(data.source)} · ${escape(data.revision_note)}</p>`;
    }catch(err){box.textContent=displayError(err)+' 收起后可重新查询。';loaded=false;}
  };
}
let conversation = null;
let assistantRevision = 0;
function clearAssistant() {
  assistantRevision++;
  conversation = null;
  if (byId('ask-thread')) byId('ask-thread').replaceChildren();
  if (byId('ask-status')) byId('ask-status').textContent = '';
  if (byId('ask-followups')) byId('ask-followups').hidden = true;
  if (byId('question')) byId('question').value = '';
  if (byId('ask-form')) byId('ask-form').querySelectorAll('button').forEach(button => button.disabled = false);
}
function sourceLinks(evidence, date) {
  const links = [];
  for (const item of evidence) {
    if (!item.url) {
      if (item.value) links.push(`<details><summary>${escape(item.label)}</summary><p>${escape(item.value)}</p></details>`);
      continue;
    }
    if (!URL.canParse(item.url,location.href)) continue;
    const url = new URL(item.url,location.href);
    const local = url.origin === location.origin;
    if (local ? !['http:','https:'].includes(url.protocol) : url.protocol !== 'https:') continue;
    const route = url.hash.slice(1).split('?')[0];
    if (local && date < appStatus.latest && ['account','watch','auto'].includes(route)) {
      if (item.value) links.push(`<details><summary>${escape(item.label)}</summary><p>${escape(item.value)}</p></details>`);
      continue;
    }
    if (local && ['report','backtest'].includes(route) && !url.searchParams.has('date') && !url.hash.includes('?')) {
      url.searchParams.set('date',date);
    }
    const asof = url.searchParams.get('date') || new URLSearchParams(url.hash.split('?')[1]).get('date');
    if (local && asof && asof > date) continue;
    links.push(`<a href="${escape(url.href)}"${local ? '' : ' target="_blank" rel="noopener noreferrer"'}>${escape(item.label)}</a>`);
  }
  return links.length ? `<div class="evidence-links"><span>查证</span>${links.join('')}</div>` : '';
}
function addAssistant(report) {
  clearAssistant();
  const section = document.createElement('section');
  section.className = 'live-card live-section assistant-panel';
  const leaders = report.rankings[String(horizon)].slice(0,2);
  const comparePrompt = leaders.length === 2 ? `<button type="button" data-prompt="${escape('比较'+leaders[0].name+'和'+leaders[1].name+'的入选理由与风险')}">比较本期前两名</button>` : '';
  const modeTxt = appStatus && appStatus.assistant_mode ? appStatus.assistant_mode : '本地研究工具';
  section.innerHTML = `<div class="ask-head"><h2>问研究助手</h2><div class="ask-engine"><span class="llm-badge">${escape(modeTxt)}</span><a class="ask-config-link" href="#models">配置模型</a></div></div><p class="ask-scope" id="ask-scope">${escape(report.date)} · ${horizons[horizon]}</p><div id="ask-thread" role="log" aria-label="研究问答"></div><form id="ask-form"><label for="question">关于这份日报，你想了解什么？</label><div class="ask-row"><input id="question" required maxlength="500" placeholder="例如，为什么入选？和第二名相比风险如何？"><button type="submit" class="btn primary">提问</button></div><div class="ask-suggestions"><button type="button">为什么入选，有什么风险？</button>${comparePrompt}<button type="button">本期有哪些候选？</button></div><div class="ask-suggestions" id="ask-followups" hidden><span>继续问</span><button type="button" id="ask-risk-followup">那它的风险呢？</button><button type="button">那回测表现怎么样？</button></div></form><p id="ask-status" role="status"></p>`;
  byId('screen').append(section);
  const form = byId('ask-form'), input = byId('question'), thread = byId('ask-thread'), status = byId('ask-status');
  for (const btn of form.querySelectorAll('.ask-suggestions button')) {
    btn.onclick = () => {input.value = btn.dataset.prompt || btn.textContent;form.requestSubmit();};
  }
  form.onsubmit = async event => {
    event.preventDefault();
    const question = input.value.trim();
    if (!question) {input.focus();return;}
    const stock = report.rankings[String(horizon)].find(row => row.code === selectedCode);
    const body = {question,date:report.date,horizon};
    const fullReport = /本期.*(有哪|有谁|候选|推荐|前两名|前三)|谁排在前面|这几只|这三只|前三只|前三名/.test(question);
    if (stock && !fullReport && !question.startsWith('比较')) body.code = stock.code;
    body.context = conversation || {method};
    const revision = assistantRevision;
    const controls = Array.from(form.querySelectorAll('button'));
    controls.forEach(button => button.disabled = true);
    status.textContent = '正在核对本期记录…';
    try {
      const result = await api('/api/ask','POST',body);
      if (!thread.isConnected || revision !== assistantRevision) return;
      conversation = result.context;
      const exchange = document.createElement('div');
      exchange.className = 'ask-exchange';
      const codes = result.codes?.length ? ' · ' + result.codes.map(escape).join('、') : '';
      exchange.innerHTML = `<h3>${escape(question)}</h3><p class="ask-answer">${escape(result.answer)}</p><p class="answer-context">${escape(result.date)} · ${escape(result.source)}${codes}</p>${sourceLinks(result.evidence,report.date)}`;
      thread.append(exchange);
      status.textContent = '';
      byId('ask-followups').hidden = !conversation;
      byId('ask-risk-followup').textContent = result.codes.length >= 2 ? '比较它们的风险' : '那它的风险呢？';
      input.value = '';
    } catch(err) {
      if (thread.isConnected && revision === assistantRevision) status.textContent = displayError(err);
    } finally {
      if (thread.isConnected && revision === assistantRevision) controls.forEach(button => button.disabled = false);
    }
  };
}
async function loadDetailPreview(report, row, customQty = null) {
  const slot = byId('detail-preview');
  if (!slot) return;
  const id = ++previewSeq;
  try {
    const params = new URLSearchParams({date: report.date, horizon, code: row.code});
    if (customQty !== null) params.set('quantity', String(customQty));
    const pv = await api('/api/portfolio-preview?' + params);
    if (!slot.isConnected || id !== previewSeq || selectedCode !== row.code) return;
    const c = pv.candidate;
    if (!c) { slot.replaceChildren(); return; }
    const corrHold = c.most_correlated_holding
      ? `持仓 ${c.most_correlated_holding.name}(${c.most_correlated_holding.correlation.toFixed(3)})` : '';
    const corrPeer = c.most_correlated_peer
      ? `同榜 ${c.most_correlated_peer.name}(${c.most_correlated_peer.correlation.toFixed(3)})` : '';
    const corrTxt = [corrHold, corrPeer].filter(Boolean).join(' · ') || '历史不足';
    const wtTxt = c.position_weight !== null ? (c.position_weight * 100).toFixed(2) + '%' : '—';
    slot.innerHTML = `<div class="preview-head"><strong>小账户组合预演（只读）</strong><form class="preview-qty-form" id="preview-qty-form"><label>试算股数<input id="preview-qty-input" type="number" min="1" step="${escape(c.step)}" value="${escape(c.preview_shares)}"></label><button type="submit" class="text-btn">重算</button></form></div>
      <div class="preview-grid"><span>占用 <strong>${escape(money(c.outlay))}</strong>（费 ${escape(money(c.est_fee))}）</span><span>剩余现金 <strong>${escape(money(c.remaining_cash))}</strong></span><span>单票占比 <strong>${escape(wtTxt)}</strong></span><span>单股跌5%亏损 <strong>${escape(money(c.shock_5pct_loss))}</strong></span><span>最同涨跌 <strong>${escape(corrTxt)}</strong></span></div>`;
    const qtyForm = byId('preview-qty-form');
    if (qtyForm) {
      qtyForm.onsubmit = event => {
        event.preventDefault();
        const q = byId('preview-qty-input').valueAsNumber;
        if (Number.isInteger(q) && q > 0) loadDetailPreview(report, row, q);
      };
    }
  } catch (err) {
    if (slot.isConnected && id === previewSeq) slot.replaceChildren();
  }
}

function renderStock(report, row) {
  const detail = byId('detail');
  const currentOrderWindow = report.date === appStatus.latest && report.mode === 'forward' && appStatus.order_open;
  const orderAction = currentOrderWindow
    ? `<button type="button" class="text-btn" id="draft-order">模拟买入 →</button>${appStatus.order_deadline ? `<span class="dim">可提交至 ${escape(appStatus.order_deadline)}</span>` : ''}`
    : `<span class="dim">${escape(report.date === appStatus.latest && report.mode === 'forward' && appStatus.order_window_note ? appStatus.order_window_note : '仅在最新盘后归档的委托时段开放模拟下单。')}</span>`;
  const tagOpts = decisionTags.map(t => `<option value="${escape(t)}">${escape(t)}</option>`).join('');
  detail.innerHTML = `<div class="stock-title"><h2>${escape(row.name)}</h2><span class="small-code">${escape(row.code)}</span></div><p>${escape(row.reason)}</p><div class="detail-digest" id="detail-digest"></div><div class="detail-preview" id="detail-preview"></div><div class="chartbox" id="chart" role="status">正在读取历史走势…</div><div class="link-row"><button type="button" class="btn" id="save-watch">加入自选</button>${orderAction}</div><form class="decision-bar" id="decision-form"><select name="stance" aria-label="决策立场"><option value="watch">继续观察</option><option value="skip">决定跳过</option><option value="simulate">计划模拟</option></select><select name="reason_tag" aria-label="理由标签">${tagOpts}</select><input name="note" maxlength="280" placeholder="记下当时理由（不改账本）"><button type="submit" class="btn">记下判断</button><span class="decision-feedback" id="decision-feedback" role="status"></span></form>`;
  paintStockDigest(row.code);
  loadDetailPreview(report, row);
  financeDetails(report,row);
  const decForm = byId('decision-form');
  decForm.onsubmit = async event => {
    event.preventDefault();
    const btn = decForm.querySelector('[type=submit]');
    const fb = byId('decision-feedback');
    if (btn.disabled) return;
    btn.disabled = true;
    const fd = new FormData(decForm);
    try {
      const saved = await api('/api/decisions', 'POST', {
        report_date: report.date,
        code: row.code,
        horizon,
        stance: String(fd.get('stance')),
        reason_tag: String(fd.get('reason_tag')),
        note: String(fd.get('note')).trim(),
      });
      if (!fb.isConnected) return;
      fb.textContent = `已记下：${saved.stance_label}（${saved.is_retrospective ? '事后回填' : '当晚实时'}）`;
      decForm.elements.note.value = '';
    } catch (err) {
      if (fb.isConnected) fb.textContent = displayError(err);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  };
  const box = byId('chart');
  api('/api/stocks/' + encodeURIComponent(row.code) + '?' + new URLSearchParams({date:report.date})).then(data => {
    if (!box.isConnected) return;
    drawChart(box, data.history, data.market_dates, horizon, row.name);
  }).catch(err => { if (box.isConnected) box.textContent = '走势暂时无法读取。' + displayError(err); });
  byId('save-watch').onclick = async event => {
    const button = event.currentTarget; button.disabled = true;
    try {
      const saved = await api('/api/watchlist','POST',{code:row.code,horizon,date:report.date});
      button.textContent = '已加入自选';
      notice('已在自选中，保留 ' + saved.added_date + ' 的' + horizons[saved.horizon] + '观察理由。');
    }
    catch (err) { button.disabled = false; notice(displayError(err)); }
  };
  if (!currentOrderWindow) return;
  byId('draft-order').onclick = () => {orderCode = row.code; orderSide = 'buy'; location.hash = 'account';};
}
function drawChart(box, history, marketDates, term, name) {
  const start = marketDates.at(-(term + 1));
  if (!start) {box.textContent = '当前归档覆盖的交易日不足，无法绘制完整观察期。';return;}
  const historyRows = history.filter(row => row.date >= start);
  if (historyRows[0]?.date !== start) {box.textContent = '缺少观察期起点的行情，无法绘制可比较的走势。';return;}
  if (historyRows.length < 2) { box.textContent = '可用的历史交易日不足两个，暂不绘制走势。'; return; }
  const values = historyRows.map(row => row.adjusted_close);
  if (values.some(value => !Number.isFinite(value) || value <= 0)) {
    box.textContent = '此归档缺少完整的复权价格，暂不绘制走势。'; return;
  }
  const low = Math.min(...values), high = Math.max(...values);
  const points = values.map((v,i) => `${(i*520/(values.length-1)).toFixed(2)},${(high === low ? 60 : 8+(high-v)*104/(high-low)).toFixed(2)}`).join(' ');
  const change = pct(values.at(-1)/values[0]-1);
  const lastClose = money(historyRows.at(-1).close);
  const ticks = high === low ? ['', '0.00%', ''] : [high,(high+low)/2,low].map(v => pct(v/values[0]-1));
  box.innerHTML = `<div class="chart-meta"><span>当日收盘 <strong>${escape(lastClose)}</strong></span><strong>近${term}个交易日 ${change}</strong></div><div class="plot"><div class="axis" aria-hidden="true">${ticks.map(t=>`<span>${t}</span>`).join('')}</div><svg viewBox="0 0 520 120" preserveAspectRatio="none" role="img" aria-label="${escape(name)}历史收盘走势，区间涨跌${change}"><path d="M0 10H520 M0 60H520 M0 112H520" stroke="#dfe6f0" fill="none" stroke-dasharray="3 4"/><polyline points="${points}" fill="none" stroke="#3568d7" stroke-width="2.5" vector-effect="non-scaling-stroke"/></svg></div><div class="chart-meta"><span>复权走势 · 相对区间起点</span><time>${escape(historyRows[0].date)}</time><time>${escape(historyRows.at(-1).date)}</time></div>`;
}
function openReport(date,code) {
  selectedDate = date; selectedCode = code;
  setParam('date', date);setParam('stock', code);
  location.hash = 'report';
}
function renderWatch(data, journal) {
  const watchBlock = data.items.length
    ? `<section class="live-card live-section"><h2>关注中的股票</h2>${table(['股票','加入日期','当时的理由','操作'],data.items.map(s=>[
        `<strong>${escape(s.name)}</strong><br><small>${escape(s.code)}</small>`,escape(s.added_date),escape(s.reason),
        `<button type="button" class="text-btn" data-revisit="${escape(s.code)}" data-date="${escape(s.added_date)}" data-horizon="${escape(s.horizon)}">看原日报</button> <button type="button" class="text-btn" data-remove="${escape(s.code)}">移出</button>`
      ]))}</section>`
    : empty('还没有自选股票','在最新日报里打开一只候选，点「加入自选」即可保存。');

  const fmtFills = f => f.order_count > 0
    ? `买 ${f.buy_shares} / 卖 ${f.sell_shares} 股 · 费 ${money(f.fees)}`
    : '未下单（不影响账本）';
  const fmtRetSet = it => {
    const s = it.stock_return === null ? '—' : pct(it.stock_return);
    const e = it.etf_return === null ? '' : ` / ETF ${pct(it.etf_return)}`;
    const x = it.excess_return === null ? '' : ` (${it.excess_return > 0 ? '+' : ''}${(it.excess_return * 100).toFixed(2)}pp)`;
    return s + e + x;
  };
  const pendingRows = journal.pending_reviews.map(it => [
    `${escape(it.report_date)}<br><small>${it.is_retrospective ? '事后回填' : '当晚实时'}</small>`,
    `<strong>${escape(it.name)}</strong><br><small>${escape(it.code)} · ${escape(it.horizon)}日</small>`,
    `${escape(it.stance_label)} · ${escape(it.reason_tag)}${it.note ? `<br><small>${escape(it.note)}</small>` : ''}`,
    escape(it.maturity_date !== null ? it.maturity_date : '—'),
    escape(fmtRetSet(it)),
    escape(fmtFills(it.actual_fills)),
    `<button type="button" class="btn" data-ack="${escape(it.id)}">标记已复盘</button>`,
  ]);
  const upcomingRows = journal.upcoming.map(it => [
    `${escape(it.report_date)}<br><small>${it.is_retrospective ? '事后回填' : '当晚实时'}</small>`,
    `<strong>${escape(it.name)}</strong><br><small>${escape(it.code)} · ${escape(it.horizon)}日</small>`,
    `${escape(it.stance_label)} · ${escape(it.reason_tag)}${it.note ? `<br><small>${escape(it.note)}</small>` : ''}`,
    escape(`${it.elapsed_sessions}/${it.horizon} 交易日`),
    escape(it.affordability ? (it.affordability.affordable_100k ? `可买(${it.affordability.max_shares_100k}股)` : `超限(${money(it.affordability.min_amount)})`) : '—'),
    `<button type="button" class="text-btn" data-revisit="${escape(it.code)}" data-date="${escape(it.report_date)}" data-horizon="${escape(it.horizon)}">看原日报</button>`,
  ]);
  const reviewedRows = journal.reviewed.map(it => [
    escape(it.report_date),
    `<strong>${escape(it.name)}</strong> <small>${escape(it.code)}</small>`,
    `${escape(it.stance_label)} · ${escape(it.reason_tag)}`,
    escape(fmtRetSet(it)),
    escape(fmtFills(it.actual_fills)),
    escape(it.reviewed_at ? it.reviewed_at.slice(0, 10) : '—'),
  ]);
  const journalBlock = `<section class="live-card live-section decision-journal">
    <div class="compare-title"><h2>决策日记与到期周复盘</h2><span class="dim">待复盘 ${escape(journal.summary.pending_count)} · 观察中 ${escape(journal.summary.upcoming_count)} · 已复盘 ${escape(journal.summary.reviewed_count)}</span></div>
    ${pendingRows.length ? `<h3>待复盘（已满观察期）</h3>${table(['记录日','股票','当时判断与理由','到期日','个股 / ETF / 超额','实际模拟成交','操作'], pendingRows)}` : '<p class="empty-copy">当前暂无已到期且待复盘的决策记录。</p>'}
    ${upcomingRows.length ? `<h3>观察未到期</h3>${table(['记录日','股票','当时判断与理由','已过进度','当时10万可买','操作'], upcomingRows)}` : ''}
    ${reviewedRows.length ? `<details><summary>已复盘归档（${escape(reviewedRows.length)} 条）</summary>${table(['记录日','股票','判断与理由','到期表现','实际模拟成交','复盘日'], reviewedRows)}</details>` : ''}
    <p class="dim">${escape(journal.pnl_isolation_note)}</p>
  </section>`;

  byId('screen').innerHTML = watchBlock + journalBlock;
  for (const btn of document.querySelectorAll('[data-revisit]')) btn.onclick=()=>{horizon=Number(btn.dataset.horizon);setParam('horizon',horizon);openReport(btn.dataset.date,btn.dataset.revisit);};
  for (const btn of document.querySelectorAll('[data-remove]')) btn.onclick=async()=>{
    btn.disabled=true;
    try {await api('/api/watchlist/'+encodeURIComponent(btn.dataset.remove),'DELETE');await render();}
    catch(err){notice(displayError(err));btn.disabled=false;}
  };
  for (const btn of document.querySelectorAll('[data-ack]')) btn.onclick=async()=>{
    btn.disabled=true;
    try {await api('/api/decisions/'+encodeURIComponent(btn.dataset.ack)+'/ack','POST',{});notice('已标记复盘并归档。');await render();}
    catch(err){notice(displayError(err));btn.disabled=false;}
  };
}

const phase = {holding:'持仓中',pending:'观察中',complete:'已完成',unresolved:'行情不全',closed:'已平仓',unfilled:'未成交'};
const drawdown = value => value === null ? '待验证' : Math.abs(value*100).toFixed(2)+'%';
function periodTable(periods) {
  const rows = periods.slice().reverse().map(period => {
    const legs = period.legs.map(leg => {
      const outcome = leg.reason ? ' · ' + escape(leg.reason) : '';
      return `<li>${escape(leg.code)} · ${escape(phase[leg.status])} · ${escape(leg.quantity)} 股${outcome}</li>`;
    });
    return [
      `<a href="${escape(panelUrl('report',period.signal_date,horizon))}">${escape(period.signal_date)}</a>`,
      escape(phase[period.status]),
      escape(period.net_return === null ? '待结算' : pct(period.net_return)),
      `<details><summary>成交明细</summary><ul class="trade-legs">${legs.length ? legs.join('') : '<li>该期未买入股票。</li>'}</ul></details>`
    ];
  });
  return table(['信号日','状态','期间收益','模拟成交'],rows);
}
function allocationDetails() {
  const panel = document.createElement('details');
  panel.className = 'live-card live-section';
  panel.innerHTML = '<summary>同样的股票，怎么分配资金？</summary><div class="allocation-result" role="status"></div>';
  const box = panel.querySelector('.allocation-result');
  let loaded = false;
  let refreshId = 0;
  panel.ontoggle = async () => {
    if (!panel.open || loaded) return;
    loaded = true;
    const id = ++refreshId;
    box.textContent = '正在对照两种分配方法…';
    try {
      const params = new URLSearchParams({horizon});
      if (selectedDate) params.set('date',selectedDate);
      const data = await api('/api/allocation?'+params);
      if (!box.isConnected || id !== refreshId) return;
      if (data.available === false) {box.textContent = data.description;return;}
      const label = data.selected === 'risk' ? '本次验证支持按收益和风险调仓。' : '当前仍采用等权。现有证据尚未达到切换分配方式的条件。';
      const comparisons = [['equal','平均分配'],['risk','按收益和风险分配']].map(([key,name])=>[
        name,escape(pct(data.validation_net_return[key])),escape(drawdown(data.validation_max_drawdown[key]))
      ]);
      box.innerHTML = `<p>${label}</p><p class="dim">独立历史验证 ${escape(data.evaluated.independent)} 期，前瞻验证 ${escape(data.evaluated.forward)} 期，实际仓位不同 ${escape(data.changed_periods)} 期。</p>${table(['分配方式','验证期扣费收益','最大回撤'],comparisons)}`;
    } catch(err) {
      if (box.isConnected && id === refreshId) {
        box.textContent = displayError(err) + ' 收起后可重新展开。';
        loaded = false;
      }
    }
  };
  return panel;
}
const shownReturn = value => Number.isFinite(value) ? pct(value) : '暂无结果';
function comparisonChart(series, benchmarkName) {
  if (series.length < 2 || series.some(row => !Number.isFinite(row.strategy) || !Number.isFinite(row.benchmark))) {
    return '<p class="plot-unavailable">缺少可逐日对齐的收益记录，暂时无法绘图。</p>';
  }
  const values = series.flatMap(row => [row.strategy,row.benchmark]);
  const low = Math.min(0,...values), high = Math.max(0,...values);
  const domain = high === low ? .01 : high - low;
  const bottom = low - domain * .13, top = high + domain * .13;
  const y = value => (top - value) / (top - bottom) * 152;
  const x = index => index * 640 / (series.length - 1);
  const points = key => series.map((row,i) => x(i).toFixed(1) + ',' + y(row[key]).toFixed(1)).join(' ');
  const ticks = high === low ? [0] : [high,low].filter(v => v !== 0 && Math.abs(v) / domain > .12).concat(0);
  const axis = ticks.map(value => `<span style="top:${(y(value)/152*100).toFixed(2)}%">${(value*100).toFixed(1)}%</span>`).join('');
  const grid = ticks.map(value => `<path d="M0 ${y(value).toFixed(2)}H640" class="${value === 0 ? 'base' : 'guide'}"/>`).join('');
  const last = series.at(-1);
  return `<figure class="compare-figure"><figcaption>累计收益走势</figcaption>
    <div class="curve-legend"><span>策略（扣费）</span><span title="${escape(benchmarkName)}">买入持有基准</span></div>
    <div class="curve-plot"><div class="curve-y" aria-hidden="true">${axis}</div><svg viewBox="0 0 640 152" preserveAspectRatio="none" role="img" aria-label="策略与基准从 ${escape(series[0].date)} 至 ${escape(last.date)} 的累计收益走势。逐日数值可在图下查看。">
      ${grid}<polyline class="strategy-line" points="${points('strategy')}"/><polyline class="benchmark-line" points="${points('benchmark')}"/><line class="curve-cursor" x1="640" x2="640" y1="0" y2="152"/></svg></div>
    <div class="curve-x"><time>${escape(series[0].date)}</time><time>${escape(last.date)}</time></div>
    <div class="curve-inspect"><label for="curve-day">逐日查看</label><input id="curve-day" type="range" min="0" max="${series.length-1}" value="${series.length-1}"><output for="curve-day" id="curve-values"></output><button type="button" class="curve-jump-btn" id="curve-jump">查看当期持仓</button></div></figure>`;
}
function bindCurve(series) {
  const input = byId('curve-day');
  if (!input) return;
  const svg = document.querySelector('.curve-plot svg'), cursor = svg.querySelector('.curve-cursor');
  let activeDate = series.at(-1).date;
  const select = index => {
    const row = series[index], position = index*640/(series.length-1);
    activeDate = row.date;
    cursor.setAttribute('x1',position);cursor.setAttribute('x2',position);
    input.value = index;
    const readout = `${row.date}　策略 ${pct(row.strategy)}　基准 ${pct(row.benchmark)}`;
    input.setAttribute('aria-valuetext',readout);
    byId('curve-values').textContent = readout;
  };
  input.oninput = () => select(input.valueAsNumber);
  svg.onpointermove = event => {
    const bounds = svg.getBoundingClientRect();
    const index = Math.round((event.clientX-bounds.left) / bounds.width * (series.length-1));
    select(Math.max(0,Math.min(series.length-1,index)));
  };
  const jump = byId('curve-jump');
  if (jump) {
    const periodsPanel = document.querySelector('.research-periods');
    if (periodsPanel) {
      periodsPanel.addEventListener('keydown', event => {
        if (event.key === 'Escape' && jump.isConnected) {
          event.preventDefault();
          jump.focus();
        }
      });
    }
    jump.onclick = () => {
      const panel = document.querySelector('.research-periods');
      if (!panel) return;
      const rows = Array.from(panel.querySelectorAll('tbody tr[data-signal]'));
      if (!rows.length) return;
      let matched = rows.find(tr => tr.dataset.entry && tr.dataset.entry <= activeDate && (!tr.dataset.end || activeDate <= tr.dataset.end));
      if (!matched) matched = rows.find(tr => tr.dataset.signal <= activeDate);
      if (!matched) matched = rows.at(-1);
      panel.open = true;
      for (const tr of rows) tr.classList.remove('is-active-period');
      matched.classList.add('is-active-period');
      const inner = matched.querySelector('details');
      if (inner) inner.open = true;
      matched.scrollIntoView({behavior:'smooth', block:'nearest'});
      const summaryEl = inner ? inner.querySelector('summary') : panel.querySelector('summary');
      if (summaryEl) summaryEl.focus();
    };
  }
  select(series.length-1);
}
function researchComparison(data) {
  const comparison = data.comparison, panel = document.createElement('section');
  panel.className = 'live-card live-section comparison';
  const selector = `<label>选股策略<select id="research-method">${Object.entries(methods).map(([key,label]) => `<option value="${key}" ${key === method ? 'selected' : ''}>${escape(key === method && key === comparison?.method ? comparison.method_label : label)}</option>`).join('')}</select></label>`;
  panel.innerHTML = `<div class="compare-title"><h2>策略与买入持有的对照</h2>${selector}</div>`;
  const select = panel.querySelector('select');
  select.onchange = () => {method=select.value;setParam('method',method);render();};
  if (!comparison) {
    panel.insertAdjacentHTML('beforeend','<p class="empty-copy">当前服务尚未返回策略与基准的对照记录。</p>');
    return panel;
  }
  const c = comparison;
  const difference = Number.isFinite(c.excess_return) ? (c.excess_return>0 ? '+' : '')+(c.excess_return*100).toFixed(2)+' 个百分点' : '暂无结果';
  const ranked = c.rankings.slice(0,3).map(candidate => `<li><span class="candidate-rank">${escape(candidate.rank)}</span><div><strong>${escape(candidate.name)}</strong> <small>${escape(candidate.code)}</small><p>${escape(candidate.reason)}</p></div></li>`).join('');
  const periods = c.periods.map(period => {
    const link = panelUrl('backtest',period.signal_date,horizon,researchStart ? {method,start:researchStart} : {method});
    const picks = period.picks.map(row => {
      const fills = [];
      if (Number.isFinite(row.entry_price)) fills.push('买入 '+money(row.entry_price));
      if (Number.isFinite(row.exit_price)) fills.push('卖出 '+money(row.exit_price));
      if (Number.isFinite(row.buy_fee) || Number.isFinite(row.sell_fee)) {
        const fee = [row.buy_fee,row.sell_fee].filter(Number.isFinite).reduce((a,b)=>a+b,0);
        fills.push('已扣费用 '+money(fee));
      }
      const selection = row.selection_reason || row.reason;
      if (row.reason !== selection) fills.push(row.reason);
      return `<li><strong>${escape(row.name)}</strong> <small>${escape(row.code)}</small><p>${escape(selection)}</p>${fills.length ? '<p class="dim">'+fills.map(escape).join(' · ')+'</p>' : ''}</li>`;
    }).join('');
    return {
      attrs: ` data-signal="${escape(period.signal_date)}" data-entry="${escape(period.entry_date !== null ? period.entry_date : '')}" data-end="${escape(period.end_date !== null ? period.end_date : '')}"`,
      cells: [
        `<a href="${escape(link)}">${escape(period.signal_date)}</a>`,
        period.entry_date ? escape(period.entry_date) : '—',
        period.end_date ? escape(period.end_date) : '—',
        escape(period.status === 'pending' ? '待进场' : phase[period.status]),
        Number.isFinite(period.net_return) ? pct(period.net_return) : '待结算',
        picks ? `<details><summary>入选理由</summary><ul class="period-picks">${picks}</ul></details>` : '无候选',
      ],
    };
  }).reverse();
  const hasComparison = c.start && c.end;
  const state = {ready:'',partial:'部分区间可核对',unavailable:'当前无法对照'}[c.status];
  const interval = hasComparison ? '对照区间 '+escape(c.start)+' 至 '+escape(c.end) : '';
  const meta = ['历史研究回放',state,interval || (data.asof ? '研究截至 '+escape(data.asof) : ''),'已完成 '+escape(c.completed)+' 期',escape(c.source)].filter(Boolean).join(' · ');
  panel.insertAdjacentHTML('beforeend',`<p class="compare-scope">${meta}</p>
    <dl class="compare-metrics"><div><dt>策略扣费收益</dt><dd>${shownReturn(c.strategy_return)}</dd></div><div><dt>买入持有收益</dt><dd>${shownReturn(c.benchmark_return)}</dd></div><div><dt>超额收益</dt><dd>${difference}</dd></div><div><dt>策略最大回撤</dt><dd>${Number.isFinite(c.max_drawdown) ? drawdown(c.max_drawdown) : '暂无结果'}</dd></div></dl>
    ${c.reason ? `<p class="compare-reason">${escape(c.reason)}</p>` : ''}
    ${c.curve.length ? comparisonChart(c.curve,c.benchmark_name) : ''}
    <div class="compare-source"><strong>对照基准</strong> ${escape(c.benchmark_name)}${Number.isFinite(c.benchmark_drawdown) ? `（基准最大回撤 ${escape(drawdown(c.benchmark_drawdown))}）` : ''}<span>收益包含期末持仓估值。超额收益是策略与基准的收益差，最大回撤是策略从阶段高点到随后低点的最大跌幅。</span>${c.data_notes.map(note => `<span>${escape(note)}</span>`).join('')}</div>
    ${c.assumptions.length || c.rule ? `<details class="research-rules"><summary>交易规则与费用口径</summary>${c.rule ? '<p>'+escape(c.rule)+'</p>' : ''}<ul>${c.assumptions.map(text=>`<li>${escape(text)}</li>`).join('')}</ul>${c.revision ? '<p class="dim">数据版本 '+escape(c.revision)+'</p>' : ''}</details>` : ''}
    ${ranked ? `<details class="research-candidates"><summary>查看${c.rankings_date ? escape(c.rankings_date)+' ' : ''}的策略候选与理由</summary><ol>${ranked}</ol></details>` : ''}
    ${periods.length ? `<details class="research-periods"><summary>查看 ${periods.length} 期研究交易记录</summary>${rowTable(['选股日','进场日','期末','状态','期间扣费收益','研究候选'],periods)}</details>` : ''}
  `);
  return panel;
}

function researchModelLab(data) {
  const panel = document.createElement('details');
  panel.className = 'live-card live-section research-model-panel';
  const asof = data.asof;
  const available = Boolean(asof && data.comparison && data.comparison.status !== 'unavailable');
  if (!available) {
    const emptyMsg = data.comparison && data.comparison.reason ? data.comparison.reason : '请先完成历史研究库采集后再导出训练包。';
    panel.innerHTML = `<summary>三年研究自训与回导</summary><div class="model-lab"><p class="empty-copy">${escape(emptyMsg)}</p></div>`;
    return panel;
  }
  const bundleUrl = '/api/research/model-bundle?' + new URLSearchParams({date:asof,horizon});
  panel.innerHTML = `
    <summary>三年研究自训与回导</summary>
    <div class="model-lab">
      <div class="link-row"><a href="${escape(bundleUrl)}" download>下载研究训练包（ZIP，含笔记本）</a></div>
      <form class="model-form research-score-form">
        <label>研究评分文件（JSON）<input type="file" name="scores" accept=".json,application/json" required></label>
        <button class="btn" type="submit">上传分数并复算</button>
      </form>
      <div class="research-runs" hidden><label>历史实验<select class="run-select"></select></label></div>
      <div class="model-result" role="status"></div>
    </div>`;
  const box = panel.querySelector('.model-result');
  const form = panel.querySelector('form');
  const runsWrap = panel.querySelector('.research-runs');
  const runSelect = panel.querySelector('.run-select');
  let loaded = false;
  let refreshId = 0;

  function renderRun(res) {
    if (res.status !== 'ready') {
      runsWrap.hidden = true;
      box.textContent = '当前截止日与期限下尚无已回导的评分实验。下载训练包运行研究笔记本后，可上传 guanshi-research-scores.json 复算。';
      return;
    }
    runSelect.innerHTML = res.runs.map(run =>
      `<option value="${escape(run.id)}" ${run.id === res.run_id ? 'selected' : ''}>${escape(run.model_name)} · ${escape(run.created.slice(0,19).replace('T',' '))}</option>`
    ).join('');
    runsWrap.hidden = !res.runs.length;
    const m = res.metrics;
    const fmtExcess = val => (val > 0 ? '+' : '') + (val * 100).toFixed(2) + ' 个百分点';
    const hasSettled = Boolean(res.settled_metrics && res.settled_end);
    const sm = res.settled_metrics;
    const compareHeaders = hasSettled
      ? ['方案', `完成期收益（至 ${res.settled_end}）`, `期末收益（至 ${res.end}）`, '最大回撤', '已完成期数']
      : ['方案', '期末扣费收益', '最大回撤', '已完成期数'];
    const compareRows = hasSettled
      ? [
          [escape(res.model_name) + '（上传分数）', escape(pct(sm.model.net_return)), escape(pct(m.model.marked_net_return)), escape(drawdown(m.model.max_drawdown)), escape(m.model.completed + ' 期')],
          ['同样本动量对照', escape(pct(sm.momentum.net_return)), escape(pct(m.momentum.marked_net_return)), escape(drawdown(m.momentum.max_drawdown)), escape(m.momentum.completed + ' 期')],
          ['买入持有 510300', escape(pct(sm.benchmark.net_return)), escape(pct(m.benchmark.marked_net_return)), escape(drawdown(m.benchmark.max_drawdown)), '持续持有']
        ]
      : [
          [escape(res.model_name) + '（上传分数）', escape(pct(m.model.marked_net_return)), escape(drawdown(m.model.max_drawdown)), escape(m.model.completed + ' 期')],
          ['同样本动量对照', escape(pct(m.momentum.marked_net_return)), escape(drawdown(m.momentum.max_drawdown)), escape(m.momentum.completed + ' 期')],
          ['买入持有 510300', escape(pct(m.benchmark.marked_net_return)), escape(drawdown(m.benchmark.max_drawdown)), '持续持有']
        ];
    const rankRows = res.rankings.map(row => [
      escape(row.rank), `${escape(row.name)}<br><small>${escape(row.code)}</small>`, escape(Number(row.score).toFixed(4))
    ]);
    const endpointSummary = hasSettled
      ? `完成期超额（至 ${res.settled_end}）${fmtExcess(sm.excess_return)} · 截至 ${res.end} 账户超额 ${fmtExcess(m.excess_return)} · 尾部空仓 ${res.tail_idle_days} 日`
      : `相对 510300 超额 ${fmtExcess(m.excess_return)}`;
    const sampleAlert = res.sample_sufficiency === 'insufficient' && res.sample_note
      ? `<p class="compare-reason">${escape(res.sample_note)}</p>`
      : '';
    box.innerHTML = `
      <h3>${escape(res.model_name)} · 样本外复算</h3>
      ${sampleAlert}
      <p class="dim">截至 ${escape(res.as_of)}（有效收盘 ${escape(res.end)}） · 训练标签截至 ${escape(res.train_label_through)} · 样本外起点 ${escape(res.evaluation_start)} · 留出信号日 ${escape(res.test_dates.length)} 期 · 训练 ${escape(res.labeled_rows)} 行 / 预测 ${escape(res.prediction_rows)} 行 · ${escape(endpointSummary)}</p>
      ${table(compareHeaders, compareRows)}
      ${rankRows.length ? `<h3>${escape(res.end)} 期末前三</h3>${table(['名次','股票','上传分数'], rankRows)}` : ''}
      <p class="source-id">数据指纹 ${escape(res.dataset_sha256)} · 撮合指纹 ${escape(res.replay_sha256)}</p>
      <p class="dim">${escape(res.notes)}</p>`;
  }

  async function loadRun(runId = null, resetLoadedOnError = false) {
    const id = ++refreshId;
    try {
      const params = new URLSearchParams({date:asof,horizon});
      if (runId) params.set('id', runId);
      const res = await api('/api/research/model?' + params);
      if (!box.isConnected || id !== refreshId) return;
      renderRun(res);
    } catch (err) {
      if (!box.isConnected || id !== refreshId) return;
      box.textContent = displayError(err) + (resetLoadedOnError ? ' 收起后可重新展开。' : '');
      if (resetLoadedOnError) loaded = false;
    }
  }

  panel.ontoggle = async () => {
    if (!panel.open || loaded) return;
    loaded = true;
    box.textContent = '正在读取历史实验…';
    await loadRun(null, true);
  };

  runSelect.onchange = async () => {
    box.textContent = '正在切换实验记录…';
    await loadRun(runSelect.value, false);
  };

  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    const file = form.elements.scores.files[0];
    if (!file || button.disabled) return;
    if (file.size > 4_000_000) { box.textContent = '评分文件超过 4 MB 上限。'; return; }
    button.disabled = true;
    const id = ++refreshId;
    box.textContent = '正在按本地行情复算上传分数…';
    try {
      const payload = JSON.parse(await file.text());
      const saved = await api('/api/research/model', 'POST', payload);
      if (!box.isConnected || id !== refreshId) return;
      form.reset();
      loaded = true;
      renderRun(saved);
      notice('已完成上传分数的本地复算并保存实验记录。');
    } catch (err) {
      if (box.isConnected && id === refreshId) {
        box.textContent = err instanceof SyntaxError ? '文件不是有效的研究评分 JSON。' : displayError(err);
      }
    } finally {
      if (button.isConnected && id === refreshId) button.disabled = false;
    }
  };
  return panel;
}

function walkForwardLab(data) {
  const panel = document.createElement('details');
  panel.className = 'live-card live-section walk-forward-panel';
  const asof = data.asof;
  const available = Boolean(asof && data.comparison && data.comparison.status !== 'unavailable');
  if (!available) {
    panel.innerHTML = '<summary>滚动样本外与因子消融</summary><div class="wf-result"><p class="empty-copy">请先完成历史研究库采集后再运行滚动样本外评估。</p></div>';
    return panel;
  }
  panel.innerHTML = '<summary>滚动样本外与因子消融</summary><div class="wf-result" role="status"></div>';
  const box = panel.querySelector('.wf-result');
  let loaded = false;
  let refreshId = 0;
  const fmtPp = v => Number.isFinite(v) ? `${v > 0 ? '+' : ''}${(v * 100).toFixed(2)} 个百分点` : '—';
  panel.ontoggle = async () => {
    if (!panel.open || loaded) return;
    loaded = true;
    const id = ++refreshId;
    box.textContent = '正在计算分折样本外、因子消融与退出对照…';
    try {
      const res = await api('/api/research/walk-forward?' + new URLSearchParams({date: asof, horizon}));
      if (!box.isConnected || id !== refreshId) return;
      const foldRows = res.folds.map(f => [
        escape(`第 ${f.fold} 折`),
        escape(f.train_label_through),
        escape(`${f.eval_start} ~ ${f.settled_end}`),
        escape(f.regime),
        escape((f.fill_rate * 100).toFixed(0) + '%'),
        escape(pct(f.net_return)),
        escape(f.rank_ridge_return === null ? '—' : pct(f.rank_ridge_return)),
        escape(pct(f.momentum_return)),
        escape(pct(f.benchmark_return)),
        escape(fmtPp(f.excess_return)),
        escape(drawdown(f.max_drawdown)),
      ]);
      const armRows = res.arms.map(a => [
        escape(a.label),
        escape(`${a.beat_benchmark_folds}/${a.folds}`),
        escape(`折均 ${(a.mean_fill_rate * 100).toFixed(1)}% / 合计 ${(a.pooled_fill_rate * 100).toFixed(1)}%（${a.filled_legs}/${a.planned_legs}）`),
        escape(pct(a.mean_net_return)),
        escape(pct(a.mean_benchmark_return)),
        escape(fmtPp(a.mean_excess_return)),
        escape(drawdown(a.worst_drawdown)),
      ]);
      const valRows = res.valuation_slices.map(v => [
        escape(v.bucket),
        escape(`${v.matured_count}/${v.total_count}`),
        escape(v.mean_excess === null ? '样本不足' : pct(v.mean_excess)),
      ]);
      const ec = res.exit_comparison;
      const exitRows = [
        [`固定到期（完整折 ${ec.signal_count} 期）`, ec.fixed_exit],
        [`10%回撤止损（完整折 ${ec.signal_count} 期）`, ec.drawdown_stop_10pct],
      ].filter(([, item]) => item !== null && item.status !== 'incomplete').map(([label, item]) => [
        escape(label),
        escape(pct(item.net_return)),
        escape(pct(item.benchmark_return)),
        escape(fmtPp(item.excess_return)),
        escape(drawdown(item.max_drawdown)),
        escape(item.stopped_legs + ' 笔'),
        escape(item.deferred_exit_events + ' 次'),
      ]);
      const cont = ec.all_scheduled_continuous;
      if (cont && cont.fixed_exit && cont.fixed_exit.status === 'incomplete') {
        exitRows.push([
          escape(`全计划连续账户（${cont.signal_count} 期）`),
          '未完成',
          '—',
          '—',
          '—',
          '—',
          escape(`截断于 ${cont.fixed_exit.last_markable_date}`),
        ]);
      }
      const diag = res.diagnostics;
      const icCnts = diag && diag.rank_ic_signal_counts ? diag.rank_ic_signal_counts : {};
      const icEntries = diag && diag.rank_ic_by_arm
        ? Object.entries(diag.rank_ic_by_arm).filter(([, v]) => Number.isFinite(v)).map(([k, v]) => `${k} ${(v > 0 ? '+' : '') + v.toFixed(4)}(n=${icCnts[k]})`).join(' · ')
        : '';
      const ewMean = diag && diag.equal_weight_benchmark && Number.isFinite(diag.equal_weight_benchmark.mean_fold_return)
        ? pct(diag.equal_weight_benchmark.mean_fold_return)
        : '—';
      const incompleteNote = Array.isArray(res.incomplete_folds) && res.incomplete_folds.length
        ? `<p class="compare-reason">另有 ${escape(res.incomplete_folds.length)} 折因缺报价或未结清未计入折均值（全计划 ${escape(diag.scheduled_signals)} 期 / 完整折 ${escape(diag.independent_signals)} 期）：${escape(res.incomplete_folds.map(x => `第${x.fold}折(${x.reason})`).join('；'))}</p>`
        : '';
      box.innerHTML = `
        <p class="dim">截至 ${escape(res.effective_end)} · ${escape(horizons[res.horizon])}观察期 · ${escape(res.folds.length)} 完整折（完整折 ${escape(diag ? diag.independent_signals : 0)} / 全计划 ${escape(diag ? diag.scheduled_signals : 0)} 信号 · 锚定 252 日最小训练窗）</p>
        ${stats([
          ['完整/计划信号', `${diag ? diag.independent_signals : 0}/${diag ? diag.scheduled_signals : 0} 期`],
          ['Rank IC（完整折）', icEntries !== '' ? icEntries : '—'],
          ['本地等权折均', ewMean],
          ['退出共同估值日', ec.common_end ? ec.common_end : '—'],
        ])}
        ${incompleteNote}
        <h3>分折滚动样本外（6因子 / 截面排名Ridge / 动量）</h3>
        ${table(['折次','训练截至','评估区间','市场状态','成交率','6因子','Rank-Ridge','动量','510300','6因子超额','最大回撤'], foldRows)}
        <h3>单因子、留一消融与挑战方案对照（折内共用 510300 终点）</h3>
        ${table(['方案','跑赢基准','成交率（折均/合计）','折均收益','同期510300','折均超额','最深回撤'], armRows)}
        <h3>事前截面估值分桶（PE_TTM）</h3>
        ${table(['估值分组','成熟/总样本','平均超额'], valRows)}
        <p class="dim">${escape(res.valuation_note)}</p>
        <h3>同信号退出规则对照（${escape(ec.signal_count)} 期 · 共同估值日 ${escape(ec.common_end ? ec.common_end : '—')}）</h3>
        ${table(['退出规则','扣费收益','同期510300','相对超额','最大回撤','止损笔数','跌停顺延'], exitRows)}
        <p class="dim">${escape(ec.note)}</p>`;
    } catch (err) {
      if (box.isConnected && id === refreshId) {
        box.textContent = displayError(err) + ' 收起后可重新展开。';
        loaded = false;
      }
    }
  };
  return panel;
}

function renderPerformance(data, mode) {
  const isAuto = mode === 'auto';
  if (!isAuto && data.asof) byId('research-date').value = data.asof;
  const records = data.records.map(row=>[escape(row.date),escape(Object.hasOwn(phase,row.detail) ? phase[row.detail] : row.detail)]);
  const container = byId('screen');
  const metrics = [
    ['已登记',data.periods+' 期'],['已完成',data.completed+' 期'],
    [isAuto ? '账本扣费收益' : '已结扣费收益',pct(data.net_return)],['最大回撤',drawdown(data.max_drawdown)]
  ];
  container.innerHTML = `
    <section class="live-card live-section">
      <h2>${isAuto ? '策略运行记录' : '冻结日报的历史检验'}</h2>
      ${isAuto ? '' : `<p class="frozen-intro">${data.archive_through ? '最近一期日报 '+escape(data.archive_through)+'。' : ''}以下记录按各日报当时封存的名单和规则计算，保留当时的判断。</p>`}
      ${stats(metrics)}
      <p class="dim">${escape(data.description)}</p>
    </section>
    <section class="live-card">
      <h2>${isAuto ? '逐日记录' : '冻结日报逐期记录'}</h2>
      ${!isAuto && data.details && data.details.periods.length
        ? periodTable(data.details.periods)
        : records.length ? table(['归档日','结果'],records) : '<p class="empty-copy">此观察期暂无记录。</p>'}
    </section>`;
  if (!isAuto) {
    container.prepend(researchComparison(data));
    if (data.comparison) bindCurve(data.comparison.curve);
    container.append(researchModelLab(data));
    container.append(walkForwardLab(data));
    container.append(allocationDetails());
  }
}
function renderAccount(data) {
  const weights = Object.hasOwn(data, 'position_weights') ? data.position_weights : {};
  const capPct = typeof data.position_cap_pct === 'number' ? data.position_cap_pct : 25;
  const positions = data.positions.map(s => {
    const w = Object.hasOwn(weights, s.code) ? weights[s.code] : null;
    const costTxt = w ? escape(money(w.cost)) : '—';
    const weightTxt = w && w.actual_weight !== null
      ? escape((w.actual_weight * 100).toFixed(2) + '%') + (w.over_cap ? ' <span class="over-cap-tag">超上限</span>' : '')
      : '暂无估值';
    return [
      `<strong>${escape(s.name)}</strong><br><small>${escape(s.code)}</small>`,
      escape(s.quantity),
      escape(s.available),
      costTxt,
      escape(money(s.market_value)),
      weightTxt,
      `<button class="text-btn" type="button" data-sell="${escape(s.code)}" ${appStatus.order_open ? '' : 'disabled'}>模拟卖出</button>`,
    ];
  });
  const orders = data.orders.map(s=>[escape(s.submitted_date),escape(s.code),s.side === 'buy'?'买入':'卖出',escape(s.quantity),escape(orderStatus[s.status]),escape(s.message),s.status === 'pending' ? `<button class="text-btn" type="button" data-cancel="${escape(s.id)}">撤单</button>`:'']);
  const openCopy = appStatus.order_deadline
    ? `据最新日报 ${escape(appStatus.latest)} 提交，可提交至 ${escape(appStatus.order_deadline)}（上海时间），开盘后归档核对成交。`
    : `据最新日报 ${escape(appStatus.latest)} 提交，后续交易日归档后核对成交。`;
  const closedCopy = appStatus.order_window_note
    ? escape(appStatus.order_window_note)
    : (appStatus.latest ? '当前委托窗口已关闭。收盘后的最新实时归档可以提交下一交易日的模拟委托。' : '等待首次盘后实时归档后即可提交委托。');
  const pnl = Object.hasOwn(data, 'pnl_breakdown') ? data.pnl_breakdown : null;
  const corpActions = Array.isArray(data.corporate_actions) ? data.corporate_actions : [];
  const corpRows = corpActions.map(ca => [
    escape(ca.ex_date),
    escape(ca.code),
    escape(money(ca.cash_per_10)),
    escape(`送 ${ca.bonus_per_10} / 转 ${ca.transfer_per_10}`),
    escape(ca.pay_date ? ca.pay_date : '当日'),
    escape(ca.tax === null ? '待核实' : money(ca.tax)),
    escape(ca.source_note),
  ]);
  const asofBadge = data.as_of ? ` <small class="asof-badge">截至 ${escape(data.as_of)}</small>` : '';
  const pnlStats = pnl ? stats([
    ['未实现价差', money(pnl.unrealized_capital_gain)],
    ['已到账红利', money(pnl.settled_dividends)],
    ['净应收红利', money(pnl.net_receivable_dividends)],
    ['已扣红利税', money(pnl.deducted_taxes)],
    ['累计手续费', money(pnl.total_fees)],
  ]) : '';
  byId('screen').innerHTML = `<section class="live-card live-section"><h2>我的虚拟资金${asofBadge}</h2>${stats([['总资产',money(data.total_assets)],['现金余额',money(data.cash)],['可用现金',money(data.available_cash)]])}${pnlStats}<h3>下一交易日开盘委托</h3>${appStatus.order_open ? `<p class="dim">${openCopy}</p><form class="order-form" id="order-form"><label>股票代码<input id="order-code" name="code" required placeholder="sh.600000" pattern="(sh|sz)[.][0-9]{6}" title="使用 sh.600000 或 sz.000001 格式" value="${escape(orderCode)}"></label><label>方向<select id="order-side"><option value="buy">买入</option><option value="sell">卖出</option></select></label><label>数量（股）<input id="quantity" type="number" value="100" min="1" step="1" required></label><button class="btn primary" type="submit">提交模拟委托</button></form><p class="feedback-error" id="form-error" role="alert" hidden></p>` : `<p class="empty-copy">${closedCopy}</p>`}</section>
  <section class="live-card live-section"><h2>当前持仓</h2>${positions.length ? table(['股票','持有股数','可卖股数','成本','市值',`占总资产（上限${capPct}%）`,'操作'],positions) : '<p class="empty-copy">尚无持仓。</p>'}</section>
  <details class="live-card live-section corp-actions-panel"><summary>公司行动对账（${escape(corpActions.length)} 条）</summary>${corpRows.length ? table(['除权日','股票','每10股派现','每10股送/转','到账日','代扣税额','公告来源'], corpRows) : '<p class="empty-copy">尚未录入分红送转公告记录。</p>'}<form class="corp-form" id="corp-form"><label>代码<input name="code" required pattern="(sh|sz)[.][0-9]{6}" placeholder="sz.002594"></label><label>除权日<input name="ex_date" type="date" required></label><label>每10股派现(元)<input name="cash_per_10" type="number" step="0.01" min="0" value="0"></label><label>每10股送股<input name="bonus_per_10" type="number" step="0.01" min="0" value="0"></label><label>每10股转增<input name="transfer_per_10" type="number" step="0.01" min="0" value="0"></label><label>到账日<input name="pay_date" type="date"></label><label>代扣税额(元，可留空)<input name="tax" type="number" step="0.01" min="0" placeholder="卖出后可补登"></label><label>公告来源<input name="source_note" required placeholder="例如：2025年度权益分派实施公告"></label><button class="btn" type="submit">登记对账</button></form><p class="feedback-error" id="corp-error" role="alert" hidden></p></details>
  <section class="live-card live-section"><h2>委托记录</h2>${orders.length ? table(['委托日','股票','方向','股数','状态','结果','操作'],orders) : '<p class="empty-copy">尚无委托记录。</p>'}</section>`;
  const corpForm = byId('corp-form');
  if (corpForm) {
    corpForm.onsubmit = async event => {
      event.preventDefault();
      const submit = corpForm.querySelector('[type=submit]'), errEl = byId('corp-error');
      if (submit.disabled) return;
      submit.disabled = true; errEl.hidden = true;
      const fd = new FormData(corpForm);
      const taxRaw = String(fd.get('tax')).trim();
      const payload = {
        code: String(fd.get('code')).trim(),
        ex_date: String(fd.get('ex_date')),
        cash_per_10: Number(fd.get('cash_per_10')),
        bonus_per_10: Number(fd.get('bonus_per_10')),
        transfer_per_10: Number(fd.get('transfer_per_10')),
        tax: taxRaw === '' ? null : Number(taxRaw),
        source_note: String(fd.get('source_note')).trim(),
      };
      const payVal = String(fd.get('pay_date')).trim();
      if (payVal) payload.pay_date = payVal;
      try {
        await api('/api/corporate-actions', 'POST', payload);
        notice('公司行动已登记并完成账本对账。');
        await render();
      } catch (err) {
        errEl.textContent = displayError(err);
        errEl.hidden = false;
        submit.disabled = false;
      }
    };
  }
  if (appStatus.order_open) {
    byId('order-side').value = orderSide;
    byId('order-form').onsubmit = async event => {
      event.preventDefault();
      const form = event.currentTarget, submit = form.querySelector('[type=submit]'), error = byId('form-error');
      if (submit.disabled) return;
      submit.disabled=true;error.hidden=true;
      orderCode=byId('order-code').value.trim();orderSide=byId('order-side').value;
      try {await api('/api/orders','POST',{code:orderCode,side:orderSide,quantity:byId('quantity').valueAsNumber,report_date:appStatus.latest});notice('模拟委托已提交。');await render();}
      catch(err){error.textContent=displayError(err);error.hidden=false;submit.disabled=false;}
    };
  }
  for (const btn of document.querySelectorAll('[data-sell]')) btn.onclick=()=>{
    byId('order-code').value=btn.dataset.sell;byId('order-side').value='sell';byId('quantity').focus();
  };
  for (const btn of document.querySelectorAll('[data-cancel]')) btn.onclick=async()=>{
    btn.disabled=true;
    try {await api('/api/orders/'+encodeURIComponent(btn.dataset.cancel)+'/cancel','POST',{});notice('已撤销模拟委托。');await render();}
    catch(err){notice(displayError(err));btn.disabled=false;}
  };
}
function renderModels(cfg, adminData = null) {
  const typeNames = {gemini: 'Gemini API', openai_compat: 'OpenAI 兼容', ollama: '本机 Ollama'};
  const screen = byId('screen');
  let editingId = null;

  if (cfg.can_manage === false) {
    screen.innerHTML = `<section class="live-card member-readonly">
      <div class="compare-title"><h2>当前研究助手</h2><span class="llm-badge active">${escape(cfg.active_mode)}</span></div>
      <p class="dim">${escape(cfg.privacy_note)}</p>
      <p class="dim">您的自选股、模拟账户与复盘日志均保存在独立个人空间中；全局模型接口与成员邀请码由管理员统一维护。</p>
    </section>`;
    return;
  }

  let latestAdmin = adminData;

  function renderAdminSection(container) {
    if (!latestAdmin || !container) return;
    const isOpen = latestAdmin.registration_open;
    const rows = latestAdmin.users.map(u => [
      `<strong>${escape(u.display_name)}</strong>`,
      escape(u.email),
      u.role === 'admin' ? '<span class="llm-badge active">管理员</span>' : '<span class="llm-badge">成员</span>',
      escape(u.created_at.slice(0, 16).replace('T', ' ')),
      escape(u.last_login_at ? u.last_login_at.slice(0, 16).replace('T', ' ') : '—'),
    ]);
    container.innerHTML = `<section class="live-card admin-access-card">
      <div class="compare-title">
        <h2>成员准入与邀请码</h2>
        <span class="llm-badge ${isOpen ? 'active' : ''}">${isOpen ? '凭邀请码开放注册' : '已暂停新用户注册'}</span>
      </div>
      <div class="invite-bar">
        <div class="invite-meta">
          <span class="dim">当前注册邀请码</span>
          <code class="invite-code-value" id="admin-invite-code">${escape(latestAdmin.invite_code)}</code>
        </div>
        <div class="admin-ops">
          <button type="button" class="btn" id="admin-copy-invite">复制邀请码</button>
          <button type="button" class="btn" id="admin-rotate-invite">更换邀请码</button>
          <button type="button" class="btn ${isOpen ? '' : 'primary'}" id="admin-toggle-reg">${isOpen ? '暂停新注册' : '重新开放注册'}</button>
        </div>
      </div>
      <h3>已注册成员（${latestAdmin.users.length}）</h3>
      ${table(['称呼', '邮箱', '角色', '注册时间 (UTC)', '最近登录 (UTC)'], rows)}
    </section>`;

    byId('admin-copy-invite').onclick = async () => {
      try {
        await navigator.clipboard.writeText(latestAdmin.invite_code);
        notice('已复制注册邀请码。');
      } catch (_) {
        notice(`当前邀请码：${latestAdmin.invite_code}`);
      }
    };
    byId('admin-rotate-invite').onclick = async () => {
      const btn = byId('admin-rotate-invite');
      btn.disabled = true;
      try {
        latestAdmin = await api('/api/auth/admin', 'POST', {rotate_invite: true});
        notice('已生成新邀请码，旧邀请码立即失效。');
        renderAdminSection(container);
      } catch (err) {
        notice(displayError(err));
        btn.disabled = false;
      }
    };
    byId('admin-toggle-reg').onclick = async () => {
      const btn = byId('admin-toggle-reg');
      btn.disabled = true;
      try {
        const nextMode = latestAdmin.registration_open ? 'closed' : 'invite';
        latestAdmin = await api('/api/auth/admin', 'POST', {registration_mode: nextMode});
        notice(nextMode === 'invite' ? '已开放凭邀请码注册。' : '已暂停新用户注册。');
        renderAdminSection(container);
      } catch (err) {
        notice(displayError(err));
        btn.disabled = false;
      }
    };
  }

  function buildUi(state) {
    if (appStatus) {
      appStatus.assistant_mode = state.active_mode;
      appStatus.active_provider_id = state.active_id;
    }
    const cliWarn = state.cli_override
      ? `<p class="feedback-error">当前启动命令指定了 <code>--local-model ${escape(state.cli_override)}</code>，优先于网页模型配置；去掉该参数后网页切换立即生效。</p>`
      : '';
    const offlineActive = !state.active_id && !state.cli_override;
    const rowsHtml = state.providers.map(p => {
      const keyTxt = p.type === 'ollama'
        ? '本机免密钥'
        : p.has_api_key
          ? `已存密钥 ${escape(p.api_key_masked)}`
          : p.env_key_present
            ? `环境变量 ${escape(p.api_key_env)} 已就绪`
            : (p.api_key_env ? `待填密钥或设置 ${escape(p.api_key_env)}` : '待填密钥');
      const keyClass = p.key_ready ? 'ok' : 'warn';
      const activeTag = p.is_active ? '<span class="llm-badge active">使用中</span>' : '';
      return `<article class="llm-provider-row" data-pid="${escape(p.id)}">
        <div class="llm-provider-main">
          <div class="llm-provider-title"><strong>${escape(p.label)}</strong><span class="llm-badge">${escape(typeNames[p.type] || p.type)}</span>${activeTag}</div>
          <p class="dim">${escape(p.model)} · ${escape(p.base_url)}</p>
          <p class="llm-key-state ${keyClass}">${keyTxt}</p>
          <p class="llm-row-status" role="status"></p>
        </div>
        <div class="llm-provider-ops">
          ${p.is_active ? '' : `<button type="button" class="btn primary" data-llm-activate="${escape(p.id)}">启用</button>`}
          <button type="button" class="btn" data-llm-test="${escape(p.id)}">测试</button>
          <button type="button" class="btn" data-llm-edit="${escape(p.id)}">编辑</button>
          <button type="button" class="btn" data-llm-delete="${escape(p.id)}">删除</button>
        </div>
      </article>`;
    }).join('');

    const presetOpts = state.presets.map(pr =>
      `<option value="${escape(pr.preset)}">${escape(pr.label)}</option>`
    ).join('');

    screen.innerHTML = `<div class="llm-grid">
      <section class="live-card">
        <div class="compare-title"><h2>当前助手与已配置模型</h2><span class="llm-badge active">${escape(state.active_mode)}</span></div>
        ${cliWarn}
        <div class="llm-provider-list">
          <article class="llm-provider-row">
            <div class="llm-provider-main">
              <div class="llm-provider-title"><strong>内置离线研究工具</strong><span class="llm-badge">默认 · 免费</span>${offlineActive ? '<span class="llm-badge active">使用中</span>' : ''}</div>
              <p class="dim">纯本机规则解析与只读查数，零延迟、不联网。</p>
            </div>
            <div class="llm-provider-ops">
              ${offlineActive ? '' : '<button type="button" class="btn" data-llm-activate="">切回离线</button>'}
            </div>
          </article>
          ${rowsHtml || '<p class="dim llm-empty">尚未添加外部模型。可在右侧选择 Gemini（Ultra 赠金）、DeepSeek、OpenAI 或自定义兼容接口。</p>'}
        </div>
      </section>
      <section class="live-card">
        <h2 id="llm-form-title">添加模型 Provider</h2>
        <form id="llm-form" autocomplete="off">
          <div class="llm-form-grid">
            <label class="llm-span-2">快捷模板
              <select id="llm-preset">${presetOpts}</select>
            </label>
            <label>显示名称<input id="llm-label" name="label" maxlength="60" required placeholder="例如 Google Gemini"></label>
            <label>配置标识<input id="llm-id" name="id" maxlength="40" required pattern="[a-z0-9][a-z0-9_\-]{0,39}" placeholder="例如 gemini-ultra"></label>
            <label>协议类型
              <select id="llm-type" name="type">
                <option value="gemini">Gemini API（Google 原生）</option>
                <option value="openai_compat">OpenAI 兼容（DeepSeek / OpenAI / 千问 / 自定义）</option>
                <option value="ollama">本机 Ollama</option>
              </select>
            </label>
            <label>模型名称<input id="llm-model" name="model" maxlength="120" required placeholder="例如 gemini-3.5-flash-lite"></label>
            <label class="llm-span-2">接口地址（Base URL）<input id="llm-url" name="base_url" maxlength="240" required placeholder="https://generativelanguage.googleapis.com/v1beta"></label>
            <label>API Key（本机保存）<input id="llm-key" name="api_key" type="password" autocomplete="new-password" placeholder="填写密钥；编辑时留空则保留原密钥"></label>
            <label>或读取环境变量名<input id="llm-env" name="api_key_env" maxlength="64" placeholder="例如 GEMINI_API_KEY"></label>
          </div>
          <label class="llm-clear-wrap" id="llm-clear-wrap" hidden><input type="checkbox" id="llm-clear-key"> 清除已保存的 API Key（改用环境变量）</label>
          <div class="llm-actions">
            <button type="button" class="btn" id="llm-test-btn">测试连接</button>
            <button type="submit" class="btn primary" data-activate="1">保存并启用</button>
            <button type="submit" class="btn" data-activate="0">仅保存</button>
            <button type="button" class="btn" id="llm-reset-btn">重置</button>
          </div>
          <p id="llm-form-status" class="llm-form-status" role="status"></p>
        </form>
        <p class="dim llm-privacy">${escape(state.privacy_note)}</p>
      </section>
    </div>
    <div id="admin-access-slot"></div>`;
    renderAdminSection(byId('admin-access-slot'));

    const form = byId('llm-form');
    const presetSel = byId('llm-preset');
    const formStatus = byId('llm-form-status');
    const clearWrap = byId('llm-clear-wrap');
    const clearBox = byId('llm-clear-key');

    function applyPreset(presetKey) {
      const pr = state.presets.find(item => item.preset === presetKey);
      if (!pr) return;
      editingId = null;
      byId('llm-form-title').textContent = '添加模型 Provider';
      byId('llm-id').readOnly = false;
      byId('llm-id').value = pr.id;
      byId('llm-label').value = pr.label;
      byId('llm-type').value = pr.type;
      byId('llm-model').value = pr.model;
      byId('llm-url').value = pr.base_url;
      byId('llm-env').value = pr.api_key_env;
      byId('llm-key').value = '';
      clearBox.checked = false;
      clearWrap.hidden = true;
      formStatus.textContent = '';
    }

    function loadIntoForm(provider) {
      editingId = provider.id;
      byId('llm-form-title').textContent = '编辑模型 Provider';
      byId('llm-id').value = provider.id;
      byId('llm-id').readOnly = true;
      byId('llm-label').value = provider.label;
      byId('llm-type').value = provider.type;
      byId('llm-model').value = provider.model;
      byId('llm-url').value = provider.base_url;
      byId('llm-env').value = provider.api_key_env || '';
      byId('llm-key').value = '';
      clearBox.checked = false;
      clearWrap.hidden = !provider.has_api_key;
      formStatus.textContent = provider.has_api_key ? `当前已保存密钥 ${provider.api_key_masked}，留空将保持不变。` : '';
      byId('llm-label').focus();
    }

    function readFormPayload(activate) {
      const body = {
        id: byId('llm-id').value.trim().toLowerCase(),
        label: byId('llm-label').value.trim(),
        type: byId('llm-type').value,
        model: byId('llm-model').value.trim(),
        base_url: byId('llm-url').value.trim(),
        api_key_env: byId('llm-env').value.trim(),
      };
      const keyVal = byId('llm-key').value.trim();
      if (keyVal) body.api_key = keyVal;
      if (clearBox.checked) body.clear_api_key = true;
      if (activate !== undefined) body.activate = activate;
      return body;
    }

    applyPreset('gemini');
    presetSel.onchange = () => applyPreset(presetSel.value);
    byId('llm-reset-btn').onclick = () => applyPreset(presetSel.value);

    byId('llm-test-btn').onclick = async () => {
      const btn = byId('llm-test-btn');
      btn.disabled = true;
      formStatus.textContent = '正在测试接口连通性…';
      try {
        const res = await api('/api/llm-config/test', 'POST', readFormPayload(undefined));
        formStatus.textContent = `连接成功：${res.model}（${res.latency_ms} ms，回复：${res.reply}）`;
      } catch (err) {
        formStatus.textContent = `连接失败：${displayError(err)}`;
      } finally {
        btn.disabled = false;
      }
    };

    form.onsubmit = async event => {
      event.preventDefault();
      const submitter = event.submitter;
      const activate = submitter && submitter.dataset.activate === '1';
      const buttons = Array.from(form.querySelectorAll('button'));
      buttons.forEach(b => { b.disabled = true; });
      formStatus.textContent = '正在保存配置…';
      try {
        const updated = await api('/api/llm-config/providers', 'POST', readFormPayload(activate));
        notice(activate ? '已保存并切换当前模型。' : '已保存模型配置。');
        buildUi(updated);
      } catch (err) {
        formStatus.textContent = displayError(err);
        buttons.forEach(b => { b.disabled = false; });
      }
    };

    for (const btn of screen.querySelectorAll('[data-llm-activate]')) {
      btn.onclick = async () => {
        btn.disabled = true;
        const pid = btn.dataset.llmActivate || null;
        try {
          const updated = await api('/api/llm-config/active', 'POST', {id: pid});
          notice(pid ? `已切换至 ${updated.active_mode}` : '已切回内置离线研究工具。');
          buildUi(updated);
        } catch (err) {
          notice(displayError(err));
          btn.disabled = false;
        }
      };
    }

    for (const btn of screen.querySelectorAll('[data-llm-test]')) {
      btn.onclick = async () => {
        const pid = btn.dataset.llmTest;
        const rowEl = btn.closest('.llm-provider-row');
        const statusEl = rowEl ? rowEl.querySelector('.llm-row-status') : null;
        btn.disabled = true;
        if (statusEl) statusEl.textContent = '正在测试连接…';
        try {
          const res = await api('/api/llm-config/test', 'POST', {id: pid});
          if (statusEl) statusEl.textContent = `连接正常（${res.latency_ms} ms，回复：${res.reply}）`;
        } catch (err) {
          if (statusEl) statusEl.textContent = `测试失败：${displayError(err)}`;
        } finally {
          btn.disabled = false;
        }
      };
    }

    for (const btn of screen.querySelectorAll('[data-llm-edit]')) {
      btn.onclick = () => {
        const found = state.providers.find(p => p.id === btn.dataset.llmEdit);
        if (found) loadIntoForm(found);
      };
    }

    for (const btn of screen.querySelectorAll('[data-llm-delete]')) {
      btn.onclick = async () => {
        const pid = btn.dataset.llmDelete;
        btn.disabled = true;
        try {
          const updated = await api('/api/llm-config/providers/' + encodeURIComponent(pid), 'DELETE');
          notice('已删除模型配置。');
          buildUi(updated);
        } catch (err) {
          notice(displayError(err));
          btn.disabled = false;
        }
      };
    }
  }

  buildUi(cfg);
}

async function render(refresh=false) {
  const seq = ++generation;
  const current = page();
  document.title = pages[current][0] + ' · 观市';
  byId('title').textContent = pages[current][0];
  byId('subtitle').textContent = pages[current][1];
  for (const a of document.querySelectorAll('.live-nav a')) {
    if (a.hash === '#'+current) a.setAttribute('aria-current','page'); else a.removeAttribute('aria-current');
  }
  const screen = byId('screen');
  screen.setAttribute('aria-busy','true');
  screen.innerHTML = '<p class="loading" role="status">正在读取研究记录…</p>';
  byId('toolbar').hidden=true;byId('attempt').hidden=true;
  try {
    const authed = await ensureSession();
    if (!authed || seq !== generation) return;
    if (!appStatus || refresh) {
      const status = await api('/api/status');
      if (seq!==generation) return;
      appStatus = status;
    }
    const attempt = appStatus.last_attempt;
    const runtime = appStatus.runtime;
    const missed = Array.isArray(appStatus.missed_days) ? appStatus.missed_days : [];
    const affected = appStatus.affected_orders;
    const stageLabels = {
      calendar: '同步交易日历',
      backfill_missed: '回补漏跑交易日',
      collect_today: '当日盘后采集',
      refresh_pools: '刷新扩展名单',
      research_update: '追加历史研究库',
    };
    const notices = [];
    if (current === 'report' && missed.length) {
      const orderNote = affected && affected.total > 0
        ? `；受影响待处理委托 ${affected.total} 笔（手动 ${affected.manual_pending} / 自动 ${affected.auto_pending}），回补时将保守失效且不补算成交。`
        : '；定时服务恢复后将按时间顺序回补（历史回补不补算模拟成交）。';
      notices.push(`<details open><summary>检测到 ${missed.length} 个漏跑交易日（${escape(missed[0])}${missed.length > 1 ? ' 至 ' + escape(missed[missed.length - 1]) : ''}）</summary><p>漏跑日期：${escape(missed.join('、'))}${escape(orderNote)}</p></details>`);
    }
    if (current === 'report' && runtime && runtime.status === 'failed') {
      const stageTxt = Object.hasOwn(stageLabels, runtime.stage) ? stageLabels[runtime.stage] : '盘后任务';
      const retryTxt = runtime.next_retry_at ? ` · 下次重试 ${escape(runtime.next_retry_at.slice(0, 16).replace('T', ' '))}` : '';
      const dayPrefix = runtime.day ? escape(runtime.day) + ' · ' : '';
      const msgTxt = runtime.message ? escape(runtime.message) : '任务执行异常，请稍后重试。';
      notices.push(`<details><summary>${dayPrefix}${escape(stageTxt)}失败${retryTxt}</summary><p>${msgTxt}</p></details>`);
    } else if (current === 'report' && attempt && ['failed','running'].includes(attempt.status) &&
        (selectedDate ? attempt.date === selectedDate : !appStatus.latest || attempt.date >= appStatus.latest)) {
      const label = attempt.status === 'failed' ? '这次采集未完成' : '正在取得收盘数据';
      notices.push(`<details><summary>${escape(attempt.date)} · ${label}</summary><p>${escape(attempt.message)}</p></details>`);
    }
    if (notices.length) {
      byId('attempt').innerHTML = notices.join('');
      byId('attempt').hidden = false;
    }
    if (current === 'report' && !selectedDate) selectedDate=appStatus.latest;
    toolbar(current);
    if (current === 'report' && !selectedDate) {
      screen.innerHTML = empty('等待第一份盘后日报','数据采集并完成筛选后，归档结果会出现在这里。已有的日报可以按日期回看。');
      const poolArea=document.createElement('div');
      screen.append(poolArea);showPools(poolArea,{date:new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date())},horizon);return;
    }
    if (current === 'watch') {
      const [watchData, decisionData] = await Promise.all([api('/api/watchlist'), api('/api/decisions')]);
      if (seq !== generation) return;
      renderWatch(watchData, decisionData);
      return;
    }
    if (current === 'models') {
      const [llmData, adminData] = await Promise.all([
        api('/api/llm-config'),
        currentUser && currentUser.role === 'admin' ? api('/api/auth/admin') : Promise.resolve(null),
      ]);
      if (seq !== generation) return;
      renderModels(llmData, adminData);
      return;
    }
    const get = current === 'report' ? '/api/reports/'+encodeURIComponent(selectedDate) : current === 'account' ? '/api/account' : current === 'backtest'
      ? '/api/backtest?' + new URLSearchParams({horizon,method,...(selectedDate ? {date:selectedDate} : {}),...(researchStart ? {start:researchStart} : {})})
      : '/api/'+current+'?horizon='+horizon;
    const data = await api(get);
    if (seq!==generation) return;
    if (current === 'report') renderReport(data);
    else if (current === 'account') renderAccount(data);
    else renderPerformance(data,current);
  } catch(err) {
    if(seq===generation) screen.innerHTML = empty('暂时无法读取',displayError(err));
  } finally {
    if(seq===generation) screen.setAttribute('aria-busy','false');
  }
}
byId('reload').onclick = () => {if (!getParams().has('date')) selectedDate=null;render(true);};
if (byId('logout-btn')) {
  byId('logout-btn').onclick = async () => {
    byId('logout-btn').disabled = true;
    try {
      await api('/api/auth/logout', 'POST', {});
    } catch (_) {
      // 忽略网络异常，强制返回登录页。
    }
    location.replace('/auth.html');
  };
}
document.querySelector('.skip').onclick = event => {event.preventDefault();byId('content').focus();};
window.addEventListener('hashchange',()=>{
  const params = getParams(), term = Number(params.get('horizon'));
  horizon = Object.hasOwn(horizons,term) ? term : 20;
  selectedDate = params.get('date');
  researchStart = params.get('start');
  selectedCode = params.get('stock');
  method = methodParam();
  render();
});
render();

