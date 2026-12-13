'use strict';

// scripts/check_ui.py 为每个视口提供独立的临时账户与模拟行情。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, output] = process.argv.slice(2);
const touch = view === 'mobile';
const viewport = touch ? {width: 390, height: 844} : {width: 1440, height: 900};
const endpoint = '/api/v2/account/import';
const trade = origin + '/live.html#trade?tab=manual&code=sh.600519';
const source = '600519 200 1480.00';
const header = '成本价,持仓数量,证券名称,证券代码\n1480.01,200,贵州茅台,600519';
const summary = {view, viewport, checks: [], screenshots: [], errors: []};

async function check(context) {
  await context.route('**/*', route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    summary.errors.push('页面发起非回环请求');
    return route.abort();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on('pageerror', e => summary.errors.push(e.message));
  page.on('console', msg => { if (msg.type() === 'error') summary.errors.push(msg.text()); });
  const requests = [];
  page.on('request', req => {
    if (req.url() === origin + endpoint || req.url() === origin + '/api/v2/account/reset') {
      requests.push(req.postDataJSON());
    }
  });
  const input = page.locator('#imp-raw-text');
  const apply = page.locator('#imp-apply-btn');
  const preview = page.locator('#imp-preview-box');
  const click = selector => touch ? page.locator(selector).tap() : page.locator(selector).click();
  const open = async () => {
    await click('#open-import-pos-btn');
    await page.locator('#choice-real').waitFor();
    assert.ok(await page.locator('#import-pos-modal').isHidden());
    await click('#choice-sim');
  };
  async function login(name) {
    const response = await context.request.post(origin + '/api/auth/login', {
      data: {email: name + '@example.com', password: process.env.UI_TEST_PASSWORD}, maxRedirects: 0,
    });
    assert.equal(response.status(), 200);
    await page.goto('about:blank');
    await page.goto(trade);
    await page.locator('#open-import-pos-btn').waitFor();
    return (await response.json()).csrf_token;
  }
  async function inspect(text) {
    await input.fill(text);
    assert.ok(await apply.isDisabled(), '变更输入后必须重新预览');
    const result = page.waitForResponse(origin + endpoint);
    await click('#imp-preview-btn');
    const response = await result;
    assert.equal(response.status(), 200);
    await page.locator('#imp-preview-btn:enabled').waitFor();
    const data = await response.json();
    assert.equal(data.dry_run, true);
    return data;
  }
  async function screenshot(label) {
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    const name = `${view}-${label}.png`;
    await page.screenshot({path: path.join(output, name)});
    summary.screenshots.push(name);
  }
  async function rejected(csrf, payload) {
    const response = await context.request.post(origin + endpoint, {
      headers: {'X-CSRF-Token': csrf}, data: payload, maxRedirects: 0,
    });
    assert.equal(response.status(), 400);
    assert.match((await response.json()).error, /预览/);
  }

  await login('one');
  await open();
  assert.ok(await apply.isDisabled(), '没有预览不能导入');
  assert.equal(await page.locator('#imp-mode option[value=replace]').count(), 0);
  const first = await inspect(source);
  assert.ok(first.preview_token);
  assert.equal(first.items[0].quantity, 200);
  assert.equal(first.items[0].pnl, 8000);
  assert.match(await preview.innerText(), /8,000\.00/);
  await screenshot('integer');
  await page.locator('#imp-cash').press('Enter');
  await page.locator('#imp-preview-btn:enabled').waitFor();
  assert.ok(requests.every(r => r.dry_run), '输入现金时按回车不能确认导入');
  await page.keyboard.press('Escape');
  assert.ok(await page.locator('#import-pos-modal').isHidden());
  if (!touch) assert.equal(await page.evaluate(() => document.activeElement.id), 'open-import-pos-btn');
  assert.ok(requests.every(r => r.dry_run));
  summary.checks.push('整数成本、键盘取消、焦点、未提交');

  const stale = {mode: 'merge', cash: null, raw_text: source, dry_run: false, preview_token: first.preview_token};
  const other = await login('two');
  await rejected(other, stale);
  const csrf = await login('one');
  summary.checks.push('切换账户拒绝旧预览');
  await open();
  await inspect('证券代码,持仓数量,成本价\n600519,200,\n000777,100,8\n688256,200,600');
  assert.ok(await apply.isDisabled());
  const missing = await preview.innerText();
  assert.match(missing, /待估值/);
  assert.match(missing, /缺.*成本|补.*成本/);
  assert.match(missing, /\b0\.00%/);
  await screenshot('missing');
  const unpriced = preview.locator('li').nth(1);
  assert.match(await unpriced.innerText(), /待估值/);
  assert.doesNotMatch(await unpriced.innerText(), /sz\.000777 sz\.000777/);
  await unpriced.evaluate(el => el.scrollIntoView({block: 'center', behavior: 'instant'}));
  await screenshot('unpriced');
  await inspect(source + '\n600519 100 1520');
  assert.ok(await apply.isDisabled());
  assert.match(await preview.innerText(), /重复/);
  await screenshot('duplicate');
  await inspect(source);
  await page.locator('#imp-cash').fill('500000.01');
  assert.ok(await apply.isDisabled());
  assert.equal(await preview.innerText(), '');
  const reordered = await inspect(header);
  assert.deepEqual(reordered.mapping, {code: 4, quantity: 2, avg_cost: 1});
  assert.equal(reordered.items[0].pnl, 7998);
  assert.match(await preview.innerText(), /500,000\.01/);
  assert.match(await preview.innerText(), /7,998\.00/);
  assert.ok(await apply.isEnabled());
  await screenshot('reordered');
  summary.checks.push('缺价、缺成本、零盈亏、重复、现金变化、改列');
  const confirmation = page.waitForResponse(origin + endpoint);
  await click('#imp-apply-btn');
  assert.equal((await confirmation).status(), 200);
  await page.locator('#import-pos-modal').waitFor({state: 'hidden'});
  assert.equal(requests.filter(r => !r.dry_run).length, 1);
  const saved = requests.at(-1);
  assert.equal(saved.preview_token, reordered.preview_token);
  assert.equal(saved.raw_text, header);
  assert.equal(saved.mode, 'merge');
  await rejected(csrf, saved);
  await rejected(csrf, stale);
  await page.reload();
  await open();
  const after = await inspect(header);
  assert.equal(after.items[0].change, 'overwrite');
  assert.equal(after.cash_before, 500000.01);
  await screenshot('overwrite');
  await click('#import-pos-close');
  summary.checks.push('仅确认一次、重放拒绝、覆盖预览');

  await click('#toggle-reset-box');
  await click('#reset-account-form button[type=submit]');
  await page.locator('#reset-confirm').waitFor();
  assert.match(await page.locator('#reset-account-box').innerText(), /持仓\s*1/);
  assert.ok(requests.at(-1).dry_run);
  await screenshot('reset-preview');
  await click('#reset-cancel');
  assert.equal(requests.filter(r => !r.dry_run).length, 1);
  await click('#reset-account-form button[type=submit]');
  const reset = page.waitForResponse(origin + '/api/v2/account/reset');
  await click('#reset-confirm');
  assert.equal((await reset).status(), 200);
  assert.equal(requests.at(-1).confirm_reset, true);
  await page.locator('#empty-import-pos-btn').waitFor();
  summary.checks.push('手动重置先列损失记录数、取消、二次确认');
  assert.deepEqual(summary.errors, []);
}

async function main() {
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({executablePath: process.env.GUANSHI_AUDIT_CHROME, headless: true});
  try {
    const context = await browser.newContext({viewport, isMobile: touch, hasTouch: touch, reducedMotion: 'reduce'});
    await check(context);
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(output, view + '.json'), JSON.stringify(summary, null, 2));
    console.log(summary);
  }
}
main().catch(e => { console.error(e); process.exitCode = 1; });
