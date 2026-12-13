'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, output] = process.argv.slice(2);
const touch = view === 'mobile';
const viewport = touch ? {width: 390, height: 844} : {width: 1440, height: 900};
const result = {view, viewport, screens: [], errors: [], writes: []};
const base = origin + '/live.html';
const password = process.env.UI_TEST_PASSWORD;
const email = 'new@example.com';
const endpoint = origin + '/api/auth/onboarding';

async function pageFor(browser, login) {
  const context = await browser.newContext({viewport, isMobile: touch, hasTouch: touch, reducedMotion: 'reduce'});
  await context.route('**/*', route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== origin) {
      result.errors.push('非回环请求');
      return route.abort();
    }
    if (req.method() !== 'GET') {
      result.writes.push(url.pathname);
      if (!['/api/auth/register','/api/auth/onboarding','/api/v2/plans','/api/v2/price-alerts'].includes(url.pathname)) {
        result.errors.push('意外写入 ' + url.pathname);
        return route.abort();
      }
    }
    return route.continue();
  });
  if (login) {
    const r = await context.request.post(origin + '/api/auth/login', {data:{email: login, password}, maxRedirects:0});
    assert.equal(r.status(), 200);
  }
  const page = await context.newPage();
  page.setDefaultTimeout(9000);
  page.on('pageerror', e => result.errors.push(e.message));
  return page;
}

