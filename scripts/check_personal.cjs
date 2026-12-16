'use strict';
const assert = require('node:assert/strict');
const {checkContextTour} = require('./tour_checks.cjs');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);
const [origin, view, dir, phase, actionId] = process.argv.slice(2);
const touch = view === 'mobile';
const viewport = touch ? {width:390, height:844} : {width:1440, height:900};
const evidence = {phase, view, viewport, captures: [], requests: [], errors: [], expectedErrors: []};
const home = origin + '/live.html';
const base = origin + '/api/v2/personal/';
const activate = loc => touch ? loc.tap() : loc.press('Enter');

async function capture(page, label, query) {
  const file = `${view}-${phase}-${evidence.captures.length + 1}-${label}.png`;
  const target = page.locator(query).first();
  await target.waitFor();
  await target.evaluate(el => el.scrollIntoView({block:'center', behavior:'instant'}));
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), label);
  assert.ok([home+'#personal', home+'#actions?id='+actionId].includes(page.url()));
  await page.screenshot({path:path.join(dir, file)});
  evidence.captures.push(file);
}

async function login(context, alias) {
  const res = await context.request.post(origin+'/api/auth/login', {data:{email:alias+'@example.com',
    password: process.env.UI_TEST_PASSWORD}, maxRedirects:0});
  assert.equal(res.status(), 200);
}

async function post(page, selector, endpoint) {
  const response = page.waitForResponse(base+endpoint);
  await activate(page.locator(selector).first());
  const res = await response;
  assert.equal(res.status(), 200, endpoint);
  return res.json();
}

async function create(page, alias) {
  const input = page.locator('#pr-alias');
  if (!await input.isVisible()) await activate(page.locator('#pr-new summary'));
  await input.fill(alias);
  const result = await post(page, '#pr-add', 'accounts');
  assert.equal(result.account.alias, alias);
  await page.locator(`#pr-book[data-alias="${alias}"]`).waitFor();
  return result.account.id;
}

async function entry(page) {
  await page.goto(home+'#personal');
  await page.locator('#screen[aria-busy=false]').waitFor();
  assert.ok(!evidence.requests.some(r => r.includes('bootstrap')), '个人记录不可加载模拟账户');
  await capture(page, 'new', '#pr-new');
  await page.locator('#pr-alias').fill('未提交的别名');
  await checkContextTour(page,activate,evidence,['[data-trade-tab=personal]','#pr-alias','#pr-import-start']);
  assert.equal(await page.locator('#pr-new').evaluate(el=>el.open),true);
  await activate(page.locator('#pr-new summary'));
  await checkContextTour(page,activate,evidence,['[data-trade-tab=personal]','#pr-new > summary','#pr-import-start']);
  assert.equal(await page.locator('#pr-new').evaluate(el=>el.open),false);
  assert.equal(await page.locator('#pr-alias').inputValue(),'未提交的别名');
  await activate(page.locator('#pr-import-start'));
  await activate(page.locator('#choice-real'));
  await page.locator('#pr-alias:focus').waitFor();
  await create(page, '通勤账户');
  await page.locator('#pr-import[open]').waitFor();
  await activate(page.locator('#pr-import > summary'));
  await activate(page.locator('.lesson-replay'));
  for(let step=0;step<2;step++) await activate(page.locator('.lesson-coach [data-next]'));
  await activate(page.locator('#pr-import > summary[data-tour-focus]'));
  await page.locator('#import-choice').waitFor();
  assert.equal(await page.locator('.lesson-coach,.lesson-ring,[data-tour-focus]').count(),0,'导入弹窗不能被教学遮挡');
  await activate(page.locator('#choice-real'));
  await page.locator('#pr-import[open]').waitFor();
  const names = await page.locator('.trade-subnav').innerText();
  for (const mode of ['手动模拟盘','自动量化舱','实盘交割记账']) assert.ok(names.includes(mode));
}

const heading='日期,时间,方向,市场,证券代码,委托编号,成交编号,股数,成交价,成交额,佣金,过户费,印花税,其他费用,费用合计,净发生额';
const buy='2026-12-09,10:01:00,买入,沪A,600036,A01,F01,100,10.00,1000.00,,,,,1.67,-1001.67';

async function choose(page, alias) {
  await page.locator('#pr-account').selectOption({label:alias});
  await page.locator(`#pr-book[data-alias="${alias}"]`).waitFor();
}

