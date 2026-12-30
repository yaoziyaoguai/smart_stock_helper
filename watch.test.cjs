const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {runInNewContext}=require('node:vm');
const {join}=require('node:path');

test('auth.js safeNextUrl 拦截反斜杠与控制字符开放重定向并保留 hash 深链',()=>{
  const authSrc=readFileSync(join(__dirname,'auth.js'),'utf8');
  const runAuth=(search,hash='')=>{
    const els=new Map();
    const mkEl=id=>{
      const e={
        id,value:'',textContent:'',hidden:false,disabled:false,type:'password',
        dataset:{},classList:{toggle(){}},setAttribute(){},focus(){},
        addEventListener(){},querySelectorAll:()=>[],
      };
      els.set(id,e);
      return e;
    };
    const ctx={
      location:{origin:'https://stock.wangjinkun333.me',search,hash,replace(){}},
      document:{
        title:'',
        getElementById:id=>els.get(id)||mkEl(id),
        querySelectorAll:()=>[],
      },
      URL,URLSearchParams,
      fetch:async()=>({ok:false,headers:{get:()=>''}}),
    };
    runInNewContext(authSrc+'\n;this.__test={safeNextUrl,formatInviteInput};',ctx);
    return ctx.__test;
  };
  assert.equal(runAuth('?next=%2F%5Cevil.com').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2F%09%2Fevil.com').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2F%2Fevil.com').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2Fauth.html').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2Flive.html%23trade%3Ftab%3Dquant').safeNextUrl(),'/live.html#trade?tab=quant');
  assert.equal(runAuth('','#trade?tab=quant').safeNextUrl(),'/live.html#trade?tab=quant');
  assert.equal(runAuth('').formatInviteInput('abcd1234efgh'),'ABCD-1234-EFGH');
  assert.equal(runAuth('').formatInviteInput('CUSTOM_LONG_INVITE_2026_OK').length,26);
});

test('live.js 量化回测数值输入框默认值严格满足 HTML5 min/step 约束，避免 stepMismatch 阻塞提交',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  const qbtCashMatch=/<input\s+type="number"\s+id="qbt-cash"([^>]*)>/.exec(liveSrc);
  assert.ok(qbtCashMatch,'应存在 #qbt-cash 输入框');
  const attrs=qbtCashMatch[1];
  const min=Number(/min="([^"]+)"/.exec(attrs)[1]);
  const max=Number(/max="([^"]+)"/.exec(attrs)[1]);
  const step=Number(/step="([^"]+)"/.exec(attrs)[1]);
  const val=Number(/value="([^"]+)"/.exec(attrs)[1]);
  assert.ok(val>=min&&val<=max,'默认值应在 min/max 区间内');
  assert.equal(val,100);
  assert.equal(step * 10000,1,'按元试算应保留到 0.0001 万');
  assert.equal(((val-min)*10000)%(step*10000),0,'以整数元核对步长');
  assert.match(liveSrc,/id="qbt-lb"[^>]*min="10"[^>]*max="120"[^>]*step="1"/);
  assert.match(liveSrc,/id="qbt-bth"[^>]*min="0\.2"[^>]*max="1\.5"[^>]*step="0\.05"/);
  assert.match(liveSrc,/id="qbt-sth"[^>]*min="-1\.5"[^>]*max="-0\.2"[^>]*step="0\.05"/);
});

test('live.js 选股排序与委托表单前端校验与后端 A 股手数规则一致',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  // 提取纯函数段在隔离 VM 中验证，避免触发页面启动 DOM 依赖
  const start=liveSrc.indexOf('function normalizeCodeClient');
  const end=liveSrc.indexOf('// 客户端内存 SWR 缓存');
  assert.ok(start>0&&end>start,'应定位到纯辅助函数定义区');
  const ctx={};
  runInNewContext(
    liveSrc.slice(start,end)+'\n;this.__api={sortScreenerRows,validateOrderTicketInput};',
    ctx,
  );
  const {sortScreenerRows,validateOrderTicketInput}=ctx.__api;

  const rows=[
    {code:'sh.600519',price:1500,pct_change:1.2,total_score:80},
    {code:'sz.300750',price:210,pct_change:null,total_score:70},
    {code:'sh.688256',price:600,pct_change:5.5,total_score:90},
  ];
  assert.deepEqual([...sortScreenerRows(rows,'price','desc').map(r=>r.code)],['sh.600519','sh.688256','sz.300750']);
  assert.deepEqual([...sortScreenerRows(rows,'price','asc').map(r=>r.code)],['sz.300750','sh.688256','sh.600519']);
  // 缺失值无论升序降序都在末尾
  assert.equal(sortScreenerRows(rows,'pct_change','desc')[2].code,'sz.300750');
  assert.equal(sortScreenerRows(rows,'pct_change','asc')[2].code,'sz.300750');

  // 主板/创业板买入 50 股拦截并给中文提示
  const badMain=validateOrderTicketInput({code:'sh.601398',side:'buy',orderType:'limit',limitPriceRaw:'8.5',quantityRaw:'50'});
  assert.equal(badMain.ok,false);
  assert.equal(badMain.field,'qty');
  assert.match(badMain.message,/100 股整数倍/);

  // 科创板 200 股起、可 1 股递增
  assert.equal(validateOrderTicketInput({code:'sh.688256',side:'buy',orderType:'limit',limitPriceRaw:'600',quantityRaw:'150'}).ok,false);
  assert.equal(validateOrderTicketInput({code:'sh.688256',side:'buy',orderType:'limit',limitPriceRaw:'600',quantityRaw:'201'}).ok,true);

  // 零股清仓卖出（150/150）允许，非清仓零股（150/250）拦截
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'sell',orderType:'market',limitPriceRaw:'',quantityRaw:'150',sellableQty:150}).ok,true);
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'sell',orderType:'market',limitPriceRaw:'',quantityRaw:'150',sellableQty:250}).ok,false);

  // 限价单空价格或 0 价格拦截；市价单忽略价格
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'buy',orderType:'limit',limitPriceRaw:'0',quantityRaw:'100'}).field,'price');
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'buy',orderType:'market',limitPriceRaw:'',quantityRaw:'100'}).ok,true);
});

test('live.js 新增弹窗与快捷单满足 HTML5 step 对齐、精算开关不误展筛选面板、全局提醒入口与单一 Escape 监听',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  const htmlSrc=readFileSync(join(__dirname,'live.html'),'utf8');

  // 1. 调仓/改成本输入框 min="0.0001" 对齐 step="0.0001"，允许 2~4 位小数成本价
  assert.match(liveSrc,/id="adj-pos-cost"[^>]*min="0\.0001"[^>]*step="0\.0001"/);

  // 2. 到价提醒涨跌幅模式 min='0.3'、step='0.1'、max='30'，兼容内置 5.0 / 4.0 / 4.5 预设
  assert.match(liveSrc,/thEl\.step = isPx \? pStep : '0\.1';/);
  assert.match(liveSrc,/thEl\.min = isPx \? pStep : '0\.3';/);
  assert.match(liveSrc,/thEl\.max = isPx \? '1000000' : '30';/);
  for (const presetVal of [4.0, 4.5, 5.0]) {
    const steps = (presetVal - 0.3) / 0.1;
    assert.ok(Math.abs(steps - Math.round(steps)) < 1e-9, `预设 ${presetVal} 应严格对齐 min=0.3 step=0.1`);
  }

  // 3. 重置账户本金使用 step="1" + Math.round，避免实盘导入后非整千本金触发 stepMismatch
  assert.match(liveSrc,/name="initial_cash" step="1" min="10000"/);

  // 4. 看盘快捷下单联动止损输入框在卖出或未勾选时禁用，避免隐藏控件阻塞表单提交
  assert.match(liveSrc,/if \(qoSlPrice\) qoSlPrice\.disabled = qSide !== 'buy' \|\| !\(qoSlChk && qoSlChk\.checked\);/);

  // 5. countActiveScreenerFilters 不计入 enrich_bars，点击顶栏「⚡ 160日K线精算」不会弹开筛选面板
  const fnStart = liveSrc.indexOf('function countActiveScreenerFilters(f)');
  const fnEnd = liveSrc.indexOf('\nfunction ', fnStart + 1);
  const ctx = {};
  runInNewContext(liveSrc.slice(fnStart, fnEnd) + '\n;this.__fn = countActiveScreenerFilters;', ctx);
  assert.equal(ctx.__fn({enrich_bars: true}), 0);
  assert.equal(ctx.__fn({enrich_bars: true, exclude_st: true, min_roe: '12'}), 2);

  // 6. 全局到价提醒入口与 bootstrap price_alerts 留存
  assert.match(htmlSrc,/id="alerts-center-btn"/);
  assert.match(htmlSrc,/id="alerts-center-badge"/);
  assert.match(liveSrc,/price_alerts: Array\.isArray\(boot\.price_alerts\)/);
  assert.match(liveSrc,/function openGlobalPriceAlertsModal\(\)/);

  // 7. 全局 Escape 监听统一由 initActionModals 单点关闭最顶层弹窗
  const guideStart = liveSrc.indexOf('function initGuideModal()');
  const guideEnd = liveSrc.indexOf('\nfunction ', guideStart + 1);
  assert.equal(liveSrc.slice(guideStart, guideEnd).includes("ev.key === 'Escape'"), false);
});

test('v2.2 深链保真路由、事件雷达三态分类、买前组合影响预演与手机 390px 首屏优先级',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  const htmlSrc=readFileSync(join(__dirname,'live.html'),'utf8');
  const cssSrc=readFileSync(join(__dirname,'live.css'),'utf8');

  const start=liveSrc.indexOf('function normalizeCodeClient');
  const end=liveSrc.indexOf('// 客户端内存 SWR 缓存');
  assert.ok(start>0&&end>start,'应定位到纯辅助函数定义区');
  const ctx={URLSearchParams};
  runInNewContext(
    liveSrc.slice(start,end)+'\n;this.__api={calcTradeFeeClient,calcOrderImpactPreview,normalizeDeepLinkRoute,classifyEventRadarState};',
    ctx,
  );
  const {calcTradeFeeClient,calcOrderImpactPreview,normalizeDeepLinkRoute,classifyEventRadarState}=ctx.__api;

  // 1. URL 深链解析：支持 ?stock= / ?code= / ?date= / ?horizon= / ?method= 以及 #report / #backtest 内嵌查询串，绝不误回退默认股
  const r1=normalizeDeepLinkRoute('#report','?date=2024-06-28&stock=sz.002594');
  assert.equal(r1.route,'watch');
  assert.equal(r1.rawAnchor,'report');
  assert.equal(r1.params.get('code'),'sz.002594');
  assert.equal(r1.requestedDate,'2024-06-28');
  assert.equal(r1.autoOpenBacktest,false);

  const r2=normalizeDeepLinkRoute('#report?stock=002594&date=2024-06-28&horizon=20&method=momentum','');
  assert.equal(r2.route,'watch');
  assert.equal(r2.params.get('code'),'sz.002594');
  assert.equal(r2.requestedDate,'2024-06-28');
  assert.equal(r2.requestedHorizon,'20');
  assert.equal(r2.resolvedMode,'trend');
  assert.equal(r2.requestedMethod,'momentum');

  const r3=normalizeDeepLinkRoute('#backtest','?stock=688256&horizon=60');
  assert.equal(r3.route,'watch');
  assert.equal(r3.params.get('code'),'sh.688256');
  assert.equal(r3.resolvedMode,'trend');
  assert.equal(r3.autoOpenBacktest,true);

  // 2. 事件雷达三态分类：查询失败或部分子接口超时必须返回 watch 琥珀提示，绝不能伪装成安全绿灯 bull
  const evFail=classifyEventRadarState({fetch_status:'failed',fetch_error:'timeout',risk_flags:[],announcements:[]});
  assert.equal(evFail.tone,'watch');
  assert.notEqual(evFail.tone,'bull');
  assert.match(evFail.badgeText,/未查成/);

  const evPartial=classifyEventRadarState({fetch_status:'partial',risk_flags:[],announcements:[]});
  assert.equal(evPartial.tone,'watch');
  assert.match(evPartial.badgeText,/部分/);

  const evClean=classifyEventRadarState({fetch_status:'ok',risk_flags:[],announcements:[]});
  assert.equal(evClean.tone,'bull');

  const evPartialWithRisk=classifyEventRadarState({fetch_status:'partial',risk_flags:['近30日存在大额解禁'],announcements:[]});
  assert.equal(evPartialWithRisk.tone,'bear');

  // 3. 下单前「如果买这一手」组合影响计算：寒武纪 600 元买 200 股，手续费 31.20，剩余现金 879968.80，占比 12.0%
  assert.equal(calcTradeFeeClient('sh.688256','buy',120000),31.2);
  assert.equal(calcTradeFeeClient('sz.000001','buy',10000),5.10);
  assert.equal(calcTradeFeeClient('sz.000001','sell',10500),10.36);
  assert.equal(calcTradeFeeClient('sz.159915','sell',10500),5);
  assert.equal(calcTradeFeeClient('sz.000001','sell',2),2);
  const imp=calcOrderImpactPreview({
    code:'sh.688256',
    industry:'半导体',
    side:'buy',
    price:600,
    quantity:200,
    accountSummary:{available_cash:1000000,total_assets:1000000},
    positions:[],
  });
  assert.equal(imp.affordable,true);
  assert.equal(imp.estimatedFee,31.2);
  assert.equal(imp.availableCashAfter,879968.8);
  assert.equal(imp.stockWeightAfterPct,12.0);
  assert.equal(imp.industryWeightAfterPct,12.0);
  assert.equal(imp.warnings.length,0);

  // 单票超 30% 集中度自动给出风险预警
  const impHeavy=calcOrderImpactPreview({
    code:'sh.688256',
    industry:'半导体',
    side:'buy',
    price:600,
    quantity:700,
    accountSummary:{available_cash:1000000,total_assets:1000000},
    positions:[],
  });
  assert.equal(impHeavy.stockWeightAfterPct,42.0);
  assert.ok(impHeavy.warnings.some(w=>w.includes('30%')));

  // 4. 单股回测正名为「技术信号回测」、复盘日期缓存键隔离且移动端 390px 首屏优先级组件与样式到位
  assert.match(htmlSrc,/id="bt-modal-title">技术信号回测</);
  assert.match(liveSrc,/id="closing-cand-section"/);
  assert.match(liveSrc,/review-date-picker/);
  assert.match(liveSrc,/source_snapshot_id/);
  assert.match(liveSrc,/mobile-market-compact/);
  assert.match(liveSrc,/mobile-stock-focus-bar/);
  assert.match(cssSrc,/\.mobile-market-compact/);
  assert.match(cssSrc,/\.mobile-stock-focus-bar/);
  const sectionIds=['wrap-section','checkup-section','plan-section','review-evidence','closing-cand-section','scorecard-section'];
  const sections=sectionIds.map(id=>liveSrc.indexOf('id="'+id+'"'));
  assert.ok(sections.every((value,i)=>value>=0 && (!i||value>sections[i-1])));
  assert.match(liveSrc,/<details id="review-evidence"/);
  assert.doesNotMatch(cssSrc+readFileSync(join(__dirname,'workspace.css'),'utf8'),
    /#(?:wrap|checkup|plan|closing-cand|scorecard)-section\s*\{[^}]*\border\s*:/);
});

test('v2.2 复审回归：历史复盘顶部大盘条与手机速览条隔离最新日实时数据，且模拟跟单 snapshot_id 贯穿交易票据/普通单/条件单并在切股时清理',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');

  // 1. 提取 renderMarketStripHtml 及其依赖格式化函数，在隔离 VM 中直接渲染历史缺失概览
  const fmtStart=liveSrc.indexOf('const HTML_ESCAPE_MAP');
  const fmtEnd=liveSrc.indexOf('// 客户端内存 SWR 缓存');
  const numStart=liveSrc.indexOf('function fmtNum(');
  const numEnd=liveSrc.indexOf('\nfunction ',liveSrc.indexOf('function signClass(')+1);
  const stripStart=liveSrc.indexOf('function renderMarketStripHtml(overview)');
  const stripEnd=liveSrc.indexOf('\nfunction cleanupActiveChart()',stripStart);
  assert.ok(fmtStart>0&&fmtEnd>fmtStart&&numStart>0&&numEnd>numStart&&stripStart>0&&stripEnd>stripStart,'应定位到格式化与顶部大盘条渲染函数');
  const ctx={};
  runInNewContext(
    liveSrc.slice(fmtStart,fmtEnd)+'\n'+liveSrc.slice(numStart,numEnd)+'\n'+liveSrc.slice(stripStart,stripEnd)+'\n;this.__render=renderMarketStripHtml;',
    ctx,
  );
  const histHtml=ctx.__render({
    is_historical_snapshot:true,
    trade_date:'2026-12-02',
    session:{today:'2026-12-02',state:'historical',is_trading_hours:false,label:'历史收盘切片'},
    indices:[
      {code:'sh.000001',name:'上证指数',price:3588.12,change:-12.4,pct_change:-0.34,turnover_yi:7600,missing:false},
      {code:'sz.399001',name:'深证成指',price:null,change:null,pct_change:null,turnover_yi:null,missing:true},
    ],
    breadth:{
      available:false,
      missing:true,
      up_count:null,
      down_count:null,
      flat_count:null,
      total_turnover_yi:null,
      temperature:null,
      temperature_label:'历史未存档',
      action_hint:'历史日期（2026-12-02）未存档全市场涨跌家数与情绪温度，已隔离最新日实时数据',
      suggested_pos_cap_pct:null,
    },
    leading_sectors:[],
    lagging_sectors:[],
    sectors_available:false,
    sectors_unavailable_note:'历史日期（2026-12-02）无板块盘中涨跌排行存档',
  });
  assert.match(histHtml,/3,588\.12|3588\.12/);
  assert.match(histHtml,/缺该日行情/);
  assert.match(histHtml,/历史未存档/);
  assert.match(histHtml,/两市成交额未存档/);
  assert.match(histHtml,/无板块盘中涨跌排行存档/);
  assert.match(histHtml,/2026-12-02 · 历史收盘切片/);
  assert.equal(histHtml.includes('4567.89'),false);
  assert.equal(histHtml.includes('板块数据同步中'),false);
  assert.equal(histHtml.includes('涨 null'),false);

  // 2. 候选跟单 snapshot_id 贯穿交易票据、普通单与条件单，且切换股票代码自动清除旧关联
  assert.match(liveSrc,/params\.get\('snapshot_id'\)/);
  assert.match(liveSrc,/id="tt-snap-banner"/);
  assert.match(liveSrc,/const effSnapId = \(linkedSnapshotId !== null && normalizeCodeClient\(ttCode\.value\) === linkedSnapshotCode\)/);
  assert.match(liveSrc,/function checkSnapshotLinkCode\(candidateCode\)/);
});

test('v2.2 复盘成绩单逐笔查账：原生 details 展开账本、两口径分开表述与订单号可定位',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  const cssSrc=readFileSync(join(__dirname,'live.css'),'utf8');
  // 1. 逐笔账本使用原生 <details>/<summary>，含被剔除样本数、订单号深链及两口径分离对账卡
  assert.match(liveSrc,/<details class="scorecard-ledger-details"/);
  assert.match(liveSrc,/#trade\?tab=manual&order_id=/);
  assert.match(liveSrc,/候选批次归因口径/);
  assert.match(liveSrc,/账户移动平均成本口径/);
  assert.match(liveSrc,/t1_redirected_sells/);
  assert.match(liveSrc,/valuation_missing_count/);
  assert.match(liveSrc,/signal_excluded_count/);
  // 2. 交易页支持解析 order_id 并定位高亮订单行
  assert.match(liveSrc,/params\.get\('order_id'\)/);
  assert.match(liveSrc,/id="manual-order-row-\$\{o\.id\}"/);
  assert.match(liveSrc,/order-row-highlight/);
  // 3. CSS 含桌面与移动端单列响应样式
  assert.match(cssSrc,/\.scorecard-ledger-details/);
  assert.match(cssSrc,/\.scorecard-recon-grid/);
  assert.match(cssSrc,/tr\.order-row-highlight/);
});

test('复盘从同一卖单返回原批次并恢复焦点，不串日期或策略周期', () => {
  const src = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const scope = {currentMode: 'swing'};
  runInNewContext(src.slice(src.indexOf('function fetchReviewData('), src.indexOf('function mountReviewDom(')), scope);
  function review(day = '2026-12-04') {
    const batches = ['4', '9', 'independent'].map(id => {
      const link = {
        hash: `#trade?tab=manual&order_id=3&review_date=${day}`,
        focus() { this.focused = true; },
        scrollIntoView() { this.scrolled = true; },
      };
      return {
        dataset: id === 'independent' ? {ledgerIndependent: '1'} : {ledgerSnapshotId: id},
        open: false, link, querySelectorAll: () => [link],
      };
    });
    scope.bindReviewOrderLinks({querySelectorAll: () => batches}, day);
    return batches;
  }
  let ledgers = review();
  for (const origin of [1, 0, 2]) {
    ledgers[origin].link.onclick({});
    ledgers = review();
    assert.deepEqual(ledgers.map(b => b.open), ledgers.map((_, i) => i === origin));
    assert.ok(ledgers[origin].link.focused && ledgers[origin].link.scrolled);
  }
  ledgers[1].link.onclick({});
  assert.ok(review('2026-12-03').every(b => !b.open));
  assert.ok(review().every(b => !b.open));
  review()[0].link.onclick({});
  scope.currentMode = 'trend';
  assert.ok(review().every(b => !b.open));
  review()[1].link.onclick({metaKey: true});
  assert.ok(review().every(b => !b.open));
});

function simulationView() {
  const src = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const section = (start, end) => src.slice(src.indexOf(start), src.indexOf(end, src.indexOf(start)));
  const scope = {};
  runInNewContext([
    "'use strict';",
    section('const HTML_ESCAPE_MAP', 'function renderRichText'),
    section('function normalizeCodeClient', 'function sortScreenerRows'),
    section('function fmtNum', 'function showToast'),
    section('function renderDualCurveSvg', '/* ==================== 页面 1'),
    section('function tradeDisclosure', 'function openQuantBotModal'),
    section('let cachedActiveBotCount', 'let cachedAiPaidEngine'),
    section('function buildQuantPeriodPresets', 'let quantCopyDialogSeq'),
    section('function mountQuantAutoDom', 'async function fetchOptionalStock'),
  ].join('\n'), scope);
  return scope;
}

test('模拟收益只连接有净值的连续日期，缺失与真实零收益分别显示', () => {
  const {renderAccountCurve} = simulationView();
  const points = [0, null, 1.25].map((bench, i) => ({
    date: '2026-12-0' + (i + 2), return_pct: 0, benchmark_return_pct: bench,
  }));
  const html = renderAccountCurve(points, 'return_pct', '手动账户');
  assert.match(html, /沪深300指数（000300） \+1\.25%/);
  assert.match(html, /手动账户 0\.00%/);
  assert.match(html, /stroke-dasharray="5 3" d="M[^"]+ M[^"]+"/);
  const gap = renderAccountCurve(points.slice(0, 2), 'return_pct', '手动账户');
  assert.match(gap, /基准缺失/);
  assert.doesNotMatch(gap, /NaN|undefined|Infinity/);
  assert.match(renderAccountCurve(points.slice(0, 1), 'return_pct', '手动账户'), /仅有一天净值/);
});

