'use strict';

// scripts/check_ui.py 在每次核验前推进模拟时钟，浏览器只操作真实页面。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, output, phase] = process.argv.slice(2);
const touch = view === 'mobile';
const viewport = touch ? {width: 390, height: 844} : {width: 1440, height: 900};
const evidence = {view, viewport, phase, screenshots: [], errors: []};

async function capture(page, target, label) {
  await target.evaluate(el => el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'}));
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  const name = `${view}-${phase}-${label}.png`;
  await page.screenshot({path: path.join(output, name), mask: [page.locator('#al-url, #al-secret')], maskColor: '#dde5ee'});
  evidence.screenshots.push(name);
}

async function activate(locator) {
  if (touch) await locator.tap();
  else await locator.press('Enter');
}

async function checkPlan(page) {
  await page.goto(`${origin}/live.html#review`);
  const row = page.locator('tr').filter({has: page.locator('[data-plan-del]')});
  const result = row.locator('td').nth(5);
  await result.waitFor();
  await capture(page, result, 'status');
  const pending = phase === 'pending';
  assert.equal(await result.locator('.pill').innerText(), pending ? '待核验' : '未触及条件');
  assert.doesNotMatch(await result.innerText(), /触及止损线|已触及目标价/);
  if (pending) {
    assert.match(await result.innerText(), /2026-12-09 15:35:20.*重查/);
  } else {
    assert.match(await result.innerText(), /事后核实.*2026-12-10 15:35:00/);
    const adjustment = result.locator('details').filter({hasText: '除权换算记录'});
    await activate(adjustment.locator('summary'));
    assert.match(await adjustment.innerText(), /原基准 2026-12-08.*1480\.00.*1400\.00/);
    assert.match(await adjustment.innerText(), /2026-12-09.*740\.00.*700\.00/);
    await capture(page, adjustment, 'adjustment');
  }
  const history = result.locator('details').filter({hasText: '核验历史'});
  assert.equal(await history.count(), 1, '计划卡应可展开当日与事后核验依据');
  await activate(history.locator('summary'));
  const text = await history.innerText();
  assert.match(text, /2026-12-09 15:35:00/);
  assert.match(text, /资料不足.*待核验/);
  if (!pending) {
    assert.match(text, /2026-12-10 15:35:00/);
    assert.match(text, /750\.00.*775\.00/);
    assert.match(text, /740\.00.*700\.00/);
  }
  await capture(page, history, 'history');
  evidence.plan = await result.innerText();
}

async function checkRisk(page) {
  const failed = phase === 'unavailable' || phase === 'partial';
  const status = phase === 'all-risk' ? 'verified' : phase;
  const coverage = page.locator('.risk-coverage');
  const checkCoverage = async (risk, where) => {
    assert.equal(risk.status, status);
    const section = page.locator(`.risk-coverage[data-status="${status}"]`);
    if (await page.locator('#review-evidence:not([open])').count()) await activate(page.locator('#review-evidence > summary'));
    await section.waitFor();
    assert.ok(await section.locator('details').first().evaluate(el=>!el.open));
    await activate(section.locator('summary').first());
    const before = await section.innerText();
    assert.ok(before.includes(risk.rule));
    assert.match(before, /45 日内大额解禁，比例 ≥3% 或市值 ≥8 亿元/);
    assert.ok(before.includes(`已核验 ${risk.checked.length} 只`));
    assert.ok(before.includes(`未核验 ${Object.keys(risk.unknown).length} 只`));
    assert.ok(before.includes(`命中 ${Object.keys(risk.flags).length} 只`));
    assert.ok(before.includes(`不适用 ${risk.excluded.length} 只`));
    assert.doesNotMatch(before, /排雷通过/);
    const text = await section.innerText();
    assert.ok(text.includes(risk.version));
    assert.ok(text.includes(risk.sources.unlocks.through_date));
    assert.match(text, /公告.*缓存/);
    for (const [code, reason] of Object.entries(risk.unknown)) {
      assert.ok(text.includes(code) && text.includes(reason));
    }
    await capture(page, section, where);
    if (risk.checked.length) {
      const list = section.locator('details details').filter({hasText: '已核验名单'});
      await activate(list.locator('summary'));
      const names = await list.innerText();
      for (const code of risk.checked) {
        assert.ok(names.includes(code) && names.includes(risk.sources.unlocks.fetched_at[code]));
      }
    }
    evidence[where] = {text, risk};
  };
  await page.goto(origin + '/live.html#screener');
  await page.locator('#sc-toggle-adv').waitFor();
  assert.equal(await coverage.count(), 0, '未选择排除条件时隐藏灰条');
  await activate(page.locator('#sc-toggle-adv'));
  const response = page.waitForResponse(r => r.url().includes('/api/v2/screener?') && r.url().includes('exclude_event_risk=1'));
  await activate(page.locator('[data-sc-preset=safe]'));
  const {risk_coverage: risk, rows} = await (await response).json();
  await checkCoverage(risk, 'screen');
  assert.ok(rows.every(row => !(row.code in risk.unknown)));
  if (phase === 'unavailable' || phase === 'all-risk') assert.equal(rows.length, 0);
  else assert.ok(rows.length > 0);
  await activate(page.locator('a[data-route=review]'));
  await activate(page.locator('#review-evidence > summary'));
  await page.locator('#freeze-cand-btn').waitFor();
  const freeze = page.waitForResponse(origin + '/api/v2/candidates/freeze');
  const refreshed = page.waitForResponse(r => r.url().includes('/api/v2/review?'));
  await activate(page.locator('#freeze-cand-btn'));
  assert.equal((await freeze).status(), failed ? 503 : 200);
  const {closing_candidates: archived} = await (await refreshed).json();
  assert.equal(archived.run_status, failed ? 'failed' : phase === 'all-risk' ? 'empty_valid' : 'succeeded');
  await checkCoverage(archived.risk_coverage, 'frozen');
  assert.deepEqual(archived.risk_coverage.checked, risk.checked);
  assert.deepEqual(archived.risk_coverage.unknown, risk.unknown);
  if (phase !== 'verified') assert.equal(await page.locator('[data-cand-follow-link]').count(), 0);
  if (phase === 'all-risk') {
    const history = page.waitForResponse(r => r.url().includes('/api/v2/review?') && r.url().includes('date=2026-12-09'));
    await page.locator('#review-date-picker').fill('2026-12-09');
    const {closing_candidates: previous} = await (await history).json();
    assert.equal(previous.risk_attempts.length, 3);
    assert.equal(Object.keys(previous.risk_coverage.flags).length, 0);
    await page.locator('#backfill-cand-btn').waitFor({state: 'hidden'});
    await page.locator('[data-cand-follow-link]').first().waitFor({state:'attached'});
    await checkCoverage(previous.risk_coverage, 'history');
    assert.ok(await page.locator('[data-cand-follow-link]').first().isVisible());
    assert.match(evidence.history.text, /失败/);
    const detail = page.waitForResponse(r => r.url().includes('/api/v2/candidates/closing?'));
    await activate(page.locator('#closing-cand-section a[href^="#watch?"]').first());
    const report = await (await detail).json();
    assert.deepEqual(report.risk_coverage, previous.risk_coverage);
    await page.locator('#deep-link-banner').waitFor();
    await checkCoverage(report.risk_coverage, 'detail');
  }
}

async function checkPatrol(page) {
  await page.goto(origin + '/live.html#watch?code=sh.600519');
  await page.locator('#open-palert-btn').waitFor();
  await activate(page.locator('#alerts-center-btn'));
  const health = page.locator('#pa-jobs');
  assert.equal(await health.count(), 1, '全局提醒缺少最近巡检的有效数、漏查数与最后成功时间');
  await health.locator('[data-job=patrol]').waitFor();
  const text = await health.innerText();
  assert.match(text, /提醒巡检/);
  for (const name of ['收盘冻结', '策略同步', '日报']) assert.ok(text.includes(name));
  assert.match(text, /未运行/);
  assert.doesNotMatch(await page.locator('#price-alert-body').innerText(), /全部正常|盯盘中|监控中/);
  const list = page.locator('#pa-list-wrap');
  const alerts = await list.innerText();
  if (phase === 'outage') {
    assert.match(text, /失败/);
    assert.match(text, /连续漏查 2 轮/);
    assert.match(text, /请求 1.*有效 0.*缺失 1/);
    assert.match(text, /最后成功 2026-12-09 10:00:00/);
    assert.doesNotMatch(alerts, /已触发/);
  } else {
    assert.match(text, /请求 1.*有效 1.*缺失 0/);
    assert.match(text, /连续漏查 0 轮/);
    assert.match(alerts, /2026-12-09 10:08:50/);
    assert.match(alerts, /2026-12-09 10:09:00/);
    assert.match(alerts, /已触发/);
    assert.doesNotMatch(alerts, /已送达/);
  }
  evidence.health = text;
  evidence.alerts = alerts;
  await capture(page, health, 'health');
  if (phase === 'close') {
    assert.match(alerts, /事后看到/);
    assert.match(alerts, /首次.*未知/);
    assert.match(alerts, /2026-12-09 15:00:00/);
    assert.match(alerts, /2026-12-09 15:01:00/);
    await page.keyboard.press('Escape');
    await activate(page.locator('#open-palert-btn'));
    const body = page.locator('#price-alert-body');
    const stock = await body.innerText();
    assert.match(stock, /最后有效价.*1580\.00/);
    assert.match(stock, /2026-12-09 15:00:00/);
    assert.doesNotMatch(stock, /盯盘中|监控中/);
    await capture(page, body, 'stock');
  }
}

async function checkDelivery(page) {
  const settings = origin + '/api/v2/alerts/settings';
  const sent = [];
  page.on('request', req => {
    if (req.method() === 'POST') sent.push(new URL(req.url()).pathname);
    assert.ok(!req.url().includes('.invalid'));
  });
  await page.goto(origin + '/live.html#settings');
  await page.locator('#alert-cfg-form').waitFor();
  const flag = name => page.locator('#al-n-' + name);
  assert.equal(await flag('price').count(), 1, '到价和条件单须能独立订阅');
  if (phase === 'subscriptions') {
    const keys = ['price', 'cond', 'fill', 'warn', 'quant'];
    const fields = ['notify_price_alert', 'notify_cond_trigger', 'notify_order_fill', 'notify_stop_warning', 'notify_quant_rebalance'];
    evidence.subscriptions = [];
    for (const enabled of [['price'], ['cond'], [], keys]) {
      for (const key of keys) await flag(key).setChecked(enabled.includes(key));
      const saved = page.waitForResponse(settings);
      await activate(page.locator('#al-save-btn'));
      const result = await (await saved).json();
      const active = fields.map(k => result[k]);
      assert.deepEqual(active, keys.map(k => enabled.includes(k)));
      await page.reload();
      await flag('price').waitFor();
      assert.deepEqual(await Promise.all(keys.map(k => flag(k).isChecked())), active);
      evidence.subscriptions.push(active);
      await capture(page, page.locator('#alert-cfg-form'), enabled.length === 5 ? 'all' : enabled.length ? enabled[0] : 'none');
    }
    assert.deepEqual(sent, Array(4).fill('/api/v2/alerts/settings'));
    return;
  }
  const notice = page.locator('#al-test-result');
  const logs = page.locator('#al-log-list');
  const address = page.locator('#al-url');
  await address.fill('https://draft.invalid/sample');
  await page.locator('#al-enabled').uncheck();
  await flag('price').check();
  await flag('cond').uncheck();
  for (const status of ['failed', 'accepted']) {
    const trial = page.waitForResponse(origin + '/api/v2/alerts/test');
    await activate(page.locator('#al-test-btn'));
    const response = await (await trial).json();
    assert.equal(response.status, status);
    assert.equal(response.ok, status === 'accepted');
    assert.equal(response.settings.enabled, true);
    assert.equal(response.settings.notify_price_alert, false);
    await page.locator(`#al-test-result[data-status=${status}]`).waitFor();
    assert.match(await notice.innerText(), status === 'failed' ? /19024.*关键词/ : /渠道已接收/);
    assert.doesNotMatch(await notice.innerText(), /已送达/);
    assert.equal(await page.locator('#al-enabled').isChecked(), false);
    assert.ok((await address.inputValue()).endsWith('/sample'));
    assert.doesNotMatch(await logs.innerText(), /private-|\.invalid|fixture-signature|已送达/);
    await capture(page, notice, status);
  }
  await activate(page.locator('#al-cancel-btn'));
  assert.equal(await address.inputValue(), '');
  assert.ok(await page.locator('#al-enabled').isChecked());
  assert.deepEqual(sent, Array(2).fill('/api/v2/alerts/test'));
  await page.reload();
  await logs.waitFor();
  assert.equal(await flag('price').isChecked(), false);
  assert.equal(await flag('cond').isChecked(), true);
  const labels = ['未订阅', '排队中', '发送中', '结果未知', '等待重试', '已取消', '已过期', '渠道已接收', '失败', '历史发送记录'];
  const text = await logs.innerText();
  for (const label of labels) assert.ok(text.includes(label), label);
  assert.match(text, /下次尝试.*09:51:00/);
  const accepted = logs.locator('[data-status=accepted]');
  assert.equal(await accepted.locator('[data-ack]').count(), 2);
  for (const action of ['read', 'handled']) {
    const ack = page.waitForResponse(origin + '/api/v2/alerts/ack');
    await activate(accepted.locator(`[data-ack=${action}]`));
    assert.equal((await ack).status(), 200);
    await accepted.locator(`[data-ack=${action}]`).waitFor({state: 'detached'});
    assert.match(await accepted.innerText(), /渠道已接收/);
  }
  await capture(page, accepted, 'acknowledged');
  await activate(page.locator('#alerts-center-btn'));
  const health = page.locator('#pa-jobs');
  await health.locator('[data-job=patrol]').waitFor();
  assert.match(await health.innerText(), /结果未知 1.*发送中 1.*核实/);
  await capture(page, health, 'uncertain');
  evidence.posts = sent;
  evidence.labels = labels;
}

async function checkQuant(page) {
  const action = origin + '/api/v2/quant/bots/action';
  const detail = page.locator('#quant-bot-body');
  const card = id => page.locator(`[data-qbot-id="${id}"]`);
  const open = async id => {
    await activate(page.locator(`[data-qbot-detail="${id}"]`));
    await detail.waitFor();
  };
  const close = () => page.keyboard.press('Escape');
  const act = async (selector, name) => {
    const response = page.waitForResponse(action);
    await activate(page.locator(selector));
    const receipt = await response;
    assert.equal(receipt.request().postDataJSON().action, name);
    assert.equal(receipt.status(), 200);
    return receipt.json();
  };
  await page.goto(origin + '/live.html#trade?tab=quant');
  await page.locator('[data-qbot-detail="1"]').waitFor();
  assert.match(await page.locator('.quant-bots-grid').innerText(), /旧版只读/);
  assert.match(await page.locator('.quant-arena-grid').innerText(), /000300/);
  evidence.bots = [];
  if (phase === 'signals') {
    assert.equal(await page.locator('#q-sync-all-btn').count(), 0);
    for (const id of [1, 2]) {
      assert.equal(await card(id).locator('[data-qbot-sync],[data-qbot-toggle],[data-qbot-del]').count(), 0);
      await open(id);
      assert.match(await detail.innerText(), /旧版只读/);
      assert.equal(await detail.locator('#qbm-rebal,#qbm-toggle').count(), 0);
      assert.equal(await detail.locator('[data-bot-order-id]').count(), id === 1 ? 2 : 5);
      await capture(page, detail.locator('.bot-fills'), `legacy-${id}`);
      await close();
    }
    for (const [strategy, expected] of [['etf_rotation', 2], ['low_vol_value', 5]]) {
      await activate(page.locator(`[data-qstrat-bt="${strategy}"]`));
      await page.locator('#qbt-cash').fill('10');
      assert.equal(await page.locator('#qbt-launch-btn').isDisabled(),true);
      const rerun = page.waitForResponse(r=>r.url()===origin+'/api/v2/quant/backtest' &&
        r.request().postDataJSON().initial_cash===100000 && r.request().postDataJSON().strategy_id===strategy);
      await activate(page.locator('#qbt-run-btn'));
      assert.equal((await rerun).status(),200);
      await page.locator('#qbt-launch-btn:enabled').waitFor();
      const created = page.waitForResponse(origin + '/api/v2/quant/bots');
      await activate(page.locator('#qbt-launch-btn'));
      const bot = await (await created).json();
      assert.equal(bot.execution_version, 'open-v2');
      assert.equal(bot.cash, 100000);
      assert.equal(bot.total_trades, 0);
      assert.equal(bot.pending_signals.length, expected);
      await card(bot.id).waitFor();
      assert.ok((await card(bot.id).innerText()).includes(`待执行 ${expected} 条`));
      await open(bot.id);
      const pending = detail.locator('[data-signal-status=pending]');
      assert.equal(await pending.count(), expected);
      assert.equal(await detail.locator('[data-bot-order-id]').count(), 0);
      assert.match(await detail.innerText(), /2026-11-16 20:30:00/);
      assert.match(await detail.innerText(), /2026-11-17/);
      assert.match(await detail.innerText(), /100,000\.00/);
      await capture(page, pending.first(), strategy);
      await close();
      evidence.bots.push({id: bot.id, strategy, pending: expected, cash: bot.cash});
    }
    await open(1);
    const restarted = await act('#qbm-restart', 'restart');
    assert.equal(restarted.predecessor_id, 1);
    assert.equal(restarted.pending_signals.length, 2);
    const paused = await act('#qbm-toggle', 'pause');
    assert.equal(paused.pending_signals.length, 2);
    const cancelled = await act('#qbm-cancel', 'cancel_signals');
    assert.equal(cancelled.pending_signals.length, 0);
    await detail.locator('[data-signal-status=cancelled]').first().waitFor();
    await capture(page, detail.locator('.bot-signals'), 'cancelled');
    await close();
    await act(`[data-qbot-del="${restarted.id}"]`, 'delete');
    await card(restarted.id).waitFor({state: 'detached'});
  } else {
    const overview = await act('#q-sync-all-btn', 'sync_all');
    const current = overview.bots.filter(b => b.execution_version === 'open-v2');
    assert.equal(current.length, 2);
    for (const bot of current) {
      await open(bot.id);
      const follow = detail.locator('[data-bot-copy]:enabled').first();
      await activate(follow);
      const preview = page.locator('#quant-copy-dialog[open] [data-qcopy-ready]');
      await preview.waitFor();
      assert.match(await preview.innerText(), /目标账户.*手动模拟/);
      assert.match(await preview.innerText(), /预估费用/);
      await capture(page,preview,bot.strategy_id+'-confirm');
      await page.keyboard.press('Escape');
      assert.equal(await page.locator('#quant-copy-dialog[open]').count(),0);
      assert.ok(await follow.evaluate(el=>el===document.activeElement));
      const signals = bot.signals.filter(s => s.signal_date === '2026-11-16');
      const fills = signals.filter(s => s.status === 'filled');
      assert.ok(fills.length > 0);
      assert.equal(bot.total_trades, fills.length);
      if (bot.strategy_id === 'low_vol_value') {
        const rejection = detail.locator('[data-signal-status=rejected]').filter({hasText: '停牌'});
        assert.equal(await rejection.count(), 1);
        await capture(page, rejection, 'rejected');
      }
      for (const s of fills) {
        const signal = detail.locator(`[data-signal-id="${s.id}"]`);
        const text = await signal.innerText();
        assert.match(text, /事后模拟撮合/);
        assert.ok(text.includes('2026-11-17 15:30:00'));
        assert.ok(text.includes(`#${s.order_id}`));
        assert.ok(text.includes('预算'));
        const order = detail.locator(`[data-bot-order-id="${s.order_id}"]`);
        assert.equal(await order.count(), 1);
        const fill = bot.orders.find(o => o.id === s.order_id);
        assert.equal(Number(await order.locator('.trade-price').innerText()), fill.exec_price);
        assert.equal(parseFloat(await order.locator('.trade-fee').innerText()), fill.fee);
        assert.equal(Number(await order.locator('.trade-qty').innerText()), fill.quantity);
        if (touch) await activate(order.locator('.trade-disclosure'));
        const explanation = await order.locator('.trade-explanation').innerText();
        assert.ok(explanation.includes(`#${s.order_id}`));
        assert.ok(explanation.replaceAll(',', '').includes(fill.amount.toFixed(2)));
        assert.ok(explanation.includes(s.signal_date));
      }
      await capture(page, detail.locator('[data-signal-status=filled]').first(), bot.strategy_id);
      await capture(page, detail.locator('.bot-fills'), `${bot.strategy_id}-orders`);
      await close();
      evidence.bots.push({id: bot.id, strategy: bot.strategy_id, orders: bot.orders, cash: bot.cash});
    }
    const again = await act('#q-sync-all-btn', 'sync_all');
    assert.deepEqual(again.bots.map(b => b.orders), overview.bots.map(b => b.orders));
  }
}

async function checkAi(page) {
  const stock = `${origin}/live.html#watch?code=sh.600519`;
  const review = `${origin}/live.html#review?mode=trend`;
  const posted = [];
  page.on('request', request => {
    if (request.url().includes('/api/v2/ai/')) posted.push(new URL(request.url()).pathname);
  });
  const facts = page.locator('#ai-stock-facts');
  const diagnosis = page.locator('#ai-stock-box');
  const button = page.locator('#run-ai-stock-btn');
  await page.goto(stock);
  await button.waitFor();
  await activate(page.locator('.analysis-proof summary').first());
  assert.equal(await facts.count(), 1, '无模型也应显示本地核验卡');
  assert.match(await page.locator('#ai-stock-card').innerText(), /公开行情.*公告.*评分/);
  assert.match(await page.locator('#ai-stock-card').innerText(), /问题.*历史/);
  assert.equal(posted.length, 0);
  if (phase === 'ai-local') {
    assert.match(await facts.innerText(), /已过期/);
    assert.match(await facts.innerText(), /公告未核验/);
    await capture(page, facts, 'offline');
    return;
  }
  if (phase === 'ai-delay') {
    // 在真实响应到达后暂停交付，先切历史日期或在另一标签页更换账户。
    async function hold(endpoint, trigger) {
      let resume, ready;
      const gate = new Promise(resolve => { resume = resolve; });
      const captured = new Promise(resolve => { ready = resolve; });
      await page.route(origin + '/api/v2/ai/' + endpoint, async route => {
        const response = await route.fetch();
        ready(response.status());
        await gate;
        await route.fulfill({response});
      }, {times: 1});
      await activate(trigger);
      assert.equal(await captured, 200);
      return resume;
    }
    await page.goto(review);
    const releaseReview = await hold('review', page.locator('#gen-review-ai-btn'));
    await page.locator('#review-date-picker').fill('2026-12-08');
    await page.locator('#wrap-section .pill', {hasText: '历史只读'}).waitFor();
    releaseReview();
    await page.waitForFunction(() => aiRequestInFlight === 0);
    assert.doesNotMatch(await page.locator('#wrap-section').innerText(), /98456|新风险事件/);
    await capture(page, page.locator('#wrap-section'), 'historical');
    await page.goto(stock);
    const releaseStock = await hold('stock', button);
    const other = await page.context().request.post(origin + '/api/auth/login', {
      data: {email: 'two@example.com', password: process.env.UI_TEST_PASSWORD}, maxRedirects: 0,
    });
    assert.equal(other.status(), 200);
    const nextId = (await other.json()).user.id;
    releaseStock();
    // 手机顶栏隐藏姓名；核实真实会话和重载后的用户，再检查可见的本地证据。
    await page.locator('#user-badge', {hasText: '测试乙'}).waitFor({state: touch ? 'attached' : 'visible'});
    await activate(page.locator('.analysis-proof summary').first());
    await facts.waitFor();
    assert.equal(await page.evaluate(() => currentUser.id), nextId);
    assert.equal((await (await page.context().request.get(origin + '/api/auth/session')).json()).user.id, nextId);
    assert.doesNotMatch(await diagnosis.innerText(), /98456/);
    await capture(page, facts, 'changed-user');
    return;
  }
  const changed = phase === 'ai-changed';
  const initial = await facts.innerText();
  assert.match(initial, changed ? /1450\.00/ : /1520\.00/);
  assert.match(initial, changed ? /1510\.00/ : /1480\.00/);
  assert.match(initial, changed ? /-3\.97%/ : /\+2\.70%/);
  assert.match(initial, changed ? /新风险事件/ : /限售解禁未核验/);
  assert.doesNotMatch(await diagnosis.innerText(), /98456/);
  if (changed) assert.match(await diagnosis.innerText(), /已过期/);
  await capture(page, facts, 'initial');
  await activate(button);
  await page.locator('#ai-stock-box', {hasText: '98456'}).waitFor();
  assert.equal(await facts.innerText(), initial);
  assert.doesNotMatch(initial, /98456/);
  await capture(page, diagnosis, 'after-echo');
  await page.reload();
  await page.locator('#ai-stock-box', {hasText: '98456'}).waitFor();
  assert.equal(posted.length, 1);
  await activate(page.locator('.analysis-proof summary').first());
  if (!changed) {
    await page.locator('#ai-ask-input').fill('这只股票的公告是否核验？');
    await activate(page.locator('#ai-ask-form button'));
    await page.locator('.chat-msg.assistant').waitFor();
    assert.match(await page.locator('#ai-chat-thread').innerText(), /公告未核验/);
    assert.equal(await facts.innerText(), initial);
    await capture(page, page.locator('#ai-chat-thread'), 'chat');
  }
  await page.goto(review);
  await page.locator('#gen-review-ai-btn').waitFor();
  const wrap = page.locator('#wrap-section');
  if (changed) assert.match(await wrap.innerText(), /已过期/);
  assert.doesNotMatch(await wrap.innerText(), /98456/);
  await activate(wrap.locator('#review-ai-facts summary'));
  assert.match(await wrap.innerText(), changed ? /新风险事件/ : /公告未核验/);
  await capture(page, wrap, 'review');
  const response = page.waitForResponse(origin + '/api/v2/ai/review');
  await activate(page.locator('#gen-review-ai-btn'));
  assert.equal((await response).request().postDataJSON().mode, 'trend');
  await page.locator('#review-wrap-box', {hasText: '98456'}).waitFor();
  assert.doesNotMatch(await page.locator('#review-ai-facts').innerText(), /98456/);
  evidence.posts = posted;
}

async function main() {
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
  console.log('启动本机浏览器', view, phase);
  const browser = await chromium.launch({executablePath: process.env.GUANSHI_AUDIT_CHROME, headless: true, timeout: 20000});
  try {
    const context = await browser.newContext({viewport, isMobile: touch, hasTouch: touch, reducedMotion: 'reduce'});
    await context.route('**/*', route => {
      if (new URL(route.request().url()).origin === origin) return route.continue();
      evidence.errors.push('非回环页面请求');
      return route.abort();
    });
    const delivery = ['delivery', 'subscriptions'].includes(phase);
    const login = await context.request.post(origin + '/api/auth/login', {
      data: {email: delivery ? 'two@example.com' : 'one@example.com', password: process.env.UI_TEST_PASSWORD}, maxRedirects: 0,
    });
    assert.equal(login.status(), 200);
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    page.on('pageerror', e => evidence.errors.push(e.message));
    page.on('console', msg => {
      if (msg.type() !== 'error') return;
      if (['unavailable', 'partial'].includes(phase) && msg.location().url === origin + '/api/v2/candidates/freeze' && msg.text().includes('503')) {
        evidence.expectedServiceFailure = msg.text();
      } else evidence.errors.push(msg.text());
    });
    if (['pending', 'recovered'].includes(phase)) await checkPlan(page);
    else if (['outage', 'fresh', 'close'].includes(phase)) await checkPatrol(page);
    else if (delivery) await checkDelivery(page);
    else if (['signals', 'opens'].includes(phase)) await checkQuant(page);
    else if (phase.startsWith('ai-')) await checkAi(page);
    else await checkRisk(page);
    assert.deepEqual(evidence.errors, []);
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(output, `${view}-${phase}.json`), JSON.stringify(evidence, null, 2));
    console.log(evidence);
  }
}
main().catch(e => { console.error(e); process.exitCode = 1; });
