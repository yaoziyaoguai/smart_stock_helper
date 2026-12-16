'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {runInNewContext} = require('node:vm');

const HithinkView = require('./hithink_view.js');

/* 轻量安全 DOM 模拟器：仅支持标准 DOM API，不包含 innerHTML 执行，便于纯 Node 回归测试。 */
function createFakeDocument() {
  class FakeClassList {
    constructor(el) { this._el = el; }
    _set() { return new Set(String(this._el.className || '').split(/\s+/).filter(Boolean)); }
    add(...cls) { const s = this._set(); cls.forEach(c => s.add(c)); this._el.className = [...s].join(' '); }
    remove(...cls) { const s = this._set(); cls.forEach(c => s.delete(c)); this._el.className = [...s].join(' '); }
    contains(c) { return this._set().has(c); }
  }

  class FakeElement {
    constructor(tag, doc) {
      this.nodeType = 1;
      this.tagName = String(tag).toUpperCase();
      this.ownerDocument = doc;
      this.parentNode = null;
      this.children = [];
      this.attrs = new Map();
      this.dataset = new Proxy({}, {
        get: (_, k) => this.attrs.get('data-' + String(k).replace(/[A-Z]/g, m => '-' + m.toLowerCase())),
        set: (_, k, v) => { this.attrs.set('data-' + String(k).replace(/[A-Z]/g, m => '-' + m.toLowerCase()), String(v)); return true; },
      });
      this.style = {};
      this.className = '';
      this.classList = new FakeClassList(this);
      this._text = '';
      this.open = false;
      this.hidden = false;
      this.type = '';
      this.accept = '';
      this.value = '';
      this.files = [];
      this.href = '';
      this.target = '';
      this.rel = '';
      this.onclick = null;
      this.onchange = null;
      this.oninput = null;
    }
    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur === this.ownerDocument.body) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    get textContent() {
      if (!this.children.length) return this._text;
      return this._text + this.children.map(c => c.textContent).join('');
    }
    set textContent(v) {
      this.children = [];
      this._text = v === null || v === undefined ? '' : String(v);
    }
    setAttribute(k, v) { this.attrs.set(k, String(v)); }
    getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
    hasAttribute(k) { return this.attrs.has(k); }
    appendChild(child) {
      if (child.parentNode) child.remove();
      child.parentNode = this;
      this.children.push(child);
      return child;
    }
    append(...nodes) {
      for (const n of nodes) this.appendChild(n);
    }
    replaceChildren(...nodes) {
      for (const c of this.children) c.parentNode = null;
      this.children = [];
      this._text = '';
      for (const n of nodes) this.appendChild(n);
    }
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    }
    click() {
      if (typeof this.onclick === 'function') this.onclick();
    }
    _matches(sel) {
      const mAttr = /^([a-z0-9-]*)?\[([a-z0-9-]+)(?:="([^"]*)")?\]$/i.exec(sel);
      if (mAttr) {
        if (mAttr[1] && this.tagName !== mAttr[1].toUpperCase()) return false;
        if (!this.attrs.has(mAttr[2])) return false;
        if (mAttr[3] !== undefined && this.attrs.get(mAttr[2]) !== mAttr[3]) return false;
        return true;
      }
      if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
      return this.tagName === sel.toUpperCase();
    }
    querySelectorAll(sel) {
      const out = [];
      const walk = node => {
        for (const c of node.children) {
          if (c._matches(sel)) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    }
  }

  const doc = {
    body: null,
    createElement(tag) { return new FakeElement(tag, doc); },
  };
  doc.body = new FakeElement('body', doc);
  return doc;
}

function wrapReportHtml(payloadObj, extraHtml = '') {
  const jsonText = JSON.stringify(payloadObj).replace(/</g, '\\u003c');
  return `<!doctype html><html><body>${extraHtml}<script id="data" type="application/json">${jsonText}</script></body></html>`;
}

function makeSampleRow(code, name, opts = {}) {
  const ind = Object.hasOwn(opts, 'industry') ? opts.industry : {code: '881173.TI', name: '白酒'};
  const row = {
    code,
    industry: ind,
    quotes: Object.hasOwn(opts, 'quotes')
      ? opts.quotes
      : {last_price: 1500.5, price_change_ratio_pct: 1.25, volume: 120000, amount: 18e8, timestamp: '2026-12-15 15:00:00'},
    valuations: Object.hasOwn(opts, 'valuations')
      ? opts.valuations
      : {name, pe_ttm: 22.5, pb_mrq: 7.8, ps_ttm: 10.2, pcf_ttm: 19.6, timestamp: '2026-12-15 15:00:00'},
    years: Object.hasOwn(opts, 'years')
      ? opts.years
      : [
          {
            period: '2025-12-31',
            dates: ['2026-04-03', '2026-04-03', '2026-04-10'],
            complete: true,
            mixed_dates: true,
            operating_income: 1700e8,
            net_profit: 860e8,
            parent_holder_net_profit: 830e8,
            accounts_receivable: 12e8,
            assets_total: 2900e8,
            total_debt: 500e8,
            act_cash_flow_net: 920e8,
          },
          {
            period: '2024-12-31',
            dates: ['2025-04-02', '2025-04-02', '2025-04-02'],
            complete: true,
            mixed_dates: false,
            operating_income: 1500e8,
            net_profit: 750e8,
            parent_holder_net_profit: 720e8,
            accounts_receivable: 10e8,
            assets_total: 2700e8,
            total_debt: 480e8,
            act_cash_flow_net: 0,
          },
          {
            period: '2023-12-31',
            dates: ['2024-04-03', '2024-04-03', '2024-04-03'],
            complete: false,
            mixed_dates: false,
            operating_income: 1300e8,
            net_profit: null,
            parent_holder_net_profit: null,
            accounts_receivable: null,
            assets_total: 2500e8,
            total_debt: 450e8,
            act_cash_flow_net: 610e8,
          },
        ],
    errors: opts.errors || {},
  };
  if (!Object.hasOwn(opts, 'notices')) {
    row.notices = [
      {
        date: '2026-12-15',
        title: '2026 年中期分红实施公告',
        url: 'https://news.10jqka.com.cn/field/sn/20261215/654321.shtml',
      },
      {
        date: '2026-12-10',
        title: '带非法链接的公告<img src=x onerror=alert(1)>',
        url: 'javascript:alert(1)',
      },
    ];
  } else if (opts.notices !== undefined) {
    row.notices = opts.notices;
  }
  if (Object.hasOwn(opts, 'verification')) {
    row.verification = opts.verification;
  }
  return row;
}