test('自动成交卡片沿用原单，ETF 三位价、零盈亏和顺延单不混淆', () => {
  const {renderBotOrder} = simulationView();
  const sale = {
    id: 8, trade_date: '2026-12-04', signal_date: '2026-12-03', code: 'sh.510300',
    name: '沪深300ETF', side: 'sell', side_label: '卖出', quantity: 200, exec_price: 4.123,
    amount: 824.60, fee: 5, realized_pnl: 0, status: 'filled', status_label: '已成交', reason: '<预设>',
  };
  const filled = renderBotOrder(sale);
  assert.match(filled, /4\.123<\/td>/);
  assert.match(filled, /5\.00元/);
  assert.match(filled, /已实现盈亏">0\.00<\/td>/);
  assert.match(filled, /aria-controls="auto-fill-8"/);
  assert.match(filled, /&lt;预设&gt;/);
  const skipped = renderBotOrder({...sale, status: 'skipped', status_label: '已顺延', realized_pnl: null});
  assert.match(skipped, /已顺延/);
  assert.doesNotMatch(skipped, /4\.123|5\.00元|成交额/);
});

test('看盘主线沿用上海交易时段，空状态与巡检失败可区分',async()=>{
  const actions=readFileSync(join(__dirname,'actions.js'),'utf8');
  const data={items:[],health:{jobs:{}},windows:[],last_success_at:null,next_window:null};
  const center=runInNewContext(actions+'\nActionCenter',{
    api:async path=>path==='/api/auth/session'?{user:{id:1}}:data,
    cacheEpoch:0,inflightGets:new Map(),readCache:()=>null,writeCache:()=>{},
    navGeneration:4,redirectingToAuth:false,currentUser:{id:1},
    escapeHtml:value=>String(value).replaceAll('<','&lt;'),logBackgroundWarning:err=>{throw err;}
  });
  const root={isConnected:true,querySelectorAll:()=>[]};
  for(const [state,clock,label,dest] of [
    ['closed','08:00','盘前','#review'],['pre_open','09:23','盘前','#review'],
    ['trading','10:10','盘中','#actions'],['lunch','12:10','午间休市','#actions'],
    ['closed','20:00','盘后','#review'],['weekend','12:00','周末休市','#periodic?source=simulation'],
    ['holiday','15:00','休市或行情未更新','#review'],['unknown','10:10','时段待确认','#actions']
  ]){
    await center.home(root,4,{state,now:'2026-12-09 '+clock+':00'});
    const primary=root.innerHTML.split('<details>')[0];
    assert.ok(primary.includes('>'+label+'</strong>')&&primary.includes('href="'+dest+'"'),state);
    assert.doesNotMatch(primary,/暂无巡检记录|未排定|没有风险/);
    assert.match(root.innerHTML,/<details><summary>检查状态<\/summary>[\s\S]*未排定/);
  }
  data.health.jobs.patrol={status:'failed',reason:'<b>异常</b>'};
  await center.home(root,4,{state:'trading'});
  assert.match(root.innerHTML,/<summary>部分检查未完成<\/summary>/);
  assert.doesNotMatch(root.innerHTML,/<b>异常/);
});

test('切股只复用核验过的待办，写失效、切号和失败都不回填', async()=>{
  const data={items:[],health:{jobs:{}},windows:[]};
  const calls=[],cache=new Map(),warnings=[];
  const root=()=>({isConnected:true,innerHTML:'',querySelectorAll:()=>[]});
  let owner=1,answer=data,resets=0,reloads=0;
  const ctx={
    api:async path=>{calls.push(path);return path==='/api/auth/session'?{user:{id:owner}}:answer;},
    navGeneration:1,redirectingToAuth:false,currentUser:{id:1},cacheEpoch:1,inflightGets:new Map(),
    swrCache:cache,readCache:k=>cache.get(k),writeCache:(key,value)=>cache.set(key,{fresh:true,data:value}),
    resetClientSessionState:()=>{resets++;},location:{reload:()=>{reloads++;}},
    escapeHtml:String,logBackgroundWarning:e=>warnings.push(e)
  };
  const center=runInNewContext(readFileSync(join(__dirname,'actions.js'),'utf8')+'\nActionCenter',ctx);
  const mount=(node,state='trading')=>center.home(node,ctx.navGeneration,{state});
  const first=root(), second=root(), third=root();
  const p1=mount(first);
  ctx.navGeneration++;
  await Promise.all([p1,mount(second)]);
  await mount(third,'closed');
  assert.equal(first.innerHTML,'');
  assert.match(second.innerHTML,/盘中/);
  assert.match(third.innerHTML,/盘后/);
  assert.deepEqual(calls,['/api/v2/actions','/api/auth/session']);
  assert.equal(ctx.inflightGets.size,0);

  cache.clear();
  const delayed=Promise.withResolvers();
  answer=delayed.promise;
  const old=root(), waiting=mount(old);
  ctx.cacheEpoch++;
  ctx.inflightGets.clear();
  delayed.resolve(data);
  await waiting;
  assert.equal(old.innerHTML,'');
  assert.equal(cache.size,0);

  // 切回标签时，同一账户在别处可能已更新待办。即使旧请求最后到，也只能显示新数据。
  const hidden=Promise.withResolvers();
  answer=hidden.promise;
  const active=root(), pending=mount(active);
  center.clearCache();
  answer={...data, health:{jobs:{patrol:{status:'failed',reason:'最新检查异常'}}}};
  const newer=root();
  const latest=mount(newer);
  hidden.resolve(data);
  await Promise.all([pending,latest]);
  assert.match(newer.innerHTML,/最新检查异常/);
  assert.match(active.innerHTML,/最新检查异常/);
  assert.equal(cache.get('actions:home:1').data,answer);
  cache.clear();

  for (const invalid of [null,Promise.reject(new Error('网络不可用'))]) {
    answer=invalid;
    const failed=root();
    await mount(failed);
    assert.match(failed.innerHTML,/读取失败/);
    assert.equal(ctx.inflightGets.size,0);
    assert.equal(cache.size,0);
  }
  assert.equal(warnings.length,2);
  answer=data;
  owner=2;
  const changed=root();
  await mount(changed);
  assert.deepEqual([resets,reloads,cache.size,changed.innerHTML],[1,1,0,'']);
  ctx.currentUser={id:2};
  await mount(changed);
  assert.match(changed.innerHTML,/盘中/);
});

test('四大主入口只决定高亮，不丢失历史日期、凭证和订单参数',()=>{
  const guide=runInNewContext(readFileSync(join(__dirname,'guide.js'),'utf8')+'\nGuide',{
    resolveTradeTab:params=>params.get('tab')||'manual'
  });
  for(const [route,query,view,parent] of [
    ['actions','date=2026-12-09','actions','review'],['personal','view=import','personal','trade'],
    ['periodic','source=personal','periodic','review'],['periodic','source=simulation','simulation','review'],
    ['screener','view=selection','selection','screener'],['trade','order_id=7&tab=manual','trade','trade'],
    ['trade','tab=quant','quant','trade'],['trade','tab=analytics','analytics','trade']
  ]){
    const params=new URLSearchParams(query);
    assert.equal(guide.identify(route,params),view);
    assert.equal(guide.parent(view),parent);
    assert.equal(params.toString(),query);
  }
});

test('本机 v1 使用痕迹不能替代关闭选择，v2 明确偏好始终优先',()=>{
  const saved = new Map();
  const onboard = runInNewContext(readFileSync(join(__dirname,'onboarding.js'),'utf8')+'\nOnboarding',{
    currentUser:null,localStorage:{getItem:k=>saved.get(k)??null},
    Guide:{how:(_view,folded)=>folded},byId:()=>({querySelector:()=>({})}),
    logBackgroundWarning:err=>{throw err;}
  });
  for(const [legacy,v2,folded] of [
    [{done:['analysis']},null,false],[{dismissed:true},null,true],[{hidden:true},null,true],
    [{hidden:true},{hidden:false},false],[{}, {dismissed:true},true]
  ]){
    saved.set('guanshi_onboard_v1:local',JSON.stringify(legacy));
    saved.set('guanshi_onboard_v2:local',v2 && JSON.stringify(v2));
    onboard.start({});
    assert.equal(onboard.tip('watch'),folded);
  }
});

test('触屏伪 hover 拦截、桌面悬停保留、在途 boot_bundle 去重与失败/异模式回退', async () => {
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const section = (start, end) => {
    const s = liveSrc.indexOf(start);
    const e = liveSrc.indexOf(end, s);
    assert.ok(s >= 0 && e > s, `应定位代码段: ${start} -> ${end}`);
    return liveSrc.slice(s, e);
  };

  const apiCalls = [];
  let apiHandler = async () => ({});
  const ctx = {
    URLSearchParams,
    Date,
    Math,
    Map,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Promise,
    Error,
    currentMode: 'swing',
    currentPeriod: 'day',
    redirectingToAuth: false,
    cachedBootstrap: null,
    syncGlobalPriceAlertsBadge: () => {},
    logBackgroundWarning: () => {},
    window: {__guanshiBoot: null},
    api: async url => {
      apiCalls.push(url);
      return apiHandler(url);
    },
  };
  runInNewContext([
    section('function normalizeCodeClient', '// 客户端内存 SWR 缓存'),
    section('// 客户端内存 SWR 缓存', 'function syncGlobalPriceAlertsBadge'),
    section('const bootCacheKey', 'function invalidateDataCache'),
    section('function fetchCached', 'function ensureSession'),
    section('async function fetchWatchNetwork', 'async function fetchDeepLinkClosingArchive'),
    ';this.__api = {shouldAllowHoverPrefetch, hasPendingEarlyBootForStock, bootBundleInflightKey, fetchWatchNetwork, fetchStockWorkspace, prefetchStock, swrCache, inflightGets, window};',
  ].join('\n'), ctx);

  const {
    shouldAllowHoverPrefetch,
    hasPendingEarlyBootForStock,
    fetchWatchNetwork,
    fetchStockWorkspace,
    prefetchStock,
    swrCache,
    inflightGets,
  } = ctx.__api;

  // 1. 触屏/粗指针/无悬停/触摸冷却拦截；桌面精细鼠标保留
  const desktopMM = q => ({media: q, matches: q === '(hover: hover) and (pointer: fine)'});
  const mobileMM = q => ({media: q, matches: q === '(pointer: coarse)' || q === '(hover: none)'});
  assert.equal(shouldAllowHoverPrefetch({pointerType: 'touch', matchMedia: desktopMM, now: 5000}), false);
  assert.equal(shouldAllowHoverPrefetch({pointerType: 'pen', matchMedia: desktopMM, now: 5000}), false);
  assert.equal(shouldAllowHoverPrefetch({pointerType: 'mouse', sourceCapabilities: {firesTouchEvents: true}, matchMedia: desktopMM, now: 5000}), false);
  assert.equal(shouldAllowHoverPrefetch({pointerType: 'mouse', matchMedia: mobileMM, now: 5000}), false);
  assert.equal(shouldAllowHoverPrefetch({pointerType: 'mouse', matchMedia: desktopMM, lastTouchAt: 4500, now: 5000}), false);
  assert.equal(shouldAllowHoverPrefetch({pointerType: 'mouse', matchMedia: desktopMM, lastTouchAt: 3000, now: 5000}), true);
  assert.equal(shouldAllowHoverPrefetch({pointerType: 'mouse', matchMedia: desktopMM, lastTouchAt: 0, now: 5000}), true);

  // 2. 早启动 __guanshiBoot 在途去重匹配
  const earlyBoot = {
    url: '/api/v2/bootstrap?mode=swing&include_stock=1&period=day&code=600519',
    response: Promise.resolve({}),
  };
  assert.equal(hasPendingEarlyBootForStock('sh.600519', 'day', 'swing', earlyBoot), true);
  assert.equal(hasPendingEarlyBootForStock('sh.600519', 'week', 'swing', earlyBoot), false);
  assert.equal(hasPendingEarlyBootForStock('sh.600519', 'day', 'trend', earlyBoot), false);
  assert.equal(hasPendingEarlyBootForStock('sz.300750', 'day', 'swing', earlyBoot), false);
  assert.equal(hasPendingEarlyBootForStock('sh.600519', 'day', 'swing', {...earlyBoot, response: null}), false);

  // 3. 在途 boot_bundle 拦截同股同周期同模式的 prefetchStock 与 fetchStockWorkspace，不发重复 stock 请求
  const bundleDef = Promise.withResolvers();
  const sampleBoot = code => ({
    overview: {trade_date: '2026-12-10', session: {state: 'trading', is_trading_hours: true}},
    watchlist: [{code}],
    account: {summary: {}, positions: []},
    price_alerts: [],
    llm: {},
    stock: {detail: {code, price: 1500, quote_at: '2026-12-10 14:30:00'}, score: {levels: {}}, chart: {}},
  });
  apiHandler = url => {
    if (url.startsWith('/api/v2/bootstrap?')) return bundleDef.promise;
    const qp = new URLSearchParams(url.split('?')[1]);
    return Promise.resolve({detail: {code: qp.get('code'), period: qp.get('period'), mode: qp.get('mode')}, score: {levels: {}}, chart: {}});
  };

  const watchTask = fetchWatchNetwork('600519', 'day', 'swing', true, true);
  assert.equal(apiCalls.length, 1);
  assert.match(apiCalls[0], /^\/api\/v2\/bootstrap\?.*include_stock=1/);

  // 同一只股、同周期、同模式：prefetch 直接跳过，fetchStockWorkspace 复用在途 bundle
  prefetchStock('sh.600519', 'day', 'swing');
  const sharedStockTask = fetchStockWorkspace('sh.600519', 'day', 'swing');
  assert.equal(apiCalls.length, 1);

  // 不同周期 / 不同模式不误复用，直连 /api/v2/stock
  const weekWs = await fetchStockWorkspace('sh.600519', 'week', 'swing');
  const trendWs = await fetchStockWorkspace('sh.600519', 'day', 'trend');
  assert.equal(weekWs.detail.period, 'week');
  assert.equal(trendWs.detail.mode, 'trend');
  assert.equal(apiCalls.length, 3);

  bundleDef.resolve(sampleBoot('sh.600519'));
  const [watchRes, sharedStockRes] = await Promise.all([watchTask, sharedStockTask]);
  assert.equal(watchRes.stockWs.detail.code, 'sh.600519');
  assert.equal(sharedStockRes.detail.price, 1500);
  assert.equal(apiCalls.length, 3);
  assert.equal(inflightGets.size, 0);

  // 4. 在途 boot_bundle 失败时，等待该 bundle 的 fetchStockWorkspace 自动回退直连 /api/v2/stock
  swrCache.clear();
  apiCalls.length = 0;
  const failBundle = Promise.withResolvers();
  apiHandler = url => {
    if (url.startsWith('/api/v2/bootstrap?')) return failBundle.promise;
    return Promise.resolve({detail: {code: 'sz.300750', price: 222}, score: {levels: {}}, chart: {}});
  };
  const failWatchTask = fetchWatchNetwork('sz.300750', 'day', 'swing', true, true);
  const fallbackStockTask = fetchStockWorkspace('sz.300750', 'day', 'swing');
  failBundle.reject(new Error('bootstrap 临时抖动'));
  await assert.rejects(failWatchTask, /临时抖动/);
  const recovered = await fallbackStockTask;
  assert.equal(recovered.detail.code, 'sz.300750');
  assert.equal(recovered.detail.price, 222);
  assert.equal(apiCalls.length, 2);
  assert.match(apiCalls[1], /^\/api\/v2\/stock\?/);

  // 摘要已过期时不能用撮合前的预取仓位拼接撮合后的账户。先取一次完整工作台。
  swrCache.clear();
  apiCalls.length = 0;
  apiHandler = async () => sampleBoot('sh.601398');
  prefetchStock('sh.601398', 'day', 'swing');
  assert.equal(apiCalls.length, 0);
  const joined = await fetchWatchNetwork('sh.601398', 'day', 'swing', true, true);
  assert.equal(joined.stockWs.detail.code, 'sh.601398');
  assert.equal(apiCalls.length, 1);
  assert.match(apiCalls[0], /include_stock=1/);

  // 已有工作台，桌面悬停正在取单股时，显式点击必须复用同一请求。
  const hoverDef = Promise.withResolvers();
  apiHandler = () => hoverDef.promise;
  prefetchStock('sh.600519', 'day', 'swing');
  assert.equal(apiCalls.length, 2);
  const click = fetchStockWorkspace('600519','day','swing');
  hoverDef.resolve(sampleBoot('sh.600519').stock);
  assert.equal((await click).detail.code,'sh.600519');
  assert.equal(apiCalls.length, 2);
  assert.match(apiCalls[1], /^\/api\/v2\/stock\?/);

  // 首次进入且在摘要返回前切换股票，旧的聚合响应不能把新账户和提醒覆盖掉。
  swrCache.clear();
  const delayed = Promise.withResolvers();
  const latest = sampleBoot('sz.300750');
  latest.account.summary.cash = 3800;
  latest.price_alerts.push({status:'triggered'});
  apiHandler = url => url.includes('sh.600519') ? delayed.promise : Promise.resolve(latest);
  const previous = fetchWatchNetwork('600519','day','swing',true,true);
  await fetchWatchNetwork('300750','day','swing',true,true);
  delayed.resolve(sampleBoot('sh.600519'));
  await previous;
  const saved = swrCache.get('bootstrap:swing').data;
  assert.equal(saved.account.summary.cash, 3800);
  assert.equal(saved.price_alerts[0].status, 'triggered');
  assert.equal(ctx.cachedBootstrap, saved);

});

test('SWR 渲染签名跳过无变化后台重绘，不漏 quote_at/身份/持仓/排雷时间并保护脏表单与焦点', () => {
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const pureStart = liveSrc.indexOf('function normalizeCodeClient');
  const pureEnd = liveSrc.indexOf('// 客户端内存 SWR 缓存');
  const bgStart = liveSrc.indexOf('function canBackgroundRefreshDom(');
  const bgEnd = liveSrc.indexOf('function tryPaintRouteFromCache(', bgStart);
  assert.ok(pureStart > 0 && pureEnd > pureStart && bgStart > 0 && bgEnd > bgStart);

  const docState = {activeElement: null, body:{dataset:{view:'watch'}}};
  const ctx = {
    URLSearchParams,
    navGeneration: 5,
    cacheEpoch: 1,
    redirectingToAuth: false,
    activeOrderDirty: false,
    aiRequestInFlight: 0,
    hasOpenModal: () => false,
    Guide: {active: () => false},
    document: docState,
    byId: id => (id === 'workspace-tools' ? {childElementCount: 0, innerHTML: ''} : null),
  };
  runInNewContext(
    liveSrc.slice(pureStart, pureEnd) + '\n' + liveSrc.slice(bgStart, bgEnd)
    + '\n;this.__api = {watchRenderSignature, screenerRenderSignature, reviewRenderSignature, canBackgroundRefreshDom};',
    ctx,
  );
  const {watchRenderSignature, screenerRenderSignature, reviewRenderSignature, canBackgroundRefreshDom} = ctx.__api;

  const baseBoot = {
    overview: {trade_date: '2026-12-10', session: {state: 'closed', is_trading_hours: false, label: '已收盘', now: '2026-12-10 19:00:01'}},
    watchlist: [{code: 'sh.600519', price: 1500}],
    account: {summary: {available_cash: 100000}, positions: []},
    price_alerts: [],
    llm: {},
  };
  const baseStock = {
    detail: {code: 'sh.600519', price: 1500, quote_at: '2026-12-10 15:00:00', fetched_at: '2026-12-10T19:00:01'},
    score: {total_score: 78, levels: {}},
    position: null,
    chart: {period: 'day', bars: [{date: '2026-12-10', close: 1500}]},
  };
  const u1 = {id: 1, role: 'member', display_name: '甲'};

  // 仅 fetched_at 与同阶段 session.now 秒数变化：签名一致，可跳过整页重绘
  const sigA = watchRenderSignature(baseBoot, baseStock, u1);
  const sigB = watchRenderSignature(
    {...baseBoot, overview: {...baseBoot.overview, session: {...baseBoot.overview.session, now: '2026-12-10 19:00:18'}}},
    {...baseStock, detail: {...baseStock.detail, fetched_at: '2026-12-10T19:00:18'}},
    u1,
  );
  assert.equal(sigA, sigB);

  // 跨 09:30（盘前/盘后分支切换）、quote_at、用户身份、持仓、提醒任一变化均改变签名
  const sigPreOpen = watchRenderSignature(
    {...baseBoot, overview: {...baseBoot.overview, session: {...baseBoot.overview.session, now: '2026-12-10 08:30:00'}}},
    baseStock,
    u1,
  );
  assert.notEqual(sigA, sigPreOpen);
  assert.notEqual(sigA, watchRenderSignature(baseBoot, {...baseStock, detail: {...baseStock.detail, quote_at: '2026-12-10 15:00:03'}}, u1));
  assert.notEqual(sigA, watchRenderSignature(baseBoot, baseStock, {id: 2, role: 'member', display_name: '乙'}));
  assert.notEqual(sigA, watchRenderSignature(baseBoot, {...baseStock, position: {quantity: 100, pnl_pct: 1.2}}, u1));
  assert.notEqual(sigA, watchRenderSignature({...baseBoot, price_alerts: [{id: 9, status: 'triggered'}]}, baseStock, u1));

  // 选股：忽略非展示 fetched_at，但保留 risk_coverage.fetched_at 与行内行情/分数
  const scBase = {
    pool: 'hs300', total_count: 1, fetched_at: '2026-12-10T19:00:01',
    risk_coverage: {status: 'verified', fetched_at: '2026-12-10 19:00:00', checked: [], unknown: {}, flags: {}, excluded: [], sources: {}},
    rows: [{code: 'sh.600519', price: 1500, total_score: 80, fetched_at: '2026-12-10T19:00:01'}],
  };
  assert.equal(
    screenerRenderSignature(scBase, u1),
    screenerRenderSignature({...scBase, fetched_at: '2026-12-10T19:00:19', rows: [{...scBase.rows[0], fetched_at: '2026-12-10T19:00:19'}]}, u1),
  );
  assert.notEqual(
    screenerRenderSignature(scBase, u1),
    screenerRenderSignature({...scBase, risk_coverage: {...scBase.risk_coverage, fetched_at: '2026-12-10 19:05:00'}}, u1),
  );
  assert.notEqual(
    screenerRenderSignature(scBase, u1),
    screenerRenderSignature({...scBase, rows: [{...scBase.rows[0], price: 1501}]}, u1),
  );

  // 复盘：忽略顶层 fetched_at / session.now，保留 plans 与 checkup 变化
  const revBase = {
    trade_date: '2026-12-10', fetched_at: '2026-12-10T19:00:01',
    overview: baseBoot.overview,
    checkup: [{code: 'sh.600519', price: 1500, fetched_at: '2026-12-10T19:00:01'}],
    plans: [{id: 1, outcome_status: 'pending'}],
  };
  assert.equal(
    reviewRenderSignature(revBase, u1),
    reviewRenderSignature({...revBase, fetched_at: '2026-12-10T19:00:25', checkup: [{...revBase.checkup[0], fetched_at: '2026-12-10T19:00:25'}]}, u1),
  );
  assert.notEqual(
    reviewRenderSignature(revBase, u1),
    reviewRenderSignature({...revBase, plans: [{id: 1, outcome_status: 'triggered'}]}, u1),
  );

  // 表单脏值与表单焦点保护
  const makeScreen = (controls = [], switching = false) => ({
    classList: {contains: cls => switching && cls === 'watch-switching'},
    contains: el => Boolean(el && el._inScreen),
    querySelectorAll: () => controls,
  });
  const cleanInput = {tagName: 'INPUT', type: 'text', value: '100', defaultValue: '100', disabled: false, _inScreen: true};
  const dirtyInput = {tagName: 'INPUT', type: 'text', value: '200', defaultValue: '100', disabled: false, _inScreen: true};
  const formButton = {tagName: 'BUTTON', _inScreen: true, closest: sel => (sel.includes('form') ? {} : null)};

  assert.equal(canBackgroundRefreshDom(makeScreen([cleanInput]), 5, 0), false);
  assert.equal(canBackgroundRefreshDom(makeScreen([cleanInput]), 5, 1), true);
  assert.equal(canBackgroundRefreshDom(makeScreen([cleanInput], true), 5, 1), false);
  assert.equal(canBackgroundRefreshDom(makeScreen([dirtyInput]), 5, 1), false);
  docState.activeElement = cleanInput;
  assert.equal(canBackgroundRefreshDom(makeScreen([cleanInput]), 5, 1), false);
  docState.activeElement = formButton;
  assert.equal(canBackgroundRefreshDom(makeScreen([cleanInput]), 5, 1), false);
  docState.activeElement = null;
  assert.equal(canBackgroundRefreshDom(makeScreen([cleanInput]), 4, 1), false);
});

test('手机切股即时反馈、旧股 inert 锁定、左栏可继续点击、一次定位与紧凑布局契约', () => {
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const wsCss = readFileSync(join(__dirname, 'workspace.css'), 'utf8');
  const pureStart = liveSrc.indexOf('function normalizeCodeClient');
  const pureEnd = liveSrc.indexOf('// 客户端内存 SWR 缓存');
  const fnStart = liveSrc.indexOf('function isCompactWatchViewport(');
  const fnEnd = liveSrc.indexOf('function mountWatchDom(', fnStart);
  assert.ok(pureStart > 0 && pureEnd > pureStart && fnStart > 0 && fnEnd > fnStart);

  function mkClassList() {
    const s = new Set();
    return {
      add: c => s.add(c),
      remove: c => s.delete(c),
      contains: c => s.has(c),
      toggle: (c, f) => (f ? s.add(c) : s.delete(c)),
    };
  }
  function mkEl(id, extra = {}) {
    const attrs = new Map();
    return {
      id,
      inert: false,
      disabled: false,
      textContent: '',
      dataset: {},
      classList: mkClassList(),
      setAttribute: (k, v) => attrs.set(k, String(v)),
      removeAttribute: k => attrs.delete(k),
      getAttribute: k => attrs.get(k) ?? null,
      querySelectorAll: () => [],
      contains: () => false,
      ...extra,
    };
  }

  let bannerScrolls = 0;
  let bannerTop = 200;
  let isMobile = true;
  let guideRunning = false;
  let blurred = false;

  const statusStore = {el: null};
  const orderInput = mkEl('qo-price', {blur: () => { blurred = true; }});
  const toggleWatchBtn = mkEl('toggle-watch-btn');
  const bannerTopEl = mkEl('banner-top', {querySelectorAll: () => [toggleWatchBtn]});
  const chartCardEl = mkEl('chart-card', {querySelectorAll: () => [mkEl('period-day')]});
  const rightStackEl = mkEl('right-stack', {
    querySelectorAll: () => [orderInput, mkEl('qo-submit')],
    contains: el => el === orderInput,
  });
  const mobOrderBtn = mkEl('mob-focus-order-btn');
  const mobPlanBtn = mkEl('mob-focus-plan-btn');
  const mobRailBtn = mkEl('mob-focus-rail-btn');
  const railBtnA = mkEl('rail-a', {dataset: {pickCode: 'sh.600519'}});
  const railBtnB = mkEl('rail-b', {dataset: {pickCode: 'sz.300750'}});
  const railListEl = mkEl('watch-rail-list', {querySelectorAll: () => [railBtnA, railBtnB]});
  const bannerEl = mkEl('stock-banner', {
    prepend: el => { statusStore.el = el; },
    scrollIntoView: () => { bannerScrolls++; },
    getBoundingClientRect: () => ({top: bannerTop}),
  });
  const screenEl = mkEl('screen', {
    querySelector: sel => (sel === '.stock-banner' ? bannerEl : null),
    querySelectorAll: () => [bannerTopEl, chartCardEl, rightStackEl],
  });

  const elMap = {
    'watch-rail-list': railListEl,
    'mob-focus-order-btn': mobOrderBtn,
    'mob-focus-plan-btn': mobPlanBtn,
    'mob-focus-rail-btn': mobRailBtn,
  };
  const ctx = {
    URLSearchParams,
    pendingWatchFocus: null,
    Guide: {active: () => guideRunning},
    window: {
      innerHeight: 844,
      matchMedia: q => ({matches: isMobile && q.includes('768px')}),
    },
    document: {
      activeElement: orderInput,
      createElement: () => mkEl('watch-switch-status'),
    },
    byId: id => (id === 'watch-switch-status' ? statusStore.el : (elMap[id] || null)),
  };
  runInNewContext(
    liveSrc.slice(pureStart, pureEnd) + '\n' + liveSrc.slice(fnStart, fnEnd)
    + '\n;this.__api = {beginWatchSwitchFeedback, consumePendingWatchFocus, setPending: v => { pendingWatchFocus = v; }, getPending: () => pendingWatchFocus};',
    ctx,
  );
  const {beginWatchSwitchFeedback, consumePendingWatchFocus, setPending, getPending} = ctx.__api;

  // 1. 切股即时反馈：旧股区域置 inert + disabled + 失焦；左栏与返回自选保持可点击
  beginWatchSwitchFeedback(screenEl, '300750', '宁德时代', 'rail');
  assert.equal(screenEl.classList.contains('watch-switching'), true);
  assert.equal(screenEl.getAttribute('aria-busy'), 'true');
  assert.ok(statusStore.el && statusStore.el.textContent.includes('宁德时代 (sz.300750)'));
  assert.equal(bannerTopEl.inert, true);
  assert.equal(toggleWatchBtn.disabled, true);
  assert.equal(chartCardEl.inert, true);
  assert.equal(rightStackEl.inert, true);
  assert.equal(orderInput.disabled, true);
  assert.equal(mobOrderBtn.inert, true);
  assert.equal(mobPlanBtn.inert, true);
  assert.equal(blurred, true);
  // 左侧自选栏与返回按钮未被锁定，可继续快切
  assert.equal(railBtnA.disabled, false);
  assert.equal(railBtnB.disabled, false);
  assert.equal(railBtnB.classList.contains('switching'), true);
  assert.equal(mobRailBtn.inert, false);
  assert.equal(mobRailBtn.disabled, false);
  assert.equal(bannerScrolls, 1);

  // 2. 显式切股只定位一次，后续 SWR/补分不再抢滚动与焦点
  setPending({seq: 9, code: 'sz.300750', source: 'rail'});
  assert.equal(consumePendingWatchFocus(screenEl, 8), false); // 旧 seq 忽略
  assert.equal(bannerScrolls, 1);
  assert.equal(consumePendingWatchFocus(screenEl, 9), true);
  assert.equal(bannerScrolls, 2);
  assert.equal(getPending(), null);
  assert.equal(consumePendingWatchFocus(screenEl, 9), false);
  assert.equal(bannerScrolls, 2);

  // 引导激活时不抢焦点；桌面端横幅已在视口内时不跳滚，滚出视口时才回位
  guideRunning = true;
  setPending({seq: 10, code: 'sz.300750', source: 'route'});
  assert.equal(consumePendingWatchFocus(screenEl, 10), false);
  assert.equal(bannerScrolls, 2);
  guideRunning = false;
  isMobile = false;
  bannerTop = 200;
  setPending({seq: 11, code: 'sz.300750', source: 'rail'});
  assert.equal(consumePendingWatchFocus(screenEl, 11), false);
  assert.equal(bannerScrolls, 2);
  bannerTop = -420;
  setPending({seq: 12, code: 'sz.300750', source: 'rail'});
  assert.equal(consumePendingWatchFocus(screenEl, 12), true);
  assert.equal(bannerScrolls, 3);

  // 3. 手机紧凑排序（banner -> chart -> evaluation -> rail）与防双倍 scroll-margin 契约
  assert.match(wsCss, /#screen\.watch-simple \.stage-stack>\.stock-banner \{order:0;\}/);
  assert.match(wsCss, /#screen\.watch-simple \.stage-stack>\.chart-card \{order:1;\}/);
  assert.match(wsCss, /#screen\.watch-simple \.right-stack>\.evaluation \{order:2;\}/);
  assert.match(wsCss, /#screen\.watch-simple \.rail-card \{order:4;\}/);
  assert.match(wsCss, /#screen\.watch-switching \[inert\]/);
  assert.doesNotMatch(wsCss, /#watch-rail-card,\.stock-banner\s*\{scroll-margin-top:108px;\}/);
  assert.match(liveSrc, /if \(!isActiveWatchView\(\)\) return;/);
  assert.match(liveSrc, /ActionCenter\.clearCache/);
  assert.match(liveSrc, /if \(nextSig !== prevSig\)/);
});

test('选股分帧补齐、刷新接续与切页取消不混入旧行', () => {
  const js = readFileSync(join(__dirname,'live.js'),'utf8');
  const queue = new Map();
  let id = 0;
  const ctx = {
    navGeneration:1, SCREENER_CHUNK_SIZE:24,
    requestAnimationFrame(fn){ queue.set(++id,fn); return id; },
    cancelAnimationFrame(n){ queue.delete(n); }
  };
  runInNewContext(js.slice(js.indexOf('let screenerFrame ='),js.indexOf('function syncGlobalPriceAlertsBadge')),ctx);
  const rows = Array.from({length:120},(_,i)=>'旧'+i);
  const output = rows.slice(0,6);
  const body = {isConnected:true,insertAdjacentHTML(where,html) {
    assert.equal(where,'beforeend');
    output.push(...html.trim().split(' '));
  }};
  const paint = data => ctx.appendScreenerRows(body,1,data,output.length,(r,i)=>{
    assert.equal(data[i],r);
    return r+' ';
  });
  const step = () => {
    assert.equal(queue.size,1);
    const [n,fn] = queue.entries().next().value;
    queue.delete(n);
    fn();
  };
  paint(rows);
  step();
  assert.equal(output.length,6, '首批要单独留出一次绘制机会');
  step();
  assert.equal(output.length,30);
  const fresh = rows.map((v,i)=>i<30 ? v : '新'+i);
  paint(fresh);
  for (const count of [30,54,78,102,120]) {
    step();
    assert.equal(output.length,count);
  }
  assert.deepEqual(output,fresh);
  assert.equal(queue.size,0);
  output.length=6;
  for (const beforeAppend of [false,true]) {
    for (const reason of ['cancel','navigate','detach']) {
      ctx.navGeneration=1;
      body.isConnected=true;
      paint(rows);
      if (beforeAppend) step();
      if (reason==='cancel') ctx.cancelScreenerChunkRender();
      else {
        if (reason==='navigate') ctx.navGeneration++;
        if (reason==='detach') body.isConnected=false;
        step();
      }
      assert.equal(output.length,6);
      assert.equal(queue.size,0,reason);
    }
  }
});

test('看盘只在同账户、同一快照、同版本和提示不变时局部更新', () => {
  const js = readFileSync(join(__dirname,'live.js'),'utf8');
  const ctx = {};
  runInNewContext(js.slice(js.indexOf('function sameWatchSnapshot'),js.indexOf('function syncGlobalPriceAlertsBadge')),ctx);
  const snapshot = {boot:{},epoch:5,userId:1,deepLinkBannerHtml:'',degradedBannerHtml:''};
  assert.equal(ctx.sameWatchSnapshot(null,snapshot),false);
  assert.equal(ctx.sameWatchSnapshot(snapshot,{...snapshot}),true);
  for (const change of [{boot:{}},{epoch:6},{userId:2},{deepLinkBannerHtml:'历史'},{degradedBannerHtml:'估值保护'}]) {
    assert.equal(ctx.sameWatchSnapshot(snapshot,{...snapshot,...change}),false);
  }
});

test('阶段三：20/50/100 万快捷本金、大盘温度推荐栏、看盘关键价位空间、选股行内计划闭环与键盘快捷键安全门控',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  const htmlSrc=readFileSync(join(__dirname,'live.html'),'utf8');
  const cssSrc=readFileSync(join(__dirname,'live.css'),'utf8')+readFileSync(join(__dirname,'workspace.css'),'utf8');

  // 1. 纯函数区在隔离 VM 中执行：关键价位空间与键盘门控不依赖 DOM
  const start=liveSrc.indexOf('function normalizeCodeClient');
  const end=liveSrc.indexOf('// 客户端内存 SWR 缓存');
  assert.ok(start>0&&end>start,'应定位到纯辅助函数定义区');
  const ctx={URLSearchParams};
  runInNewContext(liveSrc.slice(start,end)+'\n;this.__api={levelDistancePct,shortcutKeyAllowed,resolveKeyboardShortcut};',ctx);
  const {levelDistancePct,shortcutKeyAllowed,resolveKeyboardShortcut}=ctx.__api;

  // 现价 1520：支撑 1480 (-2.6%)、压力 1610 (+5.9%)、止损 1445 (-4.9%)、平价 0.0%
  assert.equal(levelDistancePct(1480,1520),'-2.6%');
  assert.equal(levelDistancePct(1610,1520),'+5.9%');
  assert.equal(levelDistancePct(1445,1520),'-4.9%');
  assert.equal(levelDistancePct('1480','1520'),'-2.6%');
  assert.equal(levelDistancePct(1520,1520),'0.0%');
  for (const bad of [null,undefined,'','   ',0,-1,NaN,Infinity,-Infinity,'abc']) {
    assert.equal(levelDistancePct(bad,1520),'',`价位 ${String(bad)} 不应生成百分比`);
    assert.equal(levelDistancePct(1480,bad),'',`现价 ${String(bad)} 不应生成百分比`);
  }
  assert.equal(levelDistancePct(null,null),'');

  // 键盘门控：输入态、组合键、输入法合成、模态框/dialog 打开时一律不拦截；Enter 落在原生可交互元素上放行
  const scr={tagName:'BODY',route:'screener'};
  const act=(key,state=scr,extra={})=>resolveKeyboardShortcut({key,...extra},state);
  assert.equal(act('j'),'screener.next');
  assert.equal(act('ArrowDown'),'screener.next');
  assert.equal(act('k'),'screener.prev');
  assert.equal(act('ArrowUp'),'screener.prev');
  assert.equal(act('Enter'),'screener.open');
  assert.equal(act('f'),'screener.watch');
  assert.equal(act('c'),'screener.compare');
  assert.equal(act('p'),'screener.plan');
  assert.equal(act('?'),'help.open');
  assert.equal(act('j',scr,{repeat:true}),'screener.next');
  assert.equal(act('p',scr,{repeat:true}),null);
  assert.equal(act('?',scr,{repeat:true}),null);
  assert.equal(act('j',scr,{defaultPrevented:true}),null);
  for (const tagName of ['INPUT','TEXTAREA','SELECT']) {
    const st={tagName,route:'screener'};
    for (const key of ['j','k','ArrowDown','ArrowUp','Enter','f','c','p','?','[',']']) {
      assert.equal(act(key,st),null,`${tagName} 内敲 ${key} 不得误触`);
    }
    assert.equal(shortcutKeyAllowed({key:'j'},st),false);
  }
  const ce={tagName:'DIV',isContentEditable:true,route:'screener'};
  for (const key of ['j','f','p','?']) assert.equal(act(key,ce),null,`contenteditable 内敲 ${key} 不得误触`);
  for (const mod of ['ctrlKey','metaKey','altKey']) {
    assert.equal(act('j',scr,{[mod]:true}),null,`${mod} 组合键不得拦截`);
  }
  assert.equal(act('j',scr,{isComposing:true}),null,'输入法合成中不得拦截');
  assert.equal(act('j',{tagName:'BODY',route:'screener',modalOpen:true}),null,'弹窗打开不得拦截');
  assert.equal(act('j',{tagName:'BODY',route:'screener',dialogOpen:true}),null,'原生 dialog 打开不得拦截');
  assert.equal(act('?',{tagName:'BODY',route:'screener',modalOpen:true}),null);
  assert.equal(act('Enter',{tagName:'BODY',route:'screener',interactive:true}),null,'按钮/链接聚焦按 Enter 交还浏览器');
  assert.equal(shortcutKeyAllowed({key:'Enter'},{tagName:'BODY',route:'screener',interactive:true}),false);
  assert.equal(act('Enter',{tagName:'BUTTON',route:'screener',interactive:true}),null);
  assert.equal(act('Enter',{tagName:'A',route:'screener',interactive:true}),null);
  // 看盘页：[/] 快切、f 自选；选股快捷键在看盘页不生效
  const wt={tagName:'BODY',route:'watch'};
  assert.equal(act('[',wt),'watch.prev');
  assert.equal(act(']',wt),'watch.next');
  assert.equal(act('f',wt),'watch.watch');
  assert.equal(act('j',wt),null);
  assert.equal(act('p',wt),null);
  assert.equal(act('?',wt),'help.open');
  // 量化与复盘页仅响应 ?
  for (const route of ['quant','review']) {
    assert.equal(act('j',{tagName:'BODY',route}),null);
    assert.equal(act('?',{tagName:'BODY',route}),'help.open');
  }

  // 2. 回测弹窗快捷本金升级为 20/50/100 万，Tonight 未设本金默认 50 万，推荐试跑预填 50 万
  assert.match(liveSrc,/\[20,50,100\]\.map\(n => `<button type="button" class="v2-btn sm" data-qbt-cash="\$\{n\}">\$\{n\} 万<\/button>`\)/);
  assert.doesNotMatch(liveSrc,/\[3,5,10\]\.map\(/);
  assert.match(liveSrc,/cashField\.value = \(Tonight\.amount\(\) \?\? 500000\) \/ 10000;/);
  // 旗舰策略默认止损 8.5% 需与输入框 step 对齐，避免 reportValidity 拦截自动试跑
  assert.match(liveSrc,/id="qbt-stop" min="3" max="35" step="0\.5" value="\$\{escapeHtml\(dp\.stop_loss_pct\)\}"/);
  assert.equal((8.5-3)/0.5%1,0);
  assert.match(liveSrc,/function openQuantBacktestModal\(strategyCard, pools, onBotCreated, useBudget = false, prefillCash = null\)/);
  assert.match(liveSrc,/openQuantBacktestModal\(st, quantData\.pools \|\| \[\], refreshQuantInPlace, false, 500000\);/);

  // 3. 量化页大盘温度推荐栏、推荐徽章、适用说明与动态策略数量
  assert.match(liveSrc,/data-quant-recommender/);
  assert.match(liveSrc,/data-qrec-try="\$\{escapeHtml\(f\.strategy_id\)\}"/);
  assert.match(liveSrc,/data-qstrat-rec-badge="\$\{escapeHtml\(st\.id\)\}">★ 当前行情推荐</);
  assert.match(liveSrc,/q-card-suitable">适合：\$\{escapeHtml\(st\.plain_guide\.suitable_for\)\}/);
  assert.match(liveSrc,/经典策略 · \$\{strategies\.length\} 套模拟规则/);
  // 推荐栏按钮不得复用 data-qstrat-bt，避免抢占首张策略卡回测按钮定位
  const recStart=liveSrc.indexOf('data-quant-recommender');
  const recEnd=liveSrc.indexOf('const refreshQuantInPlace',recStart);
  assert.ok(recStart>0&&recEnd>recStart);
  assert.doesNotMatch(liveSrc.slice(recStart,recEnd),/data-qstrat-bt/);

  // 4. 看盘页个股诊断与关键价位空间，现价缺失不输出百分比
  assert.match(liveSrc,/const supportRef = lv\.support_price \?\? lv\.entry_low;/);
  assert.match(liveSrc,/const supportPct = levelDistancePct\(supportRef, detail\.price\);/);
  assert.match(liveSrc,/const resistPct = levelDistancePct\(lv\.resistance_price, detail\.price\);/);
  assert.match(liveSrc,/const stopPct = levelDistancePct\(lv\.stop_loss_price, detail\.price\);/);
  assert.match(liveSrc,/data-stock-diagnosis/);
  assert.match(liveSrc,/data-setup-tag="\$\{escapeHtml\(diagnosisTag\)\}"/);
  assert.match(liveSrc,/data-level-dist="support"/);
  assert.match(liveSrc,/data-level-dist="resistance"/);
  assert.match(liveSrc,/data-level-dist="stop"/);

  // 5. 选股行内展示 setup_tag / action_guide 与 +计划 / 🔔提醒 闭环，复用既有弹窗
  assert.match(liveSrc,/r\.setup_tag \? `<span class="gs-setup-tag" data-setup-tag="\$\{escapeHtml\(r\.setup_tag\)\}"/);
  assert.match(liveSrc,/r\.action_guide \? `<div class="gs-action-guide">\$\{escapeHtml\(r\.action_guide\)\}<\/div>`/);
  assert.match(liveSrc,/data-sc-plan="\$\{escapeHtml\(r\.code\)\}"[^>]*>\+计划<\/button>/);
  assert.match(liveSrc,/data-sc-alert="\$\{escapeHtml\(r\.code\)\}"[^>]*>🔔提醒<\/button>/);
  assert.match(liveSrc,/planBtn\.focus\(\{preventScroll:true\}\);\s*\n\s*openQuickPlanModal\(detailObj, \{levels: item\.levels \|\| \{\}\}, posObj, minLot\);/);
  assert.match(liveSrc,/alertBtn\.focus\(\{preventScroll:true\}\);\s*\n\s*openPriceAlertModal\(detailObj, \{levels: item\.levels \|\| \{\}\}, screenerSession, existing, nextAlerts => \{/);
  assert.match(liveSrc,/const rationaleHint = \(detail && \(detail\.rationale \|\| detail\.action_guide\)\)/);
  assert.match(liveSrc,/placeholder="\$\{escapeHtml\(rationaleHint\)\}"/);
  assert.match(liveSrc,/const minLot = isStarCode\(item\.code\) \? 200 : 100;/);

  // 6. 复盘三步锚点条保留既有 DOM 结构
  assert.match(liveSrc,/<nav class="review-steps" data-review-steps aria-label="三步晚间复盘">/);
  assert.match(liveSrc,/data-review-jump="wrap-section">① 今日盘面</);
  assert.match(liveSrc,/data-review-jump="checkup-section">② 持仓与自选异动</);
  assert.match(liveSrc,/data-review-jump="plan-section">③ 明日计划与档案</);
  assert.match(liveSrc,/<details id="review-evidence"/);
  assert.match(liveSrc,/<details class="scorecard-ledger-details" data-ledger-snapshot-id="\$\{s\.snapshot_id\}">/);

  // 7. 快捷键速查弹窗接入 MODAL_IDS 与统一 Escape 体系，不新增第二个 Escape 监听
  assert.match(liveSrc,/const MODAL_IDS = \[[^\]]*'kb-help-modal'\];/);
  assert.match(liveSrc,/closeModalEl\(byId\('kb-help-modal'\)\);/);
  assert.match(htmlSrc,/id="kb-help-modal"[^>]*role="dialog"[^>]*aria-modal="true"/);
  assert.match(htmlSrc,/id="kb-help-close"/);
  assert.match(htmlSrc,/id="kb-help-body"/);
  assert.match(liveSrc,/id="sc-kb-help-btn"/);
  assert.match(liveSrc,/document\.addEventListener\('keydown', ev => \{\s*\n\s*if \(ev\.key === 'Tab'\)/);
  const escDocs=(liveSrc.match(/document\.addEventListener\('keydown'/g)||[]).length;
  assert.equal(escDocs,2,'仅允许统一弹窗监听与全局 / 搜索监听两处 keydown');

  // 8. 新增样式复用设计令牌并覆盖手机端两列操作区，深浅主题与减弱动效沿用既有机制
  assert.match(cssSrc,/\.q-rec-bar\s*\{/);
  assert.match(cssSrc,/\.review-steps\s*\{/);
  assert.match(cssSrc,/\.kb-help-list kbd\s*\{/);
  assert.match(cssSrc,/\.gs-setup-tag\s*\{/);
  assert.match(cssSrc,/\.level-dist\s*\{/);
  assert.match(cssSrc,/\.gs-candidate td:nth-child\(11\)>div\.gs-sc-actions \{display:grid !important;grid-template-columns:repeat\(2,minmax\(0,1fr\)\);margin-top:6px;\}/);
});

test('阶段三返修 R2：j/k 切行释放旧焦点并保留后台刷新高亮、教学门控、上海时区顺延与 session 签名稳定',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');

  // 1. 纯函数 VM：教学打开（Guide.active 或术语弹窗）时所有快捷键严格门控
  const start=liveSrc.indexOf('function normalizeCodeClient');
  const end=liveSrc.indexOf('// 客户端内存 SWR 缓存');
  assert.ok(start>0&&end>start);
  const pure={URLSearchParams};
  runInNewContext(liveSrc.slice(start,end)+'\n;this.__api={shortcutKeyAllowed,resolveKeyboardShortcut,screenerRenderSignature};',pure);
  const {shortcutKeyAllowed,resolveKeyboardShortcut,screenerRenderSignature}=pure.__api;
  for (const route of ['screener','watch','review','quant']) {
    for (const key of ['j','k','ArrowDown','ArrowUp','Enter','f','c','p','?','[',']']) {
      const st={tagName:'BODY',route,guideOpen:true};
      assert.equal(shortcutKeyAllowed({key},st),false,`教学激活时 ${route} 的 ${key} 不得放行`);
      assert.equal(resolveKeyboardShortcut({key},st),null);
    }
  }
  assert.equal(resolveKeyboardShortcut({key:'j'},{tagName:'BODY',route:'screener'}),'screener.next');
  assert.equal(resolveKeyboardShortcut({key:'j'},{tagName:'BODY',route:'screener',guideOpen:false}),'screener.next');
  assert.match(liveSrc,/if \(s\.guideOpen\) return false;/);
  assert.match(liveSrc,/guideOpen: \(typeof Guide !== 'undefined' && Boolean\(Guide && typeof Guide\.active === 'function' && Guide\.active\(\)\)\)\s*\n\s*\|\| Boolean\(byId\('term-explanation'\)\),/);

  // 2. screenerRenderSignature 忽略 session.now 秒级抖动，但保留 state 与开盘前状态变化
  const sig=(now,state='trading',extra={})=>screenerRenderSignature({
    rows:[{code:'sh.600519',name:'贵州茅台',fetched_at:'2026-12-24 10:00:01'}],
    session:{now,today:'2026-12-24',is_trading_hours:state==='trading',state,label:'x'},
    ...extra,
  },1);
  assert.equal(sig('2026-12-24 10:00:01'),sig('2026-12-24 10:00:59'));
  assert.notEqual(sig('2026-12-24 10:00:01','trading'),sig('2026-12-24 10:00:01','closed'));
  assert.equal(sig('2026-12-24 09:00:01','closed'),sig('2026-12-24 09:10:59','closed'));
  assert.notEqual(sig('2026-12-24 09:00:01','closed'),sig('2026-12-24 15:05:01','closed'));
  assert.equal(sig('2026-12-24 10:00:01','trading',{trade_date:'2026-12-24'}),sig('2026-12-24 10:00:59','trading',{trade_date:'2026-12-24'}));
  assert.notEqual(sig('2026-12-24 10:00:01','trading',{trade_date:'2026-12-24'}),sig('2026-12-24 10:00:01','trading',{trade_date:'2026-12-23'}));

  // 3. setScreenerKbRow 主动 blur 残留交互焦点并记录高亮代码；未切行时原生按钮 Enter 仍交还浏览器
  const kbStart=liveSrc.indexOf('function isInteractiveKeyTarget');
  const kbEnd=liveSrc.indexOf('function openKbHelpModal');
  assert.ok(kbStart>0&&kbEnd>kbStart);
  const makeRow=code=>{
    const attrs={};
    const classes=new Set();
    return {
      dataset:{},
      attrs,
      classList:{toggle(n,on){if(on)classes.add(n);else classes.delete(n);},contains:n=>classes.has(n)},
      setAttribute(n,v){attrs[n]=v;},
      removeAttribute(n){delete attrs[n];},
      getAttribute:n=>attrs[n]||null,
      querySelector(){return {dataset:{},getAttribute:n=>n==='href'?`#watch?code=${encodeURIComponent(code)}`:null};},
      scrollIntoView(){this.scrolled=true;},
    };
  };
  const rows=[makeRow('sh.600519'),makeRow('sz.300750')];
  const bodyEl={nodeType:1,tagName:'BODY',isContentEditable:false,closest:()=>null};
  let blurred=0;
  const btnEl={nodeType:1,tagName:'BUTTON',isContentEditable:false,closest(){return this;},blur(){blurred++;document.activeElement=bodyEl;}};
  const document={activeElement:btnEl,querySelectorAll:sel=>sel==='#screener-tbody tr.gs-candidate'?rows:[]};
  const kbCtx={document};
  runInNewContext(liveSrc.slice(kbStart,kbEnd)+'\n;this.__kb={setScreenerKbRow,getCode:()=>screenerKbActiveCode};',kbCtx);
  kbCtx.__kb.setScreenerKbRow(rows[1]);
  assert.equal(blurred,1,'切行应主动 blur 残留按钮焦点');
  assert.equal(document.activeElement,bodyEl);
  assert.equal(rows[1].classList.contains('kb-active'),true);
  assert.equal(rows[1].attrs['data-kb-active'],'1');
  assert.equal(rows[0].classList.contains('kb-active'),false);
  assert.equal(rows[1].scrolled,true);
  assert.equal(kbCtx.__kb.getCode(),'sz.300750');
  const btnState={tagName:'BUTTON',route:'screener',interactive:true};
  assert.equal(shortcutKeyAllowed({key:'Enter'},btnState),false,'未按 j/k 切行时原生按钮 Enter 仍交还浏览器');
  assert.equal(resolveKeyboardShortcut({key:'Enter'},btnState),null);
  assert.equal(resolveKeyboardShortcut({key:'Enter'},{tagName:document.activeElement.tagName,route:'screener',interactive:false}),'screener.open');
  kbCtx.__kb.setScreenerKbRow(rows[0]);
  assert.equal(blurred,1,'非交互焦点不重复 blur');
  assert.equal(rows[0].attrs['data-kb-active'],'1');
  assert.equal(rows[1].attrs['data-kb-active'],undefined);
  assert.equal(kbCtx.__kb.getCode(),'sh.600519');

  // 4. SWR 就地刷新与重挂载保留 kb-active / data-kb-active="1"，并优先使用响应自带的 session/trade_date
  assert.match(liveSrc,/let screenerKbActiveCode = '';/);
  assert.match(liveSrc,/const renderRow = \(r, idx, expanded = false, kbActive = Boolean\(screenerKbActiveCode\) && r\.code === screenerKbActiveCode\) => \{/);
  assert.match(liveSrc,/<tr class="gs-candidate\$\{expanded \? ' expanded' : ''\}\$\{kbActive \? ' kb-active' : ''\}"\$\{kbActive \? ' data-kb-active="1"' : ''\}>/);
  assert.match(liveSrc,/if \(screenerKbActiveCode && !initialRows\.some\(r => r\.code === screenerKbActiveCode\)\) screenerKbActiveCode = '';/);
  assert.match(liveSrc,/if \(route !== 'screener'\) screenerKbActiveCode = '';/);
  assert.match(liveSrc,/const keepKb = mountedCandidates\[i\]\.classList\.contains\('kb-active'\)\s*\n\s*\|\| \(Boolean\(screenerKbActiveCode\) && row\.code === screenerKbActiveCode\);/);
  assert.match(liveSrc,/mountedCandidates\[i\]\.outerHTML = renderRow\(row, i, mountedCandidates\[i\]\.classList\.contains\('expanded'\), keepKb\);/);
  assert.match(liveSrc,/const screenerToday = data\.trade_date \|\| data\.session\?\.today \|\| cachedBootstrap\?\.overview\?\.session\?\.today \|\| '';/);
  assert.match(liveSrc,/const screenerSession = data\.session \|\| cachedBootstrap\?\.overview\?\.session \|\| \{is_trading_hours: false\};/);

  // 5. nextWeekdayStr('') 与非法日期按 Asia/Shanghai 当天顺延，不因凌晨 UTC 退回当天
  const wdStart=liveSrc.indexOf('const FIXED_CN_CLOSED_MMDD');
  const wdEnd=liveSrc.indexOf('let btModalReqSeq',wdStart);
  assert.ok(wdStart>0&&wdEnd>wdStart);
  const RealDate=Date;
  const fixed=new RealDate('2026-12-23T17:30:00Z').getTime(); // 上海 2026-12-24 01:30（周四）
  class FakeDate extends RealDate {
    constructor(...args){ if(!args.length) super(fixed); else super(...args); }
    static now(){ return fixed; }
  }
  const wdCtx={Date:FakeDate,Intl};
  runInNewContext(liveSrc.slice(wdStart,wdEnd)+'\n;this.__next=nextWeekdayStr;',wdCtx);
  const next=wdCtx.__next;
  assert.equal(next(''),'2026-12-25','空值应按上海凌晨当天 12-24 顺延至周五，不得按 UTC 12-23 退回 12-24');
  assert.equal(next(null),'2026-12-25');
  assert.equal(next('   '),'2026-12-25');
  assert.equal(next('not-a-date'),'2026-12-25');
  assert.equal(next('2026-02-30'),'2026-12-25','非法日期同样回退上海当天');
  assert.equal(next('2026-12-24'),'2026-12-25');
  assert.equal(next('2026-12-25'),'2026-12-28','周五顺延至下周一');
  assert.equal(next('2026-09-30'),'2026-10-08','国庆固定休市日顺延');
});

function renderQuantStrategyCards(strategies) {
  const ctx = Object.assign(simulationView(), {
    byId: id => (id === 'workspace-tools' ? {childElementCount: 0, innerHTML: ''} : null), renderTradeModeBarHtml: () => '', bindTradeModeBar() {},
  });
  const screen = {querySelectorAll: () => []};
  ctx.mountQuantAutoDom(screen, 1, {
    session: {}, bots: [], arena: {dates: [], series: [], leaderboard: []}, strategies,
    recommendations: {
      market_weather: {label: '震荡'},
      featured: strategies.map(st => ({strategy_id: st.id, badge: '当前行情首选'})),
    },
  });
  return screen.innerHTML;
}

test('量化策略卡：顶层或指标缺开盘证据时提示风险并排除默认推荐', () => {
  const card = {
    id: 'value', name: '价值<精选>', status: 'ready', available: true,
    plain_guide: {suitable_for: '长期持有'},
  };
  for (const [top, nested] of [[true, false], [false, true]]) {
    const html = renderQuantStrategyCards([{
      ...card, incomplete_open_evidence: top,
      metrics: {incomplete_open_evidence: nested, annual_return_pct: 0, max_drawdown_pct: 2, trade_count: 0},
    }]);
    assert.match(html, /data-qstrat-id="value" data-qstrat-status="incomplete"/);
    assert.match(html, /历史开盘证据待补齐/);
    assert.match(html, /收益与回撤仅供参考/);
    assert.match(html, /不参与默认推荐/);
    assert.match(html, /价值&lt;精选&gt;/);
    assert.match(html, /data-qstrat-bt="value"/);
    assert.doesNotMatch(html, /data-qrec-id|data-qrec-try|当前行情首选|data-qstrat-rec-badge|q-card-suitable/);
  }

  const unavailable = renderQuantStrategyCards([{...card, available: false, incomplete_open_evidence: true}]);
  assert.match(unavailable, /data-qstrat-status="incomplete"/);
  assert.match(unavailable, /历史开盘证据待补齐/);
  assert.match(unavailable, /data-qstrat-bt="value" disabled/);
  assert.match(unavailable, /data-qstrat-start="value" disabled/);
  assert.doesNotMatch(unavailable, /data-qrec-id/);
});

test('量化策略卡：末日开盘证据待核验时，空信号不代表避险空仓', () => {
  const card = {id: 'timing', name: '择时', current_signals: []};
  for (const fields of [
    {incomplete_open_evidence: true, signals_blocked: true, metrics: {position_ratio_pct: 50.1}},
    {signals_blocked: true, metrics: {position_ratio_pct: 0}},
    {metrics: {signals_blocked: true}},
    {metrics: {incomplete_open_evidence: true, position_ratio_pct: 50.1}},
    {metrics: {regime_note: '<待核验>，暂停生成新信号'}},
  ]) {
    const html = renderQuantStrategyCards([{...card, ...fields}]);
    assert.match(html, /data-qstrat-status="incomplete"/);
    assert.match(html, /历史开盘证据待补齐/);
    assert.match(html, /开盘证据待核验，暂停生成新信号/);
    assert.doesNotMatch(html, /当前避险空仓|<待核验>|data-qstrat-rec-badge/);
  }
});

test('量化策略卡：主动空仓仍显示避险空仓，历史缺口本身不阻塞本期信号', () => {
  for (const incomplete_open_evidence of [false, true]) {
    const html = renderQuantStrategyCards([{
      id: 'timing', name: '择时', current_signals: [], incomplete_open_evidence,
      metrics: {position_ratio_pct: 0},
    }]);
    assert.match(html, /当前避险空仓/);
    assert.doesNotMatch(html, /暂停生成新信号/);
  }
});

test('量化策略卡：完整卡无开盘警示，混排时保留完整卡推荐与试跑入口', () => {
  const ready = {id: 'trend', name: '趋势', metrics: {trade_count: 0}, plain_guide: {suitable_for: '顺势跟踪'}};
  const html = renderQuantStrategyCards([ready]);
  assert.match(html, /data-qstrat-id="trend" data-qstrat-status="ready"/);
  assert.doesNotMatch(html, /data-qstrat-status="incomplete"|历史开盘证据待补齐/);

  const mixed = renderQuantStrategyCards([{id: 'gap', metrics: {incomplete_open_evidence: true}}, ready]);
  assert.doesNotMatch(mixed, /data-qrec-id="gap"|data-qrec-try="gap"|data-qstrat-rec-badge="gap"/);
  assert.match(mixed, /data-qrec-id="trend"/);
  assert.match(mixed, /data-qrec-try="trend"/);
  assert.match(mixed, /data-qstrat-rec-badge="trend"/);
  assert.match(mixed, /适合：顺势跟踪/);
});

async function openQuantTestModal(assetClass, overview, result = {}) {
  const body = {};
  const form = {querySelectorAll: () => [], reportValidity: () => true};
  const period = {
    set innerHTML(html) {
      this.options = Array.from(html.matchAll(/<option value="([^"]*)"/g), m => ({value: m[1]}));
      this.value = this.options[0].value;
    },
  };
  const resBox = {
    dataset: {}, focus() {},
    set innerHTML(html) {
      this.html = html;
      this.copyButtons = Array.from(html.matchAll(/data-q-copy="([^"]*)" data-q-w="([^"]*)"/g),
        ([, qCopy, qW]) => ({dataset: {qCopy, qW}}));
    },
    get innerHTML() { return this.html; },
    querySelectorAll(selector) { return selector === '[data-q-copy]' ? this.copyButtons : []; },
  };
  const runBtn = {isConnected: true};
  const launchBtn = {isConnected: true};
  const fields = {
    'quant-bt-modal': {hidden: false}, 'quant-bt-title': {}, 'quant-bt-body': body,
    'qbt-form': form, 'qbt-period': period, 'qbt-result': resBox,
    'qbt-run-btn': runBtn, 'qbt-launch-btn': launchBtn, 'qbt-budget-origin': {}, 'qbt-scope-hint': {},
  };
  const requests = [];
  const ctx = Object.assign(simulationView(), {
    byId: id => fields[id], Tonight: {amount: () => null}, modalCloseHooks: new Map(),
    renderTradeModeBarHtml: () => '', bindTradeModeBar() {}, displayError: err => err.message,
    openModalEl() {
      period.innerHTML = /<select id="qbt-period">(.*?)<\/select>/s.exec(body.innerHTML)[1];
      if (body.innerHTML.includes('id="qbt-pool"')) {
        fields['qbt-pool'] = {value: 'zz500'};
        fields['qbt-scope'] = {value: ''};
        fields['qbt-range'] = {};
      }
      for (const [tag, id] of body.innerHTML.matchAll(/<input [^>]*id="(qbt-[^"]+)"[^>]*>/g)) {
        const value = /value="([^"]*)"/.exec(tag)?.[1];
        fields[id] = {value, valueAsNumber: Number(value), validity: {valid: true}, checked: tag.includes('checked')};
      }
    },
    async api(url, method, data) {
      requests.push({url, method, data});
      assert.equal(url, '/api/v2/quant/backtest');
      assert.equal(method, 'POST');
      return {params: data.params, period_start: '2025-01-02', period_end: '2026-12-25', trade_count: 0, ...result};
    },
  });
  ctx.mountQuantAutoDom({querySelectorAll: () => []}, 1, {
    session: {}, bots: [], arena: {dates: [], series: [], leaderboard: []}, ...overview,
  });
  ctx.openQuantBacktestModal({
    id: assetClass === 'etf' ? 'etf_rotation' : 'low_vol_value', asset_class: assetClass, default_pool: 'zz500',
    default_params: {max_positions: 5, rebalance_days: 10, single_cap_pct: 25, stop_loss_pct: 8, market_filter: true},
  }, [{id: 'zz500'}, {id: 'hs300'}, {id: 'cyb'}]);
  // 弹窗自动发起首次回测，等异步响应和 finally 都完成后再检查结果。
  assert.equal(resBox.dataset.outcome, 'pending');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(fields['quant-bt-modal'].hidden, false);
  assert.equal(runBtn.disabled, false);
  assert.equal(resBox.dataset.outcome, result.incomplete_open_evidence ? 'incomplete' : 'ready', resBox.innerHTML);
  return {fields, form, period, requests, html: body.innerHTML, resBox, runBtn, launchBtn};
}

test('量化回测弹窗：回测时间段快捷切换与 PIT 财报排雷保护契约', async () => {
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');

  // 1. 提取 buildQuantPeriodPresets 在独立 VM 验证 10 年跨度、3 年跨度与无跨度退化
  const fnStart = liveSrc.indexOf('function buildQuantPeriodPresets(');
  const fnEnd = liveSrc.indexOf('\nfunction openQuantBacktestModal(', fnStart);
  assert.ok(fnStart > 0 && fnEnd > fnStart, '应定位 buildQuantPeriodPresets');
  const vm = {};
  runInNewContext(liveSrc.slice(fnStart, fnEnd) + '\n;this.__fn = buildQuantPeriodPresets;', vm);

  const tenYr = vm.__fn({start: '2015-01-05', end: '2026-12-25'});
  assert.equal(tenYr[0].value, '');
  assert.ok(tenYr.some(o => o.value === 'lb:242'));
  assert.ok(tenYr.some(o => o.value === 'sd:2018-01-02'));
  assert.ok(tenYr.some(o => o.value === 'sd:2021-02-18'));
  assert.ok(tenYr.some(o => o.value === 'sd:2025-01-02'));
  assert.ok(tenYr.some(o => o.value === 'sd:2026-01-05'));

  const threeYr = vm.__fn({start: '2023-12-01', end: '2026-12-25'});
  assert.deepEqual(Array.from(threeYr, o => o.value), ['', 'lb:242', 'sd:2025-01-02', 'sd:2026-01-05']);

  const noSpan = vm.__fn(null);
  assert.deepEqual(Array.from(noSpan, o => o.value), ['', 'lb:242']);

  // 2. DOM 控件、默认不发送冗余字段、财报排雷仅在股票策略透传并展示结果说明
  assert.match(liveSrc, /id="qbt-period"/);
  assert.match(liveSrc, /id="qbt-finguard"/);
  assert.match(liveSrc, /const finGuardEl = byId\('qbt-finguard'\);\s*\n\s*if \(finGuardEl && finGuardEl\.checked\) params\.financial_filter = true;/);
  assert.match(liveSrc, /if \(periodVal\.startsWith\('lb:'\)\) \{\s*\n\s*reqPayload\.lookback_days = parseInt\(periodVal\.slice\(3\), 10\);\s*\n\s*\} else if \(periodVal\.startsWith\('sd:'\)\) \{\s*\n\s*reqPayload\.start_date = periodVal\.slice\(3\);/);
  assert.match(liveSrc, /cachedQuantResearchSpan = \(quantData\.research_span && typeof quantData\.research_span === 'object'\) \? quantData\.research_span : null;/);
  assert.match(liveSrc, /财报排雷保护（剔除业绩双杀与高债失血）/);

  // 3. 按池缓存随会话清空，弹窗切池时仅在可选区间变化后重绘。
  assert.match(liveSrc, /let cachedQuantResearchPoolSpans = \{\};/);
  const resetSrc = liveSrc.match(/function resetClientSessionState\(\) \{.*?\n\}/s)[0];
  assert.match(resetSrc, /cachedQuantResearchPoolSpans = \{\};/);
  assert.match(resetSrc, /cachedQuantResearchEtfSpan = null;/);
  assert.match(resetSrc, /cachedQuantHasPoolSpans = false;/);
  assert.match(liveSrc, /cachedQuantResearchPoolSpans = cachedQuantHasPoolSpans \? quantData\.research_pool_spans : \{\};/);
  const modalSrc = liveSrc.slice(fnEnd, liveSrc.indexOf('\n}', fnEnd) + 2);
  assert.match(modalSrc, /const mfilterEl = byId\('qbt-mfilter'\);/);
  assert.match(modalSrc, /market_filter: mfilterEl \? Boolean\(mfilterEl\.checked\) : Boolean\(dp\.market_filter\),/);

  const longSpan = {start: '2015-01-05', end: '2026-12-25'};
  const overview = {
    research_pools: ['hs300', 'zz500'], research_span: longSpan, research_etf_span: longSpan,
    research_pool_spans: {hs300: longSpan, zz500: {start: '2023-12-01', end: '2026-12-25'}},
  };
  const stock = await openQuantTestModal('stock', overview);
  const values = period => period.options.map(o => o.value);
  assert.doesNotMatch(stock.html, /sd:2018-01-02/, '首次渲染就应使用默认股票池的跨度');
  assert.deepEqual(values(stock.period), Array.from(threeYr, o => o.value));
  assert.equal(stock.period.value, '');
  assert.equal('start_date' in stock.requests[0].data, false);
  assert.equal('lookback_days' in stock.requests[0].data, false);
  assert.equal('financial_filter' in stock.requests[0].data.params, false);
  const initialOptions = stock.period.options;
  stock.period.value = 'sd:2025-01-02';
  stock.form.oninput();
  assert.equal(stock.period.options, initialOptions);
  stock.fields['qbt-pool'].value = 'hs300';
  stock.form.oninput();
  assert.deepEqual(values(stock.period), Array.from(tenYr, o => o.value));
  assert.equal(stock.period.value, 'sd:2025-01-02');
  stock.period.value = 'sd:2018-01-02';
  stock.fields['qbt-pool'].value = 'zz500';
  stock.form.oninput();
  assert.equal(stock.period.value, '');
  stock.fields['qbt-pool'].value = 'cyb';
  stock.form.oninput();
  assert.deepEqual(values(stock.period), ['', 'lb:242']);

  // 4. 股票策略读取实际勾选值，ETF 不渲染大盘开关并保留策略默认值。
  stock.fields['qbt-mfilter'].checked = false;
  stock.form.onsubmit({preventDefault() {}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(stock.resBox.dataset.outcome, 'ready');
  assert.equal(stock.requests.at(-1).data.params.market_filter, false);
  const etf = await openQuantTestModal('etf', overview);
  assert.doesNotMatch(etf.html, /qbt-mfilter|大盘风控过滤|弱市自动避险|qbt-finguard/);
  assert.equal(etf.requests[0].data.params.market_filter, true);
  assert.deepEqual(values(etf.period), Array.from(tenYr, o => o.value));
});

test('量化回测弹窗：研究池日期预设按当前池的完整周名单截止日提交', async () => {
  const overview = {
    research_pools: ['zz500', 'hs300'],
    research_pool_spans: {
      zz500: {start: '2024-08-01', end: '2025-07-30'},
      hs300: {start: '2024-08-01', end: '2025-07-31'},
    },
  };
  const result = {period_end: '2025-07-30', universe_mode: 'pit_weekly'};
  const {fields, form, period, runBtn, requests, resBox} = await openQuantTestModal('stock', overview, result);
  assert.equal('end_date' in requests[0].data, false);
  assert.ok(period.options.some(o => o.value === 'sd:2025-01-02'));
  period.value = 'sd:2025-01-02';
  fields['qbt-scope'].value = 'weekly';
  form.oninput();
  await runBtn.onclick();
  assert.equal(resBox.dataset.outcome, 'ready');
  assert.equal(requests.at(-1).data.start_date, '2025-01-02');
  assert.equal(requests.at(-1).data.end_date, '2025-07-30');

  // 两池预设选项相同，切池后要更新截止日。
  fields['qbt-pool'].value = 'hs300';
  fields['qbt-scope'].value = 'active36';
  Object.assign(result, {period_end: '2025-07-31', universe_mode: 'pit_active36'});
  form.oninput();
  await runBtn.onclick();
  assert.equal(resBox.dataset.outcome, 'ready');
  assert.equal(requests.at(-1).data.start_date, '2025-01-02');
  assert.equal(requests.at(-1).data.end_date, '2025-07-31');

  fields['qbt-pool'].value = 'cyb';
  form.oninput();
  await runBtn.onclick();
  assert.equal(period.value, '');
  assert.equal('start_date' in requests.at(-1).data, false);
  assert.equal('end_date' in requests.at(-1).data, false);
});

test('量化回测弹窗：空信号表格区分目标日开盘证据阻塞与择时空仓', async () => {
  for (const flags of [
    {signals_blocked: true, incomplete_open_evidence: true},
    {signals_blocked: true},
    {incomplete_open_evidence: true},
  ]) {
    const {resBox} = await openQuantTestModal('stock', {}, {...flags, current_signals: []});
    assert.match(resBox.innerHTML, /<td [^>]*>目标日开盘证据待核验，暂停生成新信号<\/td>/);
    assert.doesNotMatch(resBox.innerHTML, /当前处于择时避险空仓状态，暂无买入信号/);
  }
  const {resBox} = await openQuantTestModal('stock', {}, {current_signals: []});
  assert.match(resBox.innerHTML, /当前处于择时避险空仓状态，暂无买入信号/);
});

test('量化回测弹窗：缺失目标日开盘证据时保留结果，阻止跟单和建舱', async () => {
  const result = {
    incomplete_open_evidence: true,
    current_signals: [{code: 'sh.600519', name: '标的<甲>', price: 1200, target_weight_pct: 20, reason: '入选'}],
    slippage_stress: {slippage_bps: 15, total_return_pct: 0, max_drawdown_pct: 2, return_drop_pct: 1, incomplete_open_evidence: true},
  };
  const {resBox, runBtn, launchBtn, requests} = await openQuantTestModal('stock', {}, result);
  assert.equal(resBox.dataset.outcome, 'incomplete');
  assert.equal(launchBtn.disabled, true);
  assert.match(resBox.innerHTML, /^\s*<[^>]+role="alert"[^>]*>(?:<b>)?历史区间内存在缺失的目标日开盘证据，部分调仓未能按完整开盘依据核验；补齐行情前暂不开放按此结果直接跟单或启动自动模拟舱。/);
  assert.match(resBox.innerHTML, /标的&lt;甲&gt;/);
  assert.match(resBox.innerHTML, /<span class="flat">开盘证据待补齐<\/span>/);
  assert.doesNotMatch(resBox.innerHTML, /data-q-copy/);
  assert.match(resBox.innerHTML, /滑点压力测试.*（含不完整开盘证据）/);
  // 绕过浏览器的 disabled 直接调用处理函数，确认没有可提交的回测配置。
  await launchBtn.onclick();
  assert.deepEqual(requests.map(r => [r.method, r.url]), [['POST', '/api/v2/quant/backtest']]);

  result.incomplete_open_evidence = false;
  await runBtn.onclick();
  assert.equal(resBox.dataset.outcome, 'ready');
  assert.equal(launchBtn.disabled, false);
  assert.match(resBox.innerHTML, /data-q-copy="sh\.600519"/);
  assert.equal(typeof resBox.copyButtons[0].onclick, 'function');
  assert.match(resBox.innerHTML, /（含不完整开盘证据）/);
  assert.doesNotMatch(resBox.innerHTML, /role="alert"/);

  result.incomplete_open_evidence = true;
  await runBtn.onclick();
  assert.equal(resBox.copyButtons.length, 0);
  assert.equal(launchBtn.disabled, true);
  await launchBtn.onclick();
  assert.ok(!requests.some(r => r.url === '/api/v2/quant/bots'), '不能沿用上一次完整回测的配置');
});

test('量化回测弹窗：ETF 与缺少独立跨度的股票池不借用沪深 300 起算日', async () => {
  const hs300 = {start: '2023-12-01', end: '2026-12-25'};
  const legacy = {research_pools: ['hs300', 'zz500'], research_span: hs300};
  const overview = {...legacy, research_pool_spans: {hs300}, research_etf_span: null};
  const values = view => view.period.options.map(o => o.value);
  const basic = ['', 'lb:242'];
  const hsPresets = [...basic, 'sd:2025-01-02', 'sd:2026-01-05'];
  const stock = await openQuantTestModal('stock', overview);
  assert.doesNotMatch(stock.html, /sd:/);
  assert.deepEqual(values(stock), basic);
  stock.fields['qbt-pool'].value = 'hs300';
  stock.form.oninput();
  assert.deepEqual(values(stock), hsPresets);
  stock.period.value = 'sd:2025-01-02';
  stock.fields['qbt-pool'].value = 'zz500';
  stock.form.oninput();
  assert.deepEqual(values(stock), basic);
  assert.equal(stock.period.value, '');
  assert.deepEqual(values(await openQuantTestModal('etf', overview)), basic);
  const etf = await openQuantTestModal('etf', {
    ...overview, research_etf_span: {start: '2025-08-01', end: '2026-12-25'},
  });
  assert.deepEqual(values(etf), [...basic, 'sd:2026-01-05']);
  assert.deepEqual(values(await openQuantTestModal('etf', legacy)), basic);
  assert.deepEqual(values(await openQuantTestModal('stock', legacy)), hsPresets);
  assert.deepEqual(values(await openQuantTestModal('stock', {...legacy, research_pool_spans: {}})), basic);
});

test('量化回测弹窗：财报排雷按实际覆盖披露，起算日推迟时提示请求日期与实际日期', async () => {
  const overview = {research_pool_spans: {zz500: {start: '2023-12-01', end: '2026-12-25'}}};
  const result = {financial_filter_historical_covered: false, period_start: '2025-02-06'};
  const {fields, form, period, resBox, runBtn, requests} = await openQuantTestModal('stock', overview, result);
  assert.doesNotMatch(resBox.innerHTML, /财报排雷保护|请求自/);
  assert.ok(period.options.some(o => o.value === 'sd:2025-01-02'));
  period.value = 'sd:2025-01-02';
  fields['qbt-finguard'].checked = true;
  form.oninput();
  await runBtn.onclick();
  assert.equal(requests.at(-1).data.start_date, '2025-01-02');
  assert.equal(requests.at(-1).data.params.financial_filter, true);
  assert.equal(resBox.dataset.outcome, 'ready');
  const note = /<div class="q-regime-note"[^>]*>(.*?)<\/div>/s.exec(resBox.innerHTML)[1];
  assert.match(note, /当前历史面板缺少可判定的逐期披露财报，为防前视偏差未做历史猜测；仅在本地研究库或带有效披露日的行情源覆盖近 240 日财报时，最新信号与自动模拟舱才会执行排雷。/);
  assert.match(note, /（请求自 2025-01-02 起算，按指标预热与有效行情实际自 2025-02-06 起算）/);

  Object.assign(result, {
    period_start: '2025-01-02', financial_filter_historical_covered: true,
    financial_filter_covered_count: 8, financial_filter_evaluated_count: 12, financial_filter_excluded_count: 0,
  });
  await runBtn.onclick();
  assert.doesNotMatch(resBox.innerHTML, /请求自/);
  assert.match(resBox.innerHTML, /历史回测调仓共核验 8\/12 股次可判定财报，剔除高危标的 0 股次（金融行业自动豁免高负债规则）。/);
  delete result.financial_filter_evaluated_count;
  await runBtn.onclick();
  assert.match(resBox.innerHTML, /历史回测调仓共剔除高危标的 0 股次/);
  assert.doesNotMatch(resBox.innerHTML, /共核验|undefined/);
});

function createReviewMountHarness(revOverrides = {}, paramsStr = '') {
  const src = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const section = (start, end) => src.slice(src.indexOf(start), src.indexOf(end, src.indexOf(start)));
  const listeners = new Map();
  const makeInput = (id, initVal = '') => {
    const map = new Map();
    listeners.set(id, map);
    return {
      id,
      value: initVal,
      min: '',
      step: '',
      placeholder: '',
      checked: false,
      disabled: false,
      hidden: false,
      isConnected: true,
      dataset: {},
      addEventListener(type, fn) {
        if (!map.has(type)) map.set(type, []);
        map.get(type).push(fn);
      },
      dispatch(type, ev = {}) {
        for (const fn of (map.get(type) || [])) fn(ev);
      },
      focus() {},
      scrollIntoView() {},
    };
  };
  const els = {
    'backfill-cand-btn': Object.assign(makeInput('backfill-cand-btn'), {dataset: {bfDate: '2026-12-22'}}),
    'pf-code': makeInput('pf-code', 'sh.600519'),
    'pf-dir': makeInput('pf-dir', 'buy_dip'),
    'pf-trig': makeInput('pf-trig', ''),
    'pf-stop': makeInput('pf-stop', ''),
    'pf-qty': makeInput('pf-qty', ''),
    'pf-snap-id': makeInput('pf-snap-id', ''),
    'pf-snap-pill': makeInput('pf-snap-pill', ''),
    'pf-notify': makeInput('pf-notify', ''),
    'plan-form': makeInput('plan-form'),
    'plan-section': Object.assign(makeInput('plan-section'), {classList: {remove() {}, add() {}}, offsetWidth: 100}),
  };
  const apiCalls = [];
  const toasts = [];
  const renders = [];
  let cacheInvalidated = 0;
  const scope = {
    URLSearchParams,
    encodeURIComponent,
    byId: id => els[id] || null,
    currentMode: 'swing',
    navGeneration: 5,
    lastReviewData: null,
    cachedBootstrap: null,
    aiRequestInFlight: 0,
    currentUser: {id: 1},
    Guide: {term: () => ''},
    ActionCenter: {planRule: () => '', bindRules() {}},
    renderMarketStripHtml: () => '',
    renderRiskCoverage: () => '',
    renderRichText: s => String(s || ''),
    renderAnalysisText: () => '',
    bindSectorJumps() {},
    bindReviewOrderLinks() {},
    displayError: err => err.message,
    invalidateDataCache() { cacheInvalidated += 1; },
    showToast(msg) { toasts.push(msg); },
    renderRoute(force) { renders.push(force); },
    api: async (url, method, body) => {
      apiCalls.push({url, method, body});
      return {ok: true};
    },
    window: {matchMedia: () => ({matches: false}), confirm: () => true},
    requestAnimationFrame: fn => fn(),
  };
  runInNewContext([
    "'use strict';",
    section('const HTML_ESCAPE_MAP', 'function renderRichText'),
    section('function normalizeCodeClient', '// 客户端内存 SWR 缓存'),
    section('function fmtNum', 'function showToast'),
    section('function mountReviewDom(', '\n/* ==================== 页面 4'),
  ].join('\n'), scope);

  const screen = {
    innerHTML: '',
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const rev = {
    trade_date: '2026-12-23',
    next_target_date: '2026-12-24',
    is_historical_view: true,
    before_close: false,
    mode_label: '波段',
    market_wrap_source: 'rule',
    market_wrap: '',
    ai_digest: 'd1',
    overview: {indices: [], breadth: {}, session: {}},
    sectors: {top: [], bottom: []},
    checkup: [],
    top_opportunities: [],
    plans: [],
    directions: [
      {id: 'buy_dip', label: '回踩低吸'},
      {id: 'buy_breakout', label: '突破追入'},
      {id: 'take_profit', label: '冲高止盈'},
      {id: 'stop_loss', label: '破位止损'},
      {id: 'watch', label: '观察等待'},
    ],
    closing_candidates: {
      items: [], new_entries: [], dropped_entries: [], run_status: 'missing',
      can_backfill: true, snapshot_date: '2026-12-22',
    },
    scorecard: {
      total_snapshots: 0, horizons: [], exec_split: {}, execution_ledger: [],
    },
    ...revOverrides,
  };
  scope.mountReviewDom(screen, 5, rev, new URLSearchParams(paramsStr));
  return {scope, screen, els, apiCalls, toasts, renders, getCacheInvalidated: () => cacheInvalidated};
}

test('P1-1 复盘补算收盘候选：POST /api/v2/candidates/backfill 提交 snapshot_dates 对齐后端契约', async () => {
  const {els, apiCalls, toasts, renders, getCacheInvalidated} = createReviewMountHarness();
  await els['backfill-cand-btn'].onclick();
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0].url, '/api/v2/candidates/backfill');
  assert.equal(apiCalls[0].method, 'POST');
  assert.deepEqual(JSON.parse(JSON.stringify(apiCalls[0].body)), {
    snapshot_dates: ['2026-12-22'],
    mode: 'swing',
    pool: 'hs300',
    top_n: 8,
  });
  assert.equal('dates' in apiCalls[0].body, false, '不得再发送错位的 dates 字段');
  assert.equal(getCacheInvalidated(), 1);
  assert.equal(toasts.length, 1);
  assert.deepEqual(renders, [false]);
});

test('P1-2 自动量化舱异步动作：sync_all / sync / toggle / delete 补齐 navGeneration、路由与 isConnected 守卫', async () => {
  const makeBtn = (dataset = {}, isConnected = true) => ({
    disabled: false,
    textContent: '原按钮',
    dataset,
    isConnected,
  });

  function mountQuantWithHandlers({apiImpl, seq = 10}) {
    const syncAllBtn = makeBtn({}, true);
    const syncBtn = makeBtn({qbotSync: '11'}, true);
    const toggleBtn = makeBtn({qbotToggle: '11', nextAct: 'pause'}, true);
    const delBtn = makeBtn({qbotDel: '11'}, true);
    const toasts = [];
    const renders = [];
    let cacheInvalidated = 0;
    let mountCount = 0;
    const screen = {
      innerHTML: '',
      querySelector: () => null,
      querySelectorAll(sel) {
        if (sel === '[data-qbot-sync]') return [syncBtn];
        if (sel === '[data-qbot-toggle]') return [toggleBtn];
        if (sel === '[data-qbot-del]') return [delBtn];
        return [];
      },
    };
    const ctx = Object.assign(simulationView(), {
      byId: id => (id === 'q-sync-all-btn' ? syncAllBtn : null),
      navGeneration: seq,
      redirectingToAuth: false,
      tradeTab: 'quant',
      renderTradeModeBarHtml: () => '',
      bindTradeModeBar() {},
      displayError: err => err.message,
      invalidateDataCache() { cacheInvalidated += 1; },
      showToast(msg) { toasts.push(msg); },
      renderRoute(force) { renders.push(force); },
      api: apiImpl,
    });
    const origMount = ctx.mountQuantAutoDom;
    ctx.mountQuantAutoDom = (...args) => {
      mountCount += 1;
      return origMount(...args);
    };
    ctx.mountQuantAutoDom(screen, seq, {
      session: {}, bots: [], strategies: [], pools: [],
      arena: {dates: [], series: [], leaderboard: []},
    }, new URLSearchParams());
    mountCount = 0;
    return {ctx, syncAllBtn, syncBtn, toggleBtn, delBtn, toasts, renders, getCacheInvalidated: () => cacheInvalidated, getMountCount: () => mountCount};
  }

  // 1. sync_all：切页 / 切 tab / 跳登录拦截成功和失败回调；未连接按钮失败时不回写
  {
    let resolveReq;
    const h = mountQuantWithHandlers({
      apiImpl: () => new Promise(r => { resolveReq = r; }),
    });
    const p = h.syncAllBtn.onclick();
    h.ctx.tradeTab = 'manual';
    resolveReq({synced_count: 2, bots: []});
    await p;
    assert.equal(h.getCacheInvalidated(), 1);
    assert.equal(h.toasts.length, 0, '切离 quant 标签后不得弹 toast');
    assert.equal(h.getMountCount(), 0, '切离 quant 标签后不得覆盖当前页 DOM');
  }
  {
    let rejectReq;
    const h = mountQuantWithHandlers({
      apiImpl: () => new Promise((_, rej) => { rejectReq = rej; }),
    });
    const p = h.syncAllBtn.onclick();
    h.ctx.navGeneration = 11;
    rejectReq(new Error('网络断开'));
    await p;
    assert.equal(h.toasts.length, 0, '路由变化后 sync_all 失败不得弹 toast');
    assert.equal(h.syncAllBtn.disabled, true);
  }
  {
    const h = mountQuantWithHandlers({
      apiImpl: async () => { throw new Error('超时'); },
    });
    h.syncAllBtn.isConnected = false;
    await h.syncAllBtn.onclick();
    assert.deepEqual(h.toasts, ['超时']);
    assert.equal(h.syncAllBtn.disabled, true, '脱离 DOM 的按钮不得恢复 disabled');
  }
  {
    const h = mountQuantWithHandlers({
      apiImpl: async () => { throw new Error('后端忙'); },
    });
    await h.syncAllBtn.onclick();
    assert.deepEqual(h.toasts, ['后端忙']);
    assert.equal(h.syncAllBtn.disabled, false);
    assert.equal(h.syncAllBtn.textContent, '同步全部运行策略');
  }

  // 2. [data-qbot-sync] / [data-qbot-toggle] / [data-qbot-del]：成功/失败路由守卫与 isConnected 保护
  for (const [label, pickBtn, okResp] of [
    ['sync', h => h.syncBtn, {name: '策略甲', pending_close_date: null}],
    ['toggle', h => h.toggleBtn, {ok: true}],
    ['del', h => h.delBtn, {ok: true}],
  ]) {
    // 路由切换拦截成功回调
    let resolveReq;
    const hOkStale = mountQuantWithHandlers({apiImpl: () => new Promise(r => { resolveReq = r; })});
    const pOk = pickBtn(hOkStale).onclick();
    hOkStale.ctx.navGeneration = 99;
    resolveReq(okResp);
    await pOk;
    assert.equal(hOkStale.toasts.length, 0, `${label} 路由变化后成功不得弹 toast`);
    assert.equal(hOkStale.renders.length, 0, `${label} 路由变化后成功不得触发 renderRoute`);

    // 登录跳转拦截失败回调
    let rejectReq;
    const hErrAuth = mountQuantWithHandlers({apiImpl: () => new Promise((_, rej) => { rejectReq = rej; })});
    const pErr = pickBtn(hErrAuth).onclick();
    hErrAuth.ctx.redirectingToAuth = true;
    rejectReq(new Error('401'));
    await pErr;
    assert.equal(hErrAuth.toasts.length, 0, `${label} 跳转鉴权后失败不得弹 toast`);
    assert.equal(pickBtn(hErrAuth).disabled, true);

    // 本页失败：脱离 DOM 不恢复 disabled，在 DOM 内恢复 disabled
    const hErrDetached = mountQuantWithHandlers({apiImpl: async () => { throw new Error('失败'); }});
    pickBtn(hErrDetached).isConnected = false;
    await pickBtn(hErrDetached).onclick();
    assert.deepEqual(hErrDetached.toasts, ['失败']);
    assert.equal(pickBtn(hErrDetached).disabled, true, `${label} 脱离 DOM 不得恢复按钮`);

    const hErrConnected = mountQuantWithHandlers({apiImpl: async () => { throw new Error('失败2'); }});
    await pickBtn(hErrConnected).onclick();
    assert.deepEqual(hErrConnected.toasts, ['失败2']);
    assert.equal(pickBtn(hErrConnected).disabled, false, `${label} 在 DOM 内失败应恢复按钮`);

    // 正常成功应弹 toast 并刷新当前路由
    const hOk = mountQuantWithHandlers({apiImpl: async () => okResp});
    await pickBtn(hOk).onclick();
    assert.equal(hOk.toasts.length, 1, `${label} 正常成功应提示`);
    assert.deepEqual(hOk.renders, [false], `${label} 正常成功应刷新当前页`);
  }
});

test('P1-3 明日计划表单：买方按板块守手数，卖方与观察方向统一 min=1 step=1 不触发零股 stepMismatch', () => {
  const src = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const section = (start, end) => src.slice(src.indexOf(start), src.indexOf(end, src.indexOf(start)));

  // 1. 纯规则函数矩阵校验（与 workbench_v2.py:12018-12020 完全一致）
  const pure = {};
  runInNewContext(section('function normalizeCodeClient', '// 客户端内存 SWR 缓存') + '\n;this.__api={planQtyConstraint,isPlanBuyDirection};', pure);
  const {planQtyConstraint} = pure.__api;
  for (const dir of ['buy_dip', 'buy_breakout']) {
    assert.deepEqual({...planQtyConstraint('sh.600519', dir)}, {min: '100', step: '100'});
    assert.deepEqual({...planQtyConstraint('sh.688256', dir)}, {min: '200', step: '1'});
    assert.deepEqual({...planQtyConstraint('bj.430047', dir)}, {min: '100', step: '1'});
  }
  for (const dir of ['take_profit', 'stop_loss', 'watch']) {
    for (const code of ['sh.600519', 'sh.688256', 'bj.430047']) {
      assert.deepEqual({...planQtyConstraint(code, dir)}, {min: '1', step: '1'}, `${code}/${dir} 应允许合法零股`);
    }
  }

  // 2. openQuickPlanModal：主板持有 150 股零股（> 100）初始止盈与切换各方向均同步 min/step
  const dirBtns = [];
  let trigInp, qtyInp;
  const bodyEl = {
    _html: '',
    set innerHTML(html) {
      this._html = html;
      dirBtns.length = 0;
      for (const m of html.matchAll(/data-qp-dir="([^"]+)"/g)) {
        const classes = new Set();
        dirBtns.push({dataset: {qpDir: m[1]}, classList: {toggle(c, on) { if (on) classes.add(c); else classes.delete(c); }}});
      }
      const qtyTag = /<input [^>]*id="qp-qty"[^>]*>/.exec(html)?.[0] || '';
      qtyInp = {
        min: /min="([^"]*)"/.exec(qtyTag)?.[1] || '',
        step: /step="([^"]*)"/.exec(qtyTag)?.[1] || '',
        value: /value="([^"]*)"/.exec(qtyTag)?.[1] || '',
      };
      trigInp = {value: ''};
    },
    get innerHTML() { return this._html; },
    querySelectorAll(sel) {
      if (sel === '[data-qp-dir]') return dirBtns;
      return [];
    },
  };
  const modalEls = {
    'plan-modal': {hidden: true},
    'plan-modal-title': {textContent: ''},
    'plan-modal-body': bodyEl,
    'plan-modal-close': {},
    'quick-plan-form': {},
  };
  const qpCtx = {
    byId: id => (id === 'qp-qty' ? qtyInp : (id === 'qp-trig' ? trigInp : modalEls[id] || null)),
    openModalEl() {},
    closeQuickPlanModal() {},
    nextWeekdayStr: () => '2026-12-24',
    encodeURIComponent,
  };
  runInNewContext([
    "'use strict';",
    section('const HTML_ESCAPE_MAP', 'function renderRichText'),
    section('function normalizeCodeClient', '// 客户端内存 SWR 缓存'),
    section('function fmtNum', 'function showToast'),
    section('const PLAN_DIR_OPTIONS', '/* 全局周期切换 */'),
  ].join('\n'), qpCtx);

  qpCtx.openQuickPlanModal(
    {code: 'sh.600519', name: '贵州茅台', price: 1500, pct_change: 1.2, trade_date: '2026-12-23'},
    {levels: {support_price: 1450, resistance_price: 1550, stop_loss_price: 1400}},
    {quantity: 150, sellable_qty: 150},
    100,
  );
  // 有持仓默认 take_profit，150 股零股在 min=1 step=1 下完全合法
  assert.equal(qtyInp.value, '150');
  assert.equal(qtyInp.min, '1');
  assert.equal(qtyInp.step, '1');
  const clickDir = id => dirBtns.find(b => b.dataset.qpDir === id).onclick();
  clickDir('buy_dip');
  assert.equal(qtyInp.min, '100');
  assert.equal(qtyInp.step, '100');
  clickDir('stop_loss');
  assert.equal(qtyInp.min, '1');
  assert.equal(qtyInp.step, '1');
  clickDir('watch');
  assert.equal(qtyInp.min, '1');
  assert.equal(qtyInp.step, '1');
  assert.equal(qtyInp.value, '');
  clickDir('buy_breakout');
  assert.equal(qtyInp.min, '100');
  assert.equal(qtyInp.step, '100');
  assert.equal(qtyInp.value, '100');

  // 3. #plan-form：初始渲染、切换 #pf-dir 与输入不同板块代码均实时更新 #pf-qty 约束
  const {els, screen} = createReviewMountHarness({}, 'plan_code=sh.600519');
  assert.match(screen.innerHTML, /id="pf-qty" step="100" min="100"/);
  assert.equal(els['pf-qty'].min, '100');
  assert.equal(els['pf-qty'].step, '100');

  for (const dir of ['take_profit', 'stop_loss', 'watch']) {
    els['pf-dir'].value = dir;
    els['pf-dir'].dispatch('change');
    assert.equal(els['pf-qty'].min, '1', `#pf-dir=${dir} 应同步 min="1"`);
    assert.equal(els['pf-qty'].step, '1', `#pf-dir=${dir} 应同步 step="1"`);
  }

  els['pf-dir'].value = 'buy_breakout';
  els['pf-dir'].dispatch('change');
  assert.equal(els['pf-qty'].min, '100');
  assert.equal(els['pf-qty'].step, '100');

  els['pf-code'].value = '688256';
  els['pf-code'].dispatch('input');
  assert.equal(els['pf-qty'].min, '200');
  assert.equal(els['pf-qty'].step, '1');

  els['pf-code'].value = 'bj.430047';
  els['pf-code'].dispatch('input');
  assert.equal(els['pf-qty'].min, '100');
  assert.equal(els['pf-qty'].step, '1');

  // 科创板切回止盈/止损/观察仍降为 min=1 step=1
  els['pf-code'].value = '688256';
  els['pf-dir'].value = 'stop_loss';
  els['pf-dir'].dispatch('change');
  assert.equal(els['pf-qty'].min, '1');
  assert.equal(els['pf-qty'].step, '1');
});

