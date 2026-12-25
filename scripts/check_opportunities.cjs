'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin,view,out] = process.argv.slice(2);
const mobile = view === 'mobile';

async function run() {
  const browser = await chromium.launch({executablePath:process.env.GUANSHI_AUDIT_CHROME,headless:true});
  try {
    const ctx = await browser.newContext({viewport:mobile ? {width:390,height:844} : {width:1440,height:900},
      hasTouch:mobile,isMobile:mobile,reducedMotion:'reduce'});
    const login = await ctx.request.post(origin+'/api/auth/login',{data:{email:'one@example.com',password:process.env.UI_TEST_PASSWORD}});
    assert.equal(login.status(),200);
    const page = await ctx.newPage(), errors = [], requests = [];
    let allowLaunch = false, mismatch = false;
    page.setDefaultTimeout(12000);
    const find = selector => page.locator(selector);
    const click = selector => mobile ? find(selector).tap() : find(selector).click();
    const snapshot = async name => {
      await page.screenshot({path:path.join(out,view+'-'+name+'.png')});
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),name);
    };
    page.on('pageerror',err => errors.push(err.message));
    page.on('console',msg => { if (msg.type() === 'error') errors.push(msg.text()); });
    await page.route('**/*',route => {
      const req=route.request(), url=new URL(req.url());
      if (url.origin === origin && req.method()==='POST' && url.pathname==='/api/v2/quant/bots' && allowLaunch) {
        allowLaunch = false;
        return route.continue();
      }
      if (url.origin !== origin || (req.method()!=='GET' && !['/api/v2/quant/backtest','/api/v2/quant/selection','/api/v2/quant/copy-order/preview'].includes(url.pathname))) {
        errors.push('unexpected '+url.pathname);
        return route.abort();
      }
      if (url.pathname==='/api/v2/quant/backtest') {
        requests.push(req.postDataJSON());
        if (mismatch) {
          mismatch = false;
          return route.fulfill({json:{universe_mode:'pit_weekly'}});
        }
      }
      return route.continue();
    });
    await page.goto(origin+'/live.html#actions');
    await find('.tn-panel').waitFor();
    assert.equal(await find('.tn-panel[open]').count(),0);
    await click('.tn-panel>summary');
    const pick = '.tn-list article a';
    await find(pick).waitFor();
    assert.match(await find(pick).textContent(), /688001/);
    assert.match(await find('.tn-body').textContent(), /2026-12-08.*2026-12-07/);
    await find('.tn-budget [name=cash]').fill('20000');
    await click('.tn-budget [type=submit]');
    assert.equal(await find(pick).count(),0,'单只上限 5000 元仍不够支付 200 股和买入费');
    await find('.tn-budget [name=cash]').fill('30001');
    await click('.tn-budget [type=submit]');
    assert.match(await find(pick).textContent(),/688002/);
    assert.match(await find('.tn-status').innerText(),/选出前跳过/);
    await click('.tn-picks > details > summary');
    assert.match(await find('.tn-picks > details').innerText(),/688001.*超过预算/);
    await click('.tn-list summary');
    await find('.tn-panel').scrollIntoViewIfNeeded();
    await snapshot('picks');
    await click('.tn-foot a[href*="selection"]');
    assert.equal(await find('.sl-form input[name=cash]').inputValue(),'30001');
    await click('.sl-line a[href="#screener"]');
    await find('.tn-panel').waitFor();
    assert.equal(await find('.tn-panel[open]').count(),0);
    await click('.tn-panel>summary');
    await find(pick).waitFor();
    assert.match(await find(pick).textContent(),/688002/);
    await click('.tn-foot a[href*="quant"]');
    const start = '[data-qstrat-start="multifactor_core"]';
    await click(start);
    const ready = '#qbt-result[data-outcome=ready]';
    await find(ready).waitFor();
    assert.equal(await find('#qbt-cash').inputValue(),'3.0001');
    assert.match(await find('#qbt-budget-origin').innerText(),/今晚先看本金.*30,001.*单只上限 25%.*本次回测用/);
    assert.equal(requests.at(-1).initial_cash,30001);
    assert.equal(requests.at(-1).universe_mode,'active36');
    const dates = await find('.qbt-capital span').innerText();
    await snapshot('active');
    const follow = find('[data-q-copy]').first();
    if (mobile) await follow.tap(); else await follow.click();
    await find('#quant-copy-dialog[open] [data-qcopy-ready="1"]').waitFor();
    const warning = await find('#quant-copy-dialog').innerText();
    assert.match(warning,/手动模拟盘总资产.*30,001/);
    assert.match(warning,/股/);
    assert.match(warning,/预估费用/);
    await click('#qcopy-cancel');
    assert.equal(await find('#quant-copy-dialog[open]').count(),0);
    await find('#qbt-scope').selectOption('weekly');
    assert.ok(await find('#qbt-launch-btn').isDisabled());
    await click('#qbt-run-btn');
    await find(ready).waitFor();
    assert.equal(requests.at(-1).universe_mode,'weekly');
    assert.equal(await find('.qbt-capital span').innerText(),dates);
    assert.equal(await find('.qbt-pair strong').count(),2);
    await snapshot('pair');
    await find('#qbt-cash').fill('');
    await click('#qbt-run-btn');
    assert.equal(requests.length,2,'清空本金禁止默认代填');
    await click('[data-qbt-cash="50"]');
    await click('#qbt-run-btn');
    await find(ready).waitFor();
    assert.equal(requests.at(-1).initial_cash,500000);
    assert.equal(await find('.qbt-pair').count(),0,'换本金不能沿用之前的比较');
    await snapshot('weekly');
    await click('#quant-bt-close');
    assert.ok(await find(start).evaluate(el=>document.activeElement===el));
    mismatch = true;
    await click(start);
    await find('#qbt-use-original').waitFor();
    assert.ok(await find('#qbt-launch-btn').isDisabled());
    assert.equal(requests.at(-1).universe_mode,'active36');
    await click('#qbt-use-original');
    await find(ready).waitFor();
    assert.equal(requests.at(-1).initial_cash,30001);
    assert.ok(!Object.hasOwn(requests.at(-1),'universe_mode'));
    await click('#quant-bt-close');
    // 先验证纯试跑零写入，再在一次性账户单独确认一次，不能把历史范围带入执行参数。
    await click(start);
    await find(ready).waitFor();
    const {universe_mode, ...confirmed} = requests.at(-1);
    assert.equal(universe_mode,'active36');
    assert.equal(confirmed.initial_cash,30001);
    const launch = page.waitForResponse(r => r.url()===origin+'/api/v2/quant/bots' && r.request().method()==='POST');
    allowLaunch = true;
    await click('#qbt-launch-btn');
    const created = await launch;
    assert.deepEqual(created.request().postDataJSON(),confirmed);
    assert.equal(created.status(),200);
    const bot = await created.json();
    assert.equal(bot.cash,30001);
    assert.equal(bot.total_trades,0);
    await find('[data-qbot-detail="'+bot.id+'"]').waitFor();
    await page.goto(origin+'/live.html#actions?as_of=2026-12-07');
    await find('#ac-day').waitFor();
    assert.equal(await find('.tn-panel').count(),0);
    await page.goto(origin+'/live.html#actions?view=tonight');
    await find(pick).waitFor();
    assert.deepEqual(errors,[]);
    console.log(view, 'ok', dates);
  } finally { await browser.close(); }
}

run().catch(error=>{console.error(error);process.exitCode=1;});
