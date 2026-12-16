/* 个人观测库专用。与用户手动打开的离线文件互斥，比较结果不改变原榜。 */
'use strict';

const HithinkResearch = (() => {
  const labels = {pass:'未触发', watch:'需复核', unknown:'暂不判断'};
  const windows = {pct:'当日', five:'近 5 日', twenty:'近 20 日'};
  const num = n => n.toLocaleString('zh-CN', {minimumFractionDigits:2,maximumFractionDigits:2});
  const money = fen => Number.isFinite(fen) ? num(fen / 100) + ' 元' : '待核';
  const pct = v => Number.isFinite(v) ? (v>0?'+':'') + num(v) + '%' : '待核';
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
    for (const [key, title] of Object.entries(options)) node(select,'option',title).value = key;
    return select;
  }
  function explain(item) {
    const parts = item.reasons.slice();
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
  function stock(parent, item) {
    const card = node(parent, 'article', null, 'hr-stock');
    card.dataset.hrStock = item.code;
    const link = node(card,'a',`${item.name || item.code} ↗`);
    link.href = '#watch?code='+encodeURIComponent(item.code)+'&focus=financials';
    node(card,'strong',labels[item.status], 'hr-'+item.status);
    node(card,'p',explain(item));
  }
  function quality(parent, data, opts, sameDay) {
    const all = data.quality;
    const seen = new Map(all.map(q => [q.code, q]));
    const candidates = opts.items.map(c => {
      const q = seen.get(c.code);
      const why = !sameDay ? '资料与候选日期不同' : !q ? '本次没有覆盖这只股票'
        : q.close_fen !== Math.round(c.price*100) ? '两份收盘价不一致' : '';
      return why ? {code:c.code,name:c.name,status:'unknown',reasons:[why]} : {...q, name:c.name};
    });
    const select = (items,k) => items.filter(q=>q.status===k);
    const pass = select(candidates,'pass'), watch = select(candidates,'watch');
    const note = `候选 ${candidates.length} 只 · ${watch.length} 只需复核 · ${candidates.length-pass.length-watch.length} 只待核`;
    const panel = section(parent,'quality','财报与估值二筛',note);
    const filter = menu(panel, '核对范围','data-hr-filter', {
      candidates:`今晚候选（${candidates.length}）`, pass:`候选中未触发（${pass.length}）`,
      watch:`候选中需复核（${watch.length}）`, sample:`${data.shared?'公共':'本机'}样本（${all.length}）`,
    });
    const count = node(panel,'p',null,'hr-note');
    count.setAttribute('role','status');
    const list = node(panel,'div',null,'hr-stocks');
    filter.onchange = () => {
      const items = {candidates,pass,watch,sample:all}[filter.value];
      list.replaceChildren();
      const scope = filter.value === 'sample' ? '全部样本，含候选以外的股票' : '当前预算筛出的候选';
      const counts = Object.entries(labels).map(([k,label]) => label+' '+select(items,k).length).join(' · ');
      count.textContent = items.length
        ? `${scope} ${items.length} 只 · ${counts}。点股票查看原表。`
        : '这个范围内没有股票。可切回今晚候选或查看全部样本。';
      for (const q of items) stock(list,q);
    };
    filter.onchange();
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
    const q = data.quality.find(q=>q.code===code);
    if (q) node(parent,'p',labels[q.status]+' · '+explain(q),'hr-verdict').dataset.hrVerdict=q.status;
    const quote = data.report.rows.find(r=>r.code===code.slice(3)+'.'+code.slice(0,2).toUpperCase());
    const sector = data.sectors.find(s=>s.code===quote?.industry?.code);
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
  function freshness(parent, data, date) {
    const h = data.health, state = data.state;
    const mode = data.shared ? '公共资料' : '本机资料';
    const status = state ? state.note : '尚未核对行业指数';
    const pending = data.automatic && h?.retry_at;
    const alert = state?.status === 'failed' || state?.status === 'older' || h?.gaps?.length;
    const panel = section(parent, 'freshness', `${date} 收盘资料`, [
      status, `本期样本 ${data.quality.length} 只`, pending && `${pending.slice(11,16)} 重试`,
      h?.gaps?.length && `漏采 ${h.gaps.length} 天`
    ].filter(Boolean).join(' · '));
    panel.dataset.hrState = state?.status || 'waiting';
    if (alert) panel.classList.add('hr-attention');
    const at = state ? ` · ${state.at}` : '';
    node(panel,'p',mode+' · '+(data.automatic?'自动更新已开启':'仅查看已存资料')+at,'hr-note');
    if (h) {
      const sources = node(panel,'dl',null,'hr-dates');
      const line = (label, value) => {
        node(sources,'dt',label);
        node(sources,'dd',value);
      };
      line('收盘行情与估值',`按 ${date} 核对，盘中现价请看盯盘页`);
      for (const [key,title] of [['industry','行业分类'],['years','三年年报']]) {
        const oldest = h[key+'_oldest'], reused = h[key+'_reused'];
        line(title, oldest ? (reused ? `沿用 ${reused} 只，最早核对于 ${oldest}` : `本次核对 ${oldest}`) : '核对日期未知');
      }
      line('今日采集请求',`${h.calls} / ${h.limit} 次${h.failures ? `，失败 ${h.failures} 次` : ''}`);
      if (h.gaps?.length) line('近期漏采',h.gaps.join('、')+'，缺失日不补造');
      node(panel,'p','一次请求可以查多只股票。上限按天计算，重新查看只读数据库，不消耗次数。','hr-note');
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
    const body = node(parent,'div',null,'hr-suite');
    if (!same) node(body,'p','日期不同，暂停候选二筛和加仓试算。行业与公告请以各自日期为准。','ht-note');
    freshness(body,data,report.observedDate);
    quality(body,data,opts,same);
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
