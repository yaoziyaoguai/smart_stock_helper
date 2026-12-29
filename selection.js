/* 历史研究与模拟策略舱隔离。切换规则只读取同一批结果，不启动跟单。 */
const SelectionLab = (() => {
  let query = null;
  const reset = () => { query = null; };
  const pct = v => v == null ? '—' : fmtPct(v);
  const pp = v => v == null ? '—' : fmtExcess(v) + ' 个百分点';
  const metric = (label, value, tip = '') => `<div${tip ? ` title="${escapeHtml(tip)}"` : ''}><small>${label}</small><b>${value}</b></div>`;
  const rate = v => `<span class="${signClass(v)}">${pct(v)}</span>`;

  function candidateList(set) {
    const limit = Tonight.limit();
    const previous = limit == null ? '' : `今晚先看单只上限 ${fmtMoney(limit)}（${fmtMoney(Tonight.amount())} × ${Tonight.percent()}%）。`;
    const sectors = Object.entries(set.sectors).sort((a,b) => b[1]-a[1]);
    return `<section class="v2-card sl-box">
      <h2>截止日候选 <small>按空仓试算</small></h2>
      <p>${escapeHtml(previous)}这里按策略分 ${escapeHtml(set.slots)} 份，单只最多 ${escapeHtml(set.cap_pct)}%，每席约 ${escapeHtml(fmtMoney(set.slot_budget))} · ${set.affordable} / ${set.slots} 席够最低股数 · 跳过或留现 ${set.skipped} 只</p>
      <p>已有行业资料 ${set.classified} / ${set.affordable} 只${sectors.length ? ' · '+sectors.map(([k,n])=>escapeHtml(k)+' '+n+' 只').join('，') : (set.classified === 0 && set.affordable > 0 ? '（历史周成分暂缺行业映射，不影响打分与回测排序）' : '')}</p>
      <div class="sl-stocks">${set.rows.map(item => {
        const status = !item.affordable ? '预算不足' : item.replacement ? '顺延入选' : '达到门槛';
        const f = item.factors;
        return `<details><summary>
          <span class="sl-rank">${item.rank}</span>
          <span><b>${escapeHtml(item.name)}</b><small>${escapeHtml(item.code)} · ${escapeHtml(item.industry || '行业未知')}</small></span>
          <span class="sl-flag${!item.affordable ? ' warn':''}">${status}</span>
          </summary>
          <div class="sl-reason">
            <p>${escapeHtml(item.reason)}</p>
            ${f ? `<p>20 日平均换手 ${fmtNum(f[0],3)}% · 60 日日波动 ${fmtNum(f[1])}% · 中期涨幅 ${pct(f[2])}</p>` : ''}
            <p>收盘 ${fmtMoney(item.price)} × ${item.lot} 股 = ${fmtMoney(item.gross)}，另计买入费用约 ${fmtMoney(item.fee)}</p>
            <a href="#watch?code=${encodeURIComponent(item.code)}">查看当前行情 →</a>
          </div></details>`;
      }).join('') || '<p>该日没有满足条件的候选。</p>'}</div>
      <p>名次来自 ${set.eligible} 只合格股票。按收盘价估算最低买入金额，费用另计。次日跳空、停牌或封板可能无法成交。此表不代表实际持仓。</p>
    </section>`;
  }

  function monthGrid(item) {
    const calendar=item.calendar;
    const weakest = calendar.months.filter(m => Number.isFinite(m.pct)).reduce(
      (low,m) => low === null || m.pct < low.pct ? m : low, null);
    const years = new Map();
    for (const entry of calendar.months) {
      const year=entry.month.slice(0,4);
      if (!years.has(year)) years.set(year,[]);
      years.get(year).push(entry);
    }
    const all = [...years].map(([year,months])=>`<div class="gs-year"><strong>${year}</strong>
      <div>${months.map(m=>`<button type="button" data-month-index="${m.index}" aria-label="查看 ${m.month} 月底，区间涨跌 ${pct(m.pct)}" class="${signClass(m.pct)}">
      <small>${Number(m.month.slice(5))} 月</small><b>${pct(m.pct)}</b></button>`).join('')}</div></div>`).join('');
    return `<details class="sl-history gs-monthly"><summary>月度盈亏 · 最长 ${calendar.longest} 个交易日未回到前高</summary>
      ${weakest?`<button type="button" class="v2-btn sm gs-weakest" data-month-index="${weakest.index}">查看最弱月份　${weakest.month}　${pct(weakest.pct)} →</button>`:''}
      <p>点月份定位到月末。首尾月份按区间内的交易日计算，当前已连续 ${calendar.current} 个交易日低于前高。</p>
      ${all}</details>`;
  }

  function detail(d, item) {
    const base = d.results[0], diag = item.diagnostics;
    const lines = [{label:item.label, values:item.curve, color:'var(--brand-c)'}];
    if (base !== item) lines.push({label:'原多因子', values:base.curve, color:'var(--series-base)'});
    lines.push({label:'510300', values:d.passive, color:'var(--series-benchmark)', dashed:true});
    return `<section class="v2-card sl-box">
      <h2>${item.label} <small>相对 510300　${pp(item.excess)}</small></h2>
      <p>${item.description}</p>
      ${renderMultiCurveSvg(d.dates,lines)}
      ${monthGrid(item)}
      <div class="sl-stats">
        ${metric('单边滑点升至万十五', rate(item.stress), '压力测试：假设每次买卖成交滑点提高到三倍（0.15%）后的累计收益')}
        ${metric('移除前三贡献股重选', rate(diag.without_three), '检验策略收益是否只靠少数几只大牛股撑起来')}
        ${metric('移除银行组重选', rate(diag.without_banks), '剔除银行股后重算，检验收益是否过度依赖银行板块')}
        ${metric('模拟交易费用',fmtMoney(diag.fees_fen/100))}
        ${metric('日均仓位', fmtNum(diag.invested_pct)+'%')}
        ${metric('累计涉及股票',diag.stock_count+' 只')}
      </div>
      <p class="sl-caution">前三股贡献 ${pp(diag.top3_pp)}，银行组贡献 ${pp(diag.bank_proxy_pp)}。两组可能重叠。银行组按名称含“银行”的 ${d.bank_count} 只股票近似，剔除重跑只用于事后检验。</p>
      <div class="sl-leaders">${diag.leaders.map(a=>`<span>${escapeHtml(a.name)}　<b class="${signClass(a.pnl_fen)}">${fmtMoney(a.pnl_fen/100)}</b></span>`).join('')}</div>
      <details class="sl-history"><summary>${d.windows ? `滚动一年 · ${item.beat_etf} / ${d.windows} 个窗口跑赢 ETF` : '不足 242 个交易日，暂无滚动结果'}</summary>
        ${d.windows ? `<p>每隔 20 个交易日重新开户，独立运行 242 个交易日。窗口有重叠，比例不能当作未来胜率。${item===base?'':'相对原版领先 '+item.beat_base+' 次，差值中位数 '+pp(item.median_delta)+'。'}</p>
          ${item.rolling.map((r,i)=>`<div><span>${r.start} 至 ${r.end}</span><b>组合 ${pct(r.total)} · 原版 ${pct(base.rolling[i].total)} · ETF ${pct(r.benchmark)}</b></div>`).join('')}`:''}
      </details>
    </section>
    ${candidateList(item.candidates)}`;
  }

  function forwardPanel(f) {
    if (!f) return '';
    const rows = f.results.map(v=>`<div>${metric(v.label+' · 期均净收益',rate(v.mean_pct))}
      <p>${v.key==='base'?'原规则对照':'较原版中位差 '+pp(v.median_delta)}</p>
      <p>晚一天的均值变化 ${pp(v.delay_delta)}</p></div>`).join('');
    return `<details class="sl-method v2-card sl-forward"><summary>当晚记录 · 已留存 ${escapeHtml(f.frozen)} 期，四组可核验 ${escapeHtml(f.paired)} 期</summary>
      <p>${f.latest ? '最近一次封存 '+escapeHtml(f.latest)+'。等待到期或日历确认 '+f.waiting+' 期，证据不足 '+f.incomplete+' 期。' : '暂无当晚封存的真实排名。工作日晚 20:30 后，调度仅在当天真实归档和研究库均就绪时保存，过期不补。'}</p>
      ${f.missing_dates.length?`<p class="sl-caution">本版开始后，最近 60 个已知开市日里有 ${f.missing_dates.length} 天没留下排名。最近缺档 ${escapeHtml(f.missing_dates.at(-1))}。</p>`:''}
      ${rows ? `<p>不重叠且已核验 ${f.disjoint} 期 · ETF 期均 ${pct(f.benchmark)} · 可对照晚一天买入 ${f.delay_pairs} 期</p>
        <div class="sl-stats">${rows}</div>
        <p>晚一天只改变买入日，到期日不变。可核验的不重叠期次达到 12 个后再人工复核，系统不会自动切换默认策略。</p>` : '<p>暂无可配对的净收益。</p>'}
      <p>最多看最近 300 期。每期本金独立分为六席。收盘买不起一手的席位留现，只有新仓递补组在收盘按原排名顺延。次晨不重新挑股。开盘模拟买入，持有 ${f.horizon} 个交易日后开盘退出。取四组及基准均可核验的期次，显示扣费后平均收益，不计滑点。各期可能重叠，与连续调仓回测口径不同。</p>
    </details>`;
  }

  function sparkline(values) {
    const lo=Math.min(...values), hi=Math.max(...values);
    if (!Number.isFinite(hi-lo) || !values.length) return '';
    const path=values.map((v,i)=>(i?'L':'M')+(104*i/(values.length-1)).toFixed(1)+','+(hi>lo?30-27*(v-lo)/(hi-lo):16).toFixed(1)).join(' ');
    return `<svg class="gs-spark" viewBox="0 0 104 34" preserveAspectRatio="none" aria-hidden="true">
      <path d="${path} L104 34H0Z" fill="currentColor" opacity=".09"/>
      <path d="${path}" fill="none" stroke="currentColor" stroke-width="1.6" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>`;
  }

  function show(target,d) {
    target.innerHTML = `<div class="sl-line"><h2>${fmtMoney(d.cash)} · 区间模拟</h2>
      <span>${d.start} 至 ${d.end}　${d.days} 个交易日</span></div>
      <div class="sl-options" role="group" aria-label="查看规则详情">${d.results.map(v=>`<button type="button" data-rule="${v.key}" aria-pressed="false">
        <b>${v.label}</b>${sparkline(v.curve)}<strong>${rate(v.total)}</strong>
        <small>最大回撤 ${fmtNum(v.drawdown)}% · ${v.count} 笔</small></button>`).join('')}</div>
      <div class="sl-grid"></div>
      ${forwardPanel(d.forward)}
      <details class="sl-method v2-card"><summary>比较口径与数据覆盖</summary>
        <p>截至 ${d.cutoff} 可查的历史周名单，最新收盘 ${d.end}。缺收盘记录 ${d.missing} 个股票日。价量和估值字段每日最少覆盖 ${d.min_fields} 只。</p>
        <p>沪深 300 历史周成分，非每日精确名单。剔除 ST、停牌及估值不合格股票，PB/PE 近似盈利能力。最多 6 只，每 15 个交易日调仓，跌出前 11 名轮出，保留收盘止损和次日开盘约束。</p>
        <p>单边滑点万五，佣金万 2.5（最低 5 元），股票另计双向过户费和卖出印花税。对照为 510300 复权收盘持有，不扣费用，仓位不同。收益含未卖出持仓的复权估值，缺价沿用上次估值。研究版 ${d.version} · ${d.fee_version}。</p>
      </details>`;
    const grid = target.querySelector('.sl-grid');
    const choices = target.querySelectorAll('[data-rule]');
    function choose(button) {
      query.rule=button.dataset.rule;
      const item=d.results.find(v=>v.key===button.dataset.rule);
      for (const b of choices) b.setAttribute('aria-pressed',String(b===button));
      // 同一笔比较的四条曲线共用日期，切换规则时保留正在查的交易日。
      const cursor=grid.querySelector('.sl-cursor input')?.value;
      const calendarOpen=grid.querySelector('.gs-monthly')?.open;
      grid.innerHTML=detail(d,item);
      const slider=grid.querySelector('.sl-cursor input');
      if (cursor !== undefined) {
        slider.value=cursor;
        slider.dispatchEvent(new Event('input',{bubbles:true}));
      }
      const calendar=grid.querySelector('.gs-monthly');
      calendar.open=Boolean(calendarOpen);
      calendar.onclick = ev => {
        const selected=ev.target.closest('[data-month-index]');
        if (!selected) return;
        slider.value=selected.dataset.monthIndex;
        slider.dispatchEvent(new Event('input',{bubbles:true}));
        slider.focus({preventScroll:true});
        grid.querySelector('.gs-curve').scrollIntoView({block:'center'});
      };
    }
    for(const b of choices) b.onclick=()=>choose(b);
    choose(Array.from(choices).find(b=>b.dataset.rule===query.rule) || choices[0]);
  }

  async function open(screen,seq) {
    document.title='选股实验室 · 观市';
    screen.innerHTML=`<div class="sl-page">
      <div class="sl-line"><h1>选股实验室</h1><a class="v2-btn" href="#screener">返回选股</a></div>
      <p>用同一笔钱比较四套规则。可以比较历史模拟和当晚留下的记录。结果不能预测未来收益，也不会创建委托。</p>
      <form class="v2-card sl-form">
        <label>模拟本金（元）<input name="cash" type="number" step="1" min="10000" max="100000000" value="100000" required></label>
        <div class="sl-presets">${[3,5,10,20,50].map(n=>`<button class="v2-btn" type="button" data-cash="${n*10000}">${n} 万</button>`).join('')}</div>
        <label>截止日（留空取最新）<input type="date" name="as_of"></label>
        <button type="submit" class="v2-btn primary">比较收益</button>
      </form>
      <div class="sl-status" role="status"></div><div class="sl-result"></div>
    </div>`;
    const form=screen.querySelector('.sl-form'), status=screen.querySelector('.sl-status'), target=screen.querySelector('.sl-result');
    let request=0;
    const cash=form.elements.cash, day=form.elements.as_of;
    if (query?.owner !== currentUser?.id) reset();
    if (query) {
      cash.value = query.cash;
      day.value = query.as_of;
    } else if (Tonight.amount() !== null) cash.value = Tonight.amount();
    const active=id=>id===request && seq===navGeneration && form.isConnected && !redirectingToAuth;
    async function load() {
      const id=++request;
      for (const preset of form.querySelectorAll('[data-cash]')) {
        preset.setAttribute('aria-pressed',String(Number(preset.dataset.cash)===cash.valueAsNumber));
      }
      status.textContent='正在逐日核算四套规则和滚动窗口…';
      target.replaceChildren();
      const payload={cash:cash.valueAsNumber};
      if (day.value) payload.as_of=day.value;
      try {
        const data=await api('/api/v2/quant/selection','POST',payload);
        if (!active(id) || !await ActionCenter.sameSession(seq) || !active(id)) return;
        query={owner:currentUser?.id,cash:payload.cash,as_of:payload.as_of || '',rule:query?.rule};
        if (!data.ready) {status.textContent=data.reason+' 仍可返回实时选股榜查看候选。'; target.innerHTML=forwardPanel(data.forward); return;}
        show(target,data);
        const gap = data.cutoff_source==='unknown' ? '，交易日历待核实' :
          data.end>=data.cutoff ? '' : data.cutoff_source==='selected' ? '，与所选截止日有间隔，候选为历史快照' :
          `，最近已收盘交易日为 ${data.cutoff}，数据尚未补齐`;
        status.textContent=`数据截至 ${data.end}${gap} · 点选下方规则查看风险与候选`;
      } catch(err) {
        if (active(id)) {target.replaceChildren(); status.textContent=displayError(err)+'，可重新比较。';}
      }
    }
    form.onsubmit=e=>{e.preventDefault();load();};
    form.oninput=()=>{request++;target.replaceChildren();
      for (const preset of form.querySelectorAll('[data-cash]')) preset.setAttribute('aria-pressed','false');
      status.textContent='条件已更改，请重新比较。';};
    for(const b of form.querySelectorAll('[data-cash]')) b.onclick=()=>{cash.value=b.dataset.cash;form.requestSubmit();};
    await load();
  }
  return {open,reset};
})();

