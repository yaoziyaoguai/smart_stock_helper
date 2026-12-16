/* 个人观测库专用。与用户手动打开的离线文件互斥，比较结果不改变原榜。 */
'use strict';

const HithinkResearch = (() => {
  const labels = {pass:'未触发', watch:'需复核', unknown:'暂不判断'};
  const windows = {pct:'当日', five:'近 5 日', twenty:'近 20 日'};
  const MAX_QUALITY_ROWS = 330;
  const PAGE_SIZE = 20;
  const CANON_CODE_RE = /^(sh\.6|sz\.[03]|bj\.[489])\d{5}$/;
  const num = n => n.toLocaleString('zh-CN', {minimumFractionDigits:2,maximumFractionDigits:2});
  const money = fen => Number.isFinite(fen) ? num(fen / 100) + ' 元' : '待核';
  const pct = v => Number.isFinite(v) ? (v>0?'+':'') + num(v) + '%' : '待核';
  function sanitizeQuality(raw) {
    if (!Array.isArray(raw)) return [];
    const out = [], seen = new Set();
    for (const item of raw) {
      if (out.length >= MAX_QUALITY_ROWS) break;
      if (!item || typeof item !== 'object' || typeof item.code !== 'string') continue;
      if (!CANON_CODE_RE.test(item.code) || seen.has(item.code)) continue;
      seen.add(item.code);
      const status = Object.prototype.hasOwnProperty.call(labels, item.status) ? item.status : 'unknown';
      const reasons = Array.isArray(item.reasons) ? item.reasons.filter(r => typeof r === 'string' && r.trim()) : [];
      out.push({...item, status, reasons});
    }
    return out;
  }
  function node(parent, tag, text, cls) {
    const el = parent.ownerDocument.createElement(tag);
    if (cls) el.className = cls;
    if (text !== null) el.textContent = text;
    parent.appendChild(el);
    return el;
  }
  function section(parent, key, title, caption) {
    const box = node(parent,'details',null,'hr-panel');
    box.dataset.hr = key;
    const head = node(box,'summary',title);
    node(head,'span',caption);
    return box;
  }
  function menu(parent, label, attr, options) {
    const field = node(parent,'label',label,'hr-field');
    const select = node(field,'select',null);
    select.setAttribute(attr,'');
    const entries = Object.entries(options);
    for (const [key, title] of entries) node(select,'option',title).value = key;
    if (entries.length) select.value = entries[0][0];
    return select;
  }
  function missingHints(row) {
    if (!row) return ['资料待补'];
    const hints = [];
    if (!row.quotes || row.errors?.quotes || row.errors?.close || row.errors?.snapshot) hints.push('价格待核');
    if (!row.valuations || row.errors?.valuations) hints.push('当日估值待补');
    if (!row.industry || row.errors?.industry) hints.push('行业待补');
    const fullYears = Array.isArray(row.years) && row.years.length === 3 && row.years.every(y => y && y.complete);
    if (!fullYears || row.errors?.years) hints.push('三年年报待补');
    return hints.length ? hints : ['资料待补'];
  }
  function explain(item, reportRow) {
    const parts = item.reasons.slice();
    if (!parts.length && item.status === 'unknown') parts.push(...missingHints(reportRow));
    if (item.period) parts.push(`${item.period.slice(0,4)} 年报${item.mixed ? '（三表披露日不同）':''}`);
    if (item.both_zero) parts.push('两年应收均为零，不计算增速');
    if (Number.isFinite(item.gap)) parts.push(`应收增速减营收增速 ${num(item.gap)} 个百分点`);
    if (item.receivable_share) parts.push('应收占年营收 '+item.receivable_share.map(p=>p>0 && p<0.01 ? '不足 0.01%' : num(p)+'%').join(' → '));
    if (Number.isFinite(item.pe)) parts.push(`滚动市盈率 ${num(item.pe)}`);
    const peerCount = Number.isInteger(item.peers) && item.peers >= 0 ? item.peers : null;
    if (Number.isFinite(item.peer_pe)) {
      parts.push(peerCount !== null
        ? `固定样本内 ${peerCount} 只可比同行（不含本股）的市盈率中位数 ${num(item.peer_pe)}`
        : `固定样本可比同行中位数 ${num(item.peer_pe)}`);
    } else if (peerCount !== null) {
      parts.push(`固定样本内可比同行 ${peerCount} 只（不含本股），不足 2 只未比较溢价`);
    }
    return parts.join(' · ');
  }
  function stock(parent, item, reportRow, cov) {
    const card = node(parent, 'article', null, 'hr-stock');
    card.dataset.hrStock = item.code;
    const displayName = item.name || reportRow?.name || item.code;
    const link = node(card,'a',`${displayName} ↗`);
    link.href = '#watch?code='+encodeURIComponent(item.code)+'&focus=financials';
    if (cov && displayName !== item.code) node(card,'span',item.code.slice(3),'hr-code');
    node(card,'strong',labels[item.status], 'hr-'+item.status);
    if (cov && !cov.memberSet.has(item.code)) node(card,'span','成员外固定样本','hr-tag').dataset.hrExtra='';
    node(card,'p',explain(item, reportRow));
  }
  function matchesQuery(item, rawQuery, reportRow) {
    const q = rawQuery.trim().toLowerCase();
    if (!q) return true;
    const bare = q.replace(/^(?:sh|sz|bj)\./, '').replace(/\.(?:sh|sz|bj)$/, '');
    const code = item.code.toLowerCase();
    const digits = code.slice(3);
    const name = String(item.name || reportRow?.name || '').toLowerCase();
    return name.includes(q) || code.includes(q) || (bare.length > 0 && digits.includes(bare));
  }
  function quality(parent, data, report, opts, sameDay, cov, all) {
    const rowMap = report?.byCode && typeof report.byCode.get === 'function' ? report.byCode : new Map();
    const seen = new Map(all.map(q => [q.code, q]));
    const candidates = (opts.items || []).map(c => {
      const q = seen.get(c.code);
      const why = !sameDay ? '资料与候选日期不同' : !q ? '本次没有覆盖这只股票'
        : q.close_fen !== Math.round(c.price*100) ? '两份收盘价不一致' : '';
      return why ? {code:c.code,name:c.name,status:'unknown',reasons:[why]} : {...q, name:c.name};
    });
    const select = (items,k) => items.filter(q=>q.status===k);
    const pass = select(candidates,'pass'), watch = select(candidates,'watch');
    const hs300 = cov ? all.filter(q => cov.memberSet.has(q.code)) : [];
    const hs300Watch = cov ? select(hs300, 'watch') : [];
    const hs300Pass = cov ? select(hs300, 'pass') : [];
    const hs300Unknown = cov ? select(hs300, 'unknown') : [];
    const extra = cov ? all.filter(q => !cov.memberSet.has(q.code)) : [];
    const pending = cov ? cov.total - cov.complete : 0;
    const note = cov
      ? `候选 ${candidates.length} 只（${watch.length} 复核）· 沪深300 齐全 ${cov.complete}/${cov.total}${pending ? ` · 待补 ${pending}` : ''}`
      : `候选 ${candidates.length} 只 · ${watch.length} 只需复核 · ${candidates.length-pass.length-watch.length} 只待核`;
    const panel = section(parent,'quality','财报与估值二筛',note);
    const tools = cov ? node(panel,'div',null,'hr-tools') : panel;
    const filterOpts = cov ? {
      candidates:`今晚候选（${candidates.length}）`,
      pass:`候选中未触发（${pass.length}）`,
      watch:`候选中需复核（${watch.length}）`,
      hs300:`沪深300 成分（${hs300.length}）`,
      hs300_watch:`沪深300 需复核（${hs300Watch.length}）`,
      hs300_pass:`沪深300 未触发（${hs300Pass.length}）`,
      hs300_unknown:`沪深300 待核/缺资料（${hs300Unknown.length}）`,
      ...(extra.length ? {extra:`成员外固定样本（${extra.length}）`} : {}),
      sample:`全部收录（${all.length}）`,
    } : {
      candidates:`今晚候选（${candidates.length}）`, pass:`候选中未触发（${pass.length}）`,
      watch:`候选中需复核（${watch.length}）`, sample:`${data.shared?'公共':'本机'}样本（${all.length}）`,
    };
    const filter = menu(tools, '核对范围','data-hr-filter', filterOpts);
    let search = null;
    if (cov) {
      const sField = node(tools,'label','快找沪深300','hr-field hr-search-field');
      search = node(sField,'input',null);
      search.type = 'search';
      search.setAttribute('data-hr-search','');
      search.setAttribute('placeholder','名称或6位代码，如 茅台 / 600519');
      search.setAttribute('autocomplete','off');
      search.setAttribute('maxlength','30');
    }
    const count = node(panel,'p',null,'hr-note');
    count.setAttribute('role','status');
    const list = node(panel,'div',null,'hr-stocks');
    const moreBox = cov ? node(panel,'div',null,'hr-more') : null;
    if (moreBox) moreBox.setAttribute('data-hr-more','');

    const pools = cov
      ? {candidates, pass, watch, hs300, hs300_watch:hs300Watch, hs300_pass:hs300Pass, hs300_unknown:hs300Unknown, extra, sample:all}
      : {candidates, pass, watch, sample:all};
    const scopeNames = cov ? {
      candidates:'当前预算筛出的候选',
      pass:'候选中未触发',
      watch:'候选中需复核',
      hs300:`沪深300 成分（${cov.roster_day} 名单，齐全 ${cov.complete}/${cov.total}）`,
      hs300_watch:'沪深300 需复核',
      hs300_pass:'沪深300 未触发',
      hs300_unknown:'沪深300 暂不判断/待补资料',
      extra:'沪深300 成员外固定样本',
      sample:`全部收录（沪深300 ${hs300.length} + 成员外 ${extra.length}）`,
    } : null;

    let shown = PAGE_SIZE;
    function renderList() {
      const qText = search ? String(search.value || '').trim() : '';
      const baseKey = filter.value;
      const base = pools[baseKey] || [];
      const items = qText ? base.filter(item => matchesQuery(item, qText, rowMap.get(item.code))) : base;
      list.replaceChildren();
      if (moreBox) moreBox.replaceChildren();
      const counts = Object.entries(labels).map(([k,label]) => label+' '+select(items,k).length).join(' · ');
      const scope = cov ? scopeNames[baseKey] : (filter.value === 'sample' ? '全部样本，含候选以外的股票' : '当前预算筛出的候选');
      if (!items.length) {
        count.textContent = qText
          ? `${scope}内未找到匹配“${qText}”的股票，可核对代码或切换范围。`
          : '这个范围内没有股票。可切回今晚候选或查看其他范围。';
        return;
      }
      const visible = cov && items.length > shown ? items.slice(0, shown) : items;
      const tail = cov && items.length > visible.length
        ? `当前显示前 ${visible.length}/${items.length} 只，可输入名称/代码快找或展开更多。`
        : '点股票查看原表。';
      count.textContent = qText
        ? `${scope}匹配 ${items.length} 只 · ${counts}。${tail}`
        : `${scope} ${items.length} 只 · ${counts}。${tail}`;
      for (const q of visible) stock(list, q, rowMap.get(q.code), cov);
      if (moreBox && items.length > visible.length) {
        const rest = items.length - visible.length;
        const btn = node(moreBox,'button',`显示更多（+${Math.min(PAGE_SIZE, rest)}，剩余 ${rest} 只）`,'hr-more-btn');
        btn.type = 'button';
        btn.setAttribute('data-hr-load-more','');
        btn.onclick = () => {
          shown = Math.min(items.length, shown + PAGE_SIZE);
          renderList();
        };
      }
    }
    let beforeSearch = null;
    filter.onchange = () => {
      beforeSearch = null;
      if (search) search.value = '';
      shown = PAGE_SIZE;
      renderList();
    };
    if (search) search.oninput = () => {
      if (search.value.trim() && ['candidates', 'pass', 'watch'].includes(filter.value)) {
        beforeSearch = filter.value;
        filter.value = 'hs300';
      } else if (!search.value.trim() && beforeSearch) {
        filter.value = beforeSearch;
        beforeSearch = null;
      }
      shown = PAGE_SIZE;
      renderList();
    };
    renderList();
    const rule = node(panel,'details',null,'hr-rule');
    node(rule,'summary','哪些情况需要复核？');
    node(rule,'p','净利润、经营现金流或滚动市盈率非正，应收增速高于营收增速超过 10 个百分点，或市盈率超过固定样本同行中位数的 1.5 倍。至少有两只可比同行才比较溢价。金融企业和资料不足的情况单列。');
    node(rule,'p','这是核对线索，未触发也不代表安全。筛选仅影响这里的显示，原榜与委托保持不变。');
  }
  function sectors(parent, data) {
    const rows = data.sectors;
    const valid = key=>rows.filter(r=>Number.isFinite(r[key])).sort((a,b)=>b[key]-a[key]);
    const today = valid('pct');
    const panel = section(parent,'sectors','行业强弱',today.length
      ? `${today.length} 个样本行业 · ${today[0].at.slice(0,10)} 居前 ${today[0].name} ${pct(today[0].pct)}` : '等行业指数更新');
    const period = menu(panel,'比较区间','data-hr-window',windows);
    const note = node(panel,'p',null,'hr-note');
    note.setAttribute('role','status');
    const list = node(panel,'ol',null,'hr-sectors');
    period.onchange = () => {
      const key=period.value, ordered=valid(key);
      list.replaceChildren();
      const max = Math.max(0.01,...ordered.map(r=>Math.abs(r[key])));
      for (const r of ordered) {
        const entry = node(list,'li',null);
        entry.dataset.hrSector = r.code;
        node(entry,'span',r.name);
        const meter = node(entry,'span',null,'hr-scale');
        const bar = node(meter,'i',null,r[key]<0?'hr-down':'hr-up');
        bar.style.width = Math.abs(r[key])*50/max+'%';
        node(entry,'b',pct(r[key]));
      }
      note.textContent = ordered.length
        ? `截至 ${ordered[0].at} · ${ordered.length}/${rows.length} 个样本行业有完整数据。按同花顺行业指数日涨跌幅连乘，范围限本次样本。`
        : '尚未覆盖完整区间。缺交易日或指数时暂不排名。';
    };
    period.onchange();
  }
  function forward(parent, study) {
    const panel = section(parent,'forward','二筛有用吗？',study.rows.length ?
      `两边已到期核实 ${study.counted}/${study.rows.length} 期 · 有变化且可比 ${study.comparable} 期` : '等首份真实收盘记录');
    node(panel,'p','取沪深 300 波段榜前三中符合观察条件且无已知风险标记的股票，和上方各榜变化名单范围不同。每期各 10 万，每股最多 25%。需复核的席位留现金，未知的保留。次日开盘模拟买入，持有 5 个交易日，按开盘价和双边费用核算。','hr-note');
    if (!study.rows.length) {
      node(panel,'p','尚无前瞻样本。启用自动更新后，20:30 起等待当晚真实日报、收盘榜和资料。不会用历史回填凑成绩。').dataset.hrEmpty='';
      return;
    }
    node(panel,'p', study.comparable
      ? `仅名单改变且两边可核实的期次，平均每期净差 ${money(study.delta_fen)}。`
      : '还没有名单改变且两边均可核实的期次。');
    node(panel,'p','最多列最近 60 期。各期独立，日期可能重叠，不累加成账户收益。','hr-note');
    for (const r of study.rows) {
      const pair = node(panel,'details',null,'hr-rule');
      const status = {no_signal:'原榜无合适标的',pending:'待到期',calendar_unknown:'等交易日历',insufficient:'开盘、权益或基准证据不足'}[r.status];
      node(pair,'summary',`${r.day} · ${r.changed?'名单有变化':'名单相同'} · ${status || '扣费后净差 '+money(r.delta_fen)}`);
      node(pair,'p',`资料 ${r.observed_at} · 留存 ${r.recorded}`);
      if (r.entry) node(pair,'p',`开盘区间 ${r.entry} 至 ${r.exit}`);
      for (const c of r.candidates) node(pair,'p',`${c.name} · ${c.decision==='watch'?'留现金':'保留'} · ${c.reasons.join('，') || labels[c.decision]}`);
      for (const c of r.omitted) node(pair,'p',c.code+' · 两边均跳过 · '+c.reason);
      if (r.status !== 'verified') continue;
      for (const [i,label] of ['原榜','二筛'].entries()) {
        node(pair,'strong',`${label}净盈亏 ${money(i?r.filtered:r.baseline)}`);
        for (const t of r.trades[i]) node(pair,'p',`${t.code} ${t.quantity} 股 · 开盘 ${t.entry_price} → ${t.exit_price} · 买费 ${money(t.buy_fee_fen)} · 卖费 ${money(t.sell_fee_fen)} · 净盈亏 ${money(t.net_pnl_fen)}`);
        for (const x of r.excluded[i]) node(pair,'p',x.code+' · '+x.reason);
      }
      node(pair,'p','同期 510300 开盘涨跌 '+pct(r.benchmark_pct));
    }
  }
  function watch(parent, data, code) {
    const all = sanitizeQuality(data.quality);
    const cov = data.shared ? HithinkView.sharedCoverage(data, data.report?.observed_at?.slice(0, 10)) : null;
    const thsCode = code.slice(3)+'.'+code.slice(0,2).toUpperCase();
    const quote = data.report?.rows?.find(r=>r.code===thsCode) || null;
    const q = all.find(q=>q.code===code);
    if (q) node(parent,'p',labels[q.status]+' · '+explain(q, quote),'hr-verdict').dataset.hrVerdict=q.status;
    if (cov && quote && !cov.memberSet.has(code)) {
      node(parent,'p','此股属于沪深300 成员外固定样本，不计入 300 成分覆盖统计。','hr-note').dataset.hrScope='extra';
    }
    const sector = data.sectors?.find(s=>s.code===quote?.industry?.code);
    const change = quote?.quotes?.price_change_ratio_pct;
    if (sector && Number.isFinite(sector.pct) && Number.isFinite(change)
        && quote.verification?.snapshot_state==='same' && quote.verification?.state==='within') {
      const delta = change-sector.pct;
      const direction = Math.abs(delta)<0.005 ? '与行业基本持平' :
        `比行业${delta>0?'高':'低'} ${num(Math.abs(delta))} 个百分点`;
      node(parent,'p',`当日 ${pct(change)} · ${sector.name}指数 ${pct(sector.pct)} · ${direction}`,'hr-note');
    }
    const n = data.notices?.find(n=>n.code===code);
    if (!n) return;
    const note = n.status==='baseline'?'首次记录，尚无上次可比':n.status==='failed'?'本次查询失败，无法确认变化':
      `与 ${n.previous_at} 相比，最新两条中新增 ${n.additions.length} 条`;
    node(parent,'p',`公告核对 · ${note}。`,'hr-note').dataset.hrNotice=n.status;
  }
  function freshness(parent, data, date, cov, all) {
    const h = data.health, state = data.state;
    const mode = data.shared ? '公共资料' : '本机资料';
    const status = state ? state.note : '尚未核对行业指数';
    const pendingRetry = data.automatic && h?.retry_at;
    const extraCount = cov ? all.filter(q => !cov.memberSet.has(q.code)).length : 0;
    const pendingCount = cov ? cov.total - cov.complete : 0;
    const alert = state?.status === 'failed' || state?.status === 'older' || Boolean(h?.gaps?.length) || pendingCount > 0;
    const caption = cov
      ? [
        (state?.status !== 'ready' && state?.status !== 'partial') && status,
        `沪深300 齐全 ${cov.complete}/${cov.total}`,
        pendingCount && `待补 ${pendingCount}`,
        extraCount && `另含成员外样本 ${extraCount} 只`,
        pendingRetry && `${pendingRetry.slice(11,16)} 重试`,
        h?.gaps?.length && `漏采 ${h.gaps.length} 天`,
      ].filter(Boolean).join(' · ')
      : [
        status, `本期样本 ${all.length} 只`, pendingRetry && `${pendingRetry.slice(11,16)} 重试`,
        h?.gaps?.length && `漏采 ${h.gaps.length} 天`,
      ].filter(Boolean).join(' · ');
    const panel = section(parent, 'freshness', `${date} 收盘资料`, caption);
    panel.dataset.hrState = state?.status || 'waiting';
    if (alert) panel.classList.add('hr-attention');
    const at = state ? ` · ${state.at}` : '';
    node(panel,'p',mode+' · '+(data.automatic?'自动更新已开启':'仅查看已存资料')+at,'hr-note');
    if (cov || h) {
      const sources = node(panel,'dl',null,'hr-dates');
      if (cov) sources.setAttribute('data-hr-coverage','hs300');
      const line = (label, value) => {
        node(sources,'dt',label);
        node(sources,'dd',value);
      };
      if (cov) {
        const total = cov.total;
        const gapTxt = n => (n < total ? `（待补 ${total - n}）` : '');
        line('沪深300 成分', `${cov.roster_day} 名单 ${total} 只${extraCount ? ` · 共收录 ${all.length} 只（另含成员外固定样本 ${extraCount} 只）` : ` · 本次收录 ${all.length} 只`}`);
        line('资料齐全', `${cov.complete} / ${total} 只${pendingCount ? ` · 待补 ${pendingCount} 只，暂不判断` : ' · 价格、估值、行业与三年年报均齐'}`);
        line('收盘行情与估值', `收盘价已核对 ${cov.prices}/${total}${gapTxt(cov.prices)} · 当日估值 ${cov.valuations}/${total}${gapTxt(cov.valuations)} · 盘中现价请看盯盘页`);
        for (const [key,title,cnt] of [['industry','行业分类',cov.industries],['years','三年年报',cov.years]]) {
          const oldest = h?.[key+'_oldest'], reused = h?.[key+'_reused'];
          const ageTxt = oldest ? (reused ? ` · 沿用 ${reused} 只，最早 ${oldest}` : ` · 本次核对 ${oldest}`) : '';
          line(title, `${cnt}/${total} 只${gapTxt(cnt)}${ageTxt}`);
        }
      } else {
        line('收盘行情与估值',`按 ${date} 核对，盘中现价请看盯盘页`);
        for (const [key,title] of [['industry','行业分类'],['years','三年年报']]) {
          const oldest = h[key+'_oldest'], reused = h[key+'_reused'];
          line(title, oldest ? (reused ? `沿用 ${reused} 只，最早核对于 ${oldest}` : `本次核对 ${oldest}`) : '核对日期未知');
        }
      }
      if (h) {
        line('今日采集请求',`${h.calls} / ${h.limit} 次${h.failures ? `，失败 ${h.failures} 次` : ''}`);
        if (h.gaps?.length) line('近期漏采',h.gaps.join('、')+'，缺失日不补造');
        node(panel,'p','一次请求可以查多只股票。上限按天计算，重新查看只读数据库，不消耗次数。','hr-note');
      }
    }
    if (data.shared) node(panel,'p','公共池只采集公开股票资料，不查询个人关注公告。持仓试算仅自己可见。','hr-note');
  }
  function valuationNote(account) {
    const s = account?.summary;
    if (!s?.valuation_day || !account.positions?.length) return '';
    if (s.intraday_book) return `${s.valuation_day} 盘中账面估算，价格可能滞后。行业来自上一收盘资料，暂停按昨收加仓试算。`;
    const hint = account.positions.some(p=>p.valuation_status==='book') ? '样本外持仓按同日账面最近记价估算，未校验收盘价。' : '';
    return `核对日为 ${s.valuation_day}，这里展示模拟账面金额。${hint}`;
  }
  function tonight(parent, data, report, opts) {
    const same = opts.referenceDate === report.observedDate;
    const all = sanitizeQuality(data.quality);
    const cov = data.shared ? HithinkView.sharedCoverage(data, report.observedDate) : null;
    const body = node(parent,'div',null,'hr-suite');
    if (!same) node(body,'p','日期不同，暂停候选二筛和加仓试算。行业与公告请以各自日期为准。','ht-note');
    freshness(body,data,report.observedDate,cov,all);
    quality(body,data,report,opts,same,cov,all);
    const host = node(body,'div',null);
    HithinkPortfolio.render(host,{report, items:same && !data.account?.summary?.intraday_book ? opts.items : [], account:data.account,
      valuationNote:valuationNote(data.account), watchlist:data.watchlist, notices:same ? data.notices : null, day:opts.referenceDate, shared:data.shared});
    if (!data.shared) {
      const help = node(body,'details',null,'hr-rule');
      node(help,'summary','想补看其他股票或公告？');
      node(help,'p','目前仅查固定 30 只和手动指定的股票。公告只查指定的股票，不会自动上传自选和持仓。');
      node(help,'p','启动自动更新时加 --hithink-follow 600519,000858，换成自己关注的代码，最多 10 只。下次更新后可对比公告。今天想先看，可用 hithink-check 生成文件，点「更换报告」。');
    }
    sectors(body,data);
    forward(body,data.forward);
  }
  return {tonight,watch};
})();
