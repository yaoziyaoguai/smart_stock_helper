'use strict';

const PersonalRecords = (() => {
  const base = '/api/v2/personal/';
  const reportNames = {reported:'已操作', partial:'部分执行', skipped:'未做', changed_mind:'改主意', busy:'没时间', unfilled:'未成交', revoked:'撤销自报'};
  const entryNames = {snapshot:'持仓快照', dividend:'现金分红', bonus:'送转', tax:'补税', deposit:'入金', withdrawal:'出金'};
  const fees = {commission:'佣金', transfer:'过户费', stamp:'印花税', other:'其他规费(经手/证管)'};
  const classifications = {new:'新增', duplicate:'重复', conflict:'冲突', unidentified:'无成交号待确认'};
  const fields = {date:'业务日期', time:'时间', direction:'业务类型', code:'证券代码', market:'市场', order_ref:'委托编号',
    trade_ref:'成交编号', quantity:'股数', price:'成交价', amount:'成交额', ...fees, other:'其他费用', reg_fee:'规费', handling:'经手费', regulation:'证管费', fee:'费用合计', net:'净发生额', avg_cost:'成本价'};
  function buildSample(asOf) {
    // 锚定到不晚于当前系统时点的相邻两日，保证在历史回放与实盘任意日期下都不会误触发“未来日期”拦截
    const base = typeof asOf === 'string' && /^\d{4}-\d{2}-\d{2}/.test(asOf) ? asOf.slice(0, 10) : '2025-12-10';
    const hm = typeof asOf === 'string' && asOf.length >= 19 ? asOf.slice(11, 19) : '23:59:59';
    const shift = hm < '10:03:01' ? 86400000 : 0;
    const sellMs = new Date(base + 'T00:00:00Z').getTime() - shift;
    const sellDay = new Date(sellMs).toISOString().slice(0, 10);
    const buyDay = new Date(sellMs - 86400000).toISOString().slice(0, 10);
    return `日期,时间,方向,市场,证券代码,委托编号,成交编号,股数,成交价,成交额,佣金,过户费,印花税,其他费用,费用合计,净发生额
${buyDay},10:01:00,买入,沪A,600036,A01,F01,100,10.00,1000.00,,,,,,
${buyDay},10:01:02,买入,沪A,600036,A01,F02,200,10.10,2020.00,,,,,,
${buyDay},,合计,沪A,600036,A01,,300,,3020.00,5.00,0.01,0,0,5.01,-3025.01
${sellDay},10:03:01,卖出,沪A,600036,A02,F03,300,10.50,3150.00,5.00,0.02,1.58,0,6.60,3143.40`;
  }
  let handoff = null;
  function fromAction(item) {
    handoff = {owner:currentUser?.id, id:item.id, receipt:item.receipt_only && item.kind === 'price' ? item : null};
  }

  function fen(value) {
    if (value === null) return '未知';
    return `${value < 0 ? '−' : ''}${Math.trunc(Math.abs(value) / 100)}.${String(Math.abs(value) % 100).padStart(2,'0')}`;
  }
  const codeOf = item => item.code === null ? '' : item.code.split('.').at(-1);
  const sideOf = side => side === 'buy' ? '买入' : '卖出';
  const nameOf = (item, names) => (item && item.code && names && names[item.code]) ? ` ${escapeHtml(names[item.code])}` : '';
  const title = (row, names) => `${escapeHtml(codeOf(row))}${nameOf(row, names)} ${row.kind === 'trade' ? sideOf(row.side) : entryNames[row.kind]}`;
  const timestamp = value => value.replace('T',' ') + (value.length === 16 ? ':00' : '');
  const identify = (item, names) => `${escapeHtml(item.business_at)} · ${escapeHtml(codeOf(item))}${nameOf(item, names)} ${sideOf(item.side)}`;

  let destination = null;
  function locate(item, asOf = null) {
    destination = {item, asOf, owner: currentUser?.id};
  }

  function focusEvidence(root, target) {
    const source = Array.from(root.querySelectorAll('[data-source]')).find(el => el.dataset.source === target);
    const node = source || byId(target) || byId('pr-issues');
    if (!node) return;
    const parent = node.closest('details');
    if (parent) parent.open = true;
    if (node.matches('details')) node.open = true;
    node.tabIndex = -1;
    node.focus();
    node.scrollIntoView({block:'center'});
  }

  function checklist(data, history) {
    const items = data.issues;
    return `<section id="pr-issues" class="v2-card ac-panel"><div class="ac-line"><h2>盘后核账 <small>${items.length} 项待核</small></h2>
      ${history ? '' : '<button type="button" class="v2-btn sm" id="pr-check">只核余额和持仓</button>'}</div>
      ${items.map((r,i) => `<button type="button" class="v2-btn pr-jump" data-issue="${i}">${escapeHtml(r.kind)} · ${escapeHtml(r.reason)} →</button>`).join('')}
      ${history ? '' : `<form id="pr-checkpoint" class="v2-form-grid" hidden>
        <p>按券商显示的资金余额核对，请勿填写可用或可取资金。核对记录不会调整现金、数量或成本。</p>
        <div class="pr-fields"><label class="v2-field">业务时点（上海）<input id="pr-at" type="datetime-local" step="1" required></label>
          <label class="v2-field">资金余额（元，可空）<input id="pr-cash" inputmode="decimal" placeholder="未提供"></label></div>
        <label class="v2-field">脱敏来源<input id="pr-source" required maxlength="48" placeholder="如盘后资金页"></label>
        <label class="v2-field">持仓范围<select id="pr-scope"><option value="partial">局部抽查，未列出的不核对</option><option value="full">完整清单，留空表示确认空仓</option></select></label>
        <label class="v2-field">证券代码和股数，每行一只<textarea id="pr-shares" rows="3" placeholder="000001 100"></textarea></label>
        <p role="alert" id="pr-check-error"></p>
        <div class="ac-buttons"><button type="submit" id="pr-save-check" class="v2-btn primary">保存核对证据</button>
          <button class="v2-btn" type="button" id="pr-check-cancel">取消</button></div></form>`}
      ${data.checkpoints.length ? `<details id="pr-checks"><summary>已保存的核对证据 · ${data.checkpoints.length} 份</summary>
        ${data.checkpoints.map((r,i) => `<article class="pr-item" data-source="${escapeHtml(r.id)}">
          <b>${escapeHtml(r.source)} · 第 ${r.revision} 版</b>
          <div>${escapeHtml(r.as_at)} · 资金余额 ${fen(r.cash_fen)} 元 · ${r.scope==='full'?'完整清单':'局部抽查'}</div>
          ${Object.entries(r.differences).map(([code,n])=>`<div>${escapeHtml(code)} · 券商 ${r.positions[code] ?? 0} 股 · 差 ${n===null?'未知':(n>0?'+':'')+n+' 股'}</div>`).join('')}
          <small>记入时间 ${escapeHtml(r.recorded_at)}</small>
          ${history?'':`<button type="button" data-correct="${i}" class="v2-btn sm">更正</button>`}</article>`).join('')}
      </details>` : ''}
      </section>`;
  }

  function bindChecks(data, save) {
    const box = byId('pr-issues');
    for (const b of box.querySelectorAll('[data-issue]')) {
      b.onclick = () => focusEvidence(byId('pr-book'), data.issues[Number(b.dataset.issue)].target);
    }
    if (!save) return;
    const form = byId('pr-checkpoint');
    let editing;
    const show = r => {
      editing = r;
      form.reset();
      byId('pr-check-error').textContent = '';
      byId('pr-at').value = (r?.as_at || data.as_of).replace(' ','T');
      if (r) {
        byId('pr-cash').value = r.cash_fen===null ? '' : fen(r.cash_fen).replace('−','-');
        byId('pr-scope').value = r.scope;
        byId('pr-source').value = r.source;
        byId('pr-shares').value = Object.entries(r.positions).map(pair => pair.join(' ')).join('\n');
      }
      byId('pr-save-check').textContent = r ? '确认更正并保留旧版' : '保存核对证据';
      form.hidden = false;
      byId('pr-at').focus();
      form.scrollIntoView({block:'center'});
    };
    byId('pr-check').onclick = () => show(null);
    byId('pr-check-cancel').onclick = () => { form.hidden=true; byId('pr-check').focus(); };
    for (const b of box.querySelectorAll('[data-correct]')) b.onclick = () => show(data.checkpoints[Number(b.dataset.correct)]);
    form.onsubmit = e => {
      e.preventDefault();
      const positions = Object.create(null);
      for (const line of byId('pr-shares').value.split('\n')) {
        if (!line.trim()) continue;
        const m = /^((?:(?:sh|sz|bj)\.)?\d{6})[\s,]+(\d+)$/i.exec(line.trim());
        if (!m || Object.hasOwn(positions,m[1])) {
          byId('pr-check-error').textContent = '每行填写代码和股数，不能重复。';
          return;
        }
        positions[m[1]] = Number(m[2]);
      }
      save('checkpoint',{id:editing?.id, revision:editing?.revision ?? 0, as_at:timestamp(byId('pr-at').value),
        cash:byId('pr-cash').value.trim(), source:byId('pr-source').value.trim(), scope:byId('pr-scope').value,positions});
    };
  }

  function summary(data) {
    const s = data.summary;
    return `<section class="v2-card ac-panel" id="pr-summary">
      <h2>凭证核算 <small>单位：元</small></h2>
      <dl class="ac-facts"><dt>已实现净收益</dt><dd id="pr-realized">${fen(s.realized_pnl_fen)}</dd>
        <dt>净现金变动</dt><dd>${fen(s.cash_delta_fen)}</dd><dt>其中外部资金</dt><dd>${fen(s.external_flow_fen)}</dd>
        <dt>余额差额（首尾）</dt><dd>${s.balance_difference_fen === null ? '待核对' : fen(s.balance_difference_fen)}</dd></dl>
      ${s.balance_intervals.map(i => `<p><a href="#pr-versions" data-balance="${escapeHtml(i.source_ids.at(-1))}">${escapeHtml(i.start_at)} 至 ${escapeHtml(i.end_at)}</a>
        · ${i.difference_fen === null ? (i.status === 'conflict' ? '余额冲突' : '现金证据不全') : (i.difference_fen>0?'+':'')+fen(i.difference_fen)+' 元'}</p>`).join('')}
      ${s.gaps.filter(g => !g.includes('余额待查差额')).map(g => `<p class="pr-warning">${escapeHtml(g.replace(/^[a-f0-9]{64}：/, ''))}</p>`).join('')}
      ${s.positions.map(p => { const nm = data.code_names?.[p.code]; return `<p><b>${nm ? escapeHtml(nm) + ' · ' : ''}${escapeHtml(p.code)}</b> · ${p.quantity} 股 · 成本 ${fen(p.cost_fen)} 元</p>`; }).join('')}
    </section>`;
  }

  function reportLabel(r, names) {
    return `${identify(r, names)} · ${reportNames[r.status]} · 第 ${r.version} 版`;
  }

  function reports(data, history) {
    const missing = data.pending.filter(a => !data.reports.some(r => r.event_id === a.id));
    return `<section class="v2-card ac-panel" id="pr-reports"><h2>手动随手记 <small>成交以交割单为准</small></h2>
      <div id="pr-editor"></div>
      ${missing.map(a => `<article class="pr-row"><span>${escapeHtml(a.observed_at)} · ${escapeHtml(a.reason)}</span>
        ${history ? '' : `<button class="v2-btn sm" data-edit-report="${escapeHtml(a.id)}">登记本次操作</button>`}</article>`).join('')}
      ${data.reports.map(r => {
        const matches = data.links.filter(l => l.event_id === r.event_id);
        return `<article class="pr-item" data-report="${r.status}">
          <div class="pr-row"><b>${reportLabel(r, data.code_names)}</b>${history ? '' : `<button class="v2-btn sm" data-edit-report="${r.event_id}">修改或撤销</button>`}</div>
          <div>${r.quantity === null ? '股数未填' : r.quantity+' 股'} · ${r.price === null ? '价格未填' : escapeHtml(r.price)+' 元'}${r.note ? ' · '+escapeHtml(r.note) : ''}</div>
          <small>${escapeHtml(r.recorded_at)} 登记 · ${matches.length ? `已关联 ${matches.length} 笔凭证` : '未关联凭证'}</small>
        </article>`;
      }).join('')}
      ${!missing.length && !data.reports.length ? '<p>尚无随手记。可从<a href="#actions">今日待办</a>选择「我已在券商操作」。</p>' : ''}
    </section>`;
  }

  function editReport(data, eventId, save) {
    const event = data.pending.find(a => a.id === eventId);
    const prior = data.reports.find(r => r.event_id === eventId);
    const item = prior === undefined ? event : prior;
    if (!item) return;
    const day = prior ? prior.business_at.slice(0,10) : event.observed_at.slice(0,10);
    const editor = byId('pr-editor');
    editor.innerHTML = `<form id="pr-report" class="v2-form-grid">
      ${event?.late ? '<p>独立补记 · 原通知仍已过期，不改当时的决定。</p>' : ''}
      <p>实际成交可独立导入。要归到某版计划，需有成交前已核验的该版到价提醒。</p>
      <div><b>${escapeHtml(data.account.alias)}</b> · ${event ? escapeHtml(event.reason) : '已登记的行动'} <a href="#actions?id=${encodeURIComponent(eventId)}">来源卡片</a></div>
      <div class="pr-fields">
        <label class="v2-field">代码<input id="pr-code" required pattern="[0-9]{6}" inputmode="numeric" maxlength="6" value="${escapeHtml(codeOf(item))}" ${event?.code || prior?.code ? 'readonly' : ''}></label>
        <label class="v2-field">操作日期<input id="pr-date" type="date" value="${day}" required></label>
        <label class="v2-field">方向<select id="pr-side" required><option value="">请选择</option><option value="buy">买入</option><option value="sell">卖出</option></select></label>
        <label class="v2-field">本人选择<select id="pr-status">${Object.entries(reportNames).filter(([v]) => prior || v !== 'revoked').map(([v, name]) => `<option value="${v}">${name}</option>`).join('')}</select></label>
        <label class="v2-field">实际股数（选填）<input id="pr-quantity" type="number" min="1" max="100000000" value="${escapeHtml(prior?.quantity)}"></label>
        <label class="v2-field">实际价格（选填）<input id="pr-price" inputmode="decimal" value="${escapeHtml(prior?.price)}" placeholder="未知请留空"></label>
      </div>
      <label class="v2-field">备注（选填）<input id="pr-note" maxlength="240" value="${escapeHtml(prior?.note)}" placeholder="不要填写券商账号或身份信息"></label>
      <div class="ac-buttons"><button class="v2-btn primary" id="pr-save-report">保存随手记</button><button class="v2-btn" type="button" id="pr-close-report">取消</button></div>
    </form>`;
    if (prior) {
      byId('pr-side').value = prior.side;
      byId('pr-status').value = prior.status;
    }
    byId('pr-close-report').onclick = () => editor.replaceChildren();
    byId('pr-report').onsubmit = e => {
      e.preventDefault();
      const quantity = byId('pr-quantity').value;
      const price = byId('pr-price').value.trim();
      save('report', {event_id:eventId, late_receipt:event?.late === true, version:prior ? prior.version : 0, code:byId('pr-code').value,
        side:byId('pr-side').value, status:byId('pr-status').value, business_at:byId('pr-date').value,
        quantity:quantity === '' ? null : Number(quantity), price:price === '' ? null : price, note:byId('pr-note').value});
    };
    editor.scrollIntoView({block:'center'});
    byId('pr-side').focus({preventScroll:true});
  }

  function amounts(row) {
    if (row.kind === 'snapshot') return `持仓 ${row.quantity} 股 · ${row.cost_basis === 'unknown' ? '成本未知' : `含费成本 ${escapeHtml(row.price)} 元/股`}`;
    if (row.kind === 'bonus') return `增加 ${row.quantity} 股`;
    const pieces = [];
    if (row.unexplained_fen) pieces.push(`相差 ${escapeHtml(fen(row.unexplained_fen))} 元，请核对费用或税款`);
    if (row.kind === 'trade') pieces.push(`${row.quantity} 股 × ${escapeHtml(row.price)} 元`);
    pieces.push(`金额 ${fen(row.amount_fen)}`, `税费 ${fen(row.fee_fen)}`, `净现金 ${fen(row.net_cash_fen)}`);
    const feeParts = row.kind === 'trade' ? `<details><summary>费用分项</summary>${Object.entries(fees).map(([key,name]) => `${name} ${fen(row.fees[key])}`).join(' · ')}</details>` : '';
    return `<div>${pieces.join(' · ')}</div>${feeParts}`;
  }

  function revealImport() {
    const section = byId('pr-import');
    if (section) {
      section.open = true;
      section.querySelector('summary').focus({preventScroll:true});
      section.scrollIntoView({block:'start'});
      showToast('已展开交割单导入区：选择券商 Excel（.xls/.xlsx）或 CSV，先预览核对再确认入账');
    } else if (byId('pr-alias')) {
      byId('pr-new').open = true;
      byId('pr-new').dataset.thenImport = 'yes';
      const hint = byId('pr-new-step-hint');
      if (hint) hint.hidden = false;
      byId('pr-alias').focus();
      showToast('第 1 步：先填一个账本别名（如“招商证券”），建好后自动展开交割单上传');
    }
  }

  function importer() {
    return `<details class="v2-card ac-panel" id="pr-import"><summary>导入交割单或持仓快照</summary>
      <form class="v2-form-grid" id="pr-input" autocomplete="off">
        <div class="pr-fields"><label class="v2-field">凭证类型<select id="pr-kind"><option value="statement">交割单 / 资金流水</option><option value="snapshot">持仓快照</option></select></label>
          <label class="v2-field">核对现金余额（选填）<input id="pr-balance" inputmode="decimal" placeholder="元，不会自动补账"></label></div>
        <div id="pr-snapshot" hidden><div class="pr-fields">
          <label class="v2-field">快照时间（上海）<input id="pr-as-at" type="datetime-local" step="1"></label>
          <label class="v2-field">成本口径<select id="pr-basis"><option value="">请选择</option><option value="inclusive">含费成本</option><option value="unknown">成本未知</option></select></label>
        </div><p>按「代码 数量 成本」粘贴。快照仅证明当时持仓，不推断成交或费用。</p></div>
        <details><summary>支持主流券商原文件直导与字段说明</summary>
          <p>支持直接选择东方财富、同花顺、华泰、招商、中信、国君、银河等导出的交割单（<code>.csv / .tsv / .xls / .xlsx</code>），自动跳过顶部说明行及逆回购/理财结息流水，并兼容券商合并均价。</p>
          <p>红利入账按分红，股息红利税补缴按补税，银证转入和转出按证券账户的入金和出金。预览时核对净发生额的正负与费用。</p>
        </details>
        <p>支持直接选择券商导出的原文件：文件仅在本机浏览器与你的私有账本内脱敏解析，自动剥离股东号/资金号等敏感列（若手工粘贴文本，请勿粘贴姓名与身份证号）。</p>
        <label class="v2-field">交割单文件（CSV / TSV / XLS / XLSX）<input id="pr-file" type="file" accept=".csv,.tsv,.txt,.xls,.xlsx"></label>
        <span role="status" id="pr-file-status"></span>
        <label class="v2-field">粘贴或检查原文<textarea id="pr-text" required rows="5" maxlength="204800"></textarea></label>
        <label class="ac-check" id="pr-rounded-wrap" title="常规无需勾选；仅当同笔委托分多次成交、券商导出四舍五入合并均价提示金额相差几分钱时勾选"><input id="pr-allow-rounded" type="checkbox">兼容券商合并均价（常规免勾，仅分笔合并差几分钱时启用）</label>
        <div class="pr-row"><button type="button" id="pr-example" class="v2-btn">填入脱敏示例</button>
          <button id="pr-preview" class="v2-btn primary">预览并核对</button></div>
      </form><div id="pr-result" aria-live="polite"></div></details>`;
  }

  function previewHtml(result, data) {
    const snapshot = result.kind === 'snapshot';
    const count = key => result.items.filter(item => item.classification === key).length;
    const mapping = Object.entries(result.mapping).map(([name, value]) => snapshot
      ? `${fields[name]}：${value === null ? '未提供' : '第 '+value+' 列'}` : `${escapeHtml(name)} → ${fields[value]}`).join(' · ');
    const conflict = count('conflict');
    const unidentified = count('unidentified');
    const sheetList = Array.isArray(result.sheets) && result.sheets.length > 1 ? result.sheets : [];
    const awaitingSheetPick = sheetList.length > 1 && !result.selected_sheet && !result.items.length
      && result.errors.length === 1 && String(result.errors[0].reason || '').includes('检测到多张非空工作表');
    const sheetPickerHtml = sheetList.length
      ? `<div class="pr-sheet-picker" role="group" aria-label="选择导入工作表" style="margin:8px 0;padding:10px 12px;border:1px solid var(--brand-c, var(--border));border-radius:8px;background:var(--surface-2)">
          <div style="font-size:13px;margin-bottom:8px"><b>检测到 ${sheetList.length} 张非空工作表</b>${result.selected_sheet ? `（当前预览：<b>${escapeHtml(result.selected_sheet)}</b>）` : ' —— 请先点选要导入的成交明细表（自动避免把汇总说明页重复记账）'}：</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${sheetList.map(sh => {
              const active = result.selected_sheet === sh.name;
              const lbl = `${sh.name}${sh.hidden ? ' [隐藏]' : ''} (${sh.row_count}行)`;
              return `<button type="button" class="v2-btn sm${active ? ' primary' : ''}" data-pr-sheet="${escapeHtml(sh.name)}" aria-pressed="${active}">${escapeHtml(lbl)}</button>`;
            }).join('')}
          </div>
        </div>`
      : '';
    if (awaitingSheetPick) {
      return `<section id="pr-review" tabindex="-1">
        <h2>核对账户：${escapeHtml(result.account.alias)}</h2>
        ${sheetPickerHtml}
        <div class="ac-buttons"><button id="pr-cancel" class="v2-btn">取消预览</button></div>
      </section>`;
    }
    return `<section id="pr-review" tabindex="-1">
      <h2>核对账户：${escapeHtml(result.account.alias)}</h2>
      ${sheetPickerHtml}
      ${result.balance_fen === null ? '' : `<p>本次核对余额 ${fen(result.balance_fen)} 元 · 未生成调整单</p>`}
      <p>${Object.keys(classifications).map(k => `${classifications[k]} ${count(k)}`).join(' · ')} · <span title="尚未与盘后计划卡关联核对的成交笔数，不影响本次正常入账">待关联计划 ${result.unmatched}</span>${Array.isArray(result.ignored) && result.ignored.length ? ` · 已跳过非股流水 ${result.ignored.length}` : ''} · 错误 ${result.errors.length}</p>
      ${mapping ? `<details><summary>已识别表头字段（点此展开核对）</summary>${mapping}</details>` : ''}
      ${Array.isArray(result.ignored) && result.ignored.length ? `<details><summary>已自动跳过 ${result.ignored.length} 条非股票/汇总流水（不影响股票与分红入账）</summary>${result.ignored.map(ig => `<p style="font-size:12px;color:var(--text-sub);margin:4px 0">${ig.line ? '第 '+ig.line+' 行：' : ''}${escapeHtml(ig.reason)}</p>`).join('')}</details>` : ''}
      ${result.errors.map(e => `<p class="pr-warning">${e.line === null ? '' : '第 '+e.line+' 行：'}${escapeHtml(e.reason)}</p>`).join('')}
      ${result.errors.some(e => String(e.reason || '').includes('汇总均价')) ? '<p><button type="button" id="pr-retry-rounded" class="v2-btn sm">按券商合并均价一键兼容重算</button></p>' : ''}
      ${result.items.map(row => {
        const prior = row.classification === 'conflict' ? data.entries.find(e => e.entry_key === row.entry_key) : null;
        return `<article class="pr-item" data-classification="${row.classification}">
          <b>第 ${row.line} 行 · ${classifications[row.classification]} · ${title(row, result.code_names || data.code_names)}</b> ${escapeHtml(row.business_at)}
          ${row.candidate_batch ? `<small>${escapeHtml(row.changes.join('、') || '与已导入内容一致，不重复记账')}</small><details><summary>查看核验依据</summary>同号原批次 ${escapeHtml(row.candidate_batch)}</details>` : ''}
          ${prior ? `<div class="pr-warning">上一版：${amounts(prior)}</div><b>本次：</b>` : ''}
          ${snapshot ? `<div>此前 ${row.before_qty === null ? '无记录' : row.before_qty+' 股'} → </div>` : ''}${amounts(row)}
        </article>`;
      }).join('')}
      ${conflict ? '<label class="ac-check"><input id="pr-accept-conflicts" type="checkbox">确认更正冲突行，保留旧版并重新核对关联</label>' : ''}
      ${unidentified ? '<label class="ac-check"><input id="pr-accept-unidentified" type="checkbox">已逐笔核实无编号记录，确认分别入账</label>' : ''}
      <div class="ac-buttons"><button id="pr-cancel" class="v2-btn">取消预览</button>
        ${result.preview_token && (result.items.length > count('duplicate') || (result.balance_fen !== null && !result.repeated)) ? '<button id="pr-confirm" class="v2-btn primary">确认记入个人账户</button>' : ''}</div>
    </section>`;
  }

  function bindImport(data, perform, save) {
    const raw = byId('pr-text'), input = byId('pr-input'), result = byId('pr-result');
    const kind = byId('pr-kind'), file = byId('pr-file'), status = byId('pr-file-status');
    let revision = 0;
    let binaryBase64 = '';
    let selectedSheetName = '';
    function toBase64(buf) {
      const bytes = new Uint8Array(buf);
      const chunks = [];
      for (let i = 0; i < bytes.length; i += 8192) {
        chunks.push(String.fromCharCode(...bytes.subarray(i, i + 8192)));
      }
      return btoa(chunks.join(''));
    }
    function isBinarySpreadsheet(buf, name) {
      const bytes = new Uint8Array(buf);
      const isZip = bytes.length >= 4 && bytes[0] === 0x50 && bytes[1] === 0x4b && bytes[2] === 0x03 && bytes[3] === 0x04;
      const isOle = bytes.length >= 8 && bytes[0] === 0xd0 && bytes[1] === 0xcf && bytes[2] === 0x11 && bytes[3] === 0xe0;
      return isZip || isOle || /\.xlsx$/i.test(name || '');
    }
    function invalidate() {
      revision++;
      result.replaceChildren();
    }
    input.oninput = ev => {
      if (ev && ev.target === raw) {
        binaryBase64 = '';
        selectedSheetName = '';
      }
      invalidate();
    };
    kind.onchange = () => {
      binaryBase64 = '';
      selectedSheetName = '';
      invalidate();
      const snapshot = kind.value === 'snapshot';
      byId('pr-snapshot').hidden = !snapshot;
      byId('pr-as-at').required = snapshot;
      byId('pr-basis').required = snapshot;
    };
    byId('pr-example').onclick = () => {
      binaryBase64 = '';
      selectedSheetName = '';
      invalidate();
      raw.value = kind.value === 'snapshot' ? '000001 300 10.03' : buildSample(data.as_of);
      status.textContent = '合成示例（非真实凭证）';
    };
    file.onclick = () => { file.value = ''; };
    file.onchange = () => {
      const selected = file.files[0];
      if (!selected) return;
      binaryBase64 = '';
      selectedSheetName = '';
      invalidate();
      raw.value = '';
      const maxSize = /\.(xls|xlsx)$/i.test(selected.name || '') ? 262144 : 204800;
      if (selected.size > maxSize) { status.textContent = `文件超过 ${Math.round(maxSize / 1024)} KB，请拆分后导入`; return; }
      const at = revision;
      const reader = new FileReader();
      reader.onerror = () => { status.textContent = '读取失败，请重新选择或粘贴文本'; };
      reader.onload = () => {
        if (at !== revision) return;
        if (kind.value === 'statement' && isBinarySpreadsheet(reader.result, selected.name)) {
          binaryBase64 = toBase64(reader.result);
          raw.value = `[已载入 Excel 交割单：${selected.name}（${(selected.size / 1024).toFixed(1)} KB），点击「预览并核对」自动解析并剥离敏感列]`;
          status.textContent = `已载入 ${selected.name}，请点击「预览并核对」`;
          return;
        }
        for (const encoding of ['UTF-8','GB18030']) {
          try {
            raw.value = new TextDecoder(encoding, {fatal:true}).decode(reader.result);
            status.textContent = `已读取 ${selected.name}（${encoding}），请核对文本`;
            return;
          } catch (error) { if (!(error instanceof TypeError)) throw error; }
        }
        status.textContent = '无法识别编码，请改用 UTF-8、GB18030 或标准 .xls/.xlsx';
      };
      reader.readAsArrayBuffer(selected);
    };
    input.onsubmit = event => {
      event.preventDefault();
      document.getElementById('toast')?.classList.remove('show');
      invalidate();
      const at = revision;
      const allowRounded = byId('pr-allow-rounded')?.checked === true;
      const payload = binaryBase64 && kind.value === 'statement'
        ? {kind:kind.value, raw_base64:binaryBase64, balance:byId('pr-balance').value.trim(), ...(selectedSheetName ? {sheet_name:selectedSheetName} : {}), ...(allowRounded ? {allow_rounded_avg:true} : {})}
        : {kind:kind.value, raw_text:raw.value, balance:byId('pr-balance').value.trim(), ...(allowRounded ? {allow_rounded_avg:true} : {})};
      if (kind.value === 'snapshot') Object.assign(payload, {as_of:timestamp(byId('pr-as-at').value), cost_basis:byId('pr-basis').value});
      perform('preview', payload, preview => {
        if (at !== revision) return;
        result.innerHTML = previewHtml(preview, data);
        byId('pr-review').focus();
        byId('pr-cancel').onclick = () => { invalidate(); raw.focus(); };
        for (const sb of result.querySelectorAll('[data-pr-sheet]')) {
          sb.onclick = () => {
            selectedSheetName = sb.dataset.prSheet || '';
            input.requestSubmit();
          };
        }
        const retryRounded = byId('pr-retry-rounded');
        if (retryRounded) {
          retryRounded.onclick = () => {
            const box = byId('pr-allow-rounded');
            if (box) box.checked = true;
            input.requestSubmit();
          };
        }
        const confirm = byId('pr-confirm');
        if (!confirm) return;
        const approvals = Array.from(result.querySelectorAll('input[type=checkbox]'));
        const ready = () => { confirm.disabled = approvals.some(box => !box.checked); };
        approvals.forEach(box => { box.onchange = ready; });
        ready();
        confirm.onclick = () => save('confirm', {...payload, preview_token:preview.preview_token,
          accept_conflicts:byId('pr-accept-conflicts')?.checked === true,
          accept_unidentified:byId('pr-accept-unidentified')?.checked === true});
      });
    };
  }

  function entries(data, history) {
    const linked = data.links;
    return `<section id="pr-entries" class="v2-card ac-panel"><h2>凭证流水 <small>共 ${data.entries.length} 条 · 元</small></h2>
      ${data.entries.length ? '' : '<p>暂无已登记凭证。随手记和交割单分开核对。</p>'}
      ${data.entries.map((row, i) => {
        const matches = linked.filter(m => m.entry_key === row.entry_key);
        const isTrade = row.kind === 'trade';
        const available = data.reports.filter(r => r.code === row.code && r.side === row.side && ['reported','partial'].includes(r.status)
          && !matches.some(m => m.event_id === r.event_id));
        const closed = data.summary.closed.find(r => r.entry_key === row.entry_key);
        return `<article class="pr-item" data-source="${escapeHtml(row.entry_key)}" data-entry="${i}" ${isTrade ? 'data-personal-trade' : ''}>
          <div class="pr-row"><b>${title(row, data.code_names)}</b><time>${escapeHtml(row.business_at)}</time></div>
          ${amounts(row)}
          ${row.problem ? `<p class="pr-warning">${escapeHtml(row.problem)} · 数量和收益待核</p><details><summary>查看核验依据</summary>批次 ${escapeHtml(row.batch_digest)}</details>` : ''}
          ${closed ? `<b>已实现净收益 ${fen(closed.realized_pnl_fen)} 元</b>` : ''}
          <small>${escapeHtml(row.recorded_at)} 记入 · ${escapeHtml(row.reason)}${row.version > 1 ? ` · 第 ${row.version} 版` : ''}</small>
          ${isTrade && matches.length && row.remaining_qty > 0 ? `<small style="display:block;color:var(--text-sub)">尚余 ${row.remaining_qty} 股未关联计划卡 · 金额 ${fen(row.remaining_amount_fen)} · 税费 ${fen(row.remaining_fee_fen)}</small>` : (isTrade && !matches.length ? `<small style="display:block;color:var(--text-sub)">暂未关联站内计划卡（不影响实盘净收益核算）</small>` : '')}
          ${data.invalid_links.filter(m => m.entry_key === row.entry_key).map(m => `<p class="pr-warning">待核 · ${escapeHtml(m.problem)}
            ${history ? '' : `<button class="v2-btn sm" data-unlink="${escapeHtml(m.event_id)}">解除错配</button>`}</p>`).join('')}
          ${matches.map(m => `<div class="pr-row">已关联 ${m.quantity} 股 · 金额 ${fen(m.amount_fen)} · 税费 ${fen(m.fee_fen)}
            ${history ? '' : `<button class="v2-btn sm" data-unlink="${m.event_id}">取消关联</button>`}</div>`).join('')}
          ${!history && row.remaining_qty > 0 && available.length ? `<details data-match><summary>匹配手动随手记</summary>
            <form class="pr-row"><select aria-label="待对账的随手记" required><option value="">选择随手记</option>
            ${available.map(r => `<option value="${r.event_id}">${reportLabel(r)} · ${escapeHtml(r.note)}</option>`).join('')}</select>
            <input aria-label="关联股数" type="number" required min="1" max="${row.remaining_qty}" value="${row.remaining_qty}">
            <button class="v2-btn sm" data-link>确认关联</button></form></details>` : ''}
          ${history ? '' : `<details data-revoke><summary>撤销凭证</summary><form class="pr-row"><input required maxlength="240" placeholder="撤销原因" aria-label="撤销原因"><button class="v2-btn sm">确认撤销</button></form></details>`}
        </article>`;
      }).join('')}
      <details id="pr-versions"><summary>查看核验依据 · 含更正与撤销</summary>
        ${data.batches.map(b => `<p tabindex="-1" data-source="${escapeHtml(b.digest)}">批次 ${escapeHtml(b.digest)} · ${escapeHtml(b.recorded_at)} · ${b.kind === 'snapshot' ? '持仓快照' : '交割单'} · ${escapeHtml(b.parser_version)} · ${escapeHtml(b.row_count)} 行${b.balance_fen === null ? '' : ` · 流水末时点 ${escapeHtml(b.balance_at)} 余额 ${escapeHtml(fen(b.balance_fen))} 元`}</p>`).join('')}
        ${data.history.map(r => `<div class="pr-item"><b>${title(r, data.code_names)} · 第 ${r.version} 版</b> ${escapeHtml(r.business_at)}
          <div>${escapeHtml(r.recorded_at)} 记入 · ${r.status === 'revoked' ? '已撤销 · ' : ''}${escapeHtml(r.reason)}</div>${amounts(r)}</div>`).join('')}
        ${data.checkpoint_history.map(r => `<p>${escapeHtml(r.source)} · ${escapeHtml(r.as_at)} · 第 ${r.revision} 版 · ${fen(r.cash_fen)} 元 · ${escapeHtml(r.recorded_at)} 登记</p>`).join('')}
        ${data.report_history.map(r => `<p>${reportLabel(r, data.code_names)} · ${escapeHtml(r.recorded_at)} 登记</p>`).join('')}
      </details>
    </section>`;
  }

  function bindEntries(data, save) {
    for (const tile of byId('pr-entries').querySelectorAll('[data-entry]')) {
      const entry = data.entries[Number(tile.dataset.entry)];
      const match = tile.querySelector('[data-match] form');
      if (match) match.onsubmit = event => {
        event.preventDefault();
        save('link', {entry_key:entry.entry_key, event_id:match.querySelector('select').value,
          quantity:match.querySelector('input').valueAsNumber});
      };
      for (const remove of tile.querySelectorAll('[data-unlink]')) {
        remove.onclick = () => save('unlink', {entry_key:entry.entry_key, event_id:remove.dataset.unlink});
      }
      const revoke = tile.querySelector('[data-revoke] form');
      revoke.onsubmit = event => {
        event.preventDefault();
        save('revoke', {entry_key:entry.entry_key, version:entry.version, reason:revoke.querySelector('input').value.trim()});
      };
    }
  }

  async function open(screen, seq) {
    const target = destination?.owner === currentUser?.id ? destination : null;
    destination = null;
    const source = handoff?.owner === currentUser?.id ? handoff : null;
    const eventId = source?.id;
    handoff = null;
    let revision = 0;
    const active = token => token === revision && navGeneration === seq && !redirectingToAuth;
    const {accounts} = await api(base+'accounts');
    if (!await ActionCenter.sameSession(seq)) return;
    screen.innerHTML = `${renderTradeModeBarHtml('personal', '<button type="button" class="v2-btn sm" id="pr-import-start">导入我的实盘数据</button> <a href="#actions">今日待办 →</a>')}
      <div id="pr-root"><section class="v2-card ac-panel">
        <div class="pr-row"><h2>实盘交割记账</h2><div id="pr-switch"></div></div>
        <p>仅登记和核对你在券商独立完成的操作。与手动、自动模拟分账，不合并收益。 ${accounts.length ? '' : '<button type="button" class="v2-btn sm" data-start="receipt">看交割示例</button>'}</p>
        <details id="pr-new" ${accounts.length ? '' : 'open'}><summary>新建个人账户</summary>
          <p id="pr-new-step-hint" style="margin:6px 0 8px;font-size:12px;color:var(--text-sub)" ${accounts.length ? 'hidden' : ''}>第 1 步：先给实盘账本起个别名（例如“招商证券”），点击「新建」后即可直接上传券商 Excel（.xls/.xlsx）或 CSV 交割单。</p>
          <form class="pr-row" novalidate><input id="pr-alias" aria-label="账户别名" required maxlength="32" placeholder="仅填别名，不填账号"><button id="pr-add" class="v2-btn">新建</button></form></details>
        <div id="pr-receipt" hidden role="status"></div><div id="pr-error" hidden role="alert"></div>
      </section><div id="pr-body"></div></div>`;
    bindTradeModeBar(screen);
    byId('pr-import-start').onclick = chooseImport;
    const body = byId('pr-body'), errorBox = byId('pr-error'), newBox = byId('pr-new');
    function showError(error) {
      errorBox.textContent = displayError(error);
      errorBox.hidden = false;
      errorBox.scrollIntoView({block:'center'});
    }
    function select(account, selectedEvent, jump) {
      newBox.open = !account;
      errorBox.hidden = true;
      if (!account) {
        revision++;
        byId('pr-switch').replaceChildren();
        body.replaceChildren();
        Guide.refreshPath();
        return;
      }
      byId('pr-switch').innerHTML = `<select id="pr-account" aria-label="个人账户">${accounts.map(a => `<option value="${a.id}">${escapeHtml(a.alias)}</option>`).join('')}</select>`;
      const picker = byId('pr-account');
      picker.value = account.id;
      picker.onchange = () => select(accounts.find(a => a.id === picker.value));
      return load(account, jump?.asOf, selectedEvent, jump);
    }
    const create = newBox.querySelector('form');
    create.onsubmit = async event => {
      event.preventDefault();
      const alias = byId('pr-alias').value.trim();
      if (!alias) {
        const msg = '请先填写账户别名（如“招商证券”），不要填写真实券商账号';
        showError(new Error(msg));
        if (typeof showToast === 'function') showToast(msg);
        byId('pr-alias').focus();
        return;
      }
      const button = byId('pr-add');
      button.disabled = true;
      const token = revision;
      try {
        const {account} = await api(base+'accounts','POST',{alias});
        if (!active(token) || !await ActionCenter.sameSession(seq)) return;
        accounts.push(account);
        create.reset();
        await select(account,eventId);
        if (navGeneration === seq && newBox.dataset.thenImport) {
          delete newBox.dataset.thenImport;
          revealImport();
        }
      } catch (error) { if (active(token)) showError(error); }
      finally { button.disabled = false; }
    };
    async function load(account, history, selectedEvent, jump) {
      const token = ++revision;
      Guide.stop(false);
      byId('pr-import-start').hidden = Boolean(history);
      if (history) newBox.remove();
      else if (!newBox.isConnected) byId('pr-receipt').before(newBox);
      errorBox.hidden = true;
      body.innerHTML = '<p role="status">正在读取个人记录…</p>';
      const query = new URLSearchParams({account_id:account.id});
      if (history) query.set('as_of',history);
      let data;
      try {
        data = await api(base+'book?'+query);
        if (!await ActionCenter.sameSession(seq) || !active(token)) return;
      } catch (error) {
        if (active(token)) {
          showError(error);
          body.innerHTML = '<button class="v2-btn" id="pr-retry">重新加载</button>';
          byId('pr-retry').onclick = () => load(account,history,selectedEvent,jump);
          Guide.refreshPath();
        }
        return;
      }
      body.innerHTML = `<div id="pr-book" data-alias="${escapeHtml(account.alias)}">
        <div class="pr-row"><b>${history ? '只读回看 · '+escapeHtml(data.as_of) : escapeHtml(account.alias)}</b>
          <a class="v2-btn sm" href="#periodic" id="pr-review-link">周月复盘 →</a>
          <form class="ac-buttons" id="pr-cutoff"><span style="font-size:12px;color:var(--text-sub)">历史时点回看</span><input id="pr-as-of" type="datetime-local" aria-label="按登记时间回看（上海时间）" step="1" value="${history ? escapeHtml(history.replace(' ','T')) : ''}" required>
            <button id="pr-history-query" class="v2-btn sm">回看</button>${history ? '<button type="button" class="v2-btn" id="pr-current">返回最新</button>' : ''}</form></div>
        ${checklist(data,history)}
        <details id="pr-coverage" class="v2-card ac-panel">
          <summary>个人持仓站内检查 · ${data.coverage.enabled ? (data.coverage.allow_query ? '已开启代码查询' : '已开启，仅缓存') : '未开启'}</summary>
          <p>只检查这个账户已核对的持仓。按今日待办设置的交易日晨间、收盘和盘后窗口检查已有到价记录、公告、权益与解禁。资料不全会标明待核。</p>
          <p>默认只用已有缓存。另行同意后，可向公开行情源查询证券代码，不提供账户、数量、成本或凭证。不会自动外发，随时可在这里撤销。</p>
          ${history?'':`<label class="ac-check"><input type="checkbox" id="pr-query" ${data.coverage.allow_query?'checked':''}>允许向行情源查询证券代码</label>
          <div class="ac-buttons"><button type="button" class="v2-btn primary" id="pr-enable">${data.coverage.enabled?'保存查询范围':'把这个账户已核对的持仓纳入站内检查'}</button>
          ${data.coverage.enabled?'<button type="button" class="v2-btn" id="pr-disable">撤销个人检查</button>':''}
          <a href="#actions">查看检查范围 →</a></div>`}
        </details>
        <div class="pr-layout"><div>${reports(data,history)}${history ? '' : importer()}${entries(data,history)}</div>
          <aside>${summary(data)}${history ? '' : `<section class="v2-card ac-panel"><div class="pr-row"><button class="v2-btn sm" id="pr-export">导出脱敏 CSV</button><button class="v2-btn sm" id="pr-delete">删除此账户…</button></div><div id="pr-delete-area"></div></section>`}</aside></div>
      </div>`;
      Guide.refreshPath();
      for (const link of body.querySelectorAll('[data-balance]')) link.onclick = event => {
        event.preventDefault();
        focusEvidence(body,link.dataset.balance);
      };
      const fileBox = byId('pr-import');
      if (fileBox) fileBox.querySelector('summary').onclick = event => {
        if (!fileBox.open) { event.preventDefault(); chooseImport(); }
      };
      byId('pr-review-link').onclick = () => PeriodicReview.select(account.id, data.as_of.slice(0,10));
      byId('pr-cutoff').onsubmit = event => {event.preventDefault(); load(account,timestamp(byId('pr-as-of').value));};
      if (jump) focusEvidence(body, jump.item.target);
      if (jump?.item.event_id && !history && jump.item.target==='pr-reports') selectedEvent = jump.item.event_id;
      if (history) { bindChecks(data,null); byId('pr-current').onclick = () => load(account); return; }
      let busy = false;
      async function perform(endpoint, payload, done) {
        if (busy || !active(token)) return;
        busy = true;
        errorBox.hidden = true;
        try {
          const res = await api(base+endpoint,'POST',{account_id:account.id, account_revision:data.account.revision, ...payload});
          if (await ActionCenter.sameSession(seq) && active(token)) await done(res);
        } catch (error) { if (active(token)) showError(error); }
        finally { busy = false; }
      }
      const save = (endpoint, payload) => perform(endpoint, payload, async () => {
        await load(account);
        if (endpoint === 'confirm') byId('pr-summary')?.scrollIntoView({block:'nearest'});
      });
      for (const button of body.querySelectorAll('[data-edit-report]')) {
        button.onclick = () => editReport(data,button.dataset.editReport,save);
      }
      if (selectedEvent) {
        const receipt = selectedEvent === eventId ? source?.receipt : null;
        if (receipt && !data.pending.some(item => item.id === selectedEvent) &&
            !data.reports.some(item => item.event_id === selectedEvent)) {
          data.pending.push({...receipt, late:true});
        }
        editReport(data,selectedEvent,save);
      }
      const authorize = enabled => perform('coverage', {enabled, allow_query:enabled && byId('pr-query').checked,
        version:data.coverage.version}, () => load(account,null,null,{item:{target:'pr-coverage'}}));
      byId('pr-enable').onclick = () => authorize(true);
      if (byId('pr-disable')) byId('pr-disable').onclick = () => authorize(false);
      bindChecks(data,save);
      bindImport(data,perform,save);
      bindEntries(data,save);
      byId('pr-export').onclick = async () => {
        try {
          const {csv} = await api(base+'export?'+query);
          if (!await ActionCenter.sameSession(seq) || !active(token)) return;
          const url = URL.createObjectURL(new Blob(['﻿',csv],{type:'text/csv;charset=utf-8'}));
          const link = document.createElement('a');
          link.href = url;
          link.download = 'personal.csv';
          link.click();
          setTimeout(() => URL.revokeObjectURL(url),10000);
        } catch (error) { if (active(token)) showError(error); }
      };
      byId('pr-delete').onclick = () => perform('delete',{dry_run:true}, impact => {
        const target = byId('pr-delete-area');
        const counts = impact.counts;
        target.innerHTML = `<div id="pr-delete-preview"><p class="pr-warning">永久删除「${escapeHtml(account.alias)}」的 ${counts.personal_batches} 个批次、${counts.personal_checkpoints} 份核对记录、${counts.personal_entries} 条凭证版本、${counts.personal_reports} 条自报版本和 ${counts.personal_links} 条关联。不能撤销。</p>
          <div class="ac-buttons"><button class="v2-btn" id="pr-delete-cancel">取消</button><button class="v2-btn buy-btn" id="pr-delete-confirm">确认删除个人记录</button></div></div>`;
        byId('pr-delete-cancel').onclick = () => target.replaceChildren();
        byId('pr-delete-confirm').onclick = () => perform('delete',{preview_token:impact.preview_token,confirm_delete:true}, result => {
          const receipt = byId('pr-receipt');
          accounts.splice(accounts.indexOf(account),1);
          receipt.hidden = false;
          receipt.textContent = `${result.deleted_at} 已删除个人账户 · 回执 ${result.receipt_id}`;
          receipt.scrollIntoView({block:'center'});
          return select(accounts[0]);
        });
      });
    }
    const preferred = target?.item.account_id || source?.receipt?.receipt_account;
    await select(accounts.find(a => a.id===preferred) || accounts[0], eventId, target);
    if (seq === navGeneration && parseRoute().params.get('view') === 'import') revealImport();
  }

  return {open, fromAction, fen, locate, revealImport};
})();