async function run() {
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({executablePath: process.env.GUANSHI_AUDIT_CHROME, headless:true, timeout:20000});
  let page;
  const at = selector => page.locator(selector);
  const click = selector => touch ? at(selector).tap() : at(selector).press('Enter');
  const strip = '#onboard-strip';
  const action = key => strip + ' [data-start="' + key + '"]';
  const goal = key => '[data-goal="' + key + '"]';
  const saved = async selector => {
    const res = page.waitForResponse(endpoint);
    await click(selector);
    assert.equal((await res).status(), 200);
  };
  const shot = async label => {
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), label);
    const name = view + '-' + label + '.png';
    await page.screenshot({path:path.join(output,name)});
    result.screens.push(name);
  };
  try {
    page = await pageFor(browser);
    await page.goto(origin + '/auth.html?mode=register');
    for (const [id, value] of Object.entries({name:'新成员', email, password, 'password-confirm':password, invite:process.env.UI_TEST_INVITE})) {
      await at('#reg-' + id).fill(value);
    }
    await click('#reg-submit');
    await at('#onboard-modal').waitFor();
    assert.equal(await at('[data-goal]').count(), 4);
    await shot('welcome');
    if (!touch) {
      await page.keyboard.press('Shift+Tab');
      assert.ok(await at('#start-close').evaluate(el => el === document.activeElement));
      await page.keyboard.press('Shift+Tab');
      assert.ok(await at('#start-skip').evaluate(el => el === document.activeElement));
    }
    await saved(goal('discover'));
    await at(action('screener')).waitFor();
    assert.equal(await at('#watch-rail-list .start-seed').count(), 5);
    await shot('choose-stock');
    await click(action('screener'));
    await at('[data-tip="screener"]').waitFor();
    const answer = await (await page.context().request.get(origin+'/api/auth/session')).json();
    assert.deepEqual(answer.onboarding, {goal:'discover', hidden:false});
    await shot('screener');
    if(touch){
      const initialRow = '#screener-tbody tr:first-child';
      for (const width of [320,390]){
        await page.setViewportSize({width,height:844});
        await at(initialRow).scrollIntoViewIfNeeded();
        assert.ok(await page.evaluate(()=>document.querySelector('#global-search').getBoundingClientRect().right <= innerWidth));
        assert.ok(await at(initialRow).evaluate(el=>el.scrollWidth<=el.clientWidth));
        assert.ok(await at('.v2-nav').evaluate(el=>el.getBoundingClientRect().bottom<=innerHeight));
      }
      await click(initialRow+' .gs-expand');
      await at(initialRow+' td:nth-child(5)').waitFor();
      await shot('expanded');
      await click(initialRow+' .gs-expand');
      await at(initialRow+' td:nth-child(5)').waitFor({state:'hidden'});
      const sort = at('.gs-mobile-sort select');
      await sort.selectOption('price');
      await at('[data-sort-key="price"][aria-pressed="true"]').waitFor({state:'attached'});
      await click('.gs-mobile-sort button');
      await at('.gs-mobile-sort button').filter({hasText:'升序'}).waitFor();
      await sort.selectOption('total_score');
      await at('[data-sort-key="total_score"][aria-pressed="true"]').waitFor({state:'attached'});
    }
    await saved('[data-mute="screener"]');
    const first = '#screener-tbody a[href="#watch?code=sh.600519"]';
    const chosen = page.waitForResponse(endpoint);
    if (touch) await at(first).first().tap();
    else await at(first).first().press('Enter');
    assert.equal((await chosen).status(), 200);
    await at(action('analysis')).waitFor();
    await saved(action('analysis'));
    await at('#score-reading[open]').waitFor();
    assert.equal(await at(strip).getAttribute('data-name'),'贵州茅台');
    await shot('score');
    await click('#score-reading [data-start="alert"]');
    await at('#pa-submit-btn').waitFor();
    await shot('alert');
    await click('#price-alert-close');
    assert.equal(await at(action('alert')).count(), 1);
    await page.context().close();

    // 新的浏览器上下文只有账号相同，不能依靠本地缓存完成恢复。
    page = await pageFor(browser, email);
    await page.goto(base);
    await at(action('pick')).waitFor();
    assert.equal(await at(strip).getAttribute('data-name'),'寒武纪');
    assert.equal(await at(action('alert')).count(),0,'不能默认给另一只股票设提醒');
    assert.deepEqual((await (await page.context().request.get(origin+'/api/auth/session')).json()).onboarding.done,['analysis','pick']);
    await shot('restored');
    await click(action('pick'));
    await click(action('analysis'));
    await at(action('alert')).waitFor();
    await click(action('choose'));
    await saved(goal('risk'));
    await click(action('alert'));
    await click('[data-pa-preset^="pct_up:"]');
    await saved('#pa-submit-btn');
    await click('#price-alert-close');
    await at(action('inbox')).waitFor();
    await shot('alert-done');
    await click(action('choose'));
    await saved(goal('plan'));
    await click(action('plan'));
    await at('#qp-submit').waitFor();
    await shot('plan');
    await saved('#qp-submit');
    await at(action('review')).waitFor();
    await shot('plan-done');
    await page.reload();
    await at('#toggle-watch-btn').waitFor();
    assert.equal(await at(strip).isVisible(), false);
    await click('#theme-toggle');
    await click('#guide-toggle');
    await shot('help');
    await click('#guide-reset-strip');
    await shot('change-goal');
    await saved(goal('simulate'));
    await click(action('answer-0'));
    assert.match(await at('.start-feedback').innerText(), /再试/);
    await shot('practice');
    for (const option of [1,0,1]) await saved(action('answer-'+option));
    await at(action('trade')).waitFor();
    await shot('practice-done');
    const posts = result.writes.length;
    await click(action('again'));
    for (const option of [1,0,1]) await click(action('answer-'+option));
    await at(action('trade')).waitFor();
    assert.equal(result.writes.length, posts);
    await click(action('trade'));
    await at('[data-tip="trade"]').waitFor();
    await click('[data-start="manual"]');
    await at('#guide-manual[open]').waitFor();
    await shot('fees');
    // 浏览器前进、后退也会切换路由，此时旧弹窗不能继续遮挡新页面。
    await page.goto(base+'#watch');
    await at('#toggle-watch-btn').waitFor();
    assert.equal(await at('#guide-modal').isVisible(), false);
    assert.equal(await page.evaluate(() => document.body.style.overflow), '');
    await click('#guide-toggle');
    await click('#guide-reset-strip');
    await saved(goal('simulate'));
    await saved(action('hide'));
    await page.goto(base+'#screener');
    await at('#screener-tbody').waitFor();
    await at('.lesson-handle').waitFor();
    assert.ok(await at('[data-tip="screener"]').isHidden());
    assert.ok(await at('.lesson-replay').isVisible());
    await page.goto(base+'#watch');
    await at('#toggle-watch-btn').waitFor();
    assert.equal(await at(strip).isVisible(),false);
    await page.context().close();

    page = await pageFor(browser,'one@example.com');
    await page.goto(base);
    await at('#toggle-watch-btn').waitFor();
    assert.ok(await at(strip).isVisible());
    assert.equal(await at(strip+' [data-tour]').count(),3);
    assert.equal(await at('#onboard-modal').isVisible(),false);
    await click('#guide-toggle');
    await click('#guide-reset-strip');
    await page.keyboard.press('Escape');
    assert.equal(await at('#onboard-modal').isVisible(),false);
    await click('#guide-toggle');
    await click('#guide-reset-strip');
    await saved('#start-skip');
    await page.reload();
    await at('#toggle-watch-btn').waitFor();
    assert.equal(await at(strip).isVisible(),false);
    await shot('skipped');
    await click('#guide-toggle');
    await click('#guide-reset-strip');
    await page.route(endpoint, route => route.abort(), {times:1});
    await click(goal('risk'));
    await at('#onboard-error').waitFor();
    await shot('retry');
    await saved('#onboard-error button');
    await at('#onboard-error').waitFor({state:'hidden'});
    await click(action('search'));
    assert.ok(await at('#global-search').evaluate(el => el === document.activeElement));
    await page.goto(base + '#personal');
    await click('[data-start="receipt"]');
    await at('#guide-receipt[open]').waitFor();
    await shot('receipt');
    await page.goBack();
    await at(action('search')).waitFor();
    assert.equal(await at('#guide-modal').isVisible(), false);
    await saved(action('pick'));
    await at(action('analysis')).waitFor();
    await click('#open-bt-btn');
    await at('#bt-modal').waitFor();
    await page.keyboard.press('Escape');
    assert.equal(await at(action('analysis')).isVisible(), true);
    await page.context().close();

    // 旧偏好只有 dismissed。临时展开再收起本页说明，不能重新打开首页分流。
    page = await pageFor(browser,'two@example.com');
    await page.goto(base);
    await at('.lesson-handle[aria-expanded=false]').waitFor();
    assert.equal(await at(strip).isVisible(),false);
    await click('.lesson-handle');
    await saved('[data-mute=watch]');
    await page.waitForLoadState('networkidle');
    assert.equal(await at(strip).isVisible(),false,'保存单页偏好后意外重开引导');
    await page.reload();
    await at('.lesson-handle[aria-expanded=false]').waitFor();
    assert.equal(await at(strip).isVisible(),false);
    await click('#guide-toggle');
    await click('#guide-reset-strip');
    await saved(goal('risk'));
    await at(action('search')).waitFor();
    assert.deepEqual(result.errors, []);
    assert.equal(result.writes.filter(p => p === '/api/v2/plans').length, 1);
    assert.equal(result.writes.filter(p => p === '/api/v2/price-alerts').length, 1);
    result.complete = true;
  } catch (error) {
    if (page && !page.isClosed() && page.url().startsWith(base)) {
      await page.screenshot({path:path.join(output,view+'-failed.png')});
    }
    throw error;
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(output,view+'.json'), JSON.stringify(result,null,2));
    console.log(view,result.screens,result.errors);
  }
}
run().catch(e => { console.error(e); process.exitCode = 1; });
