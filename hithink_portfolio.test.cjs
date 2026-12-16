'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

const HithinkPortfolio = require('./hithink_portfolio.js');

/* 最小纯内存假 DOM（零 HTML 解析、仅安全节点操作） */
function createFakeDocument() {
  class FakeElement {
    constructor(tagName, ownerDocument) {
      this.tagName = tagName.toUpperCase();
      this.nodeType = 1;
      this.ownerDocument = ownerDocument;
      this.children = [];
      this.parentNode = null;
      this.attributes = new Map();
      this._text = '';
      this.checked = false;
      this.disabled = false;
      this.open = false;
      this.onchange = null;
    }
    get className() { return this.attributes.get('class') || ''; }
    set className(v) { this.attributes.set('class', String(v || '')); }
    get href() { return this.attributes.get('href') || ''; }
    set href(v) { this.attributes.set('href', String(v || '')); }
    get target() { return this.attributes.get('target') || ''; }
    set target(v) { this.attributes.set('target', String(v || '')); }
    get rel() { return this.attributes.get('rel') || ''; }
    set rel(v) { this.attributes.set('rel', String(v || '')); }
    get textContent() {
      if (this.children.length === 0) return this._text;
      return this.children.map(c => c.textContent).join('');
    }
    set textContent(v) {
      this.children = [];
      this._text = v === null || v === undefined ? '' : String(v);
    }
    setAttribute(k, v) { this.attributes.set(k, String(v)); }
    getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
    hasAttribute(k) { return this.attributes.has(k); }
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    }
    append(...nodes) { for (const n of nodes) this.appendChild(n); }
    replaceChildren(...nodes) {
      this.children = [];
      this._text = '';
      for (const n of nodes) this.appendChild(n);
    }
    matches(sel) {
      const m = /^([a-z0-9]*)?(\[([a-z0-9-]+)(?:="([^"]*)")?\])?$/i.exec(sel.trim());
      if (!m) return false;
      const [, tag, , attr, val] = m;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      if (attr) {
        if (!this.hasAttribute(attr)) return false;
        if (val !== undefined && this.getAttribute(attr) !== val) return false;
      }
      return true;
    }
    querySelectorAll(sel) {
      const out = [];
      const walk = node => {
        for (const c of node.children) {
          if (c.matches(sel)) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  }
  const doc = {
    createElement: tag => new FakeElement(tag, doc),
  };
  doc.body = new FakeElement('body', doc);
  return doc;
}

function makeReport(rows) {
  const byCode = new Map();
  for (const r of rows) byCode.set(r.canonCode, r);
  return {observedAt: '2026-12-16 15:00:00', observedDate: '2026-12-16', byCode, rows};
}

test('安全红线与规模核验：零危险 API、不联网、不持久化、JS 控制在 300 行内', () => {
  const src = readFileSync(join(__dirname, 'hithink_portfolio.js'), 'utf8');
  const css = readFileSync(join(__dirname, 'hithink_portfolio.css'), 'utf8');
  for (const bad of [
    'innerHTML', 'outerHTML', 'insertAdjacentHTML', 'DOMParser',
    'eval(', 'new Function', 'fetch(', 'XMLHttpRequest',
    'localStorage', 'sessionStorage', 'indexedDB', 'document.cookie',
  ]) {
    assert.equal(src.includes(bad), false, `禁止出现 ${bad}`);
  }
  const lines = src.trimEnd().split('\n').length;
  assert.ok(lines <= 300, `JS 行数 ${lines} 应不超过 300 行`);
  assert.match(css, /var\(--surface\)/);
  assert.match(css, /var\(--border\)/);
  assert.match(css, /overflow-wrap:anywhere/);
});

test('分精度与买费灵敏度：最低金额已含买费不重复扣费、分母总资产减买费、1 分超现金即不可执行', () => {
  const report = makeReport([
    {canonCode: 'sh.600519', name: '贵州茅台', industry: {code: '881173.TI', name: '白酒'}},
  ]);

  // 1) 现金刚好覆盖 minimum_fen（100.05 元 = 10005 分，含 5 分买费），不重复计费
  const exactRes = HithinkPortfolio.analyzePortfolio({
    report,
    account: {summary: {total_assets: 100.05, available_cash: 100.05, valuation_degraded: false}, positions: []},
    items: [{code: 'sh.600519', name: '贵州茅台', minimum_fen: 10005, fee_fen: 5, price: 1.0, lot: 100}],
    selectedCodes: ['sh.600519'],
  });
  assert.equal(exactRes.cashStatus, 'enough');
  assert.equal(exactRes.selectedCashNeedFen, 10005);
  assert.equal(exactRes.selectedFeeFen, 5);
  assert.equal(exactRes.addedGrossFen, 10000);
  assert.equal(exactRes.remainingCashFen, 0);
  assert.equal(exactRes.postTotalAssetsFen, 10000);
  assert.equal(exactRes.buckets[0].afterFen, 10000);
  assert.equal(exactRes.verifiable, true);

  // 2) 可用现金少 1 分（100.04 元 = 10004 分）：必须判定超现金、不得报可执行
  const shortRes = HithinkPortfolio.analyzePortfolio({
    report,
    account: {summary: {total_assets: 100.04, available_cash: 100.04, valuation_degraded: false}, positions: []},
    items: [{code: 'sh.600519', name: '贵州茅台', minimum_fen: 10005, fee_fen: 5, price: 1.0, lot: 100}],
    selectedCodes: ['sh.600519'],
  });
  assert.equal(shortRes.cashStatus, 'insufficient');
  assert.equal(shortRes.shortfallFen, 1);

  // 3) 分母总资产减买费灵敏度：总资产 10,000 元，买一手含费 5,000 元（其中买费 1,000 元，新增净市值 4,000 元）
  //    分母应为 10,000 - 1,000 = 9,000 元，占比应为 4,000 / 9,000 = 44.4%（非 50.0% 或 40.0%）
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  HithinkPortfolio.render(host, {
    report,
    account: {summary: {total_assets: 10000, available_cash: 10000, valuation_degraded: false}, positions: []},
    items: [{code: 'sh.600519', name: '贵州茅台', minimum_fen: 500000, fee_fen: 100000, price: 40, lot: 100}],
    watchlist: [],
    notices: [],
    day: '2026-12-16',
  });
  const cb = host.querySelector('[data-hp-toggle="sh.600519"]');
  assert.equal(cb.checked, false, '候选默认必须不勾选');
  cb.checked = true;
  cb.onchange();
  assert.match(host.querySelector('[data-hp-bucket="industry"]').textContent, /44\.4%/);
  assert.match(host.querySelector('[data-hp-account-summary]').textContent, /试算总资产 ¥9,000\.00/);
  assert.match(host.querySelector('[data-hp-cash-status="enough"]').textContent, /¥5,000\.00/);

  // 4) 冻结资金隔离：总资产 100,000（含 50,000 持仓 + 40,000 冻结 + 10,000 可用），买 15,005 元应判超现金
  const frozenRes = HithinkPortfolio.analyzePortfolio({
    report,
    account: {
      summary: {total_assets: 100000, available_cash: 10000, valuation_degraded: false},
      positions: [{code: 'sh.600519', name: '贵州茅台', market_value: 50000, valuation_status: 'live', quantity: 100}],
    },
    items: [{code: 'sh.600519', name: '贵州茅台', minimum_fen: 1500500, fee_fen: 500, price: 150, lot: 100}],
    selectedCodes: ['sh.600519'],
  });
  assert.equal(frozenRes.cashStatus, 'insufficient');
  assert.equal(frozenRes.shortfallFen, 500500);
  assert.equal(frozenRes.postTotalAssetsFen, 9999500);

  // 5) 合法零买费放行；非法候选（fee >= minimum 或缺失）在界面禁用且不伪造 0
  const zeroFeeRes = HithinkPortfolio.analyzePortfolio({
    report,
    account: {summary: {total_assets: 10000, available_cash: 10000, valuation_degraded: false}, positions: []},
    items: [
      {code: 'sh.600519', name: '贵州茅台', minimum_fen: 10000, fee_fen: 0, price: 1, lot: 100},
      {code: 'sz.000858', name: '坏金额股', minimum_fen: 500, fee_fen: 500, price: 5, lot: 100},
    ],
    selectedCodes: ['sh.600519', 'sz.000858'],
  });
  assert.deepEqual(zeroFeeRes.selectedCodes, ['sh.600519']);
  assert.equal(zeroFeeRes.selectedFeeFen, 0);
  assert.equal(zeroFeeRes.candidates[1].valid, false);
});

test('默认不勾选、实时勾选更新、同股新增合并、同行业聚合与缺账户不报空仓', () => {
  const report = makeReport([
    {canonCode: 'sh.600519', name: '贵州茅台', industry: {code: '881173.TI', name: '白酒'}},
    {canonCode: 'sz.000858', name: '五粮液', industry: {code: '881173.TI', name: '白酒'}},
    {canonCode: 'sh.600036', name: '招商银行', industry: {code: '881155.TI', name: '银行'}},
  ]);
  const account = {
    summary: {total_assets: 100000, available_cash: 50000, valuation_degraded: false},
    positions: [
      {code: 'sh.600519', name: '贵州茅台', market_value: 30000, valuation_status: 'live', quantity: 100},
      {code: 'sh.600036', name: '招商银行', market_value: 20000, valuation_status: 'live', quantity: 500},
    ],
  };
  const items = [
    {code: 'sh.600519', name: '贵州茅台', minimum_fen: 1000500, fee_fen: 500, price: 100, lot: 100},
    {code: 'sz.000858', name: '五粮液', minimum_fen: 4500500, fee_fen: 500, price: 450, lot: 100},
  ];
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  HithinkPortfolio.render(host, {report, items, account, watchlist: [], notices: [], day: '2026-12-16'});

  // 默认全部不勾选
  const cbs = host.querySelectorAll('[data-hp-toggle]');
  assert.equal(cbs.length, 2);
  assert.equal(cbs.every(cb => cb.checked === false), true);
  assert.match(host.querySelector('[data-hp-industry-code="881173.TI"]').textContent, /白酒 · 1 只/);
  assert.match(host.querySelector('[data-hp-industry-code="881173.TI"]').textContent, /30\.0%/);
  assert.equal(host.querySelector('[data-hp-cash-status]'), null);

  // 勾选已有同股贵州茅台：合并为 1 只，市值 30,000 -> 40,000，分母 99,995，占比 30.0% -> 40.0%
  const cbMt = host.querySelector('[data-hp-toggle="sh.600519"]');
  cbMt.checked = true;
  cbMt.onchange();
  const baijiu = host.querySelector('[data-hp-industry-code="881173.TI"]');
  assert.match(baijiu.textContent, /白酒 · 1 只/);
  assert.match(baijiu.textContent, /加仓合并/);
  assert.match(baijiu.textContent, /¥30,000\.00 → ¥40,000\.00/);
  assert.match(baijiu.textContent, /30\.0% → 40\.0%/);
  assert.equal(host.querySelector('[data-hp-cash-status="enough"]') !== null, true);

  // 再勾选同业五粮液：白酒变为 2 只，总需求 55,010 元 > 可用现金 50,000 元，报超现金不可执行
  const cbWl = host.querySelector('[data-hp-toggle="sz.000858"]');
  cbWl.checked = true;
  cbWl.onchange();
  assert.match(host.querySelector('[data-hp-industry-code="881173.TI"]').textContent, /白酒 · 2 只/);
  const overEl = host.querySelector('[data-hp-cash-status="insufficient"]');
  assert.ok(overEl);
  assert.match(overEl.textContent, /超出现有可用现金 ¥5,010\.00，当前不可执行/);
  assert.match(host.querySelector('[data-hp-summary]').textContent, /超现金/);

  // 取消勾选五粮液与茅台：即时恢复初始态
  cbWl.checked = false; cbWl.onchange();
  cbMt.checked = false; cbMt.onchange();
  assert.match(host.querySelector('[data-hp-industry-code="881173.TI"]').textContent, /白酒 · 1 只/);
  assert.equal(host.querySelector('[data-hp-cash-status]'), null);

  // 无法读取账户（account === null）：严禁报空仓
  const hostNull = doc.createElement('div');
  HithinkPortfolio.render(hostNull, {report, items, account: null, watchlist: null, notices: null, day: '2026-12-16'});
  assert.equal(hostNull.querySelector('[data-hp-account-state="unavailable"]') !== null, true);
  assert.match(hostNull.querySelector('[data-hp-unverifiable="account"]').textContent, /不按空仓处理/);
  assert.doesNotMatch(hostNull.querySelector('[data-hp-summary]').textContent, /空仓/);
});

test('旧估值、持仓不齐、ETF 与未知金额单列、绝不猜行业', () => {
  const report = makeReport([
    {canonCode: 'sh.600519', name: '贵州茅台', industry: {code: '881173.TI', name: '白酒'}},
  ]);

  // 1) ETF 单列：全部 A 股行业已知 + live 估值 + ETF 持仓 => 仍可完整核验
  const etfOk = HithinkPortfolio.analyzePortfolio({
    report,
    account: {
      summary: {total_assets: 100000, available_cash: 30000, valuation_degraded: false},
      positions: [
        {code: 'sh.600519', name: '贵州茅台', market_value: 50000, valuation_status: 'live', quantity: 100},
        {code: 'sh.510300', name: '沪深300ETF', market_value: 20000, valuation_status: 'live', quantity: 5000},
      ],
    },
  });
  assert.equal(etfOk.verifiable, true);
  assert.equal(etfOk.buckets.find(b => b.kind === 'etf').afterFen, 2000000);
  assert.equal(etfOk.buckets.find(b => b.kind === 'industry').afterFen, 5000000);

  // 2) A 股持仓不在报告内（即使 position 自带 industry 字段也绝不猜行业）=> 未知行业单列且不可完整核验
  const doc = createFakeDocument();
  const hostCov = doc.createElement('div');
  HithinkPortfolio.render(hostCov, {
    report,
    account: {
      summary: {total_assets: 100000, available_cash: 20000, valuation_degraded: false},
      positions: [
        {code: 'sh.600519', name: '贵州茅台', market_value: 50000, valuation_status: 'live', quantity: 100},
        {code: 'sz.300750', name: '宁德时代', industry: '电池猜测值', market_value: 30000, valuation_status: 'live', quantity: 100},
      ],
    },
    items: [],
    watchlist: [],
    notices: [],
    day: '2026-12-16',
  });
  assert.ok(hostCov.querySelector('[data-hp-unverifiable="coverage"]'));
  const unkIndEl = hostCov.querySelector('[data-hp-bucket="unknown-industry"]');
  assert.ok(unkIndEl);
  assert.match(unkIndEl.textContent, /宁德时代/);
  assert.doesNotMatch(unkIndEl.textContent, /电池猜测值/);

  // 3) 旧估值（stale）+ 未知金额（unpriced / null）+ 同股加仓不把未知金额当 0
  const hostDeg = doc.createElement('div');
  HithinkPortfolio.render(hostDeg, {
    report,
    account: {
      summary: {total_assets: 100000, available_cash: 30000, valuation_degraded: true},
      positions: [
        {code: 'sh.600519', name: '贵州茅台', market_value: 40000, valuation_status: 'stale', quantity: 100},
        {code: 'sz.000858', name: '五粮液', market_value: null, valuation_status: 'unpriced', quantity: 100},
        {code: 'sz.159915', name: '创业板ETF', market_value: 15000, valuation_status: 'live', quantity: 5000},
      ],
    },
    items: [{code: 'sz.000858', name: '五粮液', minimum_fen: 1000500, fee_fen: 500, price: 100, lot: 100}],
    watchlist: [],
    notices: [],
    day: '2026-12-16',
  });
  assert.ok(hostDeg.querySelector('[data-hp-unverifiable="valuation"]'));
  assert.match(hostDeg.querySelector('[data-hp-industry-code="881173.TI"]').textContent, /旧估值/);
  assert.match(hostDeg.querySelector('[data-hp-industry-code="881173.TI"]').textContent, /占比 —（不可核验）/);
  const unkAmtEl = hostDeg.querySelector('[data-hp-bucket="unknown-amount"]');
  assert.ok(unkAmtEl);
  assert.match(unkAmtEl.textContent, /金额 —/);
  assert.doesNotMatch(unkAmtEl.textContent, /¥0\.00/);
  assert.ok(hostDeg.querySelector('[data-hp-bucket="etf"]'));

  // 勾选未知金额同股加仓：合并后仍留在未知金额单列，不把缺失市值伪造为 0
  const cbUnk = hostDeg.querySelector('[data-hp-toggle="sz.000858"]');
  cbUnk.checked = true;
  cbUnk.onchange();
  assert.match(hostDeg.querySelector('[data-hp-bucket="unknown-amount"]').textContent, /五粮液\(加仓合并\)/);
  assert.match(hostDeg.querySelector('[data-hp-bucket="unknown-amount"]').textContent, /金额 —/);

  // 4) 异常口径（现金+持仓 > 总资产）与非 live 零市值持仓均必须判不可核验且不把缺值当 0
  const badAcc = HithinkPortfolio.analyzePortfolio({
    report,
    account: {
      summary: {total_assets: 50000, available_cash: 30000, valuation_degraded: false},
      positions: [
        {code: 'sh.600519', name: '贵州茅台', market_value: 40000, valuation_status: 'live', quantity: 100},
        {code: 'sz.000858', name: '五粮液', market_value: 0, valuation_status: 'missing', quantity: 100},
      ],
    },
  });
  assert.equal(badAcc.verifiable, false);
  assert.equal(badAcc.valuationUnverifiable, true);
  assert.equal(badAcc.buckets.find(b => b.kind === 'unknown-amount').items[0].code, 'sz.000858');
});

test('关注公告变化：仅自选或持仓交集、未覆盖数、初次基线、失败非零、仅最新两条范围与官方链接校验', () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  HithinkPortfolio.render(host, {
    report: null,
    items: [],
    account: {
      summary: {total_assets: 100000, available_cash: 50000, valuation_degraded: false},
      positions: [
        {code: 'sh.600519', name: '贵州茅台', market_value: 30000, valuation_status: 'live', quantity: 100},
        {code: 'sh.600036', name: '招商银行', market_value: 20000, valuation_status: 'live', quantity: 500},
      ],
    },
    watchlist: [
      {code: 'sh.600519', name: '贵州茅台'},
      {code: 'sz.000858', name: '五粮液'},
      {code: 'sz.300750', name: '宁德时代'},
    ],
    notices: [
      {
        code: 'sh.600519',
        status: 'ok',
        checked_at: '2026-12-16 15:05:00',
        additions: [
          {date: '2026-12-16', title: '中期分红实施公告', url: 'https://news.10jqka.com.cn/field/sn/20261216/987654.shtml'},
          {date: '2026-12-15', title: '恶意<img src=x onerror=alert(1)>', url: 'https://news.10jqka.com.cn/field/sn/20261215/111.shtml?evil=1'},
          {date: '2026-12-14', title: '脚本伪链', url: 'javascript:alert(1)'},
        ],
      },
      {code: 'sh.600036', status: 'failed', checked_at: '2026-12-16 15:05:00', additions: []},
      {code: 'sz.000858', status: 'baseline', checked_at: '2026-12-15 15:05:00', additions: [{date: '2026-12-15', title: '基线不应计新增', url: null}]},
      // 不在自选也不在持仓的标的：必须被交集过滤掉
      {code: 'sh.601318', status: 'ok', checked_at: '2026-12-16 15:05:00', additions: [{date: '2026-12-16', title: '无关标的公告', url: null}]},
      {code: 'sz.000001', status: 'failed', checked_at: '2026-12-16 15:05:00', additions: []},
    ],
    day: '2026-12-16',
  });

  // 交集共 4 只（茅台、招行、五粮液、宁德时代），已覆盖 3 只，未覆盖 1 只（宁德时代）
  assert.equal(host.querySelector('[data-hp-notice-additions]').getAttribute('data-hp-notice-additions'), '3');
  assert.equal(host.querySelector('[data-hp-notice-baseline]').getAttribute('data-hp-notice-baseline'), '1');
  assert.equal(host.querySelector('[data-hp-notice-failed]').getAttribute('data-hp-notice-failed'), '1');
  assert.equal(host.querySelector('[data-hp-notice-uncovered]').getAttribute('data-hp-notice-uncovered'), '1');
  assert.match(host.querySelector('[data-hp-notice-failed]').textContent, /失败 1 只（变化未知）/);
  assert.match(host.querySelector('[data-hp-notice-scope="latest-2"]').textContent, /最新两条/);
  assert.match(host.querySelector('[data-hp-notice-scope="latest-2"]').textContent, /2026-12-15 \/ 2026-12-16/);

  // 交集过滤：无关标的不出现
  const nList = host.querySelector('[data-hp-notice-list]');
  assert.equal(nList.querySelector('[data-hp-notice-code="sh.601318"]'), null);
  assert.equal(nList.querySelector('[data-hp-notice-code="sz.000001"]'), null);
  assert.doesNotMatch(nList.textContent, /无关标的公告/);
  assert.doesNotMatch(nList.textContent, /基线不应计新增/);

  // 官方 URL 再校验：仅 1 条合法官方链接生成 <a>，其余降级为纯文本，零 <img> 注入
  const links = nList.querySelectorAll('a[data-hp-notice-link]');
  assert.equal(links.length, 1);
  assert.equal(links[0].href, 'https://news.10jqka.com.cn/field/sn/20261216/987654.shtml');
  assert.equal(links[0].target, '_blank');
  assert.equal(links[0].rel, 'noopener noreferrer');
  assert.equal(nList.querySelectorAll('img').length, 0);
  assert.match(nList.textContent, /<img src=x onerror=alert\(1\)>/);

  // 未覆盖与各状态顺序（有新增 > 失败 > 基线 > 未覆盖）
  const rows = nList.querySelectorAll('[data-hp-notice-code]');
  assert.deepEqual(rows.map(r => r.getAttribute('data-hp-notice-code')), ['sh.600519', 'sh.600036', 'sz.000858', 'sz.300750']);
  assert.equal(rows[3].getAttribute('data-hp-notice-status'), 'uncovered');

  // 全失败边界：okCount=0 且 failedCount=1，绝不输出“暂无新增”
  const hostFailOnly = doc.createElement('div');
  HithinkPortfolio.render(hostFailOnly, {
    account: null,
    watchlist: [{code: 'sh.600036', name: '招商银行'}],
    notices: [{code: 'sh.600036', status: 'failed', checked_at: '2026-12-16 15:05:00', additions: []}],
    day: '2026-12-16',
  });
  assert.match(hostFailOnly.querySelector('[data-hp-section="notices"]').textContent, /持仓未读取，仅按自选匹配/);
  assert.match(hostFailOnly.querySelector('[data-hp-notice-additions]').textContent, /暂时还不能判断公告变化/);
  assert.match(hostFailOnly.querySelector('[data-hp-notice-failed]').textContent, /失败 1 只（变化未知）/);

  // notices === null 边界：不按零变化处理
  const hostNoNotices = doc.createElement('div');
  HithinkPortfolio.render(hostNoNotices, {
    account: null,
    watchlist: [{code: 'sh.600519', name: '贵州茅台'}],
    notices: null,
    day: '2026-12-16',
  });
  assert.equal(hostNoNotices.querySelector('[data-hp-notice-state="unavailable"]') !== null, true);
  assert.match(hostNoNotices.querySelector('[data-hp-section="notices"]').textContent, /不按零变化处理/);

  // 自选与持仓均未读取 / 均为空 / 异构代码匹配与名称补全
  const noFocus = HithinkPortfolio.analyzeNotices({account: null, watchlist: null, notices: [], day: '2026-12-16'});
  assert.equal(noFocus.state, 'no-focus-source');
  const emptyFocus = HithinkPortfolio.analyzeNotices({account: {positions: []}, watchlist: [], notices: [], day: '2026-12-16'});
  assert.equal(emptyFocus.state, 'empty-focus');
  const normMatch = HithinkPortfolio.analyzeNotices({
    account: {positions: [{code: 'sh.600519', name: '', quantity: 100}]},
    watchlist: [{code: 'sh.600519', name: '贵州茅台'}],
    notices: [{code: '600519.SH', status: 'ok', checked_at: '2026-12-16 15:00:00', additions: []}],
    day: '2026-12-16',
  });
  assert.equal(normMatch.coveredCount, 1);
  assert.equal(normMatch.entries[0].name, '贵州茅台');
});