async function openImport(page) {
  const raw=page.locator('#pr-text');
  if (!await raw.isVisible()) {
    await activate(page.locator('#pr-import > summary'));
    await activate(page.locator('#choice-real'));
  }
  return raw;
}

async function preview(page, text) {
  const raw=await openImport(page);
  if (text !== undefined) await raw.fill(text);
  const result=await post(page,'#pr-preview','preview');
  await page.locator('#pr-review').waitFor();
  return result;
}

async function verifyProfit(page, value) {
  await page.locator('#pr-realized').filter({hasText:value}).waitFor();
  assert.equal(await page.locator('[data-personal-trade]').count(),3);
  await capture(page,value,'#pr-summary');
}

async function record(page) {
  await page.goto(home+'#actions?id='+actionId);
  await page.locator('[data-decision=pending_reconcile]').waitFor();
  const start=Date.now();
  await activate(page.locator('[data-decision=pending_reconcile]'));
  await activate(page.locator('#ac-report'));
  await page.locator('#pr-report #pr-code').waitFor();
  assert.equal(await page.locator('#pr-code').inputValue(),'600036');
  assert.equal(await page.locator('#pr-price').inputValue(),'');
  assert.equal(await page.locator('#pr-quantity').inputValue(),'');
  assert.equal(await page.locator('#pr-date').inputValue(),'2026-12-09');
  await capture(page,'report-form','#pr-report');
  await page.locator('#pr-side').selectOption('buy');
  await post(page,'#pr-save-report','report');
  await page.locator('[data-report=reported]').waitFor();
  evidence.automatedMs=Date.now()-start;
  evidence.steps=['我已在券商操作','登记个人记录','选买入','保存自报'];
  assert.equal(await page.locator('[data-personal-trade]').count(),0);
  await capture(page,'report-only','[data-report=reported]');
  await activate(page.locator('[data-edit-report]').first());
  await page.locator('#pr-status').selectOption('partial');
  await page.locator('#pr-quantity').fill('300');
  await post(page,'#pr-save-report','report');
  await page.locator('[data-report=partial]').waitFor();
  await create(page,'另一账户');
  for (const encoding of ['utf-8-sig','gb18030']) {
    const bytes=Array.from(fs.readFileSync(encoding+'.csv'));
    await openImport(page);
    await page.locator('#pr-file').evaluate((node, bytes) => {
      const transfer=new DataTransfer();
      transfer.items.add(new File([new Uint8Array(bytes)],'脱敏.csv',{type:'text/csv'}));
      node.files=transfer.files;
      node.dispatchEvent(new Event('change',{bubbles:true}));
    },bytes);
    await page.locator('#pr-file-status').filter({hasText:encoding==='gb18030'?'GB18030':'UTF-8'}).waitFor();
    const parsed=await preview(page);
    assert.equal(parsed.items[0].code,'sz.000001');
    assert.equal(parsed.items[0].price,'10.01');
    await capture(page,encoding,'#pr-review');
    await activate(page.locator('#pr-cancel'));
    assert.equal(await page.locator('#pr-review').count(),0);
  }
  const malformed=await preview(page, heading+'\n'+buy.replace('买入','错误'));
  assert.ok(malformed.errors.length);
  assert.equal(await page.locator('#pr-confirm:enabled').count(),0);
  await capture(page,'bad-direction','#pr-review');
  const raw=await openImport(page);
  await page.locator('#pr-kind').selectOption('snapshot');
  await page.locator('#pr-as-at').fill('2026-12-08T16:00');
  await page.locator('#pr-basis').selectOption('unknown');
  await preview(page,'000001 300');
  await raw.fill('000001 200');
  assert.equal(await page.locator('#pr-confirm:enabled').count(),0);
  await preview(page,'000001 300');
  await post(page,'#pr-confirm','confirm');
  // 导入前的空账同样显示“未知”，先等新凭证实际呈现。
  await page.locator('#pr-entries [data-entry]').filter({hasText:'持仓 300 股'}).waitFor();
  await page.locator('#pr-realized').filter({hasText:'未知'}).waitFor();
  await capture(page,'unknown','#pr-summary');
  const unnumbered=buy.replace('F01','');
  const pair=[heading,unnumbered,unnumbered].join('\n');
  const check=await preview(page,pair);
  assert.deepEqual(check.items.map(row=>row.classification), ['unidentified','unidentified']);
  assert.ok(await page.locator('#pr-confirm').isDisabled());
  await page.locator('#pr-accept-unidentified').check();
  await capture(page,'same-second','#pr-review');
  await post(page,'#pr-confirm','confirm');
  await page.locator('[data-personal-trade]').nth(1).waitFor();
  const reimport=await preview(page,pair);
  assert.deepEqual(reimport.items.map(row=>row.classification),['duplicate','duplicate']);
  assert.equal(await page.locator('[data-personal-trade]').count(),2);
  await activate(page.locator('#pr-cancel'));
  await choose(page,'通勤账户');
  assert.equal(await page.locator('[data-personal-trade]').count(),0);
  await openImport(page);
  await activate(page.locator('#pr-example'));
  const original=await raw.inputValue();
  const result=await preview(page);
  assert.deepEqual(result.items.map(row=>row.fee_fen),[166,335,660]);
  assert.deepEqual(result.items.map(row=>row.net_cash_fen),[-100166,-202335,314340]);
  assert.equal(result.items[0].code,'sh.600036');
  await capture(page,'mapping','#pr-review');
  await choose(page,'另一账户');
  assert.equal(await page.locator('#pr-review').count(),0);
  await choose(page,'通勤账户');
  await preview(page,original.replaceAll(',','\t'));
  await post(page,'#pr-confirm','confirm');
  await verifyProfit(page,'118.39');
  const duplicate=await preview(page,original);
  assert.ok(duplicate.items.every(r=>r.classification==='duplicate'));
  await capture(page,'duplicate','#pr-review');
  await activate(page.locator('#pr-cancel'));
  const assign = page.locator('[data-match]').first();
  await activate(assign.locator('summary'));
  await assign.locator('select').selectOption({index:1});
  await assign.locator('input').fill('50');
  await post(page,'[data-link]','link');
  await page.locator('[data-unlink]').waitFor();
  await capture(page,'partial-link','[data-unlink]');
  await post(page,'[data-unlink]','unlink');
  await page.locator('[data-unlink]').waitFor({state:'detached'});
  await verifyProfit(page,'118.39');
}

