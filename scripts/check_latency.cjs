'use strict';

// 由 check_ui.py 提供临时账户。把回包停在明确的边界，避免用机器跑分判断竞态。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, out] = process.argv.slice(2);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const mobile = view === 'mobile';
const file = suffix => path.join(out, view + '-' + suffix);
const errors = [], samples = [], requests = [];

async function run(browser) {
  const ctx = await browser.newContext({
    viewport:mobile ? {width:390,height:844} : {width:1440,height:900},
    isMobile:mobile, hasTouch:mobile, reducedMotion:'reduce'
  });
  const auth = await ctx.request.post(origin + '/api/auth/login', {
    data:{email:'one@example.com', password:process.env.UI_TEST_PASSWORD}
  });
  assert.equal(auth.status(), 200);
  const page = await ctx.newPage();
  page.setDefaultTimeout(8000);
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  const find = sel => page.locator(sel);
  const click = loc => mobile ? loc.tap() : loc.click();
  const frames = () => page.evaluate(() => new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const nav = name => click(find('a[data-route="' + name + '"]'));
  const pick = code => find('#watch-rail-list [data-pick-code="' + code + '"]');
  const ready = async code => {
    await page.waitForFunction(target => document.querySelector('#screen[aria-busy=false] #kline-stage canvas')
      && document.querySelector('.stock-code-sub')?.textContent.trim() === target, code);
    await frames();
  };
  let pause, ranking, alternateName;
  function hold(pathname, code) {
    const waiting = Promise.withResolvers();
    pause = {pathname, code, waiting};
    return () => { pause = null; waiting.resolve(); };
  }
  await page.route('**/*', async flow => {
    const req = flow.request(), url = new URL(req.url());
    if (url.origin !== origin || req.method() !== 'GET') {
      errors.push(req.method() + ' ' + url.pathname);
      return flow.abort();
    }
    const code = url.searchParams.get('code');
    if (url.pathname.startsWith('/api/')) requests.push([url.pathname, code]);
    if (pause && url.pathname === pause.pathname && code === pause.code) await pause.waiting.promise;
    if (alternateName && url.pathname === '/api/v2/bootstrap') {
      const boot = await (await flow.fetch()).json();
      boot.stock.detail.name = alternateName;
      return flow.fulfill({json:boot});
    }
    if (url.pathname === '/api/v2/screener') {
      if (!ranking) {
        ranking = await (await flow.fetch()).json();
        const original = ranking.rows.slice();
        assert.ok(original.length > 0);
        for (let i = original.length; i < 120; i++) {
          ranking.rows.push({...original[i % original.length], code:'sh.'+(603000+i), name:'样本'+i});
        }
        ranking.total_count = ranking.matched_count = ranking.rows.length;
      }
      return flow.fulfill({json:ranking});
    }
    return flow.continue();
  });
  async function geometry(label) {
    const sample = await page.evaluate(() => {
      const box = s => document.querySelector(s).getBoundingClientRect();
      const h = box('.stock-code-sub'), k = box('#kline-stage canvas');
      const chart = document.querySelector('#kline-stage canvas');
      const drawn = chart.width > 0 && chart.height > 0
        && chart.width === Math.round(chart.parentElement.clientWidth * devicePixelRatio)
        && chart.height === Math.round(chart.parentElement.clientHeight * devicePixelRatio)
        && !!document.querySelector('#chart-hud').textContent.trim();
      const nav = box('a[data-route="watch"]');
      const bottom = nav.top > innerHeight / 2 ? nav.top : innerHeight;
      const hit = document.elementFromPoint(h.left + h.width / 2, h.top + h.height / 2);
      return {drawn,headerVisible:!!hit?.closest('.stock-code-sub'), chartTop:k.top,
        chartVisible:Math.max(0, Math.min(k.bottom,bottom)-Math.max(k.top,0)),
        overflow:document.documentElement.scrollWidth-innerWidth};
    });
    samples.push({label,...sample});
    await page.screenshot({path:file(label+'.png'), animations:'disabled'});
    assert.equal(sample.overflow,0);
    assert.ok(sample.drawn, JSON.stringify(sample));
    if (mobile) {
      assert.ok(sample.headerVisible, JSON.stringify(sample));
      assert.ok(sample.chartVisible >= 90, JSON.stringify(sample));
    }
  }
  // 在首次加载和重新进榜时，记录实际首批数量，避免把一口气铺完 120 行当成分帧。
  await page.addInitScript(() => {
    window.batches = [];
    const seen = new WeakSet();
    new MutationObserver(() => {
      const table = document.getElementById('screener-tbody');
      if (table?.rows.length && !seen.has(table)) {
        seen.add(table);
        const batch = {mounted:table.rows.length};
        window.batches.push(batch);
        // 观察表格挂载后的第一次绘制机会，防止补榜又挤进首帧。
        requestAnimationFrame(() => {
          if (table.isConnected) batch.firstFrame = table.rows.length;
        });
      }
    }).observe(document, {childList:true,subtree:true});
  });
  await page.goto(origin+'/live.html#screener');
  const row = find('.gs-candidate td:nth-child(2) a[href^="#watch?code="]').first();
  const first = new URLSearchParams((await row.getAttribute('href')).split('?')[1]).get('code');
  assert.ok(first);
  let release = hold('/api/v2/bootstrap',first);
  const bundle = page.waitForRequest(req => new URL(req.url()).pathname === '/api/v2/bootstrap');
  await click(row);
  await bundle;
  // 超过预取延迟，触控产生的兼容鼠标事件不能为同一个组合请求再取一次个股。
  await page.waitForFunction(start => performance.now()-start > 220, await page.evaluate(() => performance.now()));
  release();
  await ready(first);
  await find('#watch-actions .daily-next').waitFor();
  await frames();
  await geometry('from-list');
  assert.equal(requests.filter(([p,c])=>p==='/api/v2/stock' && c===first).length, 0);
  const [slow,fast] = (await find('#watch-rail-list [data-pick-code]').evaluateAll(
    els=>els.map(e=>e.dataset.pickCode))).filter(c=>c!==first);
  assert.ok(slow && fast);
  const releaseHot = hold('/api/v2/screener',null);
  const hot = page.waitForRequest(req=>new URL(req.url()).searchParams.get('pool') === 'active');
  await click(find('[data-rail="hot"]'));
  await hot;
  await click(find('[data-rail="watch"]'));
  await pick(slow).waitFor();
  releaseHot();
  await frames();
  await pick(slow).waitFor();
  if (mobile) await click(find('#mob-focus-rail-btn'));
  else {
    await click(find('#watch-layout'));
    await find('#qo-submit').waitFor();
  }
  await find('#quick-order-form').evaluate(form => { window.previousOrder = form; });
  await find('#workspace-tools [data-lesson="watch"]').evaluate(el=>{ window.watchLesson = el; });
  release = hold('/api/v2/stock',slow);
  const delayed = page.waitForRequest(req => new URL(req.url()).searchParams.get('code') === slow);
  await click(pick(slow));
  await delayed;
  await find('#screen[aria-busy=true]').waitFor();
  await frames();
  const pending = await page.evaluate(() => {
    const unsafe = ['#jump-plan-btn','#open-palert-btn','#quick-order-form button[type=submit]']
      .filter(sel=>{
        const el = document.querySelector(sel);
        return el && !el.closest('[inert]') && !el.disabled && el.checkVisibility();
      });
    return {unsafe, text:document.querySelector('#screen').innerText,
      staleVisible: document.querySelector('.stock-code-sub').checkVisibility({visibilityProperty:true})};
  });
  assert.deepEqual(pending.unsafe, []);
  assert.equal(pending.staleVisible, false);
  assert.ok(pending.text.includes(slow) || pending.text.includes(slow.slice(-6)));
  await find('#watch-switch-status').filter({hasText:'响应较慢'}).waitFor();
  assert.equal(requests.filter(([p,c])=>p==='/api/v2/stock' && c===slow).length,1);
  // 已排队的旧表单事件也必须失效。拦截器禁止任何真实订单请求。
  await page.evaluate(() => window.previousOrder.dispatchEvent(new Event('submit', {cancelable:true})));
  await frames();
  assert.deepEqual(errors,[]);
  // 让较慢的请求最后返回，不能覆盖第二次选择或跳回旧图表。
  const late = page.waitForResponse(r => new URL(r.url()).searchParams.get('code') === slow);
  await pick(fast).evaluate(btn=>{
    window.chosenButton = btn;
    window.oldRail = btn.closest('#watch-rail-list');
    window.oldActions = document.querySelector('#watch-actions');
  });
  if (mobile) await click(pick(fast));
  else await pick(fast).press('Enter');
  await ready(fast);
  release();
  await (await late).finished();
  await frames();
  assert.equal(await find('.stock-code-sub').innerText(),fast);
  assert.deepEqual(await page.evaluate(()=>({
    reused:oldRail.isConnected && oldActions.isConnected && chosenButton.isConnected,
    current:chosenButton.getAttribute('aria-current'),
    busy:document.querySelectorAll('#watch-switch-status,.rail-item.switching,.right-stack[inert]').length
  })),{reused:true,current:'true',busy:0});
  if (!mobile) assert.ok(await page.evaluate(()=>document.activeElement === chosenButton));
  await geometry('fast-switch');
  if (mobile) await click(find('#mob-focus-rail-btn'));
  await click(pick(first));
  await ready(first);
  await geometry('cached');
  assert.ok(await page.evaluate(()=>window.watchLesson.isConnected),
    '同一看盘页连续切股不应拆掉教学栏');
  // 视口改变后，缓存切股也必须用当前舞台尺寸绘制。
  const viewport = page.viewportSize();
  await page.setViewportSize({...viewport, width:mobile ? 360 : 1200});
  await frames();
  await geometry('resized');
  if (mobile) await click(find('#mob-focus-rail-btn'));
  await click(pick(fast));
  await ready(fast);
  await geometry('resized-switch');
  await page.setViewportSize(viewport);
  await frames();
  // 模拟离开页面 7 秒后返回，先看缓存，再放行完全相同的响应或一份变化的榜单。
  for (const changed of [false,true]) {
    await nav('review');
    await find('#wrap-section').waitFor();
    await page.evaluate(() => {
      const before = Date.now;
      Date.now = () => before() + 7000;
    });
    if (changed) {
      ranking.rows[0].name = '新报价<观察>';
      ranking.rows.at(-1).name = '末行新报价';
    }
    const resume = hold('/api/v2/screener',null);
    const fresh = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v2/screener');
    await nav('screener');
    await row.waitFor();
    await row.evaluate(el => {
      window.cachedLink = el;
      window.otherRow = document.querySelectorAll('tr.gs-candidate')[1];
    });
    if (mobile && changed) await click(find('.gs-expand').first());
    assert.notEqual(await row.innerText(), '新报价<观察>');
    resume();
    await (await fresh).finished();
    await frames();
    if (changed) {
      await row.filter({hasText:'新报价<观察>'}).waitFor();
      assert.ok(await page.evaluate(() => window.otherRow?.isConnected), '未变行必须保留');
      if (mobile) assert.equal(await find('.gs-expand').first().getAttribute('aria-expanded'),'true');
    } else {
      assert.ok(await row.evaluate(el => window.cachedLink === el), '无变化不重建选股榜');
    }
    await page.waitForFunction(() => document.querySelectorAll('tr.gs-candidate').length === 120);
    const codes = await find('#screener-tbody [data-pk-toggle]').evaluateAll(
      els => els.map(e=>e.dataset.pkToggle));
    assert.deepEqual(codes,ranking.rows.map(r=>r.code));
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
    if (changed) {
      const end = find('tr.gs-candidate').last();
      await end.scrollIntoViewIfNeeded();
      await frames();
      assert.equal(await end.locator('td:nth-child(2) a').innerText(),'末行新报价');
      const toggle = end.locator('[data-pk-toggle]');
      await click(toggle);
      assert.match(await find('#sc-pk-chips').innerText(),/末行新报价/);
      await click(toggle);
      if (mobile) {
        await click(end.locator('.gs-expand'));
        assert.equal(await end.locator('.gs-expand').getAttribute('aria-expanded'),'true');
      }
    }
  }
  const batches = await page.evaluate(()=>window.batches);
  const head = mobile ? 6 : 10;
  assert.ok(batches.length >= 3 && batches.every(b=>b.mounted===head), JSON.stringify(batches));
  assert.ok(batches.filter(b=>b.firstFrame!==undefined).length>=2, JSON.stringify(batches));
  for (const batch of batches) {
    if (batch.firstFrame!==undefined) assert.equal(batch.firstFrame, head, JSON.stringify(batches));
  }
  // 首次刷新有变化必须可见。第二次刷新前输入委托，迟到数据不能清空草稿或抢走焦点。
  for (const editing of [false, true]) {
    alternateName = editing ? '等待确认' : '报价已刷新';
    const resume = hold('/api/v2/bootstrap', first);
    const updated = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v2/bootstrap');
    await click(row);
    await ready(first);
    const qty = find('#qo-qty');
    if (editing) {
      if (!await qty.isVisible()) await click(find('#watch-layout'));
      await qty.fill('800');
      await qty.blur();
    }
    resume();
    await (await updated).finished();
    await frames();
    const title = find('.stock-id-group h1 span').first();
    if (editing) {
      assert.equal(await qty.inputValue(), '800');
      assert.equal(await title.innerText(), '报价已刷新');
    } else {
      await title.filter({hasText:'报价已刷新'}).waitFor();
      await nav('screener');
      await row.waitFor();
      await page.evaluate(() => {
        const before = Date.now;
        Date.now = () => before() + 7000;
      });
    }
  }
  // 本地诊断只显示粗粒度计时，不能泄漏证券、账户及查询参数。
  await page.evaluate(()=>{ location.hash='settings'; });
  const timings = find('#request-timings');
  await click(timings.locator('summary'));
  const items = await timings.locator('li').allInnerTexts();
  assert.ok(items.length > 0 && items.length <= 6);
  for (const item of items) {
    assert.match(item,/^(看盘|个股|选股|复盘) · 请求 \d+ 毫秒 · 服务端已计时 \d+ 毫秒\s+排队 \d+ \/ 数据库连接 \d+ \/ 鉴权 \d+ \/ 业务 \d+ \/ 编码 \d+$/);
  }
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
  assert.deepEqual(errors,[]);
}

(async()=>{
  const browser = await chromium.launch({executablePath:process.env.GUANSHI_AUDIT_CHROME, headless:true});
  try { await run(browser); }
  finally {
    fs.writeFileSync(file('latency.json'),JSON.stringify({samples,requests,errors},null,2));
    await browser.close();
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