test('P1-4 全局弹窗与会话清理：#quant-copy-dialog、#import-choice 与 #quick-dialog 统一受控不残留定时器', async () => {
  const src = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const section = (start, end) => src.slice(src.indexOf(start), src.indexOf(end, src.indexOf(start)));

  let nextTimerId = 1;
  const activeIntervals = new Map();
  const clearedIntervals = [];
  const makeDialog = id => ({
    id,
    open: false,
    dataset: {},
    style: {},
    setAttribute() {},
    showModal() { this.open = true; },
    close() { this.open = false; },
  });
  const importChoice = {id: 'import-choice', hidden: false};
  const quickDialog = makeDialog('quick-dialog');
  quickDialog.open = true;
  const qcopyDlg = makeDialog('quant-copy-dialog');
  const qcopyBody = {innerHTML: ''};
  const qcopyTitle = {textContent: ''};
  const qcopyClose = {};
  const els = {
    'import-choice': importChoice,
    'quick-dialog': quickDialog,
    'quant-copy-dialog': qcopyDlg,
    'qcopy-body': qcopyBody,
    'qcopy-title': qcopyTitle,
    'qcopy-close': qcopyClose,
  };

  let resolveLatePreview = null;
  let previewCall = 0;
  const ctx = {
    WeakMap,
    HTMLElement: class {},
    byId: id => els[id] || null,
    document: {body: {style: {overflow: 'hidden'}}, activeElement: null},
    setInterval(fn) {
      const id = nextTimerId++;
      activeIntervals.set(id, fn);
      return id;
    },
    clearInterval(id) {
      clearedIntervals.push(id);
      activeIntervals.delete(id);
    },
    api: async () => {
      previewCall += 1;
      if (previewCall === 1) {
        return {
          can_submit: true,
          confirm_token: 'tok-1',
          code: 'sh.600519',
          name: '贵州茅台',
          side: 'buy',
          side_label: '买入',
          order_type_label: '市价',
          sizing_mode: 'weight',
          raw_weight_pct: 20,
          effective_weight_pct: 20,
          actual_order_weight_pct: 19.5,
          weight_adjusted: 'none',
          quantity: 100,
          ref_price: 1500,
          estimated_amount: 150000,
          estimated_fee: 37.5,
          estimated_total_cost: 150037.5,
          frozen_cash_required: 150037.5,
          available_cash_after: 50000,
          expires_in_seconds: 30,
          target_account: {name: '手动盘', total_assets: 200000, available_cash: 200000},
          source: {kind: 'signal', label: '测试'},
          existing_position: {quantity: 0, sellable_qty: 0},
          warnings: [],
        };
      }
      return new Promise(r => { resolveLatePreview = r; });
    },
    displayError: err => err.message,
    showToast() {},
    isFiniteQuantNum: v => v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v)),
    fmtMoney: v => `¥${Number(v || 0).toFixed(2)}`,
  };
  runInNewContext([
    "'use strict';",
    section('const HTML_ESCAPE_MAP', 'function renderRichText'),
    section('function normalizeCodeClient', '// 客户端内存 SWR 缓存'),
    section('function fmtNum', 'function showToast'),
    section('const MODAL_IDS =', 'function isInteractiveKeyTarget'),
    section('function openModalEl(', 'function openGuideModal'),
    section('function closeBacktestModal(', 'function initActionModals'),
    section('let quantCopyDialogSeq =', 'function tradeDisclosure'),
    ';this.__state = {getSeq: () => quantCopyDialogSeq, getTimer: () => quantCopyPreviewTimer};',
  ].join('\n'), ctx);

  // 1. 仅 #quant-copy-dialog 打开时 hasOpenModal() 也返回 true
  importChoice.hidden = true;
  quickDialog.open = false;
  ctx.openQuantCopyConfirmDialog({reqPayload: {code: 'sh.600519'}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(qcopyDlg.open, true);
  assert.equal(ctx.hasOpenModal(), true, '#quant-copy-dialog 打开时 hasOpenModal() 应为 true');
  assert.equal(activeIntervals.size, 1, '试算倒计时应启动 1 个 interval');
  assert.match(qcopyBody.innerHTML, /data-qcopy-ready="1"/);

  // 2. 同时打开 #import-choice 与 #quick-dialog 后调用 closeActionModals() 一次性清理
  importChoice.hidden = false;
  quickDialog.open = true;
  const seqBeforeClose = ctx.__state.getSeq();
  ctx.closeActionModals();
  assert.equal(qcopyDlg.open, false);
  assert.equal(qcopyBody.innerHTML, '', '关闭跟单弹窗应清空 #qcopy-body');
  assert.equal(activeIntervals.size, 0, '关闭跟单弹窗应清除 previewTimer');
  assert.equal(clearedIntervals.length, 1);
  assert.equal(ctx.__state.getTimer(), null);
  assert.ok(ctx.__state.getSeq() > seqBeforeClose, '关闭跟单弹窗应递增 quantCopyDialogSeq');
  assert.equal(importChoice.hidden, true, 'closeActionModals 应关闭 #import-choice');
  assert.equal(quickDialog.open, false, 'closeActionModals 应关闭 #quick-dialog');
  assert.equal(ctx.hasOpenModal(), false);
  assert.equal(ctx.document.body.style.overflow, '');

  // 3. 在途试算尚未返回时切页/重置调用 closeActionModals()，晚到响应不得重写内容或重建定时器
  ctx.openQuantCopyConfirmDialog({reqPayload: {code: 'sh.600519'}});
  assert.equal(qcopyDlg.open, true);
  ctx.closeActionModals();
  assert.equal(qcopyDlg.open, false);
  resolveLatePreview({
    can_submit: true, confirm_token: 'late', code: 'sh.600519', name: '贵州茅台',
    side: 'buy', side_label: '买入', order_type_label: '市价', expires_in_seconds: 30,
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(qcopyBody.innerHTML, '');
  assert.equal(activeIntervals.size, 0);

  // 4. 确认 resetClientSessionState 与 renderRoute 均走 closeActionModals()
  const resetSrc = src.match(/function resetClientSessionState\(\) \{.*?\n\}/s)[0];
  assert.match(resetSrc, /closeActionModals\(\);/);
  const routeSrc = src.match(/async function renderRoute\([\s\S]*?const routeCtx = parseRoute\(\);/)[0];
  assert.match(routeSrc, /closeActionModals\(\);/);
  assert.doesNotMatch(routeSrc, /closeModalEl\(byId\('import-choice'\)\);/);
});

test('P2-5 IME 组合态防误触与全局 / 快捷键复用 shortcutKeyAllowed 安全门控', () => {
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const guideSrc = readFileSync(join(__dirname, 'guide.js'), 'utf8');
  const section = (start, end) => liveSrc.slice(liveSrc.indexOf(start), liveSrc.indexOf(end, liveSrc.indexOf(start)));

  // 1. initActionModals Escape 在 isComposing / keyCode===229 下不关闭弹窗，普通 Escape 正常关闭
  const docKeyHandlers = [];
  const topModal = {id: 'plan-modal', hidden: false};
  let closedModals = [];
  const amCtx = {
    byId: id => (id === 'workspace-tools' ? {childElementCount: 0, innerHTML: ''} : null),
    document: {addEventListener(type, fn) { if (type === 'keydown') docKeyHandlers.push(fn); }},
    getTopOpenModal: () => (topModal.hidden ? null : topModal),
    closeModalEl: m => { m.hidden = true; closedModals.push(m.id); },
    openGlobalPriceAlertsModal() {},
    handleKeyboardShortcut() {},
  };
  runInNewContext([
    "'use strict';",
    section('function closeBacktestModal(', 'function renderSessionExpectHtml'),
  ].join('\n'), amCtx);
  amCtx.initActionModals();
  assert.equal(docKeyHandlers.length, 1);
  docKeyHandlers[0]({key: 'Escape', isComposing: true, keyCode: 27});
  docKeyHandlers[0]({key: 'Escape', isComposing: false, keyCode: 229});
  assert.equal(topModal.hidden, false, 'IME 组合态 Escape 不得关闭顶层弹窗');
  docKeyHandlers[0]({key: 'Escape', isComposing: false, keyCode: 27});
  assert.equal(topModal.hidden, true);
  assert.deepEqual(closedModals, ['plan-modal']);

  // 2. quant-copy-dialog Escape 在 IME 组合态下不关闭，普通 Escape 关闭
  const qdlg = {id: 'quant-copy-dialog', open: false, dataset: {}, showModal() { this.open = true; }, close() { this.open = false; }};
  const qbody = {innerHTML: ''};
  const qcCtx = {
    byId: id => ({'quant-copy-dialog': qdlg, 'qcopy-body': qbody, 'qcopy-title': {}, 'qcopy-close': {}}[id] || null),
    api: () => new Promise(() => {}),
    clearInterval() {},
  };
  runInNewContext([
    "'use strict';",
    section('const HTML_ESCAPE_MAP', 'function renderRichText'),
    section('let quantCopyDialogSeq =', 'function tradeDisclosure'),
  ].join('\n'), qcCtx);
  qcCtx.openQuantCopyConfirmDialog({reqPayload: {code: 'sh.600519'}});
  assert.equal(qdlg.open, true);
  let prevented = 0;
  qdlg.onkeydown({key: 'Escape', isComposing: true, keyCode: 27, preventDefault() { prevented++; }, stopPropagation() {}});
  qdlg.onkeydown({key: 'Escape', isComposing: false, keyCode: 229, preventDefault() { prevented++; }, stopPropagation() {}});
  assert.equal(qdlg.open, true, 'IME 组合态 Escape 不得关闭 quant-copy-dialog');
  assert.equal(prevented, 0);
  qdlg.onkeydown({key: 'Escape', isComposing: false, keyCode: 27, preventDefault() { prevented++; }, stopPropagation() {}});
  assert.equal(qdlg.open, false);
  assert.equal(prevented, 1);

  // 3. #screener-filter-q Enter 忽略 IME 组合态，普通 Enter 立即触发检索
  const sqStart = liveSrc.indexOf("sqInput.addEventListener('keydown', ev => {");
  const sqEnd = liveSrc.indexOf('});', sqStart) + 3;
  let sqKeyHandler = null;
  let sqPrevented = 0;
  let sqRenders = 0;
  const sqCtx = {
    sqInput: {value: '茅台', addEventListener(type, fn) { if (type === 'keydown') sqKeyHandler = fn; }},
    clearTimeout() {},
    screenerSearchTimer: 0,
    screenerQuery: '',
    screenerLimit: 120,
    restoreScreenerFocus: false,
    renderRoute() { sqRenders += 1; },
  };
  runInNewContext(liveSrc.slice(sqStart, sqEnd), sqCtx);
  sqKeyHandler({key: 'Enter', isComposing: true, keyCode: 13, preventDefault() { sqPrevented++; }});
  sqKeyHandler({key: 'Enter', isComposing: false, keyCode: 229, preventDefault() { sqPrevented++; }});
  assert.equal(sqRenders, 0, 'IME 组合态 Enter 不得误触选股刷新');
  assert.equal(sqPrevented, 0);
  sqKeyHandler({key: 'Enter', isComposing: false, keyCode: 13, preventDefault() { sqPrevented++; }});
  assert.equal(sqRenders, 1);
  assert.equal(sqPrevented, 1);
  assert.equal(sqCtx.screenerQuery, '茅台');

  // 4. guide.js Escape 忽略 IME 组合态，普通 Escape 正常停止教学
  const guideDocKeyListeners = [];
  const guideDocClickListeners = [];
  const makeGuideEl = () => ({
    className: '', id: '', hidden: false, innerHTML: '', textContent: '', style: {}, dataset: {},
    isConnected: true, offsetWidth: 200, offsetHeight: 100,
    setAttribute() {}, removeAttribute() {}, getAttribute: () => null, appendChild() {}, append() {}, remove() {}, focus() {}, scrollIntoView() {},
    contains: () => false, closest: () => null, querySelector: () => ({onclick: null, focus() {}}), querySelectorAll: () => [],
    getBoundingClientRect: () => ({left: 10, top: 80, width: 100, height: 30, right: 110, bottom: 110}),
    getClientRects: () => [{left: 10, top: 80, width: 100, height: 30}],
    addEventListener() {},
  });
  const fakeAnchor = makeGuideEl();
  const fakeScreen = makeGuideEl();
  const fakeTools = {childElementCount: 0, innerHTML: ''};
  const guideCtx = {
    ResizeObserver: class { observe() {} disconnect() {} },
    document: {
      body: {appendChild() {}, append() {}},
      activeElement: null,
      documentElement: {clientWidth: 1280, clientHeight: 800},
      createElement: () => makeGuideEl(),
      querySelector: sel => (sel === '.v2-header' || sel === '.v2-nav' ? fakeAnchor : null),
      querySelectorAll: () => [fakeAnchor],
      addEventListener(type, fn) {
        if (type === 'keydown') guideDocKeyListeners.push(fn);
        if (type === 'click') guideDocClickListeners.push(fn);
      },
    },
    window: {innerWidth: 1280, innerHeight: 800, addEventListener() {}, scrollBy() {}},
    innerWidth: 1280,
    innerHeight: 800,
    scrollX: 0,
    scrollY: 0,
    localStorage: {getItem: () => null, setItem() {}},
    location: {hash: '#screener'},
    requestAnimationFrame: fn => fn(),
    cancelAnimationFrame() {},
    byId: id => ({'workspace-tools': fakeTools, screen: fakeScreen, 'quant-bt-modal': {hidden: true}}[id] || null),
    hasOpenModal: () => false,
    getTopOpenModal: () => null,
    showToast() {},
    closeGuideModal() {},
    Onboarding: {tip: () => '', done() {}, active: () => false},
    escapeHtml: s => String(s),
    getComputedStyle: () => ({position: 'static'}),
    matchMedia: () => ({matches: false}),
  };
  runInNewContext(guideSrc + '\n;this.__Guide = Guide;', guideCtx);
  guideCtx.__Guide.init();
  guideCtx.__Guide.paint('screener');
  const tourBtn = {dataset: {tour: 'screener'}, closest: sel => (sel === '[data-tour]' ? tourBtn : null)};
  for (const fn of guideDocClickListeners) fn({target: tourBtn, isTrusted: false});
  assert.equal(guideCtx.__Guide.active(), true);
  assert.equal(guideDocKeyListeners.length, 1);
  let gPrev = 0;
  guideDocKeyListeners[0]({key: 'Escape', isComposing: true, keyCode: 27, preventDefault() { gPrev++; }, stopPropagation() {}});
  guideDocKeyListeners[0]({key: 'Escape', isComposing: false, keyCode: 229, preventDefault() { gPrev++; }, stopPropagation() {}});
  assert.equal(guideCtx.__Guide.active(), true, 'IME 组合态 Escape 不得退出引导');
  assert.equal(gPrev, 0);
  guideDocKeyListeners[0]({key: 'Escape', isComposing: false, keyCode: 27, preventDefault() { gPrev++; }, stopPropagation() {}});
  assert.equal(guideCtx.__Guide.active(), false);
  assert.equal(gPrev, 1);

  // 5. 全局 / 聚焦搜索框复用 shortcutKeyAllowed，拦截组合态、修饰键、contenteditable、Guide 与任意 <dialog open>
  let focused = 0;
  let globalSlashHandler = null;
  const searchInput = {
    value: '',
    addEventListener() {},
    focus() { focused += 1; },
    blur() {},
  };
  const searchBox = {hidden: true, replaceChildren() {}};
  const searchState = {
    activeElement: {nodeType: 1, tagName: 'BODY', isContentEditable: false, closest: () => null},
    openDialog: false,
    modalOpen: false,
    guideActive: false,
    termTip: false,
  };
  const gsCtx = {
    byId: id => {
      if (id === 'global-search') return searchInput;
      if (id === 'search-dropdown') return searchBox;
      if (id === 'term-explanation') return searchState.termTip ? {} : null;
      return null;
    },
    document: {
      get activeElement() { return searchState.activeElement; },
      querySelector: sel => (sel === 'dialog[open]' && searchState.openDialog ? {} : null),
      addEventListener(type, fn) { if (type === 'keydown') globalSlashHandler = fn; },
    },
    window: {addEventListener() {}},
    Guide: {active: () => searchState.guideActive},
    hasOpenModal: () => searchState.modalOpen,
    isInteractiveKeyTarget: () => false,
    parseRoute: () => ({route: 'screener'}),
  };
  runInNewContext([
    "'use strict';",
    section('function shortcutKeyAllowed(', '// 客户端内存 SWR 缓存'),
    section('function buildKeyboardShortcutState(', 'function handleKeyboardShortcut'),
    section('function initGlobalSearch(', '/* 顶部市场全景条组件 */'),
  ].join('\n'), gsCtx);
  gsCtx.initGlobalSearch();
  assert.equal(typeof globalSlashHandler, 'function');

  const dispatchSlash = (evOverrides = {}) => {
    let evPrev = 0;
    globalSlashHandler({key: '/', preventDefault() { evPrev += 1; }, ...evOverrides});
    return evPrev;
  };

  // 正常页面按下 / 聚焦搜索框
  assert.equal(dispatchSlash(), 1);
  assert.equal(focused, 1);

  // 组合态、Ctrl/Cmd/Alt 修饰键拦截
  for (const blockedEv of [
    {isComposing: true},
    {keyCode: 229},
    {ctrlKey: true},
    {metaKey: true},
    {altKey: true},
  ]) {
    assert.equal(dispatchSlash(blockedEv), 0);
  }
  assert.equal(focused, 1);

  // contenteditable、Guide.active()、术语浮层、弹窗、任意 <dialog open> 均拦截
  searchState.activeElement = {nodeType: 1, tagName: 'DIV', isContentEditable: true, closest: () => null};
  assert.equal(dispatchSlash(), 0);
  searchState.activeElement = {nodeType: 1, tagName: 'BODY', isContentEditable: false, closest: () => null};

  searchState.guideActive = true;
  assert.equal(dispatchSlash(), 0);
  searchState.guideActive = false;

  searchState.termTip = true;
  assert.equal(dispatchSlash(), 0);
  searchState.termTip = false;

  searchState.openDialog = true;
  assert.equal(dispatchSlash(), 0);
  searchState.openDialog = false;

  searchState.modalOpen = true;
  assert.equal(dispatchSlash(), 0);
  searchState.modalOpen = false;

  assert.equal(focused, 1, '全部拦截场景不得触发 input.focus()');

  // 状态恢复正常后再次按 / 可正常聚焦
  assert.equal(dispatchSlash(), 1);
  assert.equal(focused, 2);
});

test('novice trial UX polish: CSRC industry display, lot formatting, inline odd-lot warning, pending signal copy, and review plan direction sync', () => {
  const {readFileSync: readText} = require('node:fs');
  const nodePath = require('node:path');
  const liveSrc = readText(nodePath.join(__dirname, 'live.js'), 'utf8');
  const slice = (startMarker, endMarker) => {
    const start = liveSrc.indexOf(startMarker);
    const end = liveSrc.indexOf(endMarker, start);
    assert.ok(start >= 0 && end > start, `missing slice ${startMarker} .. ${endMarker}`);
    return liveSrc.slice(start, end);
  };
  // 1. formatIndustryDisplay + formatShareLotsText + renderOrderImpactHtml
  const ctx = {
    Intl,
    escapeHtml: s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
    normalizeCodeClient: raw => String(raw || '').trim().toLowerCase(),
    isStarCode: code => String(code || '').toLowerCase().startsWith('sh.688'),
    isBseCode: code => String(code || '').toLowerCase().startsWith('bj.'),
    currentMode: 'swing',
  };
  runInNewContext([
    "'use strict';",
    slice('function fmtNum(', 'function showToast('),
    slice('function renderOrderImpactHtml(', 'function renderRiskCoverage('),
  ].join('\n'), ctx);

  assert.equal(ctx.formatIndustryDisplay('C39计算机、通信和其他电子设备制造业'), '电子通信');
  assert.equal(ctx.formatIndustryDisplay('C38电气机械和器材制造业'), '电气设备');
  assert.equal(ctx.formatIndustryDisplay('D45燃气生产和供应业'), '燃气供应');
  assert.equal(ctx.formatIndustryDisplay('J68保险业'), '保险');
  assert.equal(ctx.formatIndustryDisplay('Z99新型材料制造业'), '新型材料');
  assert.equal(ctx.formatIndustryDisplay('白酒'), '白酒');
  assert.equal(ctx.formatIndustryDisplay('—'), '—');

  assert.equal(ctx.formatShareLotsText('sz.000333', 1300), '13 手');
  assert.equal(ctx.formatShareLotsText('sz.000333', 150), '150 股（非整手）');
  assert.equal(ctx.formatShareLotsText('sh.688256', 250), '2.5 手 · 科创逐股');

  const impactHtml = ctx.renderOrderImpactHtml({
    code: 'sz.000333',
    side: 'buy',
    quantity: 150,
    hasOffhoursBuffer: false,
    estimatedFee: 5,
    availableCashAfter: 488000,
    affordable: true,
    stockWeightBeforePct: 0,
    stockWeightAfterPct: 2.4,
    targetIndustry: 'C38电气机械和器材制造业',
    industryWeightBeforePct: 0,
    industryWeightAfterPct: 2.4,
    warnings: [],
  }, '主板/创业板买入须为 100 股整数倍');
  assert.match(impactHtml, /data-qo-qty-warn="1"/);
  assert.match(impactHtml, /主板\/创业板买入须为 100 股整数倍/);
  assert.match(impactHtml, /电气设备占比/);
  assert.match(impactHtml, /title="C38电气机械和器材制造业"/);

  const buyLotsHtml = ctx.renderOrderImpactHtml({
    code: 'sz.000333',
    side: 'buy',
    quantity: 1300,
    hasOffhoursBuffer: false,
    estimatedFee: 25,
    availableCashAfter: 400000,
    affordable: true,
    stockWeightBeforePct: 0,
    stockWeightAfterPct: 20,
    targetIndustry: 'C38电气机械和器材制造业',
    industryWeightBeforePct: 0,
    industryWeightAfterPct: 20,
    warnings: [],
  });
  assert.match(buyLotsHtml, /1300 股 · 13 手/);

  // 2. renderBotSignals 对待执行买单输出「手动模拟跟单」按钮，已拒绝/卖出不输出
  const botCtx = {
    escapeHtml: ctx.escapeHtml,
    fmtNum: ctx.fmtNum,
    fmtMoney: ctx.fmtMoney,
  };
  runInNewContext([
    "'use strict';",
    slice('function renderBotSignals(', 'function isFiniteQuantNum('),
  ].join('\n'), botCtx);

  const sigHtml = botCtx.renderBotSignals({
    execution_version: 'open-v2',
    status: 'active',
    valuation_degraded: false,
    initial_cash: 500000,
    signals: [
      {id: 1, status: 'pending', side: 'buy', code: 'sz.000333', name: '美的集团', signal_date: '2026-12-25', target_date: '2026-12-28', available_at: '2026-12-25 15:30', rank_num: 1, weight: 0.24, decision: '待开盘执行', order_id: null, budget_fen: 12000000, processed_at: null, reason: '多维领先'},
      {id: 2, status: 'rejected', side: 'buy', code: 'sh.600519', name: '贵州茅台', signal_date: '2026-12-25', target_date: '2026-12-28', available_at: '2026-12-25 15:30', rank_num: 2, weight: 0.20, decision: '单票不足一手', order_id: null, budget_fen: 10000000, processed_at: null, reason: '资金受限'},
    ],
  });
  assert.match(sigHtml, /data-bot-sig-copy="sz\.000333"/);
  assert.match(sigHtml, /data-bot-sig-w="24\.0"/);
  assert.doesNotMatch(sigHtml, /data-bot-sig-copy="sh\.600519"/);

  // 3. 源码静态契约确认：#watch 快评/深评说明、#review 压力位联动与计划股数、回测目标移动端卡片类名、PK 行业简称与 #trade?tab=real 路由
  assert.match(liveSrc, /data-fast-deep-note/);
  assert.match(liveSrc, /日线深评 · /);
  assert.match(liveSrc, /id="qo-edit-cap-link"/);
  assert.match(liveSrc, /data-plan-qty=/);
  assert.match(liveSrc, /class="v2-table bt-target-table"/);
  assert.match(liveSrc, /function suggestedPlanTrigger\(dirVal, levels\)/);
  assert.match(liveSrc, /class="v2-table pk-table" data-pk-cols="/);
  assert.doesNotMatch(liveSrc, /不消耗 AI 次数\$\{[^}]+\}：/);
  assert.match(liveSrc, /平均持有天数/);
  assert.match(liveSrc, /持仓同涨同跌联动体检/);

  // 4. #trade?tab=real 与 #trade?tab=personal 统一路由至 personal（实盘交割记账）
  const routeCtx = {
    URLSearchParams,
    normalizeCodeClient: ctx.normalizeCodeClient,
  };
  runInNewContext([
    "'use strict';",
    slice('function normalizeDeepLinkRoute(', 'function parseRoute('),
  ].join('\n'), routeCtx);
  assert.equal(routeCtx.normalizeDeepLinkRoute('#trade?tab=real', '').route, 'personal');
  assert.equal(routeCtx.normalizeDeepLinkRoute('#trade?tab=personal', '').route, 'personal');
  assert.equal(routeCtx.normalizeDeepLinkRoute('#trade?tab=quant', '').route, 'trade');
});

test('3 分钟今日简报、50 万风险预算仓位试算、双舱横幅、研究对照区折叠与违禁词守护', async () => {
  const BANNED_RE = /未启用排雷|覆盖不全无法冻结|前瞻冻结|历史回填|批次 [0-9a-f]{10}|缺少稳定编号|本组分摊净收益|金额尾差|下次窗口：未排定|初筛|精算/;
  const briefSrc = readFileSync(join(__dirname, 'today_brief.js'), 'utf8');
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const htmlSrc = readFileSync(join(__dirname, 'live.html'), 'utf8');
  const actionsSrc = readFileSync(join(__dirname, 'actions.js'), 'utf8');
  const guideSrc = readFileSync(join(__dirname, 'guide.js'), 'utf8');
  const selSrc = readFileSync(join(__dirname, 'selection.js'), 'utf8');

  // 1. 静态守卫：.v2-nav [data-route] 严格保持 4 个；#brief 在 #quick-dialog 首位；selection.js 保留 3/5/10 万并新增 20/50 万
  const navBlock = htmlSrc.slice(htmlSrc.indexOf('<nav class="v2-nav"'), htmlSrc.indexOf('</nav>', htmlSrc.indexOf('<nav class="v2-nav"')));
  assert.equal((navBlock.match(/data-route="/g) || []).length, 4);
  assert.match(htmlSrc, /<script src="today_brief\.js" defer><\/script>\s*<script src="live\.js" defer><\/script>/);
  const qNavStart = htmlSrc.indexOf('<nav aria-label="所有功能">');
  const qNavBlock = htmlSrc.slice(qNavStart, htmlSrc.indexOf('</nav>', qNavStart));
  assert.match(qNavBlock, /^<nav aria-label="所有功能">\s*<a href="#brief"/);
  assert.match(selSrc, /\[3,5,10,20,50\]/);
  assert.doesNotMatch(briefSrc, BANNED_RE);

  // 2. TodayBrief.sizePosition：主板整百手、科创 200+1 股、含费止损预算、买不起 1 手警示
  const livePureStart = liveSrc.indexOf('function normalizeCodeClient');
  const livePureEnd = liveSrc.indexOf('// 客户端内存 SWR 缓存');
  const memStore = new Map();
  const briefCtx = {
    URLSearchParams,
    Intl,
    localStorage: {
      getItem: k => memStore.get(k) ?? null,
      setItem: (k, v) => memStore.set(k, String(v)),
    },
    currentUser: {id: 7},
    escapeHtml: s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c])),
  };
  runInNewContext(
    liveSrc.slice(livePureStart, livePureEnd) + '\n' + briefSrc + '\n;this.__tb = TodayBrief; this.__norm = normalizeDeepLinkRoute; this.__fee = calcTradeFeeClient;',
    briefCtx,
  );
  const {__tb: tb, __norm: normRoute, __fee: feeClient} = briefCtx;

  // 主板 50万本金、1.5% 风险预算（7500 元），现价 72、止损 67 -> 风险股数 1500，20% 单票上限 10万 -> 1300 股（9.36万）
  const mainSz = tb.sizePosition({capital: 500000, riskPct: 0.015, posCapPct: 75, code: 'sz.000333', price: 72, stopLoss: 67});
  assert.equal(mainSz.affordable, true);
  assert.equal(mainSz.qty % 100, 0);
  assert.equal(mainSz.qty, 1300);
  const expMainBuyFee = feeClient('sz.000333', 'buy', 1300 * 72);
  const expMainSellFee = feeClient('sz.000333', 'sell', 1300 * 67);
  assert.equal(mainSz.maxLossYuan, Number(((72 - 67) * 1300 + expMainBuyFee + expMainSellFee).toFixed(2)));
  assert.ok(mainSz.maxLossYuan <= 500000 * 0.015);
  assert.ok(mainSz.amount <= 500000 * 0.20);

  // 科创板 200 股起 + 1 股递增：50万本金 1.5% 风险（7500 元），现价 200、止损 180 -> 372 股（含费 <= 7500）
  const starSz = tb.sizePosition({capital: 500000, riskPct: 0.015, posCapPct: 75, code: 'sh.688256', price: 200, stopLoss: 180});
  assert.equal(starSz.affordable, true);
  assert.ok(starSz.qty >= 200 && starSz.qty % 100 !== 0, `科创板应支持 1 股步长，实际 ${starSz.qty}`);
  assert.ok(starSz.maxLossYuan <= 500000 * 0.015);

  // 买不起 1 手 / 超出单票或止损限额：茅台 1500 元在 20 万本金下最低 100 股 = 15 万 > 4 万预算
  const unaff = tb.sizePosition({capital: 200000, riskPct: 0.015, posCapPct: 75, code: 'sh.600519', price: 1500, stopLoss: 1400});
  assert.equal(unaff.affordable, false);
  assert.equal(unaff.qty, 0);
  assert.ok(unaff.minLotCost > 150000);
  assert.match(unaff.summaryText, /超出/);

  // 3. 路由与导航归属：#brief -> route 'brief'，Guide.parent('brief') === 'brief'（不误高亮盯盘·看股）
  assert.equal(normRoute('#brief', '').route, 'brief');
  const guideApi = runInNewContext(guideSrc + '\nGuide', {resolveTradeTab: p => p.get('tab') || 'manual'});
  assert.equal(guideApi.parent('brief'), 'brief');

  // 看盘 1 行仓位试算条（零网络请求、无违禁词）
  const watchBarHtml = tb.renderWatchSizingBar({code: 'sz.000333', price: 72}, {stop_loss_price: 67}, 75);
  assert.match(watchBarHtml, /watch-sizing-bar/);
  assert.match(watchBarHtml, /1300 股/);
  assert.doesNotMatch(watchBarHtml, BANNED_RE);

  // 4. mountQuantAutoDom：5 套核心 + 3 套 research_control 折叠进 #q-research-shelf，总 [data-qstrat-id] 仍 === 8，且含双舱横幅
  const sim = simulationView();
  const mkStrat = (id, tier) => ({
    id,
    name: '策略-' + id,
    category: '量化',
    category_tone: 'bull',
    default_pool_label: '沪深300',
    tagline: '说明',
    shelf_tier: tier,
    status: 'ready',
    available: true,
    metrics: {
      annual_return_pct: 12.5,
      excess_return_pct: 4.2,
      total_return_pct: 25.0,
      benchmark_return_pct: 20.8,
      max_drawdown_pct: 11.3,
      sharpe_ratio: 1.15,
      period_start: '2024-01-02',
      period_end: '2026-12-01',
      trade_count: 42,
      universe_mode: 'pit_weekly',
    },
    current_signals: [],
  });
  const strategies8 = [
    mkStrat('adaptive_alpha', 'core'),
    mkStrat('etf_rotation', 'core'),
    mkStrat('multifactor_core', 'core'),
    mkStrat('low_vol_value', 'core'),
    mkStrat('steady_momentum', 'core'),
    mkStrat('short_reversal', 'research_control'),
    mkStrat('turtle_breakout', 'research_control'),
    mkStrat('rsrs_timing', 'research_control'),
  ];
  const fakeScreen = {
    innerHTML: '',
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  sim.renderTradeModeBarHtml = () => '<div class="trade-bar"></div>';
  sim.bindTradeModeBar = () => {};
  sim.bindTradeDisclosures = () => {};
  sim.byId = () => null;
  sim.quantValuationView = () => ({arenaEquityHtml: '—', arenaRatioHtml: '—', badgeHtml: '', equityHtml: '—', returnLabel: '收益', returnTone: 'flat', returnHtml: '—', ratioHtml: '—'});
  sim.mountQuantAutoDom(fakeScreen, 1, {
    session: {is_trading_hours: false},
    bots: [],
    strategies: strategies8,
    recommendations: {market_weather: {code: 'bull_attack', label: '偏暖可攻', summary: '测试'}, featured: []},
    core_satellite: [{preset_id: 'balanced_50_50', name: '平衡 50/50 全天候双舱', annual_return_pct: 18.2, max_drawdown_pct: 9.4, sharpe_ratio: 1.55, available: true}],
    arena: {dates: [], series: [], leaderboard: []},
    pools: [],
  }, new URLSearchParams('tab=quant'));
  const qHtml = fakeScreen.innerHTML;
  assert.equal((qHtml.match(/data-qstrat-id="/g) || []).length, 8);
  assert.match(qHtml, /<details id="q-research-shelf" class="q-research-shelf">/);
  assert.doesNotMatch(qHtml, /<details id="q-research-shelf"[^>]*\bopen\b/);
  const shelfIdx = qHtml.indexOf('<details id="q-research-shelf"');
  assert.equal((qHtml.slice(0, shelfIdx).match(/data-qstrat-id="/g) || []).length, 5);
  assert.equal((qHtml.slice(shelfIdx).match(/data-qstrat-id="/g) || []).length, 3);
  assert.match(qHtml, /id="q-cs-banner"/);
  assert.match(qHtml, /data-cs-launch="balanced_50_50"/);
  assert.doesNotMatch(qHtml, BANNED_RE);

  // 5. actions.js 空警报一键报平安 + #brief 入口，且可见文案零违禁词
  const acCenter = runInNewContext(actionsSrc + '\nActionCenter', {
    api: async p => (p === '/api/auth/session' ? {user: {id: 1}} : {items: [], health: {jobs: {}}, windows: [], last_success_at: null, next_window: null}),
    cacheEpoch: 0, inflightGets: new Map(), readCache: () => null, writeCache: () => {},
    navGeneration: 1, redirectingToAuth: false, currentUser: {id: 1},
    escapeHtml: v => String(v), logBackgroundWarning: e => { throw e; },
  });
  const acRoot = {isConnected: true, innerHTML: '', querySelectorAll: () => []};
  await acCenter.home(acRoot, 1, {state: 'closed', now: '2026-12-09 20:00:00'});
  const acVisible = acRoot.innerHTML.replace(/<details>[\s\S]*?<\/details>/g, '');
  assert.match(acVisible, /持仓与计划暂无警报/);
  assert.match(acVisible, /href="#brief"/);
  assert.match(acVisible, /class="daily-next"/);
  assert.doesNotMatch(acVisible, BANNED_RE);
});

test('Stage-3 UX 收口：#brief 就地预填计划弹窗、#watch V3 徽标与抖动静默、K=3 错峰门禁、破位风险敞口卡与违禁词守护', async () => {
  const BANNED_RE = /未启用排雷|覆盖不全无法冻结|前瞻冻结|历史回填|批次 [0-9a-f]{10}|缺少稳定编号|本组分摊净收益|金额尾差|下次窗口：未排定|初筛|精算/;
  const briefSrc = readFileSync(join(__dirname, 'today_brief.js'), 'utf8');
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const actionsSrc = readFileSync(join(__dirname, 'actions.js'), 'utf8');
  const slice = (src, startMarker, endMarker) => {
    const start = src.indexOf(startMarker);
    const end = src.indexOf(endMarker, start);
    assert.ok(start >= 0 && end > start, `missing slice ${startMarker} .. ${endMarker}`);
    return src.slice(start, end);
  };

  // 1. #brief data-brief-plan 点击 -> 调用 openQuickPlanModal 并带入当前 RefCapital 试算出的 initialQtyOverride
  const memStore = new Map();
  const modalCalls = [];
  const sampleBriefData = {
    trade_date: '2026-12-28',
    mode_label: '波段策略',
    traffic_light: {code: 'green', label: '偏暖可攻', temperature: 64, pos_cap_pct: 75, summary: '市场偏强', indices: [], leading_sectors: []},
    risk_alerts: {status: 'clear', pending_count: 0, holding_risk_count: 0, top_items: []},
    opportunities: [
      {
        code: 'sz.000333', name: '美的集团', industry: 'C38电气机械和器材制造业',
        price: 72, pct_change: 1.45, total_score: 84, rating_label: '重点关注', rating_tone: 'bull',
        alpha_grade: 'A', sector_percentile: 94, stop_loss_price: 67, support_price: 70, resistance_price: 78,
        stop_source: 'kline_atr', action_guide: '回踩 70 附近低吸', highlight: 'ROE 稳健',
      },
      {
        code: 'sh.600519', name: '贵州茅台', industry: '白酒',
        price: 1500, pct_change: 0.2, total_score: 79, rating_label: '关注', rating_tone: 'bull',
        stop_loss_price: 1400, support_price: 1460, resistance_price: 1620,
        stop_source: 'kline_atr', action_guide: '缩量低吸', highlight: '龙头消费',
      },
    ],
    featured_strategies: [],
    core_satellite: [],
  };
  const briefGridEl = {innerHTML: '', onclick: null};
  const briefCapBarEl = {innerHTML: '', onclick: null, querySelector: () => null};
  const briefScreen = {
    innerHTML: '',
    querySelector: sel => (sel === '#brief-opp-grid' ? briefGridEl : (sel === '#brief-cap-bar' ? briefCapBarEl : null)),
    querySelectorAll: () => [],
  };
  const briefCtx = {
    URLSearchParams,
    Intl,
    navGeneration: 1,
    redirectingToAuth: false,
    currentMode: 'swing',
    currentUser: {id: 11},
    localStorage: {getItem: k => memStore.get(k) ?? null, setItem: (k, v) => memStore.set(k, String(v))},
    escapeHtml: s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c])),
    api: async url => {
      assert.match(url, /^\/api\/v2\/brief\?/);
      return sampleBriefData;
    },
    ActionCenter: {sameSession: async () => true},
    openQuickPlanModal: (...args) => modalCalls.push(args),
    location: {hash: '#brief'},
  };
  runInNewContext(
    slice(liveSrc, 'function normalizeCodeClient', '// 客户端内存 SWR 缓存') + '\n' + briefSrc + '\n;this.__tb = TodayBrief;',
    briefCtx,
  );
  await briefCtx.__tb.open(briefScreen, 1);
  assert.match(briefScreen.innerHTML, /<button type="button" class="v2-btn sm" data-brief-plan="sz\.000333">记明日计划<\/button>/);
  assert.doesNotMatch(briefScreen.innerHTML, /<a class="v2-btn sm" href="#review">记明日计划<\/a>/);
  assert.doesNotMatch(briefScreen.innerHTML, BANNED_RE);
  assert.equal(typeof briefGridEl.onclick, 'function');

  // 50 万默认本金下点击美的集团 -> 预填 1300 股
  briefGridEl.onclick({target: {closest: sel => (sel === '[data-brief-plan]' ? {dataset: {briefPlan: 'sz.000333'}} : null)}});
  assert.equal(modalCalls.length, 1);
  assert.deepEqual({...modalCalls[0][0]}, {code: 'sz.000333', name: '美的集团', price: 72, trade_date: '2026-12-28'});
  assert.equal(modalCalls[0][1].levels.support_price, 70);
  assert.equal(modalCalls[0][1].levels.stop_loss_price, 67);
  assert.equal(modalCalls[0][1].levels.resistance_price, 78);
  assert.equal(modalCalls[0][2], null);
  assert.equal(modalCalls[0][3], 100);
  assert.equal(modalCalls[0][4], 1300);

  // 切换参考本金为 20 万后，点击美的集团重算为 500 股；点击茅台（买不起 1 手）回退为 minLot=100
  briefCtx.__tb.RefCapital.set({capital: 200000});
  briefGridEl.onclick({target: {closest: sel => (sel === '[data-brief-plan]' ? {dataset: {briefPlan: 'sz.000333'}} : null)}});
  assert.equal(modalCalls[1][4], 500);
  briefGridEl.onclick({target: {closest: sel => (sel === '[data-brief-plan]' ? {dataset: {briefPlan: 'sh.600519'}} : null)}});
  assert.equal(modalCalls[2][3], 100);
  assert.equal(modalCalls[2][4], 100);

  // 2. openQuickPlanModal 第 5 参数 initialQtyOverride：无持仓且 >= minLot 时预填，有持仓或 < minLot 时不覆盖
  const modalEls = {
    'plan-modal': {hidden: true},
    'plan-modal-title': {textContent: ''},
    'plan-modal-body': {innerHTML: '', querySelectorAll: () => []},
    'plan-modal-close': {},
    'qp-trig': {value: '', oninput: null},
    'qp-qty': {value: ''},
    'qp-submit': {disabled: false, textContent: ''},
    'quick-plan-form': {onsubmit: null},
    'qp-rationale': {focus() {}},
  };
  const planCtx = {
    Intl,
    byId: id => modalEls[id] || null,
    openModalEl: () => {},
    closeQuickPlanModal: () => {},
    nextWeekdayStr: () => '2026-12-29',
    planQtyConstraint: () => ({min: 100, step: 100}),
    escapeHtml: briefCtx.escapeHtml,
  };
  runInNewContext([
    "'use strict';",
    slice(liveSrc, 'function normalizeCodeClient', '// 客户端内存 SWR 缓存'),
    slice(liveSrc, 'function fmtNum(', 'function showToast('),
    slice(liveSrc, 'const PLAN_DIR_OPTIONS =', '/* 全局周期切换 */'),
    ';this.__openPlan = openQuickPlanModal;',
  ].join('\n'), planCtx);
  planCtx.__openPlan(
    {code: 'sz.000333', name: '美的集团', price: 72, trade_date: '2026-12-28'},
    {levels: {support_price: 70, entry_low: 70, stop_loss_price: 67, resistance_price: 78}, action_guide: '回踩低吸'},
    null,
    100,
    1300,
  );
  assert.match(modalEls['plan-modal-body'].innerHTML, /id="qp-qty"[^>]*value="1300"/);
  assert.doesNotMatch(modalEls['plan-modal-body'].innerHTML, BANNED_RE);

  // 小于 minLot 时回退 minLot=100；已有持仓时优先使用可卖股数 400
  planCtx.__openPlan(
    {code: 'sz.000333', name: '美的集团', price: 72, trade_date: '2026-12-28'},
    {levels: {support_price: 70, entry_low: 70, stop_loss_price: 67, resistance_price: 78}},
    null,
    100,
    50,
  );
  assert.match(modalEls['plan-modal-body'].innerHTML, /id="qp-qty"[^>]*value="100"/);
  planCtx.__openPlan(
    {code: 'sz.000333', name: '美的集团', price: 72, trade_date: '2026-12-28'},
    {levels: {support_price: 70, entry_low: 70, stop_loss_price: 67, resistance_price: 78}},
    {quantity: 600, sellable_qty: 400},
    100,
    1300,
  );
  assert.match(modalEls['plan-modal-body'].innerHTML, /id="qp-qty"[^>]*value="400"/);

  // 3. #qbt-stagger-btn 门禁（>=50万、仅股票策略、rebalance_days>=9、且 #qbt-launch-btn 已启用）
  const gateCtx = {};
  runInNewContext([
    "'use strict';",
    slice(liveSrc, 'function evalQbtStaggerGate(', 'function openQuantBacktestModal('),
    ';this.__gate = evalQbtStaggerGate;',
  ].join('\n'), gateCtx);
  const g = gateCtx.__gate;
  assert.equal(g({launchEnabled: false, assetClass: 'stock', rebalanceDays: 10, initialCash: 600000}).enabled, false);
  const etfGate = g({launchEnabled: true, assetClass: 'etf', rebalanceDays: 15, initialCash: 1000000});
  assert.equal(etfGate.enabled, false);
  assert.match(etfGate.reason, /ETF/);
  const shortRebalGate = g({launchEnabled: true, assetClass: 'stock', rebalanceDays: 5, initialCash: 600000});
  assert.equal(shortRebalGate.enabled, false);
  assert.match(shortRebalGate.reason, /9/);
  const lowCashGate = g({launchEnabled: true, assetClass: 'stock', rebalanceDays: 10, initialCash: 499999});
  assert.equal(lowCashGate.enabled, false);
  assert.match(lowCashGate.reason, /50 万/);
  const okGate = g({launchEnabled: true, assetClass: 'stock', rebalanceDays: 9, initialCash: 500000});
  assert.equal(okGate.enabled, true);
  assert.doesNotMatch([etfGate.reason, shortRebalGate.reason, lowCashGate.reason, okGate.reason].join(' '), BANNED_RE);
  assert.match(liveSrc, /id="qbt-launch-btn">以此参数启动自动模拟舱<\/button>/);
  assert.match(liveSrc, /id="qbt-stagger-btn"[^>]*>错峰 3 子舱启动（≥50万）<\/button>/);
  assert.match(liveSrc, /api\('\/api\/v2\/quant\/bots\/staggered', 'POST'/);

  // 4. stop_loss_exposure 持仓破位最大风险敞口卡（空仓 + 持仓明细 + 违禁词校验）
  const sleCtx = {Intl, escapeHtml: briefCtx.escapeHtml};
  runInNewContext([
    "'use strict';",
    slice(liveSrc, 'function normalizeCodeClient', '// 客户端内存 SWR 缓存'),
    slice(liveSrc, 'function fmtNum(', 'function showToast('),
    slice(liveSrc, 'function renderStopLossExposureCardHtml(', 'function mountTradeAnalyticsDom('),
    ';this.__renderSle = renderStopLossExposureCardHtml;',
  ].join('\n'), sleCtx);
  assert.equal(sleCtx.__renderSle(null), '');
  const emptySleHtml = sleCtx.__renderSle({
    total_max_loss_yuan: 0,
    total_max_loss_pct: 0,
    conditional_protected_count: 0,
    unprotected_count: 0,
    items: [],
  });
  assert.match(emptySleHtml, /持仓破位最大风险敞口/);
  assert.match(emptySleHtml, /当前空仓，破位风险敞口 ¥0\.00/);
  assert.doesNotMatch(emptySleHtml, BANNED_RE);

  const filledSleHtml = sleCtx.__renderSle({
    total_max_loss_yuan: 14250.5,
    total_max_loss_pct: 2.85,
    conditional_protected_count: 1,
    unprotected_count: 1,
    items: [
      {code: 'sz.000333', name: '美的集团', quantity: 1000, price: 72.0, stop_price: 67.0, max_loss_yuan: 5075.5, max_loss_pct: 1.02, source: 'conditional'},
      {code: 'sh.510300', name: '沪深300ETF', quantity: 20000, price: 4.125, stop_price: 3.795, max_loss_yuan: 9175.0, max_loss_pct: 1.83, source: 'reference_8pct'},
    ],
  });
  assert.match(filledSleHtml, /持仓破位最大风险敞口/);
  assert.match(filledSleHtml, /14,250\.50/);
  assert.match(filledSleHtml, /2\.85%/);
  assert.match(filledSleHtml, /已设条件止损 1 只/);
  assert.match(filledSleHtml, /仅参考止损 1 只/);
  assert.match(filledSleHtml, /条件止损/);
  assert.match(filledSleHtml, /参考止损/);
  assert.match(filledSleHtml, /3\.795/);
  assert.doesNotMatch(filledSleHtml, BANNED_RE);
  assert.match(liveSrc, /id="ana-import-btn"/);

  // 5. #watch V3 Alpha 徽标 + fast-deep-note >=3 抑制 + #actions 无论有无待办常驻 #brief 入口 + #screener 工具栏入口
  assert.match(liveSrc, /Math\.abs\(Number\(priorFast\.total_score\) - Number\(score\.total_score\)\) >= 3 \|\| priorFast\.rating_label !== score\.rating_label/);
  assert.match(liveSrc, /score\.alpha_grade \? `<span class="alpha-pill alpha-\$\{escapeHtml\(String\(score\.alpha_grade\)\.toLowerCase\(\)\)\}">Alpha \$\{escapeHtml\(score\.alpha_grade\)\}/);
  assert.match(liveSrc, /<a class="v2-btn sm" href="#brief">⚡ 3 分钟简报<\/a>/);
  const fastDeepLine = liveSrc.slice(liveSrc.indexOf('const fastDeepDiffHtml'), liveSrc.indexOf('const industryShort'));
  assert.doesNotMatch(fastDeepLine, BANNED_RE);

  const acWithItems = runInNewContext(actionsSrc + '\nActionCenter', {
    URLSearchParams,
    api: async p => (p === '/api/auth/session' ? {user: {id: 1}} : {
      items: [{id: 'ev1', kind: 'price', priority: 1, quality: 'verified', code: 'sh.600519', reason: '触及目标价', observed_at: '10:00'}],
      health: {jobs: {}}, windows: [], last_success_at: '10:00', next_window: null,
    }),
    cacheEpoch: 0, inflightGets: new Map(), readCache: () => null, writeCache: () => {},
    navGeneration: 1, redirectingToAuth: false, currentUser: {id: 1},
    escapeHtml: v => String(v), logBackgroundWarning: e => { throw e; },
  });
  const acRootBusy = {isConnected: true, innerHTML: '', querySelectorAll: () => []};
  await acWithItems.home(acRootBusy, 1, {state: 'trading', now: '2026-12-09 10:15:00'});
  const acBusyVisible = acRootBusy.innerHTML.replace(/<details>[\s\S]*?<\/details>/g, '');
  assert.match(acBusyVisible, /<a class="brief-link" href="#brief">⚡ 3 分钟今日简报<\/a>/);
  assert.match(acBusyVisible, /data-event="ev1"/);
  assert.match(acBusyVisible, /class="daily-next"/);
  assert.doesNotMatch(acBusyVisible, BANNED_RE);

  // 6. 第三轮小白验收回归：待成交买单预估风险敞口 + Guide.term 悬浮后点击固定 + #brief 导航归属 + 错峰二次确认 + 去黑话
  const pendingSleHtml = sleCtx.__renderSle({
    total_max_loss_yuan: 0,
    total_max_loss_pct: 0,
    conditional_protected_count: 0,
    unprotected_count: 0,
    items: [],
    pending_buy_count: 1,
    pending_buy_max_loss_yuan: 5564.08,
    pending_buy_max_loss_pct: 0.56,
    pending_items: [
      {order_id: 1, code: 'sh.601857', name: '中国石油', quantity: 7700, order_price: 12.89, stop_price: 12.18, stop_source: 'bracket', max_loss_yuan: 5564.08, max_loss_pct: 0.56},
    ],
  });
  assert.match(pendingSleHtml, /在途买单预估 1 笔/);
  assert.match(pendingSleHtml, /5,564\.08/);
  assert.match(pendingSleHtml, /已挂联动止损/);
  assert.doesNotMatch(pendingSleHtml, BANNED_RE);

  // Guide.term：先 pointerover 再 click（即使无 pointerType）必须保持 #term-explanation 固定展开，再点才收起
  const guideSrc = readFileSync(join(__dirname, 'guide.js'), 'utf8');
  const docListeners = {};
  let appendedPopup = null;
  const fakeBtn = {
    dataset: {term: 'score'},
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = v; },
    removeAttribute(k) { delete this.attrs[k]; },
    getBoundingClientRect: () => ({left: 120, right: 145, top: 80, bottom: 105}),
    closest: sel => (sel === '[data-term]' ? fakeBtn : null),
    contains: el => el === fakeBtn,
  };
  const guideCtx = {
    innerWidth: 1440,
    innerHeight: 900,
    escapeHtml: v => String(v),
    byId: () => ({childElementCount: 0, innerHTML: ''}),
    resolveTradeTab: () => 'manual',
    Onboarding: {tip: () => ''},
    closeGuideModal: () => {},
    hasOpenModal: () => false,
    getTopOpenModal: () => null,
    showToast: () => {},
    window: {addEventListener: () => {}},
    document: {
      addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
      createElement() {
        return {
          style: {},
          offsetWidth: 260,
          offsetHeight: 80,
          isConnected: true,
          contains: () => false,
          remove() { this.isConnected = false; appendedPopup = null; },
        };
      },
      body: {append(el) { appendedPopup = el; }},
    },
  };
  const GuideMod = runInNewContext(guideSrc + '\nGuide', guideCtx);
  GuideMod.init();
  assert.equal(GuideMod.parent('brief'), 'brief');
  assert.match(GuideMod.term('alpha'), /data-term="alpha"/);
  assert.match(GuideMod.term('rsrs'), /data-term="rsrs"/);
  assert.match(GuideMod.term('sharpe'), /data-term="sharpe"/);
  // 模拟鼠标移入（pointerover）紧接着点击（click，pointerType 为空字符串）
  for (const fn of docListeners.pointerover || []) fn({pointerType: 'mouse', target: fakeBtn});
  assert.ok(appendedPopup && appendedPopup.isConnected, 'pointerover 后应展开气泡');
  for (const fn of docListeners.click || []) fn({isTrusted: true, pointerType: '', target: fakeBtn});
  assert.ok(appendedPopup && appendedPopup.isConnected, '先悬浮再点击不应立即关闭气泡，应保持固定');
  // 鼠标移出后因已固定不应关闭
  for (const fn of docListeners.pointerout || []) fn({pointerType: 'mouse', target: fakeBtn, relatedTarget: null});
  assert.ok(appendedPopup && appendedPopup.isConnected, '固定后鼠标移出仍应保持显示');
  // 再次点击同一按钮应关闭
  for (const fn of docListeners.click || []) fn({isTrusted: true, pointerType: 'mouse', target: fakeBtn});
  assert.equal(appendedPopup, null, '二次点击同一已固定按钮应关闭气泡');

  // 确认错峰 3 子舱二次确认逻辑存在且不含“已原子启动”黑话
  assert.match(liveSrc, /dataset\.staggerConfirm !== '1'/);
  assert.doesNotMatch(liveSrc, /已原子启动/);
  assert.doesNotMatch(liveSrc, /不消耗 AI 次数/);
});

test('Round-5 UX 终审回归：零配额暴露、AI 静默降级、条件单空仓防错、归档恢复与手机布局', async () => {
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const guideSrc = readFileSync(join(__dirname, 'guide.js'), 'utf8');
  const cssSrc = readFileSync(join(__dirname, 'live.css'), 'utf8');
  const briefSrc = readFileSync(join(__dirname, 'today_brief.js'), 'utf8');
  const personalSrc = readFileSync(join(__dirname, 'personal.js'), 'utf8');
  const section = (start, end) => liveSrc.slice(liveSrc.indexOf(start), liveSrc.indexOf(end, liveSrc.indexOf(start)));

  // 1. quotaPillHtml 始终返回空字符串；isAiQuotaOrUpstreamError 准确识别 429/502/503/AI-403；formatRoePeriodTag 准确映射报告期
  const utilCtx = {};
  runInNewContext([
    "'use strict';",
    section('function quotaPillHtml(', 'function syncAiQuota('),
  ].join('\n'), utilCtx);
  assert.equal(utilCtx.quotaPillHtml({ai_enabled: true, ai_quota_usd: 20, ai_spent_usd: 20, ai_remaining_usd: 0}), '');
  assert.equal(utilCtx.quotaPillHtml({ai_enabled: false, ai_quota_usd: 20, ai_spent_usd: 0, ai_remaining_usd: 20}), '');
  assert.equal(utilCtx.isAiQuotaOrUpstreamError({status: 429, message: '配额已用完'}), true);
  assert.equal(utilCtx.isAiQuotaOrUpstreamError({status: 503, message: 'upstream down'}), true);
  assert.equal(utilCtx.isAiQuotaOrUpstreamError({status: 403, message: '您的 AI 已暂停'}), true);
  assert.equal(utilCtx.isAiQuotaOrUpstreamError({status: 400, message: '参数错误'}), false);
  assert.equal(utilCtx.isAiQuotaOrUpstreamError({status: 401, message: '未登录'}), false);
  assert.equal(utilCtx.formatRoePeriodTag('2026-09-30'), '三季报累计');
  assert.equal(utilCtx.formatRoePeriodTag('2026-06-30'), '中报累计');
  assert.equal(utilCtx.formatRoePeriodTag('2026-03-31'), '一季报累计');
  assert.equal(utilCtx.formatRoePeriodTag('2025-12-31'), '年报');
  assert.equal(utilCtx.formatRoePeriodTag(null), '');

  // 2. 所有 3 处 AI 调用均接入 local_fallback: true 静默降级；普通用户设置页不渲染 quotaBox / 配额
  const fallbackMatches = liveSrc.match(/local_fallback:\s*true/g) || [];
  assert.equal(fallbackMatches.length, 3, 'stock / chat / review 三处均须支持 local_fallback 静默降级');
  const nonAdminSettings = section('if (!state.can_manage) {', 'const presetOpts = state.presets');
  assert.match(nonAdminSettings, /智能投研与量化解读/);
  assert.doesNotMatch(nonAdminSettings, /quotaBlock|配额|API Key/);

  // 3. 归档策略舱折叠区不含 data-qbot-id（不干扰既有归档移除断言），并提供 unarchive 恢复按钮
  const archivedBlock = section('const archivedBots =', 'const coreStrategies =');
  assert.match(archivedBlock, /id="q-archived-shelf"/);
  assert.match(archivedBlock, /data-qbot-unarchive/);
  assert.doesNotMatch(archivedBlock, /data-qbot-id/);

  // 4. 关键 UX 文案与布局契约：guide 无“点蜡烛”，today_brief 透传 &bt= 与 onSaved，personal 显示文件名，live.css 580px 单列
  assert.doesNotMatch(guideSrc, /点蜡烛/);
  assert.match(briefSrc, /#trade\?tab=quant&bt=/);
  assert.match(personalSrc, /已读取 \$\{selected\.name\}/);
  const media580 = cssSrc.slice(cssSrc.indexOf('@media(max-width:580px)'), cssSrc.indexOf('@media(max-width:370px)'));
  assert.match(media580, /\.sl-form\s*\{\s*display:grid;\s*grid-template-columns:minmax\(0,1fr\);/);

  // 5. Round-7 回归：自定义本金 35 万回显、科创板最低 200 股措辞、归因页无欧拉黑话、PK 表手机换行、复选框 CSS Grid 左对齐
  const tbCtx = {
    escapeHtml: s => String(s ?? ''),
    currentUser: {id: 7},
    localStorage: {
      store: {},
      getItem(k) { return this.store[k] ?? null; },
      setItem(k, v) { this.store[k] = String(v); },
    },
  };
  const TodayBriefMod = runInNewContext(briefSrc + '\nTodayBrief', tbCtx);
  TodayBriefMod.RefCapital.set({capital: 350000});
  const sizingHtml = TodayBriefMod.renderWatchSizingBar(
    {code: 'sh.688256', name: '寒武纪', price: 800},
    {stop_loss_price: 720},
    75,
  );
  assert.match(sizingHtml, /ws-cap-pill active[^>]*>35万</);
  assert.match(sizingHtml, /最低200股破位约亏/);
  assert.doesNotMatch(sizingHtml, /1手破位约亏/);
  assert.doesNotMatch(liveSrc, /欧拉风险贡献/);
  assert.match(cssSrc, /\.pk-table\[data-pk-cols="2"\]\s+td,[\s\S]*?white-space:\s*normal\s*!important;/);
  assert.doesNotMatch(liveSrc, /<label class="v2-field" style="justify-content:flex-end">/);

  // 6. Tier-0/Tier-1 补短板前端契约：研究对照区禁建舱、单行业上限 35% + 组合回撤熔断器、券商 .xls/.xlsx 直导与合并均价兼容、周月复盘纪律对照
  const periodicSrc = require('node:fs').readFileSync(require('node:path').join(__dirname, 'periodic.js'), 'utf8');
  assert.match(liveSrc, /仅供对照 · 禁建舱/);
  assert.match(liveSrc, /仅供研究对照（已禁建舱）/);
  assert.match(liveSrc, /单行业上限 35%/);
  assert.match(liveSrc, /id="qbt-ddstop"/);
  assert.match(personalSrc, /accept="\.csv,\.tsv,\.txt,\.xls,\.xlsx"/);
  assert.match(personalSrc, /id="pr-allow-rounded"/);
  assert.match(personalSrc, /id="pr-retry-rounded"/);
  assert.match(briefSrc, /alerts\.coverage_note/);
  assert.match(periodicSrc, /data-discipline-summary/);
});

test('审计 02/10/11/12 前端闭环回归：未核验禁报平安、行情异常重试、Alpha 全池分位与多表选择器', async () => {
  const liveSrc = readFileSync(join(__dirname, 'live.js'), 'utf8');
  const briefSrc = readFileSync(join(__dirname, 'today_brief.js'), 'utf8');
  const personalSrc = readFileSync(join(__dirname, 'personal.js'), 'utf8');

  // 7. 审计闭环回归 (02/10/11/12)：简报未核验完禁报平安+重试按钮、行情不可用不归咎筛选、Alpha 全池vs同行不冒充、多工作表选择器
  assert.match(briefSrc, /data-brief-retry="1"/);
  assert.doesNotMatch(briefSrc, /放宽条件查看/);
  assert.match(briefSrc, /Alpha A=全池前20%，B=前45%，C=前75%，D=后25%/);
  assert.match(liveSrc, /Alpha A=全池前20%，B=前45%，C=前75%，D=后25%/);
  assert.match(personalSrc, /data-pr-sheet=/);

  const degradedBriefHtml = runInNewContext(
    briefSrc + '\n;({TodayBrief})',
    {
      URLSearchParams,
      Intl,
      navGeneration: 1,
      redirectingToAuth: false,
      currentMode: 'swing',
      currentUser: {id: 19},
      localStorage: {getItem: () => null, setItem: () => {}},
      escapeHtml: s => String(s ?? ''),
      api: async () => ({
        trade_date: '2026-12-28',
        mode_label: '短线波段(5-10日)',
        traffic_light: {code: 'yellow', label: '震荡均衡', temperature: 50, pos_cap_pct: 50, summary: '均衡', indices: [], leading_sectors: []},
        risk_alerts: {
          status: 'warn',
          pending_count: 0,
          holding_risk_count: 0,
          personal_holdings_total: 1,
          personal_holdings_checked: 0,
          personal_holdings_unchecked: 1,
          checkup_incomplete: true,
          coverage_scope: 'partial_books',
          coverage_note: '实盘记账应查 1 只：实时已核验 0 只，未获取行情 1 只',
          top_items: [],
        },
        opportunities: [],
        opportunities_status: 'unavailable',
        opportunities_note: '沪深 300 实时行情暂不可用（offline）',
        featured_strategies: [],
        core_satellite: [],
      }),
    },
  );
  const degScreen = {innerHTML: '', querySelector: () => null, querySelectorAll: () => []};
  await degradedBriefHtml.TodayBrief.open(degScreen, 1);
  assert.doesNotMatch(degScreen.innerHTML, /持仓与计划暂无警报/);
  assert.match(degScreen.innerHTML, /部分实盘持仓尚未完成最新核验/);
  assert.match(degScreen.innerHTML, /重试体检/);
  assert.match(degScreen.innerHTML, /今日精选候选暂未加载成功/);
  assert.doesNotMatch(degScreen.innerHTML, /放宽条件/);

  // 同业有效样本不足 3 只（sector_ranked=false）时只展示全池前百分比，绝不冒充“同业前”
  const sparsePeerScreen = {innerHTML: '', querySelector: () => null, querySelectorAll: () => []};
  const sparseMod = runInNewContext(
    briefSrc + '\n;({TodayBrief})',
    {
      URLSearchParams,
      Intl,
      navGeneration: 1,
      redirectingToAuth: false,
      currentMode: 'trend',
      currentUser: {id: 20},
      localStorage: {getItem: () => null, setItem: () => {}},
      escapeHtml: s => String(s ?? ''),
      api: async () => ({
        trade_date: '2026-12-28',
        mode_label: '中线趋势(20-60日)',
        traffic_light: {code: 'green', label: '偏暖', temperature: 65, pos_cap_pct: 75, summary: '偏强', indices: [], leading_sectors: []},
        risk_alerts: {status: 'clear', pending_count: 0, holding_risk_count: 0, top_items: []},
        opportunities: [{
          code: 'sh.602015', name: '独立样本', industry: '稀有行业',
          price: 30, pct_change: 1.0, total_score: 82, rating_label: '强势关注', rating_tone: 'bull',
          alpha_grade: 'A', alpha_percentile: 87.5, sector_percentile: 87.5, sector_peer_count: 1, sector_ranked: false,
          stop_loss_price: 27.5, support_price: 29, resistance_price: 34, stop_source: 'kline_atr',
        }],
        opportunities_status: 'ok',
        featured_strategies: [],
        core_satellite: [],
      }),
    },
  );
  await sparseMod.TodayBrief.open(sparsePeerScreen, 1);
  const visibleOppCard = sparsePeerScreen.innerHTML.replace(/\s(?:title|data-alpha-tip)="[^"]*"/g, '');
  assert.match(visibleOppCard, /全池前 13%/);
  assert.doesNotMatch(visibleOppCard, /同业前/);
});
