'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require(process.env.GUANSHI_AUDIT_PLAYWRIGHT);

const [origin, view, out] = process.argv.slice(2);
const mobile = view === 'mobile';
const OFFICIAL_NOTICE_URL_RE = /^https?:\/\/news\.10jqka\.com\.cn\/field\/sn\/\d{8}\/\d+\.shtml$/;

async function run() {
  assert.ok(origin && view && out, '需要 origin、view、out 三个参数');
  const browser = await chromium.launch({executablePath: process.env.GUANSHI_AUDIT_CHROME, headless: true});
  try {
    const ctx = await browser.newContext({
      viewport: mobile ? {width: 390, height: 844} : {width: 1440, height: 900},
      hasTouch: mobile,
      isMobile: mobile,
      reducedMotion: 'reduce',
      timezoneId: 'Asia/Shanghai',
    });
    const login = await ctx.request.post(origin + '/api/auth/login', {
      data: {email: 'one@example.com', password: process.env.UI_TEST_PASSWORD},
    });
    assert.equal(login.status(), 200);

    const page = await ctx.newPage();
    const errors = [];
    page.setDefaultTimeout(8000);

    const find = selector => page.locator(selector);
    const click = async selector => {
      const loc = find(selector).first();
      await loc.waitFor({state: 'visible'});
      await loc.evaluate(e => e.scrollIntoView({block: 'center', inline: 'nearest'}));
      return mobile ? loc.tap() : loc.click();
    };
    const selectOpt = async (selector, value) => {
      const loc = find(selector).first();
      await loc.waitFor({state: 'visible'});
      await loc.evaluate(e => e.scrollIntoView({block: 'center', inline: 'nearest'}));
      await loc.selectOption(value);
    };
    const setOpen = async (detailsSel, wantOpen) => {
      const det = find(detailsSel).first();
      await det.waitFor({state: 'visible'});
      const isOpen = await det.evaluate(e => Boolean(e.open));
      if (isOpen !== wantOpen) await click(`${detailsSel} > summary`);
    };
    const waitCount = async (selector, expected, msg) => {
      await page.waitForFunction(
        ({s, n}) => document.querySelectorAll(s).length === n,
        {s: selector, n: expected},
      );
      assert.equal(await find(selector).count(), expected, msg);
    };
    const checkOverflow = async label => {
      const info = await page.evaluate(() => ({
        sw: document.documentElement.scrollWidth,
        iw: window.innerWidth,
      }));
      assert.ok(info.sw <= info.iw, `${label} 横向溢出: scrollWidth=${info.sw} > innerWidth=${info.iw}`);
    };
    const snapshot = async (selector, name) => {
      await find(selector).first().evaluate(e => e.scrollIntoView({block: 'center', inline: 'nearest'}));
      await checkOverflow(name);
      await page.screenshot({path: path.join(out, `${view}-${name}.png`)});
    };

    page.on('pageerror', e => errors.push(e.message));
    page.on('console', msg => { if (msg.type() === 'error') errors.push(msg.text()); });
    page.on('popup', p => { errors.push('意外弹窗 ' + p.url()); p.close().catch(err => errors.push(err.message)); });
    await page.route('**/*', route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.origin !== origin || req.method() !== 'GET') {
        errors.push(`意外请求 ${req.method()} ${url.href}`);
        return route.abort();
      }
      return route.continue();
    });

    // 1. 打开选股并展开「今晚先看」，等待 sh.600519 与集中度/公告区就绪
    await page.goto(origin + '/live.html#screener');
    await click('.tn-panel > summary');
    await find('.tn-list article[data-tn-code="sh.600519"]').waitFor({state: 'visible'});
    await find('[data-hp-account-state="ready"]').waitFor({state: 'attached'});
    await find('[data-hp-section="notices"][data-hp-notice-state="ready"]').waitFor({state: 'attached'});
    const freshness = 'details[data-hr="freshness"]';
    await setOpen(freshness, true);
    const dates = await find(freshness).innerText();
    assert.match(dates, /2026-12-08 收盘资料/);
    assert.match(dates, /本期样本 30 只/);
    assert.match(dates, /沿用 30 只，最早核对于 2026-12-07/);
    assert.match(dates, /8 \/ 60 次/);
    await snapshot(freshness, 'freshness');
    await setOpen(freshness, false);
    await setOpen('details[data-hp-panel]', true);

    // 2. 行业试算：默认不勾选 -> 勾选看金额与占比变化 -> 核对公告与官方链接（不打开外网） -> 取消勾选还原
    const toggleSel = '[data-hp-toggle="sh.600519"]';
    await find(toggleSel).waitFor({state: 'visible'});
    assert.equal(await find(toggleSel).isChecked(), false, '候选默认应不勾选');
    const beforeAcc = await find('[data-hp-account-summary]').innerText();
    assert.match(beforeAcc, /当前无持仓/);
    assert.equal(await find('[data-hp-cash-status]').count(), 0);
    assert.equal(await find('[data-hp-bucket="industry"]').count(), 0);

    await click(toggleSel);
    assert.equal(await find(toggleSel).isChecked(), true, '勾选后应处于选中状态');
    const afterAcc = await find('[data-hp-account-summary]').innerText();
    assert.notEqual(afterAcc, beforeAcc, '勾选候选后账户试算摘要应即时变化');
    assert.match(afterAcc, /勾选买一手共需.*含买费/);
    assert.match(afterAcc, /试算总资产/);
    await find('[data-hp-cash-status="enough"]').waitFor({state: 'visible'});
    assert.match(await find('[data-hp-cash-status="enough"]').innerText(), /预计剩余可用现金/);
    await find('[data-hp-bucket="industry"]').first().waitFor({state: 'visible'});
    const bucketText = await find('[data-hp-bucket="industry"]').first().innerText();
    assert.match(bucketText, /→/);
    assert.match(bucketText, /%/);
    await snapshot('[data-hp-section="portfolio"]', 'portfolio');

    // 关注公告：核对当日新增 1 条与官方链接属性，绝不点击外网链接
    assert.equal(await find('[data-hp-notice-additions]').getAttribute('data-hp-notice-additions'), '1');
    assert.equal(await find('[data-hp-notice-failed]').getAttribute('data-hp-notice-failed'), '0');
    assert.equal(await find('[data-hp-notice-uncovered]').getAttribute('data-hp-notice-uncovered'), '0');
    assert.match(await find('[data-hp-notice-scope="latest-2"]').innerText(), /最新两条/);
    await setOpen('details[data-hp-notice-list]', true);
    await find('[data-hp-notice-code="sh.600519"][data-hp-notice-status="ok"]').waitFor({state: 'visible'});
    const noticeLink = find('[data-hp-notice-list] a[data-hp-notice-link]');
    assert.equal(await noticeLink.count(), 1, '应展示 1 条官方公告链接');
    const href = await noticeLink.getAttribute('href');
    assert.match(href || '', OFFICIAL_NOTICE_URL_RE, '公告链接应严格符合同花顺官方规则');
    assert.equal(await noticeLink.getAttribute('target'), '_blank');
    assert.equal(await noticeLink.getAttribute('rel'), 'noopener noreferrer');
    await snapshot('[data-hp-section="notices"]', 'notices');

    // 取消勾选恢复空仓试算态，并收起当前折叠区
    await click(toggleSel);
    assert.equal(await find(toggleSel).isChecked(), false, '取消勾选后应恢复未选');
    await waitCount('[data-hp-cash-status]', 0, '取消勾选后应清除现金余缺提示');
    await waitCount('[data-hp-bucket="industry"]', 0, '空仓取消勾选后应无行业试算桶');
    assert.match(await find('[data-hp-account-summary]').innerText(), /当前无持仓/);
    await setOpen('details[data-hp-notice-list]', false);
    await setOpen('details[data-hp-panel]', false);

    // 3. 核对质量筛选：默认 candidates(1 只 sh.600519) -> pass(0) -> sample(30) -> candidates(1)
    const qualitySel = 'details[data-hr="quality"]';
    const filterSel = `${qualitySel} select[data-hr-filter]`;
    const stockSel = `${qualitySel} [data-hr-stock]`;
    await setOpen(qualitySel, true);
    await find(filterSel).waitFor({state: 'visible'});
    assert.equal(await find(filterSel).inputValue(), 'candidates');
    await waitCount(stockSel, 1, '默认 candidates 应显示 1 只');
    await find(`${qualitySel} [data-hr-stock="sh.600519"]`).waitFor({state: 'visible'});
    await snapshot(qualitySel, 'quality');

    await selectOpt(filterSel, 'pass');
    await waitCount(stockSel, 0, '财务触发提醒时 pass 筛选应为 0 只');

    await selectOpt(filterSel, 'sample');
    await waitCount(stockSel, 30, 'sample 筛选应显示 30 只');
    await checkOverflow('quality-sample-30');

    await selectOpt(filterSel, 'candidates');
    await waitCount(stockSel, 1, '切回 candidates 应恢复 1 只');
    await find(`${qualitySel} [data-hr-stock="sh.600519"]`).waitFor({state: 'visible'});

    // 4. 核对行业窗口与前瞻空态，核完收起多余详情
    const sectorsSel = 'details[data-hr="sectors"]';
    await setOpen(sectorsSel, true);
    await selectOpt(`${sectorsSel} select[data-hr-window]`, 'five');
    await waitCount(`${sectorsSel} [data-hr-sector]`, 0, '无完整 5 天时 five 窗口行业数应为 0');
    await checkOverflow('sectors-five');
    await setOpen(sectorsSel, false);

    const forwardSel = 'details[data-hr="forward"]';
    await setOpen(forwardSel, true);
    await find(`${forwardSel} [data-hr-empty]`).waitFor({state: 'visible'});
    assert.match(await find(`${forwardSel} [data-hr-empty]`).innerText(), /前瞻/, '前瞻空态应提示没有前瞻样本');
    await checkOverflow('forward-empty');
    await setOpen(forwardSel, false);

    // 5. 从 [data-hr-stock="sh.600519"] a 点进看盘，展开离线证据并核对结论与公告可见
    await click(`${qualitySel} [data-hr-stock="sh.600519"] a`);
    const watchSel = '[data-ht-panel="watch"]';
    await find(`${watchSel}[data-ht-code="sh.600519"]`).waitFor({state: 'visible'});
    await setOpen(watchSel, true);
    await find('[data-hr-verdict]').first().waitFor({state: 'visible'});
    await find('[data-hr-notice]').first().waitFor({state: 'visible'});
    assert.ok((await find('[data-hr-verdict]').first().innerText()).trim().length > 0);
    assert.ok((await find('[data-hr-notice]').first().innerText()).trim().length > 0);
    assert.match(await find(watchSel).innerText(), /年报核对 2026-12-07/);
    await snapshot(watchSel, 'watch');

    // 6. 在原样本上扩出 300 只合成成分，另保留一个成分外样本。真实数据库路径由 PostgreSQL 测试覆盖。
    const briefPath = '/api/v2/hithink/brief';
    const brief = await (await ctx.request.get(origin + briefPath)).json();
    const seed = brief.report.rows[0], example = brief.quality[0];
    for (let i = 0; i < 271; i++) {
      const code = String(603000+i);
      const name = `沪深样本${i}`;
      brief.report.rows.push({...seed, code:code+'.SH', valuations:{...seed.valuations,name},
        years:[],years_as_of:null,errors:{years:'三年年报待补'}});
      brief.quality.push({code:'sh.'+code,name,status:'unknown',reasons:['三年年报待补'],close_fen:example.close_fen});
    }
    brief.shared = true;
    brief.notices = [];
    brief.health.industry_reused = brief.health.years_reused = 29;
    brief.coverage = {index:'hs300', roster_day:'2026-12-08', members:brief.quality.filter((_,i)=>i!==29).map(q=>q.code),
      prices:300, valuations:300, industries:300, years:29, complete:29};
    let briefReads = 0;
    await page.route('**'+briefPath, route => {
      assert.equal(route.request().method(),'GET');
      briefReads++;
      return route.fulfill({json:brief});
    });
    await page.goto(origin + '/live.html#screener');
    await page.reload();
    await setOpen('.tn-panel',true);
    await find('[data-hr-coverage="hs300"]').waitFor({state:'attached'});
    await setOpen(freshness,true);
    assert.match(await find(freshness).innerText(), /齐全 29\/300/);
    assert.match(await find(freshness).innerText(), /收盘价已核对 300\/300/);
    await snapshot(freshness,'index');
    await setOpen(qualitySel,true);
    const reads = briefReads;
    await selectOpt(filterSel,'hs300');
    await waitCount(stockSel,20);
    await click('[data-hr-load-more]');
    await waitCount(stockSel,40);
    await selectOpt(filterSel,'extra');
    await waitCount(stockSel,1);
    await selectOpt(filterSel,'candidates');
    await find('[data-hr-search]').fill('603270');
    assert.equal(await find(filterSel).inputValue(),'hs300');
    await waitCount(stockSel,1);
    assert.match(await find(stockSel).innerText(),/沪深样本270[\s\S]*三年年报待补/);
    await find('[data-hr-search]').fill('沪深样本270');
    await waitCount(stockSel,1);
    await snapshot(qualitySel,'index-search');
    await find('[data-hr-search]').fill('');
    assert.equal(await find(filterSel).inputValue(),'candidates');
    assert.equal(briefReads,reads,'翻页和搜索只读本地缓存');
    await find('[data-hr-search]').fill('600519');
    await click(`${qualitySel} [data-hr-stock="sh.600519"] a`);
    await find(`${watchSel}[data-ht-code="sh.600519"]`).waitFor({state:'visible'});
    await setOpen(watchSel,true);
    await checkOverflow('index-to-watch');
    assert.deepEqual(errors, []);
    console.log(view, 'ok');
  } finally {
    await browser.close();
  }
}

run().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