function makePayload(rows, observedAt = '2026-12-16 15:00:16') {
  return {
    observed_at: observedAt,
    rows,
    succeeded: 12,
    planned: 12,
    labels: {
      quotes: '行情',
      industry: '行业',
      valuations: '估值',
      'income-statements': '利润表',
      'balance-sheets': '资产负债表',
      'cash-flow-statements': '现金流量表',
      notices: '公告',
      years: '跨表核对',
    },
  };
}

test('安全红线静态核验：零危险 API、不联网、不持久化、不用 DOMParser 与 innerHTML', () => {
  const src = readFileSync(join(__dirname, 'hithink_view.js'), 'utf8');
  for (const forbidden of [
    'DOMParser',
    'innerHTML',
    'outerHTML',
    'insertAdjacentHTML',
    'eval(',
    'new Function',
    'fetch(',
    'XMLHttpRequest',
    'localStorage',
    'sessionStorage',
    'indexedDB',
    'document.cookie',
  ]) {
    assert.equal(src.includes(forbidden), false, `禁止出现 ${forbidden}`);
  }
  // 真实空白模板文件应被拒绝
  const tpl = readFileSync(join(__dirname, 'hithink_report.html'), 'utf8');
  assert.throws(() => HithinkView.parseReportHtml(tpl), /空白报告模板/);

  // 真实模板替换数据后应可精确解析
  const filled = tpl.replace(
    '<!--STUDY_DATA-->',
    JSON.stringify(makePayload([makeSampleRow('600519.SH', '贵州茅台')])).replace(/</g, '\\u003c'),
  );
  const parsed = HithinkView.parseReportHtml(filled, 'sample.html');
  assert.equal(parsed.observedDate, '2026-12-16');
  assert.equal(parsed.rows.length, 1);
  assert.equal(parsed.byCode.get('sh.600519').name, '贵州茅台');
});

test('解析校验：30 股报告与未采集公告放行；超 30 上限、重复证券、非有限数、恶意字段、非法标签均拒绝', () => {
  HithinkView.clear();

  // 1) 30 只观测报告（模拟 hithink_observation.py 同结构输出：省略 notices、带 calendar/progress/verification 与 errors.notices='观测样本不查询逐股公告'）
  const rows30 = Array.from({length: 30}, (_, i) => {
    const code = `${String(600000 + i).padStart(6, '0')}.SH`;
    return makeSampleRow(code, `样本股${i + 1}`, {
      notices: undefined,
      errors: {notices: '观测样本不查询逐股公告'},
      verification: {state:'within', daily_fen:4200, reference_fen:4200, snapshot_fen:4200, snapshot_state:'same'},
    });
  });
  const payload30 = Object.assign(makePayload(rows30), {
    calendar: ['2026-12-16'],
    progress: {observed:1, target:10, days:[{day:'2026-12-16'}]},
  });
  const parsed30 = HithinkView.parseReportHtml(wrapReportHtml(payload30), 'batch30.html');
  assert.equal(parsed30.rows.length, 30);
  assert.deepEqual(parsed30.rows[0].notices, []);
  assert.equal(parsed30.rows[0].errors.notices, '观测样本不查询逐股公告');

  assert.equal(parsed30.rows[0].errors.close, undefined);
  const check = payload30.rows[0].verification;
  Object.assign(check, {state:'different', reference_fen:4190, snapshot_fen:4210, snapshot_state:'conflict'});
  const flagged = HithinkView.validatePayload(payload30).rows[0];
  assert.match(flagged.errors.close, /10 分/);
  assert.match(flagged.errors.snapshot, /不同/);
  assert.equal(HithinkView.formatYi(-5), '-5.00 元');

  // 2) 31 只报告超出上限拒绝
  const rows31 = [...rows30, makeSampleRow('600999.SH', '超限股')];
  assert.throws(() => HithinkView.parseReportHtml(wrapReportHtml(makePayload(rows31))), /超出上限/);

  // 3) 重复证券拒绝（不同写法映射到同一 canonCode 亦拒绝）
  assert.throws(
    () => HithinkView.parseReportHtml(wrapReportHtml(makePayload([
      makeSampleRow('600519.SH', '茅台A'),
      makeSampleRow('sh.600519', '茅台B'),
    ]))),
    /重复证券/,
  );

  // 4) 非有限数与越界数拒绝
  const badInf = makePayload([makeSampleRow('600519.SH', '茅台')]);
  badInf.rows[0].valuations.pe_ttm = Infinity;
  assert.throws(() => HithinkView.validatePayload(badInf), /非有限/);
  const badNan = makePayload([makeSampleRow('600519.SH', '茅台')]);
  badNan.rows[0].years[0].net_profit = NaN;
  assert.throws(() => HithinkView.validatePayload(badNan), /非有限/);
  const badStrNum = makePayload([makeSampleRow('600519.SH', '茅台')]);
  badStrNum.rows[0].quotes.last_price = '1500';
  assert.throws(() => HithinkView.validatePayload(badStrNum), /非有限/);

  // 采集日早于任一证据、披露日早于年末，均不能混入有效的旧报告。
  for (const change of [
    r => r.quotes.timestamp='2026-12-17 15:00:00',
    r => r.notices[0].date='2026-12-17',
    r => r.years[0].dates[0]='2026-12-17',
    r => r.years[0].dates[0]='2025-12-01',
    r => r.years[0].period='2025-09-30',
  ]) {
    const row = makeSampleRow('600519.SH', '样本');
    change(row);
    assert.throws(() => HithinkView.validatePayload(makePayload([row])), /采集日/);
  }
  const absent = makeSampleRow('600519.SH', '样本', {notices:undefined});
  assert.match(HithinkView.validatePayload(makePayload([absent])).rows[0].errors.notices, /未提供/);

  // 5) 顶层/单行字段数超 30、年报/公告条数超 30 均拒绝
  const tooManyTop = makePayload([makeSampleRow('600519.SH', '茅台')]);
  for (let i = 0; i < 31; i++) tooManyTop[`extra_${i}`] = i;
  assert.throws(() => HithinkView.validatePayload(tooManyTop), /字段数量超出上限/);

  const tooManyNotices = makePayload([makeSampleRow('600519.SH', '茅台', {
    notices: Array.from({length: 31}, (_, i) => ({date: '2026-12-01', title: `公告${i}`, url: null})),
  })]);
  assert.throws(() => HithinkView.validatePayload(tooManyNotices), /公告条数超过上限/);

  // 6) 原型污染键拒绝、重复数据 script 标签拒绝、非官方公告 URL 剥离
  const protoHtml = '<script id="data" type="application/json">{"__proto__":{"polluted":1},"observed_at":"2026-12-16 15:00:00","rows":[]}</script>';
  assert.throws(() => HithinkView.parseReportHtml(protoHtml), /非法字段名/);
  const dupTagHtml = `${HithinkView.OPEN_TAG}{}${HithinkView.CLOSE_TAG}${HithinkView.OPEN_TAG}{}${HithinkView.CLOSE_TAG}`;
  assert.throws(() => HithinkView.parseReportHtml(dupTagHtml), /重复的数据标签/);

  assert.equal(HithinkView.isOfficialNoticeUrl('https://news.10jqka.com.cn/field/sn/20261216/123456.shtml'), true);
  assert.equal(HithinkView.isOfficialNoticeUrl('http://news.10jqka.com.cn/field/sn/20261216/123456.shtml'), true);
  assert.equal(HithinkView.isOfficialNoticeUrl('javascript:alert(1)'), false);
  assert.equal(HithinkView.isOfficialNoticeUrl('https://news.10jqka.com.cn.evil.com/field/sn/20261216/123.shtml'), false);
  assert.equal(HithinkView.isOfficialNoticeUrl('https://news.10jqka.com.cn/field/sn/20261216/123.shtml?next=evil'), false);
});

