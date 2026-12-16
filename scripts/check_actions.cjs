'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, dir, phase, id] = process.argv.slice(2);
const mobile = view === 'mobile';
const viewport = mobile ? {width: 390, height: 844} : {width: 1440, height: 900};
const evidence = {view, viewport, phase, captures: [], requests: [], errors: [], injectedErrors: [], decisions: []};
const activate = item => mobile ? item.tap() : item.press('Enter');

async function capture(page, label) {
  const file = `${view}-${label}.png`;
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `水平溢出：${label}`);
  await page.screenshot({path: path.join(dir, file)});
  evidence.captures.push(file);
}

async function login(context, who = 'one') {
  const response = await context.request.post(origin + '/api/auth/login', {
    data: {email: who + '@example.com', password: process.env.UI_TEST_PASSWORD}, maxRedirects: 0,
  });
  assert.equal(response.status(), 200);
}

function assertReadOnly(requests) {
  const bad = requests.filter(r => !['GET /api/auth/session', 'GET /api/v2/actions'].includes(r));
  assert.deepEqual(bad, [], '直达行动卡、返回和复制不能预加载行情、模拟账户或隐式写入');
}

async function checkEntry(page) {
  await page.goto(origin + '/live.html#actions');
  await page.locator('#screen[aria-busy=false]').waitFor();
  assertReadOnly(evidence.requests);
  assert.equal(await page.locator('#action-center').count(), 1);
  assert.doesNotMatch(await page.locator('#action-center').innerText(), /最近成功/);
  await activate(page.locator('.ac-meta summary'));
  const copy = await page.locator('#action-center').innerText();
  assert.match(copy, /最近成功/);
  assert.match(copy, /下次/);
  await capture(page, 'empty');
}