async function correction(page,context) {
  await page.goto(home+'#personal');
  await page.locator('#pr-account').waitFor();
  await choose(page,'通勤账户');
  await verifyProfit(page,'118.39');
  const approved=await preview(page,heading+'\n'+buy);
  assert.equal(approved.items[0].classification,'conflict');
  assert.ok(await page.locator('#pr-confirm').isDisabled());
  await capture(page,'conflict','#pr-review');
  await page.locator('#pr-accept-conflicts').check();
  await post(page,'#pr-confirm','confirm');
  await verifyProfit(page,'118.38');
  await page.locator('#pr-as-of').fill('2026-12-11T10:00');
  const book = url => url.href.startsWith(base+'book?') && url.searchParams.has('as_of');
  let release;
  const held = new Promise(resolve=>{release=resolve;});
  await page.route(book,async route=>{
    await held;
    await route.fulfill({status:400,json:{error:'测试回看加载失败'}});
  },{times:1});
  await activate(page.locator('#pr-history-query'));
  await page.locator('#pr-body > [role=status]').waitFor();
  await activate(page.locator('.lesson-replay'));
  assert.match(await page.locator('#toast').innerText(),/请等页面载入/);
  assert.equal(await page.locator('.lesson-coach').count(),0);
  release();
  await page.locator('#pr-retry').waitFor();
  await checkContextTour(page,activate,evidence,['#pr-account','#pr-error','#pr-retry']);
  assert.equal(await page.locator('#toast').filter({hasText:/请等页面载入/}).isVisible(),false);
  await activate(page.locator('#pr-retry'));
  await verifyProfit(page,'118.39');
  assert.equal(await page.locator('#pr-confirm, #pr-add, #pr-delete, #pr-import-start:visible').count(),0);
  const cutoff = await page.locator('#pr-as-of').inputValue();
  await checkContextTour(page,activate,evidence,['#pr-as-of','#pr-realized','#pr-current']);
  assert.equal(await page.locator('#pr-as-of').inputValue(),cutoff);
  assert.match(await page.locator('#pr-realized').innerText(),/118\.39/);
  await activate(page.locator('#pr-current'));
  await verifyProfit(page,'118.38');
  await checkContextTour(page,activate,evidence,['[data-trade-tab=personal]','#pr-account','#pr-import > summary']);
  const exported=page.waitForResponse(r=>r.url().startsWith(base+'export'));
  const download=new Promise(resolve=>page.on('download',resolve));
  await activate(page.locator('#pr-export'));
  const {csv}=await (await exported).json();
  assert.ok(csv.includes('600036'));
  assert.ok(!csv.includes('F01'));
  await download;
  fs.writeFileSync(path.join(dir,view+'-export.csv'), csv);
  await activate(page.locator('[data-revoke] summary').first());
  await page.locator('[data-revoke] input').first().fill('原行有误');
  await post(page,'[data-revoke] button','revoke');
  await page.locator('[data-personal-trade]').nth(2).waitFor({state:'detached'});
  await capture(page,'revoked','#pr-summary');
  await post(page,'#pr-delete','delete');
  await page.locator('#pr-delete-confirm').waitFor();
  await capture(page,'delete-preview','#pr-delete-preview');
  await activate(page.locator('#pr-delete-cancel'));
  await post(page,'#pr-delete','delete');
  await post(page,'#pr-delete-confirm','delete');
  await page.locator('#pr-receipt').waitFor();
  await capture(page,'deleted','#pr-receipt');
  assert.equal(await page.locator('#pr-account option').count(),1);
  assert.equal(await page.locator('#pr-account option').innerText(),'另一账户');
  await login(context,'two');
  await page.reload();
  await page.locator('#pr-add').waitFor();
  assert.equal(await page.locator('#pr-account').count(),0);
  assert.doesNotMatch(await page.locator('#screen').innerText(), /通勤账户|另一账户/);
  await capture(page,'other-user','#pr-new');
  await create(page,'余额核对');
  for (const [day,cash] of [['01','1000'],['02','990'],['03','1000']]) {
    await activate(page.locator('#pr-check'));
    await page.locator('#pr-at').fill('2026-12-'+day+'T15:00');
    await page.locator('#pr-cash').fill(cash);
    await page.locator('#pr-source').fill('合成收盘余额');
    await post(page,'#pr-save-check','checkpoint');
    await page.locator('#pr-save-check').waitFor({state:'hidden'});
  }
  await page.goto(home+'#actions');
  const item = page.locator('[data-check="1"]');
  await item.waitFor();
  assert.match(await item.innerText(),/余额核对.*\+1000 分/);
  await activate(item);
  await page.locator('#pr-checks[open]').waitFor();
  assert.match(await page.locator('[data-source]:focus').innerText(),/2026-12-03/);
  await capture(page,'balance-source','#pr-checks');
  await page.goBack();
  await item.waitFor();
  assert.ok(await item.evaluate(el => document.activeElement === el));
  evidence.returnFocus = await item.innerText();
}

