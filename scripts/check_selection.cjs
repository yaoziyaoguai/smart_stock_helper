'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin,view,out] = process.argv.slice(2);
const mobile = view === 'mobile';

async function run() {
  const browser = await chromium.launch({executablePath:process.env.GUANSHI_AUDIT_CHROME,headless:true});
  try {
    const ctx = await browser.newContext({viewport:mobile ? {width:390,height:844} : {width:1440,height:960},
      hasTouch:mobile,isMobile:mobile,reducedMotion:'reduce'});
    const login = await ctx.request.post(origin+'/api/auth/login',{data:{email:'one@example.com',password:process.env.UI_TEST_PASSWORD}});
    assert.equal(login.status(),200);
    const page = await ctx.newPage(), errors=[];
    page.setDefaultTimeout(15000);
    page.on('pageerror',err=>errors.push(err.message));
    let unavailable=false, fail=false, unblock, notify;
    const held=new Promise(resolve=>{notify=resolve;});
    await page.route('**/*',async route=>{
      const req=route.request(), url=new URL(req.url());
      if (url.origin !== origin || (req.method()!=='GET' && url.pathname!=='/api/v2/quant/selection')) {
        errors.push('unexpected '+url.pathname); return route.abort();
      }
      if (url.pathname==='/api/v2/quant/selection') {
        if (fail) return route.fulfill({status:400,json:{error:'测试中断'}});
        if (unavailable) return route.fulfill({json:{ready:false,reason:'测试缺周名单'}});
        if (req.postDataJSON().cash===50000) await new Promise(resolve=>{unblock=resolve;notify();});
      }
      return route.continue();
    });
    const press = loc => mobile ? loc.tap() : loc.click();
    const pick = key => page.locator('[data-rule="'+key+'"]');
    const widthOK = async()=>assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    const done = async cash => page.locator('.sl-result h2').first().filter({hasText:cash}).waitFor();
    await page.goto(origin+'/live.html#screener?view=selection');
    await pick('base').waitFor();
    async function checkShell(width) {
      const rects = await page.evaluate(() => ['.v2-nav','#global-search','#quick-go','.v2-header'].map(sel=>{
        const r = document.querySelector(sel).getBoundingClientRect();
        return [sel,r.x,r.y,r.right,r.bottom,r.width,innerWidth,innerHeight];
      }));
      for(const [,x,y,right,bottom,size] of rects) {
        assert.ok(x>=0 && y>=0 && right<=width+0.5 && bottom<=page.viewportSize().height+0.5 && size>=30,JSON.stringify(rects));
      }
      assert.ok(rects[1][5]>=120);
      assert.ok(rects[3][4]<=125);
      if (width <= 760) assert.ok(rects[0][2] > page.viewportSize().height-90);
    }
    for(const width of (mobile?[320,360,390]:[768,1024,1280,1440])){
      await page.setViewportSize({width,height:mobile?844:960});
      await checkShell(width);
    }
    await press(page.locator('#quick-go'));
    await page.getByRole('searchbox',{name:'筛选功能'}).fill('交割单');
    await page.keyboard.press('ArrowDown');
    assert.equal(await page.locator('#quick-dialog a:focus').getAttribute('href'),'#personal');
    await page.keyboard.press('Escape');
    await page.locator('#quick-dialog').waitFor({state:'hidden'});
    await page.keyboard.press('Control+k');
    await page.locator('#quick-dialog').waitFor();
    await page.screenshot({path:path.join(out,view+'-shortcuts.png')});
    await page.keyboard.press('Escape');
    const search = page.locator('#global-search');
    let releaseSearch, arrived;
    const waiting = new Promise(res=>{arrived=res;});
    await page.route('**/api/v2/search?*',async route=>{
      const q = new URL(route.request().url()).searchParams.get('q');
      if(q==='first') await new Promise(res=>{releaseSearch=res;arrived();});
      await route.fulfill({json:{items:[{code:'sz.000001',board:'示例',name:q}]}});
    });
    await search.fill('first');
    await waiting;
    await search.press('Enter');
    await search.fill('second');
    await page.locator('#gs-match-0').filter({hasText:'second'}).waitFor();
    const oldSearch=page.waitForResponse(r=>r.url().includes('q=first'));
    releaseSearch();
    await (await oldSearch).finished();
    assert.equal(await search.getAttribute('aria-activedescendant'),'gs-match-0');
    assert.match(await page.locator('#gs-match-0').innerText(),/second/);
    await search.press('Escape');
    assert.equal(await search.getAttribute('aria-expanded'),'false');
    assert.match(page.url(),/view=selection/);
    await press(page.locator('[data-cash="30000"]'));
    await pick('quiet').waitFor();
    await press(pick('quiet'));
    await press(page.locator('.sl-line a[href="#screener"]'));
    await page.locator('#screener-tbody').waitFor();
    await page.goBack();
    await done(/30,?000/);
    assert.equal(await pick('quiet').getAttribute('aria-pressed'),'true');
    await widthOK();
    assert.match(await page.locator('.sl-stocks').innerText(),/预算不足/);
    const first=page.locator('.sl-stocks summary').first();
    await press(first);
    await page.locator('.sl-reason:visible').first().waitFor();
    await page.locator('.sl-cursor input').press('Home');
    const start=await page.locator('.sl-at').textContent();
    await page.locator('.sl-cursor input').press('End');
    assert.notEqual(start,await page.locator('.sl-at').textContent());
    const chart=page.locator('.gs-curve .nav-svg-wrap');
    await chart.scrollIntoViewIfNeeded();
    const r = await chart.boundingBox();
    const x=r.x+r.width/2, y=r.y+r.height/2;
    if(mobile) await page.touchscreen.tap(x,y);
    else await page.mouse.move(x,y);
    assert.equal(await chart.locator('.gs-crosshair').getAttribute('visibility'),'visible');
    const idx=Number(await page.locator('.sl-cursor input').inputValue());
    assert.ok(idx>80 && idx<154);
    assert.match(await page.locator('.sl-at').textContent(),/观测日/);
    await press(page.locator('#theme-toggle'));
    await page.locator('.gs-curve').evaluate(el=>el.scrollIntoView({block:'center'}));
    await page.screenshot({path:path.join(out,view+'-curve.png')});
    await press(page.locator('#theme-toggle'));
    await page.evaluate(()=>scrollTo(0,0));
    await page.screenshot({path:path.join(out,view+'-selection.png')});
    await press(page.locator('.sl-forward summary'));
    assert.match(await page.locator('.sl-forward').innerText(),/过期不补/);
    await press(page.locator('.gs-monthly summary'));
    const weak=page.locator('.gs-weakest');
    const weakest=await weak.getAttribute('data-month-index');
    await press(weak);
    assert.equal(await page.locator('.sl-cursor input').inputValue(),weakest);
    const firstMonth=page.locator('.gs-year [data-month-index]').first();
    const monthEnd=await firstMonth.getAttribute('data-month-index');
    await press(firstMonth);
    assert.equal(await page.locator('.sl-cursor input').inputValue(),monthEnd);
    assert.match(await page.locator('.sl-at').textContent(),/2025-04-30/);
    await widthOK();
    await press(pick('refill'));
    assert.equal(await page.locator('.sl-cursor input').inputValue(),monthEnd);
    assert.match(await page.locator('.sl-at').textContent(),/2025-04-30/);
    assert.equal(await page.locator('.gs-monthly').getAttribute('open'),'');
    assert.match(await page.locator('.sl-stocks').innerText(),/顺延入选/);
    await press(page.locator('.sl-history:not(.gs-monthly) summary'));
    await page.locator('.sl-history:not(.gs-monthly) div').first().waitFor();
    await widthOK();
    await press(page.locator('[data-cash="50000"]'));
    await held;
    assert.equal(typeof unblock,'function');
    await press(page.locator('[data-cash="30000"]'));
    await done(/30,?000/);
    const late=page.waitForResponse(r=>r.url().endsWith('/api/v2/quant/selection')&&r.request().postDataJSON().cash===50000);
    unblock();
    await (await late).finished();
    await done(/30,?000/);
    for(const [action,text] of [['missing','测试缺周名单'],['fail','测试中断']]){
      unavailable=action==='missing';fail=action==='fail';
      await press(page.locator('.sl-form button[type=submit]'));
      await page.locator('.sl-status').filter({hasText:text}).waitFor();
      assert.equal(await pick('base').count(),0);
    }
    unavailable=false;fail=false;
    await press(page.locator('.sl-form button[type=submit]'));
    await done(/30,?000/);
    await widthOK();
    assert.deepEqual(errors,[]);
    console.log(view,'历史研究、仅新仓递补、触控与键盘、响应顺序、缺数据、失败恢复通过');
  } finally {await browser.close();}
}
run().catch(err=>{console.error(err);process.exitCode=1;});
