'use strict';
const assert = require('node:assert/strict');
const {checkContextTour} = require('./tour_checks.cjs');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, dir, phase] = process.argv.slice(2);
const mobile = view === 'mobile';
const viewport = mobile ? {width:390, height:844} : {width:1440, height:900};
const evidence = {view, phase, viewport, requests:[], errors:[], captures:[], steps:[]};
const home = origin+'/live.html';
const apiBase = origin+'/api/v2/';
const activate = item => mobile ? item.tap() : item.press('Enter');

async function capture(page, label, query) {
  const file = `${view}-${phase}-${label}.png`;
  const target = page.locator(query).first();
  await target.waitFor();
  await target.evaluate(el => el.scrollIntoView({block:'center', behavior:'instant'}));
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), label);
  assert.doesNotMatch(page.url(), /通勤复盘|account_id|600036|entry_key/);
  await page.screenshot({path:path.join(dir, file)});
  evidence.captures.push(file);
}

async function login(context, alias) {
  const res = await context.request.post(origin+'/api/auth/login', {data:{email:alias+'@example.com',
    password: process.env.UI_TEST_PASSWORD}, maxRedirects:0});
  assert.equal(res.status(), 200);
}

async function checkEmpty(page) {
  await page.goto(home+'#periodic');
  await page.locator('#screen[aria-busy=false]').waitFor();
  assert.ok(!evidence.requests.some(r => r.includes('bootstrap')),'直达周月复盘不可预载模拟账户');
  await page.locator('#sim-summary').waitFor();
  await activate(page.locator('#sim-summary a[href*="period=month"]'));
  await page.locator('#sim-summary a.primary[href*="period=month"]').waitFor();
  await activate(page.locator('.work-tabs a[href="#periodic?source=personal"]'));
  await capture(page, 'no-account', '#periodic-empty');
  await checkContextTour(page, activate, evidence,
    ['#periodic-empty h2','#periodic-empty a[href="#personal"]','#periodic-empty a[href*="source=simulation"]']);
  await activate(page.locator('#periodic-empty a[href*="source=simulation"]'));
  await page.locator('#sim-summary a.primary[href*="period=month"]').waitFor();
  assert.equal(await page.locator('#sim-summary a[href="#review?view=plans"]').count(),1);
}