test('选股“今晚先看”：未加载仅弱入口，加载后按实际选中名单提示同业重叠、未知与不在报告内，刷新不串股', () => {
  HithinkView.clear();
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const cardsRoot = doc.createElement('div');
  doc.body.appendChild(host);
  doc.body.appendChild(cardsRoot);

  const items = [
    {code: 'sh.600519', name: '贵州茅台'},
    {code: 'sz.000858', name: '五粮液'},
    {code: 'sh.688256', name: '寒武纪'},
    {code: 'sz.300750', name: '宁德时代'},
  ];
  for (const it of items) {
    const art = doc.createElement('article');
    art.setAttribute('data-tn-code', it.code);
    cardsRoot.appendChild(art);
  }

  // 1) 未加载时仅一行弱入口
  HithinkView.mountTonight(host, {items, referenceDate: '2026-12-16', cardsRoot, ownerId: 'u1'});
  assert.ok(host.querySelector('[data-ht-load]'));
  assert.equal(host.querySelector('[data-ht-panel="tonight"]'), null);
  assert.equal(cardsRoot.querySelectorAll('[data-ht-card-badge]').length, 0);

  // 2) 加载报告：包含 2 只白酒 + 1 只行业未知 + 1 只未入选报告的银行股（银行不应混入选股汇总）
  const html = wrapReportHtml(makePayload([
    makeSampleRow('600519.SH', '贵州茅台', {industry: {code: '881173.TI', name: '白酒'}}),
    makeSampleRow('000858.SZ', '五粮液', {industry: {code: '881173.TI', name: '白酒'}}),
    makeSampleRow('688256.SH', '寒武纪', {industry: null}),
    makeSampleRow('600036.SH', '招商银行', {industry: {code: '881155.TI', name: '银行'}}),
  ], '2026-12-15 15:00:16'));
  HithinkView.loadHtmlText(html, 'tonight.html', 'u1');

  const summary = host.querySelector('[data-ht-tonight-summary]');
  assert.ok(summary);
  assert.match(summary.textContent, /报告命中 3\/4 只/);
  assert.match(summary.textContent, /同业重叠：白酒 2 只（贵州茅台、五粮液）/);
  assert.match(summary.textContent, /行业未知 1 只/);
  assert.match(summary.textContent, /年报未齐 3 只/);
  assert.match(summary.textContent, /不在报告内 1 只/);
  assert.doesNotMatch(summary.textContent, /招商银行/);
  // 跨日旧样本警示醒目展示
  assert.ok(host.querySelector('[data-ht-stale="older"]'));
  assert.ok(host.querySelector('[data-ht-panel="tonight"]'));
  assert.equal(cardsRoot.querySelector('[data-ht-card-badge="sz.300750"]').textContent, '离线核对：不在报告内');
  assert.match(cardsRoot.querySelector('[data-ht-card-badge="sh.600519"]').textContent, /白酒.*同业重叠 2 只/);

  // 3) 选股刷新更换为新名单（不含白酒，只含招商银行 + 宁德时代），不串股
  const newCardsRoot = doc.createElement('div');
  doc.body.appendChild(newCardsRoot);
  HithinkView.mountTonight(host, {
    items: [{code: 'sh.600036', name: '招商银行'}, {code: 'sz.300750', name: '宁德时代'}],
    referenceDate: '2026-12-16',
    cardsRoot: newCardsRoot,
    ownerId: 'u1',
  });
  const newSummary = host.querySelector('[data-ht-tonight-summary]').textContent;
  assert.match(newSummary, /报告命中 1\/2 只/);
  assert.match(newSummary, /不在报告内 1 只/);
  assert.doesNotMatch(newSummary, /白酒/);
  assert.doesNotMatch(newSummary, /同业重叠/);

  // 4) 点移除回到一行弱入口，清理内存
  host.querySelector('[data-ht-remove]').click();
  assert.equal(HithinkView.getReport(), null);
  assert.ok(host.querySelector('[data-ht-load]'));
});

