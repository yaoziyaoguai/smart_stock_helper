'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, out, daily, small] = process.argv.slice(2);
const mobile = view === 'mobile';

async function run() {
  const browser = await chromium.launch({executablePath:process.env.GUANSHI_AUDIT_CHROME, headless:true});
  try {
    const ctx = await browser.newContext({viewport:mobile ? {width:390,height:844} : {width:1440,height:900},
      hasTouch:mobile, isMobile:mobile, reducedMotion:'reduce', timezoneId:'Asia/Shanghai'});
    const login = await ctx.request.post(origin+'/api/auth/login',
      {data:{email:'one@example.com',password:process.env.UI_TEST_PASSWORD}});
    assert.equal(login.status(),200);
    const page = await ctx.newPage(), errors = [];
    page.setDefaultTimeout(8000);
    const find = selector => page.locator(selector);
    const click = selector => mobile ? find(selector).tap() : find(selector).click();
    const pick = async (button, file) => {
      const [chooser] = await Promise.all([page.waitForEvent('filechooser'),click(button)]);
      await chooser.setFiles(file);
    };
    const snapshot = async (selector, name) => {
      await find(selector).evaluate(e=>e.scrollIntoView({block:'center'}));
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),name);
      await page.screenshot({path:path.join(out,view+'-'+name+'.png')});
    };
    page.on('pageerror', e=>errors.push(e.message));
    page.on('console', msg=>{ if(msg.type()==='error') errors.push(msg.text()); });
    const marker = '仅本机样本-7319';
    await page.route('**/*',route=>{
      const req=route.request(), url=new URL(req.url());
      if(url.protocol==='file:') return route.continue();
      const sent=req.url()+(req.postData()||'');
      if(url.origin!==origin || (req.method()!=='GET' && url.pathname!=='/api/auth/logout') ||
          [marker, encodeURIComponent(marker), 'observed_at', '7319.html'].some(v=>sent.includes(v))) {
        errors.push('意外请求 '+url.pathname);
        return route.abort();
      }
      return route.continue();
    });
    await page.goto(pathToFileURL(daily).href);
    await click('#history summary');
    assert.match(await find('#history').innerText(),/30 \/ 30/);
    assert.equal(await find('#choices button').count(),30);
    await click('#choices button:nth-child(2)');
    assert.match(await find('#detail').innerText(),/000858.SZ/);
    await snapshot('#detail h2','report');
    await page.goto(origin+'/live.html#screener');
    await click('.tn-panel>summary');
    await find('.tn-list article').waitFor();
    await click('.ht-help summary');
    assert.match(await find('.ht-help code').innerText(),/--codes sh\.600519 --report/);
    await click('.ht-help summary');
    await pick('[data-ht-load]',daily);
    await find('[data-ht-tonight-summary]').waitFor();
    assert.match(await find('[data-ht-tonight-summary]').innerText(),/1\s*\/\s*1/);
    await snapshot('[data-ht-host="tonight"]','tonight');
    await find('.tn-budget [name=cash]').fill('20000');
    await click('.tn-budget [type=submit]');
    assert.equal(await find('[data-tn-code]').count(),0);
    assert.match(await find('[data-ht-tonight-summary]').innerText(),/0 只/);
    await click('.tn-budget [type=button]');
    await click('[data-ht-panel=tonight]>summary');
    await click('[data-ht-code="sh.600519"] a');
    const watch = '[data-ht-panel=watch]';
    await find(watch+'[data-ht-code="sh.600519"]').waitFor();
    await page.waitForFunction(()=>document.activeElement?.matches('.ht-watch-summary'));
    const position = await find('.ht-watch-summary').boundingBox();
    assert.ok(position.y>=60 && position.y+position.height<760,'从逐股明细直达财报标题');
    if(!await find(watch).evaluate(el=>el.open)) await click(watch+'>summary');
    assert.equal(await find('[data-ht-year]').count(),3);
    assert.match(await find(watch).innerText(),/仅本机样本-7319/);
    await find('[data-ht-mixed-dates]').waitFor();
    await find('[data-ht-notice-status=uncollected]').waitFor();
    assert.equal(await find('[data-ht-section=peers]').evaluate(el=>el.open),false);
    await click('[data-ht-section=peers]>summary');
    assert.equal(await find('[data-ht-section=peers] tbody tr').count(),30);
    await click('[data-ht-section=peers]>summary');
    await snapshot('[data-ht-section=years]','financials');
    await pick('[data-ht-replace]',{name:'7319.html',mimeType:'text/html',buffer:Buffer.from('<p>文件格式不符</p>')});
    await find('[data-ht-error]').waitFor();
    assert.match(await find(watch).innerText(),/仅本机样本-7319/);
    await page.goto(origin+'/live.html#watch?code=sh.688256');
    await find(watch+'[data-ht-code="sh.688256"]').waitFor();
    if(!await find(watch).evaluate(el=>el.open)) await click(watch+'>summary');
    await pick('[data-ht-replace]',small);
    await find('[data-ht-miss]').waitFor();
    await page.goto(origin+'/live.html#watch?code=sh.600519&date=2026-12-08');
    await find('[data-ht-historical-block]').waitFor();
    assert.equal(await find(watch).count(),0);
    await page.goto(origin+'/live.html#watch?code=sh.600519');
    await find(watch).waitFor();
    if(!await find(watch).evaluate(el=>el.open)) await click(watch+'>summary');
    assert.match(await find('[data-ht-section=notices]').innerText(),/公告一/);
    assert.ok(await page.evaluate(s=>[localStorage,sessionStorage].every(store=>!JSON.stringify(store).includes(s)),marker));
    await click('[data-ht-remove]');
    await find('[data-ht-load]').waitFor();
    await pick('[data-ht-load]',daily);
    await find(watch).waitFor();
    const sessionCheck = page.waitForResponse(r => r.url()===origin+'/api/auth/session');
    await click('#logout-btn');
    await page.waitForURL('**/auth.html*');
    await (await sessionCheck).finished();
    assert.deepEqual(errors,[]);
    console.log(view, 'ok');
  } finally { await browser.close(); }
}
run().catch(err=>{console.error(err);process.exitCode=1;});