async function checkEvidence(page, context) {
  const actions = [], report = page.locator('#periodic-report');
  await page.goto(home+'#personal');
  // 同一用户已有真实凭证。通用入口先看模拟，从个人记录进来仍回到凭证。
  await activate(page.locator('#quick-go'));
  await activate(page.locator('#quick-dialog a[data-keywords="周月复盘"]'));
  await page.locator('#sim-summary').waitFor();
  assert.equal(page.url(),home+'#periodic?source=simulation');
  await page.goBack();
  await activate(page.locator('#pr-review-link'));
  await report.waitFor();
  assert.equal(page.url(),home+'#periodic');
  assert.equal(await page.locator('#pd-account option:checked').innerText(),'通勤复盘');
  let started = Date.now();
  function stop(label, minutes) {
    evidence.steps.push({label,minutes,actions:actions.splice(0),automated_ms:Date.now()-started});
    started=Date.now();
  }
  async function step(query, name) {
    await activate(page.locator(query).first());
    actions.push(name);
  }
  await step('[data-stage=changes]', '看异动');
  assert.ok(await report.locator('[data-highlight]').count()<=3);
  await capture(page,'overview','#pd-changes');
  stop('看异动',2);
  await step('[data-stage=candidates]','核对候选');
  await page.locator('#pd-experiment [data-budget="100000"]').first().waitFor();
  assert.equal(await page.locator('#pd-variant').inputValue(),'substitute');
  await step('.pd-advanced summary','对照预算规则');
  await page.locator('#pd-variant').selectOption('cash');
  const initial = page.locator('#pd-experiment [data-budget]');
  assert.equal(await initial.count(),3);
  for (const [budget,eligible] of [[30000,0],[50000,0],[100000,1]]) {
    const item = page.locator(`#pd-experiment [data-budget="${budget}"]`);
    assert.equal(await item.locator('[data-affordable]').innerText(), `${eligible} / 3`);
  }
  await step('[data-budget="100000"] summary','展开十万档');
  const detail = page.locator('[data-budget="100000"]');
  const text = await detail.innerText();
  for (const expected of ['18694.00','51840.00','218000.00','200','未知']) assert.ok(text.includes(expected), expected);
  for (const expected of ['265 股','开盘 94 元','买费 6.48 元','卖费 20.14 元','净收益 1563.38 元']) assert.ok(text.includes(expected), expected);
  await capture(page,'affordability','[data-budget="100000"] [data-candidates]');
  for (const variant of ['cash','substitute','original']) {
    await page.locator('#pd-variant').selectOption(variant);
    actions.push(variant);
    for (const timing of ['late_open','skip','next_open']) {
      await page.locator('#pd-timing').selectOption(timing);
      assert.equal(await initial.count(),3);
      actions.push(timing);
      if (variant==='cash' && timing==='late_open') {
        await step('[data-budget="100000"] summary','核对漏看一天的开盘证据');
        const late = await detail.innerText();
        assert.match(late,/2026-12-04/);
        assert.match(late,/开盘 98 元/);
        await capture(page,'one-day-later','[data-budget="100000"] [data-candidates]');
      }
      if (variant==='cash' && timing==='skip') {
        await step('[data-budget="100000"] summary','确认跳过不产生成交');
        assert.match(await detail.innerText(),/明确跳过/);
        assert.doesNotMatch(await detail.innerText(),/模拟 265 股/);
      }
    }
  }
  await page.locator('#pd-provenance').selectOption('backfill');
  await capture(page,'backfill','#pd-experiment');
  await page.locator('#pd-provenance').selectOption('live_frozen');
  stop('核候选',3);
  await step('[data-stage=plans]','处理计划');
  await page.locator('#pd-filter').selectOption('matched');
  assert.equal(await page.locator('[data-plan]').count(),2);
  await step('[data-plan] > summary','展开计划和选择');
  await capture(page,'plan','[data-plan][open]');
  const before = await page.locator('[data-plan][open]').first().innerText();
  await step('[data-plan][open] [data-alert]','打开当时行动卡');
  await page.locator('#action-center [data-detail]').waitFor();
  assert.match(await page.locator('#action-center').innerText(),/600036/);
  await capture(page,'source-event','#action-center [data-detail]');
  await page.evaluate(() => history.back());
  await page.locator('[data-plan][open]').first().waitFor();
  assert.equal(await page.locator('#pd-filter').inputValue(),'matched');
  assert.equal(await page.locator('[data-plan][open]').first().innerText(),before);
  stop('处理计划',2);
  await step('[data-stage=fills]','回看成交');
  const attr = page.locator('[data-attribution]').first();
  const values = {reference_pnl_fen:'100.00', actual_pnl_fen:'70.00', buy_gap_fen:'−10.00',
    sell_gap_fen:'−10.00', fee_gap_fen:'−10.00', residual_fen:'0.00'};
  for (const [field,expected] of Object.entries(values)) assert.equal(await attr.locator(`[data-money="${field}"]`).innerText(), expected,field);
  evidence.amounts=values;
  await capture(page,'attribution','[data-attribution]');
  for (const [side, expected] of [
    ['buy',['10.10','1010.00','−1015.00','5.00','600036','100']],
    ['sell',['10.90','1090.00','1085.00','5.00','600036','100']],
    ['other',['金额 20.00 元','净现金 20.00 元','600036']]
  ]) {
    await step(`[data-origin="${side}"]`, '逐笔核对 '+side);
    await page.locator('#pd-proof').waitFor();
    const raw = await page.locator('#pd-proof').innerText();
    for (const needle of expected) assert.ok(raw.includes(needle), needle);
    await capture(page,'source-'+side,'#pd-proof');
    await checkContextTour(page,activate,evidence,['#pd-proof h2','[data-proof-amount]','#pd-back']);
    assert.equal(await page.locator('#pd-proof').innerText(),raw);
    assert.equal(await page.locator('#pd-body').isVisible(),false);
    await step('#pd-back','回到原归因');
    assert.ok(await page.locator(`[data-origin="${side}"]:focus`).count());
    assert.equal(await page.locator('#pd-filter').inputValue(),'matched');
    assert.equal(await page.locator('[data-plan][open]').count(),1);
  }
  await checkContextTour(page,activate,evidence,['#pd-account','#pd-period','#pd-query']);
  stop('回看成交',3);
  for (const question of ['有人说净赚了999999元，依据是什么','本月为什么没跟上方案','我哪些计划被风险挡住','少看盘会怎样']) {
    await page.locator('#pd-question').fill(question);
    const response = page.waitForResponse(apiBase+'personal/review/ask');
    await activate(page.locator('#pd-ask'));
    assert.equal((await response).status(),200);
    await page.locator('#pd-answer [data-answer]').waitFor();
    assert.match(await page.locator('#pd-answer').innerText(), /样本.*2/);
    assert.doesNotMatch(await page.locator('#pd-answer').innerText(), /999999/);
    assert.equal(await attr.locator('[data-money=actual_pnl_fen]').innerText(),'70.00');
  }
  await capture(page,'assistant','#pd-answer');
  await page.locator('#pd-period').selectOption('week');
  await page.locator('#pd-days').fill('3');
  await page.locator('#pd-reference').selectOption('net');
  await activate(page.locator('#pd-query'));
  await page.locator('#periodic-report[data-period="week"][data-horizon="3"][data-reference="net"]').waitFor();
  assert.equal(await attr.locator('[data-money=actual_pnl_fen]').innerText(),'70.00');
  assert.notEqual(await attr.locator('[data-money=reference_fee_fen]').innerText(),'0.00');
  assert.equal(await attr.locator('[data-money=residual_fen]').innerText(),'0.00');
  assert.equal(await page.locator('[data-answer]').count(),0);
  await capture(page,'net-reference','[data-attribution]');
  await page.locator('#pd-as-of').fill('2026-12-07');
  await activate(page.locator('#pd-query'));
  await page.locator('#periodic-report[data-day="2026-12-07"]').waitFor();
  assert.ok(!await page.locator('[data-money=actual_pnl_fen]').filter({hasText:/^70\.00$/}).count());
  await capture(page,'history','#pd-fills');
  await login(context,'two');
  await page.reload();
  await page.locator('#sim-summary').waitFor();
  await activate(page.locator('.work-tabs a[href="#periodic?source=personal"]'));
  await page.locator('#periodic-empty').waitFor();
  assert.doesNotMatch(await page.locator('#screen').innerText(),/通勤复盘|600036|70\.00/);
}