test('看盘个股：同证据展示、缺失非0、银行特殊说明、30股未采集公告、未命中提示、切股不串股、历史日期禁关联', () => {
  HithinkView.clear();
  const doc = createFakeDocument();
  const watchHost = doc.createElement('div');
  doc.body.appendChild(watchHost);

  const html = wrapReportHtml(makePayload([
    makeSampleRow('600519.SH', '贵州茅台', {industry: {code: '881173.TI', name: '白酒'}}),
    makeSampleRow('000858.SZ', '五粮液', {
      industry: {code: '881173.TI', name: '白酒'},
      notices: [],
      errors: {notices: '30 股样本未采集逐股公告'},
    }),
    makeSampleRow('600036.SH', '招商银行', {
      industry: {code: '881155.TI', name: '银行'},
      notices: [],
      errors: {},
    }),
  ], '2026-12-15 15:00:00'), '<script>throw new Error("should never execute")</script>');
  HithinkView.loadHtmlText(html, 'report.html', 'u1');

  // 1) 命中贵州茅台：行业、同行估值、三年净利/现金流（null 显 —、0 显 0.00）、披露日差异、官方公告与恶意 URL 拦截
  HithinkView.mountWatch(watchHost, {
    code: 'sh.600519',
    name: '贵州茅台',
    referenceDate: '2026-12-16',
    isHistorical: false,
    ownerId: 'u1',
  });
  assert.equal(watchHost.querySelector('[data-ht-industry]').textContent, '白酒');
  assert.ok(watchHost.querySelector('[data-ht-stale="older"]'));
  const peers = watchHost.querySelector('[data-ht-section="peers"]');
  assert.match(peers.textContent, /贵州茅台/);
  assert.match(peers.textContent, /五粮液/);
  // 2023 年 net_profit=null 必须显示 —（非 0.00）；2024 年 act_cash_flow_net=0 必须保留 0.00
  const y2023 = watchHost.querySelector('[data-ht-year="2023"]');
  assert.equal(y2023.querySelector('[data-ht-field="net_profit"]').textContent, '—');
  const y2024 = watchHost.querySelector('[data-ht-year="2024"]');
  assert.equal(y2024.querySelector('[data-ht-field="act_cash_flow_net"]').textContent, '0.00');
  // 2025 年披露日不同 -> 醒目提示且分表披露日默认展开
  assert.ok(watchHost.querySelector('[data-ht-mixed-dates]'));
  assert.equal(watchHost.querySelector('[data-ht-section="dates"]').open, true);
  assert.equal(watchHost.querySelector('[data-ht-bank-note]'), null);
  // 公告：只有官方链接渲染为 <a>，恶意 javascript: 链接被降级为纯文本且 XSS 标签不执行
  const links = watchHost.querySelectorAll('[data-ht-notice-link]');
  assert.equal(links.length, 1);
  assert.equal(links[0].href, 'https://news.10jqka.com.cn/field/sn/20261215/654321.shtml');
  assert.equal(links[0].target, '_blank');
  assert.equal(links[0].rel, 'noopener noreferrer');
  assert.match(watchHost.querySelector('[data-ht-section="notices"]').textContent, /<img src=x onerror=alert\(1\)>/);
  assert.equal(watchHost.querySelectorAll('img').length, 0);

  // 2) 切换到 30 股未采集公告标的（五粮液）：明确显示未采集公告，不残留茅台内容
  HithinkView.mountWatch(watchHost, {
    code: 'sz.000858',
    name: '五粮液',
    referenceDate: '2026-12-16',
    isHistorical: false,
    ownerId: 'u1',
  });
  assert.equal(watchHost.querySelector('[data-ht-panel="watch"]').getAttribute('data-ht-code'), 'sz.000858');
  assert.equal(watchHost.querySelector('[data-ht-notice-status="uncollected"]').textContent, '公告状态：30 股样本未采集逐股公告');

  // 3) 切换到银行股（招商银行）：展示银行/金融特殊说明，不套用利润现金比
  HithinkView.mountWatch(watchHost, {
    code: 'sh.600036',
    name: '招商银行',
    referenceDate: '2026-12-16',
    isHistorical: false,
    ownerId: 'u1',
  });
  assert.ok(watchHost.querySelector('[data-ht-bank-note]'));
  assert.doesNotMatch(watchHost.querySelector('[data-ht-section="years"]').textContent, /经营现金流净额比合并净利润/);

  // 4) 切换到不在报告内的个股（宁德时代）：必须展示不在报告内，不串股
  HithinkView.mountWatch(watchHost, {
    code: 'sz.300750',
    name: '宁德时代',
    referenceDate: '2026-12-16',
    isHistorical: false,
    ownerId: 'u1',
  });
  assert.equal(watchHost.querySelector('[data-ht-panel="watch"]'), null);
  assert.match(watchHost.querySelector('[data-ht-miss]').textContent, /不在本次本地离线报告内/);

  // 5) 历史详情 / 过去日期严禁关联最新离线报告
  HithinkView.mountWatch(watchHost, {
    code: 'sh.600519',
    name: '贵州茅台',
    referenceDate: '2026-12-10',
    isHistorical: true,
    requestedDate: '2026-12-10',
    ownerId: 'u1',
  });
  assert.ok(watchHost.querySelector('[data-ht-historical-block]'));
  assert.equal(watchHost.querySelector('[data-ht-panel="watch"]'), null);
  assert.equal(watchHost.querySelector('[data-ht-section="years"]'), null);
});

test('周末读周五快照、盘中与跨批次估值、年报缺项按实际证据标明', () => {
  HithinkView.clear();
  const doc = createFakeDocument(), host = doc.createElement('div');
  doc.body.appendChild(host);
  const a = makeSampleRow('600519.SH','本股'), b = makeSampleRow('000858.SZ','同行');
  for (const group of [a.quotes, a.valuations]) group.timestamp='2026-12-18 15:01:00';
  a.years[0].total_debt = null;
  a.years[1].total_debt = 0;
  const load = () => HithinkView.loadHtmlText(wrapReportHtml(makePayload([a,b], '2026-12-19 15:00:00')), 'test.html','u1');
  HithinkView.mountWatch(host, {code:'sh.600519', referenceDate:'2026-12-18', ownerId:'u1'});
  load();
  assert.match(host.textContent, /同日行情/);
  assert.equal(host.querySelector('[data-ht-stale]'),null);
  assert.match(host.querySelector('.ht-peer-time').textContent, /2026-12-15/);
  const years = HithinkView.getReport().rows[0].years;
  assert.equal(years[0].complete,false);
  assert.equal(years[1].complete,true);
  a.valuations.timestamp='2026-12-18 10:30:00';
  load();
  assert.ok(host.querySelector('[data-ht-stale="intraday"]'));
  a.valuations.timestamp='2026-12-17 15:00:01';
  load();
  assert.ok(host.querySelector('[data-ht-stale="mixed"]'));
});

