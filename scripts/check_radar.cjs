'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin,view,out]=process.argv.slice(2);
assert.match(origin,/^http:\/\/127\.0\.0\.1:\d+$/);
const mobile=view==='mobile';

async function check(browser) {
  const ctx=await browser.newContext({viewport:mobile?{width:390,height:844}:{width:1440,height:900},
    isMobile:mobile, hasTouch:mobile, reducedMotion:'reduce'});
  const auth=await ctx.request.post(origin+'/api/auth/login',{data:{email:'one@example.com',password:process.env.UI_TEST_PASSWORD}});
  assert.equal(auth.status(),200);
  const page=await ctx.newPage();
  page.setDefaultTimeout(12000);
  const errors=[], requests=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.on('console',m=>{if(m.type()==='error')errors.push(m.text())});
  page.on('request',r=>requests.push(new URL(r.url())));
  await page.route('**/*',r=>new URL(r.request().url()).origin===origin?r.continue():r.abort());
  const loc=s=>page.locator(s);
  const click=async s=>mobile?loc(s).tap():loc(s).click();
  const shot=async name=>page.screenshot({path:path.join(out,view+'-'+name+'.png')});
  const ready=async n=>{
    await page.waitForFunction(count=>document.querySelector('#screen[aria-busy=false] .rating-cards')
      && document.querySelectorAll('tr.gs-candidate').length===count,n);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
  };
  try {
    if (process.argv[5]==='outage') {
      await page.goto(origin+'/live.html#trade?tab=quant');
      const etf='[data-qstrat-id=etf_rotation]';
      await loc(etf+'[data-qstrat-status=unavailable]').waitFor();
      assert.ok(await loc(etf+' [data-qstrat-start]').isDisabled());
      assert.ok(await loc(etf+' [data-qstrat-bt]').isDisabled());
      assert.ok(await loc('[data-qstrat-id=low_vol_value] [data-qstrat-bt]').isEnabled());
      assert.equal(await loc('[data-qstrat-id]').count(),7);
      await click('[data-qbot-detail="1"]');
      await loc('#quant-bot-body [data-bot-valuation-alert]').waitFor();
      assert.match(await loc('#quant-bot-body').innerText(),/2026-11-16/);
      assert.equal(await loc('[data-pos-status=unavailable]').count(),1);
      assert.match(await loc('[data-pos-status=unavailable] [data-label=浮动盈亏]').innerText(),/报价暂缺/);
      assert.equal(await loc('[data-bot-copy]:enabled').count(),0);
      assert.equal(await loc('.bot-fills tbody tr').count(),2);
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
      await shot('degraded');
      await click('#qbm-close-btn');
      await click(etf+' [data-qstrat-retry]');
      await loc(etf+'[data-qstrat-status=ready]').waitFor();
      assert.ok(await loc(etf+' [data-qstrat-bt]').isEnabled());
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
      assert.deepEqual(errors,[]);
      console.log(view,'OK degraded bot & recovered ETF');
      return;
    }
    await page.goto(origin+'/live.html#screener');
    await ready(6);
    assert.equal(requests.filter(u=>u.pathname==='/api/v2/screener').length,1);
    await click('#sc-quick-bars');
    await loc('[data-rating=strong_bull] strong').filter({hasText:'5'}).waitFor();
    // 模拟到达重启后的进程，服务器查不到该名单。只重建一次并从 0 重新核查。
    const coldList = u=>u.pathname==='/api/v2/screener' && !u.searchParams.has('scan_id');
    const listCalls=requests.filter(coldList).length;
    await page.route(u=>u.pathname==='/api/v2/screener' && u.searchParams.has('scan_id'),route=>{
      const url=new URL(route.request().url());
      url.searchParams.set('scan_id','expired');
      return route.continue({url:url.href});
    },{times:1});
    await click('[data-rating=strong_bull]');
    await ready(5);
    assert.equal(requests.filter(coldList).length,listCalls+1);
    assert.equal(await loc('[data-rating=strong_bull]').getAttribute('aria-pressed'),'true');
    assert.equal((await loc('tr.gs-candidate .board-tag').allTextContents()).filter(v=>v==='K线深评').length,5);
    await click('#sc-toggle-adv');
    await loc('#scf-score').fill('80');
    await click('#sc-adv-form [type=submit]');
    await ready(1);
    await click('#scf-reset');
    await ready(6);
    await click('[data-pool=zz500]');
    await ready(120);
    await click('#sc-toggle-adv');
    await click('[data-sc-preset=breakout]');
    await loc('#scan-toggle').filter({hasText:'开始核查'}).waitFor();
    let release;
    assert.equal(await loc('#scf-bars').isChecked(),true);
    assert.equal(await loc('#scf-bars').isDisabled(),true);
    const held=new Promise(resolve=>{ release=resolve; });
    const advancing=u=>u.pathname==='/api/v2/screener' && u.searchParams.has('advance');
    await page.route(advancing,async route=>{await held; await route.continue()},{times:1});
    const started=page.waitForRequest(r=>advancing(new URL(r.url())));
    await click('#scan-toggle');
    await started;
    await click('#scan-toggle');
    release();
    await loc('#scan-progress').filter({hasText:'已暂停 · 12 / 500'}).waitFor();
    await click('[data-rating=all]');
    await loc('#screen[aria-busy=false] #scan-progress').filter({hasText:'已暂停 · 12 / 500'}).waitFor();
    await click('#scan-toggle');
    await loc('#screener-show-all').filter({hasText:'380'}).waitFor();
    await ready(120);
    await loc('.radar-scope').scrollIntoViewIfNeeded();
    await shot('count');
    const batches=()=>requests.filter(u=>u.searchParams.has('advance')).length;
    const calls=batches();
    assert.ok(calls>1);
    await click('#screener-show-all');
    await ready(380);
    const codes=async()=>loc('tr.gs-candidate [data-pk-toggle]').evaluateAll(rows=>rows.map(r=>r.dataset.pkToggle).sort());
    const expected=Array.from({length:380},(_,i)=>'sh.'+(601120+i));
    assert.deepEqual(await codes(),expected);
    const change=page.waitForResponse(r=>new URL(r.url()).searchParams.get('sort_dir')==='asc');
    await click(mobile?'.gs-mobile-sort button':'[data-sort-key=total_score]');
    await change;
    await ready(380);
    assert.deepEqual(await codes(),expected);
    const tail='tr.gs-candidate a[href="#watch?code=sh.601402"] >> nth=0';
    await loc(tail).evaluate(el=>{
      el.addEventListener('click',()=>{window.clickedY=el.getBoundingClientRect().top},{once:true});
      el.scrollIntoView({block:'center'});
    });
    await click(tail);
    await loc('#kline-stage').waitFor();
    await page.goBack();
    await ready(380);
    await page.waitForFunction(()=>document.activeElement?.hash==='#watch?code=sh.601402');
    const [before,after]=await loc(tail).evaluate(async el=>{
      for (let i=0;i<4;i++) await new Promise(requestAnimationFrame);
      return [window.clickedY,el.getBoundingClientRect().top];
    });
    console.log(view,'clicked/returned',before,after);
    assert.ok(Math.abs(after-before)<6,'返回时保留阅读位置');
    assert.deepEqual(await codes(),expected);
    assert.equal(batches(),calls);
    await click('#scf-reset');
    await ready(120);
    await click('[data-pool=hs300]');
    await ready(6);
    await click('tr.gs-candidate a[href="#watch?code=sh.600519"] >> nth=0');
    await loc('#kline-stage').waitFor();
    await page.goBack();
    await ready(6);
    await click('[data-pool=cyb]');
    await loc('.radar-scope').filter({hasText:'创业板'}).waitFor();
    await click('#sc-toggle-adv');
    await click('[data-sc-preset=breakout]');
    await loc('.radar-warning').filter({hasText:'6 只缺日 K'}).waitFor();
    await ready(0);
    assert.equal(await loc('[data-rating=all] strong').innerText(),'—');
    assert.match(await loc('.radar-results').innerText(),/待核实/);
    await shot('unavailable');
    await click('[data-stop-scan]');
    await ready(6);
    const bundles=requests.length;
    await click('tr.gs-candidate a[href="#watch?code=sh.603000"] >> nth=0');
    await loc('#retry-stock').waitFor();
    const perStock=from=>requests.slice(from).filter(u=>['/api/v2/stock','/api/v2/bootstrap'].includes(u.pathname) && u.searchParams.get('code')==='sh.603000');
    assert.equal(perStock(bundles).length,1,'热启动只取一次个股');
    const cold=requests.length;
    await page.reload();
    await loc('#retry-stock').waitFor();
    assert.deepEqual(perStock(cold).map(u=>u.pathname),['/api/v2/bootstrap'],'冷启动不能再次请求失败个股');
    await shot('quote');
    await click('#watch-rail-list [data-pick-code="sh.600519"]');
    await loc('#kline-stage').waitFor();
    assert.deepEqual(errors,[]);
    console.log(view,'OK',calls,'batches, 380 verified');
  } catch(e) {
    await shot('failure');
    console.error(await loc('#screen').innerText().then(t=>t.slice(0,450)),errors);
    throw e;
  } finally { await ctx.close(); }
}
(async()=>{
  const browser=await chromium.launch({headless:true,executablePath:process.env.GUANSHI_AUDIT_CHROME});
  try { await check(browser); } finally { await browser.close(); }
})().catch(e=>{console.error(e); process.exitCode=1;});