async function checkFlow(page, context) {
  const home = origin + '/live.html';
  const url = home + '#actions?id=' + encodeURIComponent(id);
  const data = page.locator('#action-center');
  const detail = page.locator('#action-center [data-detail]');
  const preview = page.locator('#watch-actions');
  const card = preview.locator(`[data-event="${id}"]`);
  await page.goto(home + '#watch');
  await card.waitFor();
  assert.equal(await preview.locator('[data-event]').count(), 3);
  assert.match(await preview.innerText(), /另有 \d+ 条/);
  await capture(page, 'home');
  // 记录浏览器写剪贴板边界上的值，避免触碰测试机的系统剪贴板。
  await page.evaluate(() => {
    window.copiedCodes = [];
    Object.defineProperty(navigator, 'clipboard', {value: {async writeText(s) { window.copiedCodes.push(s); }}});
  });
  let n = evidence.requests.length;
  await activate(card.locator('[data-copy-code]'));
  evidence.clipboardStub = await page.evaluate(() => window.copiedCodes);
  assert.deepEqual(evidence.clipboardStub, ['600519']);
  await activate(card.locator('[data-open]'));
  await detail.waitFor();
  assert.equal(page.url(), url);
  assert.match(await detail.innerText(), /1561/);
  assert.match(await detail.innerText(), /10:00:50/);
  assert.match(await detail.innerText(), /10:01:00/);
  await capture(page, 'direct');
  await page.reload();
  await detail.waitFor();
  assertReadOnly(evidence.requests.slice(n));
  evidence.entryClicks = 1;
  assert.equal(await detail.locator('[data-decision="read"]').count(), 1);
  for (const [choice, reason] of [['read'], ['keep'], ['later'], ['skip', '没有时间处理'], ['pending_reconcile']]) {
    const request = page.waitForResponse(origin + '/api/v2/actions/decision');
    if (reason) await page.locator('#ac-reason').fill(reason);
    if (choice === 'later') await page.locator('#ac-remind').fill('2026-12-09T14:00');
    await activate(detail.locator(`[data-decision="${choice}"]`));
    const response = await request;
    assert.equal(response.status(), 200, choice);
    await detail.locator(`[data-current="${choice}"]`).waitFor();
    evidence.decisions.push(choice);
  }
  await capture(page, 'pending-reconcile');
  await activate(data.locator('[data-action-list]'));
  await data.locator('[data-event]').first().waitFor();
  await activate(data.locator('[data-expand]'));
  assert.ok(await data.locator('[data-event]').count() > 3);
  await page.locator('#ac-filter').selectOption('price');
  assert.equal(await data.locator('[data-event]').count(), 1);
  assert.match(await page.locator('#ac-count').innerText(),/本次筛选 1 条/);
  await page.locator('#ac-state').selectOption('expired');
  assert.match(await page.locator('#ac-count').innerText(),/本次筛选 0 条/);
  await activate(page.getByRole('button',{name:'清除筛选'}));
  assert.equal(await page.locator('#ac-state').inputValue(),'all');
  assert.equal(await page.locator('#ac-filter').inputValue(),'all');
  await activate(page.locator('#ac-preferences summary'));
  await page.locator('#ac-limit').fill('2');
  await page.locator('#ac-mute').fill('000001');
  const preference = page.waitForResponse(origin + '/api/v2/actions/settings');
  await activate(page.locator('#ac-settings button[type=submit]'));
  assert.equal((await preference).status(), 200);
  await page.locator('#ac-settings #ac-limit[value="2"]').waitFor({state: 'attached'});
  if (!await page.locator('#ac-limit').isVisible()) await activate(page.locator('#ac-preferences summary'));
  assert.equal(await page.locator('#ac-external').isChecked(), false);
  assert.match(await page.locator('#ac-mute').inputValue(), /000001/);
  await page.locator('#ac-settings').evaluate(el => el.scrollIntoView({block:'center', behavior:'instant'}));
  await capture(page, 'settings');
  await page.evaluate(()=>{ location.hash = '#actions?view=schedule'; });
  const anchor = page.locator('#ac-preferences[open] > summary:focus');
  await anchor.waitFor();
  const pos = await anchor.boundingBox();
  assert.ok(pos.y>=0 && pos.y+pos.height<page.viewportSize().height,JSON.stringify(pos));
  await activate(page.locator('#ac-preferences summary'));
  await page.locator('#ac-day').fill('2026-12-08');
  await data.locator('[data-event]').filter({hasText:'昨晚的摘要'}).waitFor();
  assert.doesNotMatch(await data.innerText(), /1561/);
  await capture(page, 'as-of');
  await page.goto(home + '#actions');
  await data.locator(`[data-event="${id}"]`).waitFor();
  let go, fetched;
  const arrived = new Promise(ok => { fetched = ok; });
  const release = new Promise(ok => { go = ok; });
  await page.route('**/api/v2/actions?as_of=2026-12-08', async route => {
    const response = await route.fetch();
    fetched();
    await release;
    await route.fulfill({response});
  }, {times: 1});
  await page.locator('#ac-day').fill('2026-12-08');
  await arrived;
  await page.goto(url);
  await detail.waitFor();
  const stale = page.waitForResponse(origin + '/api/v2/actions?as_of=2026-12-08');
  go();
  await stale;
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
  assert.match(await detail.innerText(), /1561/);
  await page.route('**/api/v2/actions', route => route.abort(), {times: 1});
  await activate(data.locator('[data-action-list]'));
  await page.locator('#ac-retry').waitFor();
  await capture(page, 'offline');
  await activate(page.locator('#ac-retry'));
  await data.locator('[data-event]').first().waitFor();
  await activate(page.locator('#alerts-center-btn'));
  await page.locator('#pa-actions').waitFor();
  await activate(page.locator('#pa-actions'));
  assert.equal(await page.locator('#price-alert-modal').isVisible(), false);
  await page.goto(home + '#review');
  const notify = page.locator('#pf-notify');
  await notify.waitFor();
  assert.equal(await notify.isChecked(), false);
  await page.locator('#pf-code').fill('600519');
  await page.locator('#pf-dir').selectOption('buy_breakout');
  await page.locator('#pf-trig').fill('1560');
  await page.locator('#pf-qty').fill('100');
  await page.locator('#pf-stop').fill('');
  await notify.check();
  await capture(page, 'plan');
  const saved = page.waitForResponse(origin + '/api/v2/plans');
  await activate(page.locator('#plan-form button[type=submit]'));
  assert.equal((await saved).status(), 200);
  for (const action of ['pause','resume','reprice','cancel']) {
    const panel = page.locator('[data-rule-id]').first();
    await activate(panel.locator('summary'));
    const button = panel.locator(`[data-rule-action="${action}"]`);
    await button.waitFor();
    if (action === 'reprice') await page.locator('[data-rule-price]').first().fill('1555');
    const changed = page.waitForResponse(origin + '/api/v2/plans/rule');
    await activate(button);
    assert.equal((await changed).status(), 200, action);
    await page.locator('#screen[aria-busy=false]').waitFor();
  }
  await page.locator('[data-rule-status=cancelled]').waitFor();
  await page.locator('[data-rule-status=cancelled]').evaluate(el => el.scrollIntoView({block:'center', inline:'center', behavior:'instant'}));
  await capture(page, 'cancelled');
  assert.ok(!evidence.requests.some(r => /\/orders|\/plans\/order|\/ai\//.test(r)));
  await context.clearCookies();
  const unauthorized = page.waitForResponse(r => r.url().startsWith(origin + '/api/v2/actions?id=') && r.status() === 401);
  await page.goto(url);
  assert.equal((await unauthorized).status(), 401);
  evidence.expiredSession = true;
  await page.locator('#login-email').fill('one@example.com');
  await page.locator('#login-password').fill(process.env.UI_TEST_PASSWORD);
  await activate(page.locator('#login-submit'));
  await detail.waitFor();
  assert.equal(page.url(), url);
  assert.match(await detail.innerText(), /1561/);
  n = evidence.requests.length;
  await page.goto(home + '#actions');
  await data.locator('[data-event]').first().waitFor();
  let finish, begin;
  const pending = new Promise(ok => { begin = ok; });
  const complete = new Promise(ok => { finish = ok; });
  await page.route('**/api/v2/actions?id=*', async route => {
    const response = await route.fetch();
    begin();
    await complete;
    await route.fulfill({response});
  }, {times: 1});
  await page.goto(url);
  await pending;
  await login(context, 'two');
  finish();
  await page.locator('#ac-denied').waitFor();
  assert.doesNotMatch(await page.locator('#screen').innerText(), /1561|触及观察价/);
  assertReadOnly(evidence.requests.slice(n));
  await capture(page, 'denied');
}

async function quickPlan(page) {
  await page.goto(origin + '/live.html#watch?code=sh.600519');
  await activate(page.locator(mobile ? '#mob-focus-plan-btn' : '#jump-plan-btn'));
  await activate(page.locator('[data-qp-dir=watch]'));
  const notify = page.locator('#qp-notify');
  assert.equal(await notify.isChecked(), false);
  await page.locator('#qp-trig').fill('1560');
  await page.locator('#qp-stop').fill('');
  await page.locator('#qp-rationale').fill('只观察次日价格变化');
  await notify.check();
  await capture(page, 'quick-plan');
  const saved = page.waitForResponse(origin + '/api/v2/plans');
  await activate(page.locator('#qp-submit'));
  assert.equal((await saved).status(), 200);
  assert.ok(!evidence.requests.some(r => r.startsWith('POST') && r !== 'POST /api/v2/plans'));
}

async function checkHit(page) {
  await page.goto(origin + '/live.html#actions?id=' + id);
  const detail = page.locator('[data-detail]');
  await detail.waitFor();
  const text = await detail.innerText();
  for (const claim of ['只观察次日价格变化','晨间新增公告','1561','1560','10:00:55','10:01:00']) assert.ok(text.includes(claim), claim);
  await capture(page, 'verified-hit');
  assertReadOnly(evidence.requests);
  await activate(detail.locator('[data-decision=pending_reconcile]'));
  await detail.locator('[data-current=pending_reconcile]').waitFor();
  assert.deepEqual(evidence.requests.filter(r => r.startsWith('POST')), ['POST /api/v2/actions/decision']);
  evidence.decisions.push('pending_reconcile');
}

async function main() {
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({executablePath: process.env.GUANSHI_AUDIT_CHROME, headless:true, timeout:20000});
  try {
    const context = await browser.newContext({viewport, isMobile: mobile, hasTouch: mobile, reducedMotion:'reduce'});
    await context.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    await login(context);
    const page = await context.newPage();
    page.setDefaultTimeout(7500);
    page.on('request', r => {
      const path = new URL(r.url()).pathname;
      if (path.startsWith('/api/')) evidence.requests.push(r.method() + ' ' + path);
    });
    page.on('pageerror', error => evidence.errors.push(error.message));
    page.on('console', msg => {
      if (msg.type() !== 'error') return;
      if (msg.location().url.startsWith(origin + '/api/v2/actions') && /ERR_FAILED|404|401/.test(msg.text())) {
        evidence.injectedErrors.push(msg.text());
        return;
      }
      evidence.errors.push(msg.text());
    });
    if (phase === 'entry') await checkEntry(page);
    else if (phase === 'quick') await quickPlan(page);
    else if (phase === 'hit') await checkHit(page);
    else await checkFlow(page, context);
    assert.deepEqual(evidence.errors, []);
    if (phase === 'actions') {
      assert.equal(evidence.injectedErrors.length, 3);
      for (const expected of ['ERR_FAILED', '404', '401']) assert.ok(evidence.injectedErrors.some(text => text.includes(expected)));
    }
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(dir, `${view}-${phase}.json`), JSON.stringify(evidence, null, 2));
    console.log(view, phase, evidence.captures.length, 'screens', evidence.decisions.length, 'decisions');
  }
}
main().catch(err => { console.error(err); process.exitCode = 1; });