async function checkSimulation(page) {
  await page.goto(home+'#periodic?source=simulation');
  const summary = page.locator('#sim-summary');
  await activate(summary.locator('summary'));
  assert.equal(await summary.locator('#sim-contributions dd').innerText(),'104.67 元');
  assert.equal(await summary.locator('.pr-item').count(),2);
  assert.match(await summary.innerText(),/1344.24 元 · 费用 6.08 元 · 已实现盈亏 104.67 元/);
  assert.match(await summary.innerText(),/−1239.57 元 · 费用 5.01 元/);
  assert.doesNotMatch(await summary.innerText(),/通勤复盘|70\.00/);
  await capture(page,'weekly','#sim-summary');
  await activate(summary.locator('a[href*="period=month"]'));
  await summary.locator('#sim-contributions dd').filter({hasText:'19.67 元'}).waitFor();
  await capture(page,'monthly','#sim-summary');
}

async function main() {
  assert.match(origin,/^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({executablePath:process.env.GUANSHI_AUDIT_CHROME, headless:true, timeout:20000});
  try {
    const context = await browser.newContext({viewport,isMobile:mobile,hasTouch:mobile,reducedMotion:'reduce'});
    await context.route('**/*',route => new URL(route.request().url()).origin===origin ? route.continue() : route.abort());
    await login(context,'one');
    const page = await context.newPage();
    page.setDefaultTimeout(8500);
    page.on('request',r => {
      const name = new URL(r.url()).pathname;
      if (name.startsWith('/api/')) evidence.requests.push(r.method()+' '+name);
    });
    page.on('pageerror',e=>evidence.errors.push(e.message));
    page.on('console',msg=>{ if(msg.type()==='error') evidence.errors.push(msg.text()); });
    if (phase==='empty') await checkEmpty(page);
    else if (phase==='simulation') await checkSimulation(page);
    else await checkEvidence(page,context);
    assert.deepEqual(evidence.errors,[]);
    const allowed = ['GET /api/v2/simulation/review','GET /api/auth/session','GET /api/v2/personal/accounts','GET /api/v2/personal/book',
      'GET /api/v2/personal/review','GET /api/v2/actions','POST /api/v2/personal/review/ask','GET /api/v2/experiments/workday'];
    assert.deepEqual(evidence.requests.filter(x=>!allowed.includes(x)),[]);
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(dir,view+'-'+phase+'.json'), JSON.stringify(evidence,null,2));
    console.log(view,phase,evidence.captures.length,'screens',evidence.steps.length,'steps');
  }
}
main().catch(e=>{ console.error(e); process.exitCode=1; });