test('异步文件读取竞态、跨账号自动清理与退出清空不串数', async () => {
  HithinkView.clear();
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  doc.body.appendChild(host);
  HithinkView.mountWatch(host, {code: 'sh.600519', name: '贵州茅台', referenceDate: '2026-12-16', ownerId: 'u1'});

  let resolveSlow;
  const slowFile = {
    name: 'slow.html',
    size: 512,
    text: () => new Promise(r => { resolveSlow = r; }),
  };
  const fastHtml = wrapReportHtml(makePayload([makeSampleRow('600519.SH', '新报告茅台')], '2026-12-16 15:00:00'));
  const fastFile = {
    name: 'fast.html',
    size: fastHtml.length,
    text: async () => fastHtml,
  };

  // 先选慢文件，再选快文件：慢文件后返回时必须被丢弃
  const pSlow = HithinkView.loadFile(slowFile, {ownerId: 'u1'});
  const pFast = HithinkView.loadFile(fastFile, {ownerId: 'u1'});
  const resFast = await pFast;
  assert.equal(resFast.stale, false);
  assert.equal(HithinkView.getReport().byCode.get('sh.600519').name, '新报告茅台');

  resolveSlow(wrapReportHtml(makePayload([makeSampleRow('600519.SH', '旧慢报告茅台')], '2026-12-12 15:00:00')));
  const resSlow = await pSlow;
  assert.equal(resSlow.stale, true);
  assert.equal(HithinkView.getReport().byCode.get('sh.600519').name, '新报告茅台');

  // 正在读文件期间退出登录（clear）：慢文件完成后不得写回
  let resolveAfterLogout;
  const logoutFile = {
    name: 'after-logout.html',
    size: 512,
    text: () => new Promise(r => { resolveAfterLogout = r; }),
  };
  const pLogout = HithinkView.loadFile(logoutFile, {ownerId: 'u1'});
  HithinkView.clear();
  resolveAfterLogout(fastHtml);
  const resLogout = await pLogout;
  assert.equal(resLogout.stale, true);
  assert.equal(HithinkView.getReport(), null);

  // 切换账号（u1 -> u2）自动清理旧用户报告
  HithinkView.loadHtmlText(fastHtml, 'u1.html', 'u1');
  assert.ok(HithinkView.getReport());
  HithinkView.mountWatch(host, {code: 'sh.600519', name: '贵州茅台', referenceDate: '2026-12-16', ownerId: 'u2'});
  assert.equal(HithinkView.getReport(), null);
  assert.ok(host.querySelector('[data-ht-load]'));

  // 更换为损坏文件：展示错误提示，但保留已加载的有效报告
  HithinkView.loadHtmlText(fastHtml, 'ok.html', 'u2');
  const fileInput = host.querySelector('[data-ht-file]');
  assert.ok(fileInput);
  fileInput.files = [{
    name: 'broken.html',
    size: 64,
    text: async () => '<html><body>not a report</body></html>',
  }];
  await fileInput.onchange();
  assert.ok(host.querySelector('[data-ht-error]'));
  assert.equal(HithinkView.getReport().byCode.get('sh.600519').name, '新报告茅台');

  // 慢文件读取异常在退出登录（clear）后返回：不得覆盖退出后的空白状态或残留错误
  let rejectAfterClear;
  const failingSlow = {
    name: 'fail-after-clear.html',
    size: 64,
    text: () => new Promise((_, rej) => { rejectAfterClear = rej; }),
  };
  const pFail = HithinkView.loadFile(failingSlow, {ownerId: 'u2'});
  HithinkView.clear();
  rejectAfterClear(new Error('disk read error'));
  const resFail = await pFail;
  assert.equal(resFail.stale, true);
  assert.equal(host.querySelector('[data-ht-error]'), null);
});

