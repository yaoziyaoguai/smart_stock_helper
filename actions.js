'use strict';

// 行动页只读自己的聚合接口，不复用可能维护模拟账本的看盘、复盘或交易页请求。
const ActionCenter = (() => {
  const kinds = {
    holding_risk: '持仓风险', risk: '风险变化', pending: '待核验', price: '到价',
    plan: '计划', change: '隔夜变化', summary: '摘要', reconcile: '待对账',
  };
  const choices = {read: '已读', keep: '保留计划', later: '稍后提醒', skip: '未操作', pending_reconcile: '待对账'};
  const windowNames = {morning: '晨间变化', closing: '收盘小结', evening: '盘后摘要'};
  const windowStates = {ok: '完成', unchanged: '没有新增变化', retry: '待重试', expired: '已过期'};
  const ruleNames = {
    active: '已启用', disabled: '未启用', paused: '已暂停', cancelled: '已取消', expired: '已过期',
    triggered: '已触发', retrospective: '事后核实', pending: '待核验',
  };

  function visible(seq) {
    return seq === navGeneration && !redirectingToAuth;
  }

  async function verifySession(current) {
    if (!current()) return false;
    const session = await api('/api/auth/session');
    if (!current()) return false;
    if (session.auth_required && !session.authenticated) {
      resetClientSessionState();
      redirectToAuth();
      return false;
    }
    if (session.user?.id !== currentUser?.id) {
      resetClientSessionState();
      location.reload();
      return false;
    }
    return true;
  }

  function sameSession(seq) {
    return verifySession(() => visible(seq));
  }

  function href(id, day) {
    const query = new URLSearchParams();
    if (id) query.set('id', id);
    if (day) query.set('as_of', day);
    return '#actions' + (query.size ? '?' + query : '');
  }

  function pending(item) {
    return !item.expired && !item.deferred && !['read', 'keep', 'skip'].includes(item.decision?.action);
  }

  function copyButton(item) {
    if (!item.code) return '';
    const code = item.code.split('.').at(-1);
    if (!/^\d{6}$/.test(code)) return '';
    return `<button class="v2-btn sm ac-copy" type="button" data-copy-code="${code}" aria-label="复制证券代码 ${code}">${code}
        <svg viewBox="0 0 20 20" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6">
          <rect x="6" y="6" width="11" height="11" rx="2"/><path d="M3 13V4a1 1 0 0 1 1-1h9"/>
        </svg></button>`;
  }

  function bindCopy(root) {
    for (const button of root.querySelectorAll('[data-copy-code]')) {
      button.onclick = async () => {
        const code = button.dataset.copyCode;
        if (!navigator.clipboard) {
          showToast(`此环境无法使用剪贴板，请手动复制 ${code}`);
          return;
        }
        try {
          await navigator.clipboard.writeText(code);
          showToast(`已复制代码 ${code}`);
        } catch (error) {
          if (error.name !== 'NotAllowedError') throw error;
          showToast(`剪贴板不可用，请手动复制 ${code}`);
        }
      };
    }
  }

  function status(item) {
    if (item.expired) return '已过期';
    if (item.deferred) return '暂缓至 ' + item.decision.remind_at;
    if (item.quality === 'retrospective') return '事后看到';
    if (item.quality !== 'verified' && item.kind !== 'pending') return '待核验';
    if (item.decision?.action === 'later') return '提醒时间已到';
    if (item.decision) return choices[item.decision.action];
    return item.observed_at;
  }

  function row(item, day) {
    return `<article class="ac-event" data-event="${escapeHtml(item.id)}">
      <a data-open href="${escapeHtml(href(item.id, day))}">
        <span><strong class="${item.priority < 2 ? 'ac-warn' : ''}">${kinds[item.kind]}</strong>
          <small>${escapeHtml(status(item))}</small></span>
        <span class="ac-event-text">${escapeHtml(item.reason)}</span>
      </a>${copyButton(item)}</article>`;
  }

  function health(data, history) {
    const failed = Object.values(data.health.jobs).filter(job => job && ['failed', 'partial'].includes(job.status));
    const alerts = failed.map(job => job.reason);
    const missed = data.windows.filter(w => ['retry','expired'].includes(w.status));
    if (missed.length) alerts.push(missed.map(w => `${w.day} ${windowNames[w.job]}${windowStates[w.status]}`).join(' · '));
    const times = [`最近成功：${data.last_success_at === null ? '暂无巡检记录' : data.last_success_at}`];
    if (!history) times.push(`下次窗口：${data.next_window === null ? '未排定' : data.next_window}`);
    return `<summary>${failed.length ? '部分检查未完成' : missed.length ? '有待重试或过期的检查窗口' : '检查状态'}</summary>
      ${alerts.length ? `<strong class="ac-warn">${escapeHtml(alerts.join('；'))}</strong>` : ''}
      <span class="ac-time">${escapeHtml(times.join(' · '))}</span>`;
  }

  // 使用服务端上海时间和休市判断。凌晨的 closed 属于当日开盘前。
  function direction(session) {
    const state = session?.state;
    if (state === 'weekend') return ['周末休市','回顾这一周的计划与执行','#periodic?source=simulation','看周月总结'];
    if (state === 'holiday') return ['休市或行情未更新','先看上次有记录的交易日','#review','查看复盘'];
    if (state === 'pre_open' || (state === 'closed' && session.now?.slice(11,16) < '09:30'))
      return ['盘前','先核对观察价位与今天的计划','#review','核对计划'];
    if (state === 'trading' || state === 'lunch')
      return [state === 'lunch' ? '午间休市' : '盘中','优先核对持仓风险和到价提醒','#actions','查看待办'];
    if (state === 'closed') return ['盘后','先查持仓，再写明天的观察条件','#review','开始 3 分钟复盘'];
    return ['时段待确认','核对报价时间后再做判断','#actions','查看检查范围'];
  }

  function renderHomeHtml(data, session) {
    const items = data.items.filter(pending);
    const [phase, label, url, operation] = direction(session);
    const hasHealthIssue = Object.values(data.health?.jobs || {}).some(job => job && ['failed', 'partial'].includes(job.status))
      || (data.windows || []).some(w => ['retry', 'expired'].includes(w.status));
    return `<div class="daily-next"><strong>${escapeHtml(phase)}</strong>
        <span>${escapeHtml(label)}</span>
        <a href="${escapeHtml(url)}" class="v2-btn sm primary">${escapeHtml(operation)}</a></div>
        <div class="daily-links">
          <a class="brief-link" href="#brief">⚡ 3 分钟今日简报</a>
          ${url === '#actions' ? '' : `<a class="ac-home-title" href="#actions">待办 ${escapeHtml(items.length)}</a>`}
          ${url === '#periodic?source=simulation' ? '' : '<a class="pd-link" href="#periodic?source=simulation">周月总结</a>'}
          ${!items.length && !hasHealthIssue ? '<span class="ac-calm-ok">✅ 持仓与计划暂无警报</span>' : ''}
          <details>${health(data, false)}</details>
        </div>
        ${items.length > 3 ? `<a href="#actions">另有 ${escapeHtml(items.length-3)} 条</a>` : ''}
        ${items.length ? `<div class="ac-preview-rows">${items.slice(0, 3).map(i => row(i)).join('')}</div>` : ''}`;
  }

  const homeKey = () => 'actions:home:' + (currentUser?.id ?? 'local');

  let homeVersion = 0;

  function clearCache() {
    homeVersion += 1;
    const key = homeKey();
    swrCache.delete(key);
    inflightGets.delete(key);
  }

  function fetchHomeVerified(key, current) {
    const pending = inflightGets.get(key);
    if (pending) return pending;
    // 连续切股可以共用待办，只有返回后仍通过身份核验的数据才能进入缓存。
    const request = api('/api/v2/actions').then(async data => {
      if (!Array.isArray(data?.items)) throw new Error('行动清单格式异常');
      if (!await verifySession(current) || !current()) return null;
      writeCache(key, data);
      return data;
    }).finally(() => {
      if (inflightGets.get(key) === request) inflightGets.delete(key);
    });
    inflightGets.set(key, request);
    return request;
  }

  async function home(root, seq, session) {
    const owner = currentUser?.id;
    const epoch = cacheEpoch;
    const key = homeKey();
    const current = () => !redirectingToAuth && epoch === cacheEpoch && owner === currentUser?.id;
    const mounted = () => current() && visible(seq) && root.isConnected;
    if (!mounted()) return;
    const version = homeVersion;
    try {
      const hit = readCache(key);
      const data = hit?.fresh ? hit.data : await fetchHomeVerified(key, () => current() && version === homeVersion);
      if (!mounted()) return;
      // 返回前台时其他标签可能刚更新待办。只为仍在显示的区域重新读取。
      if (version !== homeVersion) return home(root, seq, session);
      if (!data) return;
      root.innerHTML = renderHomeHtml(data, session);
      bindCopy(root);
    } catch (error) {
      if (mounted()) {
        logBackgroundWarning(error);
        if (version !== homeVersion) return home(root, seq, session);
        root.innerHTML = '<a href="#actions">今日待办 →</a><span class="ac-warn">读取失败，打开行动中心重试</span>';
      }
    }
  }

  function settingsForm(s) {
    const clock = (name, label, required) => `<label class="v2-field"><span>${label}</span>
      <input type="time" name="${name}" ${required ? 'required' : ''} value="${escapeHtml(s[name])}"></label>`;
    return `<details id="ac-preferences" class="v2-card ac-panel">
      <summary>上班族定时检查 · ${s.enabled ? '已开启' : '已暂停'}${s.external ? '' : ' · 仅站内查看'}</summary>
      <form id="ac-settings" class="v2-form-grid">
        <div class="ac-line"><span id="channel-brief" role="status"></span><a href="#settings?view=alerts">绑定与管理通知渠道</a></div>
        <label class="ac-check"><input type="checkbox" name="enabled" ${s.enabled ? 'checked' : ''}>启用定时检查</label>
        <div class="ac-fields">${Object.entries(windowNames).map(([k, v]) => clock(k, v, false)).join('')}</div>
        <div class="ac-time">上海时间，留空停用对应窗口。晨间只报新增或变化。</div>
        <label class="ac-check"><input type="checkbox" id="ac-external" name="external" ${s.external ? 'checked' : ''}>通过已配置的渠道发送</label>
        <div class="ac-fields">${clock('quiet_start', '静默开始', true)}${clock('quiet_end', '静默结束', true)}
          <label class="v2-field"><span>普通通知上限 / 日</span><input type="number" min="0" max="4" step="1" name="limit" id="ac-limit" required value="${s.daily_limit}"></label></div>
        <div class="ac-time">静默期合入下次摘要。重要条件独立于普通通知限额，站内保留全部记录。</div>
        <label class="v2-field"><span>关闭这些证券的持仓成本预警</span>
          <input id="ac-mute" name="mute" value="${escapeHtml(s.muted_codes.map(c => c.split('.').at(-1)).join('，'))}" placeholder="多个六位代码用逗号分开"></label>
        <div class="ac-line"><button class="v2-btn primary" type="submit">保存偏好</button></div>
      </form></details>`;
  }

  function delivery(entry) {
    if (entry.suppression) return escapeHtml(entry.suppression);
    if (entry.delivery_status === null) return '无外发回执';
    return deliveryLabels[entry.delivery_status];
  }

  function coverage(data) {
    const scope = data.checks?.coverage;
    if (!scope) return '';
    const enabled = scope.accounts.length > 0;
    return `<section id="ac-coverage" class="v2-card ac-panel">
      <div class="ac-line"><h2>检查范围</h2><a href="#personal" data-manage>管理个人账户 →</a></div>
      ${enabled ? `<p>模拟持仓、自选、计划和已选择的个人账户</p>
        <strong>个人 ${scope.total} 只 · 核验 ${scope.verified}/${scope.total}</strong>
        <small>按证券去重 · 应核收盘日 ${escapeHtml(scope.expected_day || '日历待核')}</small>
        ${scope.accounts.map((a,k) => `<details class="pr-item" data-coverage="${k}" ${a.items.length<=3?'open':''}>
        <summary>${escapeHtml(a.alias)} · ${a.allow_query?'允许代码查询':'仅缓存'} · ${escapeHtml(a.checked_at || '尚未检查')}</summary>
        ${a.items.length ? a.items.map(i => `<div class="pr-item"><b>${escapeHtml(i.code)}</b> · ${escapeHtml(i.problem || '本轮证据齐全')}
        <div>持仓核对 ${escapeHtml(i.as_at || '暂无')} · ${escapeHtml((i.sources || ['个人']).join(' / '))}</div>
        ${i.events.map(e => `<p>${escapeHtml(e.title)} ${escapeHtml(e.at || '')}
          ${/^https:\/\/(?:data\.eastmoney\.com|www\.cninfo\.com\.cn)\//i.test(e.ref) ? `<a href="${escapeHtml(e.ref)}" target="_blank" rel="noreferrer noopener">公告原文 ↗</a>` : escapeHtml(e.ref || '')}</p>`).join('')}</div>`).join('') : '<p>暂无可核对持仓</p>'}
        <a href="#personal" data-manage="${k}">查看核对凭证 →</a></details>`).join('')}`
        : '<p>仅检查模拟持仓、自选和计划。个人持仓未纳入。</p>'}
      <small>仅反映最近一次可核验证据，不能据此判断没有风险。</small></section>`;
  }

  function windows(data, day) {
    return `<details class="v2-card ac-panel"><summary>运行与投递记录</summary>
      <div class="ac-health">${renderPatrolHealth(data.health)}</div>
      ${data.windows.map(w => `<article class="ac-window">
        <b>${windowNames[w.job]} · ${windowStates[w.status]}</b>
        <div>${escapeHtml(w.window_at)} 至 ${escapeHtml(w.valid_until)}</div>
        <div>最近尝试 ${escapeHtml(w.checked_at)} · 第 ${w.attempt} 次</div>
        <div>请求 ${w.requested} · 有效 ${w.valid} · 缺失 ${w.missing}</div>
        ${w.last_success_at ? `<div>最近成功 ${escapeHtml(w.last_success_at)}</div>` : ''}
        ${w.next_attempt_at ? `<div>下次重试 ${escapeHtml(w.next_attempt_at)}</div>` : ''}
        <div>${escapeHtml(w.reason)}</div>
        ${w.event_id ? `<a href="${escapeHtml(href(w.event_id, day))}">查看摘要</a> · ${delivery(w)}` : ''}
      </article>`).join('')}
    </details>`;
  }

  function evidenceRows(data) {
    return data.evidence.map(ev => {
      const payload = JSON.parse(ev.payload_json);
      const facts = {bonus: '每十股送转（股）', cash: '每十股派息（元）', ratio_pct: '比例（%）', market_cap_yi: '市值（亿元）'};
      return `<div class="ac-evidence"><b>${escapeHtml(payload.title)}</b>
        <div>${Object.entries(facts).filter(([k]) => payload[k] != null).map(([k, label]) => `${label} ${escapeHtml(payload[k])}`).join(' · ')}</div>
        <div>${ev.source_at === null ? '未提供发布日期' : `来源 ${escapeHtml(ev.source_at)}`} · 首次发现 ${escapeHtml(ev.observed_at)} · 版本 ${ev.version}</div></div>`;
    }).join('');
  }

  function detail(data, day) {
    const item = data.items[0], decision = item.decision;
    const reference = item.evidence_ref;
    const link = /^https:\/\/(?:data\.eastmoney\.com|www\.cninfo\.com\.cn)\//i.test(reference)
      ? `<a href="${escapeHtml(reference)}" target="_blank" rel="noreferrer noopener">查看公告原文 ↗</a>`
      : escapeHtml(reference);
    return `<section class="v2-card ac-panel" data-detail>
      <div class="ac-line"><a data-action-list href="${escapeHtml(href(null, day))}">← 全部行动</a>${copyButton(item)}</div>
      <h2>${kinds[item.kind]} <small class="pill ${item.expired ? 'neutral' : 'watch'}">${escapeHtml(status(item))}</small></h2>
      <p class="ac-reason">${escapeHtml(item.reason)}</p>
      ${item.plan_reason ? `<p>计划依据：${escapeHtml(item.plan_reason)}</p>` : ''}
      ${item.risk_note ? `<p>风险：${escapeHtml(item.risk_note)}</p>` : item.kind === 'price' ? '<p>无对应的已核实风险记录，请对照公告。</p>' : ''}
      <dl class="ac-facts">
        <dt>来源时间</dt><dd>${item.source_at === null ? '未提供' : escapeHtml(item.source_at)}</dd>
        <dt>首次看到</dt><dd>${escapeHtml(item.observed_at)}</dd>
        <dt>核验状态</dt><dd>${item.quality === 'verified' ? '已核验' : item.quality === 'retrospective' ? '事后核实，盘中未确认' : '待核验'} · 版本 ${escapeHtml(item.source_version)}</dd>
        ${item.valid_until ? `<dt>有效期至</dt><dd>${escapeHtml(item.valid_until)}</dd>` : ''}
        ${link ? `<dt>来源记录</dt><dd>${link}</dd>` : ''}
        <dt>外部通知</dt><dd>${delivery(item)}</dd>
      </dl>
      ${item.delivery_error ? `<p>原通知 · ${escapeHtml(item.delivery_error)}</p>` : ''}
      ${item.reminder_reason || item.reminder_status ? `<p id="ac-reminder-result">到时提醒 · ${escapeHtml(item.reminder_reason || deliveryLabels[item.reminder_status])}</p>` : ''}
      ${evidenceRows(data)}
      ${decision ? `<p data-current="${escapeHtml(decision.action)}" class="ac-choice">${choices[decision.action]} · ${escapeHtml(decision.created_at)} · 第 ${decision.version} 次记录
        ${decision.reason ? `<br>${escapeHtml(decision.reason)}` : ''}${decision.remind_at ? `<br>提醒时间 ${escapeHtml(decision.remind_at)}` : ''}</p>` : ''}
      ${!day && decision?.action === 'pending_reconcile' ? '<a id="ac-report" class="v2-btn" href="#personal">登记个人记录 →</a>' : ''}
      ${item.receipt_only ? `<p>原通知已过期，仅供回看。补记不会重发提醒。</p>
          ${!day && item.kind === 'price' && item.code && !['pending_reconcile','skip'].includes(decision?.action)
            ? `<a id="ac-report" class="v2-btn" href="#personal">${item.receipt_account ? '已补记 · 查看记录' : '补记实际操作'}</a>`
            : decision?.action==='skip' ? '当时选择了跳过。若实际成交，可在实盘记账中独立导入凭证。' : ''}` : day ? `<p>仅展示截至 ${escapeHtml(day)} 可见的记录。<a href="${escapeHtml(href(item.id))}">查看后续核实</a></p>` : `
        <div id="ac-decision" class="v2-form-grid">
          <div class="ac-line"><b>我的选择</b><small>不生成任何成交</small></div>
          <div class="ac-buttons"><button class="v2-btn" data-decision="read">标为已读</button>
            ${item.expired ? '' : '<button class="v2-btn" data-decision="keep">保留计划</button>'}
            <button class="v2-btn" data-decision="pending_reconcile">我已在券商操作，待对账</button></div>
          <div class="ac-optional"><input id="ac-reason" maxlength="240" placeholder="未操作原因" aria-label="未操作原因"><button class="v2-btn" data-decision="skip">未操作</button></div>
          ${item.expired ? '' : `<small>${data.settings.enabled && data.settings.external ? '到时回到站内待办并按授权尝试通知' : '到时回到站内待办'}。离线或轮询可能延迟，过期不补发。渠道接收不代表已读或成交。</small>`}
          ${item.expired ? '' : '<div class="ac-optional"><input type="datetime-local" id="ac-remind" aria-label="提醒时间（上海时间）"><button class="v2-btn" data-decision="later">稍后提醒</button></div>'}
        </div>`}
    </section>`;
  }

  function bindControls(root, seq, data) {
    const report = root.querySelector('#ac-report');
    if (report) report.onclick = event => {
      if (!event.metaKey && !event.ctrlKey && !event.shiftKey) PersonalRecords.fromAction(data.items[0]);
    };
    const form = root.querySelector('#ac-settings');
    async function save(block, endpoint, payload) {
      const controls = block.querySelectorAll('button');
      for (const b of controls) b.disabled = true;
      try {
        await api('/api/v2/actions/' + endpoint, 'POST', payload);
        if (!visible(seq)) return;
        showToast(endpoint === 'settings' ? '已保存上班族模式偏好' : '已记录此次选择');
        await renderRoute(true);
      } catch (error) {
        if (visible(seq)) showToast(displayError(error));
      } finally {
        for (const b of controls) b.disabled = false;
      }
    }
    if (form) form.onsubmit = event => {
      event.preventDefault();
      const fields = form.elements;
      const settings = {
        enabled: fields.enabled.checked, external: fields.external.checked,
        quiet_start: fields.quiet_start.value, quiet_end: fields.quiet_end.value,
        daily_limit: fields.limit.valueAsNumber, muted_codes: fields.mute.value.split(/[\s，,]+/).filter(Boolean),
      };
      for (const name of Object.keys(windowNames)) settings[name] = fields[name].value === '' ? null : fields[name].value;
      save(form, 'settings', settings);
    };
    for (const button of root.querySelectorAll('[data-decision]')) {
      button.onclick = () => {
        const item = data.items[0];
        const action = button.dataset.decision;
        const payload = {action, id: item.id, version: item.decision_version};
        if (action === 'skip') {
          payload.reason = byId('ac-reason').value.trim();
          if (!payload.reason) { byId('ac-reason').focus(); showToast('请填写未操作原因'); return; }
        }
        if (action === 'later') {
          const at = byId('ac-remind').value;
          if (!at) { byId('ac-remind').focus(); showToast('请先选择提醒时间'); return; }
          payload.remind_at = at.replace('T', ' ') + ':00';
        }
        save(byId('ac-decision'), 'decision', payload);
      };
    }
  }

  let previousCheck = null;
  let lastList = null;
  function resetList() {
    lastList = previousCheck = null;
  }
  async function open(screen, seq, params) {
    const day = params.get('as_of'), id = params.get('id');
    const query = new URLSearchParams();
    if (day) query.set('as_of', day);
    if (id) query.set('id', id);
    let data;
    try {
      data = await api('/api/v2/actions' + (query.size ? '?' + query : ''));
      // 异步请求期间可能在另一页切换了账户。渲染前比对服务端身份，不接受旧会话的响应。
      if (!await sameSession(seq)) return;
    } catch (error) {
      if (!visible(seq)) return;
      screen.innerHTML = `<section class="v2-card ac-panel" role="alert">${id && error.status === 404
        ? '<p id="ac-denied">此行动不存在或不属于当前账户。</p><a href="#actions">返回今日行动</a>'
        : '<p>行动记录暂时无法读取，请检查连接。</p><button id="ac-retry" class="v2-btn">重新加载</button>'}
        </section>`;
      const retry = byId('ac-retry');
      if (retry) retry.onclick = () => renderRoute(true);
      return;
    }
    screen.innerHTML = `<div id="action-center">
      <header class="ac-header"><div class="ac-line"><h1>${day ? '行动回看' : '今日待办'}</h1>
        <div class="ac-buttons"><a class="pd-link" href="#periodic?source=simulation">周月总结</a><input type="date" id="ac-day" aria-label="按日期回看" value="${escapeHtml(day)}">${day ? '<a href="#actions">回到今天</a>' : ''}</div>
      </div><details class="ac-meta">${health(data, day)}</details></header>

      <div class="ac-content"><div>${id ? detail(data, day) : `
        ${data.checks?.total ? `<section id="ac-checks" class="v2-card ac-panel"><h2>盘后核账 <small>${data.checks.total} 项待核</small></h2>
          ${data.checks.items.map((item,i) => `<a href="#personal" class="pr-jump" data-check="${i}">${escapeHtml(item.alias)} · ${escapeHtml(item.kind)} · ${escapeHtml(item.reason)} →</a>`).join('')}
          <small>同一行动计一次，现金与股数差异分别列出。</small></section>` : ''}
        ${day ? '' : '<div id="tonight-panel"></div>'}
        <section class="v2-card ac-panel"><div class="ac-line"><h2>行动记录 <small>${day ? '当时' : '现在'}待处理 ${data.items.filter(pending).length} 件 · 共 ${escapeHtml(data.total)} 条</small></h2>
          <select id="ac-filter" aria-label="事件类型"><option value="all">全部类型</option>
            ${Object.entries(kinds).map(([value, name]) => `<option value="${value}">${name}</option>`).join('')}
          </select>
          <select id="ac-state" aria-label="处理状态"><option value="all">全部状态</option>
            <option value="pending_only">待处理</option><option value="expired">已过期</option><option value="deferred">已暂缓</option>
          </select></div>
          <p id="ac-count" role="status" class="ac-time"></p>
          <div id="ac-results"></div></section>`}</div>
        <aside>${coverage(data)}${day ? '' : settingsForm(data.settings)}${windows(data, day)}</aside></div></div>`;
    const center = byId('action-center');
    if (!day && !id) Tonight.mount(center.querySelector('#tonight-panel'), seq, params.get('view') === 'tonight');
    const schedule = byId('ac-preferences');
    if (schedule) {
      schedule.ontoggle = async () => {
        if (!schedule.open) return;
        const status = schedule.querySelector('#channel-brief');
        status.textContent = '查询推送状态…';
        try {
          const cfg = await api('/api/v2/alerts/settings');
          if (!schedule.isConnected || !await sameSession(seq)) return;
          status.textContent = cfg.has_webhook ? `${cfg.channel_label} · ${cfg.enabled ? '通道已启用' : '已绑定但未启用'}` : '尚未绑定推送渠道';
        } catch (error) {
          if (schedule.isConnected) status.textContent = '推送状态暂不可用，请重试';
          logBackgroundWarning(error);
        }
      };
      if (params.get('view') === 'schedule') {
        schedule.open = true;
      }
    }
    for (const link of center.querySelectorAll('[data-manage]')) {
      link.onclick = () => {
        const a = data.checks.coverage.accounts[Number(link.dataset.manage)];
        PersonalRecords.locate({account_id:a?.id,target:link.dataset.manage ? 'pr-issues' : 'pr-coverage'}, day ? data.as_of : null);
      };
    }
    for (const link of center.querySelectorAll('[data-check]')) {
      link.onclick = () => {
        const item = data.checks.items[Number(link.dataset.check)];
        previousCheck = {item, owner:currentUser?.id, day};
        PersonalRecords.locate(item, day ? data.as_of : null);
      };
    }
    byId('ac-day').onchange = event => { location.hash = href(null, event.target.value); };
    if (!id) {
      const filter = byId('ac-filter');
      const state = byId('ac-state');
      const results = byId('ac-results');
      const restore = lastList && lastList.owner === currentUser?.id && lastList.day === day;
      if (restore) {
        filter.value = lastList.kind;
        state.value = lastList.state;
      }
      function show(expand) {
        const kind = filter.value;
        lastList = {owner:currentUser?.id,day,kind,state:state.value,expand};
        const rows = data.items.filter(item => (kind === 'all' || item.kind === kind)
          && (state.value === 'all' || (state.value === 'pending_only' && pending(item))
            || (state.value === 'expired' && item.expired) || (state.value === 'deferred' && item.deferred)));
        byId('ac-count').textContent = `本次筛选 ${rows.length} 条 · 待处理 ${rows.filter(pending).length} · 已过期 ${rows.filter(i => i.expired).length}`;
        results.innerHTML = rows.length ? (expand ? rows : rows.slice(0, 3)).map(i => row(i, day)).join('')
          : `<p class="ac-time">${data.total ? '这些条件下没有记录' : '还没有行动记录'}</p>`;
        if (kind !== 'all' || state.value !== 'all') {
          const clear = document.createElement('button');
          clear.className = 'v2-btn sm';
          clear.textContent = '清除筛选';
          clear.onclick = () => {
            filter.value = state.value = 'all';
            show(false);
            filter.focus();
          };
          results.append(clear);
        }
        if (!rows.length && state.value !== 'expired' && data.items.some(i=>i.expired)) {
          const expired = document.createElement('button');
          expired.className = 'v2-btn sm';
          expired.textContent = '查看过期记录';
          expired.onclick = () => {
            filter.value = 'all';
            state.value = 'expired';
            show(false);
            state.focus();
          };
          results.append(expired);
        }
        if (rows.length > 3) {
          results.insertAdjacentHTML('beforeend', `<button class="v2-btn" data-expand>${expand ? '收起' : `展开其余 ${rows.length - 3} 条`}</button>`);
          results.querySelector('[data-expand]').onclick = () => show(!expand);
        }
        bindCopy(results);
      }
      filter.onchange = state.onchange = () => show(false);
      show(restore && lastList.expand);
    } else bindCopy(center);
    bindControls(center, seq, data);
    const back = previousCheck;
    previousCheck = null;
    if (back && !id && back.day === day && back.owner === currentUser?.id) {
      // 核账后排序可能变化，只回到同一账户的原差异。
      const index = data.checks?.items.findIndex(item =>
        item.account_id === back.item.account_id && item.target === back.item.target &&
        item.event_id === back.item.event_id && item.reason === back.item.reason);
      const link = center.querySelector(`[data-check="${index}"]`);
      if (link) {
        link.focus();
        link.scrollIntoView({block:'center'});
        return;
      }
    }
    if (schedule && params.get('view') === 'schedule') {
      const heading = schedule.querySelector('summary');
      heading.focus({preventScroll:true});
      heading.scrollIntoView({block:'center'});
      return;
    }
    byId('content').focus();
    window.scrollTo(0, 0);
  }

  function planRule(plan, history) {
    if (!plan.plan_version) return '<small>历史计划 · 未设置提醒</small>';
    const editable = !history && ['paused', 'disabled', 'active'].includes(plan.rule_status);
    const state = `到价提醒 · ${ruleNames[plan.rule_status]} · 第 ${plan.plan_version} 版`;
    if (!editable) return `<small data-rule-status="${escapeHtml(plan.rule_status)}">${state}</small>`;
    const active = plan.rule_status === 'active';
    return `<details class="ac-rule" data-rule-id="${plan.id}" data-rule-version="${plan.plan_version}" data-rule-status="${plan.rule_status}">
      <summary>${state}</summary><div class="ac-buttons">
      ${plan.trigger_price === null ? '' : `<button class="v2-btn sm" data-rule-action="${active ? 'pause' : 'resume'}">${active ? '暂停' : '启用'}</button>`}
      <button class="v2-btn sm" data-rule-action="cancel">取消提醒</button></div>
      <div class="ac-buttons"><input type="number" aria-label="新目标价" data-rule-price min="0.001" max="1000000" step="0.001" value="${escapeHtml(plan.trigger_price)}">
      <button class="v2-btn sm" data-rule-action="reprice">修改目标价</button></div></details>`;
  }

  function bindRules(root, seq) {
    for (const button of root.querySelectorAll('[data-rule-action]')) {
      button.onclick = async () => {
        const rule = button.closest('[data-rule-id]');
        const payload = {plan_id: Number(rule.dataset.ruleId), plan_version: Number(rule.dataset.ruleVersion), action: button.dataset.ruleAction};
        if (payload.action === 'reprice') payload.trigger_price = rule.querySelector('[data-rule-price]').valueAsNumber;
        for (const control of rule.querySelectorAll('button')) control.disabled = true;
        try {
          await api('/api/v2/plans/rule', 'POST', payload);
          if (visible(seq)) await renderRoute(true);
        } catch (error) {
          if (visible(seq)) showToast(displayError(error));
        } finally {
          for (const control of rule.querySelectorAll('button')) control.disabled = false;
        }
      };
    }
  }

  return {home, open, sameSession, planRule, bindRules, clearCache, resetList};
})();