async function main() {
  assert.match(origin,/^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({executablePath:process.env.GUANSHI_AUDIT_CHROME, headless:true, timeout:20000});
  try {
    const context = await browser.newContext({viewport, isMobile:touch, hasTouch:touch, reducedMotion:'reduce'});
    await context.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    await login(context, 'one');
    const page = await context.newPage();
    page.setDefaultTimeout(8500);
    page.on('request', req => {
      const name = new URL(req.url()).pathname;
      if (name.startsWith('/api/')) evidence.requests.push(req.method()+' '+name);
    });
    page.on('pageerror', error => evidence.errors.push(error.message));
    page.on('console', msg => {
      if (msg.type() !== 'error') return;
      if (msg.location().url.startsWith(base) && /400|404/.test(msg.text())) evidence.expectedErrors.push(msg.text());
      else evidence.errors.push(msg.text());
    });
    if (phase === 'entry') await entry(page);
    else if (phase === 'record') await record(page);
    else await correction(page, context);
    assert.deepEqual(evidence.errors, []);
    const forbidden = evidence.requests.filter(r => !/^(?:GET \/api\/auth\/session|(?:GET|POST) \/api\/v2\/(?:actions|personal)(?:\/|$))/.test(r));
    assert.deepEqual(forbidden, []);
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(dir, `${view}-${phase}.json`),JSON.stringify(evidence,null,2));
    console.log(view, phase, evidence.captures.length, 'screens', evidence.errors.length, 'errors');
  }
}
main().catch(e => { console.error(e); process.exitCode=1; });
