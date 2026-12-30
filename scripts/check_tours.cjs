'use strict';

// 与 scripts/check_ui.py --case tours 一起运行。只允许写入教学偏好，另两项 POST 只读测算。
const assert = require('node:assert/strict');
const {tourGeometry} = require('./tour_checks.cjs');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, out, scenario] = process.argv.slice(2);
assert.match(origin,/^http:\/\/127\.0\.0\.1:\d+$/);
const touch = view === 'mobile';
const viewport = touch ? {width:390, height:844} : {width:1440, height:900};
const result = {view, viewport, pages:[], steps:[], errors:[], posts:[]};
const file = name => path.join(out, view + '-' + name);

async function run(browser) {
  const ctx = await browser.newContext({viewport, isMobile:touch, hasTouch:touch, reducedMotion:'reduce'});
  const login = await ctx.request.post(origin + '/api/auth/login', {
    data:{email:'one@example.com', password:process.env.UI_TEST_PASSWORD}
  });
  assert.equal(login.status(),200);
  const p = await ctx.newPage();
  const activeId = () => p.evaluate(()=>document.activeElement.id || document.activeElement.tagName);
  await ctx.route('**/*', async route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== origin) {
      result.errors.push('非回环请求');
      return route.abort();
    }
    if (req.method() !== 'GET') {
      result.posts.push(url.pathname);
      if (req.method() !== 'POST' || !['/api/auth/onboarding','/api/v2/quant/selection','/api/v2/quant/backtest'].includes(url.pathname)) {
        result.errors.push('意外写入 ' + url.pathname);
        return route.abort();
      }
      if (url.pathname==='/api/v2/quant/backtest' && result.pendingFocus===null) result.pendingFocus = await activeId();
    }
    return route.continue();
  });
  p.setDefaultTimeout(7000);
  p.on('pageerror', e => result.errors.push(e.message));
  p.on('console', m => { if (m.type() === 'error') result.errors.push(m.text()); });
  p.on('response', r => { if (r.status() >= 400) result.errors.push(r.status()+' '+r.url()); });
  const find = selector => p.locator(selector);
  const click = async (selector,n=0) => {
    const item = find(selector).nth(n);
    if (touch) await item.tap();
    else await item.click();
  };
  const snap = name => p.screenshot({path:file(name+'.png'), animations:'disabled'});
  const settle = () => p.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  async function route(hash,lesson,root) {
    await p.goto(origin+'/live.html'+hash,{waitUntil:'domcontentloaded'});
    await find('[data-lesson="'+lesson+'"] .lesson-replay').waitFor();
    await find('#screen[aria-busy=false]').waitFor();
    await settle();
    assert.equal(await find('.v2-nav [data-route]').count(),4);
    assert.deepEqual(await find('[data-route].active[aria-current=page]').evaluateAll(items=>items.map(i=>i.dataset.route)), root ? [root] : [],hash);
    const overflow = await p.evaluate(()=>document.documentElement.scrollWidth-innerWidth);
    result.pages.push({hash,lesson,root,overflow});
    assert.equal(overflow,0,hash);
    if (touch) {
      const clipped = await p.evaluate(()=>[...document.querySelectorAll('#plan-section .v2-table-wrap,#checkup-section .v2-table-wrap,.account-positions,.account-conditions')]
        .filter(node=>node.scrollWidth>node.clientWidth).map(node=>node.className));
      assert.deepEqual(clipped,[],hash);
    }
    const copy = await find('body').innerText();
    assert.doesNotMatch(copy,/未启用排雷|覆盖不全无法冻结|前瞻冻结|历史回填|批次 [0-9a-f]{10}|缺少稳定编号|本组分摊净收益|金额尾差|下次窗口：未排定|初筛|精算/);
    await snap('route-'+result.pages.length);
    if (!['watch','screener','review','quant'].includes(lesson)) {
      await click('.lesson-replay');
      for (let i=1;i<=3;i++) {
        if (i>1) await click('.lesson-coach [data-next]');
        await check(lesson,i);
      }
      await click('.lesson-coach [data-next]');
      await gone();
    }
  }
  async function check(key,i) {
    await find('.lesson-coach[data-lesson="'+key+'"][data-step="'+i+'"]').waitFor();
    await settle();
    const geometry = await p.evaluate(tourGeometry);
    result.steps.push({key,i,...geometry});
    await snap(key+i);
    assert.ok(geometry.inside && geometry.clear && geometry.visible && geometry.aligned && geometry.width === 0,JSON.stringify(result.steps.at(-1)));
  }
  const gone = () => find('.lesson-coach, .lesson-ring, [data-tour-focus]').first().waitFor({state:'detached'});
  const backtests = find('[data-qstrat-bt]');
  async function checkBacktestReturn(action, expected = backtests.first()) {
    await find('#quant-bt-modal').waitFor({state:'hidden'});
    await settle();
    const state = await expected.evaluate(el=>({
      strategy: el.dataset.qstratBt, focused: document.activeElement === el,
      active: document.activeElement.dataset.qstratBt || document.activeElement.tagName
    }));
    (result.backtestReturns ??= []).push({action,...state});
    assert.ok(state.focused, action+' 后焦点应回到 '+state.strategy+'，实际为 '+state.active);
  }
  async function walkthrough(key,count) {
    await click('#guide-toggle');
    await click('#guide-modal [data-tour="'+key+'"]');
    for (let i=1;i<=count;i++) {
      if (i===2) {
        await click('.lesson-coach [data-next]');
        await click('.lesson-coach [data-prev]');
        await find('.lesson-coach[data-step="1"]').waitFor();
      }
      if (i>1) await click('.lesson-coach [data-next]');
      if (key==='quant' && i===3) await find('#qbt-result[data-outcome=ready]').waitFor();
      await check(key,i);
    }
    await click('.lesson-coach [data-next]');
    await gone();
    if (key==='quant') {
      assert.equal(await find('#qbt-launch-btn').isEnabled(),true);
      assert.ok(await find('#quant-bt-close').evaluate(el=>el===document.activeElement));
      await p.keyboard.press('Escape');
      await checkBacktestReturn('完成教学并按 Esc');
      await p.keyboard.press('Enter');
      await find('#qbt-result[data-outcome=ready]').waitFor();
      await click('#quant-bt-close');
      await checkBacktestReturn('按 Enter 重开并点关闭');
    }
    await click('.lesson-replay');
    await find('.lesson-coach').waitFor();
    await p.keyboard.press('Escape');
    await gone();
  }
  try {
    if (scenario === 'ledger') {
      await route('#review','review','review');
      const archive = '#review-evidence';
      const group = archive+' details[data-ledger-snapshot-id="1"]';
      await click(archive+' > summary');
      await click('#scorecard-checks > summary');
      const record=find('#scorecard-checks tbody tr').filter({hasText:'688256'}).first();
      await record.waitFor();
      assert.match(await record.innerText(),/有/);
      await click(group+' > summary');
      const normalized = async item => (await item.innerText()).replaceAll(',','');
      assert.match(await normalized(find(group+' > summary')),/\+¥8149\.22/);
      for (const [id, fee, cash] of [[1,'62.30','-239662.30'],[2,'188.48','+247811.52']]) {
        const link = group+' [data-locate-order="'+id+'"]';
        const row = find(group+' tbody tr').filter({has:find('[data-locate-order="'+id+'"]')}).first();
        const text = await normalized(row);
        assert.ok(text.includes('¥'+fee) && text.includes(cash[0]+'¥'+cash.slice(1)),text);
        if (id===2) assert.deepEqual(await row.locator('.ledger-order-pnl strong').allTextContents(),['+¥8149.22','+¥8149.22']);
        await snap('ledger-'+id);
        await click(link);
        const original = find('#manual-order-row-'+id+'.order-row-highlight');
        await original.waitFor();
        if (!await original.locator('[data-order-cash]').isVisible()) await click('#manual-order-row-'+id+' .trade-disclosure');
        assert.equal(await original.locator('.trade-fee').innerText(),fee+'元');
        assert.equal(await original.locator('[data-order-cash] bdi').innerText(),cash+' 元');
        if (id===2) assert.match(await normalized(original.locator('.trade-realized')),/8149\.22/);
        assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
        await snap('original-'+id);
        await p.goBack();
        await find(link+':focus').first().waitFor();
        assert.ok(await find(archive).evaluate(el=>el.open));
      }
      assert.deepEqual(result.errors,[]);
      assert.deepEqual(result.posts,[]);
      return;
    }
    await route('#watch','watch','watch');
    assert.equal(await find('#onboard-strip [data-tour]:visible').count(),3);
    assert.equal(await find('#screen.watch-simple').count(),1);
    await click('#watch-layout');
    assert.equal(await find('#screen.watch-simple').count(),0);
    await click('#watch-layout');
    await walkthrough('watch',4);
    await click('.lesson-replay');
    for (let i=0;i<3;i++) await click('.lesson-coach [data-next]');
    await click('.lesson-coach [data-alert]');
    await find('#price-alert-modal').waitFor();
    await gone();
    await p.keyboard.press('Escape');
    assert.ok(await find('#open-palert-btn:focus').count(),'关闭提醒后焦点应回到提醒按钮');
    for (const key of ['Control+k','Meta+k']) {
      await click('.lesson-replay');
      await p.keyboard.press(key);
      await find('#quick-dialog[open]').waitFor();
      await gone();
      await p.keyboard.press('Escape');
      await find('#quick-dialog').waitFor({state:'hidden'});
    }
    await walkthrough('screener',3);
    await click('.lesson-replay');
    await click('.lesson-coach [data-next]');
    await click('.lesson-coach [data-next]');
    for (let i=0;i<2;i++) await click('[data-tour-focus][data-pk-toggle]');
    await click('#sc-pk-open[data-tour-focus]');
    await gone();
    await find('#pk-modal').waitFor();
    await p.keyboard.press('Escape');
    await walkthrough('review',3);
    const order = await p.evaluate(()=>[...document.querySelectorAll('#wrap-section,#checkup-section,#plan-section,#review-evidence')].map(el=>el.id));
    assert.deepEqual(order,['wrap-section','checkup-section','plan-section','review-evidence']);
    assert.equal(await find('#review-evidence[open]').count(),0);
    const positions = await p.evaluate(()=>[...document.querySelectorAll('.review-stack > *')].map(el=>el.getBoundingClientRect()));
    for (let i=1;i<positions.length;i++) assert.ok(positions[i-1].bottom <= positions[i].top,'复盘的视觉顺序与阅读顺序不符');
    await click('.lesson-replay');
    await click('.lesson-coach [data-next]');
    const stock = await find('[data-tour-focus][data-fill-plan]').getAttribute('data-fill-plan');
    await click('[data-tour-focus][data-fill-plan]');
    await find('#pf-trig[data-tour-focus]').waitFor();
    assert.equal(await find('#pf-code').inputValue(),stock);
    await click('.lesson-coach [data-skip]');
    await walkthrough('quant',3);
    await click('.lesson-replay');
    await click('.lesson-coach [data-next]');
    await click('[data-tour-focus][data-qstrat-bt]');
    await find('#qbt-launch-btn[data-tour-focus]:enabled').waitFor();
    await p.keyboard.press('Escape');
    await find('#qbt-cash').fill('80');
    assert.equal(await find('#qbt-launch-btn').isDisabled(),true);
    result.pendingFocus = null;
    await click('#qbt-run-btn');
    await find('#qbt-launch-btn:enabled').waitFor();
    await gone();
    result.readyFocus = await activeId();
    assert.deepEqual([result.pendingFocus,result.readyFocus],['qbt-result','qbt-result'],'手动重跑时焦点应留在回测结果区');
    await p.keyboard.press('Tab');
    assert.ok(await find('#quant-bt-modal').evaluate(el=>el.contains(document.activeElement)));
    await p.keyboard.press('Escape');
    await checkBacktestReturn('直接点回测调参并修改参数');
    await click('.lesson-replay');
    await click('.lesson-coach [data-next]');
    await click('.lesson-coach [data-next]');
    await find('#qbt-launch-btn[data-tour-focus]:enabled').waitFor();
    await click('.lesson-coach [data-prev]');
    await find('#quant-bt-modal').waitFor({state:'hidden'});
    await find('[data-qstrat-bt][data-tour-focus]').waitFor();
    await click('.lesson-coach [data-next]');
    await find('#qbt-launch-btn[data-tour-focus]:enabled').waitFor();
    await p.keyboard.press('Escape');
    await gone();
    assert.ok(await find('#quant-bt-close').evaluate(el=>el===document.activeElement));
    await p.keyboard.press('Escape');
    await checkBacktestReturn('返回上一步再进入并连续两次 Esc');
    // 模拟点击时不自动聚焦的浏览器，并用另一张策略卡排除总是返回第一张的误判。
    const second = backtests.nth(1);
    await second.evaluate(el=>el.addEventListener('mousedown',ev=>ev.preventDefault(),{once:true}));
    await click('[data-qstrat-bt]',1);
    await find('#qbt-result[data-outcome=ready]').waitFor();
    await click('#quant-bt-close');
    await checkBacktestReturn('从第二张策略卡打开并关闭',second);
    await route('#screener','screener','screener');
    if(touch){
      for(const width of [320,390]){
        await p.setViewportSize({width,height:viewport.height});
        await settle();
        const ops = await find('.gs-candidate td:nth-child(11)>div').first().evaluate(row=>{
          const tr = row.closest('.gs-candidate');
          const nameCell = tr.querySelector('td:nth-child(2)');
          const priceCell = tr.querySelector('td:nth-child(3)');
          const pill = nameCell.querySelector('.alpha-pill');
          const nameRect = nameCell.getBoundingClientRect();
          const priceRect = priceCell.getBoundingClientRect();
          const pillFits = !pill || (pill.getBoundingClientRect().right <= nameRect.right + 1 && nameRect.right <= priceRect.left + 1);
          const rect = row.getBoundingClientRect();
          const btns = Array.from(row.children,el=>el.getBoundingClientRect());
          const same = btns.length===3 && btns.every(b=>Math.abs(b.width-btns[0].width)<1);
          return {width:innerWidth, same, pillFits, blank: Math.round(rect.right-btns.at(-1).right),
            overflow: document.documentElement.scrollWidth-innerWidth};
        });
        assert.deepEqual(ops,{width,same:true,pillFits:true,blank:0,overflow:0});
        await snap('screener-row-'+width);
      }
    }
    await click('.lesson-replay');
    await click('[data-sc-preset=quality]');
    await find('.lesson-coach[data-step="2"]').waitFor();
    await click('.rating-filter-btn');
    await find('.lesson-coach[data-step="3"]').waitFor();
    await click('.lesson-coach [data-skip]');
    await gone();
    await route('#screener?view=selection','selection','screener');
    await route('#actions','actions','review');
    await route('#review','review','review');
    await route('#periodic','simulation','review');
    await find('#sim-summary').waitFor();
    const muted = p.waitForResponse(r=>r.url()===origin+'/api/auth/onboarding' && r.request().method()==='POST');
    await click('[data-mute=simulation]');
    assert.equal((await muted).status(),200);
    await route('#periodic?source=personal','periodic','review');
    await route('#trade?tab=analytics','analytics','trade');
    await find('[data-lesson=analytics] .lesson-handle[aria-expanded=true]').waitFor();
    await click('.lesson-replay');
    await click('.lesson-coach [data-next]');
    await click('.lesson-coach [data-next]');
    await click('#ana-import-btn[data-tour-focus]');
    await find('#import-choice').waitFor();
    await gone();
    await click('#choice-cancel');
    await click('.trade-mode-bar a[href="#periodic?source=simulation"]');
    await find('#sim-summary').waitFor();
    await find('[data-lesson=simulation] .lesson-handle[aria-expanded=false]').waitFor();
    await click('#sim-summary a[href="#trade?tab=analytics"]');
    await click('.trade-mode-bar a[href="#trade?tab=manual"]');
    await find('[data-trade-tab=manual][aria-pressed=true]').waitFor();
    await route('#trade?tab=quant','quant','trade');
    await route('#personal','personal','trade');
    await route('#settings?view=alerts','settings','settings');
    await click('#alert-settings-card a[href^="#actions"]');
    await find('#ac-preferences[open]').waitFor();
    await route('#trade?tab=manual','trade','trade');
    await p.goto(origin+'/live.html#trade');
    await find('[data-lesson=trade] .lesson-replay').waitFor();
    await click('.lesson-replay');
    await click('[data-tour-focus][data-trade-tab=manual]');
    await settle();
    assert.equal(p.url(),origin+'/live.html#trade');
    await find('.lesson-coach[data-step="1"]').waitFor();
    await click('.lesson-coach [data-skip]');
    for (const term of ['t1','oco']) {
      await click('[data-term="'+term+'"]');
      await find('#term-explanation').waitFor();
      await p.keyboard.press('Escape');
    }
    await click('#open-import-pos-btn');
    await click('#choice-real');
    await find('#pr-add').waitFor();
    await route('#review','review','review');
    for (const [page,action] of [['review','[data-mute=review]'],['watch','#onboard-strip [data-start=hide]']]) {
      if (page === 'watch') await route('#watch','watch','watch');
      const saved = p.waitForResponse(r=>r.url()===origin+'/api/auth/onboarding' && r.request().method()==='POST');
      await click(action);
      assert.equal((await saved).status(),200);
      await p.reload({waitUntil:'domcontentloaded'});
      await find('[data-lesson='+page+'] .lesson-handle[aria-expanded=false]').waitFor();
    }
    assert.equal(await find('#onboard-strip').isVisible(),false);
    await click('.lesson-handle');
    await find('[data-tip=watch]').waitFor();
    await click('.lesson-replay');
    await click('.lesson-coach [data-skip]');
    assert.deepEqual(result.errors,[]);
    console.log(view, result.steps.length, 'steps,',result.pages.length,'pages, 0 errors');
  } catch (e) {
    await snap('failure');
    console.error(JSON.stringify({url:p.url(),errors:result.errors,step:result.steps.at(-1)}));
    throw e;
  } finally {
    fs.writeFileSync(file('tours.json'),JSON.stringify(result,null,2));
  }
}

(async()=>{
  const browser = await chromium.launch({headless:true, executablePath:process.env.GUANSHI_AUDIT_CHROME});
  try { await run(browser); } finally { await browser.close(); }
})().catch(err=>{ console.error(err); process.exitCode=1; });
