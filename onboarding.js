'use strict';

// 引导只保存目标和已完成的动作。个股、持仓与练习答案都留在当前页面。
const Onboarding = (() => {
  const goals = {
    discover: ['找一只关注股', '从选股榜出发，看看依据与风险', 'M4 5h16M4 12h10M4 19h6M15 18l2 2 4-5'],
    risk: ['跟踪持仓风险', '搜一只熟悉的股票，设置到价提醒', 'M12 3l8 3v6c0 4-4 7-8 9-4-2-8-5-8-9V6zM9 12l2 2 4-5'],
    plan: ['制定明日计划', '写下观察条件，明天回来核验', 'M5 5h14v15H5zM8 3v4m8-4v4M8 11h8m-8 4h5'],
    simulate: ['体验模拟交易', '用三道小题了解费用与成交规则', 'M4 4v16h16M8 16v-4m5 4V6m5 10V9'],
  };
  const tips = {
    screener: ['从候选开始', '先看入选理由，再点股票名称核对评分和风险。初筛分可能随精算更新。'],
    review: ['核对昨天的判断', '在交易计划里看触发条件和核验依据。条件触及与实际成交分开记录。'],
    trade: ['手动模拟', '这里使用模拟资金。委托可能成交并产生模拟费用，个人交割记录单独保存。'],
    quant: ['自动模拟', '每个策略舱单独记账。待执行信号还没有成交，缺少开盘证据时收盘可能待结算。'],
    personal: ['从一笔凭证开始', '先建一个账户别名，再登记或导入脱敏交割单。自报后仍可核对成交与费用。'],
    periodic: ['回看执行差异', '先核对计划和交割凭证，再看买价、卖价与费用分别影响了多少。'],
    actions: ['先看待处理事项', '打开一条记录查看依据。标记已读、稍后提醒都不会下单。'],
  };
  const lessons = {
    fees: ['费用算在哪里？', '示例中，成交金额为 1,000 元，买入费用为 5 元。可用现金减少多少？',
      ['1,000 元', '1,005 元'], 1, '买入会同时扣除成交金额和买入费用。'],
    opening: ['信号何时成交？', '策略在周一收盘后发出信号，周二是下一交易日。何时核验开盘成交条件？',
      ['周二开盘', '周一收盘'], 0, '收盘后才生成的信号只能等到目标交易日核验，资料不全不会提前成交。'],
    records: ['哪本账会变化？', '自动策略舱完成了一笔模拟买入，这笔交易会记在哪里？',
      ['个人交割记录', '该策略舱'], 1, '每个策略舱独立记账，不会改变个人记录和手动模拟账户。'],
  };
  const localKey = 'guanshi_onboard_v2:local';
  const rendered = new WeakMap();
  let state = {hidden: true};
  let pending = [];
  let writing = false;
  let showResult = false;
  let justRegistered = false;
  let practiceAgain = null;

  function reset() {
    state = {hidden: true};
    pending = [];
    practiceAgain = null;
    writing = showResult = justRegistered = false;
    status('');
  }

  function start(session) {
    reset();
    try {
      if (currentUser) {
        state = session.onboarding ?? {hidden: true};
        justRegistered = sessionStorage.getItem('guanshi_welcome') === String(currentUser.id);
        sessionStorage.removeItem('guanshi_welcome');
      } else {
        const saved = localStorage.getItem(localKey);
        state = saved ? JSON.parse(saved) : {hidden: Boolean(localStorage.getItem('guanshi_onboard_v1:local'))};
        if (!state || typeof state !== 'object' || (state.goal && !Object.hasOwn(goals, state.goal))
            || (state.done && !Array.isArray(state.done)) || (state.mute && !Array.isArray(state.mute))) {
          throw new Error('本机保存的上手进度格式错误');
        }
      }
    } catch (error) {
      if (!currentUser) state = {};
      logBackgroundWarning(error);
    }
  }

  function status(message) {
    const box = byId('onboard-error');
    box.hidden = !message;
    box.querySelector('span').textContent = message;
  }

  async function persist() {
    if (writing) return;
    const queue = pending;
    writing = true;
    try {
      if (!currentUser) {
        localStorage.setItem(localKey, JSON.stringify(state));
      } else {
        while (queue.length && queue === pending) {
          const saved = await api('/api/auth/onboarding', 'POST', queue[0]);
          if (queue !== pending) return;
          queue.shift();
          if (!queue.length) state = saved;
        }
      }
      status('');
      paint();
    } catch (error) {
      if (queue === pending) {
        logBackgroundWarning(error);
        status('引导进度暂未保存，其他操作不受影响。');
      }
    } finally {
      if (queue === pending) writing = false;
    }
  }

  function change(key, value) {
    if (key === 'goal' || key === 'hide') practiceAgain = null;
    if (key === 'goal') state = {...state, goal: value, hidden: false};
    else if (key === 'hide') state.hidden = true;
    else {
      if (state[key]?.includes(value)) return;
      state[key] = [...(state[key] || []), value];
    }
    if (currentUser) pending.push({[key]: value});
    if (key !== 'mute') showResult = next() === null;
    paint();
    persist();
  }

  function done(step) {
    if (!state.hidden && state.goal && state.goal !== 'simulate' && next()) change('done', step);
  }

  function steps() {
    return state.goal === 'simulate' ? Object.keys(lessons) : ['pick', 'analysis', state.goal === 'plan' ? 'plan' : 'alert'];
  }

  function next() {
    if (practiceAgain !== null) return steps()[practiceAgain];
    const items = state.done || [];
    return steps().find(k => !items.includes(k) &&
      !(state.goal === 'discover' && k === 'alert' && items.includes('plan'))) || null;
  }

  function tip(key) {
    if (state.hidden || !state.goal || state.mute?.includes(key)) return '';
    const [title, text] = tips[key];
    return `<aside class="start-tip" data-tip="${key}"><div><b>${title}</b> ${text}</div>
      <button type="button" data-mute="${key}" aria-label="不再显示${title}提示">×</button></aside>`;
  }

  function choices() {
    return Object.entries(goals).map(([key, [label, note, icon]]) => `
      <button type="button" class="start-choice" data-goal="${key}" aria-pressed="${state.goal === key}">
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="${icon}"/></svg>
        <span><b>${label}</b><small>${note}</small></span>
      </button>`).join('');
  }

  function choose() {
    const modal = byId('onboard-modal');
    byId('start-title').textContent = state.goal ? '选择上手目标' : '欢迎使用观市';
    byId('start-choices').innerHTML = choices();
    openModalEl(modal, modal.querySelector('[aria-pressed="true"]') || modal.querySelector('[data-goal]'));
  }

  const button = (action, label, primary = false) =>
    `<button type="button" class="v2-btn${primary ? ' primary' : ''}" data-start="${action}">${escapeHtml(label)}</button>`;

  function task(step, name) {
    if (!state.goal) return ['欢迎使用观市', '从你想做的事开始。自选中的示例股可以随时移除。', button('choose', '选择目标', true)];
    if (!step) {
      if (state.goal === 'simulate') return ['练习完成', '模拟账户与个人记录分开保存。本次练习没有产生委托。', button('trade', '看看模拟账户', true) + button('again', '再练一次')];
      if (state.goal === 'plan' || (state.goal === 'discover' && state.done.includes('plan'))) {
        return ['已记录明日计划', '下个交易日回到「每日复盘」核验条件是否触及。', button('review', '查看每日复盘', true)];
      }
      return ['已设置到价提醒', '在顶部铃铛查看提醒，后续可以从「今日行动」回看触发依据。', button('inbox', '查看提醒', true)];
    }
    if (lessons[step]) {
      const [title, prompt, options] = lessons[step];
      return [title, prompt, options.map((o, i) => button('answer-' + i, o)).join('')];
    }
    if (step === 'pick') {
      const discover = state.goal === 'discover';
      return ['先选一只股票', discover ? '从候选榜点进一只股票，也可以先用当前这只。' : '输入代码、名称或拼音。查看风险无需导入持仓。',
        button(discover ? 'screener' : 'search', discover ? '打开选股榜' : '搜股票', true) + button('pick', '就看' + name)];
    }
    if (step === 'analysis') return ['看看' + name + '的依据和风险', '对照四项评分与风险提示，看看哪些条件可能改变判断。', button('analysis', '查看评分依据', true)];
    if (step === 'plan') return ['为' + name + '记一条明日计划', '写下观察条件，保存后可在每日复盘核验。保存不会下单。', button('plan', '记明日计划', true)];
    return ['为' + name + '设置到价提醒', '达到你设定的条件时提醒，不会自动下单。', button('alert', '设置提醒', true)
      + (state.goal === 'discover' ? button('plan', '记明日计划') : '')];
  }

  function paint() {
    const host = byId('onboard-strip');
    if (!host) return;
    const step = next();
    host.hidden = Boolean(state.hidden || (state.goal && !step && !showResult));
    if (host.hidden) {
      host.replaceChildren();
      rendered.delete(host);
      return;
    }
    const index = steps().indexOf(step);
    const [title, text, actions] = task(step, host.dataset.name);
    const nextHtml = `<div class="start-main">
      ${state.goal ? `<div class="start-progress"><span>${goals[state.goal][0]}</span>
        <span class="start-meter" aria-hidden="true">${[0,1,2].map(i => `<i class="${!step || i <= index ? 'lit' : ''}"></i>`).join('')}</span>
        ${step ? `${index + 1} / 3` : '已完成'}${lessons[step] ? ' · 示例' : ''}
        <button type="button" data-start="choose">换目标</button></div>` : ''}
      <h2 tabindex="-1">${escapeHtml(title)}</h2><p>${text}</p>
      <div class="start-feedback" role="status"></div></div>
      <div class="start-controls">${actions}</div>
      <button type="button" class="start-hide" data-start="hide" aria-label="收起上手引导">×</button>`;
    if (rendered.get(host) !== nextHtml) {
      const focus = host.contains(document.activeElement);
      host.innerHTML = nextHtml;
      rendered.set(host, nextHtml);
      if (focus) host.querySelector('h2').focus({preventScroll:true});
    }
  }

  function mount(boot, detail) {
    const host = byId('onboard-strip');
    host.dataset.name = detail.name;
    paint();
    if (justRegistered && !state.goal && !state.hidden && !hasOpenModal() && !parseRoute().params.size
        && !boot.account.positions.length && !boot.account.orders.length && !boot.price_alerts?.length) {
      choose();
    }
    justRegistered = false;
  }

  function act(key) {
    if (key === 'choose') return choose();
    if (['examples', 'manual', 'timing', 'receipt'].includes(key)) {
      openGuideModal();
      const example = byId('guide-' + key);
      example.open = true;
      example.querySelector('summary').focus();
      example.scrollIntoView({block:'center'});
      return;
    }
    if (key === 'hide') return change('hide', 'yes');
    if (key === 'again') {
      practiceAgain = 0;
      return paint();
    }
    if (key === 'pick') return done('pick');
    if (key === 'search') return byId('global-search').focus();
    if (['trade', 'screener', 'review'].includes(key)) return navigateTo(key);
    if (key === 'inbox') return byId('alerts-center-btn').click();
    if (key === 'plan') return byId('jump-plan-btn').click();
    if (key === 'alert') return byId('open-palert-btn').click();
    if (key === 'analysis') {
      const details = byId('score-reading');
      details.open = true;
      details.querySelector('summary').focus({preventScroll:true});
      details.scrollIntoView({block:'center'});
      return done('analysis');
    }
    if (key.startsWith('answer-')) {
      const step = next();
      const [, , , right, why] = lessons[step];
      if (key === 'answer-' + right) {
        if (practiceAgain === null) change('done', step);
        else {
          // 重练只影响本页，不重置其他设备上已经完成的进度。
          practiceAgain = practiceAgain + 1 < steps().length ? practiceAgain + 1 : null;
          paint();
        }
        showToast(why);
      } else {
        byId('onboard-strip').querySelector('.start-feedback').textContent = why + ' 再试一次。';
      }
    }
  }

  function init() {
    const modal = byId('onboard-modal');
    byId('onboard-error').querySelector('button').onclick = persist;
    modal.onclick = e => {
      const goal = e.target.closest('[data-goal]')?.dataset.goal;
      if (goal) {
        closeModalEl(modal);
        change('goal', goal);
        if (parseRoute().route !== 'watch') navigateTo('watch');
        else byId('onboard-strip')?.querySelector('h2')?.focus();
      } else if (e.target.closest('#start-skip')) {
        closeModalEl(modal);
        change('hide', 'yes');
      } else if (e.target === modal || e.target.closest('#start-close')) closeModalEl(modal);
    };
    byId('screen').addEventListener('click', e => {
      if (!e.defaultPrevented && !e.ctrlKey && !e.metaKey && !e.shiftKey &&
          e.target.closest('#screener-tbody a[href^="#watch?code="]')) done('pick');
      const btn = e.target.closest('button[data-start],button[data-mute]');
      if (btn?.dataset.start) act(btn.dataset.start);
      if (btn?.dataset.mute) {
        change('mute', btn.dataset.mute);
        btn.closest('[data-tip]').remove();
      }
    });
  }

  return {start, reset, init, mount, choose, done, tip};
})();