test('向后兼容：未加载 hithink_view.js 时 selection.js 与 live.js 清理逻辑仍无报错', () => {
  const selSrc = readFileSync(join(__dirname, 'selection.js'), 'utf8');
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');

  // 1) 在缺少 HithinkView 的上下文中运行 selection.js 的 Tonight.select/clear
  const selCtx = {
    fmtMoney: v => `¥${Number(v).toFixed(2)}`,
    fmtNum: v => String(v),
    fmtPct: v => `${v}%`,
    fmtExcess: v => String(v),
    signClass: () => '',
    escapeHtml: s => String(s ?? ''),
    renderMultiCurveSvg: () => '',
    currentUser: null,
    navGeneration: 1,
    redirectingToAuth: false,
    ActionCenter: {sameSession: async () => true},
  };
  runInNewContext(selSrc + '\n;this.__out = {Tonight, SelectionLab};', selCtx);
  assert.equal(selCtx.__out.Tonight.amount(), null);
  selCtx.__out.Tonight.clear();

  // 2) live.js 中对 HithinkView 的所有调用均受 typeof 守卫保护，且退出清理已接入
  assert.match(liveSrc, /if \(typeof HithinkView !== 'undefined'\) HithinkView\.clear\(\);/);
  assert.match(selSrc, /if \(typeof HithinkView !== 'undefined'\)/);
  const bareRefs = liveSrc.match(/(?<!typeof\s)HithinkView\./g) || [];
  assert.equal(bareRefs.length, 6);
  assert.equal((liveSrc.match(/if \(typeof HithinkView !== 'undefined'\) HithinkView\.invalidateCache\(\);/g)||[]).length,2);
  assert.match(liveSrc, /if \(session\.hithink_local && typeof HithinkView !== 'undefined'\) \{\s*HithinkView\.enableCache\(/);
  assert.equal((liveSrc.match(/if \(typeof HithinkView !== 'undefined'\) \{[^{}]*HithinkView\.mountWatch\(/g)||[]).length,2);
});

test('本机观测只读响应须匹配会话。退出、换人和打开手动文件后，旧请求不能覆盖', async () => {
  HithinkView.clear();
  const report = makePayload([makeSampleRow('600519.SH','今日数据')]);
  const other = makePayload([makeSampleRow('000858.SZ','手动文件')]);
  HithinkView.enableCache(async () => ({owner:2,report}),1);
  await HithinkView.refreshCache();
  assert.equal(HithinkView.getReport(),null);
  let finish;
  const load = () => new Promise(resolve=> {finish=resolve;});
  HithinkView.enableCache(load,1);
  const start = HithinkView.refreshCache();
  HithinkView.clear();
  finish({owner:1,report});
  await start;
  assert.equal(HithinkView.getReport(),null);
  HithinkView.enableCache(load,1);
  const second = HithinkView.refreshCache();
  HithinkView.loadHtmlText(wrapReportHtml(other),'my.html',1);
  finish({owner:1,report});
  await second;
  assert.equal(HithinkView.getReport().rows[0].name,'手动文件');
  HithinkView.enableCache(async()=>({owner:2,report}),2);
  assert.equal(HithinkView.getReport(),null);
  await HithinkView.refreshCache();
  assert.equal(HithinkView.getReport().rows[0].name,'今日数据');
  HithinkView.clear();
});

test('手动文件损坏不会吞掉在途结果，空缓存保留原文件，账户写操作使旧请求失效',async () => {
  HithinkView.clear();
  const report=makePayload([makeSampleRow('600519.SH','样本')]);
  let resolve;
  const load=()=>new Promise(done=>{ resolve=done; });
  HithinkView.enableCache(load,'a');
  const request=HithinkView.refreshCache();
  await assert.rejects(HithinkView.loadFile({name:'bad.html',text:async()=>'<body>'},{ownerId:'a'}));
  resolve({owner:'a',report});
  await request;
  assert.equal(HithinkView.getReport().rows[0].name,'样本');
  const older=HithinkView.refreshCache(true);
  HithinkView.invalidateCache();
  resolve({owner:'a',report});
  await older;
  assert.equal(HithinkView.getReport(),null);
  HithinkView.loadHtmlText(wrapReportHtml(report),'我的离线报告.html','a');
  const empty=HithinkView.refreshCache(true);
  resolve({owner:'a',report:null});
  await empty;
  HithinkView.invalidateCache();
  assert.equal(HithinkView.getFileName(),'我的离线报告.html');
  HithinkView.clear();
});

test('二筛只比较固定样本里的其他公司，同行表列出整份报告且含本股', () => {
  const source = readFileSync(join(__dirname, 'hithink_research.js'), 'utf8');
  const research = runInNewContext(source + '\nHithinkResearch');
  const doc = createFakeDocument();
  function verdict(peers, peer_pe) {
    const item = {code:'sh.600519', status:'pass', reasons:[], peers, peer_pe};
    const box = doc.createElement('div');
    research.watch(box, {quality:[item], report:{rows:[]}, sectors:[]}, item.code);
    return box.querySelector('.hr-verdict').textContent;
  }
  for (const count of [0, 1]) {
    assert.ok(verdict(count).includes('固定样本内可比同行 ' + count + ' 只（不含本股），不足 2 只未比较溢价'));
  }
  for (const missing of [null, undefined]) {
    assert.doesNotMatch(verdict(missing), /可比同行|null|undefined|NaN/);
  }
  assert.match(verdict(2, 25.4), /固定样本内 2 只可比同行（不含本股）的市盈率中位数 25\.40/);
  assert.match(verdict(null, 25.4), /固定样本可比同行中位数 25\.40/);
  assert.doesNotMatch(verdict(null, 25.4), /null|undefined/);

  HithinkView.clear();
  const watchHost = doc.createElement('div');
  doc.body.appendChild(watchHost);
  const html3 = wrapReportHtml(makePayload([
    makeSampleRow('600519.SH', '贵州茅台', {industry: {code: '881173.TI', name: '白酒'}}),
    makeSampleRow('000858.SZ', '五粮液', {industry: {code: '881173.TI', name: '白酒'}}),
    makeSampleRow('000568.SZ', '泸州老窖', {industry: {code: '881173.TI', name: '白酒'}}),
  ], '2026-12-16 15:00:00'));
  HithinkView.loadHtmlText(html3, 'manual-baijiu.html', 'u1');
  HithinkView.mountWatch(watchHost, {code: 'sh.600519', name: '贵州茅台', referenceDate: '2026-12-16', isHistorical: false, ownerId: 'u1'});
  const peerSec = watchHost.querySelector('[data-ht-section="peers"]');
  assert.equal(peerSec.querySelector('summary').textContent, '白酒 · 同行估值（本期 3 只，含本股）');
  assert.match(peerSec.textContent, /本表列出本次报告中的同行业股票/);
  assert.match(peerSec.textContent, /贵州茅台（当前）/);
  HithinkView.clear();
});

test('沪深300 完整盘后覆盖：300-330 并集校验、区分齐全/待补与成员外样本、本地快找与分页、缺报表诚实展示及旧版兼容', async () => {
  const researchSrc = readFileSync(join(__dirname, 'hithink_research.js'), 'utf8');
  for (const forbidden of ['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'DOMParser', 'fetch(', 'localStorage', 'sessionStorage']) {
    assert.equal(researchSrc.includes(forbidden), false, `hithink_research.js 禁止出现 ${forbidden}`);
  }
  const researchCtx = {HithinkView, HithinkPortfolio: {render: host => { host.setAttribute('data-hp-stub', '1'); }}};
  runInNewContext(researchSrc + '\n;this.__out = HithinkResearch;', researchCtx);
  const HithinkResearch = researchCtx.__out;

  const makeCode = (prefix, idx) => `${String(prefix + idx).padStart(6, '0')}.${prefix >= 600000 ? 'SH' : 'SZ'}`;
  const toCanon = ths => `${ths.slice(7).toLowerCase()}.${ths.slice(0, 6)}`;

  // 构造 300 只沪深300成分 + 12 只成员外固定样本 = 312 只并集，其中部分成分缺价格/缺估值/缺行业/缺年报
  const hs300Ths = Array.from({length: 300}, (_, i) => makeCode(600001, i));
  const extraThs = Array.from({length: 12}, (_, i) => makeCode(300001, i));
  const hs300Canon = hs300Ths.map(toCanon);
  const allThs = [...hs300Ths, ...extraThs];

  const rows = [];
  const quality = [];
  for (let i = 0; i < allThs.length; i++) {
    const ths = allThs[i];
    const canon = toCanon(ths);
    const isExtra = i >= 300;
    const name = isExtra ? `外样本${i - 299}` : (i === 0 ? '贵州茅台' : `沪深样本${i + 1}`);
    const missingYears = !isExtra && i >= 285; // 15 只缺年报
    const missingQuoteVal = !isExtra && i >= 295; // 5 只同时缺行情与估值
    const missingInd = !isExtra && i >= 298; // 2 只缺行业
    const row = makeSampleRow(ths, name, {
      industry: missingInd ? null : {code: '881173.TI', name: '白酒'},
      quotes: missingQuoteVal ? null : {last_price: 50, price_change_ratio_pct: 1.2, volume: 1000, amount: 5e7, timestamp: '2026-12-16 15:00:01'},
      valuations: missingQuoteVal ? null : {name, pe_ttm: 20, pb_mrq: 3, ps_ttm: 4, pcf_ttm: 10, timestamp: '2026-12-16 15:00:01'},
      years: missingYears ? [] : [
        {period: '2025-12-31', dates: ['2026-04-10', '2026-04-10', '2026-04-10'], complete: true, mixed_dates: false, operating_income: 100e8, net_profit: 20e8, parent_holder_net_profit: 19e8, accounts_receivable: 5e8, assets_total: 200e8, total_debt: 50e8, act_cash_flow_net: 22e8},
        {period: '2024-12-31', dates: ['2025-04-10', '2025-04-10', '2025-04-10'], complete: true, mixed_dates: false, operating_income: 90e8, net_profit: 18e8, parent_holder_net_profit: 17e8, accounts_receivable: 4e8, assets_total: 180e8, total_debt: 45e8, act_cash_flow_net: 20e8},
        {period: '2023-12-31', dates: ['2024-04-10', '2024-04-10', '2024-04-10'], complete: true, mixed_dates: false, operating_income: 80e8, net_profit: 16e8, parent_holder_net_profit: 15e8, accounts_receivable: 4e8, assets_total: 160e8, total_debt: 40e8, act_cash_flow_net: 18e8},
      ],
      notices: undefined,
      errors: {notices: '观测样本不查询逐股公告'},
    });
    if (missingQuoteVal) row.name = name;
    rows.push(row);

    const status = (missingYears || missingQuoteVal || missingInd) ? 'unknown' : (i % 5 === 0 ? 'watch' : 'pass');
    const reasons = missingQuoteVal ? [] : (missingYears ? ['三年报表或披露日期待核'] : (status === 'watch' ? ['年报净利润非正'] : []));
    quality.push({
      code: canon,
      name: missingQuoteVal ? null : name,
      status,
      reasons,
      pe: missingQuoteVal ? null : 20,
      close_fen: missingQuoteVal ? null : 5000,
    });
  }

  const coverage = {
    index: 'hs300',
    roster_day: '2026-12-16',
    members: hs300Canon,
    prices: 295,
    valuations: 295,
    industries: 298,
    years: 285,
    complete: 285,
  };
  const payload = makePayload(rows, '2026-12-16 15:27:35');
  const dailyData = {
    owner: 'u1',
    shared: true,
    automatic: true,
    report: payload,
    quality,
    coverage,
    sectors: [],
    forward: {rows: [], counted: 0, comparable: 0},
    state: {status: 'ok', at: '2026-12-16 17:20:00', note: '已核对行业指数'},
    health: {calls: 18, limit: 120, failures: 0, gaps: [], industry_oldest: '2026-12-16', industry_reused: 290, years_oldest: '2026-12-10', years_reused: 280},
    account: null,
    watchlist: [],
    notices: null,
  };

  // 1) HithinkView.refreshCache 接受 shared=true 312 只并集，缺估值行仍保留名称
  HithinkView.clear();
  HithinkView.enableCache(async () => dailyData, 'u1');
  await HithinkView.refreshCache(true);
  const parsedReport = HithinkView.getReport();
  assert.equal(parsedReport.rows.length, 312);
  assert.equal(parsedReport.byCode.get(hs300Canon[295]).name, '沪深样本296');

  // 2) 收盘资料与二筛渲染：区分成分日期/齐全/待补/成员外样本，不把 312 行当齐全
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  doc.body.appendChild(host);
  HithinkResearch.tonight(host, dailyData, parsedReport, {
    items: [{code: hs300Canon[0], name: '贵州茅台', price: 50}],
    referenceDate: '2026-12-16',
  });

  const fresh = host.querySelector('[data-hr="freshness"]');
  assert.match(fresh.textContent, /沪深300 齐全 285\/300/);
  assert.match(fresh.textContent, /待补 15/);
  assert.match(fresh.textContent, /另含成员外样本 12 只/);
  const covDl = host.querySelector('[data-hr-coverage="hs300"]');
  assert.ok(covDl);
  assert.match(covDl.textContent, /2026-12-16 名单 300 只/);
  assert.match(covDl.textContent, /共收录 312 只/);
  assert.match(covDl.textContent, /收盘价已核对 295\/300（待补 5）/);
  assert.match(covDl.textContent, /当日估值 295\/300（待补 5）/);
  assert.match(covDl.textContent, /行业分类298\/300 只（待补 2）/);
  assert.match(covDl.textContent, /三年年报285\/300 只（待补 15）/);

  // 3) 二筛默认仍为 candidates；切 hs300 仅展示前 20 只（避免铺开 300 条）；点加载更多到 40 只
  const qPanel = host.querySelector('[data-hr="quality"]');
  const filter = qPanel.querySelector('[data-hr-filter]');
  const search = qPanel.querySelector('[data-hr-search]');
  assert.equal(filter.value, 'candidates');
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 1);

  filter.value = 'hs300';
  filter.onchange();
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 20);
  const moreBtn = qPanel.querySelector('[data-hr-load-more]');
  assert.ok(moreBtn);
  assert.match(moreBtn.textContent, /剩余 280 只/);
  moreBtn.click();
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 40);

  // 4) 切 hs300_unknown：展示 15 只缺报表/缺价股票，空 reasons 也诚实提示缺失项
  filter.value = 'hs300_unknown';
  filter.onchange();
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 15);
  const missingCard = qPanel.querySelector(`[data-hr-stock="${hs300Canon[295]}"]`);
  assert.ok(missingCard);
  assert.match(missingCard.textContent, /沪深样本296/);
  assert.match(missingCard.textContent, /价格待核/);
  assert.match(missingCard.textContent, /当日估值待补/);
  assert.match(missingCard.textContent, /三年年报待补/);

  // 5) 切 extra：成员外固定样本 12 只单独可看，每条带成员外标签
  filter.value = 'extra';
  filter.onchange();
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 12);
  assert.equal(qPanel.querySelectorAll('[data-hr-extra]').length, 12);
  assert.ok(qPanel.querySelector(`[data-hr-stock="${toCanon(extraThs[0])}"]`));

  // 6) 本地快速找股：回到 candidates 后输入 6 位代码或股票名，命中沪深300内标的并可跳个股
  filter.value = 'candidates';
  filter.onchange();
  search.value = '600250';
  search.oninput();
  assert.equal(filter.value, 'hs300');
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 1);
  const foundCard = qPanel.querySelector(`[data-hr-stock="${hs300Canon[249]}"]`);
  assert.ok(foundCard);
  const foundLink = foundCard.querySelector('a');
  assert.ok(foundLink);
  assert.equal(foundLink.href, `#watch?code=${encodeURIComponent(hs300Canon[249])}&focus=financials`);

  search.value = '贵州茅台';
  search.oninput();
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 1);
  assert.ok(qPanel.querySelector(`[data-hr-stock="${hs300Canon[0]}"]`));

  search.value = '';
  search.oninput();
  assert.equal(filter.value, 'candidates');
  assert.equal(qPanel.querySelectorAll('[data-hr-stock]').length, 1);

  // 7) HithinkView.mountTonight & mountWatch 端到端集成：元信息条诚实显示齐全数，缺价缺年报个股同日仍展暂不判断结论
  const prevGlobalResearch = global.HithinkResearch;
  global.HithinkResearch = HithinkResearch;
  try {
    const tnHost = doc.createElement('div');
    doc.body.appendChild(tnHost);
    HithinkView.mountTonight(tnHost, {
      items: [{code: hs300Canon[0], name: '贵州茅台', price: 50}, {code: hs300Canon[295], name: '沪深样本296', price: 50}],
      referenceDate: '2026-12-16',
      ownerId: 'u1',
    });
    assert.match(tnHost.querySelector('[data-ht-observed]').textContent, /收录 312 只（沪深300 齐全 285\/300）/);
    assert.match(tnHost.querySelector('[data-ht-tonight-summary]').textContent, /年报未齐 1 只/);
    assert.match(tnHost.querySelector('[data-ht-tonight-summary]').textContent, /价格\/估值待核 1 只/);

    const wMissing = doc.createElement('div');
    doc.body.appendChild(wMissing);
    HithinkView.mountWatch(wMissing, {
      code: hs300Canon[295],
      name: '沪深样本296',
      referenceDate: '2026-12-16',
      isHistorical: false,
      ownerId: 'u1',
    });
    assert.equal(wMissing.querySelector('[data-hr-verdict="unknown"]') !== null, true);
    assert.match(wMissing.querySelector('[data-hr-verdict="unknown"]').textContent, /价格待核.*三年年报待补/);
    assert.match(wMissing.querySelector('[data-ht-section="years"]').textContent, /暂无可核对的年报记录/);

    const wExtra = doc.createElement('div');
    doc.body.appendChild(wExtra);
    HithinkView.mountWatch(wExtra, {
      code: toCanon(extraThs[0]),
      name: '外样本1',
      referenceDate: '2026-12-16',
      isHistorical: false,
      ownerId: 'u1',
    });
    assert.ok(wExtra.querySelector('[data-hr-scope="extra"]'));
  } finally {
    if (prevGlobalResearch === undefined) delete global.HithinkResearch;
    else global.HithinkResearch = prevGlobalResearch;
  }

  // 8) 边界与旧版兼容：非 shared 忽略 coverage；非法 coverage 安全降级；超 330 行与非 shared 超 40 行均拒绝
  const legacyHost = doc.createElement('div');
  doc.body.appendChild(legacyHost);
  HithinkResearch.tonight(legacyHost, {...dailyData, shared: false, quality: quality.slice(0, 30)}, parsedReport, {
    items: [],
    referenceDate: '2026-12-16',
  });
  assert.equal(legacyHost.querySelector('[data-hr-coverage]'), null);
  assert.equal(legacyHost.querySelector('[data-hr-search]'), null);
  const legacyFilter = legacyHost.querySelector('[data-hr-filter]');
  legacyFilter.value = 'sample';
  legacyFilter.onchange();
  assert.equal(legacyHost.querySelectorAll('[data-hr-stock]').length, 30);

  for (const badCov of [
    {...coverage, complete: 299, years: 285},
    {...coverage, members: [...hs300Canon, 'sh.609999']},
    {...coverage, members: [hs300Canon[0], hs300Canon[0]]},
    {...coverage, members: ['600519.SH']},
    {...coverage, roster_day: '2026-12-17'},
    {...coverage, roster_day: '2026-12-15'},
    {...coverage, members: ['sh.609999', ...hs300Canon.slice(1)]},
  ]) {
    const badHost = doc.createElement('div');
    doc.body.appendChild(badHost);
    HithinkResearch.tonight(badHost, {...dailyData, coverage: badCov}, parsedReport, {
      items: [],
      referenceDate: '2026-12-16',
    });
    assert.equal(badHost.querySelector('[data-hr-coverage]'), null);
    assert.equal(badHost.querySelector('[data-hr-search]'), null);
  }

  // shared=true 超过 330 行拒绝加载
  const overRows = [...rows, ...Array.from({length: 19}, (_, i) => makeSampleRow(makeCode(601000, i), `超限${i}`))];
  HithinkView.enableCache(async () => ({...dailyData, report: makePayload(overRows, '2026-12-16 15:27:35')}), 'u1');
  await HithinkView.refreshCache(true);
  assert.equal(HithinkView.getReport(), null);

  // shared=false 超过 40 行拒绝加载
  HithinkView.enableCache(async () => ({...dailyData, shared: false, report: makePayload(rows.slice(0, 41), '2026-12-16 15:27:35')}), 'u1');
  await HithinkView.refreshCache(true);
  assert.equal(HithinkView.getReport(), null);
  HithinkView.clear();
});