/* 仅在当前页面会话复用主动填写的试算本金，不读取余额或创建委托。 */
const Tonight = (() => {
  let cash = null, cap = 25;
  const clear = () => { cash = null; cap = 25; };
  const amount = () => cash;

  function select(sources, limit) {
    const rows = sources.flatMap(s => s.rows);
    const flagged = new Set(rows.filter(r => r.risks.length).map(r => r.code));
    const seen = new Set(), over = new Set(), blocked = new Set();
    const cards = [];
    for (const source of sources) {
      for (const item of source.rows) {
        if (item.change === 'held' || seen.has(item.code)) continue;
        if (flagged.has(item.code)) { blocked.add(item.code); continue; }
        if (limit !== null && item.minimum_fen > limit) { over.add(item.code); continue; }
        seen.add(item.code);
        cards.push({item, label:source.label});
        break;
      }
    }
    const skipped = [...blocked, ...over].map(code=>{
      const row=rows.find(r=>r.code===code);
      const why=blocked.has(code) ? '已有风险标记' : `最低 ${fmtMoney(row.minimum_fen/100)}，超过预算`;
      return `${row.name}（${code}）· ${why}`;
    });
    return {cards, over:over.size, blocked:blocked.size, skipped};
  }

  function render(el, data, isCurrent) {
    const limit = cash === null ? null : cash * cap; // 元 × 整数百分数，结果为分
    const {cards, over, blocked, skipped} = select(data.sources, limit);
    const waiting = data.sources.filter(s => !s.ready).map(s => s.label);
    const note = [];
    if (limit !== null) note.push(`单只上限 ${fmtMoney(limit / 100)}`);
    if (over) note.push(`选出前跳过 ${over} 只超预算`);
    if (blocked) note.push(`选出前跳过 ${blocked} 只有风险标记`);
    if (waiting.length) note.push(waiting.join('、') + '待核实');
    const empty = waiting.length === data.sources.length
      ? '这次收盘还没有可核对的记录。可先看实时榜，稍后再查。'
      : '暂无符合条件的变化，不必凑满名单。';
    el.innerHTML = `<p class="tn-status">${escapeHtml(note.join(' · ') || '未限制预算')}</p>
      <div class="ht-tonight-slot" data-ht-host="tonight"></div>
      ${skipped.length ? `<details><summary>跳过了哪些，为什么</summary><p>每组找到第一只合适的就停止，跳过数只包含已检查的股票，同股只算一次。</p>
        ${skipped.map(line=>`<p>${escapeHtml(line)}</p>`).join('')}</details>` : ''}
      ${cards.length ? `<div class="tn-list">${cards.map(({item:r,label}) => {
        const change = r.change === 'new' ? '新进候选' : r.change === 'first' ? '无上期对照' :
          `第 ${r.previous_rank} → ${r.rank} 名`;
        return `<article data-tn-code="${escapeHtml(r.code)}">
          <div class="tn-meta">${escapeHtml(label)} <b>${escapeHtml(change)}</b></div>
          <a href="#watch?code=${encodeURIComponent(r.code)}">${escapeHtml(r.name)} <small>${escapeHtml(r.code)}</small> ↗</a>
          <div>${escapeHtml(r.lot)} 股含费约 <strong>${escapeHtml(fmtMoney(r.minimum_fen / 100))}</strong></div>
          <p>${escapeHtml(r.reason || '入选收盘榜前三，详情见复盘。')}</p>
          <details><summary>何时需重看</summary>
            <p>${escapeHtml(r.invalidation || '缺少失效条件，先核对走势与公告。')}</p>
            收盘 ${escapeHtml(fmtMoney(r.price))} · 买入费 ${escapeHtml(fmtMoney(r.fee_fen / 100))}
          </details>
        </article>`;
      }).join('')}</div>` : `<p>${empty}</p>`}`;
    if (typeof HithinkView !== 'undefined') {
      const slot = el.querySelector('[data-ht-host="tonight"]');
      HithinkView.mountTonight(slot, {
        items: cards.map(({item}) => item),
        referenceDate: data.day,
        cardsRoot: el,
        ownerId: typeof currentUser !== 'undefined' ? (currentUser?.id ?? null) : null,
        isActive: () => el.isConnected && (typeof isCurrent !== 'function' || isCurrent()),
        onMessage: msg => { if (typeof showToast === 'function') showToast(msg); },
      });
    }
  }

  function mount(host, seq, expand = false) {
    if (!host) return;
    host.innerHTML = `<details class="v2-card tn-panel"><summary>今晚先看 <span>收盘变化 · 按本金筛选</span></summary>
      <div class="tn-body"></div></details>`;
    const panel = host.firstElementChild, body = panel.querySelector('.tn-body');
    const current = () => panel.isConnected && seq === navGeneration && !redirectingToAuth;
    async function load() {
      body.textContent = '正在核对最近两次收盘…';
      try {
        const d = await api('/api/v2/quant/tonight');
        if (!current() || !await ActionCenter.sameSession(seq) || !current()) return;
        if (!d.day) { body.textContent = '交易日历待确认，暂不比较。'; return; }
        body.innerHTML = `<p>${escapeHtml(d.day)} 收盘${d.previous ? ' · 对比 '+escapeHtml(d.previous) : ''}。每组从前三名中取一只新入选或排名上升的股票，没有上期记录时单独标明。</p>
          <form class="tn-budget">
            <label>模拟本金（元）<input name="cash" type="number" min="10000" max="100000000" step="1" placeholder="不限制" value="${escapeHtml(cash ?? '')}"></label>
            <label>单只上限（%）<input name="cap" type="number" min="1" max="100" step="1" value="${escapeHtml(cap)}" required></label>
            <button class="v2-btn primary" type="submit">筛选</button>
            <button class="v2-btn" type="button">清除</button>
          </form>
          <div class="tn-picks" aria-live="polite"></div>
          <div class="tn-foot"><span>仅排除已有风险标记，未全面核验公告。开盘价可能变化。</span>
            <a href="#screener?view=selection">比较选股规则 →</a><a href="#trade?tab=quant">试跑模拟策略 →</a></div>`;
        const form = body.querySelector('form'), picks = body.querySelector('.tn-picks');
        body.querySelector('a[href="#screener?view=selection"]').onclick = () => {
          if (cash !== null) SelectionLab.reset();
        };
        form.oninput = () => { picks.textContent = '预算已修改，点筛选查看结果。'; };
        form.onsubmit = event => {
          event.preventDefault();
          cash = form.elements.cash.value === '' ? null : form.elements.cash.valueAsNumber;
          cap = form.elements.cap.valueAsNumber;
          render(picks, d, current);
        };
        form.querySelector('[type=button]').onclick = () => {
          clear();
          form.elements.cash.value = '';
          form.elements.cap.value = cap;
          render(picks, d, current);
        };
        render(picks, d, current);
      } catch (error) {
        if (!current()) return;
        body.textContent = displayError(error);
        const retry = document.createElement('button');
        retry.className = 'v2-btn sm';
        retry.textContent = '重新核对';
        retry.onclick = load;
        body.append(retry);
      }
    }
    panel.ontoggle = () => { if (panel.open && !body.hasChildNodes()) load(); };
    if (expand) panel.open = true;
  }

  return {mount, clear, amount, limit:()=>cash===null ? null : cash*cap/100, percent:()=>cap};
})();
