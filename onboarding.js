'use strict';

// 引导只保存目标和已完成的动作。个股、持仓与练习答案都留在当前页面。
const Onboarding = (() => {
  const goals = {
    discover: ['找一只关注股', '从选股榜出发，看看依据与风险', 'M4 5h16M4 12h10M4 19h6M15 18l2 2 4-5'],
    risk: ['跟踪持仓风险', '搜一只熟悉的股票，设置到价提醒', 'M12 3l8 3v6c0 4-4 7-8 9-4-2-8-5-8-9V6zM9 12l2 2 4-5'],
    plan: ['制定明日计划', '写下观察条件，明天回来核验', 'M5 5h14v15H5zM8 3v4m8-4v4M8 11h8m-8 4h5'],
    simulate: ['体验模拟交易', '用三道小题了解费用与成交规则', 'M4 4v16h16M8 16v-4m5 4V6m5 10V9'],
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
  // 学习记录跨设备合并，当前操作的标的和业务回执不跨设备推断。
  let selected = null, reviewed = null, receipt = null;
  let replay = false;
  let justRegistered = false;
  let practiceAgain = null;

  function reset() {
    state = {hidden: true};
    selected = reviewed = receipt = null;
    replay = false;
    pending = [];
    practiceAgain = null;
    writing = showResult = justRegistered = false;
    status('');
  }

  function isHidden() {
    // 旧记录只存 dismissed。用户重新选目标后，显式的 hidden=false 优先。
    return state.hidden ?? state.dismissed ?? false;
  }

  function start(session) {
    reset();
    try {
      if (currentUser) {
        state = session.onboarding ?? {};
        justRegistered = sessionStorage.getItem('guanshi_welcome') === String(currentUser.id);
        sessionStorage.removeItem('guanshi_welcome');
      } else {
        const saved = localStorage.getItem(localKey);
        if (saved) state = JSON.parse(saved);
        else {
          const old = JSON.parse(localStorage.getItem('guanshi_onboard_v1:local') || 'null');
          state = {hidden: (old?.hidden ?? old?.dismissed) === true};
        }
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
    if (key === 'goal') {
      state = {...state, goal: value, hidden: false};
      receipt = null;
      replay = true;
    }
    else if (key === 'hide') state.hidden = true;
    else {
      if (state[key]?.includes(value)) {
        showResult = next() === null;
        paint();
        return;
      }
      state[key] = [...(state[key] || []), value];
    }
    if (currentUser) pending.push({[key]: value});
    if (key !== 'mute') showResult = next() === null;
    if (key === 'hide' || key === 'goal') {
      const bar = document.querySelector('.lesson-bar');
      if (bar) bar.outerHTML = tip(bar.dataset.lesson);
    }
    paint();
    persist();
  }

  function done(step, code = currentCode, saved = null) {
    const underway = !isHidden() && state.goal && state.goal !== 'simulate' && next();
    if (step === 'pick') { selected = code; reviewed = receipt = null; }
    if (step === 'analysis' && selected === code) reviewed = code;
    if (step === 'plan' || step === 'alert') receipt = {step, code, saved};
    if (underway) change('done', step);
  }

  function steps() {
    return state.goal === 'simulate' ? Object.keys(lessons) : ['pick', 'analysis', state.goal === 'plan' ? 'plan' : 'alert'];
  }

  function next() {
    if (practiceAgain !== null) return steps()[practiceAgain];
    if (state.goal === 'simulate') return steps().find(k => !state.done?.includes(k)) || null;
    if (!selected) return 'pick';
    if (reviewed !== selected) return 'analysis';
    const final = state.goal === 'plan' ? 'plan' : 'alert';
    return receipt?.code === selected && (receipt.step === final || state.goal === 'discover') ? null : final;
  }

  function tip(key) {
    return Guide.how(key, Boolean(isHidden() || state.mute?.includes(key)));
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
    `<button type="button" class="v2-btn${primary ? ' primary' : ''}" data-start="${escapeHtml(action)}">${escapeHtml(label)}</button>`;

  function task(step, name) {
    if (!state.goal) return ['想从哪里开始？', '跟着页面练习，随时可以停。', `
      <button data-tour="watch">读懂股票<small>评分与到价提醒</small></button>
      <button data-tour="quant">模拟练手<small>回测与自动跟跑</small></button>
      <button data-tour="review">收盘复盘<small>体检与明日计划</small></button>
      ${button('choose', '更多练习')}`];
    if (!step) {
      if (state.goal === 'simulate') return ['练习完成', '模拟账户与个人记录分开保存。本次练习没有产生委托。', button('trade', '看看模拟账户', true) + button('again', '再练一次')];
      if (state.goal === 'plan' || receipt?.step === 'plan') {
        return ['已记录' + name + '的明日计划', '下个交易日回到「复盘 · 计划」核验条件是否触及。', button('review', '查看每日复盘', true)];
      }
      return ['已设置' + name + '的到价提醒', '点顶部铃铛查看提醒，触发后可从「今日待办」查看依据。', button('inbox', '查看提醒', true)];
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
    const previouslyFinished = !replay && state.goal && state.goal !== 'simulate' &&
      (state.done?.includes(steps()[2]) || (state.goal === 'discover' && state.done?.includes('plan')));
    host.hidden = Boolean(isHidden() || (!showResult && (previouslyFinished || (state.goal && !step))));
    if (host.hidden) {
      host.replaceChildren();
      rendered.delete(host);
      return;
    }
    const index = steps().indexOf(step);
    const [title, text, actions] = task(step, host.dataset.name);
    host.classList.toggle('lesson-choices', !state.goal);
    const nextHtml = `<div class="start-main">
      ${state.goal ? `<div class="start-progress"><span>${escapeHtml(goals[state.goal][0])}</span>
        <span class="start-meter" aria-hidden="true">${[0,1,2].map(i => `<i class="${!step || i <= index ? 'lit' : ''}"></i>`).join('')}</span>
        ${step ? `${index + 1} / 3` : '已完成'}${lessons[step] ? ' · 示例' : ''}
        <button type="button" data-start="choose">换目标</button></div>` : ''}
      <h2 tabindex="-1">${escapeHtml(title)}</h2><p>${escapeHtml(text)}</p>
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
    if (selected !== detail.code) selected = reviewed = receipt = null;
    host.dataset.name = detail.name;
    paint();
    if (justRegistered && !state.goal && !isHidden() && !hasOpenModal() && !parseRoute().params.size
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
    if (key === 'review' && receipt?.saved?.plan_id) return navigateTo('review',{plan_id:receipt.saved.plan_id});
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
          e.target.closest('#screener-tbody a[href^="#watch?code="]')) {
        const url = e.target.closest('a').hash.split('?')[1];
        done('pick', new URLSearchParams(url).get('code'));
      }
      const btn = e.target.closest('button[data-start]');
      if (btn?.dataset.start) act(btn.dataset.start);
    });
    byId('workspace-tools').addEventListener('click', e => {
      const toggle = e.target.closest('.lesson-handle, [data-mute]');
      if (!toggle) return;
      const bar = toggle.closest('.lesson-bar');
      const path = bar.querySelector('.lesson-path');
      path.hidden = !path.hidden;
      bar.querySelector('.lesson-handle').setAttribute('aria-expanded', String(!path.hidden));
      if (path.hidden) {
        change('mute', bar.dataset.lesson);
        bar.querySelector('.lesson-handle').focus();
      }
    });
  }

  return {start, reset, init, mount, choose, done, tip};
})();
