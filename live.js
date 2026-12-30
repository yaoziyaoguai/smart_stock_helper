'use strict';

const byId = id => document.getElementById(id);
const HTML_ESCAPE_MAP = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
const HTML_ESCAPE_TEST_RE = /[&<>"']/;
const HTML_ESCAPE_REPLACE_RE = /[&<>"']/g;
const replaceHtmlChar = ch => HTML_ESCAPE_MAP[ch];
function escapeHtml(val) {
  const s = typeof val === 'string' ? val : String(val ?? '');
  return HTML_ESCAPE_TEST_RE.test(s) ? s.replace(HTML_ESCAPE_REPLACE_RE, replaceHtmlChar) : s;
}

function renderRichText(raw) {
  const safe = escapeHtml(raw ?? '');
  return safe
    .split('\n')
    .map(line => {
      const trimmed = line.trim();
      if (!trimmed) return '<div style="height:6px"></div>';
      const bolded = trimmed
        .replace(/`([^`]+)`/g, '<code class="ai-inline-code">$1</code>')
        .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
        .replace(/\*\*/g, '');
      if (bolded.startsWith('### ')) {
        return `<div style="font-weight:780;margin:8px 0 3px;color:var(--text)">${bolded.slice(4)}</div>`;
      }
      if (bolded.startsWith('## ')) {
        return `<div style="font-weight:800;margin:10px 0 4px;color:var(--text)">${bolded.slice(3)}</div>`;
      }
      if (bolded.startsWith('- ') || bolded.startsWith('* ')) {
        return `<div style="padding-left:12px;position:relative"><span style="position:absolute;left:0;color:var(--brand-c)">•</span>${bolded.slice(2)}</div>`;
      }
      return `<div>${bolded}</div>`;
    })
    .join('');
}

const ROUTES = {
  watch: '盯盘 · 看股',
  screener: '选股雷达',
  review: '复盘 · 计划',
  trade: '模拟与账本',
  settings: '模型与空间设置',
  actions: '今日待办',
  personal: '实盘交割记账',
  periodic: '周月总结',
  brief: '3 分钟今日简报',
};

let currentUser = null;
let currentAiQuota = null;
let csrfToken = null;
let sessionChecked = false;
let sessionPromise = null;
let redirectingToAuth = false;
let navGeneration = 0;
let toastTimer = null;

// 全局交互状态
let currentMode = 'swing';
let currentCode = 'sh.688256';
let currentPeriod = 'day';
let currentSubInd = 'vol';
let klineZoomCount = 75;
let railTab = 'watch';
let tradeTab = 'manual';
function defaultScreenerFilters() {
  return {
    industry: '',
    min_score: '',
    min_roe: '',
    max_pe: '',
    min_mv: '',
    max_mv: '',
    min_turnover: '',
    min_vol_ratio: '',
    above_ma20: false,
    exclude_st: false,
    exclude_bse: false,
    exclude_event_risk: false,
    enrich_bars: false,
  };
}
let screenerPool = 'hs300';
let screenerRating = 'all';
let screenerQuery = '';
let screenerLimit = 120;
let screenerSortBy = 'total_score';
let screenerSortDir = 'desc';
let screenerFilters = defaultScreenerFilters();
let screenerFilterOpen = null;
let restoreScreenerFocus = false;
let cachedHotPool = null;
let cachedBootstrap = null;
let cachedActiveBotCount = null;
let cachedQuantResearchPools = [];
let cachedQuantResearchSpan = null;
let cachedQuantResearchPoolSpans = {};
let cachedQuantResearchEtfSpan = null;
let cachedQuantHasPoolSpans = false;
let cachedAiPaidEngine = true;
let activeOrderDirty = false;
let aiRequestInFlight = 0;
const chatThreads = new Map();
let activeChartCleanup = null;

function normalizeCodeClient(raw) {
  const s = String(raw || '').trim().toLowerCase();
  if (/^(sh|sz|bj)\.\d{6}$/.test(s)) return s;
  const m = /^(sh|sz|bj)(\d{6})$/.exec(s);
  if (m) return `${m[1]}.${m[2]}`;
  if (/^\d{6}$/.test(s)) {
    if (s.startsWith('6') || s.startsWith('5')) return `sh.${s}`;
    if (s.startsWith('0') || s.startsWith('3') || s.startsWith('1')) return `sz.${s}`;
    if (s.startsWith('4') || s.startsWith('8') || s.startsWith('9')) return `bj.${s}`;
  }
  return s;
}

function isStarCode(raw) {
  const c = normalizeCodeClient(raw);
  return c.startsWith('sh.688') || c.startsWith('sh.689');
}

function isBseCode(raw) {
  return normalizeCodeClient(raw).startsWith('bj.');
}

function isEtfCode(raw) {
  const c = normalizeCodeClient(raw);
  return c.startsWith('sh.51') || c.startsWith('sh.56') || c.startsWith('sh.58') || c.startsWith('sz.15') || c.startsWith('sz.16');
}

function priceDigitsForCode(raw) {
  return isEtfCode(raw) ? 3 : 2;
}

function sortScreenerRows(rows, sortBy = 'total_score', sortDir = 'desc') {
  const dir = sortDir === 'asc' ? 1 : -1;
  return [...rows].sort((a, b) => {
    const av = a[sortBy];
    const bv = b[sortBy];
    const aValid = av !== null && av !== undefined && typeof av === 'number' && Number.isFinite(av);
    const bValid = bv !== null && bv !== undefined && typeof bv === 'number' && Number.isFinite(bv);
    if (aValid !== bValid) return aValid ? -1 : 1;
    if (aValid && av !== bv) return (av - bv) * dir;
    const scoreDiff = b.total_score - a.total_score;
    if (scoreDiff !== 0) return scoreDiff;
    return a.code.localeCompare(b.code);
  });
}

function validateOrderTicketInput({code, side, orderType, limitPriceRaw, quantityRaw, sellableQty = 0}) {
  const normCode = normalizeCodeClient(code);
  if (!normCode) {
    return {ok: false, field: 'code', message: '请先输入有效的 A 股代码'};
  }
  if (orderType === 'limit') {
    const priceStr = String(limitPriceRaw ?? '').trim();
    const price = Number(priceStr);
    if (!priceStr || !Number.isFinite(price) || price <= 0) {
      return {ok: false, field: 'price', message: '限价委托须填写大于 0 的委托价格'};
    }
  }
  const qtyStr = String(quantityRaw ?? '').trim();
  const qty = Number(qtyStr);
  if (!qtyStr || !Number.isInteger(qty) || qty <= 0) {
    return {ok: false, field: 'qty', message: '委托股数须为正整数'};
  }
  const star = isStarCode(normCode);
  const bse = isBseCode(normCode);
  if (side === 'buy') {
    if (star) {
      if (qty < 200) {
        return {ok: false, field: 'qty', message: '科创板买入至少 200 股起（超过 200 股可按 1 股递增）'};
      }
    } else if (bse) {
      if (qty < 100) {
        return {ok: false, field: 'qty', message: '北交所买入至少 100 股起（超过 100 股可按 1 股递增）'};
      }
    } else if (qty < 100 || qty % 100 !== 0) {
      return {ok: false, field: 'qty', message: '主板/创业板买入须为 100 股整数倍'};
    }
  } else if (side === 'sell') {
    const sellable = Math.max(0, Math.trunc(sellableQty));
    if (qty > sellable) {
      return {ok: false, field: 'qty', message: `超过当前可卖股数（可用 ${sellable} 股，T+1 当日买入需下一交易日可卖）`};
    }
    if (qty === sellable) {
      return {ok: true};
    }
    if (star) {
      if (qty < 200) {
        return {ok: false, field: 'qty', message: '科创板零股须一次性全部卖出，或至少委托 200 股'};
      }
    } else if (bse) {
      if (qty < 100) {
        return {ok: false, field: 'qty', message: '北交所零股须一次性全部卖出，或至少委托 100 股'};
      }
    } else if (qty % 100 !== 0) {
      return {ok: false, field: 'qty', message: '卖出非清仓委托须为 100 股整数倍'};
    }
  }
  return {ok: true};
}

function calcTradeFeeClient(codeRaw, side, amount) {
  const amt = Number(amount || 0);
  if (!Number.isFinite(amt) || amt <= 0) return 0;
  const code = normalizeCodeClient(codeRaw);
  const fen = Math.round(amt * 100);
  let fee = Math.max(500, Math.round(fen / 4000));
  if (!isEtfCode(code)) {
    fee += Math.round(fen / 100000);
    if (side === 'sell') fee += Math.round(fen / 2000);
  }
  return (side === 'sell' ? Math.min(fee, fen) : fee) / 100;
}

function calcOrderImpactPreview({
  code,
  industry = '—',
  side = 'buy',
  orderType = 'limit',
  price,
  quantity,
  isTradingHours = true,
  accountSummary = null,
  positions = [],
}) {
  const canon = normalizeCodeClient(code);
  const minLot = isStarCode(canon) ? 200 : 100;
  const refP = Number(price);
  const qty = (Number.isInteger(Number(quantity)) && Number(quantity) > 0) ? Number(quantity) : minLot;
  if (!canon || !Number.isFinite(refP) || refP <= 0 || !accountSummary) {
    return null;
  }
  const pDec = priceDigitsForCode(canon);
  const execPrice = Number(refP.toFixed(pDec));
  const notionalAmount = Number((execPrice * qty).toFixed(2));
  const estFee = calcTradeFeeClient(canon, side, notionalAmount);
  const bufferMult = (orderType === 'market' && !isTradingHours) ? 1.02 : 1.0;
  const freezeAmount = Number((execPrice * bufferMult * qty).toFixed(2));
  const freezeFee = calcTradeFeeClient(canon, side, freezeAmount);
  const cashRequired = side === 'buy' ? Number((freezeAmount + freezeFee).toFixed(2)) : 0;
  const immediateCost = side === 'buy' ? Number((notionalAmount + estFee).toFixed(2)) : 0;

  const availBefore = Number(Number(accountSummary.available_cash || 0).toFixed(2));
  const posList = Array.isArray(positions) ? positions : [];
  const heldPos = posList.find(p => normalizeCodeClient(p.code) === canon) || null;
  const availableCashAfter = side === 'buy'
    ? Number((availBefore - cashRequired).toFixed(2))
    : Number((availBefore + notionalAmount - estFee).toFixed(2));
  const affordable = side === 'buy'
    ? (availBefore + 1e-6 >= cashRequired)
    : Boolean(heldPos && Number(heldPos.sellable_qty || 0) >= qty);

  const normInd = raw => {
    const s = String(raw ?? '').trim();
    return (s && s !== '—') ? s : '未分类行业';
  };
  let targetIndustry = normInd(industry);
  let industryUnclassified = targetIndustry === '未分类行业' && !isEtfCode(canon);
  if (isEtfCode(canon) && targetIndustry === '未分类行业') {
    targetIndustry = '场内ETF';
  }

  const totalAssetsBefore = Number(Number(accountSummary.total_assets || 0).toFixed(2));
  const totalAssetsAfter = totalAssetsBefore > 0 ? Math.max(0, Number((totalAssetsBefore - estFee).toFixed(2))) : 0;

  let stockMvBefore = 0;
  const indMvBefore = Object.create(null);
  for (const p of posList) {
    const pCode = normalizeCodeClient(p.code);
    const pMv = Number(p.market_value || 0);
    let pInd = normInd(p.industry);
    if (isEtfCode(pCode) && pInd === '未分类行业') pInd = '场内ETF';
    if (pCode === canon) {
      stockMvBefore = pMv;
      if (targetIndustry === '未分类行业' && pInd !== '未分类行业') {
        targetIndustry = pInd;
        industryUnclassified = false;
      }
    }
    indMvBefore[pInd] = (indMvBefore[pInd] || 0) + pMv;
  }

  const deltaMv = side === 'buy' ? notionalAmount : -Math.min(stockMvBefore, notionalAmount);
  const stockMvAfter = Math.max(0, Number((stockMvBefore + deltaMv).toFixed(2)));
  const indMvAfter = {...indMvBefore};
  indMvAfter[targetIndustry] = Math.max(0, Number(((indMvAfter[targetIndustry] || 0) + deltaMv).toFixed(2)));

  const stockWeightBeforePct = totalAssetsBefore > 0 ? Number((stockMvBefore / totalAssetsBefore * 100).toFixed(1)) : 0;
  const stockWeightAfterPct = totalAssetsAfter > 0 ? Number((stockMvAfter / totalAssetsAfter * 100).toFixed(1)) : 0;
  const industryWeightBeforePct = totalAssetsBefore > 0 ? Number(((indMvBefore[targetIndustry] || 0) / totalAssetsBefore * 100).toFixed(1)) : 0;
  const industryWeightAfterPct = totalAssetsAfter > 0 ? Number(((indMvAfter[targetIndustry] || 0) / totalAssetsAfter * 100).toFixed(1)) : 0;

  let topIndustryAfter = targetIndustry;
  let topIndMv = 0;
  for (const [k, v] of Object.entries(indMvAfter)) {
    if (v > topIndMv) {
      topIndMv = v;
      topIndustryAfter = k;
    }
  }
  const topIndustryWeightAfterPct = (totalAssetsAfter > 0 && topIndMv > 0)
    ? Number((topIndMv / totalAssetsAfter * 100).toFixed(1))
    : 0;

  const warnings = [];
  if (side === 'buy' && !affordable) {
    warnings.push(`可用现金不足，差额 ${(cashRequired - availBefore).toFixed(2)} 元`);
  } else if (side === 'sell' && !affordable) {
    warnings.push('当前 T+1 可卖股数不足');
  }
  if (side === 'buy' && stockWeightAfterPct > 30) {
    warnings.push(`买入后单股仓位 ${stockWeightAfterPct.toFixed(1)}%（超 30% 集中度警戒）`);
  }
  if (side === 'buy' && !industryUnclassified && targetIndustry !== '场内ETF' && industryWeightAfterPct > 45) {
    warnings.push(`买入后「${targetIndustry}」行业占比 ${industryWeightAfterPct.toFixed(1)}%（注意板块共振）`);
  }
  if (industryUnclassified) {
    warnings.push('当前标的暂缺细分行业归属，按「未分类行业」单独计权');
  }
  if (accountSummary.valuation_degraded) {
    warnings.push('组合内含暂沿用上次确认价估值的持仓，占比为近似参考');
  }

  return {
    code: canon,
    side,
    orderType,
    quantity: qty,
    minLot,
    refPrice: execPrice,
    notionalAmount,
    estimatedFee: estFee,
    immediateCost,
    cashRequired,
    hasOffhoursBuffer: bufferMult > 1,
    affordable,
    availableCashBefore: availBefore,
    availableCashAfter,
    stockWeightBeforePct,
    stockWeightAfterPct,
    targetIndustry,
    industryUnclassified,
    industryWeightBeforePct,
    industryWeightAfterPct,
    topIndustryAfter,
    topIndustryWeightAfterPct,
    warnings,
  };
}

function normalizeDeepLinkRoute(rawHashStr, rawSearchStr, validRoutes = null) {
  const rawHash = String(rawHashStr || '').replace(/^#/, '');
  const [rawName, hashQuery] = rawHash.split('?');
  const params = new URLSearchParams(String(rawSearchStr || ''));
  if (hashQuery) {
    new URLSearchParams(hashQuery).forEach((v, k) => params.set(k, v));
  }
  if (!params.get('code') && params.get('stock')) {
    params.set('code', params.get('stock'));
  }
  if (params.get('code')) {
    const normC = normalizeCodeClient(params.get('code'));
    if (normC) params.set('code', normC);
  }
  const rawModeOrHorizon = (params.get('mode') || params.get('horizon') || '').trim().toLowerCase();
  let resolvedMode = null;
  if (rawModeOrHorizon === 'trend' || rawModeOrHorizon === '20' || rawModeOrHorizon === '60' || rawModeOrHorizon === '120') {
    resolvedMode = 'trend';
  } else if (rawModeOrHorizon === 'swing' || rawModeOrHorizon === '5' || rawModeOrHorizon === '10') {
    resolvedMode = 'swing';
  }
  const tabParam = (params.get('tab') || '').trim().toLowerCase();
  const alias = rawName === 'models' ? 'settings'
    : (rawName === 'trade' && (tabParam === 'real' || tabParam === 'personal')) ? 'personal'
    : rawName === 'account' ? 'trade'
    : (rawName === 'report' || rawName === 'backtest') ? 'watch'
    : rawName;
  const routeOk = validRoutes ? Object.hasOwn(validRoutes, alias) : ['watch', 'screener', 'review', 'trade', 'settings', 'actions', 'personal', 'periodic', 'brief'].includes(alias);
  const route = routeOk ? alias : 'watch';
  const autoOpenBacktest = rawName === 'backtest' || params.get('open_bt') === '1' || params.get('view') === 'backtest';
  return {
    route,
    rawAnchor: rawName || '',
    params,
    resolvedMode,
    requestedDate: (params.get('date') || '').trim().slice(0, 10) || null,
    requestedHorizon: (params.get('horizon') || '').trim() || null,
    requestedMethod: (params.get('method') || params.get('rule_version') || '').trim() || null,
    autoOpenBacktest,
  };
}

function classifyEventRadarState(events) {
  const ev = events && typeof events === 'object' ? events : {};
  const flags = Array.isArray(ev.risk_flags) ? ev.risk_flags.filter(Boolean) : [];
  const status = String(ev.fetch_status || 'ok').toLowerCase();
  if (flags.length > 0) {
    return {
      state: 'has_risk',
      tone: 'bear',
      isPartial: status === 'partial',
      badgeText: status === 'partial' ? '（部分事件子源未响应）' : '',
    };
  }
  if (status === 'failed') {
    return {
      state: 'failed',
      tone: 'watch',
      isPartial: false,
      badgeText: '⚠ 本次事件源未查成 · 暂不判定安全',
    };
  }
  if (status === 'partial') {
    return {
      state: 'partial',
      tone: 'watch',
      isPartial: true,
      badgeText: '⏳ 部分事件源未响应 · 暂不判定无雷',
    };
  }
  if (status === 'not_applicable') {
    return {
      state: 'not_applicable',
      tone: 'neutral',
      isPartial: false,
      badgeText: '场内标的免个股解禁/减持排雷',
    };
  }
  return {
    state: 'clean',
    tone: 'bull',
    isPartial: false,
    badgeText: '✓ 已核查近期无大额解禁 / 减持记录',
  };
}

function bootBundleInflightKey(code, period = 'day', mode = 'swing') {
  const norm = normalizeCodeClient(code || '');
  return `boot_bundle:${mode}:${period}:${norm}`;
}

function hasPendingEarlyBootForStock(code, period, mode, bootObj) {
  if (!bootObj || !bootObj.response || typeof bootObj.url !== 'string') return false;
  const prefix = '/api/v2/bootstrap?';
  if (!bootObj.url.startsWith(prefix)) return false;
  const q = new URLSearchParams(bootObj.url.slice(prefix.length));
  if (q.get('include_stock') !== '1') return false;
  if ((q.get('mode') || 'swing') !== mode) return false;
  if ((q.get('period') || 'day') !== period) return false;
  const bootCode = normalizeCodeClient(q.get('code') || '');
  const targetCode = normalizeCodeClient(code || '');
  return Boolean(bootCode && targetCode && bootCode === targetCode);
}

function shouldAllowHoverPrefetch({
  pointerType = '',
  sourceCapabilities = null,
  matchMedia = null,
  lastTouchAt = 0,
  now = Date.now(),
  touchCooldownMs = 1200,
} = {}) {
  if (pointerType && pointerType !== 'mouse') return false;
  if (sourceCapabilities && sourceCapabilities.firesTouchEvents) return false;
  if (lastTouchAt > 0 && now - lastTouchAt < touchCooldownMs) return false;
  return !matchMedia || matchMedia('(hover: hover) and (pointer: fine)').matches;
}

// 只忽略不展示的采集时钟。报价时间、核验证据、账户、提醒以及跨盘前的状态都参与比较。
function renderedOverview(overview) {
  if (!overview?.session) return overview;
  const {now, ...session} = overview.session;
  return {...overview, session, beforeOpen: session.state === 'closed' && now?.slice(11,16) < '09:30'};
}

function withoutFetchTime({fetched_at, ...data}) {
  return data;
}

function watchRenderSignature(boot, stockWs, user, routeCtx, archive) {
  const core = boot && {...boot, overview: renderedOverview(boot.overview)};
  const stock = {...stockWs, detail: withoutFetchTime(stockWs.detail)};
  return JSON.stringify([user, core, stock, routeCtx?.requestedDate, archive]);
}

function normalizeSessionForSignature(session) {
  if (!session || typeof session !== 'object') return session;
  // 去掉秒级跳动的 now，仅保留开盘前状态，避免后台刷新因时间戳变化触发整页重绘。
  const {now, ...rest} = session;
  return {...rest, beforeOpen: rest.state === 'closed' && String(now || '').slice(11, 16) < '09:30'};
}

function screenerRenderSignature({rows, generated_at, fetched_at, scan_id, ...rest}, user) {
  const normalized = rest.session ? {...rest, session: normalizeSessionForSignature(rest.session)} : rest;
  return JSON.stringify([user, normalized, rows.map(withoutFetchTime)]);
}

function reviewRenderSignature({checkup, overview, generated_at, fetched_at, ...rest}, user) {
  return JSON.stringify([user, rest, renderedOverview(overview), checkup?.map(withoutFetchTime)]);
}

function isControlDirty(el) {
  if (!el || el.disabled) return false;
  const tag = el.tagName;
  if (tag === 'INPUT') {
    const t = (el.type || '').toLowerCase();
    if (t === 'hidden' || t === 'submit' || t === 'button' || t === 'reset') return false;
    if (t === 'checkbox' || t === 'radio') return Boolean(el.checked) !== Boolean(el.defaultChecked);
    return el.value !== el.defaultValue;
  }
  if (tag === 'TEXTAREA') return el.value !== el.defaultValue;
  if (tag === 'SELECT') {
    const opts = el.options;
    if (!opts || !opts.length) return false;
    let hasDefault = false;
    for (let i = 0; i < opts.length; i++) {
      if (opts[i].defaultSelected) {
        hasDefault = true;
        if (!opts[i].selected) return true;
      }
    }
    return !hasDefault && el.selectedIndex > 0;
  }
  return false;
}

function hasDirtyScreenForm(screen) {
  for (const el of screen.querySelectorAll('form input, form textarea, form select, #screener-filter-q, .ac-rule input')) {
    if (isControlDirty(el)) return true;
  }
  return false;
}

// 关键价位相对现价的涨跌空间；价位或现价缺失、非正数时返回空串，避免 NaN/Infinity 文案。
function levelDistancePct(levelPrice, currentPrice) {
  const rawLv = typeof levelPrice === 'string' ? levelPrice.trim() : levelPrice;
  const rawPx = typeof currentPrice === 'string' ? currentPrice.trim() : currentPrice;
  if (rawLv === null || rawLv === undefined || rawLv === '') return '';
  if (rawPx === null || rawPx === undefined || rawPx === '') return '';
  const lv = Number(rawLv);
  const px = Number(rawPx);
  if (!Number.isFinite(lv) || !Number.isFinite(px) || lv <= 0 || px <= 0) return '';
  const pct = Math.round((lv / px - 1) * 1000) / 10;
  if (pct === 0) return '0.0%';
  return `${pct > 0 ? '+' : ''}${pct.toFixed(1)}%`;
}

// 键盘快捷键门控：输入态、组合键、模态框/原生 dialog 打开时一律不拦截；Enter 命中原生可交互元素时交还浏览器。
function shortcutKeyAllowed(ev, state) {
  if (!ev || ev.defaultPrevented) return false;
  if (ev.isComposing || ev.keyCode === 229) return false;
  if (ev.ctrlKey || ev.metaKey || ev.altKey) return false;
  const s = state || {};
  const tag = String(s.tagName || '').toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return false;
  if (s.isContentEditable) return false;
  if (s.modalOpen || s.dialogOpen) return false;
  if (s.guideOpen) return false;
  if (ev.key === 'Enter' && s.interactive) return false;
  return true;
}

function resolveKeyboardShortcut(ev, state) {
  if (!shortcutKeyAllowed(ev, state)) return null;
  const s = state || {};
  const key = ev.key;
  let action = null;
  if (key === '?') action = 'help.open';
  else if (s.route === 'screener') {
    if (key === 'j' || key === 'ArrowDown') action = 'screener.next';
    else if (key === 'k' || key === 'ArrowUp') action = 'screener.prev';
    else if (key === 'Enter') action = 'screener.open';
    else if (key === 'f') action = 'screener.watch';
    else if (key === 'c') action = 'screener.compare';
    else if (key === 'p') action = 'screener.plan';
  } else if (s.route === 'watch') {
    if (key === '[') action = 'watch.prev';
    else if (key === ']') action = 'watch.next';
    else if (key === 'f') action = 'watch.watch';
  }
  if (action && ev.repeat && !['screener.next', 'screener.prev', 'watch.prev', 'watch.next'].includes(action)) return null;
  return action;
}

function isPlanBuyDirection(dir) {
  return dir === 'buy_dip' || dir === 'buy_breakout';
}

function planQtyConstraint(code, dir) {
  if (!isPlanBuyDirection(dir)) {
    return {min: '1', step: '1'};
  }
  const star = isStarCode(code);
  const bse = isBseCode(code);
  return {
    min: star ? '200' : '100',
    step: (star || bse) ? '1' : '100',
  };
}

// 客户端内存 SWR 缓存（6s 内新鲜直出，6s–60s 秒开直出并静默后台刷新，写操作立即失效）
const SWR_FRESH_MS = 6000;
const SWR_STALE_MS = 60000;
const HOVER_PREFETCH_MS = 140;
const MAX_PREFETCH_INFLIGHT = 2;
const SCREENER_FIRST_BATCH_DESKTOP = 10;
const SCREENER_FIRST_BATCH_MOBILE = 6;
const SCREENER_CHUNK_SIZE = 24;
const swrCache = new Map();
const inflightGets = new Map();
const pkCompareMap = new Map();
let prefetchInflightCount = 0;
let cachedPriceAlerts = [];
let showKlineLevels = true;
let watchRailFilter = 'all';
let cacheEpoch = 0;
let bootRequestSeq = 0;
const appliedBootSeq = new Map();
let pendingWatchFocus = null;
let watchRailReturn = null;
let lastRenderedRoute = null;
let lastWatchMountedCode = null;
let screenerFrame = null;

function cancelScreenerChunkRender() {
  if (screenerFrame !== null) cancelAnimationFrame(screenerFrame);
  screenerFrame = null;
}

function appendScreenerRows(tbody, seq, rows, start, renderRow) {
  cancelScreenerChunkRender();
  if (start >= rows.length) return;
  const flush = () => {
    screenerFrame = null;
    if (seq !== navGeneration || !tbody.isConnected) return;
    const end = Math.min(rows.length, start + SCREENER_CHUNK_SIZE);
    let html = '';
    for (; start < end; start++) html += renderRow(rows[start], start);
    tbody.insertAdjacentHTML('beforeend', html);
    if (start < rows.length) screenerFrame = requestAnimationFrame(flush);
  };
  // 首次回调仍在绘制前。先让首批显示，再从下一帧开始补榜。
  screenerFrame = requestAnimationFrame(() => {
    screenerFrame = null;
    if (seq !== navGeneration || !tbody.isConnected) return;
    screenerFrame = requestAnimationFrame(flush);
  });
}

function sameWatchSnapshot(prev, next) {
  return Boolean(prev && prev.boot === next.boot && prev.epoch === next.epoch && prev.userId === next.userId
    && prev.deepLinkBannerHtml === next.deepLinkBannerHtml && prev.degradedBannerHtml === next.degradedBannerHtml);
}

function syncGlobalPriceAlertsBadge(alerts) {
  if (Array.isArray(alerts)) {
    cachedPriceAlerts = alerts.slice();
  }
  const badge = byId('alerts-center-badge');
  const btn = byId('alerts-center-btn');
  if (!badge) return;
  const triggeredCnt = cachedPriceAlerts.filter(a => a.status === 'triggered').length;
  const activeCnt = cachedPriceAlerts.filter(a => a.status === 'active').length;
  const displayCnt = triggeredCnt > 0 ? triggeredCnt : activeCnt;
  if (displayCnt > 0) {
    badge.textContent = displayCnt > 99 ? '99+' : String(displayCnt);
    badge.classList.toggle('triggered', triggeredCnt > 0);
    badge.hidden = false;
    if (btn) {
      btn.title = triggeredCnt > 0
        ? `${triggeredCnt} 条已触发，${activeCnt} 条待触发`
        : `${activeCnt} 条到价提醒待触发`;
    }
  } else {
    badge.textContent = '';
    badge.classList.remove('triggered');
    badge.hidden = true;
    if (btn) btn.title = '全部盯盘到价提醒';
  }
}

const bootCacheKey = mode => `bootstrap:${mode}`;
function normalizeWatchRefPool(pool) {
  const p = String(pool || '').trim().toLowerCase();
  return (p === 'csi800' || p === 'zz500') ? p : '';
}
function resolveWatchRefPool(params, targetCode) {
  const explicit = normalizeWatchRefPool(params && typeof params.get === 'function' ? (params.get('pool') || '') : '');
  if (explicit) return explicit;
  if (screenerReturn && normalizeCodeClient(screenerReturn.code || '') === normalizeCodeClient(targetCode || '')) {
    return normalizeWatchRefPool(screenerReturn.pool || '');
  }
  return '';
}
const stockCacheKey = (code, period, mode, pool = '') => {
  const refPool = normalizeWatchRefPool(pool);
  return refPool ? `stock:${code}:${period}:${mode}:${refPool}` : `stock:${code}:${period}:${mode}`;
};

function formatAlphaTipText(item) {
  if (!item || (!item.alpha_grade && item.alpha_percentile == null)) return '';
  const poolLbl = item.alpha_pool_label ? `${item.alpha_pool_label}全池` : '全池';
  const hasSec = item.sector_ranked === true && item.sector_percentile !== null && item.sector_percentile !== undefined && Number.isFinite(Number(item.sector_percentile));
  const peerNote = hasSec
    ? `所属行业有效同行 ${item.sector_peer_count || '≥3'} 只，并列展示同业前百分比`
    : '所属行业有效同行不足 3 只或缺少行业分类，不冒充同业排名';
  return `截面阿尔法分级（按${poolLbl}综合盈利质量、估值、拥挤度与隔夜动量分位）：Alpha A=全池前20%，B=前45%，C=前75%，D=后25%（ST股固定D）；${peerNote}。`;
}

function formatAlphaRankTail(item, {includeTipButton = true} = {}) {
  if (!item) return '';
  const poolLbl = item.alpha_pool_label ? `${item.alpha_pool_label}全池` : '全池';
  const hasPoolPct = item.alpha_percentile !== null && item.alpha_percentile !== undefined && Number.isFinite(Number(item.alpha_percentile));
  const poolTop = hasPoolPct ? Math.max(1, Math.round(100 - Number(item.alpha_percentile))) : null;
  const hasSec = item.sector_ranked === true && item.sector_percentile !== null && item.sector_percentile !== undefined && Number.isFinite(Number(item.sector_percentile));
  const secTop = hasSec ? Math.max(1, Math.round(100 - Number(item.sector_percentile))) : null;
  const parts = [];
  if (item.is_st) {
    parts.push('ST风险降级');
  } else {
    if (poolTop !== null) parts.push(`${poolLbl}前 ${poolTop}%`);
    if (secTop !== null) parts.push(`同业前 ${secTop}%`);
  }
  const tail = parts.length ? ` · ${escapeHtml(parts.join(' · '))}` : '';
  if (!includeTipButton) return tail;
  const tip = escapeHtml(formatAlphaTipText(item));
  return `${tail}<button type="button" class="alpha-tip-btn" data-alpha-tip="${tip}" title="${tip}" aria-label="查看Alpha分级说明" style="background:none;border:0;padding:0 0 0 4px;margin:0;color:inherit;font:inherit;cursor:pointer;opacity:.82">ⓘ</button>`;
}
function screenerFiltersSig(f) {
  const obj = f || {};
  return [
    obj.industry || '',
    obj.min_score ?? '',
    obj.min_roe ?? '',
    obj.max_pe ?? '',
    obj.min_mv ?? '',
    obj.max_mv ?? '',
    obj.min_turnover ?? '',
    obj.min_vol_ratio ?? '',
    obj.above_ma20 ? '1' : '0',
    obj.exclude_st ? '1' : '0',
    obj.exclude_bse ? '1' : '0',
    obj.exclude_event_risk ? '1' : '0',
    obj.enrich_bars ? '1' : '0',
  ].join('|');
}
const screenerCacheKey = (pool, mode, rating, q = '', limit = 120, sortBy = 'total_score', sortDir = 'desc', filters = null) => (
  `screener:${pool}:${mode}:${rating}:${q}:${limit}:${sortBy}:${sortDir}:${screenerFiltersSig(filters)}`
);
const reviewCacheKey = (mode, reqDate = '') => `review:${mode}:${(reqDate || '').trim()}`;

function readCache(key) {
  const entry = swrCache.get(key);
  if (!entry) return null;
  const age = Date.now() - entry.ts;
  if (age >= SWR_STALE_MS) {
    swrCache.delete(key);
    return null;
  }
  return {data: entry.data, fresh: age < SWR_FRESH_MS};
}

function writeCache(key, data, ts = Date.now()) {
  if (!swrCache.has(key) && swrCache.size >= 128) {
    const oldest = swrCache.keys().next().value;
    if (oldest !== undefined) swrCache.delete(oldest);
  }
  swrCache.set(key, {data, ts});
}

function invalidateDataCache() {
  if (typeof HithinkView !== 'undefined') HithinkView.invalidateCache();
  cacheEpoch += 1;
  swrCache.clear();
  appliedBootSeq.clear();
  inflightGets.clear();
  cachedHotPool = null;
  cachedBootstrap = null;
}

function resetClientSessionState() {
  Tonight.clear();
  if (typeof HithinkView !== 'undefined') HithinkView.clear();
  SelectionLab.reset();
  ActionCenter.resetList();
  clearTimeout(screenerSearchTimer);
  resetScreener();
  screenerPool = 'hs300';
  navGeneration += 1;
  cancelScreenerChunkRender();
  reviewOrderOrigin = null;
  pendingWatchFocus = null;
  watchRailReturn = null;
  lastRenderedRoute = null;
  lastWatchMountedCode = null;
  PeriodicReview.reset();
  Guide.stop(false);
  Onboarding.reset();
  invalidateDataCache();
  chatThreads.clear();
  pkCompareMap.clear();
  lastFastScores.clear();
  cachedPriceAlerts = [];
  syncGlobalPriceAlertsBadge([]);
  watchRailFilter = 'all';
  currentUser = null;
  currentAiQuota = null;
  csrfToken = null;
  sessionChecked = false;
  sessionPromise = null;
  cachedActiveBotCount = null;
  cachedQuantResearchPools = [];
  cachedQuantResearchSpan = null;
  cachedQuantResearchPoolSpans = {};
  cachedQuantResearchEtfSpan = null;
  cachedQuantHasPoolSpans = false;
  cachedAiPaidEngine = true;
  activeOrderDirty = false;
  aiRequestInFlight = 0;
  closeActionModals();
  closeGuideModal();
  const screen = byId('screen');
  if (screen) {
    screen._watchShell = null;
    screen.classList.remove('watch-switching');
    screen.replaceChildren();
  }
  byId('workspace-tools')?.replaceChildren();
  const badge = byId('user-badge');
  if (badge) {
    badge.textContent = '';
    badge.hidden = true;
  }
  const logoutBtn = byId('logout-btn');
  if (logoutBtn) logoutBtn.hidden = true;
}

function logBackgroundWarning(err) {
  if (!redirectingToAuth && typeof console !== 'undefined' && console.debug) {
    console.debug('[guanshi-swr]', err);
  }
}

function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—';
  return Number(v).toFixed(digits);
}

function fmtPct(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—';
  const n = Number(v);
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`;
}

const CNY_NUMBER_FMT = new Intl.NumberFormat('zh-CN', {
  style: 'currency',
  currency: 'CNY',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function fmtMoney(v) {
  if (v === null || v === undefined) return '—';
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isNaN(n) ? '—' : CNY_NUMBER_FMT.format(n);
}

// 记录选股榜/自选栏最近看到的盘口快评分，进入个股 K 线深评页时用于解释分差。
const lastFastScores = new Map();

function recordFastScore(mode, code, totalScore, ratingLabel) {
  const norm = normalizeCodeClient(code || '');
  const scoreNum = Number(totalScore);
  if (!norm || !Number.isFinite(scoreNum) || !ratingLabel) return;
  lastFastScores.set(`${mode || currentMode}:${norm}`, {
    total_score: Math.round(scoreNum),
    rating_label: String(ratingLabel),
  });
}

const CSRC_INDUSTRY_SHORT_MAP = {
  A01: '农业', A02: '林业', A03: '畜牧业', A04: '渔业', A05: '农林牧渔服务',
  B06: '煤炭开采', B07: '油气开采', B08: '黑色矿采', B09: '有色矿采', B10: '非金属矿', B11: '采矿辅助',
  C13: '农副食品', C14: '食品制造', C15: '酒水饮料', C17: '纺织', C18: '服装服饰',
  C22: '造纸', C23: '印刷包装', C25: '石油化工', C26: '化工制品', C27: '医药制造', C28: '化学纤维',
  C29: '橡胶塑料', C30: '建材水泥', C31: '钢铁冶炼', C32: '有色金属', C33: '金属制品',
  C34: '通用设备', C35: '专用设备', C36: '汽车制造', C37: '交运军工设备', C38: '电气设备',
  C39: '电子通信', C40: '仪器仪表', C41: '其他制造',
  D44: '电力热力', D45: '燃气供应', D46: '水务环保',
  E47: '房屋建筑', E48: '基建工程', E49: '建筑安装', E50: '建筑装饰',
  F51: '商业贸易', F52: '零售百货',
  G53: '铁路运输', G54: '公路运输', G55: '航运港口', G56: '航空机场', G58: '仓储物流', G59: '快递物流', G60: '邮政快递',
  H61: '酒店住宿', H62: '餐饮',
  I63: '电信运营', I64: '互联网服务', I65: '软件信息',
  J66: '银行金融', J67: '证券资本', J68: '保险', J69: '多元金融',
  K70: '房地产', L71: '租赁', L72: '商务服务', M73: '科研研发', M74: '技术服务',
  N77: '生态环保', N78: '公用设施', P83: '教育', Q84: '医疗服务',
  R86: '新闻出版', R87: '影视传媒', R88: '文化娱乐', R89: '体育', S90: '综合',
};

function formatIndustryDisplay(raw) {
  const s = String(raw ?? '').trim();
  if (!s || s === '—') return '—';
  const m = /^([A-Z]\d{2})\s*(.*)$/.exec(s);
  if (m) {
    if (CSRC_INDUSTRY_SHORT_MAP[m[1]]) return CSRC_INDUSTRY_SHORT_MAP[m[1]];
    const rest = m[2].trim();
    if (rest) {
      return rest
        .replace(/(生产和供应业|和其他电子设备制造业|和器材制造业|和洗选业|和压延加工业|和化学制品制造业|制造业|服务业|业)$/, '')
        .slice(0, 8) || rest.slice(0, 8);
    }
  }
  return s;
}

function formatShareLotsText(code, qty) {
  const n = Number(qty);
  if (!Number.isInteger(n) || n <= 0) return '';
  if (n % 100 === 0) return `${n / 100} 手`;
  if (isStarCode(code) && n >= 200) return `${(n / 100).toFixed(2).replace(/\.?0+$/, '')} 手 · 科创逐股`;
  if (isBseCode(code) && n >= 100) return `${(n / 100).toFixed(2).replace(/\.?0+$/, '')} 手 · 北交逐股`;
  return `${n} 股（非整手）`;
}

function signClass(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return 'flat';
  const n = Number(v);
  if (n > 0) return 'up';
  if (n < 0) return 'down';
  return 'flat';
}

function showToast(msg) {
  const el = byId('toast');
  if (!el) return;
  clearTimeout(toastTimer);
  el.textContent = msg;
  el.hidden = false;
  toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
}

function displayError(err) {
  return err instanceof Error ? err.message : String(err);
}

function parseRoute() {
  return normalizeDeepLinkRoute(location.hash, location.search, ROUTES);
}

function navigateTo(route, extraParams = {}) {
  const q = new URLSearchParams(extraParams);
  const qs = q.toString();
  location.hash = qs ? `#${route}?${qs}` : `#${route}`;
}

function redirectToAuth() {
  if (redirectingToAuth) return;
  redirectingToAuth = true;
  const next = encodeURIComponent(location.pathname + location.search + location.hash);
  location.replace('/auth.html?next=' + next);
}

function takeEarlyBootResponse(url) {
  const boot = window.__guanshiBoot;
  if (!boot || boot.url !== url || !boot.response) return null;
  const pending = boot.response;
  boot.url = null;
  boot.response = null;
  return pending;
}

async function api(url, method = 'GET', body = undefined) {
  const headers = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (csrfToken && (method === 'POST' || method === 'DELETE')) {
    headers['X-CSRF-Token'] = csrfToken;
  }
  const earlyRes = method === 'GET' && body === undefined ? takeEarlyBootResponse(url) : null;
  const res = earlyRes
    ? await earlyRes
    : await fetch(url, {
        method,
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
        cache: 'no-store',
      });
  if (res.status === 401) {
    resetClientSessionState();
    redirectToAuth();
    throw new Error('登录状态已过期，正在跳转登录页…');
  }
  const ct = res.headers.get('content-type') || '';
  const payload = ct.includes('application/json') ? await res.json() : null;
  if (!res.ok) {
    if (payload && payload.ai_quota) {
      syncAiQuota(payload.ai_quota);
    }
    throw Object.assign(new Error(payload && payload.error ? payload.error : `请求失败 (${res.status})`), {status: res.status});
  }
  if ((method === 'POST' || method === 'DELETE') && !['/api/auth/onboarding', '/api/v2/quant/selection'].includes(url)) {
    invalidateDataCache();
  }
  return payload;
}

function fetchCached(key, url, onStore) {
  const inflight = inflightGets.get(key);
  if (inflight) return inflight;
  const epoch = cacheEpoch;
  const req = api(url).then(data => {
    if (epoch === cacheEpoch) {
      const ts = Date.now();
      if (onStore) onStore(data, ts);
      else writeCache(key, data, ts);
    }
    return data;
  }).finally(() => {
    if (inflightGets.get(key) === req) {
      inflightGets.delete(key);
    }
  });
  inflightGets.set(key, req);
  return req;
}

function storeBootstrapPayload(boot, requestedCode, period, mode, ts, requestSeq) {
  // 不同股票的组合请求共享同一模式的账户摘要。先发后到的包不能覆盖已应用的新快照。
  if (requestSeq < (appliedBootSeq.get(mode) || 0)) return;
  appliedBootSeq.set(mode, requestSeq);
  const bootCore = {
    overview: boot.overview,
    watchlist: boot.watchlist,
    account: boot.account,
    price_alerts: Array.isArray(boot.price_alerts) ? boot.price_alerts : [],
    llm: boot.llm,
  };
  if (mode === currentMode) {
    cachedBootstrap = bootCore;
    syncGlobalPriceAlertsBadge(bootCore.price_alerts);
  }
  writeCache(bootCacheKey(mode), bootCore, ts);
  // 看盘摘要保留原始归档，交易页从 /account 读取按指数日线对齐的曲线。
  swrCache.delete('account');
  if (boot.stock) {
    const canonCode = boot.stock.detail.code;
    if (boot.stock.unavailable) {
      swrCache.delete(stockCacheKey(canonCode, period, mode));
      return bootCore;
    }
    writeCache(stockCacheKey(canonCode, period, mode), boot.stock, ts);
    if (requestedCode && requestedCode !== canonCode) {
      writeCache(stockCacheKey(requestedCode, period, mode), boot.stock, ts);
    }
  }
  return bootCore;
}

function storeStockPayload(stockWs, requestedCode, period, mode, ts = Date.now(), pool = '') {
  const canonCode = stockWs.detail.code;
  if (stockWs.unavailable) {
    swrCache.delete(stockCacheKey(canonCode, period, mode, pool));
    return;
  }
  writeCache(stockCacheKey(canonCode, period, mode, pool), stockWs, ts);
  if (requestedCode && requestedCode !== canonCode) {
    writeCache(stockCacheKey(requestedCode, period, mode, pool), stockWs, ts);
  }
}

function fetchStockWorkspaceDirect(code, period, mode, pool = '') {
  const normCode = normalizeCodeClient(code);
  const refPool = normalizeWatchRefPool(pool);
  const key = stockCacheKey(normCode, period, mode, refPool);
  const q = new URLSearchParams({code: normCode, period, mode});
  if (refPool) q.set('pool', refPool);
  const url = '/api/v2/stock?' + q;
  return fetchCached(key, url, (ws, ts) => storeStockPayload(ws, normCode, period, mode, ts, refPool));
}

function fetchStockWorkspace(code, period, mode, pool = '') {
  const normCode = normalizeCodeClient(code);
  const refPool = normalizeWatchRefPool(pool);
  if (refPool) {
    return fetchStockWorkspaceDirect(normCode, period, mode, refPool);
  }
  const key = stockCacheKey(normCode, period, mode);
  const existingStock = inflightGets.get(key);
  if (existingStock) return existingStock;
  // 复用同股同周期同模式在途 bootstrap 聚合请求，失败或返回标的缺失时自动回退直连 /api/v2/stock
  const bundleKey = bootBundleInflightKey(normCode, period, mode);
  const bundleInflight = inflightGets.get(bundleKey);
  if (bundleInflight) {
    const epoch = cacheEpoch;
    return bundleInflight.then(rawBoot => {
      if (redirectingToAuth || epoch !== cacheEpoch) throw new Error('账户数据已更新，请重新查看行情');
      const bundledStock = rawBoot && rawBoot.stock;
      if (
        bundledStock
        && bundledStock.detail
        && normalizeCodeClient(bundledStock.detail.code) === normCode
      ) {
        return bundledStock;
      }
      return fetchStockWorkspaceDirect(normCode, period, mode);
    }, err => {
      if (redirectingToAuth || epoch !== cacheEpoch) throw err;
      return fetchStockWorkspaceDirect(normCode, period, mode);
    });
  }
  return fetchStockWorkspaceDirect(normCode, period, mode);
}

function prefetchStock(code, period = currentPeriod, mode = currentMode, needsBoot = true) {
  const normCode = normalizeCodeClient(code);
  if (!normCode || redirectingToAuth) return;
  // 没有看盘摘要时点击必须走组合请求，悬停不另取同股、更不提前触发账户处理。
  if (needsBoot && !readCache(bootCacheKey(mode))) return;
  const key = stockCacheKey(normCode, period, mode);
  const hit = readCache(key);
  if (
    (hit && hit.fresh)
    || inflightGets.has(key)
    || inflightGets.has(bootBundleInflightKey(normCode, period, mode))
    || hasPendingEarlyBootForStock(normCode, period, mode, window.__guanshiBoot)
  ) {
    return;
  }
  // 限制悬停预取并发数，避免快速划过选股表时占满 HTTP/1.1 连接池拖慢真实点击跳转
  if (prefetchInflightCount >= MAX_PREFETCH_INFLIGHT) return;
  prefetchInflightCount += 1;
  fetchStockWorkspace(normCode, period, mode)
    .catch(logBackgroundWarning)
    .finally(() => {
      prefetchInflightCount = Math.max(0, prefetchInflightCount - 1);
    });
}

// 未启用本机观测时，首屏和手动文件核对均不增加资源请求。
const researchAssets = new Map();
function loadResearchAsset(file) {
  if (!researchAssets.has(file)) {
    const task = new Promise((resolve, reject) => {
      const style = file.endsWith('.css');
      const el = document.createElement(style ? 'link' : 'script');
      if (style) {
        el.rel = 'stylesheet';
        el.href = file;
      } else el.src = file;
      el.onload = () => resolve();
      el.onerror = () => {
        researchAssets.delete(file);
        el.remove();
        reject(new Error('本机研究组件加载失败'));
      };
      document.head.appendChild(el);
    });
    researchAssets.set(file, task);
  }
  return researchAssets.get(file);
}

async function readLocalResearch() {
  const files = ['hithink_portfolio.css', 'hithink_research.css', 'hithink_portfolio.js', 'hithink_research.js'];
  const [data] = await Promise.all([api('/api/v2/hithink/brief'), ...files.map(loadResearchAsset)]);
  return data;
}

function ensureSession() {
  if (sessionChecked) return Promise.resolve(true);
  if (sessionPromise) return sessionPromise;
  sessionPromise = (async () => {
    try {
      if (location.protocol === 'file:') {
        sessionChecked = true;
        return true;
      }
      const boot = window.__guanshiBoot;
      const earlySession = boot && boot.session ? boot.session : null;
      if (boot) boot.session = null;
      const res = earlySession
        ? await earlySession
        : await fetch('/api/auth/session', {cache: 'no-store'});
      if (!res.ok) {
        throw new Error(`会话校验暂时不可用 (${res.status})`);
      }
      const ct = res.headers.get('content-type') || '';
      if (!ct.includes('application/json')) {
        throw new Error('会话校验返回格式异常，请稍后重试');
      }
      const session = await res.json();
      sessionChecked = true;
      if (session.auth_required && !session.authenticated) {
        redirectToAuth();
        return false;
      }
      if (session.authenticated && session.user) {
        currentUser = session.user;
        csrfToken = session.csrf_token || null;
        const badge = byId('user-badge');
        const logoutBtn = byId('logout-btn');
        if (badge) {
          const roleTag = currentUser.role === 'admin' ? '<span class="user-role-tag">管理员</span>' : '';
          badge.innerHTML = `${escapeHtml(currentUser.display_name)}${roleTag}`;
          badge.title = `${currentUser.display_name} (${currentUser.email})`;
          badge.hidden = false;
        }
        if (logoutBtn) logoutBtn.hidden = false;
      }
      if (session.hithink_local && typeof HithinkView !== 'undefined') {
        HithinkView.enableCache(readLocalResearch, currentUser?.id ?? null);
      }
      Onboarding.start(session);
      return true;
    } finally {
      if (!sessionChecked) sessionPromise = null;
    }
  })();
  return sessionPromise;
}

/* 主题切换 */
function syncThemeButton() {
  const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  const icon = byId('theme-icon');
  icon?.setAttribute('href', theme === 'dark' ? '#i-sun' : '#i-moon');
  byId('theme-toggle')?.setAttribute('aria-pressed', String(theme === 'dark'));
}

function initThemeToggle() {
  syncThemeButton();
  const btn = byId('theme-toggle');
  if (!btn) return;
  btn.onclick = () => {
    const cur = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
    const next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    try { localStorage.setItem('guanshi_theme', next); } catch (_) {}
    syncThemeButton();
    window.dispatchEvent(new CustomEvent('guanshi-theme-change'));
  };
}

const MODAL_IDS = ['guide-modal', 'onboard-modal', 'bt-modal', 'plan-modal', 'quant-bt-modal', 'quant-bot-modal', 'import-choice', 'import-pos-modal', 'price-alert-modal', 'adjust-pos-modal', 'pk-modal', 'kb-help-modal'];
const modalReturnFocus = new WeakMap();
const modalCloseHooks = new WeakMap();

function getTopOpenModal() {
  for (let i = MODAL_IDS.length - 1; i >= 0; i--) {
    const el = byId(MODAL_IDS[i]);
    if (el && !el.hidden) return el;
  }
  return null;
}

function hasOpenModal() {
  return getTopOpenModal() !== null
    || Boolean(byId('quick-dialog')?.open)
    || Boolean(byId('quant-copy-dialog')?.open);
}

function isInteractiveKeyTarget(el) {
  return Boolean(el && el.nodeType === 1 && el.closest && el.closest('a, button, summary, [role="button"]'));
}

function visibleScreenerRows() {
  return Array.from(document.querySelectorAll('#screener-tbody tr.gs-candidate'));
}

// j/k 切行后高亮股票代码；后台刷新重绘时据此恢复 .kb-active，避免 Enter/f/c/p 丢失目标。
let screenerKbActiveCode = '';

function setScreenerKbRow(row) {
  // 切行时主动释放旧按钮焦点，避免随后按 Enter 误触上一行的原生按钮或弹窗。
  const active = document.activeElement;
  if (active && isInteractiveKeyTarget(active) && typeof active.blur === 'function') active.blur();
  for (const r of visibleScreenerRows()) {
    const on = r === row;
    r.classList.toggle('kb-active', on);
    if (on) r.setAttribute('data-kb-active', '1');
    else r.removeAttribute('data-kb-active');
  }
  if (row) {
    const codeEl = row.querySelector('[data-pk-toggle], [data-watch-toggle], a[href^="#watch?code="]');
    const code = row.dataset.code
      || (codeEl && (codeEl.dataset.pkToggle || codeEl.dataset.watchToggle
        || (codeEl.getAttribute('href') || '').replace(/^#watch\?code=/, ''))) || '';
    if (code) screenerKbActiveCode = decodeURIComponent(code);
  }
  if (row && typeof row.scrollIntoView === 'function') row.scrollIntoView({block: 'nearest'});
}

function openKbHelpModal() {
  const modal = byId('kb-help-modal');
  if (!modal) return;
  openModalEl(modal, byId('kb-help-close'));
}

function buildKeyboardShortcutState(ev, route = '') {
  const active = document.activeElement;
  const target = ev.target && ev.target.nodeType === 1 ? ev.target : active;
  const editableSel = '[contenteditable=""], [contenteditable="true"], [contenteditable="plaintext-only"]';
  const tagName = (active && active.tagName) || (target && target.tagName) || '';
  const isContentEditable = Boolean(
    (active && active.isContentEditable) || (target && target.isContentEditable)
    || (active && active.closest && active.closest(editableSel))
    || (target && target.closest && target.closest(editableSel))
  );
  return {
    tagName,
    isContentEditable,
    modalOpen: hasOpenModal(),
    dialogOpen: Boolean(document.querySelector('dialog[open]')),
    guideOpen: (typeof Guide !== 'undefined' && Boolean(Guide && typeof Guide.active === 'function' && Guide.active()))
      || Boolean(byId('term-explanation')),
    interactive: isInteractiveKeyTarget(active) || isInteractiveKeyTarget(target),
    route,
  };
}

function handleKeyboardShortcut(ev) {
  const active = document.activeElement;
  const state = buildKeyboardShortcutState(ev, parseRoute().route);
  const action = resolveKeyboardShortcut(ev, state);
  if (!action) return;
  if (action === 'help.open') {
    ev.preventDefault();
    openKbHelpModal();
    return;
  }
  if (action === 'screener.next' || action === 'screener.prev') {
    const rows = visibleScreenerRows();
    if (!rows.length) return;
    ev.preventDefault();
    const cur = rows.findIndex(r => r.classList.contains('kb-active'));
    const delta = action === 'screener.next' ? 1 : -1;
    const next = cur < 0 ? (delta > 0 ? 0 : rows.length - 1) : (cur + delta + rows.length) % rows.length;
    setScreenerKbRow(rows[next]);
    return;
  }
  if (action === 'screener.open') {
    const row = document.querySelector('#screener-tbody tr.gs-candidate.kb-active');
    const link = row && row.querySelector('a[href^="#watch"]');
    if (!link) return;
    ev.preventDefault();
    link.click();
    return;
  }
  if (action === 'screener.watch' || action === 'screener.compare' || action === 'screener.plan') {
    const row = document.querySelector('#screener-tbody tr.gs-candidate.kb-active');
    if (!row) return;
    const sel = action === 'screener.watch' ? '[data-watch-toggle]' : (action === 'screener.compare' ? '[data-pk-toggle]' : '[data-sc-plan]');
    const btn = row.querySelector(sel);
    if (!btn) return;
    ev.preventDefault();
    btn.click();
    return;
  }
  if (action === 'watch.prev' || action === 'watch.next') {
    const items = Array.from(document.querySelectorAll('#watch-rail-list [data-pick-code]')).filter(el => el.offsetParent !== null);
    if (!items.length) return;
    ev.preventDefault();
    const curCode = normalizeCodeClient(currentCode || '');
    const curIdx = items.findIndex(el => normalizeCodeClient(el.dataset.pickCode || '') === curCode);
    const delta = action === 'watch.next' ? 1 : -1;
    const next = curIdx < 0 ? (delta > 0 ? 0 : items.length - 1) : (curIdx + delta + items.length) % items.length;
    items[next].click();
    return;
  }
  if (action === 'watch.watch') {
    const btn = byId('toggle-watch-btn');
    if (!btn || btn.disabled) return;
    ev.preventDefault();
    btn.click();
  }
}

function openModalEl(modal, focusTarget = null) {
  if (!modal) return;
  // 只有回测这一步的目标在弹窗里，其他弹窗接手交互时立即结束教学。
  if (modal.id !== 'quant-bt-modal') Guide.stop(false);
  if (modal.hidden && document.activeElement instanceof HTMLElement && !modal.contains(document.activeElement)) {
    modalReturnFocus.set(modal, document.activeElement);
  }
  modal.hidden = false;
  document.body.style.overflow = 'hidden';
  if (focusTarget && typeof focusTarget.focus === 'function') {
    focusTarget.focus();
  } else {
    const first = modal.querySelector('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])');
    if (first instanceof HTMLElement) first.focus();
  }
}

function closeModalEl(modal) {
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  if (!hasOpenModal()) {
    document.body.style.overflow = '';
  }
  const hook = modalCloseHooks.get(modal);
  if (hook) {
    modalCloseHooks.delete(modal);
    hook();
  }
  const prev = modalReturnFocus.get(modal);
  modalReturnFocus.delete(modal);
  if (prev && prev.isConnected && typeof prev.focus === 'function') {
    prev.focus();
  }
}

function openGuideModal() {
  const modal = byId('guide-modal');
  if (!modal) return;
  openModalEl(modal, byId('guide-close'));
}

function closeGuideModal() {
  closeModalEl(byId('guide-modal'));
}

function initGuideModal() {
  const toggleBtn = byId('guide-toggle');
  const modal = byId('guide-modal');
  if (!toggleBtn || !modal) return;
  toggleBtn.onclick = openGuideModal;
  const closeBtn = byId('guide-close');
  const okBtn = byId('guide-ok');
  const resetBtn = byId('guide-reset-strip');
  if (closeBtn) closeBtn.onclick = closeGuideModal;
  if (okBtn) okBtn.onclick = closeGuideModal;
  modal.addEventListener('click', ev => {
    if (ev.target === modal) closeGuideModal();
  });
  for (const link of modal.querySelectorAll('[data-guide-jump]')) {
    link.addEventListener('click', closeGuideModal);
  }
  if (resetBtn) {
    resetBtn.onclick = () => {
      closeGuideModal();
      Onboarding.choose();
    };
  }
}

const FIXED_CN_CLOSED_MMDD = new Set([
  '01-01',
  '05-01', '05-02', '05-03',
  '10-01', '10-02', '10-03', '10-04', '10-05', '10-06', '10-07',
]);

function nextWeekdayStr(isoDay) {
  let parts = String(isoDay || '').trim().split('-').map(Number);
  let valid = parts.length === 3 && parts.every(Number.isInteger);
  if (valid) {
    const probe = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
    valid = probe.getUTCFullYear() === parts[0] && probe.getUTCMonth() === parts[1] - 1 && probe.getUTCDate() === parts[2];
  }
  if (!valid) {
    // 空值或非法日期按 Asia/Shanghai 当天起算，避免北京时间凌晨按 UTC 退回前一天。
    const map = {};
    for (const p of new Intl.DateTimeFormat('en-US', {timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date())) {
      map[p.type] = p.value;
    }
    parts = [Number(map.year), Number(map.month), Number(map.day)];
  }
  const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
  d.setUTCDate(d.getUTCDate() + 1);
  while (d.getUTCDay() === 0 || d.getUTCDay() === 6 || FIXED_CN_CLOSED_MMDD.has(d.toISOString().slice(5, 10))) {
    d.setUTCDate(d.getUTCDate() + 1);
  }
  return d.toISOString().slice(0, 10);
}

let btModalReqSeq = 0;

function closeBacktestModal() {
  closeModalEl(byId('bt-modal'));
}

function closeQuickPlanModal() {
  closeModalEl(byId('plan-modal'));
}

function closeQuantBacktestModal() {
  closeModalEl(byId('quant-bt-modal'));
}

function closeQuantBotModal() {
  closeModalEl(byId('quant-bot-modal'));
}

function closeActionModals() {
  const quickDlg = byId('quick-dialog');
  if (quickDlg && quickDlg.open) quickDlg.close();
  closeQuantCopyDialog();
  closeModalEl(byId('onboard-modal'));
  closeBacktestModal();
  closeQuickPlanModal();
  closeQuantBacktestModal();
  closeQuantBotModal();
  closeModalEl(byId('import-choice'));
  closeModalEl(byId('import-pos-modal'));
  closeModalEl(byId('price-alert-modal'));
  closeModalEl(byId('adjust-pos-modal'));
  closeModalEl(byId('pk-modal'));
  closeModalEl(byId('kb-help-modal'));
  if (!hasOpenModal() && typeof document !== 'undefined' && document.body?.style) {
    document.body.style.overflow = '';
  }
}

function initActionModals() {
  const btModal = byId('bt-modal');
  const planModal = byId('plan-modal');
  const qBtModal = byId('quant-bt-modal');
  const qBotModal = byId('quant-bot-modal');
  const impPosModal = byId('import-pos-modal');
  const pAlertModal = byId('price-alert-modal');
  const adjPosModal = byId('adjust-pos-modal');
  const pkModal = byId('pk-modal');
  const kbHelpModal = byId('kb-help-modal');
  const btClose = byId('bt-modal-close');
  const planClose = byId('plan-modal-close');
  const qBtClose = byId('quant-bt-close');
  const qBotClose = byId('quant-bot-close');
  const impPosClose = byId('import-pos-close');
  const pAlertClose = byId('price-alert-close');
  const adjPosClose = byId('adjust-pos-close');
  const pkClose = byId('pk-modal-close');
  const kbHelpClose = byId('kb-help-close');
  const alertsCenterBtn = byId('alerts-center-btn');
  if (alertsCenterBtn) alertsCenterBtn.onclick = openGlobalPriceAlertsModal;
  if (btClose) btClose.onclick = closeBacktestModal;
  if (planClose) planClose.onclick = closeQuickPlanModal;
  if (qBtClose) qBtClose.onclick = closeQuantBacktestModal;
  if (qBotClose) qBotClose.onclick = closeQuantBotModal;
  if (impPosClose) impPosClose.onclick = () => closeModalEl(impPosModal);
  if (pAlertClose) pAlertClose.onclick = () => closeModalEl(pAlertModal);
  if (adjPosClose) adjPosClose.onclick = () => closeModalEl(adjPosModal);
  if (pkClose) pkClose.onclick = () => closeModalEl(pkModal);
  if (kbHelpClose) kbHelpClose.onclick = () => closeModalEl(kbHelpModal);
  for (const [mEl, closeFn] of [
    [btModal, closeBacktestModal],
    [planModal, closeQuickPlanModal],
    [qBtModal, closeQuantBacktestModal],
    [qBotModal, closeQuantBotModal],
    [impPosModal, () => closeModalEl(impPosModal)],
    [pAlertModal, () => closeModalEl(pAlertModal)],
    [adjPosModal, () => closeModalEl(adjPosModal)],
    [pkModal, () => closeModalEl(pkModal)],
    [kbHelpModal, () => closeModalEl(kbHelpModal)],
  ]) {
    if (mEl) {
      mEl.addEventListener('click', ev => {
        if (ev.target === mEl) closeFn();
      });
    }
  }
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Tab') {
      const openM = getTopOpenModal();
      if (!openM) return;
      const focusables = Array.from(
        openM.querySelectorAll('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')
      ).filter(el => el.offsetParent !== null);
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (ev.shiftKey && (document.activeElement === first || !openM.contains(document.activeElement))) {
        ev.preventDefault();
        last.focus();
      } else if (!ev.shiftKey && (document.activeElement === last || !openM.contains(document.activeElement))) {
        ev.preventDefault();
        first.focus();
      }
      return;
    }
    if (ev.key === 'Escape') {
      if (ev.isComposing || ev.keyCode === 229) return;
      const topM = getTopOpenModal();
      if (topM) closeModalEl(topM);
      return;
    }
    handleKeyboardShortcut(ev);
  });
}

function renderSessionExpectHtml(sess, isCond = false) {
  if (isCond) {
    return '<div class="session-expect-bar">⏱ 智能条件单 7×24 全天候生效，盘中每 3 分钟自动巡检；达价前不冻结现金或可卖额度。</div>';
  }
  if (!sess) return '';
  const st = String(sess.state || '');
  if (sess.is_trading_hours) {
    return '<div class="session-expect-bar live">🟢 <b>连续竞价交易中</b>：达价委托将按实时盘口立即撮合成交（当日新买遵循 A 股 T+1 次日可卖）。</div>';
  }
  if (st === 'pre_open') {
    return '<div class="session-expect-bar queue">🟡 <b>集合竞价阶段（09:15–09:29）</b>：为防虚高试盘价误撮合，提交后将进入待成交队列，于 09:30 开盘自动撮合。</div>';
  }
  if (st === 'lunch' || st === 'lunch_break') {
    return '<div class="session-expect-bar queue">🟡 <b>午间休市中（11:30–13:00）</b>：提交后冻结资金/可卖股数，于 13:00 午盘开市自动撮合。</div>';
  }
  return '<div class="session-expect-bar queue">🌙 <b>当前已休市（7×24 预埋模式）</b>：提交后作为隔夜预埋单冻结资金/股数，于下一交易日 09:30 开盘自动撮合。</div>';
}

function renderPatrolHealth({jobs, delivery, hithink}) {
  const names = {patrol: '提醒巡检', freeze: '收盘冻结', strategy: '策略同步', daily: '日报'};
  const labels = {ok: '成功', partial: '部分缺失', failed: '失败', idle: '无待处理项'};
  const notice = delivery.unknown || delivery.sending || delivery.failed
    ? `<div class="pa-reason">投递结果未知 ${delivery.unknown} 条 · 发送中 ${delivery.sending} 条 · 失败 ${delivery.failed} 条，请在渠道侧核实后决定是否重发。</div>`
    : '';
  const study = hithink ? `<div data-job="hithink"><strong>盘后资料 · ${escapeHtml(hithink.note)}</strong>
    <div>${escapeHtml([
      hithink.at && '最近任务 '+hithink.at,
      hithink.calls != null && `今日请求 ${hithink.calls}/${hithink.limit} 次`,
      hithink.retry_at && '重试时间 '+hithink.retry_at,
    ].filter(Boolean).join(' · '))}</div></div>` : '';
  return `<div class="pa-jobs-sub" style="font-size:11.5px;color:var(--text-sub);margin-bottom:4px">系统后台自动检查记录（无需手动操作）</div>` + notice + study + Object.entries(names).map(([key, name]) => {
    const job = jobs[key];
    if (job === null) return `<div data-job="${key}">${name} · 未运行或无记录</div>`;
    return `<div data-job="${key}">
      <strong>${name} · ${labels[job.status]}</strong>　${escapeHtml(job.checked_at)}
      <div>请求 ${job.requested} · 有效 ${job.valid} · 缺失 ${job.missing} · 连续漏查 ${job.consecutive_misses} 轮</div>
      <div>最后成功 ${job.last_success_at === null ? '暂无记录' : escapeHtml(job.last_success_at)}</div>
      ${job.reason ? `<div class="pa-reason">${escapeHtml(job.reason)}</div>` : ''}
    </div>`;
  }).join('');
}

function quoteReference(detail, session) {
  if (!detail.quote_at) return '报价时间未核实';
  const label = session.is_trading_hours ? '最近报价' : '最后有效价';
  return `${label} · ${fmtNum(detail.price, priceDigitsForCode(detail.code))} 元 · ${escapeHtml(detail.quote_at)}`;
}

function renderPriceAlertItemsHtml(items, showStockLink = false) {
  if (!items.length) {
    return showStockLink
      ? '<div style="font-size:12px;color:var(--text-sub);padding:12px;background:var(--surface-2);border-radius:7px;margin-top:8px">当前暂无生效或已触发的盯盘到价提醒。可在任意个股看盘页点击「🔔 到价提醒」添加（无需持有模拟仓位）。</div>'
      : '<div style="font-size:12px;color:var(--text-sub);padding:10px;background:var(--surface-2);border-radius:7px;margin-top:8px">暂未设置该股提醒。到价提醒<b>无需持有模拟仓位、不冻资金</b>，实盘盯盘同样适用。</div>';
  }
  return `<div class="event-ann-list" style="max-height:${showStockLink ? 320 : 175}px;margin-top:8px">${items.map(it => {
    const tone = it.status === 'triggered' ? 'bull' : 'watch';
    const itemDec = priceDigitsForCode(it.code);
    const trigTail = it.status === 'triggered' && it.triggered_value !== null
      ? `（触发值 ${fmtNum(it.triggered_value, it.rule_type.startsWith('price_') ? itemDec : 2)}${escapeHtml(it.unit)}）`
      : '';
    const stockHead = showStockLink
      ? `<a href="#watch?code=${encodeURIComponent(it.code)}" data-pa-jump-stock="1" style="font-weight:750;margin-left:4px;text-decoration:none;color:var(--brand-c)">${escapeHtml(it.name)} (${escapeHtml(it.code)})</a> `
      : '';
    return `<div class="event-ann-item" style="justify-content:space-between">
      <div>
        <span class="pill ${tone}">${it.evidence?.retrospective ? '事后看到' : escapeHtml(it.status_label)}</span>
        ${stockHead}<b style="margin-left:4px">${escapeHtml(it.summary)}</b>
        <small class="flat">${escapeHtml(trigTail)}${it.note ? ' · ' + escapeHtml(it.note) : ''}</small>
        <div class="pa-observation">创建 ${escapeHtml(it.created_at)}
          ${it.evidence === null ? (it.status === 'triggered' ? ' · 历史记录缺少报价时点' : ' · 暂无触发记录') : `
            <div>${it.evidence.basis === 'range' ? '日内区间曾触及，首次触及时刻未知' : '报价时点触及'}${it.evidence.retrospective ? ' · 未发送实时提醒' : ''}</div>
            <div>行情 ${escapeHtml(it.evidence.quote_at)}${it.evidence.source ? ` · ${escapeHtml(it.evidence.source)}` : ''}</div>
            ${it.evidence.fetched_at ? `<div>取得 ${escapeHtml(it.evidence.fetched_at)}</div>` : ''}
            <div>判定 ${escapeHtml(it.evidence.observed_at)}</div>`}
        </div>
      </div>
      <button type="button" class="v2-btn sm" data-del-palert="${it.id}">移除</button>
    </div>`;
  }).join('')}</div>`;
}

function openGlobalPriceAlertsModal() {
  const modal = byId('price-alert-modal');
  const body = byId('price-alert-body');
  const titleEl = byId('price-alert-title');
  if (!modal || !body) return;
  const openSeq = navGeneration;
  if (titleEl) titleEl.textContent = '🔔 全部盯盘到价提醒';
  let items = Array.isArray(cachedPriceAlerts) ? cachedPriceAlerts.slice() : [];
  let alertVer = 0;

  body.innerHTML = `
    <div style="font-size:12px;color:var(--text-sub);margin-bottom:8px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <a href="#actions" id="pa-actions" class="v2-btn sm">今日行动 →</a>
      <a href="#settings?view=alerts" id="pa-jump-webhook" style="font-weight:680;color:var(--brand-c)">绑定飞书/企微接收推送 →</a>
    </div>
    <div id="pa-jobs" role="status">正在读取最近一轮巡检…</div>
    <div style="font-size:12px;font-weight:700;color:var(--text-sub)" id="pa-list-count"></div>
    <div id="pa-list-wrap"></div>
  `;
  byId('pa-actions').onclick = () => closeModalEl(modal);
  const jobs = byId('pa-jobs');
  api('/api/v2/patrol/health').then(res => {
    jobs.innerHTML = renderPatrolHealth(res);
  }, err => {
    jobs.textContent = `巡检状态暂不可用 · ${displayError(err)}`;
  });
  const jumpWh = byId('pa-jump-webhook');
  if (jumpWh) jumpWh.onclick = () => closeModalEl(modal);

  const paintListOnly = () => {
    const cntEl = byId('pa-list-count');
    const wrapEl = byId('pa-list-wrap');
    if (!wrapEl) return;
    const activeCnt = items.filter(x => x.status === 'active').length;
    const trigCnt = items.filter(x => x.status === 'triggered').length;
    if (cntEl) cntEl.textContent = `全部提醒（${items.length} · 待触发 ${activeCnt} · 已触发 ${trigCnt}）`;
    wrapEl.innerHTML = renderPriceAlertItemsHtml(items, true);
    for (const jl of wrapEl.querySelectorAll('[data-pa-jump-stock]')) {
      jl.onclick = () => closeModalEl(modal);
    }
    for (const db of wrapEl.querySelectorAll('[data-del-palert]')) {
      db.onclick = async () => {
        db.disabled = true;
        const idNum = Number(db.dataset.delPalert);
        try {
          await api('/api/v2/price-alerts?' + new URLSearchParams({id: String(idNum)}), 'DELETE');
          if (openSeq !== navGeneration || modal.hidden) return;
          alertVer += 1;
          items = items.filter(x => x.id !== idNum);
          syncGlobalPriceAlertsBadge(items);
          const watchBtn = byId('open-palert-btn');
          if (watchBtn && currentCode) {
            const normCur = normalizeCodeClient(currentCode);
            const curItems = items.filter(x => normalizeCodeClient(x.code) === normCur);
            const curActive = curItems.filter(x => x.status === 'active').length;
            watchBtn.textContent = curActive > 0 ? `到价提醒 (${curActive})` : '到价提醒';
            const hit = readCache(stockCacheKey(normCur, currentPeriod, currentMode));
            if (hit && hit.data && Array.isArray(hit.data.price_alerts)) {
              hit.data.price_alerts.splice(0, hit.data.price_alerts.length, ...curItems);
            }
          }
          showToast('已移除该条到价提醒');
          paintListOnly();
        } catch (err) {
          if (openSeq !== navGeneration || modal.hidden) return;
          showToast(displayError(err));
          if (db.isConnected) db.disabled = false;
        }
      };
    }
  };

  paintListOnly();
  openModalEl(modal, byId('price-alert-close'));
  const fetchVer = alertVer;
  api('/api/v2/price-alerts')
    .then(res => {
      if (openSeq !== navGeneration || modal.hidden || fetchVer !== alertVer || !Array.isArray(res.items)) return;
      items = res.items;
      syncGlobalPriceAlertsBadge(items);
      paintListOnly();
    })
    .catch(logBackgroundWarning);
}

function openPriceAlertModal(detail, score, session, initialAlerts = [], onChanged = null) {
  const modal = byId('price-alert-modal');
  const body = byId('price-alert-body');
  const titleEl = byId('price-alert-title');
  if (!modal || !body) return;
  const openSeq = navGeneration;
  const pDec = priceDigitsForCode(detail.code);
  const pStep = pDec === 3 ? '0.001' : '0.01';
  const lv = (score && score.levels) ? score.levels : {};
  const defaultPxVal = lv.support_price
    ? Number(lv.support_price).toFixed(pDec)
    : (detail.price ? Number(detail.price).toFixed(pDec) : '');
  if (titleEl) titleEl.textContent = `🔔 到价与涨跌提醒 · ${detail.name} (${detail.code})`;
  let items = Array.isArray(initialAlerts) ? initialAlerts.slice() : [];
  let alertVer = 0;

  body.innerHTML = `
    <div style="font-size:12px;color:var(--text-sub);margin-bottom:8px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <span><b>${quoteReference(detail, session)}</b> ${session.is_trading_hours ? '' : '· 非交易时段'}</span>
      <a href="#settings?view=alerts" id="pa-jump-webhook" style="font-weight:680;color:var(--brand-c)">绑定飞书/企微接收推送 →</a>
    </div>
    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">
      ${lv.resistance_price ? `<button type="button" class="copilot-quick-btn" data-pa-preset="price_above:${Number(lv.resistance_price).toFixed(pDec)}:突破压力位">突破压力 ≥ ${fmtNum(lv.resistance_price, pDec)}</button>` : ''}
      ${lv.support_price ? `<button type="button" class="copilot-quick-btn" data-pa-preset="price_below:${Number(lv.support_price).toFixed(pDec)}:回踩关注位">回踩支撑 ≤ ${fmtNum(lv.support_price, pDec)}</button>` : ''}
      ${lv.stop_loss_price ? `<button type="button" class="copilot-quick-btn" data-pa-preset="price_below:${Number(lv.stop_loss_price).toFixed(pDec)}:跌破量化止损线">破止损线 ≤ ${fmtNum(lv.stop_loss_price, pDec)}</button>` : ''}
      <button type="button" class="copilot-quick-btn" data-pa-preset="pct_up:5.0:日内放量异动急拉">日内大涨 ≥ +5%</button>
      <button type="button" class="copilot-quick-btn" data-pa-preset="pct_down:4.0:日内急跌预警">日内急跌 ≤ -4%</button>
    </div>
    <p class="analysis-note">只记录触发并按通知设置提醒你，不会生成委托。</p>
    <form id="pa-create-form" class="v2-form-grid" autocomplete="off">
      <div class="llm-form-row-2">
        <label class="v2-field">
          <span>触发条件</span>
          <select id="pa-rule">
            <option value="price_below">股价跌到或低于 (≤ 元)</option>
            <option value="price_above">股价涨到或高于 (≥ 元)</option>
            <option value="pct_up">当日涨幅达到 (≥ +%)</option>
            <option value="pct_down">当日跌幅达到 (≤ -%)</option>
          </select>
        </label>
        <label class="v2-field">
          <span id="pa-th-label">目标价格（元）</span>
          <input type="number" id="pa-th" step="${pStep}" min="${pStep}" max="1000000" value="${defaultPxVal}" required>
        </label>
      </div>
      <label class="v2-field">
        <span>个人备注（选填，仅在工作台显示）</span>
        <input type="text" id="pa-note" maxlength="100" placeholder="例如：回踩20日线看承接力度考虑实盘低吸">
      </label>
      <button type="submit" class="v2-btn primary" id="pa-submit-btn">添加盯盘提醒</button>
    </form>
    <div style="margin-top:12px;border-top:1px solid var(--border);padding-top:10px">
      <div style="font-size:12px;font-weight:700;color:var(--text-sub)" id="pa-list-count"></div>
      <div id="pa-list-wrap"></div>
    </div>
  `;

  const jumpWh = byId('pa-jump-webhook');
  if (jumpWh) jumpWh.onclick = () => closeModalEl(modal);
  const ruleEl = byId('pa-rule');
  const thEl = byId('pa-th');
  const thLbl = byId('pa-th-label');
  let prevIsPx = true;
  const syncRuleUi = (resetCrossMode = false) => {
    const isPx = ruleEl.value.startsWith('price_');
    thLbl.textContent = isPx ? '目标价格（元）' : '涨跌幅阈值（%，填正数如 4.5）';
    thEl.step = isPx ? pStep : '0.1';
    thEl.min = isPx ? pStep : '0.3';
    thEl.max = isPx ? '1000000' : '30';
    if (resetCrossMode && isPx !== prevIsPx) {
      if (isPx) {
        thEl.value = ruleEl.value === 'price_above' && lv.resistance_price
          ? Number(lv.resistance_price).toFixed(pDec)
          : defaultPxVal;
      } else {
        thEl.value = ruleEl.value === 'pct_down' ? '4.0' : '5.0';
      }
    }
    prevIsPx = isPx;
  };
  ruleEl.onchange = () => syncRuleUi(true);

  for (const pb of body.querySelectorAll('[data-pa-preset]')) {
    pb.onclick = () => {
      const [rType, valStr, noteStr] = pb.dataset.paPreset.split(':');
      ruleEl.value = rType;
      syncRuleUi(false);
      thEl.value = valStr;
      byId('pa-note').value = noteStr || '';
      thEl.focus();
    };
  }

  const syncGlobalCacheFromStock = nextStockItems => {
    const others = cachedPriceAlerts.filter(a => a.code !== detail.code);
    syncGlobalPriceAlertsBadge([...nextStockItems, ...others]);
  };

  // 仅局部刷新提醒列表，避免后台 GET 返回时重写整个表单清空用户输入与焦点
  const paintAlertListOnly = () => {
    const cntEl = byId('pa-list-count');
    const wrapEl = byId('pa-list-wrap');
    if (cntEl) cntEl.textContent = `该股提醒列表（${items.length}）`;
    if (!wrapEl) return;
    wrapEl.innerHTML = renderPriceAlertItemsHtml(items, false);
    for (const db of wrapEl.querySelectorAll('[data-del-palert]')) {
      db.onclick = async () => {
        db.disabled = true;
        const idNum = Number(db.dataset.delPalert);
        try {
          await api('/api/v2/price-alerts?' + new URLSearchParams({id: String(idNum)}), 'DELETE');
          if (openSeq !== navGeneration || modal.hidden) return;
          alertVer += 1;
          items = items.filter(x => x.id !== idNum);
          syncGlobalCacheFromStock(items);
          showToast('已移除该条到价提醒');
          paintAlertListOnly();
          if (onChanged) onChanged(items);
        } catch (err) {
          if (openSeq !== navGeneration || modal.hidden) return;
          showToast(displayError(err));
          if (db.isConnected) db.disabled = false;
        }
      };
    }
  };

  byId('pa-create-form').onsubmit = async ev => {
    ev.preventDefault();
    const btn = byId('pa-submit-btn');
    btn.disabled = true;
    try {
      const res = await api('/api/v2/price-alerts', 'POST', {
        code: detail.code,
        rule_type: ruleEl.value,
        threshold: Number(thEl.value),
        note: byId('pa-note').value.trim(),
      });
      if (openSeq !== navGeneration || modal.hidden) return;
      alertVer += 1;
      items = Array.isArray(res.items) ? res.items : items;
      syncGlobalCacheFromStock(items);
      Onboarding.done('alert');
      byId('pa-note').value = '';
      showToast(`已开启盯盘提醒：${detail.name} ${res.alert.summary}`);
      paintAlertListOnly();
      if (onChanged) onChanged(items);
    } catch (err) {
      if (openSeq !== navGeneration || modal.hidden) return;
      showToast(displayError(err));
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  };

  paintAlertListOnly();
  openModalEl(modal, byId('price-alert-close'));
  const fetchVer = alertVer;
  api('/api/v2/price-alerts?' + new URLSearchParams({code: detail.code}))
    .then(res => {
      if (openSeq !== navGeneration || modal.hidden || fetchVer !== alertVer || !Array.isArray(res.items)) return;
      items = res.items;
      syncGlobalCacheFromStock(items);
      paintAlertListOnly();
      if (onChanged) onChanged(items);
    })
    .catch(logBackgroundWarning);
}

function openAdjustPositionModal(pos, onAdjusted = null) {
  const modal = byId('adjust-pos-modal');
  const body = byId('adjust-pos-body');
  const titleEl = byId('adjust-pos-title');
  if (!modal || !body || !pos) return;
  const openSeq = navGeneration;
  const pDec = priceDigitsForCode(pos.code);
  if (titleEl) titleEl.textContent = `实盘对账调仓 · ${pos.name} (${pos.code})`;
  body.innerHTML = `
    <p style="margin:0 0 10px;font-size:12px;color:var(--text-sub);line-height:1.5">
      实盘在券商补仓、减仓或做 T 后，可直接在此同步最新<b>持仓总股数</b>与<b>摊薄成本价</b>（不会扣减当前模拟可用现金，系统自动等额校准账户初始本金基数）。
    </p>
    <form id="adj-pos-form" class="v2-form-grid" autocomplete="off">
      <div class="llm-form-row-2">
        <label class="v2-field">
          <span>最新持仓股数（填 0 清零移除）</span>
          <input type="number" id="adj-pos-qty" min="0" max="100000000" step="1" value="${Number(pos.quantity || 0)}" required>
        </label>
        <label class="v2-field">
          <span>最新摊薄成本价（元）</span>
          <input type="number" id="adj-pos-cost" min="0.0001" max="1000000" step="0.0001" value="${Number(pos.avg_cost || pos.price || 1).toFixed(Math.max(3, pDec))}" required>
        </label>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-top:4px">
        <button type="button" class="v2-btn sm" id="adj-zero-btn" style="color:var(--up-c)">一键清零移除该股</button>
        <button type="submit" class="v2-btn sm primary" id="adj-save-btn">确认同步持仓</button>
      </div>
    </form>
  `;
  openModalEl(modal, byId('adj-pos-qty'));
  const qtyEl = byId('adj-pos-qty');
  const costEl = byId('adj-pos-cost');
  const saveBtn = byId('adj-save-btn');
  const zeroBtn = byId('adj-zero-btn');
  qtyEl.oninput = () => {
    costEl.disabled = Number(qtyEl.value) === 0;
  };
  zeroBtn.onclick = () => {
    qtyEl.value = '0';
    costEl.disabled = true;
    byId('adj-pos-form').requestSubmit();
  };
  byId('adj-pos-form').onsubmit = async ev => {
    ev.preventDefault();
    saveBtn.disabled = true;
    zeroBtn.disabled = true;
    try {
      const qVal = Number(qtyEl.value);
      const res = await api('/api/v2/account/adjust-position', 'POST', {
        code: pos.code,
        quantity: qVal,
        avg_cost: qVal > 0 ? Number(costEl.value) : null,
      });
      invalidateDataCache();
      if (openSeq !== navGeneration) return;
      closeModalEl(modal);
      showToast(qVal === 0 ? `已从持仓中移除 ${pos.name}` : `已同步 ${res.name} 持仓：${res.quantity} 股 @ 成本 ${fmtNum(res.avg_cost, 3)} 元`);
      if (onAdjusted) onAdjusted();
    } catch (err) {
      if (openSeq !== navGeneration || modal.hidden) return;
      showToast(displayError(err));
      if (saveBtn.isConnected) saveBtn.disabled = false;
      if (zeroBtn.isConnected) zeroBtn.disabled = false;
    }
  };
}

function openPkCompareModal() {
  const modal = byId('pk-modal');
  const body = byId('pk-modal-body');
  if (!modal || !body) return;
  for (const [k, v] of Array.from(pkCompareMap.entries())) {
    if (v && v._pkMode && v._pkMode !== currentMode) pkCompareMap.delete(k);
  }
  const list = Array.from(pkCompareMap.values());
  if (list.length < 2) {
    showToast('请至少在当前评分周期下勾选 2 只股票再开启并排 PK（最多 4 只）');
    return;
  }
  const bestMax = fn => {
    const vals = list.map(fn).filter(v => v !== null && v !== undefined && Number.isFinite(Number(v)));
    return vals.length ? Math.max(...vals.map(Number)) : null;
  };
  const bestMinPos = fn => {
    const vals = list.map(fn).map(Number).filter(v => Number.isFinite(v) && v > 0);
    return vals.length ? Math.min(...vals) : null;
  };
  const maxScore = bestMax(r => r.total_score);
  const maxRoe = bestMax(r => r.roe);
  const minPe = bestMinPos(r => r.pe_dynamic);
  const maxChg5 = bestMax(r => r.chg_5d);
  const maxChg60 = bestMax(r => r.chg_60d);
  const hasBarScored = list.some(r => Boolean(r.bar_scored));
  const hasQuickScored = list.some(r => !r.bar_scored);
  const mixedScoreBasis = hasBarScored && hasQuickScored;
  const tagBest = (isHit, txt = '最优') => (isHit ? `<span class="pk-best-tag">${txt}</span>` : '');

  const colsHead = list.map(r => `
    <th>
      <div style="font-size:14px;font-weight:800">${escapeHtml(r.name)}</div>
      <div style="font-size:11.5px;color:var(--text-sub);font-weight:500" title="${escapeHtml(r.industry || '—')}">${escapeHtml(r.code)} · ${escapeHtml(formatIndustryDisplay(r.industry || '—'))}</div>
    </th>
  `).join('');

  const rowBuilder = (label, renderCell) => `<tr><td style="font-weight:700;color:var(--text-sub);white-space:nowrap">${label}</td>${list.map(renderCell).join('')}</tr>`;

  body.innerHTML = `
    <div style="font-size:12px;color:var(--text-sub);margin-bottom:8px">同组占优指标会高亮对比 · 综合总分 = 四维（趋势/量价/动量/基本面）基础分与截面阿尔法分（Alpha A=全池前20%，B=前45%，C=前75%，D=后25%）融合${mixedScoreBasis ? '；<span style="color:var(--watch-c);font-weight:650">提示：评分依据不同，请先看各分项，总分不排高低</span>' : ''}</div>
    ${list.length > 2 ? '<div class="pk-scroll-hint" aria-hidden="true">← 左右滑动查看全部对比标的 →</div>' : ''}
    <div class="v2-table-wrap">
      <table class="v2-table pk-table" data-pk-cols="${list.length}">
        <thead><tr><th>对比维度</th>${colsHead}</tr></thead>
        <tbody>
          ${rowBuilder('量化总分 / 评级', r => `<td><strong style="font-size:17px;color:var(--brand-c)">${escapeHtml(r.total_score)}</strong> <span class="pill ${escapeHtml(r.rating_tone)}">${escapeHtml(r.rating_label)}</span> ${r.bar_scored ? '<span class="board-tag">K线深评</span>' : '<span class="board-tag subtle">盘口快评</span>'}${tagBest(!mixedScoreBasis && maxScore !== null && Number(r.total_score) === maxScore)}</td>`)}
          ${rowBuilder('四维拆解 (趋/量/动/基)', r => {
            const d = r.dimensions || {};
            return `<td style="font-size:12px">趋势 <b>${d.trend ?? '—'}</b> · 量价 <b>${d.volume ?? '—'}</b><br>动量 <b>${d.momentum ?? '—'}</b> · 基本面 <b>${d.fundamental ?? '—'}</b></td>`;
          })}
          ${rowBuilder('截面阿尔法分级', r => {
            if (!r.alpha_grade) return '<td style="font-size:12px;color:var(--text-sub)">—</td>';
            const aScore = r.alpha_score != null ? `（${fmtNum(r.alpha_score, 1)}分）` : '';
            return `<td style="font-size:12px"><span class="alpha-pill alpha-${escapeHtml(String(r.alpha_grade).toLowerCase())}">Alpha ${escapeHtml(r.alpha_grade)}${formatAlphaRankTail(r)}</span>${escapeHtml(aScore)}</td>`;
          })}
          ${rowBuilder('现价 / 今日涨跌', r => `<td><b class="${signClass(r.pct_change)}">${fmtNum(r.price, priceDigitsForCode(r.code))}</b> <span class="${signClass(r.pct_change)}">(${fmtPct(r.pct_change)})</span></td>`)}
          ${rowBuilder('5日 / 60日动量', r => `<td><span class="${signClass(r.chg_5d)}">${fmtPct(r.chg_5d, 1)}</span>${tagBest(maxChg5 !== null && Number(r.chg_5d) === maxChg5, '短强')} / <span class="${signClass(r.chg_60d)}">${fmtPct(r.chg_60d, 1)}</span>${tagBest(maxChg60 !== null && Number(r.chg_60d) === maxChg60, '中强')}</td>`)}
          ${rowBuilder('动态 PE (正值越低越优)', r => `<td><b>${fmtNum(r.pe_dynamic, 1)}</b>${tagBest(minPe !== null && Number(r.pe_dynamic) === minPe, '低估')}</td>`)}
          ${rowBuilder('净资产收益率 ROE', r => `<td><b class="${signClass(r.roe)}">${r.roe !== null && r.roe !== undefined ? fmtNum(r.roe, 1) + '%' : '—'}</b>${tagBest(maxRoe !== null && Number(r.roe) === maxRoe, '高盈利')}</td>`)}
          ${rowBuilder('换手率 / 总市值', r => `<td>${r.turnover_rate !== null && r.turnover_rate !== undefined ? fmtNum(r.turnover_rate, 1) + '%' : '—'} / ${r.total_mv_yi ? fmtNum(r.total_mv_yi, 0) + '亿' : '—'}</td>`)}
          ${rowBuilder('关注低吸带 / 止损线', r => {
            const lv = r.levels || {};
            const pDec = priceDigitsForCode(r.code);
            const riskPct = (r.price && lv.stop_loss_price) ? ((r.price - lv.stop_loss_price) / r.price * 100) : null;
            const stopDistTxt = riskPct === null
              ? ''
              : (riskPct < 0
                ? ` <span style="color:var(--watch-c);font-weight:700">(已破止损 ${fmtPct(riskPct, 1)})</span>`
                : ` (距现价 -${fmtNum(riskPct, 1)}%)`);
            return `<td style="font-size:12px">低吸 <b>${fmtNum(lv.entry_low, pDec)}–${fmtNum(lv.entry_high, pDec)}</b><div class="down">止损 ${fmtNum(lv.stop_loss_price, pDec)}${stopDistTxt}</div></td>`;
          })}
          ${rowBuilder('核心量化依据', r => `<td style="font-size:12px;color:var(--text-sub);max-width:210px">${escapeHtml(r.highlight || '—')}</td>`)}
          ${rowBuilder('快捷操作', r => `<td><div style="display:flex;gap:5px;flex-wrap:wrap"><a class="v2-btn sm" href="#watch?code=${encodeURIComponent(r.code)}" data-pk-jump="1">看K线</a><a class="v2-btn sm primary" href="#trade?code=${encodeURIComponent(r.code)}&side=buy&tab=manual" data-pk-jump="1">模拟买</a></div></td>`)}
        </tbody>
      </table>
    </div>
  `;
  for (const jb of body.querySelectorAll('[data-pk-jump]')) {
    jb.onclick = () => closeModalEl(modal);
  }
  openModalEl(modal, byId('pk-modal-close'));
}

function openBacktestModal(detail, initialMode) {
  const modal = byId('bt-modal');
  const titleEl = byId('bt-modal-title');
  const bodyEl = byId('bt-modal-body');
  const modeWrap = byId('bt-mode-switch');
  if (!modal || !titleEl || !bodyEl || !modeWrap) return;

  let activeMode = initialMode === 'trend' ? 'trend' : 'swing';
  titleEl.textContent = `${detail.name}（${detail.code}）· 技术信号回测`;
  openModalEl(modal, byId('bt-modal-close'));

  async function loadMode(mode) {
    activeMode = mode;
    for (const b of modeWrap.querySelectorAll('button')) {
      b.classList.toggle('active', b.dataset.btMode === activeMode);
    }
    const reqId = ++btModalReqSeq;
    bodyEl.innerHTML = '<div style="padding:22px 0;text-align:center;font-size:13px;color:var(--text-sub)">正在回算该股近 160 日纯量价技术信号胜率与交易明细…</div>';
    try {
      const wsBt = await api('/api/v2/stock?' + new URLSearchParams({
        code: detail.code,
        period: 'day',
        mode: activeMode,
        backtest: '1',
      }));
      if (reqId !== btModalReqSeq || modal.hidden) return;
      if (wsBt.unavailable) throw new Error('行情资料不全，暂时无法回测');
      const bt = wsBt.backtest;
      if (!bt || !bt.ready) {
        bodyEl.innerHTML = `<p style="margin:0;color:var(--text-sub);font-size:13px">${escapeHtml(bt ? bt.message : '暂无技术信号回测数据')}</p>`;
        return;
      }
      const scopeNote = bt.scope_note || '本回测仅检验历史复权量价技术信号（MA/MACD/RSI/ATR），不含历史时点财报基本面回放。';
      const ruleText = activeMode === 'swing'
        ? `短线波段技术规则（${bt.period_start} 至 ${bt.period_end}）：量价技术多头次日开盘买，满 7 个交易日 / 跌破 MA20 / 触及 1.45×ATR 止损离场，扣双边万8税费。`
        : `中线趋势技术规则（${bt.period_start} 至 ${bt.period_end}）：量价技术多头次日开盘买，满 20 个交易日 / 触及 2.30×ATR 止损离场，扣双边万8税费。`;
      const curvePts = bt.curve.map(c => ({
        date: c.date,
        s_pct: Number(((c.strategy_nav - 1) * 100).toFixed(2)),
        b_pct: Number(((c.benchmark_nav - 1) * 100).toFixed(2)),
      }));
      const trades = Array.isArray(bt.trades) ? bt.trades : [];
      const tradesHtml = trades.length
        ? `
          <div class="bt-section-h">最近历史信号交易明细（共 ${bt.trade_count} 笔，展示最近 ${trades.length} 笔）</div>
          <div class="v2-table-wrap">
            <table class="v2-table">
              <thead>
                <tr><th>买入日</th><th>买入价</th><th>卖出日</th><th>卖出价</th><th>单笔收益</th><th>离场原因</th></tr>
              </thead>
              <tbody>
                ${trades.map(t => `
                  <tr>
                    <td>${escapeHtml(t.entry_date)}</td>
                    <td>${fmtNum(t.entry_price)}</td>
                    <td>${escapeHtml(t.exit_date)}</td>
                    <td>${fmtNum(t.exit_price)}</td>
                    <td class="${signClass(t.return_pct)}"><b>${fmtPct(t.return_pct)}</b></td>
                    <td><span class="pill ${t.return_pct >= 0 ? 'bull' : 'bear'}">${escapeHtml(t.reason)}</span></td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          </div>
        `
        : '<div class="bt-rule-note" style="margin-top:10px">该区间未出现满足条件的量化多头信号（策略空仓，收益 0.00%）。</div>';

      bodyEl.innerHTML = `
        <div class="bt-rule-note"><b>口径说明：</b>${escapeHtml(scopeNote)}<div style="margin-top:4px;color:var(--text-sub)">${escapeHtml(ruleText)}</div></div>
        <div class="bt-kpi-grid" style="margin:12px 0">
          <div class="fund-cell"><span>触发信号</span><strong>${bt.trade_count} 笔</strong></div>
          <div class="fund-cell"><span>历史胜率</span><strong>${fmtNum(bt.win_rate_pct, 1)}%</strong></div>
          <div class="fund-cell"><span>策略收益</span><strong class="${signClass(bt.strategy_return_pct)}">${fmtPct(bt.strategy_return_pct)}</strong></div>
          <div class="fund-cell"><span>同期沪深300</span><strong class="${signClass(bt.benchmark_return_pct)}">${fmtPct(bt.benchmark_return_pct)}</strong></div>
          <div class="fund-cell"><span>最大回撤</span><strong class="down">-${fmtNum(bt.max_drawdown_pct)}%</strong></div>
        </div>
        ${renderDualCurveSvg(curvePts, 's_pct', 'b_pct', '信号策略收益', '沪深300基准')}
        ${tradesHtml}
      `;
    } catch (err) {
      if (reqId !== btModalReqSeq || modal.hidden) return;
      bodyEl.innerHTML = `<p style="margin:0;color:var(--up-c);font-size:13px">${escapeHtml(displayError(err))}</p>`;
    }
  }

  for (const b of modeWrap.querySelectorAll('button')) {
    b.onclick = () => {
      if (b.dataset.btMode !== activeMode) loadMode(b.dataset.btMode);
    };
  }
  loadMode(activeMode);
}

const PLAN_DIR_OPTIONS = [
  {id: 'buy_dip', label: '回踩低吸'},
  {id: 'buy_breakout', label: '突破追入'},
  {id: 'take_profit', label: '冲高止盈'},
  {id: 'stop_loss', label: '破位止损'},
  {id: 'watch', label: '观察等待'},
];

function openQuickPlanModal(detail, score, position, minLot, initialQtyOverride, onSaved = null) {
  const modal = byId('plan-modal');
  const titleEl = byId('plan-modal-title');
  const bodyEl = byId('plan-modal-body');
  if (!modal || !titleEl || !bodyEl) return;

  const lv = score.levels;
  const hasPos = position !== null && position !== undefined;
  let dir = hasPos ? 'take_profit' : 'buy_dip';
  let triggerEdited = false;

  function suggestedTrigger(d) {
    if (d === 'take_profit' || d === 'buy_breakout') return lv.resistance_price || detail.price;
    if (d === 'stop_loss') return lv.stop_loss_price || detail.price;
    return lv.support_price || lv.entry_low || detail.price;
  }

  const initTrig = suggestedTrigger(dir);
  const initStop = lv.stop_loss_price || '';
  const sellableQty = hasPos ? Number(position.sellable_qty || 0) : 0;
  const overrideQty = (!hasPos && Number.isFinite(Number(initialQtyOverride)) && Number(initialQtyOverride) >= minLot)
    ? Math.round(Number(initialQtyOverride))
    : null;
  const initQty = hasPos ? (sellableQty > 0 ? sellableQty : (position.quantity || minLot)) : (overrideQty ?? minLot);
  const initDate = nextWeekdayStr(detail.trade_date);
  const pDigits = priceDigitsForCode(detail.code);
  const pStep = pDigits === 3 ? '0.001' : '0.01';
  const initQtyRule = planQtyConstraint(detail.code, dir);
  const qtyStep = initQtyRule.step;
  const qtyMin = initQtyRule.min;

  titleEl.textContent = `记入明日计划 · ${detail.name}（${detail.code}）`;
  const rationaleHint = (detail && (detail.rationale || detail.action_guide)) || (score && (score.action_guide || score.highlight)) || '例如：缩量回踩支撑位分批低吸，有效跌破止损位无条件离场';
  bodyEl.innerHTML = `
    <div class="plan-ctx-strip">
      <div class="plan-ctx-nums">
        <span>现价 <b class="${signClass(detail.pct_change)}">${fmtNum(detail.price, pDigits)}</b></span>
        <span>支撑 <b>${fmtNum(lv.support_price, pDigits)}</b></span>
        <span>压力 <b class="up">${fmtNum(lv.resistance_price, pDigits)}</b></span>
        <span>止损 <b class="down">${fmtNum(lv.stop_loss_price, pDigits)}</b></span>
      </div>
      ${hasPos ? `<span class="pill bull">当前持仓 ${position.quantity} 股（可卖 ${sellableQty} 股）</span>` : ''}
    </div>
    <p style="margin:0;font-size:12px;color:var(--text-sub)">保存计划不会下单。目标日收盘后，在「每日复盘」核验触发条件。</p>
    <form id="quick-plan-form" class="v2-form-grid" autocomplete="off">
      <div class="v2-field">
        <span>应对方向</span>
        <div class="plan-dir-grid" id="qp-dir-grid">
          ${PLAN_DIR_OPTIONS.map(o => `<button type="button" class="plan-dir-btn${o.id === dir ? ' active' : ''}" data-qp-dir="${o.id}">${o.label}</button>`).join('')}
        </div>
      </div>
      <div class="plan-form-row-3">
        <label class="v2-field">
          <span>触发价 (元)</span>
          <input type="number" id="qp-trig" step="${pStep}" min="${pStep}" value="${initTrig ? Number(initTrig).toFixed(pDigits) : ''}" placeholder="选填">
        </label>
        <label class="v2-field">
          <span>止损价 (元)</span>
          <input type="number" id="qp-stop" step="${pStep}" min="${pStep}" value="${initStop ? Number(initStop).toFixed(pDigits) : ''}" placeholder="选填">
        </label>
        <label class="v2-field">
          <span>计划股数</span>
          <input type="number" id="qp-qty" step="${qtyStep}" min="${qtyMin}" value="${initQty || ''}" placeholder="${minLot}">
        </label>
      </div>
      <div class="plan-quick-fills">
        <span>触发价快填：</span>
        <button type="button" class="v2-btn sm" data-qp-fill="${lv.support_price || ''}">支撑 ${fmtNum(lv.support_price, pDigits)}</button>
        <button type="button" class="v2-btn sm" data-qp-fill="${detail.price || ''}">现价 ${fmtNum(detail.price, pDigits)}</button>
        <button type="button" class="v2-btn sm" data-qp-fill="${lv.resistance_price || ''}">压力 ${fmtNum(lv.resistance_price, pDigits)}</button>
      </div>
      <div class="llm-form-row-2">
        <label class="v2-field">
          <span>目标执行日</span>
          <input type="date" id="qp-date" value="${escapeHtml(initDate)}" required>
        </label>
        <label class="ac-check"><input type="checkbox" id="qp-notify">到价提醒（仅目标日）。未开启时，成交可独立记账，但缺少盘中触价证据</label>
      </div>
      <label class="v2-field">
        <span>计划依据与纪律</span>
        <textarea id="qp-rationale" rows="2" maxlength="220" placeholder="${escapeHtml(rationaleHint)}"></textarea>
      </label>
      <div class="v2-modal-foot">
        <a href="#review?plan_code=${encodeURIComponent(detail.code)}" class="v2-btn sm" id="qp-goto-review">查看全部计划 →</a>
        <button type="submit" class="v2-btn sm primary" id="qp-submit">保存明日计划</button>
      </div>
    </form>
  `;

  openModalEl(modal, byId('plan-modal-close'));
  const trigInp = byId('qp-trig');
  const qtyInp = byId('qp-qty');
  const submitBtn = byId('qp-submit');
  if (trigInp) {
    trigInp.oninput = () => { triggerEdited = true; };
  }

  for (const b of bodyEl.querySelectorAll('[data-qp-dir]')) {
    b.onclick = () => {
      dir = b.dataset.qpDir;
      for (const x of bodyEl.querySelectorAll('[data-qp-dir]')) {
        x.classList.toggle('active', x === b);
      }
      if (!triggerEdited && trigInp) {
        const nextP = suggestedTrigger(dir);
        if (nextP) trigInp.value = Number(nextP).toFixed(pDigits);
      }
      if (qtyInp) {
        const rule = planQtyConstraint(detail.code, dir);
        const isSellDir = dir === 'take_profit' || dir === 'stop_loss';
        qtyInp.min = rule.min;
        qtyInp.step = rule.step;
        if (dir === 'watch') {
          qtyInp.value = '';
        } else if (!qtyInp.value) {
          qtyInp.value = String(isSellDir && sellableQty > 0 ? sellableQty : (overrideQty ?? minLot));
        }
      }
    };
  }

  for (const fb of bodyEl.querySelectorAll('[data-qp-fill]')) {
    fb.onclick = () => {
      if (fb.dataset.qpFill && trigInp) {
        trigInp.value = Number(fb.dataset.qpFill).toFixed(pDigits);
        triggerEdited = true;
      }
    };
  }

  const gotoBtn = byId('qp-goto-review');
  if (gotoBtn) {
    gotoBtn.onclick = () => closeQuickPlanModal();
  }

  byId('quick-plan-form').onsubmit = async ev => {
    ev.preventDefault();
    submitBtn.disabled = true;
    submitBtn.textContent = '正在保存…';
    try {
      const savedPlan = await api('/api/v2/plans', 'POST', {
        code: detail.code,
        direction: dir,
        target_date: byId('qp-date').value,
        notify_on_hit: byId('qp-notify').checked,
        trigger_price: trigInp.value || null,
        stop_price: byId('qp-stop').value || null,
        quantity: qtyInp.value ? parseInt(qtyInp.value, 10) : null,
        rationale: byId('qp-rationale').value.trim(),
      });
      invalidateDataCache();
      Onboarding.done('plan',detail.code,savedPlan);
      closeQuickPlanModal();
      showToast(`已保存「${detail.name}」明日计划，可在「每日复盘」自动核验或一键转模拟单`);
      if (typeof onSaved === 'function') onSaved(savedPlan);
    } catch (err) {
      showToast(displayError(err));
      submitBtn.disabled = false;
      submitBtn.textContent = '保存明日计划';
    }
  };
  byId('qp-rationale')?.focus();
}

/* 全局周期切换 */
function syncModeSwitch() {
  for (const btn of document.querySelectorAll('.v2-mode-switch button')) {
    btn.classList.toggle('active', btn.dataset.mode === currentMode);
    btn.setAttribute('aria-pressed', String(btn.dataset.mode === currentMode));
  }
}

function initModeSwitch() {
  syncModeSwitch();
  for (const btn of document.querySelectorAll('.v2-mode-switch button')) {
    btn.onclick = () => {
      if (btn.dataset.mode === currentMode) return;
      currentMode = btn.dataset.mode;
      pkCompareMap.clear();
      const pkModalEl = byId('pk-modal');
      if (pkModalEl && !pkModalEl.hidden) closeModalEl(pkModalEl);
      invalidateDataCache();
      syncModeSwitch();
      renderRoute(true);
    };
  }
}

/* 140ms 防抖悬停预取：仅桌面精细鼠标生效，屏蔽触屏伪 hover 与路由切换残留计时器 */
function initHoverPrefetch() {
  let hoverTimer = null;
  let hoverPendingKey = null;
  let lastTouchAt = 0;

  function clearHover() {
    if (hoverTimer !== null) {
      clearTimeout(hoverTimer);
      hoverTimer = null;
    }
    hoverPendingKey = null;
  }

  function markTouch() {
    lastTouchAt = Date.now();
    clearHover();
  }

  function resolveHoverSpec(target) {
    if (!(target instanceof Element)) return null;
    const el = target.closest('[data-pick-code], [data-jump-stock], [data-hover-code], a[href^="#watch?code="], a[href^="#trade?code="]');
    if (!el) return null;
    if (el.dataset.pickCode) return {code: normalizeCodeClient(el.dataset.pickCode), period: currentPeriod};
    if (el.dataset.jumpStock) return {code: normalizeCodeClient(el.dataset.jumpStock), period: currentPeriod};
    if (el.dataset.hoverCode) return {code: normalizeCodeClient(el.dataset.hoverCode), period: currentPeriod};
    const href = el.getAttribute('href') || '';
    const qIdx = href.indexOf('?');
    if (qIdx < 0) return null;
    const qp = new URLSearchParams(href.slice(qIdx + 1));
    const code = normalizeCodeClient(qp.get('code') || '');
    if (!code) return null;
    return {code, period: href.startsWith('#trade') ? 'day' : currentPeriod, trade: href.startsWith('#trade')};
  }

  const hoverEvent = 'PointerEvent' in window ? 'pointerover' : 'mouseover';
  document.addEventListener(hoverEvent, ev => {
    if (!sessionChecked || redirectingToAuth) return;
    if (!shouldAllowHoverPrefetch({
      pointerType: ev.pointerType || '',
      sourceCapabilities: ev.sourceCapabilities || null,
      matchMedia: window.matchMedia,
      lastTouchAt,
      now: Date.now(),
    })) {
      clearHover();
      return;
    }
    const spec = resolveHoverSpec(ev.target);
    if (!spec || !spec.code) {
      clearHover();
      return;
    }
    const nextKey = `${spec.code}:${spec.period}:${currentMode}`;
    if (nextKey === hoverPendingKey) return;
    clearHover();
    const sKey = stockCacheKey(spec.code, spec.period, currentMode);
    const hit = readCache(sKey);
    if (
      (hit && hit.fresh)
      || inflightGets.has(sKey)
      || inflightGets.has(bootBundleInflightKey(spec.code, spec.period, currentMode))
    ) {
      return;
    }
    hoverPendingKey = nextKey;
    hoverTimer = setTimeout(() => {
      hoverTimer = null;
      hoverPendingKey = null;
      if (!shouldAllowHoverPrefetch({
        pointerType: ev.pointerType || '',
        matchMedia: window.matchMedia,
        lastTouchAt,
        now: Date.now(),
      })) {
        return;
      }
      prefetchStock(spec.code, spec.period, currentMode, !spec.trade);
    }, HOVER_PREFETCH_MS);
  });

  document.addEventListener('touchstart', markTouch, {passive: true});
  document.addEventListener('pointerdown', ev => {
    if (ev.pointerType && ev.pointerType !== 'mouse') markTouch();
    else clearHover();
  }, {passive: true});
  document.addEventListener('click', clearHover, {passive: true});
  document.addEventListener('click', ev => {
    const tipBtn = ev.target && typeof ev.target.closest === 'function'
      ? (ev.target.closest('[data-alpha-tip]') || ev.target.closest('.alpha-pill')?.querySelector?.('[data-alpha-tip]'))
      : null;
    if (tipBtn && tipBtn.dataset && tipBtn.dataset.alphaTip) {
      ev.preventDefault();
      showToast(tipBtn.dataset.alphaTip);
    }
  });
  window.addEventListener('hashchange', clearHover);
}

/* 全局全A股票快搜 */
function initGlobalSearch() {
  const input = byId('global-search');
  const box = byId('search-dropdown');
  if (!input || !box) return;
  let timer = null;
  let items = [];
  let activeIdx = -1;
  let reqSeq = 0;
  let lastFetchedQ = '';
  let inflightPromise = null;

  function closeBox() {
    clearTimeout(timer);
    reqSeq++;
    inflightPromise = null;
    lastFetchedQ = '';
    input.setAttribute('aria-expanded','false');
    input.removeAttribute('aria-activedescendant');
    box.hidden = true;
    box.replaceChildren();
    items = [];
    activeIdx = -1;
  }

  function selectStock(item) {
    closeBox();
    input.value = '';
    lastFetchedQ = '';
    const normCode = normalizeCodeClient(item.code);
    currentCode = normCode;
    Onboarding.done('pick');
    const {route} = parseRoute();
    if (route === 'watch') {
      watchRailReturn = null;
      window.history.replaceState(null, '', `#watch?code=${encodeURIComponent(normCode)}`);
      renderRoute(false, {
        explicitStockSwitch: true,
        source: 'search',
        targetCode: normCode,
        targetName: item.name || normCode,
      });
    } else {
      navigateTo('watch', {code: normCode});
    }
  }

  function paintList() {
    input.setAttribute('aria-expanded','true');
    if (activeIdx >= 0) input.setAttribute('aria-activedescendant','gs-match-'+activeIdx);
    else input.removeAttribute('aria-activedescendant');
    if (!items.length) {
      box.innerHTML = '<div style="padding:10px 12px;font-size:12px;color:var(--text-sub)">未找到匹配的 A 股代码或简称</div>';
      box.hidden = false;
      return;
    }
    box.innerHTML = items.map((it, idx) => `
      <button type="button" role="option" id="gs-match-${idx}" aria-selected="${idx === activeIdx}" tabindex="-1" class="search-opt${idx === activeIdx ? ' active' : ''}" data-idx="${idx}" data-hover-code="${escapeHtml(it.code)}">
        <span><strong>${escapeHtml(it.name)}</strong> <small>${escapeHtml(it.code)}</small></span>
        <span class="board-tag">${escapeHtml(it.board)}</span>
      </button>
    `).join('');
    box.hidden = false;
    const activeEl = box.querySelector('.search-opt.active');
    if (activeEl && activeEl.scrollIntoView) activeEl.scrollIntoView({block: 'nearest'});
    for (const el of box.querySelectorAll('.search-opt')) {
      el.onclick = () => {
        const picked = items[Number(el.dataset.idx)];
        if (picked) selectStock(picked);
      };
    }
  }

  function runSearchNow(q) {
    const clean = q.trim();
    if (!clean) {
      closeBox();
      lastFetchedQ = '';
      inflightPromise = null;
      return Promise.resolve([]);
    }
    if (clean === lastFetchedQ && !box.hidden) {
      return Promise.resolve(items);
    }
    const mySeq = ++reqSeq;
    const p = api('/api/v2/search?' + new URLSearchParams({q: clean}))
      .then(res => {
        if (mySeq !== reqSeq) return items;
        lastFetchedQ = clean;
        items = res.items || [];
        activeIdx = items.length ? 0 : -1;
        paintList();
        return items;
      })
      .catch(() => {
        if (mySeq === reqSeq) {
          closeBox();
          box.textContent = '搜索暂时不可用，按回车重试';
          box.hidden = false;
          input.setAttribute('aria-expanded','true');
        }
        return [];
      })
      .finally(() => {
        if (mySeq === reqSeq) inflightPromise = null;
      });
    inflightPromise = p;
    return p;
  }

  input.addEventListener('input', () => {
    closeBox();
    const q = input.value.trim();
    if (q) timer = setTimeout(() => runSearchNow(q), 110);
  });

  input.addEventListener('keydown', async ev => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === 'Escape') {
      clearTimeout(timer);
      closeBox();
      input.blur();
      return;
    }
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      const q = input.value.trim();
      if (!q) return;
      if (box.hidden || q !== lastFetchedQ) {
        clearTimeout(timer);
        await runSearchNow(q);
        return;
      }
      if (!items.length) return;
      activeIdx = ev.key === 'ArrowDown'
        ? (activeIdx + 1) % items.length
        : (activeIdx - 1 + items.length) % items.length;
      paintList();
      return;
    }
    if (ev.key === 'Enter') {
      const q = input.value.trim();
      if (!q) return;
      ev.preventDefault();
      clearTimeout(timer);
      if (inflightPromise) await inflightPromise;
      else if (q !== lastFetchedQ || box.hidden) await runSearchNow(q);
      if (input.value.trim() !== q || q !== lastFetchedQ || box.hidden || hasOpenModal()) return;
      const picked = items[activeIdx >= 0 ? activeIdx : 0];
      if (picked) selectStock(picked);
    }
  });

  function closeOutside(ev) {
    if (!byId('global-search-wrap')?.contains(ev.target)) closeBox();
  }
  document.addEventListener('click', closeOutside);
  document.addEventListener('focusin', closeOutside);
  window.addEventListener('hashchange', closeBox);

  document.addEventListener('keydown', ev => {
    if (ev.key !== '/') return;
    if (!shortcutKeyAllowed(ev, buildKeyboardShortcutState(ev))) return;
    ev.preventDefault();
    input.focus();
  });
}

/* 顶部市场全景条组件 */
function renderMarketStripHtml(overview) {
  if (overview.unavailable) return '<div class="radar-warning" role="status">大盘行情暂时不可用，市场温度与行业排名暂停显示。</div>';
  const indices = overview.indices || [];
  const b = overview.breadth || {};
  const sess = overview.session || {is_trading_hours: false, label: ''};
  const breadthAvail = b.available !== false && b.temperature != null;
  const hasTurnover = b.total_turnover_yi != null && Number.isFinite(Number(b.total_turnover_yi)) && Number(b.total_turnover_yi) > 0;
  const total = breadthAvail ? Math.max(1, (b.up_count || 0) + (b.down_count || 0) + (b.flat_count || 0)) : 1;
  const upW = breadthAvail ? ((b.up_count || 0) / total * 100).toFixed(1) : '0.0';
  const flatW = breadthAvail ? ((b.flat_count || 0) / total * 100).toFixed(1) : '100.0';
  const downW = breadthAvail ? ((b.down_count || 0) / total * 100).toFixed(1) : '0.0';
  const tempTone = !breadthAvail ? 'neutral' : (b.temperature >= 58 ? 'bull' : b.temperature >= 38 ? 'watch' : 'bear');
  const trafficCode = !breadthAvail ? '' : (b.temperature >= 58 ? 'green' : (b.temperature >= 38 ? 'yellow' : 'red'));
  const trafficBadgeHtml = trafficCode
    ? `<span class="traffic-pill ${trafficCode}">${trafficCode === 'green' ? '🟢 偏暖可攻' : (trafficCode === 'yellow' ? '🟡 震荡均衡' : '🔴 偏冷防守')}</span>`
    : '';

  const idxHtml = indices.map(idx => {
    const isMissing = Boolean(idx.missing) || idx.price == null;
    if (isMissing) {
      return `<div class="v2-card idx-card">
      <div class="idx-head">
        <span>${escapeHtml(idx.name)}</span>
        <span class="flat">缺该日行情</span>
      </div>
      <div class="idx-price-row">
        <strong class="idx-price flat" style="font-size:15px">缺失</strong>
        <span class="idx-chg flat">—</span>
      </div>
    </div>`;
    }
    const pxDigits = String(idx.code || '').startsWith('sh.51') || String(idx.code || '').startsWith('sz.15') ? 3 : 2;
    const cls = signClass(idx.pct_change);
    return `<div class="v2-card idx-card">
      <div class="idx-head">
        <span>${escapeHtml(idx.name)}</span>
        <span>${idx.turnover_yi ? `${fmtNum(idx.turnover_yi, 0)}亿` : ''}</span>
      </div>
      <div class="idx-price-row">
        <strong class="idx-price ${cls}">${fmtNum(idx.price, pxDigits)}</strong>
        <span class="idx-chg ${cls}">${idx.pct_change != null ? fmtPct(idx.pct_change) : '—'}</span>
      </div>
    </div>`;
  }).join('');

  const proxySectors = overview.leading_sectors?.some(s => s.proxy);
  const sectorsHtml = (overview.leading_sectors || []).slice(0, 5).map(sec => {
    const secShort = formatIndustryDisplay(sec.name);
    return `
    <span class="sector-chip">
      ${sec.board_code
        ? `<button type="button" class="sector-jump-btn" data-jump-sector="${escapeHtml(sec.board_code)}" title="点击穿透查看「${escapeHtml(sec.name)}」板块全部成分股评分">${escapeHtml(secShort)}</button>`
        : `<strong title="${escapeHtml(sec.name)}">${escapeHtml(secShort)}</strong>`}
      <b class="${signClass(sec.pct_change)}">${fmtPct(sec.pct_change)}</b>
      ${sec.proxy ? `<small>ETF ${escapeHtml(sec.proxy)}</small>` : sec.leader_code
        ? `<button type="button" data-jump-stock="${escapeHtml(sec.leader_code)}">${escapeHtml(sec.leader_name)}</button>`
        : `<span class="flat">${escapeHtml(sec.leader_name)}</span>`}
    </span>
  `;
  }).join('');

  const lagHtml = (overview.lagging_sectors || []).slice(0, 2).map(sec => {
    const secShort = formatIndustryDisplay(sec.name);
    return `
    <span class="sector-chip">
      ${sec.board_code
        ? `<button type="button" class="sector-jump-btn" data-jump-sector="${escapeHtml(sec.board_code)}" title="点击查看「${escapeHtml(sec.name)}」板块成分股">${escapeHtml(secShort)}</button>`
        : `<strong title="${escapeHtml(sec.name)}">${escapeHtml(secShort)}</strong>`}
      <b class="${signClass(sec.pct_change)}">${fmtPct(sec.pct_change)}</b>
      ${sec.proxy ? `<small>ETF ${escapeHtml(sec.proxy)}</small>` : ''}
    </span>
  `;
  }).join('');
  const defaultHint = !breadthAvail
    ? '该历史日期未存档全市场涨跌家数与情绪温度'
    : (b.temperature >= 58
      ? '涨多跌少情绪偏暖，适合围绕主线回踩低吸'
      : (b.temperature >= 42 ? '盘面强弱分化，建议去弱留强严守触发纪律' : '亏钱效应偏重，建议控仓防守少追高'));
  const defaultCap = !breadthAvail
    ? null
    : (b.temperature >= 75 ? 80 : (b.temperature >= 58 ? 70 : (b.temperature >= 42 ? 50 : (b.temperature >= 26 ? 30 : 15))));
  const actionHint = b.action_hint || defaultHint;
  const posCap = b.suggested_pos_cap_pct ?? defaultCap;

  const shIdx = indices.find(x => !x.missing && x.price != null) || indices[0] || null;
  const shDigits = shIdx && (String(shIdx.code || '').startsWith('sh.51') || String(shIdx.code || '').startsWith('sz.15')) ? 3 : 2;
  const shCompact = shIdx
    ? ((!shIdx.missing && shIdx.price != null)
      ? `<span><b>${escapeHtml(shIdx.name)}</b> <b class="${signClass(shIdx.pct_change)}">${fmtNum(shIdx.price, shDigits)}${shIdx.pct_change != null ? ` (${fmtPct(shIdx.pct_change)})` : ''}</b></span>`
      : `<span><b>${escapeHtml(shIdx.name)}</b> <span class="flat">缺 ${escapeHtml(overview.trade_date || '')} 行情</span></span>`)
    : '';
  const mobileTempSpan = breadthAvail
    ? `<span>${trafficCode === 'green' ? '🟢' : (trafficCode === 'yellow' ? '🟡' : '🔴')} 温度 <b>${b.temperature}°</b> <span class="pill ${tempTone}">${escapeHtml(b.temperature_label)}</span></span>`
    : `<span>温度 <span class="pill neutral">${escapeHtml(b.temperature_label || '历史未存档')}</span></span>`;
  const mobileCapSpan = breadthAvail
    ? `<span>仓位≤<b>${posCap}%</b> · 两市<b>${hasTurnover ? `${fmtNum(b.total_turnover_yi / 10000, 2)}万亿` : '—'}</b></span>`
    : `<span>${hasTurnover ? `两市<b>${fmtNum(b.total_turnover_yi / 10000, 2)}万亿</b>` : '两市成交额未存档'} · 截止 <b>${escapeHtml(overview.trade_date || '')}</b></span>`;
  const tempCardBody = breadthAvail
    ? `
        <div class="temp-top">
          <span>市场温度 <strong>${b.temperature}°</strong> <span class="pill ${tempTone}">${escapeHtml(b.temperature_label)}</span> ${trafficBadgeHtml}</span>
          <span class="temp-turnover">两市 <strong>${hasTurnover ? `${fmtNum(b.total_turnover_yi / 10000, 2)}万亿` : '—'}</strong></span>
        </div>
        <div class="temp-bar" aria-hidden="true">
          <i class="b-up" style="width:${upW}%"></i>
          <i class="b-flat" style="width:${flatW}%"></i>
          <i class="b-down" style="width:${downW}%"></i>
        </div>
        <div class="temp-foot">
          <span class="up">涨 ${b.up_count}</span>
          <span>平 ${b.flat_count}</span>
          <span class="down">跌 ${b.down_count}</span>
        </div>
        <div class="temp-guidance-row" title="${escapeHtml(actionHint)}">
          <span>${escapeHtml(actionHint)}</span>
          <b>参考仓位 ≤ ${posCap}%</b>
        </div>`
    : `
        <div class="temp-top">
          <span>市场温度 <span class="pill neutral">${escapeHtml(b.temperature_label || '历史未存档')}</span></span>
          <span class="temp-turnover">两市 <strong>${hasTurnover ? `${fmtNum(b.total_turnover_yi / 10000, 2)}万亿` : '未存档'}</strong></span>
        </div>
        <div class="temp-foot" style="margin-top:8px">
          <span class="flat">涨跌家数与盘中温度缺失</span>
        </div>
        <div class="temp-guidance-row" title="${escapeHtml(actionHint)}">
          <span>${escapeHtml(actionHint)}</span>
        </div>`;
  const sectorFallbackNote = (overview.sectors_available === false || overview.is_historical_snapshot)
    ? escapeHtml(overview.sectors_unavailable_note || '历史日期无板块涨跌排行存档')
    : '板块数据同步中';

  return `
    <div class="v2-card mobile-market-compact" aria-label="移动端大盘与温度速览">
      ${shCompact}
      ${mobileTempSpan}
      ${mobileCapSpan}
    </div>
    <section class="market-strip" aria-label="核心指数与市场温度">
      ${idxHtml}
      <div class="v2-card temp-card">${tempCardBody}
      </div>
    </section>
    <div class="v2-card sector-ribbon">
      <span class="sector-ribbon-label">${proxySectors ? 'ETF 参考' : '领涨主线'}</span>
      ${sectorsHtml || `<span class="flat">${sectorFallbackNote}</span>`}
      ${lagHtml ? `<span class="sector-lag-sep" aria-hidden="true"></span><span class="sector-ribbon-label" style="color:var(--down-c)">${proxySectors ? '相对落后' : '领跌'}</span>${lagHtml}` : ''}
      <span class="session-tag">
        <i class="session-dot${sess.is_trading_hours ? ' live' : ''}"></i>
        <span>${escapeHtml(overview.trade_date)} · ${escapeHtml(sess.label)}</span>
      </span>
    </div>
  `;
}

function cleanupActiveChart() {
  if (activeChartCleanup) {
    activeChartCleanup();
    activeChartCleanup = null;
  }
}

/* 高清交互式 K 线与分时 Canvas 绘图引擎（离屏底图缓存 + rAF 120fps 十字准星合成 + 事件锚点 D/E/U/R/N） */
function mountStockChart(container, hudEl, chartData, levels, subInd, chartMarkers = []) {
  cleanupActiveChart();
  if (!container) return;
  const canvas = container.querySelector('canvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const baseCanvas = document.createElement('canvas');
  const baseCtx = baseCanvas.getContext('2d');

  let hoverIndex = -1;
  let renderedHoverIndex = -2;
  let renderedHudIndex = -2;
  let baseDirty = true;
  let hasPendingMove = false;
  let pendingClientX = 0;
  let rafId = 0;
  let layout = null;
  const pxDigits = priceDigitsForCode(chartData && chartData.code ? chartData.code : currentCode);

  const numOr = (v, fallback) => (v === null || v === undefined ? fallback : v);

  function palette() {
    const dark = document.documentElement.getAttribute('data-theme') === 'dark';
    return {
      bg: dark ? '#131e35' : '#f8fafd',
      grid: dark ? 'rgba(148, 163, 184, 0.13)' : 'rgba(100, 116, 139, 0.14)',
      axis: dark ? '#8fa3c4' : '#5b6d86',
      text: dark ? '#edf3fc' : '#10203a',
      up: dark ? '#f54856' : '#d92d3a',
      down: dark ? '#16c08d' : '#0d8a68',
      ma5: '#e67e22',
      ma10: '#2980b9',
      ma20: '#9b59b6',
      ma60: '#16a085',
      cross: dark ? 'rgba(226, 232, 240, 0.45)' : 'rgba(30, 41, 59, 0.38)',
      res: dark ? '#60a5fa' : '#2563eb',
      sup: dark ? '#fbbf24' : '#d97706',
      stop: dark ? '#94a3b8' : '#64748b',
    };
  }

  function renderIntradayBase(W, H, dpr, pal) {
    const points = Array.isArray(chartData.points) ? chartData.points : [];
    baseCtx.fillStyle = pal.bg;
    baseCtx.fillRect(0, 0, W, H);

    if (!points.length) {
      baseCtx.fillStyle = pal.axis;
      baseCtx.font = '13px Inter, sans-serif';
      baseCtx.textAlign = 'center';
      baseCtx.fillText('暂无当日分时明细', W / 2, H / 2);
      return {mode: 'intraday', empty: true, W, H, dpr, pal, plotW: 0};
    }

    const padL = 54, padR = 64, padT = 16, padB = 24;
    const mainH = Math.round((H - padT - padB) * 0.72);
    const gapH = 14;
    const subTop = padT + mainH + gapH;
    const subH = H - subTop - padB;
    const plotW = W - padL - padR;

    const prevC = chartData.prev_close !== null && chartData.prev_close !== undefined && chartData.prev_close > 0
      ? chartData.prev_close
      : points[0].price;
    let maxDiff = prevC * 0.01;
    for (let i = 0; i < points.length; i++) {
      const dp = Math.abs(points[i].price - prevC);
      const da = Math.abs(points[i].avg_price - prevC);
      if (dp > maxDiff) maxDiff = dp;
      if (da > maxDiff) maxDiff = da;
    }
    maxDiff *= 1.08;
    const yMax = prevC + maxDiff;
    const yMin = prevC - maxDiff;
    const yOf = val => padT + (1 - (val - yMin) / (yMax - yMin)) * mainH;
    const totalSlots = Math.max(241, points.length);

    baseCtx.strokeStyle = pal.grid;
    baseCtx.lineWidth = 1;
    baseCtx.beginPath();
    for (let i = 0; i <= 4; i++) {
      const y = padT + (mainH / 4) * i;
      baseCtx.moveTo(padL, y);
      baseCtx.lineTo(W - padR, y);
    }
    baseCtx.stroke();
    baseCtx.font = '11px Inter, sans-serif';
    for (let i = 0; i <= 4; i++) {
      const y = padT + (mainH / 4) * i;
      const val = yMax - ((yMax - yMin) / 4) * i;
      const pct = (val / prevC - 1) * 100;
      baseCtx.fillStyle = i < 2 ? pal.up : i > 2 ? pal.down : pal.axis;
      baseCtx.textAlign = 'right';
      baseCtx.fillText(val.toFixed(pxDigits), padL - 6, y + 4);
      baseCtx.textAlign = 'left';
      baseCtx.fillText(`${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`, W - padR + 5, y + 4);
    }

    baseCtx.save();
    baseCtx.setLineDash([4, 4]);
    baseCtx.strokeStyle = pal.axis;
    baseCtx.beginPath();
    baseCtx.moveTo(padL, yOf(prevC));
    baseCtx.lineTo(W - padR, yOf(prevC));
    baseCtx.stroke();
    baseCtx.restore();

    const nPts = points.length;
    const xStep = plotW / (totalSlots - 1);
    const ySpan = yMax - yMin;
    const yBottom = padT + mainH;
    const yMult = mainH / ySpan;
    baseCtx.beginPath();
    for (let idx = 0; idx < nPts; idx++) {
      const x = padL + idx * xStep;
      const y = yBottom - (points[idx].price - yMin) * yMult;
      if (idx === 0) baseCtx.moveTo(x, y); else baseCtx.lineTo(x, y);
    }
    baseCtx.strokeStyle = pal.res;
    baseCtx.lineWidth = 1.8;
    baseCtx.stroke();

    const grad = baseCtx.createLinearGradient(0, padT, 0, yBottom);
    grad.addColorStop(0, 'rgba(37, 99, 235, 0.22)');
    grad.addColorStop(1, 'rgba(37, 99, 235, 0.01)');
    baseCtx.lineTo(padL + (nPts - 1) * xStep, yBottom);
    baseCtx.lineTo(padL, yBottom);
    baseCtx.closePath();
    baseCtx.fillStyle = grad;
    baseCtx.fill();

    baseCtx.beginPath();
    for (let idx = 0; idx < nPts; idx++) {
      const x = padL + idx * xStep;
      const y = yBottom - (points[idx].avg_price - yMin) * yMult;
      if (idx === 0) baseCtx.moveTo(x, y); else baseCtx.lineTo(x, y);
    }
    baseCtx.strokeStyle = '#e67e22';
    baseCtx.lineWidth = 1.3;
    baseCtx.stroke();

    let maxVol = 1;
    for (let i = 0; i < nPts; i++) {
      if (points[i].volume > maxVol) maxVol = points[i].volume;
    }
    const barW = Math.max(1, plotW / totalSlots * 0.72);
    const halfBarW = barW * 0.5;
    const volBaseY = subTop + subH;
    const volScale = subH / maxVol;
    // 按红涨绿跌分两路 Path 批量填充成交量柱，将 241 次 fillRect 压缩为 2 次 fill
    baseCtx.beginPath();
    let hasUpVol = false;
    for (let idx = 0; idx < nPts; idx++) {
      const pt = points[idx];
      const prevP = idx > 0 ? points[idx - 1].price : prevC;
      if (pt.price >= prevP) {
        const bh = pt.volume * volScale;
        baseCtx.rect(padL + idx * xStep - halfBarW, volBaseY - bh, barW, bh);
        hasUpVol = true;
      }
    }
    if (hasUpVol) {
      baseCtx.fillStyle = pal.up;
      baseCtx.fill();
    }
    baseCtx.beginPath();
    let hasDnVol = false;
    for (let idx = 0; idx < nPts; idx++) {
      const pt = points[idx];
      const prevP = idx > 0 ? points[idx - 1].price : prevC;
      if (pt.price < prevP) {
        const bh = pt.volume * volScale;
        baseCtx.rect(padL + idx * xStep - halfBarW, volBaseY - bh, barW, bh);
        hasDnVol = true;
      }
    }
    if (hasDnVol) {
      baseCtx.fillStyle = pal.down;
      baseCtx.fill();
    }

    return {
      mode: 'intraday',
      empty: false,
      W,
      H,
      dpr,
      pal,
      padL,
      padR,
      padT,
      padB,
      plotW,
      points,
      prevC,
      yMin,
      yMax,
      mainH,
      totalSlots,
    };
  }

  function renderKlineBase(W, H, dpr, pal) {
    const allBars = Array.isArray(chartData.bars) ? chartData.bars : [];
    baseCtx.fillStyle = pal.bg;
    baseCtx.fillRect(0, 0, W, H);

    if (!allBars.length) {
      baseCtx.fillStyle = pal.axis;
      baseCtx.font = '13px Inter, sans-serif';
      baseCtx.textAlign = 'center';
      baseCtx.fillText('暂无历史 K 线数据', W / 2, H / 2);
      return {mode: 'kline', empty: true, W, H, dpr, pal, plotW: 0};
    }

    const count = Math.min(allBars.length, Math.max(30, klineZoomCount));
    const bars = allBars.slice(-count);
    const padL = 56, padR = 86, padT = 14, padB = 28;
    const mainH = Math.round((H - padT - padB) * 0.66);
    const gapH = 22;
    const subTop = padT + mainH + gapH;
    const subH = H - subTop - padB;
    const plotW = W - padL - padR;

    const nBars = bars.length;
    let yMax = -Infinity;
    let yMin = Infinity;
    for (let i = 0; i < nBars; i++) {
      const b = bars[i];
      if (b.high > yMax) yMax = b.high;
      if (b.low < yMin) yMin = b.low;
      const m5 = b.ma5, m10 = b.ma10, m20 = b.ma20, m60 = b.ma60;
      if (m5 !== null && m5 !== undefined) { if (m5 > yMax) yMax = m5; if (m5 < yMin) yMin = m5; }
      if (m10 !== null && m10 !== undefined) { if (m10 > yMax) yMax = m10; if (m10 < yMin) yMin = m10; }
      if (m20 !== null && m20 !== undefined) { if (m20 > yMax) yMax = m20; if (m20 < yMin) yMin = m20; }
      if (m60 !== null && m60 !== undefined) { if (m60 > yMax) yMax = m60; if (m60 < yMin) yMin = m60; }
    }
    if (levels && showKlineLevels && chartData.period === 'day') {
      for (const lvKey of ['resistance_price', 'support_price', 'stop_loss_price']) {
        const v = levels[lvKey];
        if (v !== null && v !== undefined && v > 0 && v < yMax * 1.25 && v > yMin * 0.78) {
          if (v > yMax) yMax = v;
          if (v < yMin) yMin = v;
        }
      }
    }
    const span = Math.max(0.02, yMax - yMin);
    yMax += span * 0.06;
    yMin = Math.max(0, yMin - span * 0.06);

    const ySpan = yMax - yMin;
    const yBottom = padT + mainH;
    const yScale = mainH / ySpan;
    const stepX = plotW / nBars;
    const xBase = padL + stepX * 0.5;
    const candleW = Math.max(2, Math.min(13, stepX * 0.68));
    const halfCandleW = candleW * 0.5;
    const xOf = idx => xBase + stepX * idx;

    // 合并主图 5 条水平网格线为单次 Path Stroke
    baseCtx.strokeStyle = pal.grid;
    baseCtx.lineWidth = 1;
    baseCtx.beginPath();
    for (let i = 0; i <= 4; i++) {
      const y = padT + (mainH / 4) * i;
      baseCtx.moveTo(padL, y);
      baseCtx.lineTo(W - padR, y);
    }
    baseCtx.stroke();
    baseCtx.font = '11px Inter, sans-serif';
    baseCtx.fillStyle = pal.axis;
    baseCtx.textAlign = 'right';
    for (let i = 0; i <= 4; i++) {
      const y = padT + (mainH / 4) * i;
      const val = yMax - (ySpan / 4) * i;
      baseCtx.fillText(val.toFixed(pxDigits), padL - 6, y + 4);
    }

    if (levels && showKlineLevels && chartData.period === 'day') {
      const overlays = [
        {price: levels.resistance_price, label: '压力', color: pal.res},
        {price: levels.support_price, label: '支撑', color: pal.sup},
        {price: levels.stop_loss_price, label: '止损', color: pal.stop},
      ].filter(ov => ov.price !== null && ov.price !== undefined && ov.price > 0 && ov.price >= yMin && ov.price <= yMax)
        .map(ov => ({...ov, y: yBottom - (ov.price - yMin) * yScale}));
      // 价位接近时保持虚线精确落点，右侧文字标签按纵坐标避让防止重叠
      const minGap = 13;
      const topLim = padT + 10;
      const botLim = yBottom - 3;
      const sortedOv = [...overlays].sort((a, b) => a.y - b.y);
      let prevLabelY = topLim - minGap;
      for (const ov of sortedOv) {
        ov.labelY = Math.min(botLim, Math.max(ov.y + 3.5, prevLabelY + minGap));
        prevLabelY = ov.labelY;
      }
      for (let i = sortedOv.length - 2; i >= 0; i--) {
        if (sortedOv[i + 1].labelY - sortedOv[i].labelY < minGap) {
          sortedOv[i].labelY = Math.max(topLim, sortedOv[i + 1].labelY - minGap);
        }
      }
      for (const ov of overlays) {
        baseCtx.save();
        baseCtx.setLineDash([5, 4]);
        baseCtx.strokeStyle = ov.color;
        baseCtx.lineWidth = 1.15;
        baseCtx.beginPath();
        baseCtx.moveTo(padL, ov.y);
        baseCtx.lineTo(W - padR, ov.y);
        baseCtx.stroke();
        baseCtx.fillStyle = ov.color;
        baseCtx.font = '600 10.5px Inter, sans-serif';
        baseCtx.textAlign = 'left';
        baseCtx.fillText(`${ov.label} ${ov.price.toFixed(pxDigits)}`, W - padR + 4, ov.labelY);
        baseCtx.restore();
      }
    }

    // K 线蜡烛图按 Z-Order（影线 -> 实体）与颜色分批构建 Path，将 ~280 次独立绘制指令压缩至 <=5 次
    baseCtx.lineWidth = 1.1;
    let hasUp = false;
    let hasDown = false;
    baseCtx.beginPath();
    for (let idx = 0; idx < nBars; idx++) {
      const b = bars[idx];
      if (b.close >= b.open) {
        const cx = xBase + stepX * idx;
        baseCtx.moveTo(cx, yBottom - (b.high - yMin) * yScale);
        baseCtx.lineTo(cx, yBottom - (b.low - yMin) * yScale);
        hasUp = true;
      }
    }
    if (hasUp) {
      baseCtx.strokeStyle = pal.up;
      baseCtx.stroke();
    }

    baseCtx.beginPath();
    for (let idx = 0; idx < nBars; idx++) {
      const b = bars[idx];
      if (b.close < b.open) {
        const cx = xBase + stepX * idx;
        baseCtx.moveTo(cx, yBottom - (b.high - yMin) * yScale);
        baseCtx.lineTo(cx, yBottom - (b.low - yMin) * yScale);
        hasDown = true;
      }
    }
    if (hasDown) {
      baseCtx.strokeStyle = pal.down;
      baseCtx.stroke();
    }

    if (hasUp) {
      baseCtx.beginPath();
      for (let idx = 0; idx < nBars; idx++) {
        const b = bars[idx];
        if (b.close >= b.open) {
          const cx = xBase + stepX * idx;
          const topY = yBottom - (b.close - yMin) * yScale;
          const botY = yBottom - (b.open - yMin) * yScale;
          const bodyH = botY - topY > 1.4 ? botY - topY : 1.4;
          baseCtx.rect(cx - halfCandleW, topY, candleW, bodyH);
        }
      }
      if (candleW >= 5) {
        baseCtx.fillStyle = pal.bg;
        baseCtx.fill();
        baseCtx.strokeStyle = pal.up;
        baseCtx.stroke();
      } else {
        baseCtx.fillStyle = pal.up;
        baseCtx.fill();
      }
    }

    if (hasDown) {
      baseCtx.beginPath();
      for (let idx = 0; idx < nBars; idx++) {
        const b = bars[idx];
        if (b.close < b.open) {
          const cx = xBase + stepX * idx;
          const topY = yBottom - (b.open - yMin) * yScale;
          const botY = yBottom - (b.close - yMin) * yScale;
          const bodyH = botY - topY > 1.4 ? botY - topY : 1.4;
          baseCtx.rect(cx - halfCandleW, topY, candleW, bodyH);
        }
      }
      baseCtx.fillStyle = pal.down;
      baseCtx.fill();
    }

    const maSpecs = [
      ['ma5', pal.ma5],
      ['ma10', pal.ma10],
      ['ma20', pal.ma20],
      ['ma60', pal.ma60],
    ];
    for (const [key, color] of maSpecs) {
      baseCtx.beginPath();
      let started = false;
      for (let idx = 0; idx < nBars; idx++) {
        const v = bars[idx][key];
        if (v === null || v === undefined) continue;
        const x = xBase + stepX * idx;
        const y = yBottom - (v - yMin) * yScale;
        if (!started) { baseCtx.moveTo(x, y); started = true; } else baseCtx.lineTo(x, y);
      }
      if (started) {
        baseCtx.strokeStyle = color;
        baseCtx.lineWidth = 1.35;
        baseCtx.stroke();
      }
    }

    baseCtx.strokeStyle = pal.grid;
    baseCtx.lineWidth = 1;
    baseCtx.beginPath();
    baseCtx.moveTo(padL, subTop);
    baseCtx.lineTo(W - padR, subTop);
    baseCtx.moveTo(padL, subTop + subH);
    baseCtx.lineTo(W - padR, subTop + subH);
    baseCtx.stroke();

    const subTitles = {vol: '成交量 VOL', macd: 'MACD (12,26,9)', kdj: 'KDJ (9,3,3)', rsi: 'RSI (14)'};
    baseCtx.fillStyle = pal.axis;
    baseCtx.font = '600 10px Inter, sans-serif';
    baseCtx.textAlign = 'left';
    baseCtx.fillText(subTitles[subInd] ? subTitles[subInd] : '', padL + 4, subTop - 5);

    if (subInd === 'vol') {
      let maxV = 1;
      for (let i = 0; i < nBars; i++) {
        const v = numOr(bars[i].volume, 0);
        if (v > maxV) maxV = v;
      }
      const maxBarH = subH - 6;
      const vScale = maxBarH / maxV;
      const vBaseY = subTop + subH;
      baseCtx.beginPath();
      let hasUpV = false;
      for (let idx = 0; idx < nBars; idx++) {
        const b = bars[idx];
        if (b.close >= b.open) {
          const rawH = numOr(b.volume, 0) * vScale;
          const bh = rawH < maxBarH ? rawH : maxBarH;
          baseCtx.rect(xBase + stepX * idx - halfCandleW, vBaseY - bh, candleW, bh);
          hasUpV = true;
        }
      }
      if (hasUpV) {
        baseCtx.fillStyle = pal.up;
        baseCtx.fill();
      }
      baseCtx.beginPath();
      let hasDnV = false;
      for (let idx = 0; idx < nBars; idx++) {
        const b = bars[idx];
        if (b.close < b.open) {
          const rawH = numOr(b.volume, 0) * vScale;
          const bh = rawH < maxBarH ? rawH : maxBarH;
          baseCtx.rect(xBase + stepX * idx - halfCandleW, vBaseY - bh, candleW, bh);
          hasDnV = true;
        }
      }
      if (hasDnV) {
        baseCtx.fillStyle = pal.down;
        baseCtx.fill();
      }
    } else if (subInd === 'macd') {
      let maxAbs = 0.05;
      for (let i = 0; i < nBars; i++) {
        const b = bars[i];
        const ad = Math.abs(numOr(b.macd_dif, 0));
        const ae = Math.abs(numOr(b.macd_dea, 0));
        const ah = Math.abs(numOr(b.macd_hist, 0));
        if (ad > maxAbs) maxAbs = ad;
        if (ae > maxAbs) maxAbs = ae;
        if (ah > maxAbs) maxAbs = ah;
      }
      const mBound = maxAbs * 1.12;
      const mScale = subH / (2 * mBound);
      const zeroY = subTop + subH * 0.5;
      baseCtx.strokeStyle = pal.grid;
      baseCtx.beginPath();
      baseCtx.moveTo(padL, zeroY);
      baseCtx.lineTo(W - padR, zeroY);
      baseCtx.stroke();

      const histHalfW = Math.max(1.5, candleW * 0.35);
      const histW = Math.max(3, candleW * 0.7);
      baseCtx.beginPath();
      let hasPosH = false;
      for (let idx = 0; idx < nBars; idx++) {
        const h = numOr(bars[idx].macd_hist, 0);
        if (h >= 0) {
          const y = zeroY - h * mScale;
          const hh = zeroY - y > 1 ? zeroY - y : 1;
          baseCtx.rect(xBase + stepX * idx - histHalfW, y, histW, hh);
          hasPosH = true;
        }
      }
      if (hasPosH) {
        baseCtx.fillStyle = pal.up;
        baseCtx.fill();
      }
      baseCtx.beginPath();
      let hasNegH = false;
      for (let idx = 0; idx < nBars; idx++) {
        const h = numOr(bars[idx].macd_hist, 0);
        if (h < 0) {
          const y = zeroY - h * mScale;
          const hh = y - zeroY > 1 ? y - zeroY : 1;
          baseCtx.rect(xBase + stepX * idx - histHalfW, zeroY, histW, hh);
          hasNegH = true;
        }
      }
      if (hasNegH) {
        baseCtx.fillStyle = pal.down;
        baseCtx.fill();
      }
      for (const [k, col] of [['macd_dif', pal.ma5], ['macd_dea', pal.ma10]]) {
        baseCtx.beginPath();
        for (let idx = 0; idx < nBars; idx++) {
          const x = xBase + stepX * idx, y = zeroY - numOr(bars[idx][k], 0) * mScale;
          if (idx === 0) baseCtx.moveTo(x, y); else baseCtx.lineTo(x, y);
        }
        baseCtx.strokeStyle = col;
        baseCtx.lineWidth = 1.25;
        baseCtx.stroke();
      }
    } else if (subInd === 'kdj') {
      const kyOf = v => subTop + (1 - Math.max(-10, Math.min(110, v)) / 120) * subH;
      for (const [k, col] of [['kdj_k', pal.ma5], ['kdj_d', pal.ma10], ['kdj_j', pal.ma20]]) {
        baseCtx.beginPath();
        for (let idx = 0; idx < nBars; idx++) {
          const x = xBase + stepX * idx, y = kyOf(numOr(bars[idx][k], 50));
          if (idx === 0) baseCtx.moveTo(x, y); else baseCtx.lineTo(x, y);
        }
        baseCtx.strokeStyle = col;
        baseCtx.lineWidth = 1.25;
        baseCtx.stroke();
      }
    } else if (subInd === 'rsi') {
      const ryOf = v => subTop + (1 - Math.max(0, Math.min(100, v)) / 100) * subH;
      baseCtx.save();
      baseCtx.setLineDash([3, 3]);
      baseCtx.strokeStyle = pal.grid;
      baseCtx.beginPath();
      for (const lv of [30, 70]) {
        const y = ryOf(lv);
        baseCtx.moveTo(padL, y);
        baseCtx.lineTo(W - padR, y);
      }
      baseCtx.stroke();
      baseCtx.restore();
      baseCtx.beginPath();
      for (let idx = 0; idx < bars.length; idx++) {
        const x = xOf(idx), y = ryOf(numOr(bars[idx].rsi14, 50));
        if (idx === 0) baseCtx.moveTo(x, y); else baseCtx.lineTo(x, y);
      }
      baseCtx.strokeStyle = pal.ma20;
      baseCtx.lineWidth = 1.4;
      baseCtx.stroke();
    }

    const markerMap = new Map();
    if (chartData.period === 'day' && Array.isArray(chartMarkers) && chartMarkers.length) {
      for (const mk of chartMarkers) {
        if (mk && mk.date && !markerMap.has(mk.date)) {
          markerMap.set(mk.date, mk);
        }
      }
      const mkColors = {D: '#8b5cf6', E: '#2563eb', U: '#d97706', R: '#dc2626', N: '#64748b'};
      baseCtx.save();
      baseCtx.font = '700 9.5px Inter, sans-serif';
      baseCtx.textAlign = 'center';
      baseCtx.textBaseline = 'middle';
      for (let idx = 0; idx < nBars; idx++) {
        const mk = markerMap.get(bars[idx].date);
        if (!mk) continue;
        const cx = xOf(idx);
        const highY = yBottom - (bars[idx].high - yMin) * yScale;
        const cy = Math.max(padT + 9, highY - 10);
        const mkKind = String(mk.kind || mk.code || 'N');
        const col = mkColors[mkKind] || '#2563eb';
        baseCtx.fillStyle = col;
        baseCtx.beginPath();
        baseCtx.arc(cx, cy, 6.5, 0, Math.PI * 2);
        baseCtx.fill();
        baseCtx.fillStyle = '#ffffff';
        baseCtx.fillText(mkKind.slice(0, 1), cx, cy + 0.5);
      }
      baseCtx.restore();
    }

    baseCtx.fillStyle = pal.axis;
    baseCtx.font = '10.5px Inter, sans-serif';
    baseCtx.textAlign = 'center';
    const dateTicks = [0, Math.floor(bars.length / 2), bars.length - 1];
    for (const ti of dateTicks) {
      if (bars[ti]) baseCtx.fillText(bars[ti].date, xOf(ti), H - 9);
    }

    return {
      mode: 'kline',
      empty: false,
      W,
      H,
      dpr,
      pal,
      padL,
      padR,
      padT,
      padB,
      plotW,
      bars,
      markerMap,
      stepX,
      yMin,
      yMax,
      mainH,
    };
  }

  function rebuildBaseLayer() {
    const dpr = window.devicePixelRatio > 0 ? window.devicePixelRatio : 1;
    const W = container.clientWidth;
    const H = container.clientHeight;
    if (W <= 0 || H <= 0) {
      layout = null;
      baseDirty = false;
      return;
    }
    const pxW = Math.round(W * dpr);
    const pxH = Math.round(H * dpr);
    if (canvas.width !== pxW || canvas.height !== pxH) {
      canvas.width = pxW;
      canvas.height = pxH;
    }
    if (baseCanvas.width !== pxW || baseCanvas.height !== pxH) {
      baseCanvas.width = pxW;
      baseCanvas.height = pxH;
    }
    baseCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const pal = palette();
    layout = chartData.period === 'intraday'
      ? renderIntradayBase(W, H, dpr, pal)
      : renderKlineBase(W, H, dpr, pal);
    baseDirty = false;
    renderedHoverIndex = -2;
    renderedHudIndex = -2;
  }

  function paintOverlay() {
    if (!layout) return;
    const {W, H, dpr, pal} = layout;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.drawImage(baseCanvas, 0, 0, W, H);
    renderedHoverIndex = hoverIndex;

    if (layout.empty) return;

    if (layout.mode === 'intraday') {
      const {points, prevC, padL, padR, padT, padB, plotW, totalSlots, yMin, yMax, mainH} = layout;
      const focusIdx = hoverIndex >= 0 && hoverIndex < points.length ? hoverIndex : points.length - 1;
      const focusPt = points[focusIdx];
      if (hoverIndex >= 0 && hoverIndex < points.length) {
        const cx = padL + (hoverIndex / (totalSlots - 1)) * plotW;
        const cy = padT + (1 - (focusPt.price - yMin) / (yMax - yMin)) * mainH;
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = pal.cross;
        ctx.beginPath();
        ctx.moveTo(cx, padT);
        ctx.lineTo(cx, H - padB);
        ctx.moveTo(padL, cy);
        ctx.lineTo(W - padR, cy);
        ctx.stroke();
        ctx.restore();
      }
      if (hudEl && focusPt && focusIdx !== renderedHudIndex) {
        renderedHudIndex = focusIdx;
        const diffPct = (focusPt.price / prevC - 1) * 100;
        hudEl.innerHTML = `
          <span>时间 <b>${escapeHtml(focusPt.time)}</b></span>
          <span>现价 <b class="${signClass(diffPct)}">${fmtNum(focusPt.price, pxDigits)} (${fmtPct(diffPct)})</b></span>
          <span style="color:#e67e22">均价 <b>${fmtNum(focusPt.avg_price, pxDigits)}</b></span>
          <span>分时量 <b>${focusPt.volume}</b></span>
        `;
      }
    } else {
      const {bars, markerMap, stepX, padL, padR, padT, padB, yMin, yMax, mainH} = layout;
      const activeIdx = hoverIndex >= 0 && hoverIndex < bars.length ? hoverIndex : bars.length - 1;
      const fb = bars[activeIdx];
      if (hoverIndex >= 0 && hoverIndex < bars.length) {
        const cx = padL + stepX * (hoverIndex + 0.5);
        const cy = padT + (1 - (fb.close - yMin) / (yMax - yMin)) * mainH;
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = pal.cross;
        ctx.beginPath();
        ctx.moveTo(cx, padT);
        ctx.lineTo(cx, H - padB);
        ctx.moveTo(padL, cy);
        ctx.lineTo(W - padR, cy);
        ctx.stroke();
        ctx.restore();
      }
      if (hudEl && fb && activeIdx !== renderedHudIndex) {
        renderedHudIndex = activeIdx;
        const mk = markerMap ? markerMap.get(fb.date) : null;
        const mkKind = mk ? String(mk.kind || mk.code || 'N') : '';
        const mkTone = mk && ['bull', 'bear', 'watch', 'neutral'].includes(mk.tone)
          ? mk.tone
          : (mkKind === 'R' || mkKind === 'U' ? 'bear' : 'bull');
        const mkHtml = mk
          ? `<span class="pill ${mkTone}">[${escapeHtml(mk.label)}] ${escapeHtml((mk.detail || '').slice(0, 38))}</span>`
          : '';
        hudEl.innerHTML = `
          <span><b>${escapeHtml(fb.date)}</b></span>
          <span>开 <b>${fmtNum(fb.open, pxDigits)}</b></span>
          <span>高 <b>${fmtNum(fb.high, pxDigits)}</b></span>
          <span>低 <b>${fmtNum(fb.low, pxDigits)}</b></span>
          <span>收 <b class="${signClass(fb.pct_change)}">${fmtNum(fb.close, pxDigits)} (${fmtPct(fb.pct_change)})</b></span>
          <span class="ma-dot ma5-c">MA5 ${fmtNum(fb.ma5, pxDigits)}</span>
          <span class="ma-dot ma10-c">MA10 ${fmtNum(fb.ma10, pxDigits)}</span>
          <span class="ma-dot ma20-c">MA20 ${fmtNum(fb.ma20, pxDigits)}</span>
          <span class="ma-dot ma60-c">MA60 ${fmtNum(fb.ma60, pxDigits)}</span>
          ${mkHtml}
        `;
      }
    }
  }

  function flushFrame() {
    rafId = 0;
    if (!canvas.isConnected) return;
    if (baseDirty || !layout) {
      rebuildBaseLayer();
    }
    if (!layout) return;
    if (hasPendingMove) {
      hasPendingMove = false;
      if (!layout.empty) {
        const rect = canvas.getBoundingClientRect();
        const x = pendingClientX - rect.left;
        const plotW = rect.width - layout.padL - layout.padR;
        if (plotW > 0 && x >= layout.padL && x <= rect.width - layout.padR) {
          if (layout.mode === 'intraday') {
            hoverIndex = Math.min(
              layout.points.length - 1,
              Math.max(0, Math.round(((x - layout.padL) / plotW) * (layout.totalSlots - 1))),
            );
          } else {
            const count = layout.bars.length;
            hoverIndex = Math.min(count - 1, Math.max(0, Math.floor(((x - layout.padL) / plotW) * count)));
          }
        }
      }
    }
    if (hoverIndex !== renderedHoverIndex) {
      paintOverlay();
    }
  }

  function scheduleFrame() {
    if (!rafId) {
      rafId = requestAnimationFrame(flushFrame);
    }
  }

  function onPointerMove(ev) {
    if (ev.touches) {
      if (!ev.touches.length) return;
      pendingClientX = ev.touches[0].clientX;
    } else {
      pendingClientX = ev.clientX;
    }
    hasPendingMove = true;
    scheduleFrame();
  }

  function onPointerLeave() {
    hasPendingMove = false;
    if (hoverIndex !== -1) {
      hoverIndex = -1;
      scheduleFrame();
    }
  }

  function onWheel(ev) {
    if (chartData.period === 'intraday') return;
    ev.preventDefault();
    const delta = ev.deltaY > 0 ? 12 : -12;
    const nextZoom = Math.max(30, Math.min(160, klineZoomCount + delta));
    if (nextZoom === klineZoomCount) return;
    klineZoomCount = nextZoom;
    baseDirty = true;
    scheduleFrame();
  }

  function onResize() {
    baseDirty = true;
    scheduleFrame();
  }

  function onThemeChange() {
    if (!canvas.isConnected) return;
    baseDirty = true;
    flushFrame();
  }

  function onCanvasClick(ev) {
    if (!layout || layout.empty || layout.mode === 'intraday' || !layout.markerMap) return;
    const pinEl = byId('chart-event-pin');
    if (!pinEl) return;
    const rect = canvas.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const plotW = rect.width - layout.padL - layout.padR;
    if (plotW <= 0 || x < layout.padL || x > rect.width - layout.padR) return;
    const idx = Math.min(layout.bars.length - 1, Math.max(0, Math.floor(((x - layout.padL) / plotW) * layout.bars.length)));
    const bar = layout.bars[idx];
    const mk = bar ? layout.markerMap.get(bar.date) : null;
    if (!mk) return;
    const mkKind = String(mk.kind || mk.code || 'N');
    const mkTone = ['bull', 'bear', 'watch', 'neutral'].includes(mk.tone)
      ? mk.tone
      : (mkKind === 'R' || mkKind === 'U' ? 'bear' : 'bull');
    pinEl.innerHTML = `
      <span><span class="pill ${mkTone}">${escapeHtml(mk.label || mkKind)}</span> <b>${escapeHtml(bar.date)}</b> · ${escapeHtml(mk.detail || '关键事件锚点')}</span>
      <button type="button" class="v2-btn sm" id="chart-pin-close" style="padding:1px 7px">✕</button>
    `;
    pinEl.hidden = false;
    const closePin = byId('chart-pin-close');
    if (closePin) closePin.onclick = () => { pinEl.hidden = true; };
  }

  canvas.addEventListener('mousemove', onPointerMove, {passive: true});
  canvas.addEventListener('mouseleave', onPointerLeave, {passive: true});
  canvas.addEventListener('touchstart', onPointerMove, {passive: true});
  canvas.addEventListener('touchmove', onPointerMove, {passive: true});
  canvas.addEventListener('touchend', onPointerLeave, {passive: true});
  canvas.addEventListener('touchcancel', onPointerLeave, {passive: true});
  canvas.addEventListener('click', onCanvasClick);
  canvas.addEventListener('wheel', onWheel, {passive: false});
  window.addEventListener('resize', onResize, {passive: true});
  window.addEventListener('guanshi-theme-change', onThemeChange);

  flushFrame();
  activeChartCleanup = () => {
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    canvas.removeEventListener('mousemove', onPointerMove);
    canvas.removeEventListener('mouseleave', onPointerLeave);
    canvas.removeEventListener('touchstart', onPointerMove);
    canvas.removeEventListener('touchmove', onPointerMove);
    canvas.removeEventListener('touchend', onPointerLeave);
    canvas.removeEventListener('touchcancel', onPointerLeave);
    canvas.removeEventListener('click', onCanvasClick);
    canvas.removeEventListener('wheel', onWheel);
    window.removeEventListener('resize', onResize);
    window.removeEventListener('guanshi-theme-change', onThemeChange);
  };
}

/* 净值对比 SVG 曲线（模拟盘 & 回测抽屉共用） */
function renderDualCurveSvg(points, stratKey, benchKey, stratLabel, benchLabel) {
  const n = points ? points.length : 0;
  if (n < 2) {
    return '<div style="padding:24px;text-align:center;color:var(--text-sub);font-size:12.5px">净值记录建立中，完成首个交易日结算后自动绘制对比曲线</div>';
  }
  return renderMultiCurveSvg(points.map(p => p.date), [
    {label:stratLabel, color:'var(--brand-c)', values:points.map(p => p[stratKey])},
    {label:benchLabel, color:'var(--series-benchmark)', dashed:true, values:points.map(p => p[benchKey])},
  ]);
}

function fmtExcess(value) {
  return value === null ? '—' : `${value > 0 ? '+' : ''}${fmtNum(value)}`;
}

function renderAccountCurve(points, returnKey, label) {
  return renderMultiCurveSvg(points.map(p => p.date), [
    {label, color: 'var(--brand-c)', values: points.map(p => p[returnKey])},
    {label: '沪深300指数（000300）', color: 'var(--series-benchmark)', dashed: true, values: points.map(p => p.benchmark_return_pct)},
  ]);
}

function renderMultiCurveSvg(dates, seriesList) {
  const nDates = dates.length;
  seriesList = seriesList.map(s => ({...s, values:dates.map((_,i) => Number.isFinite(s.values[i]) ? s.values[i] : null)}));
  const nSeries = seriesList.length;
  if (!nDates) return '<p class="ledger-note">还没有可比的净值记录</p>';
  const W = 680, H = 200, padX = 48, padY = 18;
  let minV = 0;
  let maxV = 0.5;
  for (const series of seriesList) {
    for (const v of series.values) {
      if (v === null) continue;
      if (v < minV) minV = v;
      if (v > maxV) maxV = v;
    }
  }
  const span = Math.max(0.5, maxV - minV);
  minV -= span * 0.14;
  maxV += span * 0.14;
  const xStep = (W - padX - 20) / Math.max(1, nDates - 1);
  const plotH = H - padY - 26;
  const yBottom = padY + plotH;
  const yScale = plotH / (maxV - minV);
  const zeroY = (yBottom - (0 - minV) * yScale).toFixed(1);
  const midY = (yBottom - ((maxV + minV) * 0.5 - minV) * yScale).toFixed(1);

  // 预生成全部日期的 X 轴坐标文本，多条曲线共享复用避免重复 toFixed(1)
  const xCoords = new Array(nDates);
  for (let i = 0; i < nDates; i++) {
    xCoords[i] = (padX + i * xStep).toFixed(1);
  }

  const linesArr = new Array(nSeries);
  const legendArr = new Array(nSeries);
  for (let sIdx = 0; sIdx < nSeries; sIdx++) {
    const s = seriesList[sIdx];
    const dash = s.dashed ? ' stroke-dasharray="5 3"' : '';
    const w = s.dashed ? '1.8' : '2.3';
    const safeColor = escapeHtml(s.color);
    const path = [], dots = [];
    for (let i = 0; i < nDates; i++) {
      const v = s.values[i];
      if (v === null) continue;
      const x = xCoords[i], y = (yBottom - (v - minV) * yScale).toFixed(1);
      const start = i === 0 || s.values[i - 1] === null;
      path.push(`${start ? 'M' : 'L'}${x},${y}`);
      if (nDates <= 24 || start || i === nDates - 1 || s.values[i + 1] === null) {
        dots.push(`<circle cx="${x}" cy="${y}" r="3" fill="${safeColor}"/>`);
      }
    }
    linesArr[sIdx] = `<path fill="none" stroke="${safeColor}" stroke-width="${w}"${dash} d="${path.join(' ')}"/>${dots.join('')}`;
    const lastV = s.values[nDates - 1];
    const value = lastV === null ? (s.dashed ? '基准缺失' : '净值缺失') : fmtPct(lastV);
    legendArr[sIdx] = `<span class="q-legend-item" style="color:${safeColor}">● ${escapeHtml(s.label)} ${value}</span>`;
  }

  return `
    <div class="gs-curve" data-curve="${escapeHtml(JSON.stringify({dates, seriesList, minV, yScale, yBottom, padX, xStep}))}">
    <div class="q-legend-row">${legendArr.join('')}</div>
    ${nDates === 1 ? '<p class="ledger-note">仅有一天净值，积累两个交易日后绘制曲线</p>' : `<div class="nav-svg-wrap">
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
        <line x1="${padX}" y1="${midY}" x2="${W - 20}" y2="${midY}" stroke="var(--border)" stroke-dasharray="2 3"/>
        <line x1="${padX}" y1="${zeroY}" x2="${W - 20}" y2="${zeroY}" stroke="var(--border-strong)" stroke-dasharray="4 3"/>
        <text x="${padX - 6}" y="${Number(zeroY) + 4}" text-anchor="end" fill="var(--text-sub)" font-size="10">0%</text>
        <text x="${padX - 6}" y="${padY + 6}" text-anchor="end" fill="var(--text-sub)" font-size="10">${maxV.toFixed(1)}%</text>
        <text x="${padX - 6}" y="${H - 22}" text-anchor="end" fill="var(--text-sub)" font-size="10">${minV.toFixed(1)}%</text>
        ${linesArr.join('')}
        <g class="gs-crosshair" visibility="hidden"><line y1="${padY}" y2="${yBottom}" stroke="var(--text-faint)" stroke-dasharray="4 3"/>
        ${seriesList.map(s=>`<circle r="4" stroke="var(--surface)" stroke-width="2" fill="${escapeHtml(s.color)}"/>`).join('')}</g>
      </svg>
    </div>
    <label class="sl-cursor"><span>${escapeHtml(dates[0])}</span>
      <input aria-label="回看曲线日期" type="range" min="0" max="${nDates-1}" value="${nDates-1}">
      <span>${escapeHtml(dates[nDates-1])}</span>
    </label>
    <output class="sl-at">${escapeHtml(dates[nDates-1])} · 轻触或拖动曲线回看</output>`}
    </div>
  `;
}

/* ==================== 页面 1：看盘（一屏三栏联动终端） ==================== */
async function fetchWatchNetwork(requestedCode, period, mode, needBoot, needStock) {
  const normReqCode = normalizeCodeClient(requestedCode || '');
  const requestSeq = needBoot ? ++bootRequestSeq : 0;
  if (needBoot && needStock) {
    // 首次打开仍由同一次组合请求先核对挂单与账户，再读取该股持仓。
    const q = new URLSearchParams({mode, include_stock: '1', period});
    if (normReqCode) q.set('code', normReqCode);
    const url = '/api/v2/bootstrap?' + q;
    const inflightKey = bootBundleInflightKey(normReqCode, period, mode);
    const rawBoot = await fetchCached(inflightKey, url, (b, ts) => {
      storeBootstrapPayload(b, normReqCode, period, mode, ts, requestSeq);
    });
    const bootHit = readCache(bootCacheKey(mode));
    const bootCore = bootHit && bootHit.data.account === rawBoot.account ? bootHit.data : {
      overview: rawBoot.overview,
      watchlist: rawBoot.watchlist,
      account: rawBoot.account,
      price_alerts: Array.isArray(rawBoot.price_alerts) ? rawBoot.price_alerts : [],
      llm: rawBoot.llm,
    };
    if (rawBoot.stock) {
      return {boot: bootCore, stockWs: rawBoot.stock};
    }
    const fallbackCode = normReqCode || (bootCore.watchlist.length ? bootCore.watchlist[0].code : 'sh.688256');
    const stockWs = await fetchStockWorkspaceDirect(fallbackCode, period, mode);
    return {boot: bootCore, stockWs};
  }

  if (needBoot) {
    const url = '/api/v2/bootstrap?' + new URLSearchParams({mode});
    const rawBoot = await fetchCached(bootCacheKey(mode), url, (b, ts) => {
      storeBootstrapPayload(b, null, period, mode, ts, requestSeq);
    });
    const bootHit = readCache(bootCacheKey(mode));
    const bootCore = bootHit ? bootHit.data : rawBoot;
    const targetCode = normReqCode || (bootCore.watchlist.length ? bootCore.watchlist[0].code : 'sh.688256');
    const stockHit = readCache(stockCacheKey(targetCode, period, mode));
    const stockWs = stockHit ? stockHit.data : await fetchStockWorkspace(targetCode, period, mode);
    return {boot: bootCore, stockWs};
  }

  const bootHit = readCache(bootCacheKey(mode));
  const bootCore = bootHit ? bootHit.data : null;
  const targetCode = normReqCode || (bootCore && bootCore.watchlist.length ? bootCore.watchlist[0].code : 'sh.688256');
  const stockWs = await fetchStockWorkspace(targetCode, period, mode);
  return {boot: bootCore, stockWs};
}

async function fetchDeepLinkClosingArchive(reqDate, mode, code) {
  if (!reqDate) return null;
  try {
    const q = new URLSearchParams({date: reqDate, mode, code});
    return await api('/api/v2/candidates/closing?' + q);
  } catch (_) {
    return null;
  }
}

async function loadWatchData(params) {
  const mode = currentMode;
  const period = currentPeriod;
  const bootHit = readCache(bootCacheKey(mode));
  const paramCode = normalizeCodeClient(params.get('code') || params.get('stock') || '');
  const targetCode = paramCode
    || currentCode
    || (bootHit && bootHit.data.watchlist.length ? bootHit.data.watchlist[0].code : 'sh.688256');
  const reqPool = resolveWatchRefPool(params, targetCode);
  const reqDate = (params.get('date') || '').trim().slice(0, 10) || '';
  const archiveTask = reqDate ? fetchDeepLinkClosingArchive(reqDate, mode, targetCode) : Promise.resolve(null);
  const stockHit = readCache(stockCacheKey(targetCode, period, mode, reqPool));
  if (bootHit && stockHit) {
    const deepLinkArchive = await archiveTask;
    return {
      boot: bootHit.data,
      stockWs: stockHit.data,
      deepLinkArchive,
      bootStale: !bootHit.fresh,
      stockStale: !stockHit.fresh,
    };
  }
  if (bootHit && !stockHit) {
    const [stockWs, deepLinkArchive] = await Promise.all([
      fetchStockWorkspace(targetCode, period, mode, reqPool),
      archiveTask,
    ]);
    return {boot: bootHit.data, stockWs, deepLinkArchive, bootStale: !bootHit.fresh, stockStale: false};
  }
  const [{boot, stockWs}, deepLinkArchive] = await Promise.all([
    fetchWatchNetwork(targetCode, period, mode, true, !reqPool),
    archiveTask,
  ]);
  const finalStockWs = reqPool ? await fetchStockWorkspace(targetCode, period, mode, reqPool) : stockWs;
  return {boot, stockWs: finalStockWs, deepLinkArchive, bootStale: false, stockStale: false};
}

function fmtUsd(val) {
  const n = Number(val || 0);
  if (!Number.isFinite(n)) return '$0.00';
  if (n > 0 && n < 0.01) return '$' + n.toFixed(4);
  return '$' + n.toFixed(2);
}

function isPaidAiState(llm) {
  if (!llm) return true;
  if (Object.hasOwn(llm, 'active_id')) {
    if (!llm.active_id) return false;
    if (Array.isArray(llm.providers)) {
      const act = llm.providers.find(p => p.id === llm.active_id);
      if (act && act.type === 'ollama') return false;
    }
    return true;
  }
  const mode = String(llm.active_mode || '').toLowerCase();
  if (mode.includes('本地') || mode.includes('ollama')) return false;
  return true;
}

function estimateAiCallsLeft(remUsd, spentUsd = 0, callCount = 0) {
  const avgCost = (callCount >= 3 && spentUsd > 0) ? Math.max(0.004, Math.min(0.08, spentUsd / callCount)) : 0.015;
  return Math.max(1, Math.round(remUsd / avgCost));
}

function quotaPillHtml(q) {
  return '';
}

function isAiQuotaOrUpstreamError(err) {
  if (!err) return false;
  const st = Number(err.status || 0);
  if (st === 429 || st === 502 || st === 503) return true;
  if (st === 403 && /配额|暂停|AI/i.test(String(err.message || ''))) return true;
  return false;
}

function formatRoePeriodTag(finStatDate) {
  if (!finStatDate || typeof finStatDate !== 'string') return '';
  if (finStatDate.endsWith('-03-31')) return '一季报累计';
  if (finStatDate.endsWith('-06-30')) return '中报累计';
  if (finStatDate.endsWith('-09-30')) return '三季报累计';
  if (finStatDate.endsWith('-12-31')) return '年报';
  return '';
}

function syncAiQuota(q) {
  if (!q) return;
  currentAiQuota = q;
  const pill = byId('ai-quota-pill');
  if (pill) {
    const tmp = document.createElement('span');
    tmp.innerHTML = quotaPillHtml(q);
    if (tmp.firstElementChild) pill.replaceWith(tmp.firstElementChild);
  }
}

function renderQuotaBoxHtml(q) {
  if (!q) return '';
  const lim = Number(q.ai_quota_usd || 0);
  const spent = Number(q.ai_spent_usd || 0);
  const rem = Math.max(0, Number(q.ai_remaining_usd || 0));
  const pct = lim > 0 ? Math.min(100, (spent / lim) * 100) : 100;
  const fillCls = !q.ai_enabled || pct >= 100 ? 'full' : (pct >= 80 ? 'warn' : '');
  const estLeft = rem > 0 ? estimateAiCallsLeft(rem, spent, Number(q.call_count || 0)) : 0;
  const statusPill = !q.ai_enabled
    ? '<span class="pill bear">已暂停</span>'
    : (lim <= 0 || rem <= 0 ? '<span class="pill bear">已用完</span>' : `<span class="pill bull">可用 · 约剩 ${estLeft} 次诊断</span>`);
  return `
    <div class="quota-box">
      <div class="quota-box-head">
        <strong>我的平台托管 AI 配额（配置自有 API Key 或本机 Ollama 不扣此额度）</strong>
        ${statusPill}
      </div>
      <div class="quota-meter"><div class="quota-fill ${fillCls}" style="width:${pct.toFixed(1)}%"></div></div>
      <div class="quota-nums">
        <span>已用 <strong>${fmtUsd(spent)}</strong> / 上限 <strong>${fmtUsd(lim)}</strong></span>
        <span>剩余 <strong>${fmtUsd(rem)}</strong>（约可提问/诊断 <strong>${estLeft}</strong> 次） · 已调用 ${Number(q.call_count || 0)} 次</span>
      </div>
    </div>
  `;
}

function isSafeHttpUrl(raw) {
  const s = String(raw || '').trim();
  if (!s || /[\u0000-\u0020\u007f]/.test(s)) return false;
  try {
    const u = new URL(s);
    return (u.protocol === 'http:' || u.protocol === 'https:') && Boolean(u.hostname);
  } catch (_) {
    return false;
  }
}

async function currentAnalysisView(seq, owner, panel) {
  if (!panel.isConnected || seq !== navGeneration || owner !== currentUser) return false;
  // 另一标签页可能在生成期间换了账号，不能仅凭当前路由写回结果或配额。
  const session = await api('/api/auth/session');
  if (!panel.isConnected || seq !== navGeneration || owner !== currentUser) return false;
  if ((session.authenticated ? session.user.id : null) === (owner === null ? null : owner.id)) return true;
  resetClientSessionState();
  location.reload();
  return false;
}

function renderEventEvidence(lines) {
  const names = {announcements: '公告', unlocks: '解禁', bonus: '分红送转', earnings: '财报'};
  const fields = {date: '', title: '', free_date: '日期 ', ratio_pct: '比例(%) ', market_cap_yi: '市值(亿) ',
    ex_date: '除权日 ', bonus_share_per_10: '每10股送转 ', cash_div_per_10: '每10股派现 ', publish_date: '披露日 '};
  return Object.entries(lines).map(([key, text]) => {
    if (!text.startsWith('[')) return `<div>${escapeHtml(text)}</div>`;
    const rows = JSON.parse(text).map(row => Object.entries(row).map(([field, value]) => {
      if (field === 'is_actual') return value ? '已披露' : '预约';
      return fields[field] + (value === null ? '未知' : escapeHtml(value));
    }).join(' · '));
    return `<div>${names[key]}：${rows.join('；')}</div>`;
  }).join('');
}

function renderStockEvidence({code, price, quote_status, quote_at, position, events}) {
  const states = {current: '有效', stale: '已过期', unverified: '未核验'};
  return `<div class="analysis-evidence" id="ai-stock-facts">
    <b>本地核验 · ${escapeHtml(code)}</b> · ${fmtNum(price, priceDigitsForCode(code))} 元
    <div>行情${states[quote_status]} · ${quote_at === null ? '来源时间未知' : escapeHtml(quote_at)}</div>
    ${position === null ? '' : `<div>模拟持仓 ${position.quantity} 股 · 成本 ${fmtNum(position.avg_cost, 4)} · 浮盈 <b class="${signClass(position.pnl_pct)}">${fmtPct(position.pnl_pct)}</b></div>`}
    ${renderEventEvidence(events)}
    <a href="#trade?tab=manual">核对模拟持仓</a> · <button type="button" class="v2-btn sm" id="ai-show-events">查看事件来源</button>
  </div>`;
}

function renderAnalysisText({content, source, model}) {
  const head = source === 'ai'
    ? '模型解读，仅供参考。数字和事件以本地核验为准。'
    : '本地量化规则解读';
  const tail = model ? ` · ${escapeHtml(model)}` : '';
  return `<div class="analysis-note">${head}${tail}</div>
    <div class="ai-body" style="white-space:normal">${renderRichText(content)}</div>`;
}

function renderStockEventsCardHtml(events, evidence) {
  const ev = events && typeof events === 'object' ? events : {};
  const flags = Array.isArray(ev.risk_flags) ? ev.risk_flags : [];
  const anns = Array.isArray(ev.announcements) ? ev.announcements : [];
  const unlocks = Array.isArray(ev.unlocks) ? ev.unlocks : [];
  const divs = Array.isArray(ev.corporate_actions) ? ev.corporate_actions : [];
  const earnings = Array.isArray(ev.earnings) ? ev.earnings : [];
  const evState = classifyEventRadarState(ev);
  const fold = evState.state === 'clean' && ev.fetch_status === 'ok' && !ev.fetch_error;

  let flagPills = '';
  if (evState.state === 'has_risk') {
    flagPills = flags.map(fl => `<span class="pill bear">⚠ ${escapeHtml(fl)}</span>`).join('')
      + (evState.isPartial ? '<span class="pill watch">⏳ 部分事件子源未响应</span>' : '');
  } else if (evState.state === 'clean') {
    flagPills = '<span class="pill neutral">按以下来源核验</span>';
  } else {
    flagPills = `<span class="pill ${evState.tone}">${escapeHtml(evState.badgeText)}</span>`;
  }

  const leftBoxes = [];
  for (const e of earnings.slice(0, 2)) {
    leftBoxes.push(`<div class="event-mini-box"><span class="board-tag">财报日历</span> <b>${escapeHtml(e.publish_date || '')}</b> ${escapeHtml(e.report_name || '定期报告')}（${e.is_actual ? '已披露' : '预约披露'}）</div>`);
  }
  for (const u of unlocks.slice(0, 2)) {
    leftBoxes.push(`<div class="event-mini-box"><span class="pill ${u.ratio_pct >= 5 ? 'bear' : 'watch'}">限售解禁</span> <b>${escapeHtml(u.free_date)}</b> 解禁占总股本 <b>${u.ratio_pct !== null && u.ratio_pct !== undefined ? fmtNum(u.ratio_pct, 2) + '%' : '—'}</b>${u.share_type ? '（' + escapeHtml(u.share_type) + '）' : ''}</div>`);
  }
  for (const d of divs.slice(0, 2)) {
    leftBoxes.push(`<div class="event-mini-box"><span class="pill neutral">分红除权</span> <b>${escapeHtml(d.ex_date || d.report_date || '待定')}</b> ${escapeHtml(d.plan_text || '权益分派')}</div>`);
  }
  if (!leftBoxes.length) {
    const {earnings, unlocks, bonus} = evidence;
    leftBoxes.push(`<div class="event-mini-box">${renderEventEvidence({earnings, unlocks, bonus})}</div>`);
  }

  const annHtml = anns.length
    ? `<ul class="event-ann-list">${anns.slice(0, 6).map(a => {
        const catTone = ['bull', 'bear', 'watch', 'neutral'].includes(a.tone) ? a.tone : 'neutral';
        const rawUrl = String(a.url || '').trim();
        const safeHref = isSafeHttpUrl(rawUrl) ? rawUrl : '';
        const titleNode = safeHref
          ? `<a href="${escapeHtml(safeHref)}" target="_blank" rel="noopener noreferrer">${escapeHtml(a.title)}</a>`
          : escapeHtml(a.title);
        return `<li class="event-ann-item"><span class="pill ${catTone}">${escapeHtml(a.category || '公告')}</span><span class="event-ann-title" title="${escapeHtml(a.title)}">${titleNode}</span><small class="flat">${escapeHtml(a.date || '')}</small></li>`;
      }).join('')}</ul>`
    : `<div class="event-mini-box">${escapeHtml(evidence.announcements)}</div>`;

  return `
    ${fold ? `<details class="v2-card event-summary" data-simple><summary>近期公告 · 已查资料未见风险标记（${escapeHtml(anns.length)} 条公告）</summary>` : ''}
    <div class="v2-card event-radar-card" tabindex="-1">
      <h2 class="section-h2" style="margin-bottom:8px">
        <span>公告 · 财报 · 解禁与除权雷达</span>
        <span style="font-size:11.5px;color:var(--text-sub);font-weight:500">K线锚点：D分红 / E财报 / U解禁 / R风险 / N公告</span>
      </h2>
      <div class="event-flag-row">${flagPills}</div>
      <div class="event-radar-grid">
        <div class="event-box-stack">${leftBoxes.join('')}</div>
        <div>${annHtml}</div>
      </div>
    </div>
    ${fold ? '</details>' : ''}
  `;
}

function renderOrderImpactHtml(impact, extraWarn = '') {
  if (!impact) {
    return extraWarn ? `<div class="order-impact-warn" data-qo-qty-warn="1">⚠ ${escapeHtml(extraWarn)}</div>` : '';
  }
  const isBuy = impact.side === 'buy';
  const lotsTxt = formatShareLotsText(impact.code, impact.quantity);
  const qtyDesc = lotsTxt && !lotsTxt.startsWith(`${impact.quantity} 股`)
    ? `${impact.quantity} 股 · ${lotsTxt}`
    : `${impact.quantity} 股`;
  const lotNote = isBuy ? `（${qtyDesc}${impact.hasOffhoursBuffer ? ' · 含休市2%保护垫' : ''}）` : `（卖出 ${qtyDesc}）`;
  const cashTone = impact.affordable ? '' : 'down';
  const allWarns = extraWarn ? [extraWarn, ...impact.warnings] : impact.warnings;
  const warnHtml = allWarns.map((w, idx) => `<div class="order-impact-warn"${extraWarn && idx === 0 ? ' data-qo-qty-warn="1"' : ''}>⚠ ${escapeHtml(w)}</div>`).join('');
  const indShort = formatIndustryDisplay(impact.targetIndustry);
  return `
    <div class="order-impact-head">
      <span>${isBuy ? '如果买这一笔' : '如果卖这一笔'}${escapeHtml(lotNote)}</span>
      <span>税费约 ¥${fmtNum(impact.estimatedFee, 2)}</span>
    </div>
    <div class="order-impact-grid">
      <div class="order-impact-cell">
        <span>${isBuy ? '成交/冻结后余现' : '成交后可用现金'}</span>
        <strong class="${cashTone}">${fmtMoney(impact.availableCashAfter)}</strong>
      </div>
      <div class="order-impact-cell">
        <span>单股仓位变化</span>
        <strong>${fmtNum(impact.stockWeightBeforePct, 1)}% → ${fmtNum(impact.stockWeightAfterPct, 1)}%</strong>
      </div>
      <div class="order-impact-cell">
        <span title="${escapeHtml(impact.targetIndustry)}">${escapeHtml(indShort)}占比</span>
        <strong>${fmtNum(impact.industryWeightBeforePct, 1)}% → ${fmtNum(impact.industryWeightAfterPct, 1)}%</strong>
      </div>
    </div>
    ${warnHtml}
  `;
}

function renderRiskCoverage(risk, attempts = []) {
  if (risk === null) return '<div class="risk-coverage">该记录未保存排雷范围，无法核实当时的覆盖情况。</div>';
  if (risk.status === 'disabled') return '';
  const statuses = {verified: '已完成核验', partial: '部分资料缺失', unavailable: '无法核验'};
  const unknown = Object.entries(risk.unknown);
  const hits = Object.entries(risk.flags);
  const {unlocks, announcements} = risk.sources;
  const codes = list => list.map(escapeHtml).join('、');
  const evidenceList = (label, list, source) => list.length ? `<details><summary>${label}</summary>
    ${list.map(code => `<div>${escapeHtml(code)}${source ? ` · ${escapeHtml(source.fetched_at[code])}` : ''}</div>`).join('')}
  </details>` : '';
  const decisions = {failed: '失败', succeeded: '已冻结', empty_valid: '有效空名单'};
  return `<div class="risk-coverage" data-status="${escapeHtml(risk.status)}">
    <strong>${escapeHtml(statuses[risk.status])}</strong> · 排除命中风险 ${escapeHtml(hits.length)} 只
    <details><summary>查看核验依据</summary>${escapeHtml(risk.rule)}
    <div>已核验 ${escapeHtml(risk.checked.length)} 只 · 未核验 ${escapeHtml(unknown.length)} 只 · 命中 ${escapeHtml(hits.length)} 只 · 不适用 ${escapeHtml(risk.excluded.length)} 只</div>
    ${unknown.length ? `<div>资料不齐的股票已跳过，本次名单不能存档。</div>` : ''}
    <b>核验范围与来源</b>
      <div>规则 ${escapeHtml(risk.version)} · ${escapeHtml(risk.fetched_at)}</div>
      ${unlocks ? `<div>解禁 ${escapeHtml(unlocks.from_date)} 至 ${escapeHtml(unlocks.through_date)}，其中缓存 ${unlocks.cached.length} 只</div>` : ''}
      <div>减持等公告仅参考已有缓存（${risk.cached_announcements.length} 只）</div>
      ${evidenceList('公告缓存与取得时间', risk.cached_announcements, announcements)}
      ${unknown.map(([code, reason]) => `<div>未核验 ${escapeHtml(code)} · ${escapeHtml(reason)}</div>`).join('')}
      ${hits.map(([code, tags]) => `<div>命中 ${escapeHtml(code)} · ${tags.map(escapeHtml).join('、')}</div>`).join('')}
      ${risk.excluded.length ? `<div>不适用 ${codes(risk.excluded)}</div>` : ''}
      ${attempts.map(a => `<div>${escapeHtml(a.recorded_at)} · ${escapeHtml(decisions[a.run_status])} ${escapeHtml(a.error)}</div>`).join('')}
      ${evidenceList('已核验名单与取得时间', risk.checked, unlocks)}
    </details>
  </div>`;
}

function renderDeepLinkNoticeHtml(routeCtx, detail, deepLinkArchive) {
  if (!routeCtx || !routeCtx.requestedDate) return '';
  const reqDate = routeCtx.requestedDate;
  if (reqDate > detail.trade_date) return '';
  const extraTags = [];
  if (routeCtx.requestedHorizon) extraTags.push(`期限 ${routeCtx.requestedHorizon}日`);
  if (routeCtx.requestedMethod) extraTags.push(`方法 ${routeCtx.requestedMethod}`);
  const tagTail = extraTags.length ? `（${extraTags.join(' · ')}）` : '';
  const rec = deepLinkArchive && deepLinkArchive.target_code_record ? deepLinkArchive.target_code_record : null;
  if (rec) {
    const provTone = rec.provenance === 'live_frozen' ? 'bull' : 'watch';
    return `
      <div class="status-notice-banner info" id="deep-link-banner">
        <div>
          <span class="pill ${provTone}">${escapeHtml(rec.provenance_label)}</span>
          <b>${escapeHtml(reqDate)}</b> 当日收盘候选快照${escapeHtml(tagTail)}：<b>${escapeHtml(rec.name)} (${escapeHtml(rec.code)})</b>
          排名 <b>#${rec.rank}</b> · <b>${fmtNum(rec.total_score, 1)}分 (${escapeHtml(rec.rating_label)})</b> · 当日收盘 <b>${fmtNum(rec.signal_close)} 元</b>
          ${rec.entry_reason ? ` · 依据：${escapeHtml(rec.entry_reason)}` : ''}
          ${renderRiskCoverage(deepLinkArchive.risk_coverage, deepLinkArchive.risk_attempts)}
        </div>
        <a class="v2-btn sm" href="#watch?code=${encodeURIComponent(detail.code)}">返回最新实时视图</a>
      </div>
    `;
  }
  if (reqDate === detail.trade_date) return '';
  const hasAnyOnDate = Boolean(deepLinkArchive && (deepLinkArchive.exact_date_found || deepLinkArchive.legacy_archive_found));
  const msg = hasAnyOnDate
    ? `${reqDate} 当日冻结候选记录中未包含 ${detail.name}(${detail.code})${tagTail}；当前页面展示最新实时复权行情，仅作事后走势回看。`
    : `未找到 ${reqDate} 的当日冻结候选或历史日报记录（定位标的：${detail.name} ${detail.code}${tagTail}）；当前展示最新实时复权行情，不代表当日盘前判断。`;
  return `
    <div class="status-notice-banner warn" id="deep-link-banner">
      <div><span class="pill watch">历史深链提示</span> ${escapeHtml(msg)}</div>
      <a class="v2-btn sm" href="#watch?code=${encodeURIComponent(detail.code)}">清除历史日期参数</a>
    </div>
  `;
}

function isCompactWatchViewport() {
  if (typeof window === 'undefined') return false;
  if (typeof window.matchMedia === 'function') {
    return Boolean(window.matchMedia('(max-width: 768px)')?.matches);
  }
  return typeof window.innerWidth === 'number' && window.innerWidth <= 768;
}

function beginWatchSwitchFeedback(screen, targetCode, targetName = '', source = 'rail') {
  if (!screen) return;
  const normTarget = normalizeCodeClient(targetCode || '');
  screen.classList.add('watch-switching');
  screen.setAttribute('aria-busy', 'true');

  const railList = byId('watch-rail-list');
  if (railList && normTarget) {
    for (const btn of railList.querySelectorAll('[data-pick-code]')) {
      const isTarget = normalizeCodeClient(btn.dataset.pickCode) === normTarget;
      btn.classList.toggle('active', isTarget);
      btn.classList.toggle('switching', isTarget);
      btn.setAttribute('aria-current', isTarget ? 'true' : 'false');
    }
  }

  const banner = screen.querySelector('.stock-banner');
  if (!banner) return;
  let statusEl = byId('watch-switch-status');
  if (!statusEl) {
    statusEl = document.createElement('div');
    statusEl.id = 'watch-switch-status';
    statusEl.className = 'watch-switch-status';
    statusEl.setAttribute('role', 'status');
    banner.prepend(statusEl);
  }
  const label = targetName && targetName !== normTarget ? `${targetName} (${normTarget})` : normTarget;
  statusEl.textContent = `正在加载 ${label || '个股'} 的行情…`;

  // 保留列表、返回按钮和原有布局，禁止上一只股票的报价与表单继续参与交互。
  const active = document.activeElement;
  const stale = screen.querySelectorAll('.stock-banner-top, .quote-metrics, .stage-stack > :not(.stock-banner), .right-stack');
  for (const node of [...stale, byId('mob-focus-order-btn'), byId('mob-focus-plan-btn')]) {
    if (!node) continue;
    if (active && node.contains(active)) active.blur();
    node.inert = true;
    for (const ctrl of node.querySelectorAll('button, input, select, textarea')) ctrl.disabled = true;
  }
  if (source === 'rail' && isCompactWatchViewport()) {
    banner.scrollIntoView({block: 'start', behavior: 'auto'});
  }
}

function consumePendingWatchFocus(screen, seq) {
  if (pendingWatchFocus?.seq !== seq) return false;
  const showFinancials = pendingWatchFocus.report;
  pendingWatchFocus = null;
  if (Guide.active()) return false;
  if (showFinancials) {
    const evidence = screen.querySelector('#watch-hithink-slot .ht-watch-summary, #watch-hithink-slot [data-ht-miss]');
    if (evidence) {
      evidence.focus({preventScroll:true});
      evidence.scrollIntoView({block:'start', behavior:'auto'});
      return true;
    }
  }
  const banner = screen.querySelector('.stock-banner');
  if (!banner) return false;
  if (!isCompactWatchViewport()) {
    const {top} = banner.getBoundingClientRect();
    if (top >= 60 && top <= window.innerHeight * 0.45) return false;
  }
  banner.scrollIntoView({block: 'start', behavior: 'auto'});
  return true;
}

function mountPartialWatch(screen, seq, boot, stock, routeCtx = null, deepLinkArchive = null) {
  const detail = stock.detail;
  const unavailable = {day:'日 K 暂时无法获取', period:'当前周期图表暂时无法获取', quote:'个股报价暂时无法获取'};
  screen._watchShell = null;
  screen.classList.remove('watch-switching');
  cleanupActiveChart();
  const list = new Map([...boot.watchlist, ...boot.account.positions].map(r=>[r.code,r]));
  const name = detail.name || list.get(detail.code)?.name || '';
  const price = Number.isFinite(detail.price) ? fmtNum(detail.price,priceDigitsForCode(detail.code)) : '—';
  screen.innerHTML = `${renderMarketStripHtml(boot.overview)}
    <section class="v2-card ac-preview" id="watch-actions"><a href="#actions">今日行动 →</a></section>
    <section class="v2-card partial-watch">
      <div class="stock-banner"><h2>${escapeHtml(name)} <small>${escapeHtml(detail.code)}</small></h2>
        <strong>${escapeHtml(price)}</strong><small>${escapeHtml(detail.quote_at || detail.trade_date || '时间未核实')}</small></div>
      <div role="status"><b>${escapeHtml(unavailable[stock.unavailable])}</b>
        <p>评分、点位和回测暂不可用。可以查看其他股票，或稍后再试。</p></div>
      <div class="radar-scope"><button type="button" id="retry-stock" class="v2-btn primary">重新获取</button>
        ${currentPeriod!=='day' ? '<button id="back-day" class="v2-btn">回到日 K</button>' : ''}
        <a href="#trade" class="v2-btn">查看模拟账本</a><a href="#screener" class="v2-btn">选股雷达</a></div>
      <h3>自选与持仓</h3>
      <div class="partial-list" id="watch-rail-list">${[...list.values()].map(r=>`<a class="v2-btn" data-pick-code="${escapeHtml(r.code)}" href="#watch?code=${encodeURIComponent(r.code)}">${escapeHtml(r.name || r.code)} <small>${escapeHtml(r.code)}</small></a>`).join('') || '暂无自选和持仓'}</div>
    </section>
    <div id="watch-hithink-slot" data-ht-host="watch"></div>`;
  ActionCenter.home(byId('watch-actions'), seq, boot.overview.session);
  if (typeof HithinkView !== 'undefined') {
    const isHistoricalWatch = Boolean(
      (routeCtx && routeCtx.requestedDate) || (deepLinkArchive && deepLinkArchive.target_code_record)
    );
    HithinkView.mountWatch(byId('watch-hithink-slot'), {
      code: detail.code,
      name,
      referenceDate: detail.trade_date || boot.overview?.session?.today || '',
      isHistorical: isHistoricalWatch,
      requestedDate: routeCtx?.requestedDate || '',
      ownerId: currentUser?.id ?? null,
      isActive: () => seq === navGeneration && !redirectingToAuth && currentCode === detail.code,
      onMessage: msg => showToast(msg),
    });
  }
  byId('retry-stock').onclick=()=>renderRoute(false);
  if (byId('back-day')) byId('back-day').onclick=()=>{currentPeriod='day';renderRoute(true)};
  consumePendingWatchFocus(screen,seq);
}

function mountWatchDom(screen, seq, boot, initialStockWs, routeCtx = null, deepLinkArchive = null) {
  let stockWs = initialStockWs;
  const prevMountedCode = lastWatchMountedCode;
  cachedBootstrap = boot;
  activeOrderDirty = false;
  currentCode = stockWs.detail.code;
  lastWatchMountedCode = stockWs.detail.code;
  const isActiveWatchView = () => seq === navGeneration && !screen.classList.contains('watch-switching') && currentCode === stockWs.detail.code;
  if (boot && boot.llm) {
    cachedAiPaidEngine = isPaidAiState(boot.llm);
    if (boot.llm.ai_quota) {
      currentAiQuota = boot.llm.ai_quota;
    }
  }

  if (stockWs.unavailable) return mountPartialWatch(screen,seq,boot,stockWs,routeCtx,deepLinkArchive);
  const detail = stockWs.detail;
  const score = stockWs.score;
  const lv = score.levels;
  const dims = score.dimensions;
  const supportRef = lv.support_price ?? lv.entry_low;
  const supportPct = levelDistancePct(supportRef, detail.price);
  const resistPct = levelDistancePct(lv.resistance_price, detail.price);
  const stopPct = levelDistancePct(lv.stop_loss_price, detail.price);
  const diagnosisTag = score.setup_tag || detail.setup_tag || '';
  const diagnosisGuide = score.action_guide || detail.action_guide || '';
  const diagnosisHtml = (diagnosisTag || diagnosisGuide) ? `
          <div class="stock-diagnosis" data-stock-diagnosis>
            ${diagnosisTag ? `<span class="gs-setup-tag" data-setup-tag="${escapeHtml(diagnosisTag)}">${escapeHtml(diagnosisTag)}</span>` : ''}
            ${diagnosisGuide ? `<p class="gs-action-guide">${escapeHtml(diagnosisGuide)}</p>` : ''}
          </div>` : '';
  const accSummary = boot.account.summary;
  const starStock = isStarCode(detail.code);
  const bseStock = isBseCode(detail.code);
  const minLot = starStock ? 200 : 100;
  const pDigits = priceDigitsForCode(detail.code);
  const pStep = pDigits === 3 ? '0.001' : '0.01';
  const initPriceVal = (detail.price !== null && detail.price !== undefined && Number.isFinite(Number(detail.price)))
    ? Number(detail.price).toFixed(pDigits)
    : '';

  const degradedBannerHtml = accSummary.valuation_degraded
    ? `<div class="status-notice-banner warn"><div><span class="pill watch">估值保护中</span> ${escapeHtml(accSummary.valuation_note || '实时行情源短暂未响应，持仓沿用最近确认报价，日终净值曲线已保护锁定。')}</div></div>`
    : '';
  const deepLinkBannerHtml = renderDeepLinkNoticeHtml(routeCtx, detail, deepLinkArchive);
  const watchEntry = (boot.watchlist || []).find(w => w.code === detail.code) || null;
  if (Array.isArray(boot.watchlist)) {
    for (const w of boot.watchlist) {
      if (w && !w.bar_scored && w.total_score != null && w.rating_label) {
        recordFastScore(currentMode, w.code, w.total_score, w.rating_label);
      }
    }
  }
  if (watchEntry) {
    watchEntry.total_score = score.total_score;
    watchEntry.rating_label = score.rating_label;
    watchEntry.rating_tone = score.rating_tone;
    watchEntry.bar_scored = true;
  }
  const priorFast = lastFastScores.get(`${currentMode}:${detail.code}`) || null;
  const fastDeepDiffHtml = (priorFast && (Math.abs(Number(priorFast.total_score) - Number(score.total_score)) >= 3 || priorFast.rating_label !== score.rating_label))
    ? `<div class="fast-deep-note" data-fast-deep-note>榜单盘口快评为 <b>${escapeHtml(priorFast.total_score)} 分（${escapeHtml(priorFast.rating_label)}）</b>；本页结合近 160 日 K 线趋势与动量深评后为 <b>${escapeHtml(score.total_score)} 分（${escapeHtml(score.rating_label)}）</b>。</div>`
    : '';
  const industryShort = formatIndustryDisplay(detail.industry);
  const mobileStatusLine = stockWs.position
    ? `已持仓 <b>${stockWs.position.quantity}</b> 股（可卖 ${stockWs.position.sellable_qty}）· 浮盈 <b class="${signClass(stockWs.position.pnl)}">${stockWs.position.pnl > 0 ? '+' : ''}${fmtMoney(stockWs.position.pnl)} (${fmtPct(stockWs.position.pnl_pct)})</b>${stockWs.position.valuation_status === 'stale' ? ` <span class="pill watch">沿用 ${escapeHtml(stockWs.position.price_date || '上次')} 报价</span>` : ''}`
    : (watchEntry && watchEntry.radar_tag
      ? `自选跟踪 · <span class="pill ${escapeHtml(watchEntry.radar_tone || 'neutral')}">${escapeHtml(watchEntry.radar_tag)}</span> · 关注带 <b>${fmtNum(lv.entry_low)}–${fmtNum(lv.entry_high)}</b>`
      : `关注支撑 <b>${fmtNum(lv.entry_low)}–${fmtNum(lv.entry_high)}</b> · 压力 <b class="up">${fmtNum(lv.resistance_price)}</b> · 止损 <b class="down">${fmtNum(lv.stop_loss_price)}</b>`);

  const stageHtml = `
        <div class="v2-card stock-banner">
          <div class="stock-banner-top">
            <div class="stock-id-group">
              <h1>
                <span>${escapeHtml(detail.name)}</span>
                ${watchEntry?.is_example ? '<span class="board-tag" title="可以从自选中移除，不代表投资建议">示例自选</span>' : ''}
                <span class="stock-code-sub">${escapeHtml(detail.code)}</span>
                <span class="board-tag">${escapeHtml(detail.board)}</span>
                ${detail.industry && detail.industry !== '—' ? `<span class="board-tag" title="${escapeHtml(detail.industry)}">${escapeHtml(industryShort)}</span>` : ''}
                <span class="pill ${score.rating_tone}" title="基于近 160 日 K 线、量价与基本面综合评估">${score.total_score}分 · ${escapeHtml(score.rating_label)}</span>
                ${score.alpha_grade ? `<span class="alpha-pill alpha-${escapeHtml(String(score.alpha_grade).toLowerCase())}">Alpha ${escapeHtml(score.alpha_grade)}${formatAlphaRankTail(score)}</span>` : ''}
              </h1>
              <div class="quote-hero">
                <strong class="quote-price ${signClass(detail.pct_change)}">${fmtNum(detail.price, pDigits)}</strong>
                <span class="quote-delta ${signClass(detail.pct_change)}">${detail.change > 0 ? '+' : ''}${fmtNum(detail.change)} (${fmtPct(detail.pct_change)})</span>
              </div>
              <div class="pa-observation">${detail.quote_at ? `${boot.overview.session.is_trading_hours ? '报价时间' : '最后有效价时间'} ${escapeHtml(detail.quote_at)}` : '报价时间未核实'}</div>
            </div>
            <button id="watch-layout" type="button" class="layout-toggle"></button>
            <div class="gs-quote-tools">
              <button type="button" class="v2-btn" id="toggle-watch-btn">
                ${stockWs.in_watchlist ? '★ 已在自选' : '☆ 加入自选'}
              </button>
              <button type="button" class="v2-btn primary" id="open-palert-btn" title="无需持有模拟仓位即可设置突破/破位/急涨急跌盯盘提醒">
                到价提醒${Array.isArray(stockWs.price_alerts) && stockWs.price_alerts.filter(a => a.status === 'active').length ? ` (${stockWs.price_alerts.filter(a => a.status === 'active').length})` : ''}
              </button>
              <button type="button" class="v2-btn" id="open-bt-btn" title="仅回测该股近 160 日复权量价技术指标（MA/MACD/RSI/ATR），不含历史时点财报">技术信号回测</button>
              <button type="button" class="v2-btn" id="jump-plan-btn" title="就地记下触发价与止损纪律，次日自动核验并可一键转模拟单">记明日计划</button>
            </div>
          </div>

          <div class="mobile-stock-focus-bar">
            <div>${mobileStatusLine}</div>
            <div class="mobile-focus-actions">
              <a class="v2-btn sm" href="#brief">⚡ 3分钟简报</a>
              <button type="button" class="v2-btn sm" id="mob-focus-order-btn">试算模拟买入</button>
              <button type="button" class="v2-btn sm" id="mob-focus-plan-btn">记明日计划</button>
              <button type="button" class="v2-btn sm" id="mob-focus-rail-btn">自选 ${boot.watchlist.length} · 持仓 ${boot.account.positions.length}</button>
            </div>
          </div>

          <div class="quote-metrics">
            <div><span>今开 / 昨收</span><b>${fmtNum(detail.open)} / ${fmtNum(detail.prev_close)}</b></div>
            <div><span>最高 / 最低</span><b><em style="font-style:normal" class="up">${fmtNum(detail.high)}</em> / <em style="font-style:normal" class="down">${fmtNum(detail.low)}</em></b></div>
            <div><span>换手率 / 量比</span><b>${fmtNum(detail.turnover_rate)}% / ${fmtNum(detail.volume_ratio)}</b></div>
            <div><span>成交额</span><b>${detail.amount_yuan ? fmtNum(detail.amount_yuan / 1e8, 2) + '亿' : '—'}</b></div>
            <div><span>总市值 / 流通</span><b>${detail.total_mv_yi ? fmtNum(detail.total_mv_yi, 0) + '亿' : '—'} / ${detail.float_mv_yi ? fmtNum(detail.float_mv_yi, 0) + '亿' : '—'}</b></div>
            <div><span>涨停 / 跌停价</span><b>${fmtNum(detail.limit_up)} / ${fmtNum(detail.limit_down)}</b></div>
          </div>
        </div>

        <div class="v2-card chart-card">
          <div class="chart-toolbar">
            <div class="seg-group" id="period-tabs" role="tablist" aria-label="图表周期">
              <button type="button" data-period="intraday" class="${currentPeriod === 'intraday' ? 'active' : ''}">分时</button>
              <button type="button" data-period="day" class="${currentPeriod === 'day' ? 'active' : ''}">日K(前复权)</button>
              <button type="button" data-period="week" class="${currentPeriod === 'week' ? 'active' : ''}">周K</button>
              <button type="button" data-period="month" class="${currentPeriod === 'month' ? 'active' : ''}">月K</button>
            </div>
            <div class="chart-options">
              <button type="button" class="v2-btn sm${showKlineLevels ? ' primary' : ''}" id="toggle-levels-btn" ${currentPeriod === 'day' ? '' : 'hidden'} title="在日K图上显示/隐藏量化压力位、支撑位与破位止损虚线">点位线</button>
              <div class="seg-group" id="subind-tabs" ${currentPeriod === 'intraday' ? 'hidden' : ''}>
                <button type="button" data-sub="vol" class="${currentSubInd === 'vol' ? 'active' : ''}">成交量</button>
                <button type="button" data-sub="macd" class="${currentSubInd === 'macd' ? 'active' : ''}">MACD</button>
                <button type="button" data-sub="kdj" class="${currentSubInd === 'kdj' ? 'active' : ''}">KDJ</button>
                <button type="button" data-sub="rsi" class="${currentSubInd === 'rsi' ? 'active' : ''}">RSI</button>
              </div>
              <div class="seg-group" id="zoom-btns" ${currentPeriod === 'intraday' ? 'hidden' : ''}>
                <button type="button" data-zoom="-20" title="放大K线">＋</button>
                <button type="button" data-zoom="20" title="缩小看更多K线">－</button>
              </div>
            </div>
          </div>
          <div class="chart-hud" id="chart-hud"></div>
          <div class="kline-stage-box">
            <div class="chart-event-pin" id="chart-event-pin" hidden></div>
            <div class="kline-wrap" id="kline-stage" title="滚轮缩放K线；点击带 D/E/U/R/N 徽标的蜡烛可固定查看事件详情"><canvas></canvas></div>
          </div>
        </div>

        ${renderStockEventsCardHtml(stockWs.events, stockWs.ai_facts.events)}

        <div class="v2-card fund-strip">
          <h2>核心估值与盈利指标</h2>
          <div class="fund-grid">
            <div class="fund-cell"><span>动态市盈率 PE</span><strong>${fmtNum(detail.pe_dynamic, 1)}</strong></div>
            <div class="fund-cell"><span>市净率 PB</span><strong>${fmtNum(detail.pb, 2)}</strong></div>
            <div class="fund-cell" title="按最近已披露财报累计口径统计；年报为全年，季报/中报为当年累计值"><span>净资产收益率 ROE${(() => { const tag = formatRoePeriodTag(detail.fin_stat_date); return tag ? ` <small class="flat">(${escapeHtml(tag)})</small>` : ''; })()}</span><strong class="${signClass(detail.roe)}">${detail.roe !== null && detail.roe !== undefined ? fmtNum(detail.roe, 2) + '%' : '—'}</strong></div>
            <div class="fund-cell"><span>销售毛利率</span><strong>${detail.gross_margin !== null && detail.gross_margin !== undefined ? fmtNum(detail.gross_margin, 2) + '%' : '—'}</strong></div>
            <div class="fund-cell"><span>营收同比增速</span><strong class="${signClass(detail.revenue_yoy)}">${fmtPct(detail.revenue_yoy, 1)}</strong></div>
            <div class="fund-cell"><span>净利同比增速</span><strong class="${signClass(detail.net_profit_yoy)}">${fmtPct(detail.net_profit_yoy, 1)}</strong></div>
          </div>
        </div>

        <div id="watch-hithink-slot" data-ht-host="watch"></div>
  `;

  const rightHtml = `
        <div class="v2-card side-card evaluation">
          <h2><span>多维量化评估</span><span class="board-tag" title="已结合近 160 日复权均线、MACD、RSI 与基本面精算">日线深评 · ${escapeHtml(score.mode_label)}</span></h2>
          <div class="score-header">
            <div class="score-badge-big">
              <strong>${score.total_score}</strong><small>/ 100</small>
            </div>
            <span class="pill ${score.rating_tone}" style="font-size:13px;padding:4px 11px">${escapeHtml(score.rating_label)}</span>
          </div>
          ${fastDeepDiffHtml}
          ${diagnosisHtml}

          <details id="score-reading" class="start-example">
            <summary>如何读这份评分？</summary>
            <p>综合分反映当前周期下的趋势、量价、动量与基本面表现，分数不代表上涨概率。对照下方的分项和风险，看看哪一点与你的判断不同。</p>
            <div class="start-controls">
              <button type="button" class="v2-btn sm" data-start="alert">设置到价提醒</button>
              <button type="button" class="v2-btn sm" data-start="plan">记明日计划</button>
            </div>
          </details>
          <div class="score-core"><div class="dim-bars">
            <div class="dim-row"><span>趋势强度</span><div class="dim-track"><div class="dim-fill" style="width:${dims.trend}%"></div></div><b>${dims.trend}</b></div>
            <div class="dim-row"><span>量价配合</span><div class="dim-track"><div class="dim-fill" style="width:${dims.volume}%"></div></div><b>${dims.volume}</b></div>
            <div class="dim-row"><span>动量位置</span><div class="dim-track"><div class="dim-fill" style="width:${dims.momentum}%"></div></div><b>${dims.momentum}</b></div>
            <div class="dim-row"><span>基本面估值</span><div class="dim-track"><div class="dim-fill" style="width:${dims.fundamental}%"></div></div><b>${dims.fundamental}</b></div>
          </div>

          <div class="levels-grid">
            <div class="level-box"><span>关注支撑带</span><strong>${fmtNum(lv.entry_low)}–${fmtNum(lv.entry_high)}</strong>${supportPct ? `<small class="level-dist" data-level-dist="support">距下沿 ${supportPct}</small>` : ''}</div>
            <div class="level-box"><span>目标压力位</span><strong class="up">${fmtNum(lv.resistance_price)}${resistPct ? ` <small class="level-dist" data-level-dist="resistance">(${resistPct})</small>` : ''}</strong></div>
            <div class="level-box"><span>破位止损线</span><strong class="down">${fmtNum(lv.stop_loss_price)}${stopPct ? ` <small class="level-dist" data-level-dist="stop">(${stopPct})</small>` : ''}</strong></div>
          </div>
          ${typeof TodayBrief !== 'undefined' ? TodayBrief.renderWatchSizingBar(detail, lv, boot.overview?.breadth?.suggested_pos_cap_pct) : ''}</div>

          <ul class="bullet-list">
            ${score.highlights.map(h => `<li>${escapeHtml(h)}</li>`).join('')}
          </ul>
          <ul class="bullet-list risk" style="margin-top:6px">
            ${score.risks.map(r => `<li>⚠ ${escapeHtml(r)}</li>`).join('')}
          </ul>
        </div>

        <details class="v2-card side-card quick-deal" id="quick-deal" data-simple>
          <summary>试算模拟买入与止损</summary>
          <h2>
            <span>快捷模拟下单</span>
            <a href="#trade" style="font-size:12px;font-weight:600">账户详情 →</a>
          </h2>
          ${stockWs.position ? `<p style="margin:0 0 8px;font-size:12px;color:var(--text-sub)">当前持仓 <b>${stockWs.position.quantity}</b> 股（可卖 ${stockWs.position.sellable_qty} 股），浮盈 <b class="${signClass(stockWs.position.pnl)}">${fmtPct(stockWs.position.pnl_pct)}</b>${stockWs.position.valuation_status === 'stale' ? ` · <span class="pill watch">沿用 ${escapeHtml(stockWs.position.price_date || '上次')} 确认价</span>` : ''}</p>` : ''}
          <form id="quick-order-form" class="v2-form-grid" novalidate>
            <div class="ticket-sides">
              <button type="button" data-side="buy" class="active-buy">买入</button>
              <button type="button" data-side="sell">卖出</button>
            </div>
            <div class="llm-form-row-2">
              <label class="v2-field">
                <span>委托方式</span>
                <select name="order_type" id="qo-type">
                  <option value="limit">限价委托</option>
                  <option value="market">市价委托</option>
                </select>
              </label>
              <label class="v2-field" id="qo-price-wrap">
                <span>委托价 <button type="button" id="fill-sup-btn" style="border:0;background:none;color:var(--brand-c);padding:0;font-size:11px">填支撑价</button></span>
                <input type="number" name="limit_price" id="qo-price" step="${pStep}" min="${pStep}" value="${initPriceVal}">
              </label>
              <label class="v2-field" id="qo-market-wrap" hidden>
                <span>委托价</span>
                <input type="text" id="qo-market-hint" value="实时市价" disabled aria-label="市价委托按实时盘口成交">
              </label>
            </div>
            <label class="v2-field">
              <span>股数 <small id="qo-cap-hint">模拟可用 ${fmtMoney(accSummary.available_cash)}</small><a href="#trade?tab=manual&open_reset=1" class="qo-edit-cap-link" id="qo-edit-cap-link" title="调整模拟初始本金（如 20万 / 50万 / 100万）或重置模拟账户">改本金</a></span>
              <input type="number" name="quantity" id="qo-qty" step="${(starStock || bseStock) ? 1 : 100}" min="${minLot}" value="${minLot}">
            </label>
            <div class="qty-presets" id="qo-presets">
              <button type="button" data-frac="0.25">1/4仓</button>
              <button type="button" data-frac="0.5">半仓</button>
              <button type="button" data-frac="0.75">3/4仓</button>
              <button type="button" data-frac="0.98">全仓</button>
            </div>
            <div id="qo-impact-box" class="order-impact-box"></div>
            <div class="qo-sl-box" id="qo-sl-box">
              <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;font-weight:650">
                <input type="checkbox" id="qo-sl-chk" style="width:auto;min-height:auto">
                <span>成交后自动挂破位止损</span>
              </label>
              <input type="number" id="qo-sl-price" step="${pStep}" min="${pStep}" value="${lv.stop_loss_price ? Number(lv.stop_loss_price).toFixed(pDigits) : ''}" placeholder="止损价">
            </div>
            <div id="qo-session-hint"></div>
            <button type="submit" class="v2-btn buy-btn" id="qo-submit">提交模拟买入</button>
          </form>
        </details>

        <div class="v2-card side-card" id="ai-stock-card">
          <h2>
            <span class="ai-card-title">✨ AI 深度研判 ${quotaPillHtml(currentAiQuota)}</span>
            <button type="button" class="v2-btn sm primary" id="run-ai-stock-btn">${stockWs.cached_ai ? '重新诊断' : '生成 AI 诊断'}</button>
          </h2>
          <details class="analysis-proof"><summary>外部模型会收到哪些信息？ · 查看核验依据</summary>
          <p class="analysis-note">可先看评分和风险，主动生成或提问才调用 AI。使用外部模型时，诊断仅发送公开行情、公告与评分。提问会发送问题、近期对话历史与公开查询结果。请勿填写身份资料、交割单或密钥。</p>
          ${renderStockEvidence(stockWs.ai_facts)}</details>
          <div id="ai-stock-box" aria-live="polite">
            ${stockWs.ai_stale ? '<p class="analysis-stale">输入或模型已变化，旧诊断已过期。请重新生成。</p>' : ''}
            ${stockWs.cached_ai ? renderAnalysisText(stockWs.cached_ai) : ''}
          </div>
          <div class="ai-chat-thread" id="ai-chat-thread"></div>
          <div class="copilot-quick-chips" id="ai-quick-chips">
            <button type="button" class="copilot-quick-btn" data-ai-q="诊断我的模拟持仓行业集中度、止损覆盖与60日相关性风险">诊断我的持仓风险</button>
            <button type="button" class="copilot-quick-btn" data-ai-q="帮我横向对比 ${escapeHtml(detail.code)} 与 ${escapeHtml((boot.watchlist.find(w => w.code !== detail.code) || {code: 'sh.600519'}).code)} 的估值、ROE与四维量化评分">横向对比龙头</button>
            <button type="button" class="copilot-quick-btn" data-ai-q="请为 ${escapeHtml(detail.name)}(${escapeHtml(detail.code)}) 制定并保存一张回踩低吸的明日交易计划卡">生成明日计划卡</button>
          </div>
          <form class="ai-ask-row" id="ai-ask-form">
            <input type="text" id="ai-ask-input" maxlength="600" placeholder="可问「什么是止损/ROE」、查个股盘口、多股PK、诊断持仓或生成明日计划…">
            <button type="submit" class="v2-btn sm primary">提问</button>
          </form>
        </div>
  `;

  // 同账户、同批次 boot 快照下切股仅替换中栏与右栏，保留顶部大盘/板块条、行动条与左栏列表。
  const snapshot = {boot, userId: currentUser?.id, epoch: cacheEpoch, deepLinkBannerHtml, degradedBannerHtml};
  const existingStage = screen.querySelector('.stage-stack');
  const existingRight = screen.querySelector('.right-stack');
  const canReuseShell = Boolean(sameWatchSnapshot(screen._watchShell, snapshot)
    && existingStage && existingRight && screen.querySelector('#watch-rail-list') && screen.querySelector('#watch-actions'));

  const prevRailEl = canReuseShell ? null : byId('watch-rail-list');
  const prevRailScrollTop = prevRailEl?.dataset.railTab === railTab ? prevRailEl.scrollTop : 0;
  screen.classList.remove('watch-switching');
  if (Array.isArray(boot.price_alerts)) {
    syncGlobalPriceAlertsBadge(boot.price_alerts);
  }

  cleanupActiveChart();
  if (canReuseShell) {
    existingStage.inert = false;
    existingRight.inert = false;
    existingStage.innerHTML = stageHtml;
    existingRight.innerHTML = rightHtml;
  } else {
    screen.innerHTML = `
      ${renderMarketStripHtml(boot.overview)}
      <section class="v2-card ac-preview" id="watch-actions" aria-label="今日行动"><a href="#actions">今日行动 →</a></section>
      ${deepLinkBannerHtml}
      ${degradedBannerHtml}
      <section class="v2-card onboard-strip" id="onboard-strip" aria-label="上手引导" aria-live="polite" hidden></section>

      <div class="terminal-grid">
        <!-- 左栏：自选 / 持仓 / 活跃热榜 -->
        <aside class="v2-card rail-card" id="watch-rail-card" aria-label="快捷标的切换">
          <div class="rail-tabs">
            <button type="button" data-rail="watch" class="${railTab === 'watch' ? 'active' : ''}">自选 (${boot.watchlist.length})</button>
            <button type="button" data-rail="pos" class="${railTab === 'pos' ? 'active' : ''}">全部持仓 (${boot.account.positions.length})</button>
            <button type="button" data-rail="hot" class="${railTab === 'hot' ? 'active' : ''}">活跃榜</button>
          </div>
          <div class="rail-filter-bar" id="watch-rail-filters" ${railTab === 'watch' ? '' : 'hidden'}>
            <button type="button" class="rail-filter-pill${watchRailFilter === 'all' ? ' active' : ''}" data-rail-filter="all">全部</button>
            <button type="button" class="rail-filter-pill${watchRailFilter === 'signal' ? ' active' : ''}" data-rail-filter="signal" title="筛选触达低吸区、临近计划价、破止损位或提醒触发的自选股">重点信号</button>
            <button type="button" class="rail-filter-pill${watchRailFilter === 'plan' ? ' active' : ''}" data-rail-filter="plan" title="已制定待核验明日计划的自选股">有计划</button>
            <button type="button" class="rail-filter-pill${watchRailFilter === 'pos' ? ' active' : ''}" data-rail-filter="pos" title="已持仓的自选股">其中持仓 ${boot.watchlist.filter(w => w.in_position).length}</button>
          </div>
          <ul class="rail-list" id="watch-rail-list"></ul>
        </aside>

        <!-- 中栏：个股盘口 + 交互式分时/蜡烛K线 + 基本面六宫格 -->
        <section class="stage-stack" aria-label="个股图表与基本面">${stageHtml}</section>

        <!-- 右栏：0-100 四维评分 + 快捷模拟下单 + Gemini AI 诊断 -->
        <aside class="right-stack" aria-label="量化评估与交易决策">${rightHtml}</aside>
      </div>
    `;
    bindSectorJumps(screen);
  }
  screen._watchShell = snapshot;
  if (typeof TodayBrief !== 'undefined') {
    TodayBrief.bindWatchSizingBar(screen, detail, lv, boot.overview?.breadth?.suggested_pos_cap_pct);
  }

  const modeKey = `guanshi_watch_full:${currentUser?.id ?? 'local'}`;
  const switcher = byId('watch-layout');
  const prevQuickDealOpen = Boolean(screen._quickDealUserOpen);
  function setLayout(full, fromToggle = false) {
    screen.classList.toggle('watch-simple', !full);
    switcher.setAttribute('aria-pressed', String(full));
    switcher.textContent = full ? '切到简洁看盘' : '展开完整交易台';
    for (const panel of screen.querySelectorAll('[data-simple]')) {
      panel.open = (!fromToggle && panel.id === 'quick-deal' && prevQuickDealOpen) ? true : full;
    }
  }
  let full = false;
  try { full = localStorage.getItem(modeKey) === '1'; }
  catch (error) { logBackgroundWarning(error); }
  setLayout(full, false);
  const quickDealEl = byId('quick-deal');
  if (quickDealEl) {
    quickDealEl.ontoggle = () => {
      if (!full) screen._quickDealUserOpen = Boolean(quickDealEl.open);
    };
  }
  switcher.onclick = () => {
    full = !full;
    screen._quickDealUserOpen = false;
    setLayout(full, true);
    try { localStorage.setItem(modeKey, full ? '1' : '0'); }
    catch (error) { logBackgroundWarning(error); showToast('当前浏览器无法记住看盘偏好'); }
  };
  Onboarding.mount(boot, detail);
  if (typeof HithinkView !== 'undefined') {
    const isHistoricalWatch = Boolean(
      (routeCtx && routeCtx.requestedDate) || (deepLinkArchive && deepLinkArchive.target_code_record)
    );
    HithinkView.mountWatch(byId('watch-hithink-slot'), {
      code: detail.code,
      name: detail.name,
      referenceDate: detail.trade_date || boot.overview?.session?.today || '',
      isHistorical: isHistoricalWatch,
      requestedDate: routeCtx?.requestedDate || '',
      ownerId: currentUser?.id ?? null,
      isActive: isActiveWatchView,
      onMessage: msg => showToast(msg),
    });
  }
  byId('score-reading').ontoggle = ev => {
    if (ev.currentTarget.open) Onboarding.done('analysis');
  };
  const acHomeBox = byId('watch-actions');
  const acHomeFresh = Boolean(readCache('actions:home:' + (currentUser?.id ?? 'local'))?.fresh);
  if (!canReuseShell || !acHomeFresh || !acHomeBox?.querySelector('.daily-next')) {
    ActionCenter.home(acHomeBox, seq, boot.overview.session);
  }
  const getChartMarkers = ws => (ws && ws.events && Array.isArray(ws.events.chart_markers) ? ws.events.chart_markers : []);

  // 左栏渲染与切换
  const railContent = r => `
          <div>
            <div class="rail-item-name">${escapeHtml(r.name)}${r.example ? '<small class="start-seed">示例</small>' : ''}</div>
            <div class="rail-item-meta"><span>${escapeHtml(r.code)}</span>${r.badge ? `<span class="pill ${escapeHtml(r.tone)}" style="padding:0 5px;font-size:10px">${escapeHtml(r.badge)}</span>` : ''}${r.radarTag ? `<span class="pill ${escapeHtml(r.radarTone)}" style="padding:0 5px;font-size:10px">${escapeHtml(r.radarTag)}</span>` : ''}</div>
          </div>
          <div class="rail-item-right">
            <span class="rail-item-price ${signClass(r.pct)}">${fmtNum(r.price)}</span>
            <span class="rail-item-pct ${signClass(r.pct)}">${fmtPct(r.pct)}</span>
          </div>
    `;
  const renderRailItemHtml = r => `
      <li>
        <button type="button" class="rail-item${r.code === currentCode ? ' active' : ''}" data-pick-code="${escapeHtml(r.code)}" aria-current="${r.code === currentCode ? 'true' : 'false'}">
          ${railContent(r)}
        </button>
      </li>
    `;
  const toWatchRailRow = w => ({
    code: w.code,
    name: w.name,
    price: w.code === detail.code ? detail.price : w.price,
    pct: w.code === detail.code ? detail.pct_change : w.pct_change,
    badge: w.code === detail.code ? score.rating_label
      : w.price == null ? '报价暂缺' : w.bar_scored ? w.rating_label : `快评 · ${w.rating_label}`,
    tone: w.code === detail.code ? score.rating_tone : w.rating_tone,
    radarTag: w.radar_tag || null,
    example: w.is_example,
    radarTone: w.radar_tone || 'neutral',
  });
  function syncRailActiveInPlace(list) {
    if (list.dataset.railTab !== railTab || !list.querySelector('[data-pick-code]')) return false;
    if (railTab === 'watch' && (list._railFilter !== watchRailFilter || list._watchlistRef !== boot.watchlist)) return false;
    // 保留按钮和焦点。上一只恢复列表报价，新标的显示刚返回的详情。
    for (const btn of list.querySelectorAll('[data-pick-code]')) {
      const code = btn.dataset.pickCode;
      const active = code === currentCode;
      if (!active && code !== prevMountedCode && !btn.matches('.switching, .active')) continue;
      btn.classList.toggle('active', active);
      btn.classList.remove('switching');
      btn.setAttribute('aria-current', String(active));
      if (railTab === 'watch' && (active || code === prevMountedCode)) {
        const row = boot.watchlist.find(w => w.code === code);
        if (row) btn.innerHTML = railContent(toWatchRailRow(row));
      }
    }
    list._lastHtml = null;
    return true;
  }

  async function paintRail() {
    const listEl = byId('watch-rail-list');
    const filterBarEl = byId('watch-rail-filters');
    if (filterBarEl) filterBarEl.hidden = railTab !== 'watch';
    if (!listEl) return;
    let rows = [];
    if (railTab === 'watch') {
      let wList = boot.watchlist;
      if (watchRailFilter === 'signal') {
        wList = wList.filter(w => Boolean(w.radar_tag));
      } else if (watchRailFilter === 'plan') {
        wList = wList.filter(w => Boolean(w.has_plan));
      } else if (watchRailFilter === 'pos') {
        wList = wList.filter(w => Boolean(w.in_position));
      }
      rows = wList.map(toWatchRailRow);
    } else if (railTab === 'pos') {
      const watched = new Set(boot.watchlist.map(row=>row.code));
      rows = boot.account.positions.map(p => ({
        code: p.code, name: p.name, price: p.price, pct: p.pct_change, badge: `${watched.has(p.code) ? '' : '未自选 · '}浮盈 ${fmtPct(p.pnl_pct, 1)}`, tone: p.pnl >= 0 ? 'bull' : 'bear', radarTag: p.sellable_qty === 0 ? 'T+1锁' : null, radarTone: 'neutral',
      }));
    } else {
      if (!cachedHotPool) {
        const hotHit = readCache(screenerCacheKey('active', currentMode, 'all'));
        if (hotHit) {
          cachedHotPool = hotHit.data.rows;
        } else {
          listEl._lastHtml = null;
          listEl.innerHTML = '<li style="padding:14px;font-size:12px;color:var(--text-sub)">正在加载全A活跃榜…</li>';
          try {
            const sc = await api('/api/v2/screener?' + new URLSearchParams({pool:'active', mode:currentMode, rating:'all'}));
            if (seq !== navGeneration) return;
            cachedHotPool = sc.rows;
            if (railTab !== 'hot') return;
          } catch (err) {
            logBackgroundWarning(err);
            if (seq !== navGeneration || railTab !== 'hot') return;
            listEl.innerHTML = '<li style="padding:14px">活跃榜读取失败，请重新点击活跃榜。</li>';
            return;
          }
        }
      }
      rows = cachedHotPool.slice(0, 30).map(r => {
        const cachedWs = readCache(stockCacheKey(r.code, 'day', currentMode))?.data;
        const deepScore = cachedWs?.score;
        const badge = deepScore ? `${deepScore.total_score}分` : `快评 ${r.total_score}分`;
        const tone = deepScore ? deepScore.rating_tone : r.rating_tone;
        return {
          code: r.code, name: r.name, price: r.price, pct: r.pct_change, badge, tone, radarTag: null, radarTone: 'neutral',
        };
      });
    }

    if (!rows.length) {
      if (railTab === 'pos') {
        listEl.innerHTML = `
          <li class="rail-empty-guide">
            <span>还没有模拟持仓。想跟踪价格，先设到价提醒即可。导入持仓只会调整模拟账户。</span>
            <div class="rail-empty-actions">
              <button type="button" class="v2-btn sm primary" id="rail-imp-pos-btn">导入我的实盘数据</button>
              <a class="v2-btn sm" href="#trade?tab=quant">了解自动模拟</a>
              <a class="v2-btn sm" href="#screener">查看候选</a>
            </div>
          </li>
        `;
        const impBtn = byId('rail-imp-pos-btn');
        if (impBtn) impBtn.onclick = chooseImport;
      } else if (railTab === 'watch' && watchRailFilter !== 'all') {
        listEl.innerHTML = `<li style="padding:16px 12px;font-size:12px;color:var(--text-sub)">当前筛选下暂无自选股，<button type="button" id="rail-reset-filter" style="border:0;background:none;color:var(--brand-c);padding:0;font-weight:650;cursor:pointer">显示全部自选</button></li>`;
        const rst = byId('rail-reset-filter');
        if (rst) rst.onclick = () => {
          watchRailFilter = 'all';
          for (const fb of screen.querySelectorAll('[data-rail-filter]')) fb.classList.toggle('active', fb.dataset.railFilter === 'all');
          paintRail();
        };
      } else {
        listEl.innerHTML = '<li style="padding:16px 12px;font-size:12.5px;color:var(--text-sub)">还没有自选股。<button type="button" class="v2-btn sm" data-start="search">搜一只股票</button></li>';
      }
      listEl.dataset.railTab = railTab;
      listEl._railFilter = watchRailFilter;
      listEl._watchlistRef = boot.watchlist;
      listEl._lastHtml = '';
      return;
    }
    const nextRailHtml = rows.map(renderRailItemHtml).join('');
    if (listEl._lastHtml !== nextRailHtml) {
      const keepScrollTop = listEl.scrollTop;
      listEl.innerHTML = nextRailHtml;
      listEl._lastHtml = nextRailHtml;
      if (keepScrollTop > 0) listEl.scrollTop = keepScrollTop;
    }
    listEl.dataset.railTab = railTab;
    listEl._railFilter = watchRailFilter;
    listEl._watchlistRef = boot.watchlist;
    if (!listEl._delegatedPick) {
      listEl._delegatedPick = true;
      listEl.addEventListener('click', ev => {
        const pickBtn = ev.target && ev.target.closest ? ev.target.closest('[data-pick-code]') : null;
        if (!pickBtn || !listEl.contains(pickBtn)) return;
        const nextCode = normalizeCodeClient(pickBtn.dataset.pickCode);
        if (!nextCode) return;
        const nameEl = pickBtn.querySelector('.rail-item-name');
        const nextName = nameEl ? nameEl.textContent.replace(/示例$/, '').trim() : nextCode;
        watchRailReturn = {
          tab: railTab,
          filter: watchRailFilter,
          scrollTop: listEl.scrollTop || 0,
          code: nextCode,
        };
        currentCode = nextCode;
        Onboarding.done('pick', currentCode);
        window.history.replaceState(null, '', `#watch?code=${encodeURIComponent(currentCode)}`);
        renderRoute(false, {
          explicitStockSwitch: true,
          source: 'rail',
          targetCode: nextCode,
          targetName: nextName,
        });
      });
    }
  }
  const railListEl = byId('watch-rail-list');
  const railReusedInPlace = canReuseShell && syncRailActiveInPlace(railListEl);
  if (!railReusedInPlace) {
    paintRail();
  }

  // 若首屏左栏含未带日K评分的快速快照，经 singleflight 去重同步 160 日 K 线全指标评分并写回缓存
  if (!boot.watchChartsChecked && Array.isArray(boot.watchlist) && boot.watchlist.some(w => !w.bar_scored)) {
    const syncMode = currentMode;
    const syncEpoch = cacheEpoch;
    fetchCached('watchlist_bars:' + syncMode, '/api/v2/watchlist?' + new URLSearchParams({mode: syncMode}))
      .then(res => {
        if (redirectingToAuth || syncEpoch !== cacheEpoch || !Array.isArray(res.items)) return;
        // 补齐本次快照内的评分，不延长账户有效期，也不覆盖之后取得的快照。
        boot.watchlist = res.items;
        boot.watchChartsChecked = true;
        if (seq === navGeneration && currentMode === syncMode && cachedBootstrap === boot) paintRail();
      })
      .catch(logBackgroundWarning);
  }

  for (const tb of screen.querySelectorAll('[data-rail]')) {
    tb.onclick = () => {
      railTab = tb.dataset.rail;
      for (const x of screen.querySelectorAll('[data-rail]')) x.classList.toggle('active', x === tb);
      paintRail();
    };
  }
  for (const fb of screen.querySelectorAll('[data-rail-filter]')) {
    fb.onclick = () => {
      watchRailFilter = fb.dataset.railFilter;
      for (const x of screen.querySelectorAll('[data-rail-filter]')) x.classList.toggle('active', x === fb);
      paintRail();
    };
  }
  const lvToggleBtn = byId('toggle-levels-btn');
  if (lvToggleBtn) {
    lvToggleBtn.onclick = () => {
      showKlineLevels = !showKlineLevels;
      lvToggleBtn.classList.toggle('primary', showKlineLevels);
      mountStockChart(byId('kline-stage'), byId('chart-hud'), stockWs.chart, stockWs.score.levels, currentSubInd, getChartMarkers(stockWs));
    };
  }

  // 图表周期与副图切换（支持 SWR 0ms 周期秒切）
  for (const pb of screen.querySelectorAll('#period-tabs button')) {
    pb.onclick = async () => {
      if (!isActiveWatchView()) return;
      if (pb.dataset.period === currentPeriod) return;
      currentPeriod = pb.dataset.period;
      for (const x of screen.querySelectorAll('#period-tabs button')) x.classList.toggle('active', x === pb);
      byId('subind-tabs').hidden = currentPeriod === 'intraday';
      byId('zoom-btns').hidden = currentPeriod === 'intraday';
      if (lvToggleBtn) lvToggleBtn.hidden = currentPeriod !== 'day';
      const pinEl = byId('chart-event-pin');
      if (pinEl) pinEl.hidden = true;
      const periodSnap = currentPeriod;
      const codeSnap = currentCode;
      const modeSnap = currentMode;
      const hit = readCache(stockCacheKey(codeSnap, periodSnap, modeSnap));
      if (hit) {
        stockWs = hit.data;
        mountStockChart(byId('kline-stage'), byId('chart-hud'), stockWs.chart, stockWs.score.levels, currentSubInd, getChartMarkers(stockWs));
        if (!hit.fresh) {
          const periodEpoch = cacheEpoch;
          const prevStockSig = watchRenderSignature(null, stockWs, currentUser);
          fetchStockWorkspace(codeSnap, periodSnap, modeSnap).then(freshWs => {
            if (isActiveWatchView() && periodEpoch === cacheEpoch && currentCode === codeSnap && currentPeriod === periodSnap && currentMode === modeSnap) {
              if (freshWs.unavailable) return mountWatchDom(screen,seq,boot,freshWs,routeCtx,deepLinkArchive);
              const nextStockSig = watchRenderSignature(null, freshWs, currentUser);
              stockWs = freshWs;
              if (nextStockSig !== prevStockSig) {
                mountStockChart(byId('kline-stage'), byId('chart-hud'), stockWs.chart, stockWs.score.levels, currentSubInd, getChartMarkers(stockWs));
              }
            }
          }).catch(logBackgroundWarning);
        }
        return;
      }
      try {
        const refreshed = await fetchStockWorkspace(codeSnap, periodSnap, modeSnap);
        if (seq !== navGeneration || currentPeriod !== periodSnap || currentCode !== codeSnap) return;
        if (refreshed.unavailable) return mountWatchDom(screen,seq,boot,refreshed,routeCtx,deepLinkArchive);
        stockWs = refreshed;
        mountStockChart(byId('kline-stage'), byId('chart-hud'), stockWs.chart, stockWs.score.levels, currentSubInd, getChartMarkers(stockWs));
      } catch (err) {
        showToast(displayError(err));
      }
    };
  }

  for (const sb of screen.querySelectorAll('#subind-tabs button')) {
    sb.onclick = () => {
      if (!isActiveWatchView()) return;
      currentSubInd = sb.dataset.sub;
      for (const x of screen.querySelectorAll('#subind-tabs button')) x.classList.toggle('active', x === sb);
      mountStockChart(byId('kline-stage'), byId('chart-hud'), stockWs.chart, stockWs.score.levels, currentSubInd, getChartMarkers(stockWs));
    };
  }

  for (const zb of screen.querySelectorAll('#zoom-btns button')) {
    zb.onclick = () => {
      if (!isActiveWatchView()) return;
      klineZoomCount = Math.max(30, Math.min(160, klineZoomCount + Number(zb.dataset.zoom)));
      mountStockChart(byId('kline-stage'), byId('chart-hud'), stockWs.chart, stockWs.score.levels, currentSubInd, getChartMarkers(stockWs));
    };
  }

  // 自选增删
  byId('toggle-watch-btn').onclick = async () => {
    if (!isActiveWatchView()) return;
    const btn = byId('toggle-watch-btn');
    btn.disabled = true;
    try {
      if (stockWs.in_watchlist) {
        await api('/api/v2/watchlist?' + new URLSearchParams({code: detail.code}), 'DELETE');
        if (seq !== navGeneration) return;
        showToast(`已将 ${detail.name} 移出自选`);
      } else {
        await api('/api/v2/watchlist', 'POST', {code: detail.code});
        if (seq !== navGeneration) return;
        Onboarding.done('pick');
        showToast(`已将 ${detail.name} 加入自选`);
      }
      renderRoute(true);
    } catch (err) {
      if (seq !== navGeneration) return;
      showToast(displayError(err));
      if (btn.isConnected) btn.disabled = false;
    }
  };

  // 历史信号回测弹窗（当前页就地打开，支持短线/中线切换与交易明细）
  byId('open-bt-btn').onclick = () => {
    if (!isActiveWatchView()) return;
    openBacktestModal(detail, currentMode);
  };

  // 记明日计划弹窗（当前页就地打开，自动预填支撑/止损价）
  byId('open-palert-btn').onclick = () => {
    if (!isActiveWatchView()) return;
    openPriceAlertModal(detail, score, boot.overview.session, stockWs.price_alerts, nextAlerts => {
      stockWs.price_alerts = nextAlerts;
      const activeCnt = Array.isArray(nextAlerts) ? nextAlerts.filter(a => a.status === 'active').length : 0;
      const btn = byId('open-palert-btn');
      if (btn) btn.textContent = activeCnt > 0 ? `到价提醒 (${activeCnt})` : '到价提醒';
    });
  };

  byId('jump-plan-btn').onclick = () => {
    if (!isActiveWatchView()) return;
    openQuickPlanModal(detail, score, stockWs.position, minLot);
  };
  const mobFocusOrderBtn = byId('mob-focus-order-btn');
  if (mobFocusOrderBtn) {
    mobFocusOrderBtn.onclick = () => {
      if (!isActiveWatchView()) return;
      byId('quick-deal').open = true;
      const fEl = byId('quick-order-form');
      if (fEl) fEl.scrollIntoView({behavior: 'smooth', block: 'center'});
    };
  }
  const mobFocusPlanBtn = byId('mob-focus-plan-btn');
  if (mobFocusPlanBtn) {
    mobFocusPlanBtn.onclick = () => {
      if (!isActiveWatchView()) return;
      openQuickPlanModal(detail, score, stockWs.position, minLot);
    };
  }
  const mobFocusRailBtn = byId('mob-focus-rail-btn');
  if (mobFocusRailBtn) {
    if (watchRailReturn) {
      const retLabel = watchRailReturn.tab === 'pos'
        ? '↩ 返回持仓'
        : (watchRailReturn.tab === 'hot' ? '↩ 返回活跃榜' : '↩ 返回自选');
      mobFocusRailBtn.textContent = retLabel;
      mobFocusRailBtn.dataset.railReturn = '1';
    }
    mobFocusRailBtn.onclick = () => {
      pendingWatchFocus = null;
      const saved = watchRailReturn;
      if (saved) {
        if (railTab !== saved.tab) {
          railTab = saved.tab;
          for (const x of screen.querySelectorAll('[data-rail]')) {
            x.classList.toggle('active', x.dataset.rail === railTab);
          }
        }
        if (railTab === 'watch' && watchRailFilter !== saved.filter) {
          watchRailFilter = saved.filter;
          for (const x of screen.querySelectorAll('[data-rail-filter]')) {
            x.classList.toggle('active', x.dataset.railFilter === watchRailFilter);
          }
        }
        paintRail().then(() => {
          if (!mobFocusRailBtn.isConnected || saved !== watchRailReturn) return;
          const rEl = byId('watch-rail-card');
          const lEl = byId('watch-rail-list');
          if (rEl) rEl.scrollIntoView({behavior: 'auto', block: 'start'});
          if (lEl && typeof saved.scrollTop === 'number') lEl.scrollTop = saved.scrollTop;
          const rowBtn = lEl && saved.code
            ? Array.from(lEl.querySelectorAll('[data-pick-code]')).find(b => normalizeCodeClient(b.dataset.pickCode) === saved.code)
            : null;
          if (rowBtn && typeof rowBtn.focus === 'function') rowBtn.focus({preventScroll: true});
        });
        return;
      }
      const rEl = byId('watch-rail-card');
      if (rEl) rEl.scrollIntoView({behavior: 'auto', block: 'start'});
    };
  }
  if (routeCtx && routeCtx.autoOpenBacktest) {
    requestAnimationFrame(() => {
      if (seq === navGeneration) openBacktestModal(detail, currentMode);
    });
  }

  // 右栏快捷模拟下单逻辑
  let qSide = 'buy';
  const qoForm = byId('quick-order-form');
  const qoType = byId('qo-type');
  const qoPrice = byId('qo-price');
  const qoPriceWrap = byId('qo-price-wrap');
  const qoMarketWrap = byId('qo-market-wrap');
  const qoQty = byId('qo-qty');
  const qoSubmit = byId('qo-submit');
  const qoHint = byId('qo-cap-hint');
  const qoImpactBox = byId('qo-impact-box');
  const qoSlBox = byId('qo-sl-box');
  const qoSlChk = byId('qo-sl-chk');
  const qoSlPrice = byId('qo-sl-price');
  const qoSessHint = byId('qo-session-hint');

  function syncQuickTicket() {
    for (const sb of qoForm.querySelectorAll('[data-side]')) {
      const s = sb.dataset.side;
      sb.className = s === qSide ? (qSide === 'buy' ? 'active-buy' : 'active-sell') : '';
    }
    const isMarket = qoType.value === 'market';
    qoPrice.disabled = isMarket;
    qoPriceWrap.hidden = isMarket;
    if (qoMarketWrap) qoMarketWrap.hidden = !isMarket;
    if (qoSlBox) qoSlBox.hidden = qSide !== 'buy';
    if (qoSlPrice) qoSlPrice.disabled = qSide !== 'buy' || !(qoSlChk && qoSlChk.checked);
    const sessObj = boot.overview && boot.overview.session;
    if (qoSessHint) qoSessHint.innerHTML = renderSessionExpectHtml(sessObj, false);
    qoSubmit.className = `v2-btn ${qSide === 'buy' ? 'buy-btn' : 'sell-btn'}`;
    qoSubmit.textContent = qSide === 'buy' ? '提交模拟买入' : '提交模拟卖出';
    const sellable = stockWs.position ? Number(stockWs.position.sellable_qty || 0) : 0;
    const rawQtyNum = Number(qoQty.value);
    const lotsLabel = Number.isInteger(rawQtyNum) && rawQtyNum > 0 ? formatShareLotsText(detail.code, rawQtyNum) : '';
    const editCapLink = byId('qo-edit-cap-link');
    if (editCapLink) editCapLink.hidden = qSide !== 'buy';
    if (qSide === 'buy') {
      qoQty.min = String(minLot);
      qoQty.step = (starStock || bseStock) ? '1' : '100';
      qoHint.textContent = `${lotsLabel ? `${lotsLabel} · ` : ''}可用 ${fmtMoney(accSummary.available_cash)}`;
    } else {
      const allowOddSell = sellable > 0 && (sellable < minLot || sellable % 100 !== 0);
      qoQty.min = allowOddSell ? String(sellable) : String(minLot);
      qoQty.step = (starStock || bseStock || allowOddSell) ? '1' : '100';
      qoHint.textContent = `${lotsLabel ? `${lotsLabel} · ` : ''}可卖 ${sellable} 股`;
    }
    if (qoImpactBox) {
      const refPx = isMarket ? Number(detail.price || 0) : Number(qoPrice.value || detail.price || 0);
      const qtyCheck = validateOrderTicketInput({
        code: detail.code,
        side: qSide,
        orderType: qoType.value,
        limitPriceRaw: isMarket ? String(refPx || 1) : qoPrice.value,
        quantityRaw: qoQty.value,
        sellableQty: sellable,
      });
      const qtyWarn = (!qtyCheck.ok && qtyCheck.field === 'qty') ? qtyCheck.message : '';
      const impact = calcOrderImpactPreview({
        code: detail.code,
        industry: detail.industry,
        side: qSide,
        orderType: qoType.value,
        price: refPx,
        quantity: Number(qoQty.value || minLot),
        isTradingHours: Boolean(sessObj && sessObj.is_trading_hours),
        accountSummary: accSummary,
        positions: boot.account ? boot.account.positions : [],
      });
      qoImpactBox.innerHTML = renderOrderImpactHtml(impact, qtyWarn);
      qoImpactBox.hidden = !impact && !qtyWarn;
    }
  }
  syncQuickTicket();

  qoForm.addEventListener('input', () => { activeOrderDirty = true; syncQuickTicket(); });
  qoForm.addEventListener('change', () => { activeOrderDirty = true; syncQuickTicket(); });
  for (const sb of qoForm.querySelectorAll('[data-side]')) {
    sb.onclick = () => { activeOrderDirty = true; qSide = sb.dataset.side; syncQuickTicket(); };
  }
  qoType.onchange = () => { activeOrderDirty = true; syncQuickTicket(); };
  if (qoSlChk) {
    qoSlChk.onchange = () => {
      activeOrderDirty = true;
      syncQuickTicket();
      if (qoSlChk.checked && qoSlPrice) qoSlPrice.focus();
    };
  }
  byId('fill-sup-btn').onclick = () => {
    if (lv.support_price) {
      activeOrderDirty = true;
      qoPrice.value = Number(lv.support_price).toFixed(pDigits);
      syncQuickTicket();
    }
  };

  for (const pb of qoForm.querySelectorAll('#qo-presets button')) {
    pb.onclick = () => {
      activeOrderDirty = true;
      const frac = Number(pb.dataset.frac);
      if (qSide === 'buy') {
        const rawRef = qoType.value === 'limit' ? Number(qoPrice.value || detail.price) : Number(detail.price);
        if (!Number.isFinite(rawRef) || rawRef <= 0) {
          showToast('当前标的无有效参考价，请手动填写委托价');
          return;
        }
        const budget = accSummary.available_cash * frac;
        const rawShares = Math.floor(budget / (rawRef * 1.002));
        const shares = starStock
          ? (rawShares >= 200 ? rawShares : 0)
          : (bseStock ? (rawShares >= 100 ? rawShares : 0) : Math.floor(rawShares / 100) * 100);
        if (shares > 0) qoQty.value = String(shares);
      } else {
        const sellable = stockWs.position ? Number(stockWs.position.sellable_qty || 0) : 0;
        if (sellable <= 0) return;
        let shares = frac >= 0.95 ? sellable : Math.floor((sellable * frac) / 100) * 100;
        if (starStock) {
          shares = frac >= 0.95 ? sellable : Math.max(Math.min(200, sellable), Math.floor(sellable * frac));
        } else {
          shares = Math.max(Math.min(100, sellable), shares);
        }
        qoQty.value = String(Math.min(sellable, shares));
      }
      syncQuickTicket();
    };
  }

  qoForm.onsubmit = async ev => {
    ev.preventDefault();
    if (!isActiveWatchView()) return;
    const sellable = stockWs.position ? Number(stockWs.position.sellable_qty || 0) : 0;
    const check = validateOrderTicketInput({
      code: detail.code,
      side: qSide,
      orderType: qoType.value,
      limitPriceRaw: qoPrice.value,
      quantityRaw: qoQty.value,
      sellableQty: sellable,
    });
    if (!check.ok) {
      showToast(check.message);
      if (check.field === 'price') qoPrice.focus();
      else if (check.field === 'qty') qoQty.focus();
      return;
    }
    qoSubmit.disabled = true;
    try {
      const payload = {
        code: detail.code,
        side: qSide,
        order_type: qoType.value,
        limit_price: qoType.value === 'limit' ? Number(qoPrice.value) : null,
        quantity: Number(qoQty.value),
      };
      if (qSide === 'buy' && qoSlChk && qoSlChk.checked) {
        const slNum = Number(qoSlPrice.value);
        if (!Number.isFinite(slNum) || slNum <= 0) {
          showToast('请填写有效的联动破位止损价格');
          qoSubmit.disabled = false;
          qoSlPrice.focus();
          return;
        }
        payload.stop_loss_price = slNum;
      }
      const res = await api('/api/v2/orders', 'POST', payload);
      if (seq !== navGeneration) return;
      activeOrderDirty = false;
      const ord = res.order;
      const slTail = payload.stop_loss_price ? ` · 已挂联动止损@${payload.stop_loss_price}` : '';
      showToast(`${ord.side_label}委托已受理：${ord.name} ${ord.quantity}股 · ${ord.status_label}${slTail}${res.risk_hint ? '（' + res.risk_hint + '）' : ''}`);
      renderRoute(true);
    } catch (err) {
      if (seq !== navGeneration) return;
      showToast(displayError(err));
      if (qoSubmit.isConnected) qoSubmit.disabled = false;
    }
  };

  // AI 诊断与多轮对话
  const owner = currentUser;
  byId('ai-show-events').onclick = () => {
    const radar = screen.querySelector('.event-radar-card');
    radar.focus();
    radar.scrollIntoView({block: 'center'});
  };
  const aiBtn = byId('run-ai-stock-btn');
  const aiBox = byId('ai-stock-box');
  aiBtn.onclick = async () => {
    if (!isActiveWatchView()) return;
    const modeSnap = currentMode;
    const periodSnap = currentPeriod;
    const codeSnap = detail.code;
    aiBtn.disabled = true;
    aiRequestInFlight += 1;
    const prevTxt = aiBtn.textContent;
    aiBtn.textContent = '分析中…';
    aiBox.innerHTML = '<div style="font-size:12.5px;color:var(--text-sub)">正在综合 K 线均线、量价与财务数据生成研判…</div>';
    try {
      const reqBody = {
        code: codeSnap,
        mode: modeSnap,
        force: Boolean(stockWs.cached_ai),
      };
      let res;
      try {
        res = await api('/api/v2/ai/stock', 'POST', reqBody);
      } catch (firstErr) {
        if (!isAiQuotaOrUpstreamError(firstErr)) throw firstErr;
        res = await api('/api/v2/ai/stock', 'POST', {...reqBody, local_fallback: true});
      }
      if (!await currentAnalysisView(seq, owner, aiBox)) return;
      if (res.ai_quota) syncAiQuota(res.ai_quota);
      if (res.ai_digest !== stockWs.ai_digest) {
        showToast('行情或账户已变化，正在刷新核验依据。');
        renderRoute(true);
        return;
      }
      Onboarding.done('analysis');
      stockWs.cached_ai = res;
      stockWs.ai_stale = false;
      storeStockPayload(stockWs, codeSnap, periodSnap, modeSnap);
      aiBox.innerHTML = renderAnalysisText(res);
      aiBtn.textContent = '重新诊断';
    } catch (err) {
      if (seq === navGeneration && currentCode === codeSnap) {
        aiBox.innerHTML = `<p style="margin:0;color:var(--up-c);font-size:12.5px">${escapeHtml(displayError(err))}</p>`;
        aiBtn.textContent = prevTxt;
      }
    } finally {
      aiRequestInFlight = Math.max(0, aiRequestInFlight - 1);
      if (aiBtn.isConnected) aiBtn.disabled = false;
    }
  };

  const threadKey = stockWs.ai_digest;
  const pendingThreadKey = `pending:${detail.code}:${currentMode}`;
  let threadHistory = [];
  if (chatThreads.has(threadKey)) {
    threadHistory = chatThreads.get(threadKey).slice();
    chatThreads.delete(pendingThreadKey);
  } else if (chatThreads.has(pendingThreadKey)) {
    threadHistory = chatThreads.get(pendingThreadKey).slice();
    chatThreads.delete(pendingThreadKey);
    chatThreads.set(threadKey, threadHistory.slice());
  }
  const threadEl = byId('ai-chat-thread');

  function paintChat() {
    threadEl.innerHTML = threadHistory.map(m => {
      if (m.role !== 'assistant') {
        return `<div class="chat-msg user">${escapeHtml(m.content)}</div>`;
      }
      const traceHtml = (Array.isArray(m.tool_traces) && m.tool_traces.length)
        ? `<div class="copilot-trace-list">${m.tool_traces.map(t => `<span class="copilot-trace-chip">⚡ ${escapeHtml(t)}</span>`).join('')}</div>`
        : '';
      const plansHtml = (Array.isArray(m.created_plans) && m.created_plans.length)
        ? m.created_plans.map(pl => `
            <div class="copilot-plan-card">
              <span>📋 已落库计划：<b>${escapeHtml(pl.name)}</b> · ${escapeHtml(pl.direction_label)}（触发 ${fmtNum(pl.trigger_price)} / 止损 ${fmtNum(pl.stop_price)}）</span>
              <a class="v2-btn sm primary" href="#review?plan_code=${encodeURIComponent(pl.code)}">去复盘转单 →</a>
            </div>
          `).join('')
        : '';
      return `<div class="chat-msg assistant ai-body" style="white-space:normal">${traceHtml}${renderRichText(m.content)}${plansHtml}</div>`;
    }).join('');
    if (threadHistory.length) {
      threadEl.scrollTop = threadEl.scrollHeight;
    }
  }
  paintChat();

  const aiAskForm = byId('ai-ask-form');
  for (const qb of screen.querySelectorAll('#ai-quick-chips [data-ai-q]')) {
    qb.onclick = () => {
      const inp = byId('ai-ask-input');
      if (!inp || inp.disabled) return;
      inp.value = qb.dataset.aiQ;
      aiAskForm.requestSubmit();
    };
  }

  aiAskForm.onsubmit = async ev => {
    ev.preventDefault();
    if (!isActiveWatchView()) return;
    const form = ev.currentTarget;
    const inp = byId('ai-ask-input');
    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn && submitBtn.disabled) return;
    const q = inp.value.trim();
    if (!q) return;
    const modeSnap = currentMode;
    inp.value = '';
    inp.disabled = true;
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = '副驾调研中…';
    }
    aiRequestInFlight += 1;
    threadHistory.push({role: 'user', content: q});
    paintChat();
    try {
      const compactHistory = threadHistory
        .slice(Math.max(0, threadHistory.length - 7), -1)
        .map(m => ({role: m.role, content: String(m.content || '').slice(0, 1200)}));
      const chatPayload = {
        code: detail.code,
        mode: modeSnap,
        question: q,
        history: compactHistory,
      };
      let res;
      try {
        res = await api('/api/v2/ai/chat', 'POST', chatPayload);
      } catch (firstErr) {
        if (!isAiQuotaOrUpstreamError(firstErr)) throw firstErr;
        res = await api('/api/v2/ai/chat', 'POST', {...chatPayload, local_fallback: true});
      }
      if (!await currentAnalysisView(seq, owner, threadEl)) return;
      const assistantMsg = {
        role: 'assistant',
        content: res.answer,
        tool_traces: Array.isArray(res.tool_traces) ? res.tool_traces : [],
        created_plans: Array.isArray(res.created_plans) ? res.created_plans : [],
      };
      if (Array.isArray(res.created_plans) && res.created_plans.length) {
        Onboarding.done('plan');
      }
      if (res.ai_quota) syncAiQuota(res.ai_quota);
      if (JSON.stringify(res.facts) !== JSON.stringify(stockWs.ai_facts)) {
        threadHistory.push(assistantMsg);
        if (res.ai_digest) chatThreads.set(res.ai_digest, threadHistory.slice());
        chatThreads.set(`pending:${detail.code}:${modeSnap}`, threadHistory.slice());
        showToast('核验依据已同步最新行情。');
        renderRoute(true);
        return;
      }
      threadHistory.push(assistantMsg);
      chatThreads.set(threadKey, threadHistory.slice());
      paintChat();
    } catch (err) {
      if (!threadEl.isConnected || seq !== navGeneration || owner !== currentUser) return;
      threadHistory.pop();
      paintChat();
      inp.value = q;
      showToast(`提问失败：${displayError(err)}`);
    } finally {
      aiRequestInFlight = Math.max(0, aiRequestInFlight - 1);
      if (inp.isConnected) inp.disabled = false;
      if (submitBtn && submitBtn.isConnected) {
        submitBtn.disabled = false;
        submitBtn.textContent = '提问';
      }
    }
  };

  // 先定位再按当前容器尺寸画图，避免写入图表指标后又同步读取布局。
  if (!canReuseShell && railListEl && prevRailScrollTop > 0) {
    railListEl.scrollTop = prevRailScrollTop;
  }
  consumePendingWatchFocus(screen, seq);
  mountStockChart(byId('kline-stage'), byId('chart-hud'), stockWs.chart, lv, currentSubInd, getChartMarkers(stockWs));
}

function bindSectorJumps(root) {
  for (const btn of root.querySelectorAll('[data-jump-stock]')) {
    btn.onclick = () => {
      Onboarding.done('pick');
      currentCode = btn.dataset.jumpStock;
      navigateTo('watch', {code: currentCode});
    };
  }
  for (const sbtn of root.querySelectorAll('[data-jump-sector]')) {
    sbtn.onclick = () => {
      const poolKey = 'sector:' + sbtn.dataset.jumpSector;
      selectPool(poolKey);
      navigateTo('screener', {pool: poolKey});
    };
  }
}

/* ==================== 页面 2：选股 · 预测（板块穿透 + 多因子组合筛选 + 0-100 多维量化雷达） ==================== */
let screenerSearchTimer = null;
let screenerReturn = null;
let pausedScreenerId = null;

function selectPool(pool) {
  if (pool === screenerPool) return;
  const board = id => id.startsWith('sector:') || id === 'watchlist';
  if (board(pool) || board(screenerPool)) {
    screenerRating = 'all';
    screenerQuery = '';
  }
  screenerFilters = {...screenerFilters, industry:''};
  screenerPool = pool;
  screenerLimit = 120;
  screenerReturn = null;
}

function resetScreener() {
  pausedScreenerId = null;
  screenerQuery = '';
  screenerRating = 'all';
  screenerFilters = defaultScreenerFilters();
  screenerSortBy = 'total_score';
  screenerSortDir = 'desc';
  screenerFilterOpen = false;
  screenerLimit = 120;
  screenerReturn = null;
  restoreScreenerFocus = false;
}

function screenerChips(tabs, poolLabel = '') {
  const labels = {
    industry:'行业 ', min_score:'评分 ≥ ', min_roe:'ROE ≥ ', max_pe:'0 < PE ≤ ',
    min_mv:'市值下限 ', max_mv:'市值上限 ', min_turnover:'换手 ≥ ', max_turnover:'换手 ≤ ',
    min_vol_ratio:'量比 ≥ ', above_ma20:'站上 MA20', exclude_st:'剔除 ST',
    exclude_bse:'剔除北交所', exclude_event_risk:'排除解禁风险', enrich_bars:'K 线深评',
  };
  const chips = [];
  if (screenerPool.startsWith('sector:')) chips.push(['sector', '板块 ' + formatIndustryDisplay(poolLabel || screenerPool)]);
  if (screenerQuery) chips.push(['q', '搜索 '+screenerQuery]);
  if (screenerRating !== 'all') chips.push(['rating',tabs.find(t=>t.id===screenerRating).label]);
  for (const [key,label] of Object.entries(labels)) {
    const val = screenerFilters[key];
    if (val === '' || val === false || val == null) continue;
    const unit = key.endsWith('_mv') ? ' 亿' : key.endsWith('_roe') || key.endsWith('_turnover') ? '%' : '';
    const displayVal = key === 'industry' ? formatIndustryDisplay(val) : (val === true ? '' : val);
    chips.push([key,label+displayVal+unit]);
  }
  return chips.map(([key,label])=>`<button type="button" data-remove-filter="${escapeHtml(key)}" aria-label="移除${escapeHtml(label)}">${escapeHtml(label)} <span aria-hidden="true">×</span></button>`).join('');
}

function scanParams(token) {
  return new URLSearchParams({scan_id:token, rating:screenerRating, limit:screenerLimit,
    sort_by:screenerSortBy, sort_dir:screenerSortDir});
}

async function fetchScanPage(token) {
  const query=scanParams(token);
  const page=await api('/api/v2/screener?'+query);
  if (page.scan_expired) return page;
  const requested=Number(query.get('limit'));
  while (page.has_more && page.rows.length < requested) {
    query.set('offset',String(page.rows.length));
    query.set('limit',String(requested-page.rows.length));
    const more=await api('/api/v2/screener?'+query);
    if (more.scan_expired) return more;
    if (!more.rows.length) throw new Error('名单已变化，请刷新后再试');
    page.rows.push(...more.rows);
    page.has_more=more.has_more;
  }
  return page;
}

function radarSummary(data, tabs) {
  const scan = data.scan;
  const details = [];
  if (data.expected_count != null && data.expected_count !== data.total_count) {
    details.push(`数据仅覆盖 ${data.total_count} / ${data.expected_count} 只`);
  }
  if (scan.missing_metrics) details.push(`${scan.missing_metrics} 只缺筛选指标`);
  if (scan.unavailable) details.push(`${scan.unavailable} 只缺日 K`);
  if (scan.insufficient) details.push(`${scan.insufficient} 只均线资料不足`);
  const unknownRisk = Object.keys(data.risk_coverage.unknown).length;
  if (unknownRisk) details.push(`${unknownRisk} 只风险未核实`);
  const active = tabs.find(t=>t.id===screenerRating).label;
  const chips = screenerChips(tabs, data.pool_label);
  const incomplete = details.length > 0;
  const waiting = scan.pending;
  const unavailable = scan.unavailable + scan.insufficient;
  const unknown = !waiting && !data.filtered_count && (unavailable || scan.missing_metrics || unknownRisk ||
    (data.expected_count != null && data.expected_count > data.total_count));
  let empty = '没有股票符合当前条件';
  if (data.filtered_count && screenerRating !== 'all') empty = `${data.filtered_count} 只中没有「${active}」`;
  else if (waiting) empty = '先看快评，核查完成后再显示最终名单';
  else if (incomplete) empty = '暂无已确认符合的股票，部分资料未核实';
  const coverage = `<div class="radar-scope">
    <span>${escapeHtml(data.pool_label)} · ${escapeHtml(data.total_count)} 只${data.sample_pool?'样本':''}</span>
    <span>${unknown ? '资料不足，结果待核实' :
      `${waiting ? '快评预览' : scan.size ? '已核实符合' : '符合筛选'} <b>${escapeHtml(data.filtered_count)}</b> 只`}</span>
    <button type="button" class="v2-btn sm" id="sc-refresh">刷新名单</button>
    <button type="button" class="v2-btn sm" id="scf-reset">全部重置</button>
  </div>
  ${chips ? `<div class="radar-chips" aria-label="生效中的条件">${chips}</div>` : ''}
  ${waiting ? `<div class="radar-progress">
    <span role="status" id="scan-progress"></span><progress id="scan-meter" max="${escapeHtml(scan.size)}" value="${escapeHtml(scan.checked)}"></progress>
    <button type="button" class="v2-btn sm" id="scan-toggle">暂停</button>
    <button type="button" class="v2-btn sm" data-stop-scan>取消深评</button></div>` : ''}
  ${details.length ? `<div class="radar-warning" role="status">${escapeHtml(details.join('，'))}。
    ${unavailable && !waiting ? `<button type="button" class="v2-btn sm" data-stop-scan>${screenerFilters.above_ma20?'取消均线条件，查看初筛':'看快评榜'}</button>` : ''}</div>` : ''}`;
  return {coverage, empty, active, unknown};
}

function driveScan(screen, seq, data) {
  const toggle=byId('scan-toggle'), meter=byId('scan-meter'), label=byId('scan-progress');
  let progress = data.scan;
  let running = false, pendingRequest = false;
  let completed = null;
  const current = () => seq === navGeneration && toggle.isConnected;
  const paint = message => {
    meter.value=progress.checked;
    label.textContent=`${message} · ${progress.checked} / ${progress.size} 只 · 下方快评仅供预览`;
    toggle.textContent=running ? '暂停' : '继续核查';
  };
  async function advance() {
    if (completed) return mountScreenerDom(screen,seq,completed);
    pausedScreenerId=null;
    running=true;
    paint('核查日 K');
    if (pendingRequest) return;
    pendingRequest=true;
    try {
      while (current() && running) {
        const qs=scanParams(data.scan_id);
        qs.set('advance',String(progress.checked));
        const next=await api('/api/v2/screener?'+qs);
        if (!current()) return;
        if (next.scan_expired) {
          running=false;
          paint('本次名单已过期，需从头核查');
          toggle.textContent='重新获取';
          toggle.onclick=()=>byId('sc-refresh').click();
          return;
        }
        progress=next.scan;
        if (!progress.pending) {
          const key=screenerCacheKey(screenerPool,currentMode,screenerRating,screenerQuery,screenerLimit,screenerSortBy,screenerSortDir,screenerFilters);
          writeCache(key,next);
          if (hasDirtyScreenForm(screen)) {
            completed=next;
            running=false;
            paint('核查完成，筛选修改尚未应用');
            toggle.textContent='放弃修改并看结果';
            return;
          }
          mountScreenerDom(screen,seq,next);
          return;
        }
        if (progress.paused) {
          running=false;
          paint('日 K 暂不可用，已暂停');
        } else paint(running?'核查日 K':'已暂停');
      }
    } catch (err) {
      if (current()) {
        running=false;
        paint(displayError(err));
      }
    } finally {
      pendingRequest=false;
    }
  }
  toggle.onclick=()=>{
    if (!running) return advance();
    pausedScreenerId=data.scan_id;
    running=false;
    paint('已暂停');
  };
  if (progress.paused) paint('日 K 暂不可用，已暂停');
  else if (pausedScreenerId===data.scan_id) paint('已暂停');
  else if (progress.size > 300 && !progress.checked) {
    paint('范围较大，可先缩小条件');
    toggle.textContent='开始核查';
  }
  else advance();
}

function fetchScreenerData(pool, mode, rating, q = '', limit = 120, sortBy = 'total_score', sortDir = 'desc', filters = null) {
  const f = filters || {};
  const key = screenerCacheKey(pool, mode, rating, q, limit, sortBy, sortDir, f);
  const qs = new URLSearchParams({pool, mode, rating, interactive:'1'});
  if (q) qs.set('q', q);
  if (limit !== 120) qs.set('limit', String(limit));
  if (sortBy !== 'total_score' || sortDir !== 'desc') {
    qs.set('sort_by', sortBy);
    qs.set('sort_dir', sortDir);
  }
  if (f.industry) qs.set('industry', String(f.industry));
  for (const numKey of ['min_score', 'min_roe', 'max_pe', 'min_mv', 'max_mv', 'min_turnover', 'min_vol_ratio']) {
    if (f[numKey] !== '' && f[numKey] !== null && f[numKey] !== undefined) {
      qs.set(numKey, String(f[numKey]));
    }
  }
  for (const boolKey of ['above_ma20', 'exclude_st', 'exclude_bse', 'exclude_event_risk', 'enrich_bars']) {
    if (f[boolKey]) qs.set(boolKey, '1');
  }
  const url = '/api/v2/screener?' + qs;
  return f.exclude_event_risk || f.enrich_bars || f.above_ma20 ? api(url) : fetchCached(key, url);
}

function countActiveScreenerFilters(f) {
  if (!f) return 0;
  let cnt = 0;
  if (f.industry) cnt += 1;
  for (const k of ['min_score', 'min_roe', 'max_pe', 'min_mv', 'max_mv', 'min_turnover', 'min_vol_ratio']) {
    if (f[k] !== '' && f[k] !== null && f[k] !== undefined) cnt += 1;
  }
  // enrich_bars 已有独立顶栏快捷开关且不过滤样本数，不计入筛选数，避免点击深评按钮时意外弹开筛选面板
  for (const bk of ['above_ma20', 'exclude_st', 'exclude_bse', 'exclude_event_risk']) {
    if (f[bk]) cnt += 1;
  }
  return cnt;
}

function mountScreenerDom(screen, seq, data) {
  cancelScreenerChunkRender();
  screen._watchShell = null;
  screenerPool = data.pool || screenerPool;
  // 选股行内一键计划/提醒优先沿用本次响应自带的会话与交易日（直达 #screener 或缓存失效时 cachedBootstrap 可能为空）。
  const screenerToday = data.trade_date || data.session?.today || cachedBootstrap?.overview?.session?.today || '';
  const screenerSession = data.session || cachedBootstrap?.overview?.session || {is_trading_hours: false};
  const screenerPositions = Array.isArray(cachedBootstrap?.account?.positions) ? cachedBootstrap.account.positions : [];
  const activeSortBy = data.sort_by || screenerSortBy;
  const activeSortDir = data.sort_dir || screenerSortDir;
  const activeFilterCnt = countActiveScreenerFilters(screenerFilters);
  const isAdvOpen = screenerFilterOpen === null ? activeFilterCnt > 0 : screenerFilterOpen;
  const sortBtnHtml = (key, label) => {
    const active = activeSortBy === key;
    const arrow = active ? (activeSortDir === 'asc' ? '▲' : '▼') : '⇅';
    return `<button type="button" class="th-sort-btn${active ? ' active' : ''}" data-sort-key="${key}" aria-pressed="${active ? 'true' : 'false'}">${label}<i class="th-sort-arrow" aria-hidden="true">${arrow}</i></button>`;
  };
  const c = data.counts;
  const ratingTabs = [
    {id: 'all', label: '全部', count: data.filtered_count},
    {id: 'strong_bull', label: '强势看多', count: c.strong_bull},
    {id: 'pullback_watch', label: '回踩关注', count: c.pullback_watch},
    {id: 'neutral', label: '中性观望', count: c.neutral},
    {id: 'avoid', label: '破位回避', count: c.avoid},
  ];

  const summary = radarSummary(data, ratingTabs);
  const sectors = Array.isArray(data.sectors) ? data.sectors.slice(0, 12) : [];
  const sectorBarHtml = sectors.length
    ? `
      <div class="screener-sector-bar">
        <span style="font-size:12px;color:var(--text-sub);font-weight:680">热门板块穿透：</span>
        ${sectors.map(sec => {
          const pid = 'sector:' + sec.board_code;
          const isAct = screenerPool === pid;
          return `<button type="button" class="sector-pill-btn${isAct ? ' active' : ''}" data-sector-pool="${escapeHtml(pid)}" title="${escapeHtml(sec.name)}"><span>${escapeHtml(formatIndustryDisplay(sec.name))}</span><b class="${signClass(sec.pct_change)}">${fmtPct(sec.pct_change, 1)}</b></button>`;
        }).join('')}
        ${screenerPool.startsWith('sector:') ? '<button type="button" class="v2-btn sm" id="sc-exit-sector">← 返回沪深300</button>' : ''}
      </div>
    `
    : '';

  const indOpts = ['<option value="">全部行业</option>'].concat(
    (Array.isArray(data.industries) ? data.industries : []).map(
      ind => `<option value="${escapeHtml(ind)}"${screenerFilters.industry === ind ? ' selected' : ''}>${escapeHtml(formatIndustryDisplay(ind))}</option>`
    )
  ).join('');

  const activePkMode = data.mode || currentMode;
  for (const [k, v] of Array.from(pkCompareMap.entries())) {
    if (v && v._pkMode && v._pkMode !== activePkMode) pkCompareMap.delete(k);
  }
  const rowMapByCode = new Map();
  const syncRowsState = rows => {
    rowMapByCode.clear();
    for (const r of rows) {
      rowMapByCode.set(r.code, r);
      if (!r.bar_scored && r.total_score != null && r.rating_label) {
        recordFastScore(activePkMode, r.code, r.total_score, r.rating_label);
      }
      if (pkCompareMap.has(r.code)) {
        pkCompareMap.set(r.code, {...r, _pkMode: activePkMode});
      }
    }
  };
  const initialRows = data.rows;
  if (screenerKbActiveCode && !initialRows.some(r => r.code === screenerKbActiveCode)) screenerKbActiveCode = '';
  syncRowsState(initialRows);
  const renderRow = (r, idx, expanded = false, kbActive = Boolean(screenerKbActiveCode) && r.code === screenerKbActiveCode) => {
    const d = r.dimensions;
    const lv = r.levels;
    const riskBadges = Array.isArray(r.event_risks) && r.event_risks.length
      ? r.event_risks.slice(0, 1).map(rk => `<span class="pill bear" style="margin-top:2px" title="${escapeHtml(r.event_risks.join('；'))}">⚠ ${escapeHtml(rk.slice(0, 14))}</span>`).join('')
      : '';
    const inPk = pkCompareMap.has(r.code);
    return `
      <tr class="gs-candidate${expanded ? ' expanded' : ''}${kbActive ? ' kb-active' : ''}"${kbActive ? ' data-kb-active="1"' : ''}>
        <td><b>${idx + 1}</b></td>
        <td>
          <a href="#watch?code=${encodeURIComponent(r.code)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(r.name)}</a>
          ${r.bar_scored
            ? '<span class="board-tag" title="已结合复权均线、MACD 与 RSI 重算">K线深评</span>'
            : '<span class="board-tag subtle" title="盘口快评仅按实时盘口与财报评估；点进个股页将结合 160 日 K 线重算深评，分数可能变化">盘口快评</span>'}
          ${r.setup_tag ? `<span class="gs-setup-tag" data-setup-tag="${escapeHtml(r.setup_tag)}">${escapeHtml(r.setup_tag)}</span>` : ''}
          ${(r.alpha_grade || r.alpha_percentile != null)
            ? `<span class="alpha-pill alpha-${escapeHtml(String(r.alpha_grade || 'b').toLowerCase())}">${r.alpha_grade ? `Alpha ${escapeHtml(r.alpha_grade)}` : ''}${formatAlphaRankTail(r)}</span>`
            : ''}
          <div style="font-size:11.5px;color:var(--text-sub)" title="${escapeHtml(r.industry)}">${escapeHtml(r.code)} · ${escapeHtml(formatIndustryDisplay(r.industry))}</div>
          ${riskBadges}
        </td>
        <td>
          <strong class="${signClass(r.pct_change)}">${fmtNum(r.price)}</strong>
          <div class="${signClass(r.pct_change)}" style="font-size:12px;font-weight:700">${fmtPct(r.pct_change)}</div>
        </td>
        <td>
          <div class="${signClass(r.chg_5d)}">5日 ${fmtPct(r.chg_5d, 1)}</div>
          <div class="${signClass(r.chg_60d)}" style="font-size:11.5px">60日 ${fmtPct(r.chg_60d, 1)}</div>
        </td>
        <td>
          <div>PE <b>${fmtNum(r.pe_dynamic, 1)}</b></div>
          <div style="font-size:11.5px;color:var(--text-sub)">ROE <b class="${signClass(r.roe)}">${r.roe !== null && r.roe !== undefined ? fmtNum(r.roe, 1) + '%' : '—'}</b></div>
        </td>
        <td>
          <div>换手 <b>${r.turnover_rate !== null && r.turnover_rate !== undefined ? fmtNum(r.turnover_rate, 1) + '%' : '—'}</b></div>
          <div style="font-size:11.5px;color:var(--text-sub)">市值 ${r.total_mv_yi ? fmtNum(r.total_mv_yi, 0) + '亿' : '—'}</div>
        </td>
        <td>
          <strong style="font-size:18px;color:var(--brand-c)">${escapeHtml(r.total_score)}</strong><span class="gs-phone-score"> 分</span>
          <div class="mini-dims" title="趋 ${d.trend} / 量 ${d.volume} / 动 ${d.momentum} / 基 ${d.fundamental}">
            <i><b style="width:${d.trend}%"></b></i>
            <i><b style="width:${d.volume}%"></b></i>
            <i><b style="width:${d.momentum}%"></b></i>
            <i><b style="width:${d.fundamental}%"></b></i>
          </div>
        </td>
        <td><span class="pill ${escapeHtml(r.rating_tone)}">${escapeHtml(r.rating_label)}</span></td>
        <td>
          <div><b>${fmtNum(lv.entry_low)}–${fmtNum(lv.entry_high)}</b></div>
          <div style="font-size:11.5px"><span class="up">压 ${fmtNum(lv.resistance_price)}</span> · <span class="down">损 ${fmtNum(lv.stop_loss_price)}</span></div>
        </td>
        <td class="gs-reason">
          <div class="gs-reason-body">
            <span>${escapeHtml(r.highlight)}</span>
            ${r.action_guide ? `<div class="gs-action-guide">${escapeHtml(r.action_guide)}</div>` : ''}
          </div>
          <button type="button" class="gs-expand" aria-expanded="${expanded}" aria-label="${expanded ? '收起' : '展开'}${escapeHtml(r.name)}的数据">${expanded ? '收起数据' : '更多数据'}</button>
        </td>
        <td>
          <div style="display:flex;gap:5px;flex-wrap:wrap">
            <a class="v2-btn sm" href="#watch?code=${encodeURIComponent(r.code)}">看K线</a>
            <button type="button" class="v2-btn sm${inPk ? ' primary' : ''}" data-pk-toggle="${escapeHtml(r.code)}" title="选 2 到 4 只股票并排对比">${inPk ? '✓对比中' : '⚖对比'}</button>
            <button type="button" class="v2-btn sm" data-watch-toggle="${escapeHtml(r.code)}" data-in="${r.in_watchlist ? '1' : '0'}">${r.in_watchlist ? '★已自选' : '☆自选'}</button>
          </div>
          <div class="gs-sc-actions">
            <button type="button" class="v2-btn sm" data-sc-plan="${escapeHtml(r.code)}" title="就地记下触发价与止损纪律，次日自动核验">+计划</button>
            <button type="button" class="v2-btn sm" data-sc-alert="${escapeHtml(r.code)}" title="一步设置到价与涨跌提醒">🔔提醒</button>
          </div>
        </td>
      </tr>
    `;
  };
  const firstBatchEnd = Math.min(
    initialRows.length,
    isCompactWatchViewport() ? SCREENER_FIRST_BATCH_MOBILE : SCREENER_FIRST_BATCH_DESKTOP,
  );
  const rowsHtml = firstBatchEnd > 0
    ? initialRows.slice(0, firstBatchEnd).map((row, i) => renderRow(row, i)).join('')
    : '';

  screen.innerHTML = `
    <div id="tonight-panel"></div>
    <section class="v2-card screener-head">
      <div class="screener-controls">
        <div class="seg-group" id="pool-switcher">
          ${data.pools.map(p => `<button type="button" data-pool="${escapeHtml(p.id)}" class="${p.id === screenerPool ? 'active' : ''}">${escapeHtml(p.label)}</button>`).join('')}
        </div>
        <div class="gs-pool-tools">
          <input type="search" id="screener-filter-q" value="${escapeHtml(screenerQuery)}" placeholder="池内搜索代码 / 简称 / 行业…" aria-label="池内筛选" style="min-height:32px;padding:4px 10px;border-radius:7px;border:1px solid var(--border-strong);background:var(--surface-2);color:var(--text);font-size:12.5px;min-width:190px">
          ${Guide.term('score')}
          <button type="button" class="v2-btn sm${screenerFilters.enrich_bars ? ' primary' : ''}" id="sc-quick-bars"
            ${screenerFilters.above_ma20 ? 'disabled title="移除均线条件后可单独切换深评"' : 'title="补充近 160 日走势，重新计算评分"'}>
            ${screenerFilters.above_ma20 ? '均线筛选含深评' : screenerFilters.enrich_bars ? '已开 K线深评' : '开启 K线深评'}
          </button>
          <span class="pill ${screenerFilters.enrich_bars || screenerFilters.above_ma20 ? 'bull' : 'neutral'}" style="font-size:11.5px" title="盘口快评用实时快照毫秒粗筛；开启 K线深评后补充 160 日 K 线，与今日简报和个股页评分 100% 一致">${screenerFilters.enrich_bars || screenerFilters.above_ma20 ? '口径：K线深评（与简报/个股一致）' : '口径：盘口快评（点左侧开启深评对齐简报分）'}</span>
          <span style="display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--text-sub)">Alpha分级 ${Guide.term('alpha')}</span>
          <button type="button" class="v2-btn sm${isAdvOpen || activeFilterCnt > 0 ? ' primary' : ''}" id="sc-toggle-adv">
            多因子筛选${activeFilterCnt > 0 ? ` (${activeFilterCnt})` : ''}
          </button>
          <a class="v2-btn sm" href="#brief">⚡ 3 分钟简报</a>
          <button type="button" class="v2-btn sm" id="sc-kb-help-btn" title="查看键盘快捷键速查">⌨ 快捷键</button>
          <span style="font-size:12px;color:var(--text-sub)"><b>${escapeHtml(data.mode_label)}</b></span>
        </div>
      </div>

      ${sectorBarHtml}

      <form id="sc-adv-form" class="screener-filter-panel" ${isAdvOpen ? '' : 'hidden'} autocomplete="off">
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12px">
          <span style="color:var(--text-sub);font-weight:680">一键策略预设：</span>
          <button type="button" class="copilot-quick-btn" data-sc-preset="quality">高ROE低估值 (ROE≥12 · PE≤30)</button>
          <button type="button" class="copilot-quick-btn" data-sc-preset="breakout">放量站上MA20 (量比≥1.2 · MA20+)</button>
          <button type="button" class="copilot-quick-btn" data-sc-preset="safe">剔除 ST 和 45 日内大额解禁</button>
          <button type="button" class="copilot-quick-btn" data-sc-preset="bars" ${screenerFilters.above_ma20 ? 'hidden' : ''}>切换 K 线深评</button>
        </div>
        <div class="screener-filter-grid">
          <label class="v2-field"><span>细分行业</span><select id="scf-ind">${indOpts}</select></label>
          <label class="v2-field"><span>最低评分 (≥)</span><input type="number" id="scf-score" min="0" max="100" step="1" value="${escapeHtml(screenerFilters.min_score)}" placeholder="如 65"></label>
          <label class="v2-field"><span>ROE % (≥)</span><input type="number" id="scf-roe" step="0.5" value="${escapeHtml(screenerFilters.min_roe)}" placeholder="如 12"></label>
          <label class="v2-field"><span>正动态PE (≤)</span><input type="number" id="scf-pe" min="1" step="1" value="${escapeHtml(screenerFilters.max_pe)}" placeholder="如 35"></label>
          <label class="v2-field"><span>市值区间(亿)</span>
            <div style="display:flex;gap:4px">
              <input type="number" id="scf-mv-min" min="0" step="10" value="${escapeHtml(screenerFilters.min_mv)}" placeholder="最低">
              <input type="number" id="scf-mv-max" min="0" step="10" value="${escapeHtml(screenerFilters.max_mv)}" placeholder="最高">
            </div>
          </label>
          <label class="v2-field"><span>换手%(≥) / 量比(≥)</span>
            <div style="display:flex;gap:4px">
              <input type="number" id="scf-tr-min" min="0" step="0.2" value="${escapeHtml(screenerFilters.min_turnover)}" placeholder="换手≥">
              <input type="number" id="scf-vr-min" min="0" step="0.1" value="${escapeHtml(screenerFilters.min_vol_ratio)}" placeholder="量比≥">
            </div>
          </label>
        </div>
        <div class="screener-check-row">
          <div class="screener-checks">
            <label><input type="checkbox" id="scf-ma20" ${screenerFilters.above_ma20 ? 'checked' : ''} style="width:auto;min-height:auto"> 站上 MA20 均线</label>
            <label><input type="checkbox" id="scf-st" ${screenerFilters.exclude_st ? 'checked' : ''} style="width:auto;min-height:auto"> 剔除 ST/*ST</label>
            <label><input type="checkbox" id="scf-bse" ${screenerFilters.exclude_bse ? 'checked' : ''} style="width:auto;min-height:auto"> 剔除北交所</label>
            <label><input type="checkbox" id="scf-risk" ${screenerFilters.exclude_event_risk ? 'checked' : ''} style="width:auto;min-height:auto"> 排雷（45 日内大额解禁，比例 ≥3% 或市值 ≥8 亿元）</label>
            <label><input type="checkbox" id="scf-bars" ${screenerFilters.enrich_bars ? 'checked' : ''} style="width:auto;min-height:auto"> 用近 160 日走势做 K线深评</label>
          </div>
          <div style="display:flex;gap:6px">
            <button type="submit" class="v2-btn sm primary">执行多因子筛选</button>
          </div>
        </div>
      </form>

      ${summary.coverage}
      ${renderRiskCoverage(data.risk_coverage)}
      <div class="rating-cards">
        ${ratingTabs.map(rt => `
          <button type="button" aria-pressed="${screenerRating === rt.id}" class="rating-filter-btn${screenerRating === rt.id ? ' active' : ''}" data-rating="${escapeHtml(rt.id)}" ${rt.count === 0 && rt.id !== "all" && rt.id !== screenerRating ? "disabled" : ""}>
            <span>${escapeHtml(rt.label)}</span>
            <strong>${summary.unknown ? '—' : escapeHtml(rt.count)}</strong>
          </button>
        `).join('')}
      </div>
    </section>

    <section class="v2-card gs-candidates">
      <div class="radar-results" aria-live="polite">
        <div>${summary.unknown ? '<b>筛选结果待核实</b>' : `<b>${data.scan.pending ? '快评预览' : escapeHtml(summary.active)} · ${escapeHtml(data.matched_count)} 只</b>
        <small>已显示 ${escapeHtml(data.rows.length)} 只${data.has_more ? '，还有 '+escapeHtml(data.matched_count-data.rows.length)+' 只' : ''}${data.pool_scope_note ? ` · ${escapeHtml(data.pool_scope_note)}` : ''}</small>`}</div>
        ${data.has_more ? `<button type="button" class="v2-btn sm primary" id="screener-show-all">展开全部 ${escapeHtml(data.matched_count)} 只</button>` : ''}
      </div>
      <div class="gs-mobile-sort">
        <b>排序</b>
        <select aria-label="候选排序"></select>
        <button class="v2-btn sm" type="button" aria-label="切换排序方向">${activeSortDir === 'asc' ? '升序 ↑' : '降序 ↓'}</button>
      </div>
      <div class="v2-table-wrap">
        <table class="v2-table">
          <thead>
            <tr>
              <th>#</th>
              <th>股票 / 行业</th>
              <th>${sortBtnHtml('price', '现价')}<span class="th-sort-sep">/</span>${sortBtnHtml('pct_change', '今日')}</th>
              <th>${sortBtnHtml('chg_5d', '5日')}<span class="th-sort-sep">/</span>${sortBtnHtml('chg_60d', '60日')}</th>
              <th>${sortBtnHtml('pe_dynamic', 'PE')}<span class="th-sort-sep">/</span>${sortBtnHtml('roe', 'ROE')}</th>
              <th>${sortBtnHtml('turnover_rate', '换手')}<span class="th-sort-sep">/</span>${sortBtnHtml('total_mv_yi', '市值')}</th>
              <th title="全池盘口快评或勾选「用近 160 日走势做 K线深评」获得完整均线/MACD/RSI评分">${sortBtnHtml('total_score', '量化分 (趋/量/动/基)')}</th>
              <th>分级</th>
              <th>关注区间 / 压损</th>
              <th>核心量化依据</th>
              <th>快捷操作</th>
            </tr>
          </thead>
          <tbody id="screener-tbody">
            ${rowsHtml || `<tr><td colspan="11" class="radar-empty">${escapeHtml(summary.empty)}
            <button type="button" class="v2-btn sm" id="sc-empty-action">${screenerRating !== 'all' ? '看全部分类' : '调整筛选'}</button></td></tr>`}
          </tbody>
        </table>
      </div>
    </section>
    <div class="pk-tray" id="sc-pk-tray" ${pkCompareMap.size ? '' : 'hidden'}>
      <div class="pk-chip-list" id="sc-pk-chips"></div>
      <div style="display:flex;gap:8px;align-items:center">
        <button type="button" class="v2-btn sm" id="sc-pk-clear">清空</button>
        <button type="button" class="v2-btn sm primary" id="sc-pk-open">⚖ 开始并排 PK</button>
      </div>
    </div>
  `;

  Tonight.mount(screen.querySelector('#tonight-panel'), seq);
  const paintPkTray = () => {
    const tray = byId('sc-pk-tray');
    const chipsBox = byId('sc-pk-chips');
    const openBtn = byId('sc-pk-open');
    if (!tray || !chipsBox) return;
    tray.hidden = pkCompareMap.size === 0;
    if (openBtn) {
      openBtn.disabled = pkCompareMap.size < 2;
      openBtn.textContent = pkCompareMap.size < 2 ? '再选一只对比' : `⚖ 开始并排 PK (${pkCompareMap.size}/4)`;
    }
    chipsBox.innerHTML = `<span style="font-size:12px;font-weight:700;color:var(--brand-c)">横向对比篮：</span>` + Array.from(pkCompareMap.values()).map(item => `
      <span class="pill neutral" style="display:inline-flex;align-items:center;gap:4px">
        <b>${escapeHtml(item.name)}</b>
        <button type="button" data-pk-rm="${escapeHtml(item.code)}" style="border:0;background:none;cursor:pointer;padding:0 2px;color:inherit">✕</button>
      </span>
    `).join('');
    for (const rb of chipsBox.querySelectorAll('[data-pk-rm]')) {
      rb.onclick = () => {
        const c = rb.dataset.pkRm;
        pkCompareMap.delete(c);
        const rowBtn = screen.querySelector(`[data-pk-toggle="${CSS.escape(c)}"]`);
        if (rowBtn) {
          rowBtn.classList.remove('primary');
          rowBtn.textContent = '⚖对比';
        }
        paintPkTray();
      };
    }
  };
  paintPkTray();

  const switchPool = nextPool => {
    selectPool(nextPool);
    window.history.replaceState(null, '', `#screener?pool=${encodeURIComponent(nextPool)}`);
    renderRoute(true);
  };

  for (const pb of screen.querySelectorAll('#pool-switcher button')) {
    pb.onclick = () => switchPool(pb.dataset.pool);
  }
  for (const sp of screen.querySelectorAll('[data-sector-pool]')) {
    sp.onclick = () => switchPool(sp.dataset.sectorPool);
  }
  const exitSecBtn = byId('sc-exit-sector');
  if (exitSecBtn) exitSecBtn.onclick = () => switchPool('hs300');

  const quickBarsBtn = byId('sc-quick-bars');
  if (quickBarsBtn) {
    quickBarsBtn.onclick = () => {
      screenerFilters = {...screenerFilters, enrich_bars: !screenerFilters.enrich_bars};
      screenerLimit = 120;
      renderRoute(true);
    };
  }

  byId('sc-toggle-adv').onclick = () => {
    const panel = byId('sc-adv-form');
    const nextOpen = panel ? panel.hidden : !Boolean(screenerFilterOpen);
    screenerFilterOpen = nextOpen;
    if (panel) panel.hidden = !nextOpen;
    byId('sc-toggle-adv')?.classList.toggle('primary', nextOpen || activeFilterCnt > 0);
  };
  const kbHelpBtn = byId('sc-kb-help-btn');
  if (kbHelpBtn) {
    kbHelpBtn.onclick = () => {
      kbHelpBtn.focus({preventScroll:true});
      openKbHelpModal();
    };
  }

  for (const prBtn of screen.querySelectorAll('[data-sc-preset]')) {
    prBtn.onclick = () => {
      const p = prBtn.dataset.scPreset;
      if (p !== 'bars') screenerRating = 'all';
      const {exclude_event_risk,exclude_bse} = screenerFilters;
      if (p === 'quality') {
        screenerFilters = {...defaultScreenerFilters(), min_roe: '12', max_pe: '30', exclude_st: true, exclude_bse, exclude_event_risk};
      } else if (p === 'breakout') {
        screenerFilters = {...defaultScreenerFilters(), min_vol_ratio: '1.2', above_ma20: true, exclude_st: true, exclude_bse, exclude_event_risk};
      } else if (p === 'safe') {
        screenerFilters = {...defaultScreenerFilters(), exclude_st: true, exclude_bse, exclude_event_risk: true};
      } else if (p === 'bars') {
        screenerFilters = {...screenerFilters, enrich_bars: !screenerFilters.enrich_bars};
      }
      Guide.advanceFilter(1);
      screenerFilterOpen = true;
      screenerLimit = 120;
      renderRoute(true);
    };
  }

  const ma20 = byId('scf-ma20'), bars = byId('scf-bars');
  let separateBars = screenerFilters.enrich_bars;
  const syncDeepOption = () => {
    bars.disabled = ma20.checked;
    bars.checked = ma20.checked || separateBars;
  };
  bars.onchange = () => { separateBars = bars.checked; };
  ma20.onchange = syncDeepOption;
  syncDeepOption();
  byId('sc-adv-form').onsubmit = ev => {
    ev.preventDefault();
    screenerFilters = {
      industry: byId('scf-ind').value,
      min_score: byId('scf-score').value.trim(),
      min_roe: byId('scf-roe').value.trim(),
      max_pe: byId('scf-pe').value.trim(),
      min_mv: byId('scf-mv-min').value.trim(),
      max_mv: byId('scf-mv-max').value.trim(),
      min_turnover: byId('scf-tr-min').value.trim(),
      min_vol_ratio: byId('scf-vr-min').value.trim(),
      above_ma20: Boolean(byId('scf-ma20').checked),
      exclude_st: Boolean(byId('scf-st').checked),
      exclude_bse: Boolean(byId('scf-bse').checked),
      exclude_event_risk: Boolean(byId('scf-risk').checked),
      enrich_bars: separateBars,
    };
    screenerLimit = 120;
    renderRoute(true);
  };

  const showPage = () => renderRoute(false, {scanId:data.scan_id});
  const apply = () => {
    screenerLimit=120;
    renderRoute(true,{newScan:true});
  };
  byId('sc-refresh').onclick=apply;
  byId('scf-reset').onclick=()=>{
    resetScreener();
    if (screenerPool.startsWith('sector:')) {
      selectPool('hs300');
      window.history.replaceState(null, '', '#screener?pool=hs300');
    }
    apply();
  };
  for (const b of screen.querySelectorAll('[data-stop-scan]')) b.onclick=()=>{
    screenerFilters.above_ma20=false;
    screenerFilters.enrich_bars=false;
    apply();
  };
  for (const b of screen.querySelectorAll('[data-remove-filter]')) b.onclick=()=>{
    const key=b.dataset.removeFilter;
    if (key==='sector') return switchPool('hs300');
    if (key==='rating') return byId('screen').querySelector('[data-rating=all]').click();
    if (key==='q') screenerQuery='';
    else screenerFilters[key]=defaultScreenerFilters()[key];
    apply();
  };
  const emptyBtn=byId('sc-empty-action');
  if (emptyBtn) emptyBtn.onclick=()=>{
    if (screenerRating!=='all') return screen.querySelector('[data-rating=all]').click();
    if (byId('sc-adv-form').hidden) byId('sc-toggle-adv').click();
    byId('sc-adv-form').scrollIntoView({block:'center'});
  };
  if (data.scan.pending) driveScan(screen,seq,data);
  screen.querySelector('.gs-candidates').addEventListener('click',ev=>{
    const row=ev.target.closest('tr.gs-candidate');
    if (row && ev.target.closest('a[href^="#watch"]')) {
      screenerReturn={code:row.querySelector('[data-pk-toggle]').dataset.pkToggle, top:row.getBoundingClientRect().top,
        expanded:row.classList.contains('expanded'), token:data.scan_id, pool:screenerPool, mode:currentMode,
      };
    }
  });

  for (const rb of screen.querySelectorAll('[data-rating]')) {
    rb.onclick = () => {
      Guide.advanceFilter(2);
      screenerRating = rb.dataset.rating;
      screenerLimit = 120;
      showPage();
    };
  }
  const sqInput = byId('screener-filter-q');
  if (sqInput) {
    if (restoreScreenerFocus) {
      restoreScreenerFocus = false;
      sqInput.focus();
      const len = sqInput.value.length;
      if (sqInput.setSelectionRange) sqInput.setSelectionRange(len, len);
    }
    sqInput.addEventListener('input', () => {
      clearTimeout(screenerSearchTimer);
      screenerSearchTimer = setTimeout(() => {
        screenerQuery = sqInput.value.trim();
        screenerLimit = screenerQuery ? 500 : 120;
        restoreScreenerFocus = true;
        renderRoute(false);
      }, 220);
    });
    sqInput.addEventListener('keydown', ev => {
      if (ev.isComposing || ev.keyCode === 229) return;
      if (ev.key === 'Enter') {
        ev.preventDefault();
        clearTimeout(screenerSearchTimer);
        screenerQuery = sqInput.value.trim();
        screenerLimit = screenerQuery ? 500 : 120;
        restoreScreenerFocus = true;
        renderRoute(false);
      }
    });
  }
  const showAllBtn = byId('screener-show-all');
  if (showAllBtn) {
    showAllBtn.onclick = () => {
      screenerLimit = data.matched_count;
      showPage();
    };
  }
  for (const sb of screen.querySelectorAll('[data-sort-key]')) {
    sb.onclick = () => {
      const nextKey = sb.dataset.sortKey;
      if (screenerSortBy === nextKey) {
        screenerSortDir = screenerSortDir === 'desc' ? 'asc' : 'desc';
      } else {
        screenerSortBy = nextKey;
        screenerSortDir = 'desc';
      }
      showPage();
    };
  }
  const sortSelect = screen.querySelector('.gs-mobile-sort select');
  const sortButtons = [...screen.querySelectorAll('[data-sort-key]')];
  for (const b of sortButtons) {
    const key = b.dataset.sortKey;
    const label = key === 'total_score' ? '量化评分' : b.firstChild.textContent;
    sortSelect.add(new Option(label, key, false, activeSortBy === key));
  }
  const sortSelected = () => sortButtons.find(b => b.dataset.sortKey === sortSelect.value)?.click();
  sortSelect.onchange = sortSelected;
  screen.querySelector('.gs-mobile-sort button').onclick = sortSelected;
  const scTbody = byId('screener-tbody');
  if (scTbody) {
    scTbody.addEventListener('click', async ev => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (target?.closest('.gs-expand')) {
        const button = target.closest('.gs-expand'), row = button.closest('tr');
        const open = row.classList.toggle('expanded');
        button.setAttribute('aria-expanded',String(open));
        button.textContent = open ? '收起数据' : '更多数据';
        button.setAttribute('aria-label', (open ? '收起' : '展开')+row.querySelector('a').textContent+'的数据');
        return;
      }
      if (!target) return;
      const planBtn = target.closest('[data-sc-plan]');
      if (planBtn && scTbody.contains(planBtn)) {
        const item = rowMapByCode.get(planBtn.dataset.scPlan);
        if (!item) return;
        const detailObj = {
          code: item.code,
          name: item.name,
          price: item.price,
          pct_change: item.pct_change,
          trade_date: item.trade_date || data.trade_date || screenerToday,
          quote_at: item.quote_at || '',
          rationale: item.rationale || item.action_guide || item.highlight || '',
        };
        const posObj = screenerPositions.find(p => p.code === item.code) || null;
        const minLot = isStarCode(item.code) ? 200 : 100;
        planBtn.focus({preventScroll:true});
        openQuickPlanModal(detailObj, {levels: item.levels || {}}, posObj, minLot);
        return;
      }
      const alertBtn = target.closest('[data-sc-alert]');
      if (alertBtn && scTbody.contains(alertBtn)) {
        const item = rowMapByCode.get(alertBtn.dataset.scAlert);
        if (!item) return;
        const detailObj = {
          code: item.code,
          name: item.name,
          price: item.price,
          pct_change: item.pct_change,
          trade_date: item.trade_date || data.trade_date || screenerToday,
          quote_at: item.quote_at || '',
          rationale: item.rationale || item.action_guide || item.highlight || '',
        };
        const existing = (Array.isArray(cachedPriceAlerts) ? cachedPriceAlerts : []).filter(a => a.code === item.code);
        alertBtn.focus({preventScroll:true});
        openPriceAlertModal(detailObj, {levels: item.levels || {}}, screenerSession, existing, nextAlerts => {
          const rowObj = rowMapByCode.get(item.code);
          if (rowObj) rowObj.price_alerts = nextAlerts;
        });
        return;
      }
      const pkb = target.closest('[data-pk-toggle]');
      if (pkb && scTbody.contains(pkb)) {
        const c = pkb.dataset.pkToggle;
        if (pkCompareMap.has(c)) {
          pkCompareMap.delete(c);
          pkb.classList.remove('primary');
          pkb.textContent = '⚖对比';
        } else {
          if (pkCompareMap.size >= 4) {
            showToast('最多同时并排对比 4 只股票，请先移除一只');
            return;
          }
          const item = rowMapByCode.get(c);
          if (item) {
            pkCompareMap.set(c, {...item, _pkMode: activePkMode});
            pkb.classList.add('primary');
            pkb.textContent = '✓对比中';
          }
        }
        paintPkTray();
        return;
      }
      const wb = target.closest('[data-watch-toggle]');
      if (wb && scTbody.contains(wb)) {
        if (wb.disabled) return;
        wb.disabled = true;
        const code = wb.dataset.watchToggle;
        const inW = wb.dataset.in === '1';
        try {
          if (inW) {
            await api('/api/v2/watchlist?' + new URLSearchParams({code}), 'DELETE');
            if (seq !== navGeneration) return;
            wb.dataset.in = '0';
            wb.textContent = '☆自选';
            const rowObj = rowMapByCode.get(code);
            if (rowObj) rowObj.in_watchlist = false;
            if (pkCompareMap.has(code)) pkCompareMap.set(code, {...pkCompareMap.get(code), in_watchlist: false});
            showToast('已移出自选');
          } else {
            await api('/api/v2/watchlist', 'POST', {code});
            if (seq !== navGeneration) return;
            wb.dataset.in = '1';
            wb.textContent = '★已自选';
            const rowObj = rowMapByCode.get(code);
            if (rowObj) rowObj.in_watchlist = true;
            if (pkCompareMap.has(code)) pkCompareMap.set(code, {...pkCompareMap.get(code), in_watchlist: true});
            Onboarding.done('pick');
            showToast('已加入自选');
          }
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
        } finally {
          if (wb.isConnected) wb.disabled = false;
        }
      }
    });
  }
  const pkOpenBtn = byId('sc-pk-open');
  if (pkOpenBtn) pkOpenBtn.onclick = openPkCompareModal;
  const pkClearBtn = byId('sc-pk-clear');
  if (pkClearBtn) {
    pkClearBtn.onclick = () => {
      pkCompareMap.clear();
      for (const pkb of screen.querySelectorAll('[data-pk-toggle]')) {
        pkb.classList.remove('primary');
        pkb.textContent = '⚖对比';
      }
      paintPkTray();
    };
  }

  appendScreenerRows(scTbody, seq, initialRows, firstBatchEnd, renderRow);
  if (screenerReturn && lastRenderedRoute==='screener') {
    const saved=screenerReturn;
    screenerReturn=null;
    const restore=()=>{
      if (!scTbody.isConnected || seq!==navGeneration) return;
      // 行刚插入时，下方可能还没有足够的滚动空间。等分帧补榜完成再定位。
      if (screenerFrame!==null) return requestAnimationFrame(restore);
      const row=scTbody.querySelector('[data-pk-toggle="'+CSS.escape(saved.code)+'"]')?.closest('tr');
      if (!row) return;
      if (saved.expanded) row.querySelector('.gs-expand')?.click();
      row.querySelector('a')?.focus({preventScroll:true});
      window.scrollBy(0,row.getBoundingClientRect().top-saved.top);
    };
    requestAnimationFrame(restore);
  }

  // 排名、统计和筛选条件稳定时复用已有行，保留手机端展开状态、对比选择并安全衔接未完成分帧。
  return fresh => {
    if (seq !== navGeneration || !scTbody?.isConnected || scTbody.querySelector('[data-watch-toggle]:disabled')) return;
    cancelScreenerChunkRender();
    const prevRows = data.rows;
    const nextRows = fresh.rows;
    const domRows = Array.from(scTbody.rows);
    const mountedCandidates = domRows.filter(tr => tr.classList.contains('gs-candidate'));
    const sameOrder = prevRows.length === nextRows.length
      && nextRows.length > 0
      && mountedCandidates.length > 0
      && mountedCandidates.length === domRows.length
      && mountedCandidates.length <= nextRows.length
      && prevRows.every((r, i) => r.code === nextRows[i].code);
    if (
      !sameOrder
      || screenerRenderSignature({...data, rows: []}, currentUser) !== screenerRenderSignature({...fresh, rows: []}, currentUser)
    ) {
      mountScreenerDom(screen, seq, fresh);
      return;
    }
    syncRowsState(nextRows);
    for (let i = 0; i < mountedCandidates.length; i++) {
      const row = nextRows[i];
      if (JSON.stringify(withoutFetchTime(row)) !== JSON.stringify(withoutFetchTime(prevRows[i]))) {
        const keepKb = mountedCandidates[i].classList.contains('kb-active')
          || (Boolean(screenerKbActiveCode) && row.code === screenerKbActiveCode);
        mountedCandidates[i].outerHTML = renderRow(row, i, mountedCandidates[i].classList.contains('expanded'), keepKb);
      }
    }
    data = fresh;
    paintPkTray();
    appendScreenerRows(scTbody, seq, nextRows, mountedCandidates.length, renderRow);
  };
}

/* ==================== 页面 3：每日复盘（盘后三步闭环） ==================== */
function fetchReviewData(mode, reqDate = '') {
  const cleanDate = (reqDate || '').trim();
  const key = reviewCacheKey(mode, cleanDate);
  const q = new URLSearchParams({mode});
  if (cleanDate) q.set('date', cleanDate);
  const url = '/api/v2/review?' + q;
  return fetchCached(key, url);
}

// 同一张卖单可在多个批次下打开。只在本页保留来路，原单深链仍可单独分享。
let reviewOrderOrigin = null;
function bindReviewOrderLinks(screen, day) {
  const origin = reviewOrderOrigin;
  reviewOrderOrigin = null;
  for (const ledger of screen.querySelectorAll('details[data-ledger-snapshot-id], details[data-ledger-independent]')) {
    const snapshot = ledger.dataset.ledgerSnapshotId;
    const links = ledger.querySelectorAll('a[data-locate-order]');
    for (const link of links) {
      link.onclick = event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        reviewOrderOrigin = {day, mode: currentMode, snapshot, hash: link.hash};
      };
    }
    if (!origin || origin.day !== day || origin.mode !== currentMode || origin.snapshot !== snapshot) continue;
    const target = [...links].find(link => link.hash === origin.hash);
    if (!target) continue;
    const archive = ledger.closest?.('#review-evidence');
    if (archive) archive.open = true;
    ledger.open = true;
    target.focus({preventScroll: true});
    target.scrollIntoView({block: 'center'});
  }
}

function mountReviewDom(screen, seq, rev, params) {
  const evidenceKey = currentMode + '/' + rev.trade_date;
  const previous = byId('review-evidence');
  const keepOpen = previous?.open && previous.dataset.key === evidenceKey;
  const requestedPlanCode = params.get('plan_code') || '';
  const presetPlanCode = requestedPlanCode || (rev.checkup[0] ? rev.checkup[0].code : 'sh.688256');
  const matchedCheckup = rev.checkup.find(c => c.code === presetPlanCode) || null;
  const presetTrigVal = (requestedPlanCode && matchedCheckup && matchedCheckup.levels.support_price)
    ? Number(matchedCheckup.levels.support_price).toFixed(2)
    : '';
  const presetStopVal = (requestedPlanCode && matchedCheckup && matchedCheckup.levels.stop_loss_price)
    ? Number(matchedCheckup.levels.stop_loss_price).toFixed(2)
    : '';

  const unavailableCount = rev.checkup.filter(row => row.unavailable).length;
  const quickCount = rev.checkup.filter(row => !row.unavailable && row.bar_scored === false).length;
  const checkupRows = rev.checkup.map(item => item.unavailable ? `
    <tr>
      <td><a href="#watch?code=${encodeURIComponent(item.code)}">${escapeHtml(item.name)}</a> ${escapeHtml(item.code)}</td>
      <td colspan="6">${escapeHtml(item.unavailable)} · 暂不评分</td>
    </tr>` : `
    <tr>
      <td>
        <a href="#watch?code=${encodeURIComponent(item.code)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(item.name)}</a>
        <div style="font-size:11.5px;color:var(--text-sub)">${escapeHtml(item.code)}</div>
      </td>
      <td>
        <strong class="${signClass(item.pct_change)}">${fmtNum(item.price)}</strong>
        <div class="${signClass(item.pct_change)}" style="font-size:12px;font-weight:700">${fmtPct(item.pct_change)}</div>
      </td>
      <td><span class="pill ${escapeHtml(item.rating_tone)}">${item.bar_scored === false ? '快评 ' : ''}${escapeHtml(item.total_score)}分 · ${escapeHtml(item.rating_label)}</span></td>
      <td>
        <div style="display:flex;gap:4px;flex-wrap:wrap">
          ${item.tags.map(t => `<span class="pill ${escapeHtml(t.tone)}">${escapeHtml(t.label)}</span>`).join('')}
        </div>
      </td>
      <td>
        <span>支撑 <b>${fmtNum(item.levels.support_price)}</b></span> ·
        <span class="up">压力 <b>${fmtNum(item.levels.resistance_price)}</b></span> ·
        <span class="down">止损 <b>${fmtNum(item.levels.stop_loss_price)}</b></span>
      </td>
      <td style="max-width:290px;font-size:12.5px;color:var(--text-sub)">${escapeHtml(item.action_note)}</td>
      <td>
        <div style="display:flex;gap:6px">
          <a class="v2-btn sm" href="#watch?code=${encodeURIComponent(item.code)}">看K线</a>
          <button type="button" class="v2-btn sm" data-fill-plan="${escapeHtml(item.code)}" data-sup="${escapeHtml(item.levels.support_price ?? '')}" data-res="${escapeHtml(item.levels.resistance_price ?? '')}" data-stop="${escapeHtml(item.levels.stop_loss_price ?? '')}">填入计划</button>
        </div>
      </td>
    </tr>
  `).join('');

  const planRows = rev.plans.map(p => {
    const {checks, adjustments, version, original} = p.verification;
    const lastCheck = checks.at(-1);
    const planPrices = entry => `触发 ${fmtNum(entry.trigger_price)} · 止损 ${fmtNum(entry.stop_price)}`;
    const outTone = p.outcome_status === 'triggered' ? 'bull'
      : p.outcome_status === 'stopped' ? 'bear'
      : p.outcome_status === 'untriggered' ? 'neutral' : 'watch';
    return `
      <tr tabindex="-1" data-plan-row="${escapeHtml(p.id)}">
        <td><b>${escapeHtml(p.target_date)}</b></td>
        <td>
          <a href="#watch?code=${encodeURIComponent(p.code)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(p.name)}</a>
          <div style="font-size:11.5px;color:var(--text-sub)">${escapeHtml(p.code)} · 现价 ${fmtNum(p.current_price)}</div>
        </td>
        <td><span class="pill ${p.order_side === 'buy' ? 'bull' : p.order_side === 'sell' ? 'bear' : 'neutral'}">${escapeHtml(p.direction_label)}</span></td>
        <td>
          <div>触发 <b>${fmtNum(p.trigger_price)}</b></div>
          <div class="down" style="font-size:11.5px">止损 ${fmtNum(p.stop_price)}</div>
          ${p.quantity !== null && p.quantity !== undefined && Number(p.quantity) > 0 ? `<div style="font-size:11.5px;color:var(--text-sub)" data-plan-qty="${escapeHtml(p.quantity)}">计划 <b>${escapeHtml(p.quantity)}</b> 股</div>` : ''}
          ${ActionCenter.planRule(p, rev.is_historical_view)}
        </td>
        <td style="max-width:240px;font-size:12px">${escapeHtml(p.rationale)}</td>
        <td style="min-width:245px;max-width:290px;line-height:1.5">
          <span class="pill ${outTone}">${escapeHtml(p.outcome_label)}</span>
          ${lastCheck?.retrospective ? `<div>事后核实 · ${escapeHtml(lastCheck.checked_at)}</div>` : ''}
          ${p.outcome_note ? `<div style="font-size:12px;color:var(--text-sub);margin-top:2px">${escapeHtml(p.outcome_note)}</div>` : ''}
          ${adjustments.length ? `<details><summary>除权换算记录</summary>
            原基准 ${escapeHtml(original.price_basis_date)} · ${planPrices(original)}
            ${adjustments.map(a => `<div>${escapeHtml(a.ex_date)} · ${planPrices(a)}<br>
              每 10 股送转 ${a.bonus_per_10} 股，派 ${a.cash_per_10} 元<br>获知于 ${escapeHtml(a.seen_at)}</div>`).join('')}
          </details>` : ''}
          ${checks.length ? `<details><summary>核验历史（${checks.length} 次）</summary>
            <small>计划版本 ${version} · 原基准 ${escapeHtml(original.price_basis_date)} · ${planPrices(original)}</small>
            ${checks.map(c => `<div style="margin-top:6px">
              <b>${escapeHtml(c.checked_at)}${c.retrospective ? ' · 事后核实' : ''}</b>
              ${c.status === 'pending' ? '' : `<div>${planPrices(c)}</div>`}
              <div>${escapeHtml(c.note)}</div>
            </div>`).join('')}
          </details>` : ''}
        </td>
        <td>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${p.has_active_conditional
              ? `<a href="#trade?tab=manual" class="board-tag" style="text-decoration:none;color:var(--brand-c)">已关联条件单</a>`
              : (p.linked_order_id
                ? `<a href="#trade?tab=manual" class="board-tag" style="text-decoration:none;color:var(--brand-c)">已转挂单 #${p.linked_order_id}</a>`
                : (p.order_side ? `<button type="button" class="v2-btn sm primary" data-plan-order="${p.id}" title="现在立即提交挂单并冻结资金/可卖股数">立即挂单</button>${((p.direction === 'buy_breakout' && p.trigger_price !== null) || (p.direction === 'buy_dip' && p.stop_price !== null) || (p.order_side === 'sell' && (p.trigger_price !== null || p.stop_price !== null))) ? `<button type="button" class="v2-btn sm" data-plan-oco="${p.id}" title="${p.direction === 'buy_breakout' ? '不提前冻钱，股价涨破触发价才自动买入并联动止损' : (p.direction === 'buy_dip' ? '提交限价低吸买单，并在成交后自动挂载破位止损单' : '挂载双边自动止盈止损 OCO 监控单，不提前冻结可卖额度')}">智能盯盘/止损</button>` : `<button type="button" class="v2-btn sm" disabled data-static-disabled="1" title="${p.direction === 'buy_breakout' ? '突破追入转盯盘单需先填写突破触发价' : (p.direction === 'buy_dip' ? '回踩低吸转联动止损单需先填写止损价' : '转智能盯盘单需先填写目标触发价或止损价')}">智能盯盘/止损</button>`}` : ''))}
            <button type="button" class="v2-btn sm" data-plan-del="${p.id}">删除</button>
          </div>
        </td>
      </tr>
    `;
  }).join('');

  const isHistView = Boolean(rev.is_historical_view);
  const cc = rev.closing_candidates;
  const sc = rev.maturity_scorecard || {total_snapshots: 0, cutoff_date: rev.trade_date, horizons: [], execution_split: {followed_count: 0, verdict: '', samples: []}};
  const ccItems = Array.isArray(cc.items) ? cc.items : [];
  const filledCandidates = new Set(sc.execution_split.samples.map(sample => sample.snapshot_id));
  const ccNew = Array.isArray(cc.newly_entered) ? cc.newly_entered : [];
  const ccDrop = Array.isArray(cc.dropped_out) ? cc.dropped_out : [];
  const candidateDay = cc.snapshot_date || cc.run_date;
  const priorClose = candidateDay && candidateDay !== rev.trade_date;
  const hasCandidateRows = Boolean(ccItems.length && (cc.exact_date_found || priorClose));

  const newListHtml = !hasCandidateRows
    ? `<div style="color:var(--text-sub)">${escapeHtml(cc.empty_reason || '该日期暂无收盘候选记录，不做跨期新进对比')}</div>`
    : (ccNew.length
      ? ccNew.map(it => `<div><a href="#watch?code=${encodeURIComponent(it.code)}" style="font-weight:700;text-decoration:none;color:var(--text)">#${it.rank} ${escapeHtml(it.name)}</a> <span class="pill bull">${fmtNum(it.total_score, 1)}分</span> · <span style="color:var(--text-sub)">${escapeHtml(it.entry_reason || it.rating_label)}</span></div>`).join('')
      : `<div style="color:var(--text-sub)">${cc.previous_snapshot_date ? '本期前排名单与上期一致，无新晋标的' : '首期候选基线建立后，下一交易日起自动对比新入选标的'}</div>`);

  const dropListHtml = !hasCandidateRows
    ? `<div style="color:var(--text-sub)">当期无有效候选名单，不生成掉出解释</div>`
    : (ccDrop.length
      ? ccDrop.map(it => `<div><a href="#watch?code=${encodeURIComponent(it.code)}" style="font-weight:700;text-decoration:none;color:var(--text)">${escapeHtml(it.name)}</a> <small class="flat">(上期 #${it.prev_rank} · ${fmtNum(it.prev_score, 1)}分)</small> → <span class="down">${escapeHtml(it.drop_reason)}</span></div>`).join('')
      : `<div style="color:var(--text-sub)">${cc.previous_snapshot_date ? '上期候选均保持在前排，无掉出标的' : '待积累两期收盘快照后自动诊断掉出原因'}</div>`);

  const candRowsHtml = ccItems.map(it => {
    const pDec = priceDigitsForCode(it.code);
    const provCls = it.provenance === 'live_frozen' ? 'bull' : 'watch';
    const affBadge = it.affordable
      ? `<span class="pill bull" title="按当时可用资金与 ${it.min_lot} 股起买规则可买">一手 ${fmtMoney(it.min_lot_cost)} 可买</span>`
      : `<span class="pill watch" title="1 手需 ${fmtMoney(it.min_lot_cost)}，超过当时可用预算或涨停受限">一手 ${fmtMoney(it.min_lot_cost)} 受限</span>`;
    const followPrice = it.entry_high || it.signal_close || '';
    const followHref = `#trade?tab=manual&code=${encodeURIComponent(it.code)}&side=buy&snapshot_id=${encodeURIComponent(it.id)}&snap_date=${encodeURIComponent(it.snapshot_date)}${followPrice ? '&price=' + encodeURIComponent(followPrice) : ''}`;
    return `
      <tr>
        <td><b>#${it.rank}</b></td>
        <td>
          <a href="#watch?code=${encodeURIComponent(it.code)}&date=${encodeURIComponent(it.snapshot_date)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(it.name)}</a>
          <div style="font-size:11px;color:var(--text-sub)">${escapeHtml(it.code)} · <span class="pill ${provCls}">${escapeHtml(it.provenance_label)}</span></div>
          ${filledCandidates.has(it.id) ? '<span class="board-tag">跟单已成交</span>' : ''}
        </td>
        <td>
          <span class="pill ${escapeHtml(it.rating_tone)}">${fmtNum(it.total_score, 1)}分 · ${escapeHtml(it.rating_label)}</span>
          <div style="font-size:11px;color:var(--text-sub);margin-top:2px">原始收盘 ${fmtNum(it.signal_close, pDec)}</div>
        </td>
        <td style="max-width:250px;font-size:11.8px">
          <div>${escapeHtml(it.entry_reason || '量价多头排列')}</div>
          <div class="down" style="font-size:11px">失效：${escapeHtml(it.invalidation_rule)}</div>
        </td>
        <td>${affBadge}</td>
        <td>
          <div class="stance-btn-group" role="group" aria-label="复盘态度标记">
            <button type="button" class="v2-btn sm${it.stance === 'watch' ? ' active-stance' : ''}" data-cand-stance="watch" data-snap-date="${escapeHtml(it.snapshot_date)}" data-cand-code="${escapeHtml(it.code)}">关注</button>
            <button type="button" class="v2-btn sm${it.stance === 'skip' ? ' active-stance' : ''}" data-cand-stance="skip" data-snap-date="${escapeHtml(it.snapshot_date)}" data-cand-code="${escapeHtml(it.code)}">放弃</button>
            <button type="button" class="v2-btn sm${it.stance === 'simulate' ? ' active-stance' : ''}" data-cand-stance="simulate" data-snap-date="${escapeHtml(it.snapshot_date)}" data-cand-code="${escapeHtml(it.code)}">标记跟进</button>
            <a class="v2-btn sm primary" href="${followHref}" data-cand-follow-link="${it.id}">模拟跟单</a>
            <button type="button" class="v2-btn sm" data-fill-plan="${escapeHtml(it.code)}" data-snap-id="${it.id}" data-snap-date="${escapeHtml(it.snapshot_date)}" data-sup="${followPrice}" data-res="${escapeHtml(it.target_price || it.resistance_price || followPrice)}" data-stop="${it.stop_loss_price || ''}">填入计划</button>
          </div>
        </td>
      </tr>
    `;
  }).join('');

  const horizonTilesHtml = (sc.horizons || []).map(h => {
    const settledCnt = Number(h.settled_count ?? h.matured_count ?? 0);
    const unmatCnt = Number(h.unmatured_count ?? h.pending_count ?? 0);
    const missCnt = Number(h.missing_quote_count ?? 0);
    const calUncCnt = Number(h.calendar_unconfirmed_count ?? 0);
    const hasMat = settledCnt > 0;
    const hasBench = hasMat && h.avg_benchmark_return_pct !== null && h.avg_benchmark_return_pct !== undefined;
    const lfSt = h.live_frozen_stats || {};
    const bfSt = h.backfill_stats || {};
    const lfTxt = `当晚存档已结算 ${lfSt.settled_count ?? h.live_frozen_matured ?? '待核对'}/${lfSt.total_count ?? sc.live_frozen_snapshots ?? '待核对'} 笔${lfSt.avg_signal_return_pct !== null && lfSt.avg_signal_return_pct !== undefined ? ' (' + fmtPct(lfSt.avg_signal_return_pct) + ')' : ''}`;
    const bfTxt = `事后补算已结算 ${bfSt.settled_count ?? h.backfill_matured ?? '待核对'}/${bfSt.total_count ?? sc.backfill_snapshots ?? '待核对'} 笔${bfSt.avg_signal_return_pct !== null && bfSt.avg_signal_return_pct !== undefined ? ' (' + fmtPct(bfSt.avg_signal_return_pct) + ')' : ''}`;
    return `
      <div class="scorecard-tile">
        <div class="scorecard-tile-head">
          <span>${h.horizon_days} 交易日到期检验</span>
          <span class="board-tag">已结算 ${settledCnt} · 未到期 ${unmatCnt}${missCnt > 0 ? ` · 缺行情 ${missCnt}` : ''}${calUncCnt > 0 ? ` · 日历待确认 ${calUncCnt}` : ''}</span>
        </div>
        <div class="scorecard-kpis">
          <div><span>信号平均收益(同复权)</span><strong class="${hasMat ? signClass(h.avg_signal_return_pct) : ''}">${hasMat ? fmtPct(h.avg_signal_return_pct) : '待满期'}</strong></div>
          <div><span>较${escapeHtml(h.benchmark_name || sc.benchmark_name || '沪深300')}超额</span><strong class="${hasBench ? signClass(h.avg_excess_return_pct) : ''}">${hasBench ? fmtPct(h.avg_excess_return_pct) : (hasMat ? '基准缺失' : '—')}</strong></div>
          <div><span>正收益胜率</span><strong>${hasMat ? fmtNum(h.win_rate_pct, 1) + '%' : '—'}</strong></div>
          <div><span>已结算中可买一手</span><strong>${hasMat && h.affordable_matured_ratio_pct != null ? `${escapeHtml(h.affordable_matured_count)}/${settledCnt} · ${fmtNum(h.affordable_matured_ratio_pct, 1)}%` : '尚不能计算'}</strong></div>
        </div>
        <div style="font-size:11px;color:var(--text-sub);margin-top:2px">${escapeHtml(lfTxt)} · ${escapeHtml(bfTxt)}</div>
      </div>
    `;
  }).join('');

  const splitObj = sc.execution_split || {followed_count: 0, verdict: '', samples: []};
  const hasFollow = Number(splitObj.followed_count || 0) > 0;
  const followBuyCnt = Number(splitObj.followed_order_count ?? 0);
  const followFillCnt = splitObj.followed_actual_fill_count;
  const valMissCnt = Number(splitObj.valuation_missing_count || 0);
  const sigExclCnt = Number(splitObj.signal_excluded_count || 0);
  const attrExclCnt = Number(splitObj.attribution_excluded_count || 0);
  const indepCnt = Number(splitObj.independent_order_count || 0);
  const indepObj = splitObj.independent || null;
  const fmtSignedYuan = (v) => {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return '缺失';
    const n = Number(v);
    return `${n > 0 ? '+' : (n < 0 ? '-' : '')}¥${Math.abs(n).toFixed(2)}`;
  };
  const signedAmount = v => `<bdi class="ledger-amount">${escapeHtml(fmtSignedYuan(v))}</bdi>`;
  const fmtLedgerMoney = (v, digits = 2) => v === null ? '待核对' : `¥${fmtNum(v, digits)}`;
  const fmtLedgerQty = (v) => v === null ? '待核对' : `${v}股`;
  const renderOrderLink = (oid) => {
    if (oid === null || oid === undefined) return '—';
    const href = `#trade?tab=manual&order_id=${encodeURIComponent(oid)}&review_date=${encodeURIComponent(rev.trade_date)}`;
    return `<a class="order-locate-link" href="${escapeHtml(href)}" data-locate-order="${oid}" title="在模拟交易中查看订单 #${oid}">#${oid}</a>`;
  };
  const positionEventLabels = {replace: '期初导入', merge: '合并持仓', adjust: '手工校正'};
  const lotDateText = (lot) => lot.lot_order_id === null
    ? `导入或移入 ${lot.lot_position_date}`
    : `买入 ${lot.lot_buy_date}`;
  const renderDeductedLotsHtml = (entry) => {
    if (entry.entry_type === 'corp_action') {
      const dates = [`除权 ${entry.ex_date}`];
      if (entry.record_date) dates.push(`登记 ${entry.record_date}`);
      if (entry.pay_date) dates.push(`发放 ${entry.pay_date}`);
      if (entry.cash_confirmed_at) dates.push(`确认 ${entry.cash_confirmed_at}`);
      if (entry.cash_posted_at) dates.push(`入账 ${entry.cash_posted_at}`);
      const shares = entry.bonus_qty ? ` · ${entry.pre_qty}→${entry.post_qty}股` : '';
      return `<div class="ledger-note">10送转${fmtNum(entry.bonus_per_10, 2).replace(/\.00$/, '')}派${fmtNum(entry.cash_per_10, 2).replace(/\.00$/, '')}${shares}</div><div class="ledger-sub">${escapeHtml(dates.join(' · '))}</div>`;
    }
    if (entry.side === 'buy') {
      return '<div class="ledger-note">已实现盈亏不适用</div>';
    }
    const dls = entry.group_deducted_lots;
    const srcTag = entry.source_snapshot_id !== null && entry.source_snapshot_id !== undefined
      ? `<div class="ledger-note">原始来源标注：候选 #${entry.source_snapshot_id}</div>`
      : `<div class="ledger-note">原始来源标注：自主卖单</div>`;
    if (!dls.length) {
      const message = entry.attribution_status === 'ambiguous_order' ? '批次扣减待核对' : '无匹配可卖批次';
      return `${srcTag}<div class="ledger-note">${message}</div>`;
    }
    const items = dls.map(dl => {
      const lotTag = dl.lot_order_id === null
        ? '非交易持仓'
        : (dl.lot_source_snapshot_id !== null ? `候选#${dl.lot_source_snapshot_id}` : '自主批次');
      const lotLink = dl.lot_order_id === null ? '' : `${renderOrderLink(dl.lot_order_id)} · `;
      const buyFee = dl.lot_order_id === null ? '' : ` · 买费 ¥${fmtNum(dl.buy_fee_yuan, 2)}`;
      const tails = [];
      if (dl.amount_tail_cents) tails.push(`金额尾差${dl.amount_tail_cents > 0 ? '+' : ''}${dl.amount_tail_cents}分`);
      if (dl.fee_tail_cents) tails.push(`费用尾差${dl.fee_tail_cents > 0 ? '+' : ''}${dl.fee_tail_cents}分`);
      const tailTxt = tails.length ? ` · ${tails.join('/')}` : '';
      return `<div class="ledger-lot-line">扣批次 ${lotLink}${escapeHtml(lotTag)} · <b>${dl.qty}股</b><div class="ledger-sub">${escapeHtml(lotDateText(dl))} · 成本 ¥${fmtNum(dl.cost_yuan, 2)}${buyFee} · 卖费 ¥${fmtNum(dl.sell_fee_yuan, 2)}${escapeHtml(tailTxt)}${dls.length > 1 ? ` · 本批净收益 ${fmtSignedYuan(dl.realized_net_pnl_yuan)}` : ''}</div></div>`;
    }).join('');
    return `${srcTag}${items}`;
  };
  const renderLedgerTableHtml = (entries, codeDigits = 2) => {
    const rows = (entries || []).map(e => {
      if (e.entry_type === 'position_event') {
        const costSource = e.cost_source === 'import_quote' ? '导入参考行情' : '申报成本';
        return `
          <tr role="row" data-position-event="${e.account_sequence}">
            <td role="cell"><span class="pill neutral">持仓变动</span><div class="ledger-sub">${escapeHtml(e.code)}</div></td>
            <td role="cell"><div>${escapeHtml(e.trade_date)}</div><div class="ledger-sub">记录 ${escapeHtml(e.occurred_at)}</div></td>
            <td role="cell">${positionEventLabels[e.operation]}</td>
            <td role="cell" data-label="股数"><b>${e.quantity_before} → ${e.quantity_after}股</b></td>
            <td role="cell" data-label="成交价">—</td>
            <td role="cell" data-label="金额 / 分红">—</td>
            <td role="cell" data-label="税费">—</td>
            <td role="cell"><div>可卖 ${e.sellable_before} → ${e.sellable_after}股</div><div class="ledger-sub">${costSource} ¥${fmtNum(e.cost_before_yuan, 2)} → ¥${fmtNum(e.cost_after_yuan, 2)}</div></td>
          </tr>`;
      }
      const isCorp = e.entry_type === 'corp_action';
      const sideLabel = isCorp ? (e.bonus_qty ? '除权除息' : '红利入账') : (e.side === 'buy' ? '买入' : '卖出');
      const sideTone = isCorp ? 'watch' : (e.side === 'buy' ? 'bull' : 'bear');
      const ambiguous = e.attribution_status === 'ambiguous_order';
      const isCross = !isCorp && e.side === 'sell' && e.quantity !== e.order_total_quantity;
      const orderValue = (value, total, format) => {
        if (value === null) return `整单 ${format(total)}`;
        return `${format(value)}${isCross ? `<div class="ledger-sub">整单 ${format(total)}</div>` : ''}`;
      };
      const qtyHtml = isCorp ? `<b>+${e.bonus_qty}股</b>` : orderValue(e.quantity, e.order_total_quantity, fmtLedgerQty);
      const amtHtml = isCorp
        ? `<span class="up">分红 ${signedAmount(e.cash_dividend_yuan)}</span>`
        : orderValue(e.amount_yuan, e.order_total_amount_yuan, fmtLedgerMoney);
      const feeHtml = isCorp ? '¥0.00' : orderValue(e.fee_yuan, e.order_total_fee_yuan, fmtLedgerMoney);
      const lateShares = isCorp && e.bonus_posted_at && e.bonus_posted_at.slice(0, 10) > e.trade_date;
      const fillTime = e.fill_time_precision === 'second'
        ? `<div class="ledger-sub">成交 ${escapeHtml(e.filled_at_local.slice(11))}</div>`
        : (e.settled_at ? `<div class="ledger-sub">处理 ${escapeHtml(e.settled_at)}</div>` : '');
      const pnlHtml = e.side === 'sell' ? `
        <div class="ledger-order-pnl">
          <div><span>账户整单已实现</span><strong class="${signClass(e.account_order_realized_pnl_yuan)}">${fmtSignedYuan(e.account_order_realized_pnl_yuan)}</strong></div>
          <div><span>本组分摊净收益</span><strong class="${signClass(e.lot_realized_net_pnl_yuan)}">${e.attribution_status === 'missing_opening_cost' ? '期初成本待核对' : e.lot_realized_net_pnl_yuan === null ? '待核对' : fmtSignedYuan(e.lot_realized_net_pnl_yuan)}</strong></div>
        </div>` : '';
      return `
        <tr role="row">
          <td role="cell">${isCorp ? '<span class="pill watch">公司行动</span>' : renderOrderLink(e.order_id)}</td>
          <td role="cell"><div>${escapeHtml(e.trade_date)}</div>${fillTime}${lateShares ? `<div class="ledger-sub">送转补记 ${escapeHtml(e.bonus_posted_at)}</div>` : ''}${e.sellable_date ? `<div class="ledger-sub">可卖 ${escapeHtml(e.sellable_date)}</div>` : ''}</td>
          <td role="cell"><span class="pill ${sideTone}">${sideLabel}</span>${ambiguous ? '<div class="ledger-sub">成交先后待核对</div>' : ''}</td>
          <td role="cell" data-label="股数 / 送转">${qtyHtml}</td>
          <td role="cell" data-label="成交价">${isCorp ? '—' : `¥${fmtNum(e.price, codeDigits)}`}</td>
          <td role="cell" data-label="金额 / 分红">${amtHtml}${!isCorp ? `<div class="ledger-sub">整单现金 ${signedAmount(e.order_cash_flow_yuan)}</div>` : ''}</td>
          <td role="cell" data-label="税费">${feeHtml}</td>
          <td role="cell">${pnlHtml}${renderDeductedLotsHtml(e)}</td>
        </tr>
      `;
    }).join('');
    return `
      <div class="v2-table-wrap scorecard-ledger-table-wrap">
        <table class="v2-table scorecard-ledger-table" role="table">
          <thead role="rowgroup">
            <tr role="row">
              <th scope="col">订单号 / 事件</th>
              <th scope="col">业务日期</th>
              <th scope="col">方向</th>
              <th scope="col">股数 / 送转</th>
              <th scope="col">成交价</th>
              <th scope="col">金额 / 分红</th>
              <th scope="col">税费</th>
              <th scope="col">逐笔盈亏与实际扣减</th>
            </tr>
          </thead>
          <tbody role="rowgroup">
            ${rows || '<tr><td colspan="8" style="text-align:center;color:var(--text-sub);padding:12px">暂无逐笔记录</td></tr>'}
          </tbody>
        </table>
      </div>
    `;
  };

  const exclBadges = [];
  if (valMissCnt > 0) exclBadges.push(`估值缺失 ${valMissCnt}`);
  if (sigExclCnt > 0) exclBadges.push(`信号剔除 ${sigExclCnt}`);
  const indepSummaryHtml = indepObj && (indepCnt > 0 || indepObj.sell_order_count > 0 || indepObj.position_added_qty > 0)
    ? `（独立自主批次：买 ${indepCnt} 笔${indepObj.sell_order_count ? ` / 卖 ${indepObj.sell_order_count} 笔` : ''} · 已实现 ${fmtSignedYuan(splitObj.independent_realized_net_pnl_yuan)} · 税费 ${fmtLedgerMoney(splitObj.independent_fee_yuan)}）`
    : '';
  const execSplitTileHtml = `
    <div class="scorecard-tile">
      <div class="scorecard-tile-head">
        <span>选股判断 vs 模拟执行逐笔对账（截止 ${escapeHtml(splitObj.cutoff_date || sc.cutoff_date || rev.trade_date)}）</span>
        <span class="pill ${hasFollow ? 'bull' : 'neutral'}">已跟单候选 ${escapeHtml(splitObj.followed_count ?? 0)} 个 · 买入 ${followBuyCnt} 笔${followFillCnt == null ? '' : ` · 成交 ${followFillCnt} 笔`}</span>
      </div>
      ${hasFollow ? `
        <div class="scorecard-kpis">
          <div><span>同截止日信号均值${sigExclCnt > 0 ? ` (剔除${sigExclCnt})` : ''}</span><strong class="${signClass(splitObj.avg_signal_return_pct)}">${splitObj.avg_signal_return_pct !== null && splitObj.avg_signal_return_pct !== undefined ? fmtPct(splitObj.avg_signal_return_pct) : '证据不足'}</strong></div>
          <div><span>候选批次执行净收益</span><strong class="${signClass(splitObj.avg_net_exec_return_pct)}">${splitObj.avg_net_exec_return_pct == null ? '待核对' : fmtPct(splitObj.avg_net_exec_return_pct)}</strong><div class="ledger-sub">已实现 ${signedAmount(splitObj.realized_net_pnl_yuan)} / 未实现 ${signedAmount(splitObj.unrealized_net_pnl_yuan)}</div>${followFillCnt > followBuyCnt && splitObj.followed_account_sell_realized_pnl_yuan !== null ? `<div class="ledger-sub">账户整单已实现合计 ${signedAmount(splitObj.followed_account_sell_realized_pnl_yuan)}</div>` : ''}</div>
          <div><span>买卖择时滑点差${attrExclCnt > 0 ? ` (剔除${attrExclCnt})` : ''}</span><strong class="${signClass(splitObj.avg_timing_gap_pct)}">${splitObj.avg_timing_gap_pct !== null && splitObj.avg_timing_gap_pct !== undefined ? fmtPct(splitObj.avg_timing_gap_pct) : '已剔除'}</strong></div>
          <div><span>交易费用损耗</span><strong class="down">${splitObj.avg_fee_drag_pct === null ? fmtLedgerMoney(splitObj.total_fee_yuan) : `-${fmtNum(splitObj.avg_fee_drag_pct, 2)}% (${fmtLedgerMoney(splitObj.total_fee_yuan)})`}</strong></div>
        </div>
      ` : ''}
      ${exclBadges.length ? `<div class="scorecard-excl-bar">归因剔除计数：${escapeHtml(exclBadges.join(' · '))}（有效归因 ${splitObj.attribution_valid_count || 0} / 剔除 ${attrExclCnt}）</div>` : ''}
      <div style="font-size:11.5px;color:var(--text-sub);margin-top:2px;line-height:1.45">${escapeHtml(splitObj.verdict || '')}${escapeHtml(indepSummaryHtml)}</div>
    </div>
  `;

  const sampleLedgersHtml = (splitObj.samples || []).map(s => {
    const ld = s.ledger || {candidate_count: 1, buy_order_count: s.order_count || 0, sell_order_count: 0, actual_fill_count: s.order_count || 0, entries: [], lots: [], t1_redirected_sells: [], reconciliation: null};
    const pxDigits = priceDigitsForCode(s.code);
    const valBadge = s.valuation_status === 'ambiguous_order'
      ? '<span class="pill watch">余仓估值待核对</span>'
      : s.valuation_status === 'missing'
        ? '<span class="pill watch">历史估值缺失</span>'
        : s.valuation_status === 'closed'
          ? `<span class="pill neutral">${s.position_removed_qty ? '余仓 0 股' : '已清仓'}${s.valuation_date ? ` · 收盘 ¥${fmtNum(s.mark_price, pxDigits)} (${escapeHtml(s.valuation_date)})` : ''}</span>`
          : `<span class="pill bull">估值 ¥${fmtNum(s.mark_price, pxDigits)} (${escapeHtml(s.valuation_date)})</span>`;
    const sigExclPill = s.signal_return_pct === null || s.signal_return_pct === undefined
      ? '<span class="pill watch">信号/择时已剔除</span>'
      : '';
    const noticeLines = [];
    if (s.valuation_missing_reason) noticeLines.push(`估值状态：${s.valuation_missing_reason}`);
    if (s.signal_missing_reason && s.signal_missing_reason !== s.valuation_missing_reason) {
      noticeLines.push(`信号归因：${s.signal_missing_reason}`);
    }
    const noticesHtml = noticeLines.length
      ? `<div class="scorecard-ledger-notice">${noticeLines.map(x => `<div>${escapeHtml(x)}</div>`).join('')}</div>`
      : '';

    const redirList = Array.isArray(ld.t1_redirected_sells) ? ld.t1_redirected_sells : [];
    const redirHtml = redirList.length
      ? `
        <div class="scorecard-t1-box">
          <div class="scorecard-t1-title">T+1 实际扣减分流记录（保留原始候选来源标注，未扣减当日锁定批次）</div>
          ${redirList.map(rs => `
            <div class="scorecard-t1-item">
              卖单 ${renderOrderLink(rs.order_id)}（${escapeHtml(rs.trade_date)} · 卖 ${rs.order_total_quantity}股 @ ¥${fmtNum(rs.price, pxDigits)} · 税费 ¥${fmtNum(rs.order_total_fee_yuan, 2)} · 原标候选 #${rs.source_snapshot_id}）：
              ${rs.deducted_lots.map(dl => `扣减 ${dl.lot_order_id === null ? '非交易持仓' : renderOrderLink(dl.lot_order_id)}${dl.lot_source_snapshot_id !== null ? ` 候选 #${dl.lot_source_snapshot_id}` : ''}（${escapeHtml(lotDateText(dl))} / 可卖 ${escapeHtml(dl.lot_sellable_date)}）${dl.qty}股，归属净盈亏 ${fmtSignedYuan(dl.realized_net_pnl_yuan)}`).join('；')}
            </div>
          `).join('')}
        </div>
      `
      : '';

    const rec = ld.reconciliation || null;
    const acctMa = rec && rec.code_account_moving_avg ? rec.code_account_moving_avg : null;
    const bridge = rec && rec.code_bridge ? rec.code_bridge : null;
    const reconHtml = rec
      ? `
        <div class="scorecard-recon-grid">
          <div class="scorecard-recon-card">
            <div class="scorecard-recon-head">候选批次归因口径（独立核算）</div>
            <div class="scorecard-recon-row"><span>已实现净盈亏（含现金分红）</span><strong class="${signClass(rec.candidate_lot_realized_net_pnl_yuan)}">${fmtSignedYuan(rec.candidate_lot_realized_net_pnl_yuan)}</strong></div>
            <div class="scorecard-recon-row"><span>未实现净盈亏</span><strong class="${signClass(rec.candidate_lot_unrealized_net_pnl_yuan)}">${fmtSignedYuan(rec.candidate_lot_unrealized_net_pnl_yuan)}</strong></div>
            <div class="scorecard-recon-row"><span>候选总净盈亏</span><strong class="${signClass(rec.candidate_lot_total_net_pnl_yuan)}">${fmtSignedYuan(rec.candidate_lot_total_net_pnl_yuan)}</strong></div>
            <div class="scorecard-recon-row"><span>余仓成本（含未实现买费）</span><strong>${fmtLedgerMoney(rec.candidate_remaining_cost_plus_fee_yuan)}</strong></div>
            <div class="scorecard-recon-row"><span>批次累计现金分红 / 送转股</span><strong>${fmtLedgerMoney(rec.cash_dividend_yuan)} / ${fmtLedgerQty(s.bonus_qty)}</strong></div>
          </div>
          ${acctMa ? `
            <div class="scorecard-recon-card">
              <div class="scorecard-recon-head">账户移动平均成本口径（${escapeHtml(s.code)} 全账户）</div>
              <div class="scorecard-recon-row"><span>账户已实现</span><strong class="${signClass(acctMa.realized_net_pnl_yuan)}">${fmtSignedYuan(acctMa.realized_net_pnl_yuan)}</strong></div>
            ${acctMa.cash_dividend_realized_direct_yuan ? `<div class="scorecard-recon-row"><span>直接计入已实现的红利</span><strong>${fmtSignedYuan(acctMa.cash_dividend_realized_direct_yuan)}</strong></div>` : ''}
              <div class="scorecard-recon-row"><span>余仓股数 / 移动平均成本</span><strong>${fmtLedgerQty(acctMa.open_qty)} / ${fmtLedgerMoney(acctMa.remaining_avg_cost, 4)}</strong></div>
              <div class="scorecard-recon-row"><span>账户余仓成本（分红已冲减）</span><strong>${fmtLedgerMoney(acctMa.remaining_cost_yuan)}</strong></div>
              <div class="scorecard-recon-row"><span>账户未实现 / 总净盈亏</span><strong class="${signClass(acctMa.total_net_pnl_yuan)}">${fmtSignedYuan(acctMa.unrealized_pnl_yuan)} / ${fmtSignedYuan(acctMa.total_net_pnl_yuan)}</strong></div>
              <div class="scorecard-recon-row"><span>分红（卖出释放 / 留存冲减成本）</span><strong>${fmtLedgerMoney(acctMa.cash_dividend_released_in_sells_yuan)} / ${fmtLedgerMoney(acctMa.cash_dividend_remaining_in_cost_yuan)}</strong></div>
            </div>
          ` : ''}
        </div>
        ${bridge ? `<div class="scorecard-recon-bridge">口径对账说明：${escapeHtml(bridge.explanation)}（全标的合并净盈亏差额 ${fmtLedgerMoney(bridge.total_net_pnl_diff_yuan)}）</div>` : ''}
      `
      : '';

    const countText = `${ld.candidate_count} 个候选 · ${ld.buy_order_count} 笔买入${ld.sell_order_count ? ` · ${ld.sell_order_count} 笔卖出` : ''}${ld.actual_fill_count === null ? '' : ` · 实际成交 ${ld.actual_fill_count} 笔`}`;
    const pnlParts = `已实现 ${signedAmount(s.realized_net_pnl_yuan)} / 未实现 ${signedAmount(s.unrealized_net_pnl_yuan)}`;
    const pnlSummaryHtml = s.net_pnl_yuan == null ? pnlParts : `净盈亏 ${signedAmount(s.net_pnl_yuan)}（${pnlParts}）`;

    return `
      <details class="scorecard-ledger-details" data-ledger-snapshot-id="${s.snapshot_id}">
        <summary class="scorecard-ledger-summary">
          <div class="scorecard-ledger-summary-main">
            <span class="scorecard-ledger-arrow" aria-hidden="true">▸</span>
            <b>${escapeHtml(s.name)}</b>
            <small class="flat">${escapeHtml(s.code)}</small>
            <span class="board-tag">候选日 ${escapeHtml(s.snapshot_date)}</span>
            <span class="pill bull">${escapeHtml(countText)}</span>
            ${valBadge}
            ${sigExclPill}
            ${s.attribution_status === 'ambiguous_order' ? '<span class="pill watch">成交先后待核对</span>' : ''}
          </div>
          <div class="scorecard-ledger-summary-meta">
            <span class="${signClass(s.net_pnl_yuan !== null && s.net_pnl_yuan !== undefined ? s.net_pnl_yuan : s.realized_net_pnl_yuan)}"><b>${pnlSummaryHtml}</b></span>
            <span class="flat">税费 ${fmtLedgerMoney(s.fee_yuan)}（买 ${fmtLedgerQty(s.buy_qty)}${s.bonus_qty ? ` / 送转 ${fmtLedgerQty(s.bonus_qty)}` : ''} / 卖 ${fmtLedgerQty(s.sold_qty)}${s.position_removed_qty ? ` / 移出 ${fmtLedgerQty(s.position_removed_qty)}` : ''} / 余仓 ${fmtLedgerQty(s.open_qty)}）</span>
          </div>
        </summary>
        <div class="scorecard-ledger-body">
          ${noticesHtml}
          ${renderLedgerTableHtml(ld.entries, pxDigits)}
          ${redirHtml}
          ${reconHtml}
        </div>
      </details>
    `;
  }).join('');

  const indepLedgerHtml = (indepObj && (Number(indepObj.buy_order_count || 0) > 0 || (indepObj.entries || []).length > 0))
    ? `
      <details class="scorecard-ledger-details scorecard-ledger-indep" data-ledger-independent="1">
        <summary class="scorecard-ledger-summary">
          <div class="scorecard-ledger-summary-main">
            <span class="scorecard-ledger-arrow" aria-hidden="true">▸</span>
            <b>独立自主批次账本（未关联收盘候选）</b>
            <span class="pill neutral">买入 ${indepObj.buy_order_count} 笔${indepObj.sell_order_count ? ` · 卖出 ${indepObj.sell_order_count} 笔` : ''}</span>
            ${indepObj.attribution_status === 'ambiguous_order' ? '<span class="pill watch">成交先后待核对</span>' : ''}
          </div>
          <div class="scorecard-ledger-summary-meta">
            <span class="${signClass(indepObj.total_net_pnl_yuan !== null ? indepObj.total_net_pnl_yuan : indepObj.realized_net_pnl_yuan)}"><b>已实现 ${signedAmount(indepObj.realized_net_pnl_yuan)} / 未实现 ${signedAmount(indepObj.unrealized_net_pnl_yuan)}</b></span>
            <span class="flat">税费 ${fmtLedgerMoney(indepObj.fee_yuan)}（买 ${fmtLedgerQty(indepObj.buy_qty)}${indepObj.position_added_qty ? ` / 导入或移入 ${fmtLedgerQty(indepObj.position_added_qty)}` : ''} / 卖 ${fmtLedgerQty(indepObj.sold_qty)}${indepObj.position_removed_qty ? ` / 移出 ${fmtLedgerQty(indepObj.position_removed_qty)}` : ''} / 余仓 ${fmtLedgerQty(indepObj.open_qty)}）</span>
          </div>
        </summary>
        <div class="scorecard-ledger-body">
          ${renderLedgerTableHtml(indepObj.entries, 2)}
        </div>
      </details>
    `
    : '';

  const accountRec = splitObj.account_reconciliation;
  const balance = accountRec?.balance;
  const accountLedgerHtml = balance && (Object.keys(accountRec.by_code).length || accountRec.funding_events.length)
    ? `
      <details class="scorecard-ledger-details" data-ledger-account="1">
        <summary class="scorecard-ledger-summary">
          <div class="scorecard-ledger-summary-main"><span class="scorecard-ledger-arrow" aria-hidden="true">▸</span><b>账户现金与资本对账</b></div>
          <div class="scorecard-ledger-summary-meta">${balance.total_net_pnl_yuan === null ? '账户净盈亏待核对' : `账户净盈亏 ${fmtSignedYuan(balance.total_net_pnl_yuan)}`}</div>
        </summary>
        <div class="scorecard-ledger-body">
          <div class="scorecard-recon-grid">
            <div class="scorecard-recon-card">
              <div class="scorecard-recon-row"><span>现金（含预留）</span><strong>${fmtSignedYuan(balance.cash_yuan)}</strong></div>
              <div class="scorecard-recon-row"><span>资本</span><strong>${fmtSignedYuan(balance.capital_yuan)}</strong></div>
              <div class="scorecard-recon-row"><span>余仓市值</span><strong>${fmtSignedYuan(balance.market_value_yuan)}</strong></div>
              <div class="scorecard-recon-row"><span>净资产</span><strong>${fmtSignedYuan(balance.net_assets_yuan)}</strong></div>
              <div class="scorecard-recon-row"><span>已知成交及红利现金变动</span><strong>${fmtSignedYuan(balance.known_order_and_dividend_cash_flow_yuan)}</strong></div>
              <div class="scorecard-recon-row"><span>整单税费合计</span><strong>${fmtLedgerMoney(balance.known_order_fee_yuan)}</strong></div>
            </div>
            ${accountRec.funding_events.length ? `<div class="scorecard-recon-card">
              <div class="scorecard-recon-head">非交易资金变动</div>
              ${accountRec.funding_events.map(event => `
                <div class="ledger-lot-line"><b>${escapeHtml(event.trade_date)} · ${positionEventLabels[event.operation]}</b>
                  <div class="ledger-sub">现金 ${fmtSignedYuan(event.cash_delta_yuan)} · 资本 ${fmtSignedYuan(event.capital_delta_yuan)}</div>
                  <div class="ledger-sub">变动后现金 ${fmtSignedYuan(event.cash_after_yuan)} · 资本 ${fmtSignedYuan(event.capital_after_yuan)}</div>
                </div>`).join('')}
            </div>` : ''}
          </div>
          ${Object.values(accountRec.by_code).filter(rec => rec.account_moving_avg.cost_status === 'missing_opening_cost').map(rec => `
            <div class="scorecard-recon-bridge">${escapeHtml(rec.code)} · ${escapeHtml(rec.bridge.explanation)}</div>`).join('')}
        </div>
      </details>` : '';
  const execLedgerSectionHtml = (sampleLedgersHtml || indepLedgerHtml || accountLedgerHtml)
    ? `<div class="scorecard-ledger-list" id="scorecard-ledger-list">${sampleLedgersHtml}${indepLedgerHtml}${accountLedgerHtml}</div>`
    : '';

  const candActionBtnsHtml = isHistView
    ? (!hasCandidateRows ? `<button type="button" class="v2-btn sm" id="backfill-cand-btn" data-bf-date="${escapeHtml(rev.trade_date)}">⏪ 事后补算 ${escapeHtml(rev.trade_date)} 候选</button>` : `<span class="pill ${cc.provenance_summary === 'live_frozen' ? 'bull' : 'watch'}">${cc.provenance_summary === 'live_frozen' ? '当晚存档' : '事后补算'}</span>`)
    : rev.can_save_close
      ? `<button type="button" class="v2-btn sm" id="freeze-cand-btn">📌 保存当日收盘候选</button>`
      : `<span class="board-tag">${rev.before_close ? '今日收盘后更新' : '仅交易日收盘后可保存'}</span>`;

  const scoresAtGlance = sc.horizons.map(h => {
    const live = h.live_frozen_stats;
    const summary = live?.settled_count && live.win_rate_pct != null
      ? `当晚存档 ${live.settled_count} 笔 · 正收益 ${fmtNum(live.win_rate_pct,1)}% · 超额 ${live.avg_excess_return_pct == null ? '待核对' : fmtPct(live.avg_excess_return_pct)}`
      : '暂无到期的当晚记录';
    return `${h.horizon_days} 日 ${summary}`;
  }).join('　') || '5 日与 20 日暂无结果';
  screen.innerHTML = `
    ${renderMarketStripHtml(rev.overview)}

    <nav class="review-steps" data-review-steps aria-label="三步晚间复盘">
      <span class="review-steps-title">三步晚间复盘</span>
      <div class="review-steps-links">
        <button type="button" data-review-jump="wrap-section">① 今日盘面</button>
        <span class="review-steps-sep" aria-hidden="true">·</span>
        <button type="button" data-review-jump="checkup-section">② 持仓与自选异动</button>
        <span class="review-steps-sep" aria-hidden="true">·</span>
        <button type="button" data-review-jump="plan-section">③ 明日计划与档案</button>
      </div>
    </nav>

    <div class="review-stack">
      <!-- 第一步：大盘总结与复盘日期切换 -->
      <section class="v2-card review-step-card" id="wrap-section">
        <div class="step-kicker">STEP 1 · ${isHistView ? '回看所选日期的盘面' : '今日盘面情绪与主线总结'}</div>
        <h2 class="section-h2" style="flex-wrap:wrap;gap:8px">
          <span class="ai-card-title">${escapeHtml(rev.trade_date)} ${rev.before_close ? '收盘前快照' : '盘后市场综述'} ${isHistView ? '<span class="pill watch">历史只读视图</span>' : quotaPillHtml(currentAiQuota)}</span>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <input type="date" id="review-date-picker" value="${escapeHtml(rev.trade_date)}" max="${escapeHtml(rev.live_trade_date || rev.trade_date)}" aria-label="选择复盘交易日期" style="padding:4px 8px;border-radius:6px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);font-size:12px">
            ${isHistView ? `<a href="#review" class="v2-btn sm">返回最新日 (${escapeHtml(rev.live_trade_date || '')})</a>` : `<button type="button" class="v2-btn sm primary" id="gen-review-ai-btn">${rev.market_wrap_source === 'ai' ? '重新生成 AI 复盘' : '生成 AI 复盘'}</button>`}
          </div>
        </h2>
        ${isHistView ? '' : `
          <details class="analysis-evidence" id="review-ai-facts"><summary>仅发送公开数据 · 查看核验依据</summary>
          <p class="analysis-note">使用外部模型时，仅发送公开行情、公告与评分，不发送模拟持仓和个人记录。</p>
            ${Object.entries(rev.event_summary).map(([symbol, lines]) => `<section><b>${escapeHtml(symbol)}</b>${renderEventEvidence(lines)}</section>`).join('')}
          </details>`}
        <div class="wrap-prose" style="white-space:normal" id="review-wrap-box">
          ${rev.ai_stale ? '<p class="analysis-stale">输入或模型已变化，旧复盘已过期。当前显示本地规则摘要。</p>' : ''}
          ${rev.market_wrap_source === 'ai' ? renderAnalysisText({content: rev.market_wrap, source: rev.market_wrap_source, model: rev.market_wrap_model}) : renderRichText(rev.market_wrap)}
        </div>
      </section>

      <!-- 第二步：持仓与自选异动体检 -->
      <section class="v2-card review-step-card" id="checkup-section">
        <div class="step-kicker">STEP 2 · 我的模拟持仓与自选异动体检</div>
        <h2 class="section-h2">
          <span>持仓与自选的关键价位</span>
          <small class="section-h2-sub">共 ${rev.checkup.length} 只 · 日线 ${rev.checkup.length-unavailableCount-quickCount} · 快评 ${quickCount} · 待核实 ${unavailableCount}</small>
        </h2>
        <div class="v2-table-wrap">
          <table class="v2-table">
            <thead>
              <tr>
                <th>标的</th>
                <th>现价 / 今日</th>
                <th>量化评分</th>
                <th>状态体检</th>
                <th>关键点位（元）</th>
                <th>盘后应对提示</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              ${checkupRows || '<tr><td colspan="7" style="padding:24px;text-align:center;color:var(--text-sub)">暂无持仓或自选股，可在顶部搜索框添加自选</td></tr>'}
            </tbody>
          </table>
        </div>
      </section>

      <!-- 第三步：明日交易计划卡 -->
      <section class="v2-card review-step-card" id="plan-section">
        <div class="step-kicker">STEP 3 · 制定与核验明日计划（基准日 ${escapeHtml(rev.trade_date)}）</div>
        <h2 class="section-h2"><span>制定下一交易日（${escapeHtml(rev.next_target_date)}${rev.next_target_date_confirmed === false ? ' · 日历待确认' : ''}）应对计划</span></h2>

        <div class="plan-layout">
          <form id="plan-form" class="v2-card side-card v2-form-grid" style="background:var(--surface-2)" novalidate>
            <input type="hidden" name="source_snapshot_id" id="pf-snap-id" value="">
            <div id="pf-snap-pill" class="pill bull" hidden style="justify-self:start"></div>
            <label class="v2-field">
              <span>股票代码</span>
              <input type="text" name="code" id="pf-code" required value="${escapeHtml(presetPlanCode)}" placeholder="如 688256 或 sh.600519">
            </label>
            <div class="llm-form-row-2">
              <label class="v2-field">
                <span>应对方向</span>
                <select name="direction" id="pf-dir">
                  ${rev.directions.map(d => `<option value="${escapeHtml(d.id)}">${escapeHtml(d.label)}</option>`).join('')}
                </select>
              </label>
              <label class="v2-field">
                <span>目标执行日</span>
                <input type="date" name="target_date" value="${escapeHtml(rev.next_target_date)}" required>
              </label>
            </div>
            <div class="plan-form-row-3">
              <label class="v2-field">
                <span>触发价(元)</span>
                <input type="number" name="trigger_price" id="pf-trig" step="0.01" min="0.01" value="${escapeHtml(presetTrigVal)}" placeholder="选填">
              </label>
              <label class="v2-field">
                <span>止损价(元)</span>
                <input type="number" name="stop_price" id="pf-stop" step="0.01" min="0.01" value="${escapeHtml(presetStopVal)}" placeholder="选填">
              </label>
              <label class="v2-field">
                <span>计划股数</span>
                ${(() => {
                  const initPlanDir = rev.directions[0]?.id || 'buy_dip';
                  const initPfRule = planQtyConstraint(presetPlanCode, initPlanDir);
                  return `<input type="number" name="quantity" id="pf-qty" step="${initPfRule.step}" min="${initPfRule.min}" placeholder="${isPlanBuyDirection(initPlanDir) ? `如 ${initPfRule.min}` : '选填'}">`;
                })()}
              </label>
            </div>
            <label class="v2-field">
              <span>计划依据与纪律</span>
              <textarea name="rationale" rows="2" maxlength="220" placeholder="例如：缩量回踩20日线低吸，跌破止损位无条件离场"></textarea>
            </label>
            <label class="ac-check"><input type="checkbox" id="pf-notify" ${isHistView ? 'disabled' : ''}>到价提醒${isHistView ? '（历史复盘不启用）' : '（仅目标日，不下单）。未开启时，成交可独立记账，但缺少盘中触价证据'}</label>
            <div id="pf-error" class="form-inline-error" role="alert" hidden></div>
            <button type="submit" class="v2-btn primary">${isHistView ? '记录观察计划' : '保存明日计划'}</button>
          </form>

          <div class="v2-table-wrap">
            <table class="v2-table">
              <thead>
                <tr>
                  <th>计划日</th>
                  <th>标的</th>
                  <th>方向</th>
                  <th>触发 / 止损</th>
                  <th>计划逻辑</th>
                  <th>目标日核验（锁定目标日）</th>
                  <th>联动执行</th>
                </tr>
              </thead>
              <tbody>
                ${planRows || '<tr><td colspan="7" style="padding:26px;text-align:center;color:var(--text-sub)">还没有计划。先写下观察条件，目标日再看是否触及。<div style="margin-top:10px"><button type="button" class="v2-btn sm primary" id="empty-focus-plan">填写第 1 条明日计划</button> <button type="button" class="v2-btn sm" data-start="examples">看示例</button></div></td></tr>'}
              </tbody>
            </table>
          </div>
        </div>
      </section>
      <details id="review-evidence" data-key="${escapeHtml(evidenceKey)}" class="v2-card review-evidence" ${keepOpen ? 'open' : ''}>
        <summary>收盘候选与到期成绩单 · 查看核验依据
          <small>${escapeHtml(scoresAtGlance)}</small>
        </summary>
      <!-- 收盘候选冻结记录与较昨日变化 -->
      <section class="v2-card review-step-card" id="closing-cand-section">
        <div class="step-kicker">收盘候选记录与较上期变化（规则 ${escapeHtml(cc.rule_version || 'v2.2')}）</div>
        <h2 class="section-h2">
          <span>${priorClose ? '最近记录 · ' : ''}${escapeHtml(candidateDay || rev.trade_date)} 收盘前排候选（${hasCandidateRows ? `共 ${escapeHtml(ccItems.length)} 只${cc.previous_snapshot_date ? ` · 对比 ${escapeHtml(cc.previous_snapshot_date)}` : ''}` : cc.run_status === 'empty_valid' ? '已核验，无匹配标的' : cc.run_status === 'failed' ? '未能保存' : rev.before_close ? '尚未收盘' : '当日无记录'}）</span>
          ${candActionBtnsHtml}
        </h2>
        ${cc.run_status === 'missing' ? '' : renderRiskCoverage(cc.risk_coverage, cc.risk_attempts)}
        ${cc.coverage_note ? `<div style="font-size:11.5px;color:var(--text-sub);margin-bottom:8px">📋 覆盖范围：${escapeHtml(cc.coverage_note)}</div>` : ''}
        <div class="cand-diff-strip">
          <div class="cand-diff-box">
            <h3><span>🟢 当期新入选 (${escapeHtml(ccNew.length)})</span></h3>
            ${newListHtml}
          </div>
          <div class="cand-diff-box">
            <h3><span>🟠 上期掉出及原因 (${escapeHtml(ccDrop.length)})</span></h3>
            ${dropListHtml}
          </div>
        </div>
        <div class="v2-table-wrap">
          <table class="v2-table">
            <thead>
              <tr>
                <th>排名</th>
                <th>标的 / 记录来源</th>
                <th>冻结评分 / 原始收盘</th>
                <th>入选依据与失效纪律</th>
                <th>一手可买性</th>
                <th>态度标记 · 模拟跟单 · 转计划</th>
              </tr>
            </thead>
            <tbody>
              ${candRowsHtml || `<tr><td colspan="6" style="padding:20px;text-align:center;color:var(--text-sub)">${escapeHtml(cc.empty_reason || '该日期尚未生成收盘候选快照。')}</td></tr>`}
            </tbody>
          </table>
        </div>
      </section>

      <!-- 5日 / 20日到期成绩单与选股 vs 执行归因 -->
      <section class="v2-card review-step-card" id="scorecard-section">
        <div class="step-kicker">5日/20日到期成绩单 & 选股信号 vs 模拟执行拆分（统计截止 ${escapeHtml(sc.cutoff_date || rev.trade_date)}）</div>
        <h2 class="section-h2" style="flex-wrap:wrap;gap:6px">
          <span>${Guide.term('evidence')} 累计存档 ${escapeHtml(sc.total_snapshots)} 笔（当晚存档 ${escapeHtml(sc.live_frozen_snapshots ?? '未记录')} · 事后补算 ${escapeHtml(sc.backfill_snapshots ?? '未记录')}）</span>
          <span class="board-tag" id="scorecard-benchmark-tag">对比基准：${escapeHtml(sc.benchmark_label || '沪深300指数 (sh.000300)')}</span>
        </h2>
        ${sc.total_snapshots ? `<p>全部存档中，当时可买一手 ${escapeHtml(sc.affordable_count)}/${escapeHtml(sc.total_snapshots)}（${fmtNum(sc.affordable_ratio_pct, 1)}%）</p>` : ''}
        ${sc.snapshot_checks?.length ? `<details id="scorecard-checks"><summary>按日期和股票核对可买性、到期与跟单</summary>
          <div class="v2-table-wrap"><table class="v2-table">
          <thead><tr><th>存档日</th><th>股票</th><th>当时够一手</th><th>跟单成交</th>
          ${sc.horizons.map(h=>`<th>${escapeHtml(h.horizon_days)} 日</th>`).join('')}</tr></thead>
          <tbody></tbody></table></div></details>` : ''}
        <div class="scorecard-grid">
          ${horizonTilesHtml}
          ${execSplitTileHtml}
        </div>
        ${execLedgerSectionHtml}
      </section>

      </details>
    </div>
  `;

  bindSectorJumps(screen);
  bindReviewOrderLinks(screen, rev.trade_date);
  for (const stepBtn of screen.querySelectorAll('[data-review-jump]')) {
    stepBtn.onclick = () => {
      const target = byId(stepBtn.dataset.reviewJump);
      if (!target) return;
      const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      target.scrollIntoView({behavior: reduce ? 'auto' : 'smooth', block: 'start'});
    };
  }
  const checks = byId('scorecard-checks');
  if (checks) checks.ontoggle = () => {
    if (!checks.open || checks.querySelector('tbody').childElementCount) return;
    checks.querySelector('tbody').innerHTML = sc.snapshot_checks.map(row=>`<tr>
      <td><a href="#review?date=${encodeURIComponent(row.snapshot_date)}">${escapeHtml(row.snapshot_date)}</a>
      · ${row.provenance==='live_frozen'?'当晚':'补算'}</td>
      <td>${escapeHtml(row.name)} ${escapeHtml(row.code)}</td>
      <td>${row.affordable?'是':'否'}</td><td>${row.followed?'有':'无'}</td>
      ${sc.horizons.map(h=>`<td>${escapeHtml(row[h.horizon_days])}</td>`).join('')}</tr>`).join('');
  };
  const revDatePicker = byId('review-date-picker');
  if (revDatePicker) {
    revDatePicker.onchange = () => {
      const nextD = revDatePicker.value.trim();
      if (!nextD) {
        location.hash = '#review';
      } else {
        location.hash = `#review?date=${encodeURIComponent(nextD)}`;
      }
    };
  }
  const freezeCandBtn = byId('freeze-cand-btn');
  if (freezeCandBtn) {
    freezeCandBtn.onclick = async () => {
      freezeCandBtn.disabled = true;
      try {
        await api('/api/v2/candidates/freeze', 'POST', {mode: currentMode, pool: 'hs300', top_n: 8});
        invalidateDataCache();
        if (seq !== navGeneration) return;
        showToast('已保存这次收盘候选和入选依据');
        renderRoute(false);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        if (err.status === 503) {
          // 来源故障也会留下当次覆盖记录，立即读回失败原因。
          invalidateDataCache();
          renderRoute(false);
        } else if (freezeCandBtn.isConnected) freezeCandBtn.disabled = false;
      }
    };
  }
  const backfillCandBtn = byId('backfill-cand-btn');
  if (backfillCandBtn) {
    backfillCandBtn.onclick = async () => {
      const bfDate = backfillCandBtn.dataset.bfDate || rev.trade_date;
      backfillCandBtn.disabled = true;
      try {
        await api('/api/v2/candidates/backfill', 'POST', {snapshot_dates: [bfDate], mode: currentMode, pool: 'hs300', top_n: 8});
        invalidateDataCache();
        if (seq !== navGeneration) return;
        showToast(`已按历史日线补算 ${bfDate} 收盘候选，不计入当晚记录`);
        renderRoute(false);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        if (backfillCandBtn.isConnected) backfillCandBtn.disabled = false;
      }
    };
  }
  for (const sb of screen.querySelectorAll('[data-cand-stance]')) {
    sb.onclick = async () => {
      const nextStance = sb.classList.contains('active-stance') ? 'unmarked' : sb.dataset.candStance;
      sb.disabled = true;
      try {
        await api('/api/v2/candidates/stance', 'POST', {
          snapshot_date: sb.dataset.snapDate,
          mode: currentMode,
          code: sb.dataset.candCode,
          stance: nextStance,
        });
        invalidateDataCache();
        if (seq !== navGeneration) return;
        renderRoute(false);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        if (sb.isConnected) sb.disabled = false;
      }
    };
  }
  if (params.has('plan_id')) {
    const id = params.get('plan_id');
    const row = [...screen.querySelectorAll('[data-plan-row]')].find(el => el.dataset.planRow === id);
    if (row) {
      row.classList.add('plan-located');
      row.focus({preventScroll:true});
      row.scrollIntoView({block:'center',inline:'nearest'});
    } else showToast('当前复盘中没有这条计划，请核对日期或账户');
  } else if (params.get('view') === 'plans') {
    const section = byId('plan-section');
    section.tabIndex = -1;
    section.focus({preventScroll:true});
    section.scrollIntoView({block:'start'});
  } else if (requestedPlanCode) {
    requestAnimationFrame(() => {
      const planSec = byId('plan-section');
      if (planSec) {
        planSec.scrollIntoView({behavior: 'smooth', block: 'start'});
        planSec.classList.remove('pulse-highlight');
        void planSec.offsetWidth;
        planSec.classList.add('pulse-highlight');
      }
    });
  }
  const emptyFocusPlan = byId('empty-focus-plan');
  if (emptyFocusPlan) {
    emptyFocusPlan.onclick = () => {
      const inp = byId('pf-code');
      if (inp) {
        inp.scrollIntoView({behavior: 'smooth', block: 'center'});
        inp.focus();
      }
    };
  }

  const genReviewAiBtn = byId('gen-review-ai-btn');
  if (genReviewAiBtn) {
    genReviewAiBtn.onclick = async () => {
      const btn = genReviewAiBtn;
      const box = byId('review-wrap-box');
      const prevTxt = btn.textContent;
      btn.disabled = true;
      aiRequestInFlight += 1;
      btn.textContent = 'AI 正在撰写复盘…';
      try {
        const owner = currentUser;
        const revBody = {mode: currentMode, force: rev.market_wrap_source === 'ai'};
        let res;
        try {
          res = await api('/api/v2/ai/review', 'POST', revBody);
        } catch (firstErr) {
          if (!isAiQuotaOrUpstreamError(firstErr)) throw firstErr;
          res = await api('/api/v2/ai/review', 'POST', {...revBody, local_fallback: true});
        }
        if (!await currentAnalysisView(seq, owner, box)) return;
        if (res.ai_quota) syncAiQuota(res.ai_quota);
        if (res.ai_digest !== rev.ai_digest) {
          showToast('复盘依据已变化，正在重新核验。');
          renderRoute(true);
          return;
        }
        rev.market_wrap_source = res.source;
        box.innerHTML = renderAnalysisText(res);
        btn.textContent = '重新生成 AI 复盘';
        showToast(res.source === 'ai' ? 'AI 盘后复盘已更新' : '已按最新盘后数据刷新本地量化复盘摘要');
        box.scrollIntoView({behavior: 'smooth', block: 'nearest'});
      } catch (err) {
        if (!btn.isConnected || seq !== navGeneration) return;
        showToast(displayError(err));
        btn.textContent = prevTxt;
      } finally {
        aiRequestInFlight = Math.max(0, aiRequestInFlight - 1);
        if (btn.isConnected) btn.disabled = false;
      }
    };
  }

  let linkedPlanSnapCode = '';
  function setPlanSnapLink(snapId, snapCode, snapDate) {
    const hid = byId('pf-snap-id');
    const pill = byId('pf-snap-pill');
    if (!hid || !pill) return;
    if (snapId) {
      hid.value = String(snapId);
      linkedPlanSnapCode = normalizeCodeClient(snapCode);
      pill.textContent = `候选来源 ${snapDate || rev.trade_date} · ${linkedPlanSnapCode} · 制定 ${rev.trade_date} · 目标 ${rev.next_target_date}`;
      pill.hidden = false;
    } else {
      hid.value = '';
      linkedPlanSnapCode = '';
      pill.textContent = '';
      pill.hidden = true;
    }
  }

  let planPrefillLevels = null;
  let planTrigManuallyEdited = false;

  function suggestedPlanTrigger(dirVal, levels) {
    if (!levels) return '';
    if (dirVal === 'take_profit' || dirVal === 'buy_breakout') return levels.res || levels.sup || '';
    if (dirVal === 'stop_loss') return levels.stop || levels.sup || '';
    return levels.sup || '';
  }

  function syncPlanFormRules(fromDirChange = false) {
    const codeVal = byId('pf-code').value.trim();
    const dirVal = byId('pf-dir')?.value || 'buy_dip';
    if (linkedPlanSnapCode && normalizeCodeClient(codeVal) !== linkedPlanSnapCode) {
      setPlanSnapLink('', '', '');
    }
    if (planPrefillLevels && normalizeCodeClient(codeVal) !== normalizeCodeClient(planPrefillLevels.code)) {
      planPrefillLevels = null;
    }
    const pDigits = priceDigitsForCode(codeVal);
    const pStep = pDigits === 3 ? '0.001' : '0.01';
    const trigEl = byId('pf-trig');
    const stopEl = byId('pf-stop');
    const qtyEl = byId('pf-qty');
    if (trigEl) {
      trigEl.step = pStep;
      trigEl.min = pStep;
      if (fromDirChange && !planTrigManuallyEdited && planPrefillLevels) {
        const nextTrig = suggestedPlanTrigger(dirVal, planPrefillLevels);
        if (nextTrig) trigEl.value = Number(nextTrig).toFixed(pDigits);
      }
    }
    if (stopEl) { stopEl.step = pStep; stopEl.min = pStep; }
    if (qtyEl) {
      const qtyRule = planQtyConstraint(codeVal, dirVal);
      qtyEl.min = qtyRule.min;
      qtyEl.step = qtyRule.step;
      qtyEl.placeholder = isPlanBuyDirection(dirVal) ? `如 ${qtyRule.min}` : '选填';
    }
  }
  syncPlanFormRules(false);
  byId('pf-code').addEventListener('input', () => syncPlanFormRules(false));
  byId('pf-dir')?.addEventListener('change', () => syncPlanFormRules(true));
  byId('pf-trig')?.addEventListener('input', () => { planTrigManuallyEdited = true; });

  for (const fb of screen.querySelectorAll('[data-fill-plan]')) {
    fb.onclick = () => {
      const codeVal = fb.dataset.fillPlan;
      const pDigits = priceDigitsForCode(codeVal);
      byId('pf-code').value = codeVal;
      setPlanSnapLink(fb.dataset.snapId || '', codeVal, fb.dataset.snapDate || '');
      planPrefillLevels = {
        code: codeVal,
        sup: fb.dataset.sup || '',
        res: fb.dataset.res || '',
        stop: fb.dataset.stop || '',
      };
      planTrigManuallyEdited = false;
      syncPlanFormRules(false);
      const dirVal = byId('pf-dir')?.value || 'buy_dip';
      const initTrig = suggestedPlanTrigger(dirVal, planPrefillLevels);
      byId('pf-trig').value = initTrig ? Number(initTrig).toFixed(pDigits) : '';
      byId('pf-stop').value = fb.dataset.stop ? Number(fb.dataset.stop).toFixed(pDigits) : '';
      if (fb.hasAttribute('data-tour-focus')) return;
      byId('plan-section').scrollIntoView({behavior: 'smooth', block: 'start'});
      byId('pf-trig').focus();
    };
  }

  const pfErrorEl = byId('pf-error');
  const setPlanFormError = msg => {
    if (!pfErrorEl) return;
    if (msg) {
      pfErrorEl.textContent = msg;
      pfErrorEl.hidden = false;
    } else {
      pfErrorEl.textContent = '';
      pfErrorEl.hidden = true;
    }
  };
  byId('plan-form').addEventListener('input', () => setPlanFormError(''));
  byId('plan-form').onsubmit = async ev => {
    ev.preventDefault();
    const form = ev.currentTarget;
    const codeRaw = form.elements.code.value.trim();
    if (!codeRaw) {
      const msg = '请先填写股票代码（如 600519，或点击上方「填入计划」自动带入）';
      setPlanFormError(msg);
      showToast(msg);
      byId('pf-code')?.focus();
      return;
    }
    const targetDateVal = form.elements.target_date.value;
    if (!targetDateVal) {
      const msg = '请先选择目标执行日';
      setPlanFormError(msg);
      showToast(msg);
      form.elements.target_date?.focus();
      return;
    }
    setPlanFormError('');
    const submitBtn = form.querySelector('button[type="submit"]');
    submitBtn.disabled = true;
    try {
      const snapIdVal = byId('pf-snap-id')?.value.trim();
      const savedPlan = await api('/api/v2/plans', 'POST', {
        code: codeRaw,
        direction: form.elements.direction.value,
        target_date: targetDateVal,
        notify_on_hit: byId('pf-notify').checked,
        trigger_price: form.elements.trigger_price.value || null,
        stop_price: form.elements.stop_price.value || null,
        quantity: form.elements.quantity.value ? Number(form.elements.quantity.value) : null,
        rationale: form.elements.rationale.value.trim(),
        source_snapshot_id: snapIdVal ? Number(snapIdVal) : null,
      });
      if (seq !== navGeneration) return;
      invalidateDataCache();
      Onboarding.done('plan',codeRaw,savedPlan);
      showToast('已保存明日计划，下方可查看核验状态');
      navigateTo('review',{plan_id:savedPlan.plan_id});
    } catch (err) {
      if (seq !== navGeneration) return;
      const errMsg = displayError(err);
      setPlanFormError(errMsg);
      showToast(errMsg);
      if (submitBtn.isConnected) submitBtn.disabled = false;
    }
  };

  const setPlanRowDisabled = (btn, disabled) => {
    const rowBtns = Array.from(btn.closest('tr')?.querySelectorAll('button') || [btn]);
    for (const b of rowBtns) {
      if (!disabled && b.dataset.staticDisabled === '1') continue;
      if (b.isConnected) b.disabled = disabled;
    }
  };

  ActionCenter.bindRules(screen, seq);
  for (const ob of screen.querySelectorAll('[data-plan-order]')) {
    ob.onclick = async () => {
      if (!window.confirm('确认转为模拟委托？此操作独立于到价提醒，可能立即模拟成交。')) return;
      setPlanRowDisabled(ob, true);
      try {
        const res = await api('/api/v2/plans/order', 'POST', {plan_id: Number(ob.dataset.planOrder)});
        if (seq !== navGeneration) return;
        showToast(`已转为模拟委托 #${res.order.id}（${res.order.name} ${res.order.quantity}股 · ${res.order.status_label}）`);
        renderRoute(true);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        setPlanRowDisabled(ob, false);
      }
    };
  }

  for (const cb of screen.querySelectorAll('[data-plan-oco]')) {
    cb.onclick = async () => {
      if (!window.confirm('确认启用模拟条件委托？与到价提醒不同，命中条件可自动模拟成交。')) return;
      setPlanRowDisabled(cb, true);
      try {
        const res = await api('/api/v2/plans/order', 'POST', {plan_id: Number(cb.dataset.planOco), mode: 'oco'});
        if (seq !== navGeneration) return;
        if (Array.isArray(res.created) && res.created.length) {
          const labels = res.created.map(c => `${c.cond_type_label}@${c.trigger_price}`).join(' + ');
          const attStop = res.created[0].attached_stop_price;
          const tail = attStop ? `（成交后联动止损@${attStop}）` : '';
          showToast(`已挂入智能条件监控：${res.created[0].name}（${labels}）${tail}`);
        } else if (res.order) {
          showToast(res.attached_protection ? `已提交买单 #${res.order.id} 并自动附加止损保护单` : `已提交委托 #${res.order.id}`);
        }
        renderRoute(true);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        setPlanRowDisabled(cb, false);
      }
    };
  }

  for (const db of screen.querySelectorAll('[data-plan-del]')) {
    db.onclick = async () => {
      setPlanRowDisabled(db, true);
      try {
        await api('/api/v2/plans?' + new URLSearchParams({id: db.dataset.planDel}), 'DELETE');
        if (seq !== navGeneration) return;
        showToast('已删除该条计划');
        renderRoute(true);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        setPlanRowDisabled(db, false);
      }
    };
  }
}

/* ==================== 页面 4：模拟交易（手动实盘演练 + 条件单/OCO + 量化自动模拟舱 + 组合归因） ==================== */
function renderTradeModeBarHtml(activeTab, rightHtml, activeBotCount = null) {
  if (activeTab === 'analytics') {
    return `<div class="trade-mode-bar"><b>手动模拟盘 · 累计交易归因与当前持仓</b>
      <div class="gs-tools"><a class="v2-btn sm" href="#trade?tab=manual">← 返回手动模拟盘</a>
      <a class="v2-btn sm" href="#periodic?source=simulation">查看周月总结</a>${rightHtml}</div></div>`;
  }
  const books = [
    ['manual','🎯 手动模拟盘','用虚拟资金练习买卖和条件单'],
    ['quant','🤖 自动量化舱',activeBotCount ? `${activeBotCount} 个运行中 · 每套策略独立记账` : '回测规则，用独立模拟资金跟跑'],
    ['personal','📒 实盘交割记账','核对真实凭证，不合并模拟盈亏']
  ];
  const tailLink = activeTab === 'personal'
    ? '<a class="v2-btn sm" href="#periodic?source=personal">实盘周月复盘 →</a>'
    : '<a class="v2-btn sm" href="#trade?tab=analytics">模拟盘归因</a>';
  return `<div class="book-switch">
    <div class="trade-subnav" role="group" aria-label="选择账本">
      ${books.map(([id,name,note])=>`<button type="button" aria-pressed="${id === activeTab}" data-trade-tab="${escapeHtml(id)}">
        <b>${escapeHtml(name)}</b><small>${escapeHtml(note)}</small></button>`).join('')}
    </div>
    <div class="gs-tools">${rightHtml} ${tailLink}</div>
  </div>`;
}

function resolveTradeTab(params) {
  const explicit = params.get('tab');
  if (explicit === 'quant') return 'quant';
  if (explicit === 'analytics') return 'analytics';
  if (explicit === 'manual') return 'manual';
  if (params.has('code') || params.has('side')) return 'manual';
  return tradeTab === 'analytics' ? 'manual' : tradeTab;
}

function bindTradeModeBar(screen) {
  for (const btn of screen.querySelectorAll('[data-trade-tab]')) {
    btn.onclick = () => {
      if (btn.getAttribute('aria-pressed') === 'true') return;
      const rawT = btn.dataset.tradeTab;
      if (rawT === 'personal') {
        navigateTo('personal');
        return;
      }
      const next = rawT === 'quant' ? 'quant' : (rawT === 'analytics' ? 'analytics' : 'manual');
      const curParams = parseRoute().params;
      tradeTab = next;
      const nextParams = {tab: next};
      if (next === 'manual') {
        if (curParams.get('code')) nextParams.code = curParams.get('code');
        if (curParams.get('side')) nextParams.side = curParams.get('side');
      }
      navigateTo('trade', nextParams);
    };
  }
}

async function fetchQuantOverview(force = false) {
  if (force) {
    swrCache.delete('quant_overview');
  } else {
    const hit = readCache('quant_overview');
    const degraded = Boolean(
      hit?.data?.strategies?.some(s => s && (s.status === 'unavailable' || s.available === false))
      || hit?.data?.bots?.some(b => b && b.valuation_degraded)
    );
    if (hit && hit.fresh && !degraded) return hit.data;
  }
  return fetchCached('quant_overview', '/api/v2/quant/overview');
}

async function fetchTradeAnalytics(force = false) {
  if (!force) {
    const hit = readCache('trade_analytics');
    if (hit && hit.fresh) return hit.data;
  }
  return fetchCached('trade_analytics', '/api/v2/analytics');
}

function buildQuantPeriodPresets(span) {
  const presets = [
    {value: '', label: '全部可用区间'},
    {value: 'lb:242', label: '近 1 年（约 242 交易日）'},
  ];
  const sStart = span && typeof span.start === 'string' ? span.start : '';
  const sEnd = span && typeof span.end === 'string' ? span.end : '';
  if (sStart && sEnd) {
    const candidates = [
      ['2018-01-02', '2018-06-01', '2018 单边熊市至今'],
      ['2021-02-18', '2021-09-01', '2021–2023 熊市大考至今'],
      ['2025-01-02', '2025-04-01', '2025 年以来（结构主升至今）'],
      ['2026-01-05', '2026-03-15', '2026 年以来（高位震荡期）'],
    ];
    for (const [startDate, minEnd, label] of candidates) {
      if (sStart <= startDate && sEnd >= minEnd) {
        presets.push({value: `sd:${startDate}`, label});
      }
    }
  }
  return presets;
}

function evalQbtStaggerGate({launchEnabled, assetClass, rebalanceDays, initialCash}) {
  if (!launchEnabled) {
    return {enabled: false, reason: '请先完成当前参数的历史回测后再启动错峰 3 子舱'};
  }
  if (assetClass !== 'stock') {
    return {enabled: false, reason: '错峰 3 子舱仅适用于股票多因子轮动策略（ETF 轮动无需错峰）'};
  }
  if (!(Number(rebalanceDays || 0) >= 9)) {
    return {enabled: false, reason: '调仓周期须不少于 9 个交易日方可按 3 组错峰拆舱'};
  }
  if (!(Number(initialCash || 0) >= 500000)) {
    return {enabled: false, reason: '错峰 3 子舱启动需总本金不少于 50 万元，避免拆舱后高价龙头不足 1 手'};
  }
  return {enabled: true, reason: '将本金三等分，按 3 个错峰调仓周期原子启动 3 个自动模拟子舱，降低单一调仓日择时运气波动'};
}

function openQuantBacktestModal(strategyCard, pools, onBotCreated, useBudget = false, prefillCash = null) {
  const modal = byId('quant-bt-modal');
  const titleEl = byId('quant-bt-title');
  const bodyEl = byId('quant-bt-body');
  if (!modal || !titleEl || !bodyEl) return;

  const isEtf = strategyCard.asset_class === 'etf';
  const dp = strategyCard.default_params;
  const hasHistory = strategyCard.metrics?.universe_mode === 'pit_weekly';
  const researchPools = cachedQuantResearchPools.length
    ? cachedQuantResearchPools
    : (hasHistory ? ['hs300'] : []);
  function spanForPool(poolId) {
    if (isEtf) return cachedQuantResearchEtfSpan;
    // 新版即使返回空映射也以分池覆盖为准，只有旧版股票策略可用公共跨度。
    if (cachedQuantHasPoolSpans) return (poolId && cachedQuantResearchPoolSpans[poolId]) || null;
    return researchPools.includes(poolId) ? cachedQuantResearchSpan : null;
  }
  function periodOptionsHtml(presets) {
    return presets.map(p => `<option value="${escapeHtml(p.value)}">${escapeHtml(p.label)}</option>`).join('');
  }
  const periodPresets = buildQuantPeriodPresets(spanForPool(isEtf ? 'etf_core' : strategyCard.default_pool));
  titleEl.textContent = `${strategyCard.name} · 历史组合回测与调参`;

  const poolControlHtml = isEtf
    ? `<label class="v2-field"><span>标的池</span><input type="text" value="6大跨资产ETF" disabled></label>`
    : `
      <label class="v2-field">
        <span>股票池</span>
        <select id="qbt-pool">
          ${pools.map(p => `<option value="${escapeHtml(p.id)}"${p.id === strategyCard.default_pool ? ' selected' : ''}>${escapeHtml(p.label)}</option>`).join('')}
        </select>
      </label>
      <label class="v2-field" id="qbt-range">
        <span>回测选股范围</span>
        <select id="qbt-scope">
          <option value="">策略卡原区间</option>
          <option value="weekly">历史周名单 · 全池</option>
          <option value="active36">成交额前 36 + 持仓</option>
        </select>
      </label>
    `;

  const isResearchControl = strategyCard.shelf_tier === 'research_control';
  bodyEl.innerHTML = `
    <div class="bt-rule-note">${escapeHtml(strategyCard.rules_summary)}</div>
    <form id="qbt-form" class="q-param-grid" autocomplete="off">
      ${poolControlHtml}
      <label class="v2-field">
        <span>回测时间段</span>
        <select id="qbt-period">
          ${periodOptionsHtml(periodPresets)}
        </select>
      </label>
      <label class="v2-field">
        <span>初始资金 (万)</span>
        <input type="number" id="qbt-cash" min="1" max="10000" step="0.0001" value="100" required>
      </label>
      <label class="v2-field">
        <span>持仓只数</span>
        <input type="number" id="qbt-maxpos" min="1" max="${isEtf ? 5 : 15}" step="1" value="${escapeHtml(dp.max_positions)}">
      </label>
      <label class="v2-field">
        <span>调仓周期 (交易日)</span>
        <input type="number" id="qbt-rebal" min="1" max="60" step="1" value="${escapeHtml(dp.rebalance_days)}">
      </label>
      <label class="v2-field">
        <span>单票仓位上限 (%)</span>
        <input type="number" id="qbt-cap" min="10" max="100" step="1" value="${escapeHtml(dp.single_cap_pct)}">
      </label>
      <label class="v2-field">
        <span>硬止损线 (%)</span>
        <input type="number" id="qbt-stop" min="3" max="35" step="0.5" value="${escapeHtml(dp.stop_loss_pct)}">
      </label>
      ${strategyCard.id === 'steady_momentum' ? `
        <label class="v2-field">
          <span>动量窗口 (日)</span>
          <input type="number" id="qbt-lb" min="10" max="120" step="1" value="${escapeHtml(dp.lookback_days || 20)}">
        </label>
      ` : ''}
      ${strategyCard.id === 'rsrs_timing' ? `
        <label class="v2-field">
          <span>RSRS 买入阈值</span>
          <input type="number" id="qbt-bth" min="0.2" max="1.5" step="0.05" value="${escapeHtml(dp.buy_threshold)}">
        </label>
        <label class="v2-field">
          <span>RSRS 避险阈值</span>
          <input type="number" id="qbt-sth" min="-1.5" max="-0.2" step="0.05" value="${escapeHtml(dp.sell_threshold)}">
        </label>
      ` : ''}
      ${!isEtf ? `
      <div class="v2-field" style="align-content:end">
        <span>大盘风控过滤</span>
        <label style="display:flex;align-items:center;gap:6px;min-height:32px;font-size:12.5px;cursor:pointer">
          <input type="checkbox" id="qbt-mfilter" ${dp.market_filter ? 'checked' : ''} style="width:auto;min-height:auto">
          <span>弱市自动避险</span>
        </label>
      </div>
      <div class="v2-field" style="align-content:end">
        <span>赛道集中度保护</span>
        <label style="display:flex;align-items:center;gap:6px;min-height:32px;font-size:12.5px;cursor:pointer">
          <input type="checkbox" id="qbt-indcap" ${Number(dp.industry_cap_pct) > 0 && Number(dp.industry_cap_pct) < 100 ? 'checked' : ''} style="width:auto;min-height:auto">
          <span>单行业上限 35%</span>
        </label>
      </div>
      <div class="v2-field" style="align-content:end">
        <span>财报排雷保护</span>
        <label style="display:flex;align-items:center;gap:6px;min-height:32px;font-size:12.5px;cursor:pointer">
          <input type="checkbox" id="qbt-finguard" ${dp.financial_filter ? 'checked' : ''} style="width:auto;min-height:auto">
          <span>剔除业绩双杀与高债失血</span>
        </label>
      </div>
      <div class="v2-field" style="align-content:end">
        <span>组合回撤熔断</span>
        <label style="display:flex;align-items:center;gap:6px;min-height:32px;font-size:12.5px;cursor:pointer">
          <input type="checkbox" id="qbt-ddstop" ${Number(dp.max_drawdown_stop_pct) > 0 ? 'checked' : ''} style="width:auto;min-height:auto">
          <span>账户回撤超 15% 自动半仓刹车</span>
        </label>
      </div>
      ` : ''}
      <div class="qbt-budget">
        <span>试算本金</span>
        ${[20,50,100].map(n => `<button type="button" class="v2-btn sm" data-qbt-cash="${n}">${n} 万</button>`).join('')}
        <small id="qbt-budget-origin"></small>
        <small id="qbt-scope-hint"></small>
      </div>
    </form>
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px">
      <div class="qbt-action-row">
        <button type="button" class="v2-btn sm" id="qbt-run-btn">运行历史回测</button>
        <button type="button" class="v2-btn sm primary" id="qbt-launch-btn">以此参数启动自动模拟舱</button>
        <button type="button" class="v2-btn sm" id="qbt-stagger-btn" disabled title="请先完成当前参数的历史回测后再启动错峰 3 子舱">错峰 3 子舱启动（≥50万）</button>
      </div>
      <span id="qbt-meta-hint" style="font-size:11.5px;color:var(--text-sub)">收盘后出信号，下一交易日开盘模拟成交，计入模拟税费和万分之五滑点</span>
    </div>
    <div id="qbt-stagger-confirm-note" class="status-notice-banner" hidden style="margin-bottom:10px"></div>
    <div id="qbt-result" role="region" aria-label="历史回测结果" tabindex="0"></div>
  `;

  openModalEl(modal, byId('quant-bt-close'));
  if (isResearchControl) {
    const lb0 = byId('qbt-launch-btn');
    if (lb0) {
      lb0.disabled = true;
      lb0.textContent = '仅供研究对照（已禁建舱）';
      lb0.title = '历史实证为高磨损负期望研究对照策略，已禁止创建模拟舱';
    }
  }
  const qbtForm = byId('qbt-form');
  const cashField = byId('qbt-cash');
  const scope = byId('qbt-scope');
  const pool = byId('qbt-pool');
  const period = byId('qbt-period');
  if (useBudget) {
    cashField.value = (Tonight.amount() ?? 500000) / 10000;
    if (scope && researchPools.includes(pool.value)) scope.value = 'active36';
  } else if (prefillCash !== null && Number.isFinite(Number(prefillCash)) && Number(prefillCash) > 0) {
    cashField.value = Number(prefillCash) / 10000;
  }
  for (const field of qbtForm.querySelectorAll('input[type=number]')) field.required = true;
  function syncBudget() {
    const amount = cashField.valueAsNumber * 10000;
    const cap = byId('qbt-cap').valueAsNumber;
    const origin = Tonight.amount() === null ? '' :
      `今晚先看本金 ${fmtMoney(Tonight.amount())}，单只上限 ${Tonight.percent()}%。`;
    byId('qbt-budget-origin').textContent = cashField.validity.valid && byId('qbt-cap').validity.valid
      ? origin + `本次回测用 ${fmtMoney(amount)}，单票上限 ${cap}%，按策略分配。` : '请先核对本金和单票上限。';
    for (const button of qbtForm.querySelectorAll('[data-qbt-cash]')) {
      button.setAttribute('aria-pressed', String(Number(button.dataset.qbtCash) === cashField.valueAsNumber));
    }
    if (!isEtf && pool) {
      const presets = buildQuantPeriodPresets(spanForPool(pool.value));
      const values = presets.map(p => p.value);
      if (Array.from(period.options, o => o.value).join('|') !== values.join('|')) {
        const selected = period.value;
        period.innerHTML = periodOptionsHtml(presets);
        period.value = values.includes(selected) ? selected : '';
      }
    }
    if (!scope) return;
    scope.disabled = !researchPools.includes(pool.value);
    byId('qbt-range').hidden = scope.disabled;
    byId('qbt-scope-hint').textContent = (scope.disabled || (!hasHistory && !scope.value)) ? '' :
      (scope.value ? '保持参数不变，切换两种历史范围重跑可并排比较。' : '保留原回测区间，可能包含周名单启用前的空仓期。') +
      '回测用历史估值与万分之五滑点。自动舱按当时行情筛选活跃股和持仓，用次日开盘原价模拟。切换范围只影响回测。';
  }
  for (const button of qbtForm.querySelectorAll('[data-qbt-cash]')) {
    button.onclick = () => {
      cashField.value = button.dataset.qbtCash;
      cashField.dispatchEvent(new Event('input', {bubbles:true}));
    };
  }
  syncBudget();
  let qbtReqSeq = 0;
  let testedConfig = null;
  let comparisonKey = null;
  const comparison = new Map();
  let staggerArmedKey = '';
  let staggerArmTimer = null;

  function resetStaggerConfirm() {
    staggerArmedKey = '';
    if (staggerArmTimer) {
      clearTimeout(staggerArmTimer);
      staggerArmTimer = null;
    }
    const staggerBtn = byId('qbt-stagger-btn');
    if (staggerBtn && staggerBtn.dataset.staggerConfirm === '1') {
      staggerBtn.dataset.staggerConfirm = '0';
      staggerBtn.classList.remove('primary');
      staggerBtn.textContent = '错峰 3 子舱启动（≥50万）';
    }
    const noteEl = byId('qbt-stagger-confirm-note');
    if (noteEl) {
      noteEl.hidden = true;
      noteEl.textContent = '';
    }
  }

  function syncStaggerBtn() {
    resetStaggerConfirm();
    const staggerBtn = byId('qbt-stagger-btn');
    const launchBtn = byId('qbt-launch-btn');
    if (!staggerBtn) return;
    const gate = evalQbtStaggerGate({
      launchEnabled: Boolean(launchBtn && !launchBtn.disabled && testedConfig),
      assetClass: strategyCard.asset_class,
      rebalanceDays: testedConfig?.params?.rebalance_days,
      initialCash: testedConfig?.initial_cash,
    });
    staggerBtn.disabled = !gate.enabled;
    staggerBtn.title = gate.reason;
  }

  function compareRanges(bt, range, config) {
    if (!range || !bt.research_revision) return '';
    const key = JSON.stringify([config, bt.research_revision, bt.period_start, bt.period_end,
      bt.trading_days, bt.fee_version, bt.slippage_bps, bt.benchmark_code]);
    if (comparisonKey !== key) comparison.clear();
    comparisonKey = key;
    comparison.set(range, {gain:bt.total_return_pct, drawdown:bt.max_drawdown_pct, count:bt.trade_count});
    if (comparison.size < 2) return '';
    return `<div class="qbt-pair" aria-label="同本金同区间对照">
      <span>选股范围</span><span>累计收益</span><span>最大回撤</span><span>成交</span>
      ${['weekly','active36'].map(id => {
        const row = comparison.get(id);
        return `<b>${id === 'weekly' ? '全池' : '前 36 + 持仓'}</b>
          <strong class="${signClass(row.gain)}">${escapeHtml(fmtPct(row.gain))}</strong>
          <span>${escapeHtml(fmtNum(row.drawdown))}%</span><span>${escapeHtml(row.count)} 笔</span>`;
      }).join('')}
    </div>`;
  }
  let manualDirty = false;
  modalCloseHooks.set(modal, () => {
    ++qbtReqSeq;
    if (manualDirty && onBotCreated) onBotCreated();
  });

  function collectCfg() {
    const mfilterEl = byId('qbt-mfilter');
    const params = {
      max_positions: parseInt(byId('qbt-maxpos').value, 10),
      rebalance_days: parseInt(byId('qbt-rebal').value, 10),
      single_cap_pct: parseFloat(byId('qbt-cap').value),
      stop_loss_pct: parseFloat(byId('qbt-stop').value),
      market_filter: mfilterEl ? Boolean(mfilterEl.checked) : Boolean(dp.market_filter),
    };
    const lbEl = byId('qbt-lb');
    if (lbEl) params.lookback_days = parseInt(lbEl.value, 10);
    const bthEl = byId('qbt-bth');
    if (bthEl) params.buy_threshold = parseFloat(bthEl.value);
    const sthEl = byId('qbt-sth');
    if (sthEl) params.sell_threshold = parseFloat(sthEl.value);
    const indCapEl = byId('qbt-indcap');
    if (indCapEl && indCapEl.checked) params.industry_cap_pct = 35;
    const finGuardEl = byId('qbt-finguard');
    if (finGuardEl && finGuardEl.checked) params.financial_filter = true;
    const ddStopEl = byId('qbt-ddstop');
    if (ddStopEl && ddStopEl.checked) params.max_drawdown_stop_pct = 15;
    return {
      strategy_id: strategyCard.id,
      pool: isEtf ? 'etf_core' : byId('qbt-pool').value,
      initial_cash: Math.round(cashField.valueAsNumber * 10000),
      params,
    };
  }

  async function runBt(focusResult = false) {
    if (qbtForm && !qbtForm.reportValidity()) return;
    const myReq = ++qbtReqSeq;
    testedConfig = null;
    const config = collectCfg();
    const range = scope && !scope.disabled ? scope.value : '';
    const periodVal = byId('qbt-period')?.value || '';
    const reqPayload = range ? {...config, universe_mode: range} : {...config};
    if (periodVal.startsWith('lb:')) {
      reqPayload.lookback_days = parseInt(periodVal.slice(3), 10);
    } else if (periodVal.startsWith('sd:')) {
      reqPayload.start_date = periodVal.slice(3);
      const span = spanForPool(config.pool);
      if (span?.start && span.end) reqPayload.end_date = span.end;
    }
    const resBox = byId('qbt-result');
    const runBtn = byId('qbt-run-btn');
    const launchBtn = byId('qbt-launch-btn');
    if (launchBtn) launchBtn.disabled = true;
    syncStaggerBtn();
    resBox.dataset.outcome = 'pending';
    runBtn.textContent = '回测计算中…';
    resBox.innerHTML = '<div style="padding:20px 0;text-align:center;color:var(--text-sub);font-size:13px">正在历史真实行情库上逐日撮合推演…</div>';
    // 手动重跑时在禁用按钮前移交焦点，异步响应不打断用户后续操作。
    if (focusResult) resBox.focus();
    runBtn.disabled = true;
    try {
      const bt = await api('/api/v2/quant/backtest', 'POST', reqPayload);
      if (myReq !== qbtReqSeq || modal.hidden) return;
      if (range && bt.universe_mode !== (range === 'weekly' ? 'pit_weekly' : 'pit_active36')) {
        throw new Error('回测选股范围与选择不一致，请刷新重试。');
      }
      const incompleteOpen = Boolean(bt.incomplete_open_evidence);
      const emptySignalText = bt.signals_blocked || incompleteOpen
        ? '目标日开盘证据待核验，暂停生成新信号'
        : '当前处于择时避险空仓状态，暂无买入信号';
      const openWarning = incompleteOpen
        ? '<div class="q-regime-note" role="alert" style="margin-bottom:10px;border-left:3px solid var(--up-c);color:var(--up-c);font-size:13px"><b>历史区间内存在缺失的目标日开盘证据，部分调仓未能按完整开盘依据核验；补齐行情前暂不开放按此结果直接跟单或启动自动模拟舱。</b></div>'
        : '';
      const sigRows = (bt.current_signals || []).map(sig => `
        <tr>
          <td class="bt-tgt-sym"><a href="#watch?code=${escapeHtml(encodeURIComponent(sig.code))}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(sig.name)}</a> <small class="flat">${escapeHtml(sig.code)}</small></td>
          <td class="bt-tgt-px" data-label="参考价">${escapeHtml(fmtNum(sig.price, priceDigitsForCode(sig.code)))}</td>
          <td class="bt-tgt-wt" data-label="目标权重"><b>${escapeHtml(fmtNum(sig.target_weight_pct, 1))}%</b></td>
          <td class="bt-tgt-reason" data-label="入选依据" style="font-size:12px;color:var(--text-sub)">${escapeHtml(sig.reason)}</td>
          <td class="bt-tgt-act">${incompleteOpen
            ? '<span class="flat">开盘证据待补齐</span>'
            : `<button type="button" class="v2-btn sm" data-q-copy="${escapeHtml(sig.code)}" data-q-w="${escapeHtml(sig.target_weight_pct)}">手动模拟跟单</button>`}</td>
        </tr>
      `).join('');

      const tradeRows = (bt.recent_trades || []).slice(0, 24).map(tr => `
        <tr>
          <td>${escapeHtml(tr.trade_date)}</td>
          <td><b>${escapeHtml(tr.name)}</b> <small class="flat">${escapeHtml(tr.code)}</small></td>
          <td><span class="pill ${tr.side === 'buy' ? 'bull' : 'bear'}">${tr.side === 'buy' ? '买入' : '卖出'}</span></td>
          <td>${escapeHtml(tr.quantity)}</td>
          <td>${escapeHtml(fmtNum(tr.price, priceDigitsForCode(tr.code)))}</td>
          <td class="${tr.pnl !== null ? signClass(tr.pnl) : ''}">${escapeHtml(tr.pnl !== null ? (tr.pnl > 0 ? '+' : '') + fmtNum(tr.pnl) : '—')}</td>
          <td style="font-size:11.5px;color:var(--text-sub)">${escapeHtml(tr.reason)}</td>
        </tr>
      `).join('');

      const startNote = reqPayload.start_date && bt.period_start > reqPayload.start_date
        ? `<br>（请求自 ${escapeHtml(reqPayload.start_date)} 起算，按指标预热与有效行情实际自 ${escapeHtml(bt.period_start)} 起算）`
        : '';
      const stStress = bt.slippage_stress && typeof bt.slippage_stress === 'object' ? bt.slippage_stress : null;
      let stressLine = stStress && isFiniteQuantNum(stStress.total_return_pct)
        ? `<br>滑点压力测试（扩至万 ${escapeHtml(fmtNum(stStress.slippage_bps, 0))}）：累计收益 <b class="${signClass(stStress.total_return_pct)}">${escapeHtml(fmtPct(stStress.total_return_pct))}</b>，较万 ${escapeHtml(fmtNum(bt.slippage_bps, 0))} 衰减 ${escapeHtml(fmtNum(stStress.return_drop_pct, 2))} 个百分点，最大回撤 -${escapeHtml(fmtNum(stStress.max_drawdown_pct))}%`
        : '';
      if (stStress?.incomplete_open_evidence) {
        stressLine = (stressLine || '<br>滑点压力测试') + '（含不完整开盘证据）';
      }
      const headwindLine = bt.recent_headwind
        ? `<br><span class="pill watch">近期风格逆风</span> 近 60 交易日相对基准超额 ${escapeHtml(isFiniteQuantNum(bt.recent_60d_excess_pct) ? fmtExcess(bt.recent_60d_excess_pct) + ' 个百分点' : '—')}，建议先小仓或观察确认节奏。`
        : '';
      const indCapPct = bt.params && Number(bt.params.industry_cap_pct) > 0 && Number(bt.params.industry_cap_pct) < 100
        ? Number(bt.params.industry_cap_pct)
        : null;
      const indCapLine = indCapPct !== null
        ? (bt.industry_cap_historical_covered
            ? `<br>赛道集中度保护（单行业上限 ${escapeHtml(fmtNum(indCapPct, 0))}%）：历史回测共触发控仓 ${escapeHtml(bt.industry_cap_applied_count || 0)} 次，超限部分保留现金。`
            : `<br>赛道集中度保护（单行业上限 ${escapeHtml(fmtNum(indCapPct, 0))}%）：历史研究库未收录逐日历史行业分类，为防回看偏差，历史回测未猜测行业；该上限会在最新选股信号及自动模拟舱按当日真实行业自动生效。`)
        : '';
      const finGuardOn = Boolean(bt.params && bt.params.financial_filter);
      const finCoverage = isFiniteQuantNum(bt.financial_filter_covered_count) && isFiniteQuantNum(bt.financial_filter_evaluated_count)
        ? `核验 ${escapeHtml(bt.financial_filter_covered_count)}/${escapeHtml(bt.financial_filter_evaluated_count)} 股次可判定财报，`
        : '';
      const finGuardLine = finGuardOn
        ? (bt.financial_filter_historical_covered
            ? `<br>财报排雷保护（剔除业绩双杀与高债失血）：历史回测调仓共${finCoverage}剔除高危标的 ${escapeHtml(bt.financial_filter_excluded_count || 0)} 股次（金融行业自动豁免高负债规则）。`
            : '<br>财报排雷保护（剔除业绩双杀与高债失血）：当前历史面板缺少可判定的逐期披露财报，为防前视偏差未做历史猜测；仅在本地研究库或带有效披露日的行情源覆盖近 240 日财报时，最新信号与自动模拟舱才会执行排雷。')
        : '';

      resBox.innerHTML = `
        ${openWarning}
        <p class="qbt-capital">模拟本金 <b>${escapeHtml(fmtMoney(config.initial_cash))}</b>
          ${bt.final_equity != null ? ` → 期末 <b>${escapeHtml(fmtMoney(bt.final_equity))}</b>` : ''}
          <span>${escapeHtml(bt.period_start)} 至 ${escapeHtml(bt.period_end)}</span></p>
        ${compareRanges(bt, range, config)}
        <div class="q-kpi-6" style="margin-bottom:12px">
          <div class="q-kpi-cell"><span>累计收益</span><strong class="${signClass(bt.total_return_pct)}">${escapeHtml(fmtPct(bt.total_return_pct))}</strong></div>
          <div class="q-kpi-cell"><span>年化收益</span><strong class="${signClass(bt.annual_return_pct)}">${escapeHtml(fmtPct(bt.annual_return_pct))}</strong></div>
          <div class="q-kpi-cell"><span>区间累计超额（较 510300）</span><strong class="${signClass(bt.excess_return_pct)}">${escapeHtml(isFiniteQuantNum(bt.excess_return_pct) ? fmtExcess(bt.excess_return_pct) + ' 个百分点' : '—')}<small class="flat" style="display:block;font-size:11px;font-weight:500">${escapeHtml(bt.period_start)}~${escapeHtml(bt.period_end)} · 累计 ${escapeHtml(fmtQuantPct(bt.total_return_pct))} vs ETF ${escapeHtml(fmtQuantPct(bt.benchmark_return_pct))}</small></strong></div>
          <div class="q-kpi-cell"><span>最大回撤</span><strong class="down">-${escapeHtml(fmtNum(bt.max_drawdown_pct))}%</strong></div>
          <div class="q-kpi-cell"><span>夏普比率</span><strong>${escapeHtml(fmtNum(bt.sharpe_ratio, 2))}</strong></div>
          <div class="q-kpi-cell"><span>胜率 / 笔数</span><strong>${escapeHtml(fmtNum(bt.win_rate_pct, 1))}% · ${escapeHtml(bt.trade_count)}笔</strong></div>
        </div>
        <div class="universe-prov-bar">
          ${bt.universe_mode === 'pit_weekly' ? `<span>${range === 'weekly' ? '有效名单起算' : '策略卡原区间'}</span>` : ''}
          <span class="pill ${['pit_weekly','pit_active36'].includes(bt.universe_mode) ? 'bull' : (bt.has_survivorship_bias ? 'watch' : 'neutral')}">${escapeHtml(bt.universe_label || (bt.universe_mode === 'pit_weekly' ? '沪深300历史周名单' : '当前活跃股近似回看'))}</span>
          ${bt.covered_symbol_count ? `<span>行情库覆盖 <b>${escapeHtml(bt.covered_symbol_count)}</b> 只</span>` : ''}
          <span>数据源 <code>${escapeHtml(bt.data_source === 'research_sqlite' ? '本地历史研究库' : (bt.data_source === 'research_pg' ? '历史研究库' : (bt.data_source || '')))}</code></span>
        </div>
        <div class="q-regime-note" style="margin-bottom:10px">
          ${escapeHtml(bt.trading_days)} 个交易日 · ${escapeHtml(bt.pool_label)} · 年化换手 ${escapeHtml(fmtNum(bt.annual_turnover_pct, 0))}%${isFiniteQuantNum(bt.total_fees) ? ` · 累计模拟税费 ${escapeHtml(fmtMoney(bt.total_fees))}` : ''} · 当前状态：${escapeHtml(bt.regime_note)}
          ${startNote}
          ${stressLine}
          ${headwindLine}
          ${indCapLine}
          ${finGuardLine}
          <br>沿用模拟成交日对应的费用版本。选股实验室统一用现行费用重算，历史结果可能有差异。
        </div>
        ${renderDualCurveSvg(bt.equity_curve, 'strategy_return_pct', 'benchmark_return_pct', bt.strategy_name, '沪深300ETF（510300）')}
        <div class="bt-section-h">${escapeHtml(bt.period_end)} 回测目标（共 ${(bt.current_signals || []).length} 只）${incompleteOpen ? '' : ' · 手动跟单按手动账户资产另算'}</div>
        <div class="v2-table-wrap">
          <table class="v2-table bt-target-table">
            <thead><tr><th>标的</th><th>参考价</th><th>目标权重</th><th>入选依据</th><th>跟单</th></tr></thead>
            <tbody>${sigRows || `<tr><td colspan="5" style="text-align:center;color:var(--text-sub);padding:16px">${emptySignalText}</td></tr>`}</tbody>
          </table>
        </div>
        <div class="bt-section-h">历史调仓执行明细（展示最近 ${Math.min(24, (bt.recent_trades || []).length)} 笔，共 ${escapeHtml(bt.trade_count)} 笔）</div>
        <div class="v2-table-wrap">
          <table class="v2-table">
            <thead><tr><th>成交日</th><th>标的</th><th>方向</th><th>股数</th><th>成交价</th><th>已实现盈亏</th><th>执行理由</th></tr></thead>
            <tbody>${tradeRows || '<tr><td colspan="7" style="text-align:center;color:var(--text-sub);padding:16px">区间内暂无调仓成交记录</td></tr>'}</tbody>
          </table>
        </div>
      `;

      if (incompleteOpen) {
        resBox.dataset.outcome = 'incomplete';
        return;
      }
      for (const cb of resBox.querySelectorAll('[data-q-copy]')) {
        cb.onclick = () => {
          const weight = Number(cb.dataset.qW);
          if (!Number.isFinite(weight) || weight <= 0) {
            showToast('缺少有效的目标权重，无法跟单');
            return;
          }
          openQuantCopyConfirmDialog({
            triggerEl: cb,
            reqPayload: {
              code: cb.dataset.qCopy,
              side: 'buy',
              weight_pct: weight,
              strategy_name: strategyCard.name,
              source_kind: 'backtest',
              source_label: strategyCard.name,
              source_date: bt.period_end,
              reference_capital: config.initial_cash,
            },
            onSuccess: ordRes => {
              invalidateDataCache();
              manualDirty = true;
              showToast(`已跟单到手动账户：${ordRes.order.name} ${ordRes.order.quantity}股（${ordRes.order.status_label}${ordRes.replayed ? ' · 已去重' : ''}）`);
            },
          });
        };
      }
      testedConfig = config;
      resBox.dataset.outcome = 'ready';
    } catch (err) {
      if (myReq !== qbtReqSeq || modal.hidden) return;
      resBox.dataset.outcome = 'failed';
      resBox.innerHTML = `<p role="alert" style="color:var(--up-c);font-size:13px">${escapeHtml(displayError(err))}</p>`;
      if (range) {
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'v2-btn sm';
        retry.id = 'qbt-use-original';
        retry.textContent = '保留本金，改用策略卡原区间重跑';
        retry.onclick = () => {
          scope.value = '';
          syncBudget();
          runBt(true);
        };
        resBox.append(retry);
      }
    } finally {
      if (myReq === qbtReqSeq) {
        if (runBtn.isConnected) {
          runBtn.disabled = false;
          runBtn.textContent = '运行历史回测';
        }
        if (launchBtn?.isConnected) launchBtn.disabled = isResearchControl || resBox.dataset.outcome !== 'ready';
        syncStaggerBtn();
      }
    }
  }

  if (qbtForm) {
    qbtForm.oninput = () => {
      ++qbtReqSeq;
      testedConfig = null;
      syncBudget();
      byId('qbt-launch-btn').disabled = true;
      syncStaggerBtn();
      byId('qbt-run-btn').disabled = false;
      byId('qbt-run-btn').textContent = '运行历史回测';
      const result = byId('qbt-result');
      result.dataset.outcome = 'changed';
      result.textContent = '参数已修改。请重新回测，再确认是否启动。';
    };
    qbtForm.onsubmit = ev => {
      ev.preventDefault();
      runBt();
    };
  }
  byId('qbt-run-btn').onclick = () => runBt(true);
  byId('qbt-launch-btn').onclick = async () => {
    if (qbtForm && !qbtForm.reportValidity()) return;
    if (!testedConfig || qbtForm.inert || JSON.stringify(collectCfg()) !== JSON.stringify(testedConfig)) return;
    const btn = byId('qbt-launch-btn');
    const runBtn = byId('qbt-run-btn');
    const staggerBtn = byId('qbt-stagger-btn');
    btn.disabled = true;
    if (runBtn) runBtn.disabled = true;
    if (staggerBtn) staggerBtn.disabled = true;
    btn.textContent = '正在建立策略舱…';
    const config = testedConfig;
    const launchSeq = qbtReqSeq;
    qbtForm.inert = true;
    try {
      const bot = await api('/api/v2/quant/bots', 'POST', config);
      invalidateDataCache();
      // 请求期间用户可能已关闭并打开另一套策略，旧请求不能关闭新弹窗。
      if (launchSeq !== qbtReqSeq || !qbtForm.isConnected || modal.hidden) return;
      manualDirty = false;
      modalCloseHooks.delete(modal);
      closeQuantBacktestModal();
      showToast(`已启动自动策略舱「${bot.name}」，待执行 ${bot.pending_signals.length} 条信号`);
      if (onBotCreated) onBotCreated(bot);
    } catch (err) {
      if (launchSeq !== qbtReqSeq || !qbtForm.isConnected || modal.hidden) return;
      showToast(displayError(err));
      btn.disabled = false;
      if (runBtn) runBtn.disabled = false;
      btn.textContent = '以此参数启动自动模拟舱';
      syncStaggerBtn();
    } finally {
      qbtForm.inert = false;
    }
  };
  const staggerBtnEl = byId('qbt-stagger-btn');
  if (staggerBtnEl) {
    staggerBtnEl.onclick = async () => {
      if (qbtForm && !qbtForm.reportValidity()) return;
      if (!testedConfig || qbtForm.inert || JSON.stringify(collectCfg()) !== JSON.stringify(testedConfig)) return;
      const launchBtn = byId('qbt-launch-btn');
      const gate = evalQbtStaggerGate({
        launchEnabled: Boolean(launchBtn && !launchBtn.disabled && testedConfig),
        assetClass: strategyCard.asset_class,
        rebalanceDays: testedConfig?.params?.rebalance_days,
        initialCash: testedConfig?.initial_cash,
      });
      if (!gate.enabled) {
        showToast(gate.reason);
        return;
      }
      const cfgKey = JSON.stringify(testedConfig);
      const stepDays = Math.max(3, Math.floor(Number(testedConfig.params?.rebalance_days || 9) / 3));
      const perCap = Number(testedConfig.initial_cash || 0) / 3;
      const perWan = (perCap / 10000).toFixed(1).replace(/\.0$/, '');
      if (staggerBtnEl.dataset.staggerConfirm !== '1' || staggerArmedKey !== cfgKey) {
        staggerArmedKey = cfgKey;
        staggerBtnEl.dataset.staggerConfirm = '1';
        staggerBtnEl.classList.add('primary');
        staggerBtnEl.textContent = `确认拆 3 舱（每舱约 ${perWan}万 · 错开 ${stepDays} 日）`;
        const noteEl = byId('qbt-stagger-confirm-note');
        if (noteEl) {
          noteEl.textContent = `二次确认：将用独立量化模拟资金新建 3 个子舱（每舱约 ${fmtMoney(perCap)}），每隔 ${stepDays} 个交易日轮流换仓，避免单日买在波动高点；再次点击上方按钮正式启动。`;
          noteEl.hidden = false;
        }
        if (staggerArmTimer) clearTimeout(staggerArmTimer);
        staggerArmTimer = setTimeout(() => {
          if (staggerBtnEl.isConnected && !staggerBtnEl.disabled) resetStaggerConfirm();
        }, 8000);
        return;
      }
      resetStaggerConfirm();
      const runBtn = byId('qbt-run-btn');
      staggerBtnEl.disabled = true;
      if (launchBtn) launchBtn.disabled = true;
      if (runBtn) runBtn.disabled = true;
      staggerBtnEl.textContent = '正在建立 3 个错峰子舱…';
      const config = testedConfig;
      const launchSeq = qbtReqSeq;
      qbtForm.inert = true;
      try {
        const res = await api('/api/v2/quant/bots/staggered', 'POST', {
          strategy_id: config.strategy_id,
          pool: config.pool,
          initial_cash: config.initial_cash,
          params: config.params,
        });
        invalidateDataCache();
        if (launchSeq !== qbtReqSeq || !qbtForm.isConnected || modal.hidden) return;
        manualDirty = false;
        modalCloseHooks.delete(modal);
        closeQuantBacktestModal();
        const actualStepDays = Number(res?.step_days) || stepDays;
        showToast(`已启动 3 个分批错峰子舱（每舱约 ${perWan}万，间隔 ${actualStepDays} 个交易日轮流调仓）`);
        if (onBotCreated) onBotCreated(res);
      } catch (err) {
        if (launchSeq !== qbtReqSeq || !qbtForm.isConnected || modal.hidden) return;
        showToast(displayError(err));
        if (runBtn) runBtn.disabled = false;
        if (launchBtn) launchBtn.disabled = false;
        staggerBtnEl.textContent = '错峰 3 子舱启动（≥50万）';
        syncStaggerBtn();
      } finally {
        qbtForm.inert = false;
      }
    };
  }

  runBt();
  if (useBudget && !matchMedia('(pointer:coarse)').matches) cashField.focus({preventScroll:true});
}

let quantCopyDialogSeq = 0;
let quantCopyPreviewTimer = null;

function clearQuantCopyPreviewTimer() {
  if (quantCopyPreviewTimer !== null) {
    clearInterval(quantCopyPreviewTimer);
    quantCopyPreviewTimer = null;
  }
}

function closeQuantCopyDialog() {
  ++quantCopyDialogSeq;
  clearQuantCopyPreviewTimer();
  const dlg = byId('quant-copy-dialog');
  if (dlg && dlg.open) {
    dlg.close();
  }
  const bodyEl = byId('qcopy-body');
  if (bodyEl) bodyEl.innerHTML = '';
}

function ensureQuantCopyDialog() {
  let dlg = byId('quant-copy-dialog');
  if (dlg) return dlg;
  dlg = document.createElement('dialog');
  dlg.id = 'quant-copy-dialog';
  dlg.setAttribute('aria-labelledby', 'qcopy-title');
  dlg.style.cssText = 'border:0;background:transparent;padding:12px;margin:auto;width:min(564px,100vw);max-width:100vw;max-height:100dvh;box-sizing:border-box;overflow:visible';
  dlg.innerHTML = `
    <div class="v2-modal compact" style="width:100%;box-sizing:border-box">
      <div class="v2-modal-head">
        <h2 id="qcopy-title">确认手动模拟跟单</h2>
        <button type="button" class="v2-icon-btn" id="qcopy-close" aria-label="取消跟单">✕</button>
      </div>
      <div id="qcopy-body"></div>
    </div>
  `;
  document.body.appendChild(dlg);
  return dlg;
}

function openQuantCopyConfirmDialog({reqPayload, triggerEl = null, onSuccess = null}) {
  const dlg = ensureQuantCopyDialog();
  const titleEl = byId('qcopy-title');
  const bodyEl = byId('qcopy-body');
  const closeBtn = byId('qcopy-close');
  if (!dlg || !bodyEl) return;

  ++quantCopyDialogSeq;
  clearQuantCopyPreviewTimer();
  let submitting = false;
  let currentPreview = null;

  const closeDialog = () => {
    submitting = false;
    currentPreview = null;
    closeQuantCopyDialog();
    if (triggerEl && triggerEl.isConnected && typeof triggerEl.focus === 'function') {
      triggerEl.focus();
    }
  };

  if (closeBtn) closeBtn.onclick = closeDialog;
  dlg.oncancel = ev => {
    ev.preventDefault();
    ev.stopPropagation();
    closeDialog();
  };
  dlg.onkeydown = ev => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      closeDialog();
    }
  };
  dlg.onclick = ev => {
    if (ev.target === dlg) closeDialog();
  };

  if (!dlg.open) dlg.showModal();

  async function loadPreview(staleNotice = '') {
    const reqSeq = ++quantCopyDialogSeq;
    clearQuantCopyPreviewTimer();
    currentPreview = null;
    submitting = false;
    dlg.dataset.state = 'loading';
    if (titleEl) titleEl.textContent = '确认手动模拟跟单';
    bodyEl.innerHTML = `
      ${staleNotice ? `<div class="q-regime-note" role="alert" data-qcopy-stale="1" style="margin-bottom:10px;border-left:3px solid var(--watch-c, #d97706)"><b>需复核：</b>${escapeHtml(staleNotice)}</div>` : ''}
      <div style="padding:18px 0;text-align:center;color:var(--text-sub);font-size:13px">正在按手动模拟盘当前可用现金与实时报价试算…</div>
      <div class="v2-modal-foot">
        <span></span>
        <button type="button" class="v2-btn sm" id="qcopy-cancel">取消</button>
      </div>
    `;
    const cancelPending = byId('qcopy-cancel');
    if (cancelPending) cancelPending.onclick = closeDialog;

    try {
      const pv = await api('/api/v2/quant/copy-order/preview', 'POST', reqPayload);
      if (reqSeq !== quantCopyDialogSeq || !dlg.open) return;
      currentPreview = pv;
      dlg.dataset.state = pv.can_submit ? 'ready' : 'blocked';
      const src = pv.source || {};
      const ta = pv.target_account || {};
      const ex = pv.existing_position || {};
      const srcKindLabel = src.kind === 'backtest' ? '回测结果' : (src.kind === 'bot' ? '策略舱持仓' : '量化信号');
      const pxDigits = pv.price_digits || priceDigitsForCode(pv.code);
      if (titleEl) titleEl.textContent = `确认手动模拟${pv.side_label} · ${pv.name}`;

      let weightSummary = '指定股数';
      if (pv.sizing_mode === 'weight' && pv.side === 'buy') {
        const rawTxt = isFiniteQuantNum(pv.raw_weight_pct) ? `${fmtNum(pv.raw_weight_pct, 1)}%` : '—';
        const effTxt = isFiniteQuantNum(pv.effective_weight_pct) ? `${fmtNum(pv.effective_weight_pct, 1)}%` : '—';
        const actTxt = isFiniteQuantNum(pv.actual_order_weight_pct) ? ` · 实占 ${fmtNum(pv.actual_order_weight_pct, 1)}%` : '';
        weightSummary = pv.weight_adjusted !== 'none'
          ? `${rawTxt} → ${effTxt}${actTxt}`
          : `${effTxt}${actTxt}`;
      } else if (pv.sizing_mode === 'weight' && pv.side === 'sell') {
        weightSummary = '全部可卖持仓';
      }

      const warnHtml = (pv.warnings || []).length
        ? `<div class="q-regime-note" data-qcopy-warnings="1" style="margin-bottom:10px;border-left:3px solid var(--watch-c, #d97706)">
            ${pv.warnings.map(w => `<div>• ${escapeHtml(w)}</div>`).join('')}
          </div>`
        : '';

      const blockHtml = !pv.can_submit
        ? `<div class="q-regime-note" role="alert" data-qcopy-blocked="${escapeHtml(pv.block_code || 'blocked')}" style="margin-bottom:10px;border-left:3px solid var(--up-c, #dc2626)">
            <b>当前不可提交：</b>${escapeHtml(pv.block_reason || '暂不满足模拟跟单条件')}
          </div>`
        : '';

      const amountCell = pv.can_submit && isFiniteQuantNum(pv.estimated_amount)
        ? `${fmtMoney(pv.estimated_amount)}<small class="flat" style="display:block;font-size:11px;font-weight:500">预估费用 ${fmtMoney(pv.estimated_fee)}${pv.side === 'buy' ? ` · 合计 ${fmtMoney(pv.estimated_total_cost)}` : ` · 预计回款 ${fmtMoney(pv.estimated_net_proceeds)}`}</small>`
        : '<span class="flat">—</span>';

      const qtyCell = pv.can_submit && isFiniteQuantNum(pv.quantity)
        ? `${fmtNum(pv.quantity, 0)} 股<small class="flat" style="display:block;font-size:11px;font-weight:500">参考价 ${fmtNum(pv.ref_price, pxDigits)} 元（${escapeHtml(pv.quote_trade_date || '')}）</small>`
        : `<span class="flat">—</span><small class="flat" style="display:block;font-size:11px;font-weight:500">${isFiniteQuantNum(pv.ref_price) ? `参考价 ${fmtNum(pv.ref_price, pxDigits)} 元` : '暂无有效报价'}</small>`;

      const cashLine = pv.side === 'buy'
        ? `可用现金 ${fmtMoney(ta.available_cash)}${pv.can_submit && isFiniteQuantNum(pv.frozen_cash_required) ? ` · 本次冻结 ${fmtMoney(pv.frozen_cash_required)} → 剩余 ${fmtMoney(pv.available_cash_after)}` : ''}`
        : `当前可卖 ${fmtNum(ex.sellable_qty || 0, 0)} 股`;

      const ttlSec = pv.can_submit && isFiniteQuantNum(pv.expires_in_seconds)
        ? Math.max(1, Math.round(Number(pv.expires_in_seconds)))
        : 0;
      const ttlHtml = ttlSec > 0
        ? `<div class="q-copy-ttl" id="qcopy-ttl" data-ttl="${ttlSec}">⏱ 本次试算 <b>${ttlSec}</b> 秒内有效（剩余 <span id="qcopy-ttl-rem">${ttlSec}</span> 秒），超时请点「重新试算」</div>`
        : '';

      bodyEl.innerHTML = `
        <div data-qcopy-ready="1">
          ${staleNotice ? `<div class="q-regime-note" role="alert" data-qcopy-stale="1" style="margin-bottom:10px;border-left:3px solid var(--watch-c, #d97706)"><b>需复核：</b>${escapeHtml(staleNotice)}</div>` : ''}
          ${blockHtml}
          <div class="q-regime-note" style="margin-bottom:10px">
            <div><b>来源：</b>${escapeHtml(srcKindLabel)} · ${escapeHtml(src.label || '')}${src.date ? `（截至 ${escapeHtml(src.date)}）` : ''}${isFiniteQuantNum(src.reference_capital) ? ` · 来源本金 ${fmtMoney(src.reference_capital)}` : ''}</div>
            <div><b>目标账户：</b>${escapeHtml(ta.name || '我的手动模拟账户')}（与策略舱资金独立） · 总资产 ${fmtMoney(ta.total_assets)}${ta.valuation_degraded ? ' <span class="pill watch">含缺失/历史估值</span>' : ''}</div>
            <div>${escapeHtml(cashLine)}</div>
            ${ex.quantity > 0 ? `<div><b>已有同股持仓：</b>${fmtNum(ex.quantity, 0)} 股（约 ${fmtMoney(ex.market_value)}${isFiniteQuantNum(ex.weight_pct) ? `，占 ${fmtNum(ex.weight_pct, 1)}%` : ''}）${pv.can_submit && pv.side === 'buy' ? ` → 本次新增后合计 ${fmtNum(pv.projected_total_quantity, 0)} 股${isFiniteQuantNum(pv.projected_total_weight_pct) ? `（约 ${fmtNum(pv.projected_total_weight_pct, 1)}%）` : ''}` : ''}</div>` : ''}
          </div>
          <div class="q-kpi-4" style="margin-bottom:10px">
            <div class="q-kpi-cell"><span>委托标的</span><strong>${escapeHtml(pv.name)}<small class="flat" style="display:block;font-size:11px;font-weight:500">${escapeHtml(pv.code)} · ${escapeHtml(pv.side_label)}${escapeHtml(pv.order_type_label)}</small></strong></div>
            <div class="q-kpi-cell"><span>原权重 / 实际</span><strong>${escapeHtml(weightSummary)}</strong></div>
            <div class="q-kpi-cell"><span>本次新增股数</span><strong>${qtyCell}</strong></div>
            <div class="q-kpi-cell"><span>预计金额 / 费用</span><strong>${amountCell}</strong></div>
          </div>
          ${warnHtml}
          ${ttlHtml}
          <div class="v2-modal-foot">
            <button type="button" class="v2-btn sm" id="qcopy-refresh">重新试算</button>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <button type="button" class="v2-btn sm" id="qcopy-cancel">取消</button>
              <button type="button" class="v2-btn sm primary" id="qcopy-confirm"${pv.can_submit ? '' : ' disabled'}>确认模拟${escapeHtml(pv.side_label)}</button>
            </div>
          </div>
        </div>
      `;

      const cancelBtn = byId('qcopy-cancel');
      const refreshBtn = byId('qcopy-refresh');
      const confirmBtn = byId('qcopy-confirm');
      if (ttlSec > 0) {
        let rem = ttlSec;
        quantCopyPreviewTimer = setInterval(() => {
          if (reqSeq !== quantCopyDialogSeq || !dlg.open || submitting) {
            clearQuantCopyPreviewTimer();
            return;
          }
          rem -= 1;
          const ttlBox = byId('qcopy-ttl');
          const remEl = byId('qcopy-ttl-rem');
          if (rem > 0) {
            if (remEl) remEl.textContent = String(rem);
          } else {
            clearQuantCopyPreviewTimer();
            currentPreview = null;
            if (ttlBox) {
              ttlBox.classList.add('expired');
              ttlBox.textContent = `⚠️ 本次试算已满 ${ttlSec} 秒过期，请点击「重新试算」刷新最新盘口与资金`;
            }
            if (confirmBtn && confirmBtn.isConnected) {
              confirmBtn.disabled = true;
              confirmBtn.textContent = '请先重新试算';
            }
          }
        }, 1000);
      }
      if (cancelBtn) cancelBtn.onclick = closeDialog;
      if (refreshBtn) refreshBtn.onclick = () => loadPreview('');
      if (confirmBtn) {
        confirmBtn.onclick = async () => {
          if (submitting || !currentPreview?.can_submit || !currentPreview?.confirm_token) return;
          clearQuantCopyPreviewTimer();
          submitting = true;
          confirmBtn.disabled = true;
          confirmBtn.textContent = '提交中…';
          if (refreshBtn) refreshBtn.disabled = true;
          const submitSeq = reqSeq;
          const token = currentPreview.confirm_token;
          try {
            const ordRes = await api('/api/v2/quant/copy-order', 'POST', {
              ...reqPayload,
              confirm_token: token,
            });
            if (submitSeq !== quantCopyDialogSeq) return;
            closeDialog();
            if (onSuccess) onSuccess(ordRes);
          } catch (err) {
            if (submitSeq !== quantCopyDialogSeq || !dlg.open) return;
            submitting = false;
            const msg = displayError(err);
            if (err && err.status === 400) {
              loadPreview(msg);
            } else {
              currentPreview = null;
              showToast(msg);
              if (confirmBtn.isConnected) {
                confirmBtn.disabled = true;
                confirmBtn.textContent = '请先重新试算';
              }
              if (refreshBtn && refreshBtn.isConnected) {
                refreshBtn.disabled = false;
                refreshBtn.focus();
              }
            }
          }
        };
      }
      if (cancelBtn) cancelBtn.focus();
    } catch (err) {
      if (reqSeq !== quantCopyDialogSeq || !dlg.open) return;
      dlg.dataset.state = 'error';
      bodyEl.innerHTML = `
        <div class="q-regime-note" role="alert" style="margin-bottom:10px;border-left:3px solid var(--up-c, #dc2626)">${escapeHtml(displayError(err))}</div>
        <div class="v2-modal-foot">
          <button type="button" class="v2-btn sm" id="qcopy-refresh">重新试算</button>
          <button type="button" class="v2-btn sm" id="qcopy-cancel">取消</button>
        </div>
      `;
      const cancelErr = byId('qcopy-cancel');
      const retryErr = byId('qcopy-refresh');
      if (cancelErr) { cancelErr.onclick = closeDialog; cancelErr.focus(); }
      if (retryErr) retryErr.onclick = () => loadPreview('');
    }
  }

  loadPreview('');
}

function tradeDisclosure(id, title, content) {
  return `<button type="button" class="trade-disclosure" aria-expanded="false" aria-controls="${escapeHtml(id)}">${title}</button>
    <div id="${escapeHtml(id)}" class="trade-explanation">${content}</div>`;
}

function bindTradeDisclosures(root) {
  for (const button of root.querySelectorAll('.trade-disclosure')) {
    button.onclick = () => button.setAttribute('aria-expanded', button.getAttribute('aria-expanded') === 'false');
  }
}

function orderCashLine(order) {
  if (order.status !== 'filled') return '';
  const n = order.net_cash_fen;
  const text = Number.isSafeInteger(n)
    ? (n < 0 ? '-' : '+') + Math.trunc(Math.abs(n) / 100) + '.' + String(Math.abs(n) % 100).padStart(2, '0') + ' 元'
    : '待核对';
  return `<div class="trade-facts" data-order-cash>整单净现金 <bdi class="ledger-amount">${text}</bdi> · 本笔收付，盈亏另列</div>`;
}

function renderBotOrder(o) {
  const filled = o.status === 'filled';
  const detail = `<div class="trade-facts">#${o.id} · 信号日 ${escapeHtml(o.signal_date)}${filled ? ' · 成交额 ' + fmtMoney(o.amount) : ''}</div>${orderCashLine(o)}${escapeHtml(o.reason)}`;
  return `
    <tr data-bot-order-id="${o.id}">
      <td class="trade-date">${escapeHtml(o.trade_date)}</td>
      <td class="trade-symbol"><b>${escapeHtml(o.name)}</b> <small class="flat">${escapeHtml(o.code)}</small></td>
      <td class="trade-side"><span class="pill ${o.side === 'buy' ? 'bull' : 'bear'}">${escapeHtml(o.side_label)}</span></td>
      <td class="trade-qty" data-label="${filled ? '成交股数' : '计划股数'}">${o.quantity}</td>
      <td class="trade-price" data-label="成交价">${filled ? fmtNum(o.exec_price, priceDigitsForCode(o.code)) : '—'}</td>
      <td class="trade-fee" data-label="税费">${filled ? fmtNum(o.fee) + '元' : '—'}</td>
      <td class="trade-status"><span class="pill ${filled ? 'bull' : 'watch'}">${escapeHtml(o.status_label)}</span></td>
      <td class="trade-pnl ${signClass(o.realized_pnl)}" data-label="已实现盈亏">${o.realized_pnl === null ? '—' : (o.realized_pnl > 0 ? '+' : '') + fmtNum(o.realized_pnl)}</td>
      <td class="trade-extra">${tradeDisclosure('auto-fill-' + o.id, '调仓理由与原单', detail)}</td>
    </tr>`;
}

function botExecutionLabel(bot) {
  if (bot.execution_version === 'legacy-v1') {
    const endDay = bot.settled_date || bot.last_run_date || bot.started_date || '';
    const span = bot.started_date && endDay ? ` · 运行于 ${bot.started_date} 至 ${endDay}` : (endDay ? ` · 截至 ${endDay}` : '');
    return `旧版只读${span} · 历史成交和持仓保留`;
  }
  const next = bot.pending_signals[0];
  const target = next ? (next.target_date === null ? ' · 交易日待核验' : ` · 目标日 ${next.target_date}`) : '';
  const waiting = bot.pending_close_date ? ` · ${bot.pending_close_date} 收盘待结算` : '';
  return `T+1 开盘模拟 · 待执行 ${bot.pending_signals.length} 条${target} · 已成交 ${bot.total_trades} 笔${waiting}`;
}

function renderBotSignals(bot) {
  if (bot.execution_version === 'legacy-v1') {
    return `<div class="q-regime-note">另建新版舱将沿用策略参数，以 ${fmtMoney(bot.initial_cash)} 重新起算。原持仓和收益留在旧舱。</div>`;
  }
  const statuses = {pending: '待执行', filled: '已执行', rejected: '已拒绝', expired: '已过期', cancelled: '已撤销'};
  return `<div class="bt-section-h">近期信号 · ${bot.status === 'paused' ? '暂停期间保留信号，错过目标日即失效' : '仅在目标交易日核验开盘价，过期不追单'}</div>
    <div class="bot-signals">${bot.signals.map(s => `
      <article data-signal-id="${s.id}" data-signal-status="${escapeHtml(s.status)}">
        <span class="pill ${s.status === 'filled' ? 'bull' : s.status === 'pending' ? 'watch' : 'neutral'}">${statuses[s.status]}</span>
        <b>${s.side === 'buy' ? '买入' : (Number(s.weight) > 0 ? '减仓至' : '卖出')} ${escapeHtml(s.name)} · ${escapeHtml(s.code)}</b>
        <div>信号日 ${escapeHtml(s.signal_date)} → ${s.target_date === null ? '交易日待核验' : `目标日 ${escapeHtml(s.target_date)}`}</div>
        <div>生成 ${escapeHtml(s.available_at)} · ${s.rank_num === null ? '' : `排名 ${s.rank_num} · `}${s.side === 'sell' && Number(s.weight) > 0 ? `目标权重 ${fmtNum(s.weight * 100)}%` : `权重 ${fmtNum(s.weight * 100)}%`}</div>
        <div>${escapeHtml(s.decision)}${s.order_id === null ? '' : ` · 模拟单 #${s.order_id}`}</div>
        ${s.budget_fen === null ? '' : `<span>预算 ${fmtMoney(s.budget_fen / 100)}</span>`}
        ${s.processed_at === null ? '' : `<span> 处理 ${escapeHtml(s.processed_at)}</span>`}
        ${s.status === 'filled' ? '' : `<div>依据 ${escapeHtml(s.reason)}</div>`}
        ${s.status === 'pending' && s.side === 'buy' && Number(s.weight) > 0
          ? `<div style="margin-top:6px"><button type="button" class="v2-btn sm primary" data-bot-sig-copy="${escapeHtml(s.code)}" data-bot-sig-w="${escapeHtml(fmtNum(s.weight * 100, 1))}"${bot.valuation_degraded ? ' disabled title="当前缺少实时报价，暂不可跟单"' : ''}>手动模拟跟单</button></div>`
          : ''}
      </article>`).join('') || '暂无信号'}</div>`;
}

function isFiniteQuantNum(v) {
  return v !== null && v !== undefined && v !== '' && typeof v !== 'boolean' && Number.isFinite(Number(v));
}

function fmtQuantPct(v) {
  return isFiniteQuantNum(v) ? fmtPct(Number(v)) : '—';
}

function fmtQuantNegPct(v) {
  return isFiniteQuantNum(v) ? fmtPct(-Number(v)) : '—';
}

function fmtQuantRatio(v, digits = 1) {
  return isFiniteQuantNum(v) ? `${fmtNum(Number(v), digits)}%` : '—';
}

function fmtQuantSignedNum(v) {
  if (!isFiniteQuantNum(v)) return '—';
  const n = Number(v);
  return `${n > 0 ? '+' : ''}${fmtNum(n)}`;
}

function fmtQuantShortDay(iso) {
  if (!iso || typeof iso !== 'string') return '';
  return iso.length >= 10 ? iso.slice(5, 10).replace('-', '/') : iso;
}

function renderBotReturnExplain(bot, arenaRow = null) {
  const parts = [];
  let stepNo = 1;
  if (arenaRow && arenaRow.period_start_date && arenaRow.period_end_date && isFiniteQuantNum(arenaRow.period_return_pct)) {
    const startVal = isFiniteQuantNum(arenaRow.period_start_value) ? fmtMoney(arenaRow.period_start_value) : '—';
    const endVal = isFiniteQuantNum(arenaRow.period_end_value) ? fmtMoney(arenaRow.period_end_value) : '—';
    const benchTxt = isFiniteQuantNum(arenaRow.benchmark_return_pct) ? `，同期沪深300指数（000300）${fmtQuantPct(arenaRow.benchmark_return_pct)}` : '';
    parts.push(`<div><b>${stepNo++}. 共同区间收益（${escapeHtml(fmtQuantShortDay(arenaRow.period_start_date))}–${escapeHtml(fmtQuantShortDay(arenaRow.period_end_date))}）：</b>${fmtQuantPct(arenaRow.period_return_pct)}。按多账户共同首日净值起算（${startVal} → ${endVal}${benchTxt}），不重复计入共同首日之前的历史建仓费用。</div>`);
  }
  if (bot.settled_date && isFiniteQuantNum(bot.settled_return_pct)) {
    const feeTxt = isFiniteQuantNum(bot.total_fees)
      ? `；累计成交费 ${fmtMoney(bot.total_fees)}${bot.first_trade_date && isFiniteQuantNum(bot.first_day_fee) && Number(bot.first_day_fee) > 0 ? `（含首日 ${escapeHtml(bot.first_trade_date)} 建仓费 ${fmtMoney(bot.first_day_fee)}）` : ''}`
      : '';
    parts.push(`<div><b>${stepNo++}. 已结算累计收益（截至 ${escapeHtml(bot.settled_date)}）：</b>${fmtQuantPct(bot.settled_return_pct)}。相对初始本金 ${fmtMoney(bot.initial_cash)}，收盘已结算净值 ${fmtMoney(bot.settled_equity)}${feeTxt}。</div>`);
  } else {
    parts.push(`<div><b>${stepNo++}. 已结算累计收益：</b>暂无已结算收盘净值（初始本金 ${fmtMoney(bot.initial_cash)}）。</div>`);
  }
  if (!bot.valuation_degraded && isFiniteQuantNum(bot.total_return_pct)) {
    const qDay = bot.live_quote_date ? `报价日期 ${escapeHtml(bot.live_quote_date)}` : '实时盘口';
    parts.push(`<div><b>${stepNo++}. 最新报价估算：</b>${fmtQuantPct(bot.total_return_pct)}（${qDay}，估算资产 ${fmtMoney(bot.equity)}）。报价时点可晚于最后结算日，刷新报价不会改写历史已结算净值或既往收益。</div>`);
  } else if (bot.confirmed_valuation) {
    parts.push(`<div><b>${stepNo++}. 最新报价估算：</b>实时报价暂缺，当前展示 ${escapeHtml(bot.confirmed_valuation.date)} 收盘已确认估值（${fmtQuantPct(bot.confirmed_valuation.return_pct)}），未用成本价估算。</div>`);
  } else {
    parts.push(`<div><b>${stepNo++}. 最新报价估算：</b>实时报价暂缺，且无对应当前持仓的收盘确认估值，未用成本价估算。</div>`);
  }
  if (bot.execution_version === 'legacy-v1') {
    parts.push(`<div><b>旧舱说明：</b>该旧版只读舱已停止自动调仓（运行于 ${escapeHtml(bot.started_date)} 至 ${escapeHtml(bot.settled_date || bot.last_run_date || bot.started_date)}），历史净值曲线保持只读，但持仓按最新报价动态估算。</div>`);
  }
  return parts.join('');
}

function quantValuationView(item, ratioDigits = 1) {
  const degraded = Boolean(item && item.valuation_degraded);
  const cv = item && item.confirmed_valuation && typeof item.confirmed_valuation === 'object'
    ? item.confirmed_valuation
    : null;
  const posCount = item && isFiniteQuantNum(item.position_count) ? Number(item.position_count) : 0;
  const settledDay = item && item.settled_date ? fmtQuantShortDay(item.settled_date) : '';
  const settledLine = settledDay && isFiniteQuantNum(item?.settled_return_pct)
    ? `<small class="flat" style="display:block;font-size:11px;font-weight:500">已结算至 ${escapeHtml(settledDay)}：${fmtQuantPct(item.settled_return_pct)}</small>`
    : '';
  if (!degraded && isFiniteQuantNum(item?.equity)) {
    const qShort = item && item.live_quote_date ? fmtQuantShortDay(item.live_quote_date) : '';
    return {
      degraded: false,
      equityHtml: `${fmtMoney(item.equity)}${qShort ? `<small class="flat" style="display:block;font-size:11px;font-weight:500">${escapeHtml(qShort)} 报价估算</small>` : ''}`,
      returnLabel: qShort ? `最新估算 (${qShort})` : '最新估算',
      returnTone: signClass(item.total_return_pct),
      returnHtml: `${fmtQuantPct(item.total_return_pct)}${settledLine}`,
      ratioHtml: fmtQuantRatio(item.position_ratio_pct, ratioDigits),
      badgeHtml: '',
      arenaEquityHtml: `${fmtMoney(item.equity)}${qShort ? `<div class="flat" style="font-size:11px">${escapeHtml(qShort)} 报价估算</div>` : ''}`,
      arenaRatioHtml: `${fmtQuantRatio(item.position_ratio_pct, 1)} (${posCount}只)`,
    };
  }
  if (degraded && cv) {
    const day = escapeHtml(cv.date);
    const shortDay = escapeHtml(fmtQuantShortDay(cv.date));
    return {
      degraded: true,
      equityHtml: `${fmtMoney(cv.equity)}<small class="flat" style="display:block;font-size:11px;font-weight:500">${day} 收盘确认</small>`,
      returnLabel: `已结算至 ${shortDay} (${day})`,
      returnTone: signClass(cv.return_pct),
      returnHtml: `${fmtQuantPct(cv.return_pct)}<small class="flat" style="display:block;font-size:11px;font-weight:500">最新估算暂缺（报价缺失）</small>`,
      ratioHtml: `${fmtQuantRatio(cv.position_ratio_pct, ratioDigits)}`,
      badgeHtml: `<span class="pill watch">${day} 已确认估值</span>`,
      arenaEquityHtml: `${fmtMoney(cv.equity)}<div class="flat" style="font-size:11px">${day} 收盘确认</div>`,
      arenaRatioHtml: `${fmtQuantRatio(cv.position_ratio_pct, 1)} <small class="flat">(${day}确认 · ${posCount}只)</small>`,
    };
  }
  if (degraded && item?.kind === 'manual' && isFiniteQuantNum(item?.equity)) {
    const quality = item.unpriced ? '含成本代估，未定价' : '含历史估值';
    return {
      degraded: true,
      equityHtml: `${fmtMoney(item.equity)}<small class="flat" style="display:block;font-size:11px;font-weight:500">${quality}</small>`,
      returnLabel: '最新估算',
      returnTone: signClass(item.total_return_pct),
      returnHtml: `待核实${settledLine}`,
      ratioHtml: fmtQuantRatio(item.position_ratio_pct, ratioDigits),
      badgeHtml: `<span class="pill watch">${quality}</span>`,
      arenaEquityHtml: `${fmtMoney(item.equity)}<div class="flat" style="font-size:11px">${quality}</div>`,
      arenaRatioHtml: `${fmtQuantRatio(item.position_ratio_pct, 1)} (${posCount}只)`,
    };
  }
  const prevSettledLine = settledDay && isFiniteQuantNum(item?.settled_return_pct)
    ? `<small class="flat" style="display:block;font-size:11px;font-weight:500">前次结算至 ${escapeHtml(settledDay)}：${fmtQuantPct(item.settled_return_pct)}</small>`
    : '';
  return {
    degraded: true,
    equityHtml: '<span class="flat">估值暂缺</span>',
    returnLabel: '最新估算',
    returnTone: 'flat',
    returnHtml: `<span class="flat">估值暂缺</span>${prevSettledLine}`,
    ratioHtml: '—',
    badgeHtml: '<span class="pill watch">实时估值暂缺</span>',
    arenaEquityHtml: '<span class="flat">估值暂缺</span>',
    arenaRatioHtml: `— (${posCount}只)`,
  };
}

function openQuantBotModal(bot, onChanged, arenaRow = null) {
  const modal = byId('quant-bot-modal');
  const titleEl = byId('quant-bot-title');
  const bodyEl = byId('quant-bot-body');
  if (!modal || !titleEl || !bodyEl) return;

  const legacy = bot.execution_version === 'legacy-v1';
  const valView = quantValuationView(bot, 1);
  const lastNav = bot.nav_curve.at(-1);
  const navLabel = lastNav && !legacy
    ? `${escapeHtml(lastNav.date)} 收盘净值 ${fmtMoney(lastNav.equity)}`
    : '启动以来的净值';
  titleEl.textContent = `${bot.name}（${bot.pool_label}）`;
  const posRows = bot.positions.map(p => {
    const digits = priceDigitsForCode(p.code);
    const hasLivePx = p.valuation_status !== 'unavailable' && isFiniteQuantNum(p.price);
    const canCopy = !bot.valuation_degraded && hasLivePx && isFiniteQuantNum(p.weight_pct) && Number(p.weight_pct) > 0;
    const priceCell = hasLivePx
      ? `${fmtNum(p.avg_cost, digits)} / <b>${fmtNum(p.price, digits)}</b>${bot.valuation_degraded ? ' <small class="flat">实时</small>' : ''}`
      : `${fmtNum(p.avg_cost, digits)} / <span class="pill watch">报价暂缺</span>`;
    const pnlCell = hasLivePx
      ? `<td class="${signClass(p.pnl)}" data-label="浮动盈亏"><b>${fmtQuantSignedNum(p.pnl)}</b> (${fmtQuantPct(p.pnl_pct)})</td>`
      : '<td class="flat" data-label="浮动盈亏">报价暂缺</td>';
    const copyAttrs = canCopy
      ? `data-bot-copy="${escapeHtml(p.code)}" data-bot-w="${escapeHtml(p.weight_pct)}"`
      : `data-bot-copy="${escapeHtml(p.code)}" data-bot-w="" disabled title="当前缺少完整实时估值与仓位权重，暂不可抄单"`;
    return `
      <tr data-pos-status="${escapeHtml(p.valuation_status || (hasLivePx ? 'live' : 'unavailable'))}">
        <td><a href="#watch?code=${encodeURIComponent(p.code)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(p.name)}</a> <small class="flat">${escapeHtml(p.code)}</small></td>
        <td data-label="持仓股数">${p.quantity}</td>
        <td data-label="成本 / 现价">${priceCell}</td>
        ${pnlCell}
        <td data-label="仓位">${fmtQuantRatio(p.weight_pct, 1)}</td>
        <td class="down" data-label="止损参考">${p.stop_price === null || p.stop_price === undefined ? '—' : fmtNum(p.stop_price, digits)}</td>
        <td class="trade-extra">${tradeDisclosure('position-' + p.code, '建仓理由', escapeHtml(p.entry_reason))}</td>
        <td><button type="button" class="v2-btn sm" ${copyAttrs}>抄单</button></td>
      </tr>
    `;
  }).join('');

  const ordRows = bot.orders.map(renderBotOrder).join('');
  const degradedBanner = bot.valuation_degraded
    ? `<div class="q-regime-note" role="status" data-bot-valuation-alert="1" style="margin-bottom:10px;border-left:3px solid var(--watch-c, #d97706)">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <span><b>估值提示：</b>${escapeHtml(bot.valuation_note || '当前实时报价缺失，未用成本价估算，依赖实时报价的操作已禁用。')}</span>
          <button type="button" class="v2-btn sm" id="qbm-retry-quote">重试获取估值</button>
        </div>
      </div>`
    : '';
  const rebalDisabledAttr = bot.valuation_degraded
    ? ' disabled title="当前缺少实时报价，请先重试获取估值后再同步"'
    : '';

  bodyEl.innerHTML = `
    <div class="q-kpi-4" style="margin-bottom:10px">
      <div class="q-kpi-cell"><span>策略总资产</span><strong>${valView.equityHtml}</strong></div>
      <div class="q-kpi-cell"><span>${escapeHtml(valView.returnLabel)}</span><strong class="${valView.returnTone}">${valView.returnHtml}</strong></div>
      <div class="q-kpi-cell"><span>最大回撤</span><strong class="${signClass(isFiniteQuantNum(bot.max_drawdown_pct) ? -Number(bot.max_drawdown_pct) : null)}">${fmtQuantNegPct(bot.max_drawdown_pct)}</strong></div>
      <div class="q-kpi-cell"><span>仓位 / 持仓</span><strong>${valView.ratioHtml} · ${bot.position_count}只</strong></div>
    </div>
    ${degradedBanner}
    <div class="q-regime-note" style="margin-bottom:10px">
      <b>${escapeHtml(botExecutionLabel(bot))}</b> · 可用现金 ${fmtMoney(bot.cash)}
      <div>${escapeHtml(bot.strategy_name)} · 启动日 ${escapeHtml(bot.started_date)} · 最近同步 ${escapeHtml(bot.last_synced_at)}${bot.settled_date ? ` · 已结算至 ${escapeHtml(bot.settled_date)}` : ''}</div>
      ${bot.predecessor_id === null ? '' : `<div>沿用旧舱 #${bot.predecessor_id} 的策略参数，收益独立计算。</div>`}
      <div>${escapeHtml(bot.regime_note)}</div>
      <div style="font-size:11.5px;color:var(--text-sub);margin-top:2px">注：自动模拟舱按近 260 日实时行情池动态计算信号与 RSRS，与历史研究库长周期回测单日读数可能略有差异。</div>
      <div style="margin-top:6px">${tradeDisclosure('qbm-return-explain-' + bot.id, '为什么不同（估值 / 结算 / 共同区间）', renderBotReturnExplain(bot, arenaRow))}</div>
    </div>
    ${renderBotSignals(bot)}
    <div class="bt-section-h">${navLabel} · 较沪深300指数（000300）超额 <span class="${signClass(bot.excess_return_pct)}">${bot.excess_return_pct === null || bot.excess_return_pct === undefined ? '—' : fmtExcess(bot.excess_return_pct) + ' 个百分点'}</span></div>
    ${renderAccountCurve(bot.nav_curve, 'return_pct', bot.name)}
    <div class="bt-section-h">当前自动持仓（${bot.position_count} 只，可用现金 ${fmtMoney(bot.cash)}）</div>
    <div class="v2-table-wrap">
      <table class="v2-table trade-cards bot-positions">
        <thead><tr><th>标的</th><th>股数</th><th>成本 / 现价</th><th>浮盈</th><th>权重</th><th>止损参考</th><th>建仓理由</th><th>跟单</th></tr></thead>
        <tbody>${posRows || '<tr><td colspan="8" style="text-align:center;color:var(--text-sub);padding:16px">当前空仓避险或等待满足条件的信号触发</td></tr>'}</tbody>
      </table>
    </div>
    <div class="bt-section-h">自动调仓执行日志（共 ${bot.total_trades} 笔成交）</div>
    <div class="v2-table-wrap">
      <table class="v2-table trade-cards bot-fills">
        <thead><tr><th>交易日</th><th>标的</th><th>方向</th><th>股数</th><th>成交价</th><th>税费</th><th>状态</th><th>已实现盈亏</th><th>调仓理由</th></tr></thead>
        <tbody>${ordRows || '<tr><td colspan="9" style="text-align:center;color:var(--text-sub);padding:16px">暂无执行记录</td></tr>'}</tbody>
      </table>
    </div>
    <div class="v2-modal-foot" style="margin-top:12px">
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        ${legacy ? '<button type="button" class="v2-btn sm primary" data-bot-action="restart" id="qbm-restart">另建独立新版舱</button>' : `
          ${bot.status === 'active' ? `<button type="button" class="v2-btn sm primary" data-bot-action="rebalance" id="qbm-rebal"${rebalDisabledAttr}>同步并检查调仓信号</button>` : ''}
          <button type="button" class="v2-btn sm" data-bot-action="${bot.status === 'active' ? 'pause' : 'resume'}" id="qbm-toggle">${bot.status === 'active' ? '暂停自动运行' : '恢复自动运行'}</button>
          ${bot.pending_signals.length ? `<button type="button" class="v2-btn sm" data-bot-action="cancel_signals" id="qbm-cancel">撤销 ${bot.pending_signals.length} 条待执行信号</button>` : ''}
        `}
      </div>
      <button type="button" class="v2-btn sm" id="qbm-close-btn">关闭</button>
    </div>
  `;

  bindTradeDisclosures(bodyEl);
  openModalEl(modal, byId('quant-bot-close'));
  let botManualDirty = false;
  modalCloseHooks.set(modal, () => {
    if (botManualDirty && onChanged) onChanged();
  });

  const retryQuoteBtn = byId('qbm-retry-quote');
  if (retryQuoteBtn) {
    retryQuoteBtn.onclick = async () => {
      retryQuoteBtn.disabled = true;
      retryQuoteBtn.textContent = '正在重试…';
      try {
        const refreshed = await api('/api/v2/quant/bots?' + new URLSearchParams({id: String(bot.id)}));
        if (retryQuoteBtn.isConnected && !modal.hidden) {
          openQuantBotModal(refreshed, onChanged, arenaRow);
          showToast(refreshed.valuation_degraded ? '实时报价仍未恢复，请稍后重试' : '已恢复实时估值');
        }
        if (onChanged) onChanged();
      } catch (err) {
        showToast(displayError(err));
        if (retryQuoteBtn.isConnected) {
          retryQuoteBtn.disabled = false;
          retryQuoteBtn.textContent = '重试获取估值';
        }
      }
    };
  }

  for (const cb of bodyEl.querySelectorAll('[data-bot-copy], [data-bot-sig-copy]')) {
    cb.onclick = () => {
      const isSigCopy = cb.hasAttribute('data-bot-sig-copy');
      const copyCode = isSigCopy ? cb.dataset.botSigCopy : cb.dataset.botCopy;
      const weight = Number(isSigCopy ? cb.dataset.botSigW : cb.dataset.botW);
      if (cb.disabled || bot.valuation_degraded || !Number.isFinite(weight) || weight <= 0) {
        showToast('当前缺少完整实时估值与仓位权重，暂不可跟单');
        return;
      }
      openQuantCopyConfirmDialog({
        triggerEl: cb,
        reqPayload: {
          code: copyCode,
          side: 'buy',
          weight_pct: weight,
          strategy_name: bot.name,
          source_kind: isSigCopy ? 'signal' : 'bot',
          source_label: bot.name,
          source_date: bot.live_quote_date || bot.settled_date || bot.last_run_date || bot.started_date,
          reference_capital: bot.equity ?? bot.confirmed_valuation?.equity ?? bot.initial_cash,
        },
        onSuccess: res => {
          invalidateDataCache();
          botManualDirty = true;
          showToast(`已跟单到手动账户：${res.order.name} ${res.order.quantity}股（${res.order.status_label}${res.replayed ? ' · 已去重' : ''}）`);
        },
      });
    };
  }

  const actions = bodyEl.querySelectorAll('[data-bot-action]');
  const messages = {restart: '新版策略舱已独立建立', rebalance: '已检查调仓信号', pause: '已暂停，保留待执行信号',
    resume: '已恢复自动运行', cancel_signals: '已撤销本舱待执行信号'};
  for (const button of actions) {
    button.onclick = async () => {
      if (button.disabled) return;
      const action = button.dataset.botAction;
      for (const el of actions) el.disabled = true;
      try {
        const updated = await api('/api/v2/quant/bots/action', 'POST', {bot_id: bot.id, action});
        if (button.isConnected && !modal.hidden) {
          openQuantBotModal(updated, onChanged, arenaRow);
          showToast(action === 'rebalance' && updated.pending_close_date ? '收盘待结算，调仓请求已保留' : messages[action]);
        }
        if (onChanged) onChanged();
      } catch (err) {
        showToast(displayError(err));
        for (const el of actions) {
          el.disabled = el.id === 'qbm-rebal' && Boolean(bot.valuation_degraded);
        }
      }
    };
  }
  byId('qbm-close-btn').onclick = closeQuantBotModal;
}

function mountQuantAutoDom(screen, seq, quantData, params) {
  const bots = quantData.bots;
  const activeBots = bots.filter(b => b.execution_version === 'open-v2' && b.status === 'active');
  const activeCount = activeBots.length;
  const hasDegradedBot = activeBots.some(b => b.valuation_degraded);
  cachedActiveBotCount = activeCount;
  cachedQuantResearchPools = Array.isArray(quantData.research_pools) ? quantData.research_pools.map(String) : [];
  cachedQuantResearchSpan = (quantData.research_span && typeof quantData.research_span === 'object') ? quantData.research_span : null;
  cachedQuantHasPoolSpans = Boolean(quantData.research_pool_spans && typeof quantData.research_pool_spans === 'object');
  cachedQuantResearchPoolSpans = cachedQuantHasPoolSpans ? quantData.research_pool_spans : {};
  cachedQuantResearchEtfSpan = (quantData.research_etf_span && quantData.research_etf_span.start && quantData.research_etf_span.end)
    ? quantData.research_etf_span : null;
  const strategies = quantData.strategies || [];
  const arena = quantData.arena;
  // 今日大盘温度与主力策略推荐由后端按行情与风险收益比生成，前端仅做极简导览。
  const rec = quantData.recommendations && typeof quantData.recommendations === 'object' ? quantData.recommendations : null;
  const weather = rec && rec.market_weather ? rec.market_weather : null;
  // 兼容仍将缺开盘证据的策略列为首选的总览，推荐栏和卡片共用过滤结果。
  const incompleteIds = new Set();
  const blockedSignalIds = new Set();
  for (const card of strategies) {
    const m = card.metrics;
    const incompleteOpen = Boolean(card.incomplete_open_evidence || m?.incomplete_open_evidence);
    const signalsBlocked = Boolean(card.signals_blocked || m?.signals_blocked)
      || (incompleteOpen && !card.current_signals?.length && Number(m?.position_ratio_pct) > 0)
      || String(m?.regime_note || '').includes('暂停生成新信号');
    if (incompleteOpen || signalsBlocked) incompleteIds.add(String(card.id));
    if (signalsBlocked) blockedSignalIds.add(String(card.id));
  }
  const featured = Array.isArray(rec?.featured)
    ? rec.featured.filter(f => !incompleteIds.has(String(f.strategy_id)))
    : [];
  const recIdSet = new Set(featured.map(f => String(f.strategy_id)));
  const termHelp = k => (typeof Guide !== 'undefined' && Guide && typeof Guide.term === 'function' ? Guide.term(k) : '');
  const weatherTone = weather?.code === 'bull_attack' ? 'bull' : (weather?.code === 'bear_defensive' ? 'bear' : 'watch');
  const recBarHtml = (weather || featured.length) ? `
      <section class="v2-card q-rec-bar" data-quant-recommender>
        <div class="q-rec-weather">
          <span class="q-rec-kicker">今日大盘温度 ${termHelp('rsrs')}</span>
          <div class="q-rec-weather-head">
            <span class="pill ${weatherTone}" data-weather-code="${escapeHtml(weather?.code || '')}">${escapeHtml(weather?.label || '数据待刷新')}</span>
          </div>
          ${weather?.summary ? `<p class="q-rec-summary">${escapeHtml(weather.summary)}</p><small class="q-rec-hint">注：大盘温度看全市场涨跌广度，RSRS 看沪深 300 趋势强弱，两者从不同维度互相印证。</small>` : ''}
        </div>
        <div class="q-rec-picks">
          ${featured.length ? featured.map(f => {
            const st = strategies.find(x => x.id === f.strategy_id);
            const ready = Boolean(st) && st.status !== 'unavailable' && st.available !== false && Boolean(st.metrics);
            return `<div class="q-rec-item" data-qrec-id="${escapeHtml(f.strategy_id)}">
              <div class="q-rec-item-head">
                <span class="pill bull">${escapeHtml(f.badge || '当前行情推荐')}</span>
                <b>${escapeHtml(f.name || (st && st.name) || f.strategy_id)}</b>
              </div>
              ${f.reason ? `<p class="q-rec-reason">${escapeHtml(f.reason)}</p>` : ''}
              <button type="button" class="v2-btn sm primary" data-qrec-try="${escapeHtml(f.strategy_id)}"${ready ? '' : ' disabled'}>50 万试跑 →</button>
            </div>`;
          }).join('') : '<div class="q-rec-empty">当前暂无适配策略推荐，可先查看下方经典策略。</div>'}
        </div>
      </section>
  ` : '';

  // 弹窗保持开启时就地刷新底层策略舱与竞技榜，避免调用 renderRoute() 误关闭当前详情弹窗。
  const refreshQuantInPlace = () => {
    fetchQuantOverview(true)
      .then(fresh => {
        if (seq === navGeneration && !redirectingToAuth && tradeTab === 'quant') {
          mountQuantAutoDom(screen, seq, fresh, params);
        }
      })
      .catch(logBackgroundWarning);
  };

  const commonStart = arena.common_start_date || (arena.dates.length >= 2 ? arena.dates[0] : null);
  const commonEnd = arena.common_end_date || (arena.dates.length >= 2 ? arena.dates.at(-1) : null);
  const commonRangeShort = commonStart && commonEnd ? `${fmtQuantShortDay(commonStart)}–${fmtQuantShortDay(commonEnd)}` : '';
  const arenaByBotId = new Map(arena.leaderboard.filter(r => r.kind === 'bot').map(r => [r.bot_id, r]));

  const leaderRows = arena.leaderboard.map((row, idx) => {
    const matchedBot = row.kind === 'bot' ? bots.find(b => b.id === row.bot_id) : null;
    const valView = quantValuationView(row, 1);
    const excessVal = row.excess_return_pct === undefined ? null : row.excess_return_pct;
    return `
      <tr data-arena-key="${escapeHtml(row.key)}" data-valuation-status="${escapeHtml(row.valuation_status || 'live')}">
        <td><b>${row.period_return_pct === null || row.period_return_pct === undefined ? '—' : '#' + (idx + 1)}</b></td>
        <td>
          <b>${escapeHtml(row.name)}</b>
          ${row.kind === 'manual' ? '<span class="board-tag" style="margin-left:4px">手操</span>' : `<span class="board-tag" style="margin-left:4px">#${row.bot_id} · ${matchedBot && matchedBot.execution_version === 'legacy-v1' ? `旧版 ${escapeHtml(fmtQuantShortDay(matchedBot.started_date))}–${escapeHtml(fmtQuantShortDay(matchedBot.settled_date || matchedBot.last_run_date || matchedBot.started_date))}` : '开盘模拟'} · ${escapeHtml(row.category)}</span>`}
        </td>
        <td data-label="最新总资产">${valView.arenaEquityHtml}</td>
        <td class="${signClass(row.period_return_pct)}" data-label="共同区间收益"><b>${fmtQuantPct(row.period_return_pct)}</b>${commonRangeShort && isFiniteQuantNum(row.period_return_pct) ? `<div class="flat" style="font-size:11px">共同区间 ${escapeHtml(commonRangeShort)}</div>` : ''}</td>
        <td class="${signClass(excessVal)}" data-label="超额（百分点）">${fmtExcess(excessVal)}</td>
        <td class="${signClass(isFiniteQuantNum(row.max_drawdown_pct) ? -Number(row.max_drawdown_pct) : null)}" data-label="历史最大回撤">${fmtQuantNegPct(row.max_drawdown_pct)}</td>
        <td data-label="仓位">${valView.arenaRatioHtml}</td>
      </tr>
    `;
  }).join('');

  const arenaExplainHtml = arena.leaderboard.map(row => {
    const startVal = isFiniteQuantNum(row.period_start_value)
      ? (row.kind === 'manual' ? `净值 ${fmtNum(row.period_start_value, 4)}` : fmtMoney(row.period_start_value))
      : '—';
    const endVal = isFiniteQuantNum(row.period_end_value)
      ? (row.kind === 'manual' ? `净值 ${fmtNum(row.period_end_value, 4)}` : fmtMoney(row.period_end_value))
      : '—';
    const pTxt = row.period_start_date && row.period_end_date && isFiniteQuantNum(row.period_return_pct)
      ? `共同区间 ${escapeHtml(fmtQuantShortDay(row.period_start_date))}–${escapeHtml(fmtQuantShortDay(row.period_end_date))} ${fmtQuantPct(row.period_return_pct)}（${startVal} → ${endVal}）`
      : '共同区间样本不足 2 日';
    const sTxt = row.settled_date && isFiniteQuantNum(row.settled_return_pct)
      ? `已结算至 ${escapeHtml(row.settled_date)} 累计 ${fmtQuantPct(row.settled_return_pct)}`
      : '尚无收盘结算';
    const lTxt = !row.valuation_degraded && isFiniteQuantNum(row.total_return_pct)
      ? `最新估算 ${fmtQuantPct(row.total_return_pct)}${row.live_quote_date ? `（${escapeHtml(row.live_quote_date)} 报价）` : ''}`
      : (row.confirmed_valuation ? `报价暂缺，展示 ${escapeHtml(row.confirmed_valuation.date)} 确认估值` : '实时报价暂缺');
    const feeTxt = isFiniteQuantNum(row.total_fees) ? ` · 累计费用 ${fmtMoney(row.total_fees)}` : '';
    return `<div style="margin-top:4px"><b>${escapeHtml(row.name)}：</b>${pTxt} ｜ ${sTxt} ｜ ${lTxt}${feeTxt}</div>`;
  }).join('');

  const botsHtml = bots.length
    ? bots.map(b => {
      const valView = quantValuationView(b, 0);
      const arenaRow = arenaByBotId.get(b.id) || null;
      const syncDisabledAttr = b.valuation_degraded
        ? ' disabled title="当前缺少实时报价，请先重试获取估值后再同步"'
        : '';
      return `
        <div class="q-card" data-qbot-id="${b.id}" data-valuation-status="${escapeHtml(b.valuation_status || 'live')}">
          <div class="q-card-head">
            <div class="q-card-title">
              <span>${escapeHtml(b.name)}</span>
              ${b.execution_version === 'open-v2' ? `<span class="pill ${b.status === 'active' ? 'bull' : 'neutral'}">${b.status === 'active' ? '自动运行中' : '已暂停'}</span>` : ''}
              <span class="board-tag">${escapeHtml(b.pool_label)}</span>
              ${b.params && Number(b.params.industry_cap_pct) > 0 && Number(b.params.industry_cap_pct) < 100 ? `<span class="board-tag">单行业≤${escapeHtml(fmtNum(b.params.industry_cap_pct, 0))}%</span>` : ''}
              ${valView.badgeHtml}
            </div>
            <span style="font-size:11.5px;color:var(--text-sub)">最近同步 ${escapeHtml((b.last_synced_at || '').slice(5, 16))}</span>
          </div>
          <div class="q-kpi-4">
            <div class="q-kpi-cell"><span>策略总资产</span><strong>${valView.equityHtml}</strong></div>
            <div class="q-kpi-cell"><span>${escapeHtml(valView.returnLabel)}</span><strong class="${valView.returnTone}">${valView.returnHtml}</strong></div>
            <div class="q-kpi-cell"><span>最大回撤</span><strong class="${signClass(isFiniteQuantNum(b.max_drawdown_pct) ? -Number(b.max_drawdown_pct) : null)}">${fmtQuantNegPct(b.max_drawdown_pct)}</strong></div>
            <div class="q-kpi-cell"><span>持仓 / 仓位</span><strong>${b.position_count}只 · ${valView.ratioHtml}</strong></div>
          </div>
          <div class="q-regime-note">
            <b>${escapeHtml(botExecutionLabel(b))}</b>
            ${b.valuation_degraded ? `<div data-bot-valuation-note="1">${escapeHtml(b.valuation_note || '当前实时报价暂缺，未用成本价估算。')}</div>` : ''}
            <div>${escapeHtml(b.regime_note)}</div>
            <div class="flat" style="font-size:11.5px;margin-top:2px">按近 260 日实时行情池动态评估（不足 1 手自动拒单），单日读数可能与全历史回测略有差异</div>
            <div style="margin-top:4px">${tradeDisclosure('qbot-diff-' + b.id, '为什么不同', renderBotReturnExplain(b, arenaRow))}</div>
          </div>
          <div class="q-card-foot">
            <button type="button" class="v2-btn sm primary" data-qbot-detail="${b.id}">${b.execution_version === 'legacy-v1' ? '持仓与日志' : (b.position_count === 0 && b.pending_signals.length > 0 ? `信号与跟单 (${b.pending_signals.length})` : '信号与成交')}</button>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              ${b.valuation_degraded ? `<button type="button" class="v2-btn sm" data-qbot-retry="${b.id}">重试估值</button>` : ''}
              ${b.execution_version === 'open-v2' ? `
                ${b.status === 'active' ? `<button type="button" class="v2-btn sm" data-qbot-sync="${b.id}"${syncDisabledAttr}>立即同步</button>` : ''}
                <button type="button" class="v2-btn sm" data-qbot-toggle="${b.id}" data-next-act="${b.status === 'active' ? 'pause' : 'resume'}">${b.status === 'active' ? '暂停' : '恢复'}</button>
                <button type="button" class="v2-btn sm" data-qbot-del="${b.id}" title="保留历史记录并撤销待执行信号">归档</button>
              ` : ''}
            </div>
          </div>
        </div>
      `;
    }).join('')
    : '<div class="q-card" style="grid-column:1 / -1;text-align:center;padding:24px;color:var(--text-sub)">还没有策略舱。先看下方的策略规则和历史回撤，启动后才会建立独立模拟账户。<button type="button" class="v2-btn sm" data-start="timing">查看成交示例</button></div>';

  const renderStrategyCardHtml = st => {
    const isUnavailable = st.status === 'unavailable' || st.available === false || !st.metrics;
    const incompleteOpen = incompleteIds.has(String(st.id));
    const cardStatus = incompleteOpen ? 'incomplete' : (isUnavailable ? 'unavailable' : 'ready');
    const openWarning = incompleteOpen ? `
      <div class="q-regime-note" style="min-width:0;white-space:normal;overflow-wrap:anywhere">
        <span class="pill watch" style="white-space:normal">历史开盘证据待补齐</span>
        部分交易日无法确认开盘时能否成交，收益与回撤仅供参考。此策略不参与默认推荐。
      </div>` : '';
    const riskWarningHtml = st.risk_warning ? `
      <div class="q-risk-warning">⚠ ${escapeHtml(st.risk_warning)}</div>` : '';
    if (isUnavailable) {
      return `
        <div class="q-card" data-qstrat-id="${escapeHtml(st.id)}" data-qstrat-status="${escapeHtml(cardStatus)}">
          <div class="q-card-head">
            <div class="q-card-title">
              <span>${escapeHtml(st.name)}</span>
              <span class="pill ${escapeHtml(st.category_tone)}">${escapeHtml(st.category)}</span>
              <span class="board-tag">${escapeHtml(st.default_pool_label)}</span>
              <span class="pill watch">体检暂不可用</span>
            </div>
          </div>
          <p class="q-card-tagline">${escapeHtml(st.tagline)}</p>
          ${riskWarningHtml}
          ${openWarning}
          <div class="q-kpi-4">
            <div class="q-kpi-cell"><span>历史年化</span><strong class="flat">—</strong></div>
            <div class="q-kpi-cell"><span>区间累计超额（较 510300）</span><strong class="flat">—</strong></div>
            <div class="q-kpi-cell"><span>最大回撤</span><strong class="flat">—</strong></div>
            <div class="q-kpi-cell"><span>夏普比率</span><strong class="flat">—</strong></div>
          </div>
          <div class="q-signal-row" data-qstrat-unavailable-note="1">
            <span class="pill watch">暂不可用</span>
            <span style="font-size:12px;color:var(--text-sub)">${escapeHtml(st.unavailable_reason || '历史行情未齐备，未展示残缺结果')}</span>
          </div>
          <div class="q-card-foot">
            <span style="font-size:11px;color:var(--text-sub)">历史数据未齐备 · 不缩减标的池、不伪造空仓</span>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <button type="button" class="v2-btn sm primary" data-qstrat-retry="${escapeHtml(st.id)}">重试体检</button>
              <button type="button" class="v2-btn sm" data-qstrat-bt="${escapeHtml(st.id)}" disabled title="当前策略历史行情未齐备，请先重试体检">回测调参</button>
              <button type="button" class="v2-btn sm" data-qstrat-start="${escapeHtml(st.id)}" disabled title="当前策略历史行情未齐备，请先重试体检">按本金试跑</button>
            </div>
          </div>
        </div>
      `;
    }
    const m = st.metrics;
    const allSigs = st.current_signals || [];
    const signalsBlocked = blockedSignalIds.has(String(st.id));
    const emptySignalText = signalsBlocked ? '开盘证据待核验，暂停生成新信号' : '当前避险空仓';
    const renderSigChip = sig => `<a class="q-signal-chip" href="#watch?code=${escapeHtml(encodeURIComponent(sig.code))}">${escapeHtml(sig.name)} <span>${escapeHtml(fmtNum(sig.target_weight_pct, 1))}%</span></a>`;
    const headChips = allSigs.slice(0, 3).map(renderSigChip).join('');
    const restSigs = allSigs.slice(3);
    const restChips = restSigs.map(renderSigChip).join('');
    const sigTitle = allSigs.length === 0
      ? '本期 0 只：'
      : (restSigs.length > 0 ? `本期 ${allSigs.length} 只 · 先看 3 只：` : `本期 ${allSigs.length} 只：`);
    const sigMoreHtml = restSigs.length > 0
      ? `<span data-qstrat-sig-extra="${escapeHtml(st.id)}" hidden style="display:none;flex-wrap:wrap;gap:6px">${restChips}</span><button type="button" class="v2-btn sm" data-qstrat-sig-toggle="${escapeHtml(st.id)}" data-more-count="${restSigs.length}" aria-expanded="false">展开其余 ${restSigs.length} 只</button>`
      : '';
    const excessHtml = isFiniteQuantNum(m.excess_return_pct)
      ? `${fmtExcess(m.excess_return_pct)} 个百分点<small class="flat" style="display:block;font-size:11px;font-weight:500">${escapeHtml(m.period_start)}~${escapeHtml(m.period_end)}（累计 ${fmtQuantPct(m.total_return_pct)} vs ETF ${fmtQuantPct(m.benchmark_return_pct)}）</small>`
      : '—';
    return `
      <div class="q-card" data-qstrat-id="${escapeHtml(st.id)}" data-qstrat-status="${escapeHtml(cardStatus)}">
        <div class="q-card-head">
          <div class="q-card-title">
            <span>${escapeHtml(st.name)}</span>
            ${recIdSet.has(st.id) ? `<span class="pill bull" data-qstrat-rec-badge="${escapeHtml(st.id)}">★ 当前行情推荐</span>` : ''}
            ${m.recent_headwind ? `<span class="pill watch" title="近 60 交易日相对基准超额 ${escapeHtml(isFiniteQuantNum(m.recent_60d_excess_pct) ? fmtExcess(m.recent_60d_excess_pct) + ' 个百分点' : '—')}">近期风格逆风</span>` : ''}
            <span class="pill ${escapeHtml(st.category_tone)}">${escapeHtml(st.category)}</span>
            <span class="board-tag">${escapeHtml(st.default_pool_label)}</span>
          </div>
        </div>
        <p class="q-card-tagline">${escapeHtml(st.tagline)}</p>
        ${riskWarningHtml}
        ${openWarning}
        ${recIdSet.has(st.id) && st.plain_guide?.suitable_for ? `<p class="q-card-suitable">适合：${escapeHtml(st.plain_guide.suitable_for)}</p>` : ''}
        <div class="q-kpi-4">
          <div class="q-kpi-cell"><span>历史年化</span><strong class="${signClass(m.annual_return_pct)}">${fmtQuantPct(m.annual_return_pct)}</strong></div>
          <div class="q-kpi-cell"><span>区间累计超额（较 510300）</span><strong class="${signClass(m.excess_return_pct)}">${excessHtml}</strong></div>
          <div class="q-kpi-cell"><span>最大回撤</span><strong class="${isFiniteQuantNum(m.max_drawdown_pct) ? 'down' : 'flat'}">${isFiniteQuantNum(m.max_drawdown_pct) ? '-' + fmtNum(m.max_drawdown_pct) + '%' : '—'}</strong></div>
          <div class="q-kpi-cell"><span>夏普(性价比) ${termHelp('sharpe')}</span><strong>${fmtNum(m.sharpe_ratio, 2)}</strong></div>
        </div>
        <div class="q-signal-row" data-qstrat-sig-count="${allSigs.length}">
          <span>${sigTitle}</span>
          ${headChips || `<span class="pill ${signalsBlocked ? 'watch' : 'neutral'}">${escapeHtml(emptySignalText)}</span>`}
          ${sigMoreHtml}
        </div>
        <div class="q-card-foot">
          <span style="font-size:11px;color:var(--text-sub)">回测 ${escapeHtml(m.period_start)}~${escapeHtml(m.period_end)}（${escapeHtml(m.trade_count)}笔） · <span class="pill ${m.universe_mode === 'pit_weekly' ? 'bull' : (m.has_survivorship_bias ? 'watch' : 'neutral')}">${escapeHtml(m.universe_mode === 'pit_weekly' ? '历史周名单' : (m.universe_mode === 'etf_fixed' ? '固定核心ETF池' : '当前活跃股回看'))}</span></span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            <button type="button" class="v2-btn sm" data-qstrat-bt="${escapeHtml(st.id)}">${st.shelf_tier === 'research_control' ? '查看对照回测' : '回测调参'}</button>
            ${st.shelf_tier === 'research_control'
              ? '<span class="pill neutral" title="历史实证为高磨损负期望研究对照策略，仅供对照回测，已禁止创建模拟舱">仅供对照 · 禁建舱</span>'
              : `<button type="button" class="v2-btn sm primary" data-qstrat-start="${escapeHtml(st.id)}">按本金试跑</button>`}
          </div>
        </div>
      </div>
    `;
  };

  const archivedBots = Array.isArray(quantData.archived_bots) ? quantData.archived_bots : [];
  const archivedShelfHtml = archivedBots.length
    ? `<details class="q-archived-shelf" id="q-archived-shelf">
        <summary>已归档策略舱（${archivedBots.length}）· 保留历史记录，可随时恢复</summary>
        <div class="q-archived-list">
          ${archivedBots.map(ab => `
            <div class="q-archived-row" data-qarchived-id="${ab.id}">
              <div>
                <b>${escapeHtml(ab.name)}</b>
                <span class="board-tag">${escapeHtml(ab.pool_label)}</span>
                <small class="flat">初始 ${fmtMoney(ab.initial_cash)} · 归档于 ${escapeHtml((ab.archived_at || '').slice(0, 16))}</small>
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                ${ab.execution_version === 'open-v2' ? `<button type="button" class="v2-btn sm" data-qbot-unarchive="${ab.id}">恢复到列表</button>` : ''}
              </div>
            </div>
          `).join('')}
        </div>
      </details>`
    : '';

  const coreStrategies = strategies.filter(st => st.shelf_tier !== 'research_control');
  const controlStrategies = strategies.filter(st => st.shelf_tier === 'research_control');
  const stratCardsHtml = coreStrategies.map(renderStrategyCardHtml).join('');
  const researchShelfHtml = controlStrategies.length
    ? `<details id="q-research-shelf" class="q-research-shelf">
        <summary>研究对照区 · ${controlStrategies.length} 套高回撤/负期望对照规则（仅供历史对照，不建议跟跑）</summary>
        <div class="quant-strategy-grid">${controlStrategies.map(renderStrategyCardHtml).join('')}</div>
      </details>`
    : '';

  const readyCsPresets = (Array.isArray(quantData.core_satellite) ? quantData.core_satellite : [])
    .filter(cs => cs && cs.available !== false);
  const csDefaultCap = (typeof TodayBrief !== 'undefined' && TodayBrief.RefCapital)
    ? TodayBrief.RefCapital.get().capital
    : 500000;
  const csBannerHtml = readyCsPresets.length ? `
    <section class="v2-card cs-banner" id="q-cs-banner" aria-label="核心-卫星全天候双舱组合">
      <div class="cs-banner-head">
        <div>
          <span class="pill bull">核心-卫星全天候双舱</span>
          <h2>ETF 资产轮动（50%）+ 股票主力策略（50%）</h2>
          <p>一键创建 2 个独立开盘模拟舱，兼顾跨资产回撤控制与沪深 300 弹性收益。</p>
        </div>
        <div class="cs-cap-select" role="group" aria-label="选择双舱总本金">
          <span>总本金</span>
          ${[200000, 500000, 1000000].map(c => `<button type="button" class="v2-btn sm${Math.abs(csDefaultCap - c) < 1 ? ' primary' : ''}" data-cs-cap="${c}" aria-pressed="${Math.abs(csDefaultCap - c) < 1}">${Math.round(c / 10000)}万</button>`).join('')}
        </div>
      </div>
      <div class="cs-preset-grid">
        ${readyCsPresets.map(cs => {
          const pid = String(cs.preset_id || cs.id || '');
          return `<div class="cs-preset-card" data-cs-preset="${escapeHtml(pid)}">
            <div class="cs-preset-title">
              <b>${escapeHtml(cs.name || pid)}</b>
              ${cs.tagline ? `<small>${escapeHtml(cs.tagline)}</small>` : ''}
            </div>
            <div class="cs-preset-metrics">
              <span>年化 <strong class="${signClass(cs.annual_return_pct)}">${fmtQuantPct(cs.annual_return_pct)}</strong></span>
              <span>最大回撤 <strong class="down">${isFiniteQuantNum(cs.max_drawdown_pct) ? '-' + fmtNum(cs.max_drawdown_pct) + '%' : '—'}</strong></span>
              <span>夏普(性价比) ${termHelp('sharpe')} <strong>${fmtNum(cs.sharpe_ratio, 2)}</strong></span>
            </div>
            <div class="cs-preset-foot">
              <button type="button" class="v2-btn sm primary" data-cs-launch="${escapeHtml(pid)}" data-cs-confirm="0">一键启动双舱</button>
            </div>
          </div>`;
        }).join('')}
      </div>
    </section>
  ` : '';

  screen.innerHTML = `
    ${renderTradeModeBarHtml(
      'quant',
      `<span class="session-tag" style="margin:0"><i class="session-dot${quantData.session.is_trading_hours ? ' live' : ''}"></i><span>盘后自动推进 · T日收盘信号 T+1开盘撮合</span></span>`
        + (activeCount > 0 ? `<button type="button" class="v2-btn sm" id="q-sync-all-btn"${hasDegradedBot ? ' disabled title="部分策略舱缺少实时报价，可单独同步其他策略舱"' : ''}>同步全部运行策略</button>` : ''),
      activeCount
    )}

    <div class="quant-stack">
      ${recBarHtml}
      ${csBannerHtml}
      <section class="quant-arena-grid">
        <div class="v2-card side-card">
          <h2><span>同场竞技 · 手动 vs 量化收益曲线</span>${commonRangeShort ? `<span class="board-tag">共同区间 ${escapeHtml(commonRangeShort)}</span>` : ''}</h2>
          ${arena.dates.length < 2
            ? '<div style="padding:26px 14px;text-align:center;color:var(--text-sub);font-size:12.5px">刚新建策略舱，需积累至少 2 个共同交易日后绘制同场对比曲线（可先查看下方历史回测与当前模拟持仓）。</div>'
            : renderMultiCurveSvg(arena.dates, arena.series)}
        </div>
        <div class="v2-card side-card">
          <h2><span>模拟账户区间排名</span>${commonRangeShort ? `<span class="board-tag">共同区间 ${escapeHtml(commonRangeShort)}</span>` : (arena.dates.length ? `<span class="board-tag">${escapeHtml(arena.dates[0])} 至 ${escapeHtml(arena.dates.at(-1))}</span>` : '')}</h2>
          <p class="ledger-note">模拟基准为沪深300指数（000300），策略回测基准为沪深300ETF（510300）。${arena.dates.length < 2 ? '至少需要两个共同净值日才能排名。' : `固定按共同区间 ${escapeHtml(commonStart)} 至 ${escapeHtml(commonEnd)} 首个净值起算，成交费用计入各自累计收益。`}</p>
          <div style="margin-bottom:8px">${tradeDisclosure('qarena-why-diff', '为什么不同（共同区间 vs 已结算 vs 最新估算）', `<div>共同区间以多账户共同首日净值为 0% 起点；累计已结算以初始本金起算并含首日费用；最新估算按最新报价计算，刷新不会改写历史净值。</div>${arenaExplainHtml}`)}</div>
          <div class="v2-table-wrap">
            <table class="v2-table trade-cards trade-ranking">
              <thead><tr><th>排名</th><th>账户 / 策略</th><th>最新总资产</th><th>共同区间收益${commonRangeShort ? `<br><small>${escapeHtml(commonRangeShort)}</small>` : ''}</th><th>超额<br>（百分点）</th><th>历史最大回撤</th><th>仓位</th></tr></thead>
              <tbody>${leaderRows}</tbody>
            </table>
          </div>
        </div>
      </section>

      <section class="v2-card side-card">
        <h2>
          <span>我的自动量化策略舱（${bots.length}）</span>
          <span style="font-size:12px;color:var(--text-sub);font-weight:500">盘后生成信号，按下一交易日可核实的开盘价模拟成交。待执行信号不计入成交或收益。</span>
        </h2>
        <div class="quant-bots-grid">${botsHtml}</div>
        ${archivedShelfHtml}
      </section>

      <section class="v2-card side-card">
        <h2>
          <span>经典策略 · ${strategies.length} 套模拟规则</span>
          <a class="v2-btn sm" href="#screener?view=selection">按本金比较选股策略 →</a>
          <span style="font-size:12px;color:var(--text-sub);font-weight:500">下方按 100 万元回测，已计税费和滑点。按自己的本金试算后，可另行确认启动模拟。</span>
        </h2>
        <div class="quant-strategy-grid">${stratCardsHtml}</div>
        ${researchShelfHtml}
      </section>
    </div>
  `;

  bindTradeModeBar(screen);
  bindTradeDisclosures(screen);

  for (const btn of screen.querySelectorAll('[data-qstrat-sig-toggle]')) {
    btn.onclick = () => {
      const sid = btn.dataset.qstratSigToggle;
      const moreCount = Number(btn.dataset.moreCount || 0);
      const extra = screen.querySelector(`[data-qstrat-sig-extra="${sid}"]`);
      if (!extra) return;
      const expanded = btn.getAttribute('aria-expanded') === 'true';
      extra.hidden = expanded;
      extra.style.display = expanded ? 'none' : 'inline-flex';
      btn.setAttribute('aria-expanded', String(!expanded));
      btn.textContent = expanded ? `展开其余 ${moreCount} 只` : `收起其余 ${moreCount} 只`;
    };
  }

  const syncAllBtn = byId('q-sync-all-btn');
  if (syncAllBtn) {
    syncAllBtn.onclick = async () => {
      if (syncAllBtn.disabled) return;
      syncAllBtn.disabled = true;
      syncAllBtn.textContent = '正在同步…';
      try {
        const next = await api('/api/v2/quant/bots/action', 'POST', {action: 'sync_all'});
        invalidateDataCache();
        if (seq !== navGeneration || redirectingToAuth || tradeTab !== 'quant') return;
        const waiting = next.bots.filter(bot => bot.pending_close_date).length;
        showToast(`已同步 ${next.synced_count} 个运行中策略舱${waiting ? `，另有 ${waiting} 个待结算` : ''}`);
        mountQuantAutoDom(screen, seq, next, params);
      } catch (err) {
        if (seq !== navGeneration || redirectingToAuth || tradeTab !== 'quant') return;
        showToast(displayError(err));
        if (syncAllBtn.isConnected) {
          syncAllBtn.disabled = false;
          syncAllBtn.textContent = '同步全部运行策略';
        }
      }
    };
  }

  for (const b of screen.querySelectorAll('[data-qbot-detail]')) {
    b.onclick = () => {
      const found = bots.find(x => x.id === Number(b.dataset.qbotDetail));
      if (found) openQuantBotModal(found, refreshQuantInPlace, arenaByBotId.get(found.id) || null);
    };
  }

  for (const b of screen.querySelectorAll('[data-qbot-retry]')) {
    b.onclick = async () => {
      const targetId = Number(b.dataset.qbotRetry);
      b.disabled = true;
      b.textContent = '重试中…';
      try {
        const fresh = await fetchQuantOverview(true);
        if (seq !== navGeneration || redirectingToAuth || tradeTab !== 'quant') return;
        const nextBot = (fresh.bots || []).find(x => x.id === targetId);
        mountQuantAutoDom(screen, seq, fresh, params);
        showToast(nextBot && nextBot.valuation_degraded ? '实时报价仍未恢复，请稍后重试' : '已恢复策略舱实时估值');
      } catch (err) {
        showToast(displayError(err));
        if (b.isConnected) {
          b.disabled = false;
          b.textContent = '重试估值';
        }
      }
    };
  }

  for (const b of screen.querySelectorAll('[data-qbot-sync]')) {
    b.onclick = async () => {
      if (b.disabled) return;
      b.disabled = true;
      try {
        const updated = await api('/api/v2/quant/bots/action', 'POST', {bot_id: Number(b.dataset.qbotSync), action: 'sync'});
        invalidateDataCache();
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast(updated.pending_close_date ? `「${updated.name}」收盘待结算` : `已同步「${updated.name}」至最新交易日`);
        renderRoute(false);
      } catch (err) {
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast(displayError(err));
        if (b.isConnected) b.disabled = false;
      }
    };
  }

  for (const b of screen.querySelectorAll('[data-qbot-toggle]')) {
    b.onclick = async () => {
      b.disabled = true;
      try {
        await api('/api/v2/quant/bots/action', 'POST', {bot_id: Number(b.dataset.qbotToggle), action: b.dataset.nextAct});
        invalidateDataCache();
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast(b.dataset.nextAct === 'pause' ? '已暂停自动运行' : '已恢复自动运行');
        renderRoute(false);
      } catch (err) {
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast(displayError(err));
        if (b.isConnected) b.disabled = false;
      }
    };
  }

  for (const b of screen.querySelectorAll('[data-qbot-del]')) {
    b.onclick = async () => {
      b.disabled = true;
      try {
        await api('/api/v2/quant/bots/action', 'POST', {bot_id: Number(b.dataset.qbotDel), action: 'delete'});
        invalidateDataCache();
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast('策略舱已归档，可在下方「已归档策略舱」随时恢复');
        renderRoute(false);
      } catch (err) {
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast(displayError(err));
        if (b.isConnected) b.disabled = false;
      }
    };
  }

  for (const b of screen.querySelectorAll('[data-qbot-unarchive]')) {
    b.onclick = async () => {
      b.disabled = true;
      try {
        const restored = await api('/api/v2/quant/bots/action', 'POST', {bot_id: Number(b.dataset.qbotUnarchive), action: 'unarchive'});
        invalidateDataCache();
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast(`已恢复策略舱「${restored.name || ''}」（当前为已暂停状态，可按需点恢复运行）`);
        renderRoute(false);
      } catch (err) {
        if (seq !== navGeneration || redirectingToAuth) return;
        showToast(displayError(err));
        if (b.isConnected) b.disabled = false;
      }
    };
  }

  for (const b of screen.querySelectorAll('[data-qstrat-retry]')) {
    b.onclick = async () => {
      const targetId = b.dataset.qstratRetry;
      b.disabled = true;
      b.textContent = '重试中…';
      try {
        const fresh = await fetchQuantOverview(true);
        if (seq !== navGeneration || redirectingToAuth || tradeTab !== 'quant') return;
        const nextSt = (fresh.strategies || []).find(x => x.id === targetId);
        mountQuantAutoDom(screen, seq, fresh, params);
        showToast(
          nextSt && nextSt.available !== false && nextSt.status !== 'unavailable'
            ? `已恢复「${nextSt.name}」历史体检`
            : (nextSt?.unavailable_reason || '历史行情仍未齐备，请稍后重试')
        );
      } catch (err) {
        showToast(displayError(err));
        if (b.isConnected) {
          b.disabled = false;
          b.textContent = '重试体检';
        }
      }
    };
  }

  for (const b of screen.querySelectorAll('[data-qstrat-bt]')) {
    b.onclick = () => {
      if (b.disabled) return;
      const st = strategies.find(x => x.id === b.dataset.qstratBt);
      if (!st || st.status === 'unavailable' || st.available === false) return;
      // 教学代点或触屏点击时，弹窗应记住策略入口，不能记住即将移除的教学按钮。
      b.focus({preventScroll:true});
      openQuantBacktestModal(st, quantData.pools || [], refreshQuantInPlace);
    };
  }

  for (const b of screen.querySelectorAll('[data-qstrat-start]')) {
    b.onclick = () => {
      if (b.disabled) return;
      const st = strategies.find(x => x.id === b.dataset.qstratStart);
      if (!st || st.status === 'unavailable' || st.available === false) return;
      b.focus({preventScroll:true});
      openQuantBacktestModal(st, quantData.pools || [], refreshQuantInPlace, true);
    };
  }

  for (const b of screen.querySelectorAll('[data-qrec-try]')) {
    b.onclick = () => {
      if (b.disabled || !recIdSet.has(b.dataset.qrecTry)) return;
      const st = strategies.find(x => x.id === b.dataset.qrecTry);
      if (!st || st.status === 'unavailable' || st.available === false) return;
      b.focus({preventScroll:true});
      openQuantBacktestModal(st, quantData.pools || [], refreshQuantInPlace, false, 500000);
    };
  }

  const csBanner = typeof screen.querySelector === 'function' ? screen.querySelector('#q-cs-banner') : byId('q-cs-banner');
  if (csBanner) {
    let csCapital = csDefaultCap;
    for (const cb of csBanner.querySelectorAll('[data-cs-cap]')) {
      cb.onclick = () => {
        csCapital = Number(cb.dataset.csCap) || 500000;
        if (typeof TodayBrief !== 'undefined' && TodayBrief.RefCapital) {
          TodayBrief.RefCapital.set({capital: csCapital});
        }
        for (const other of csBanner.querySelectorAll('[data-cs-cap]')) {
          const act = Number(other.dataset.csCap) === csCapital;
          other.classList.toggle('primary', act);
          other.setAttribute('aria-pressed', String(act));
        }
        for (const lb of csBanner.querySelectorAll('[data-cs-launch]')) {
          lb.dataset.csConfirm = '0';
          lb.textContent = '一键启动双舱';
        }
      };
    }
    for (const lb of csBanner.querySelectorAll('[data-cs-launch]')) {
      lb.onclick = async () => {
        if (lb.disabled) return;
        const pid = lb.dataset.csLaunch;
        if (lb.dataset.csConfirm !== '1') {
          for (const other of csBanner.querySelectorAll('[data-cs-launch]')) {
            other.dataset.csConfirm = '0';
            other.textContent = '一键启动双舱';
          }
          lb.dataset.csConfirm = '1';
          const halfWan = (csCapital / 20000).toFixed(1).replace(/\.0$/, '');
          lb.textContent = `确认建 2 舱（底仓${halfWan}万+卫星${halfWan}万）`;
          return;
        }
        lb.disabled = true;
        lb.textContent = '正在创建双舱…';
        try {
          const res = await api('/api/v2/quant/core-satellite/launch', 'POST', {
            preset_id: pid,
            initial_cash: csCapital,
            pool: 'hs300',
          });
          invalidateDataCache();
          if (seq !== navGeneration || redirectingToAuth || tradeTab !== 'quant') return;
          showToast(`已启动「${res.name || pid}」全天候双舱（共 ${fmtMoney(res.total_cash || csCapital)}）`);
          refreshQuantInPlace();
        } catch (err) {
          if (seq !== navGeneration || redirectingToAuth || tradeTab !== 'quant') return;
          showToast(displayError(err));
          if (lb.isConnected) {
            lb.disabled = false;
            lb.dataset.csConfirm = '0';
            lb.textContent = '一键启动双舱';
          }
        }
      };
    }
  }

  const btParam = params && typeof params.get === 'function' ? params.get('bt') : null;
  if (btParam) {
    const btTarget = strategies.find(x => x.id === btParam && x.status !== 'unavailable' && x.available !== false && Boolean(x.metrics));
    if (btTarget) {
      window.history.replaceState(null, '', '#trade?tab=quant');
      openQuantBacktestModal(btTarget, quantData.pools || [], refreshQuantInPlace, false, csDefaultCap);
    }
  }
}

async function fetchOptionalStock(code, mode) {
  try {
    const ws = await fetchStockWorkspace(code, 'day', mode);
    return ws.unavailable === 'quote' ? null : ws;
  } catch (err) {
    if (redirectingToAuth) throw err;
    logBackgroundWarning(err);
    return null;
  }
}

async function fetchTradeData(params, mode, forceAccount = false, forceQuote = false) {
  if (params.has('order_id')) {
    // 原单核对不走实时撮合，也不刷新其他标的或消耗到价提醒。
    return {acc: await api('/api/v2/account?view=history'), quoteInfo: null};
  }
  const accHit = !forceAccount ? readCache('account') : null;
  const specCode = params.get('code')
    || (accHit && accHit.data.positions[0] ? accHit.data.positions[0].code : (currentCode || 'sh.688256'));
  const quoteHit = !forceQuote ? readCache(stockCacheKey(specCode, 'day', mode)) : null;

  const [acc, specWs] = await Promise.all([
    accHit ? Promise.resolve(accHit.data) : fetchCached('account', '/api/v2/account'),
    quoteHit ? Promise.resolve(quoteHit.data) : fetchOptionalStock(specCode, mode),
  ]);

  const initCode = params.get('code') || currentCode || (acc.positions[0] ? acc.positions[0].code : 'sh.688256');
  let finalWs = specWs;
  if (initCode !== specCode) {
    const matchedHit = !forceQuote ? readCache(stockCacheKey(initCode, 'day', mode)) : null;
    finalWs = matchedHit ? matchedHit.data : await fetchOptionalStock(initCode, mode);
  }
  return {
    acc,
    quoteInfo: finalWs ? finalWs.detail : null,
    initCode,
  };
}

function closeImportPositionsModal() {
  closeModalEl(byId('import-pos-modal'));
}

function chooseImport() {
  const dialog = byId('import-choice');
  const cancel = () => closeModalEl(dialog);
  byId('choice-cancel').onclick = cancel;
  dialog.onclick = e => { if (e.target === dialog) cancel(); };
  dialog.onkeydown = e => {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      cancel();
    }
  };
  byId('choice-sim').onclick = () => {
    cancel();
    openImportPositionsModal(() => {
      if (parseRoute().route === 'personal') navigateTo('trade',{tab:'analytics'});
      else renderRoute(true);
    });
  };
  byId('choice-real').onclick = () => {
    cancel();
    if (parseRoute().route !== 'personal') navigateTo('personal',{view:'import'});
    else PersonalRecords.revealImport();
  };
  openModalEl(dialog, byId('choice-sim'));
}

function openImportPositionsModal(onImported) {
  const modal = byId('import-pos-modal');
  const bodyEl = byId('import-pos-body');
  if (!modal || !bodyEl) return;
  const sampleCsv = '证券代码,证券名称,持仓数量,成本价\n600519,贵州茅台,200,1485.00\n300750,宁德时代,500,206.50\n688256,寒武纪,200,585.00';
  bodyEl.innerHTML = `
    <p class="bt-rule-note">粘贴「代码 股数 成本价」，或选择带表头的 CSV / TSV。合并到手动模拟盘时，同代码持仓按清单覆盖，其他持仓和历史记录保留。</p>
    <form id="imp-pos-form" class="v2-form-grid" autocomplete="off">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <label class="v2-btn sm" style="cursor:pointer">
          <span>选择 CSV / TSV / TXT 文件</span>
          <input type="file" id="imp-file-inp" accept=".csv,.tsv,.txt,text/csv,text/plain">
        </label>
        <button type="button" class="v2-btn sm" id="imp-fill-sample">填入示例格式</button>
      </div>
      <label class="v2-field">
        <span>持仓清单文本</span>
        <textarea id="imp-raw-text" rows="4" maxlength="204800" placeholder="${escapeHtml(sampleCsv)}" required></textarea>
      </label>
      <label class="v2-field">
        <span>同步可用现金（元，选填）</span>
        <input type="number" id="imp-cash" min="0" max="100000000" step="0.01" placeholder="留空则保留当前模拟账户可用现金">
      </label>
      <div id="imp-preview-box" role="status" tabindex="-1"></div>
      <div class="v2-modal-foot">
        <button type="button" class="v2-btn" id="imp-preview-btn">预览导入</button>
        <button type="button" class="v2-btn primary" id="imp-apply-btn" disabled>确认合并到模拟盘</button>
      </div>
    </form>
  `;
  openModalEl(modal, byId('import-pos-close'));

  const fileInp = byId('imp-file-inp');
  const txtEl = byId('imp-raw-text');
  const prevBox = byId('imp-preview-box');
  const prevBtn = byId('imp-preview-btn');
  const applyBtn = byId('imp-apply-btn');

  const form = byId('imp-pos-form');
  const cash = byId('imp-cash');
  const openSeq = navGeneration;
  let revision = 0;
  let approved = null;
  const current = () => form.isConnected && !modal.hidden && openSeq === navGeneration;
  const invalidate = () => {
    revision++;
    approved = null;
    applyBtn.disabled = true;
    prevBox.replaceChildren();
  };
  modalCloseHooks.set(modal, () => bodyEl.replaceChildren());
  form.oninput = invalidate;
  byId('imp-fill-sample').onclick = () => {
    invalidate();
    txtEl.value = sampleCsv;
    txtEl.focus();
  };
  fileInp.onchange = () => {
    const f = fileInp.files[0];
    if (!f) return;
    fileInp.value = '';
    invalidate();
    txtEl.value = '';
    if (f.size > 200 * 1024) {
      showToast('持仓文件不能超过 200KB');
      return;
    }
    const selected = revision;
    const reader = new FileReader();
    reader.onerror = () => {
      if (current() && revision === selected) showToast('文件读取失败，请重新选择或直接粘贴');
    };
    reader.onload = () => {
      if (!current() || revision !== selected) return;
      try {
        txtEl.value = new TextDecoder('utf-8', {fatal: true}).decode(reader.result);
      } catch (err) {
        if (!(err instanceof TypeError)) throw err;
        txtEl.value = new TextDecoder('gb18030').decode(reader.result);
      }
    };
    reader.readAsArrayBuffer(f);
  };

  prevBtn.onclick = async () => {
    invalidate();
    if (!form.reportValidity()) return;
    const selected = revision;
    const payload = {raw_text: txtEl.value, mode: 'merge', cash: cash.value === '' ? null : cash.valueAsNumber};
    prevBtn.disabled = true;
    prevBtn.textContent = '解析中…';
    try {
      const res = await api('/api/v2/account/import', 'POST', {...payload, dry_run: true});
      if (!current() || revision !== selected) return;
      const col = n => n === null ? '缺列' : `第 ${n} 列`;
      const rows = res.items.map(it => `
        <li>
          <strong>${it.change === 'add' ? '新增' : '覆盖'} · ${it.name === it.code ? '' : escapeHtml(it.name) + ' '}${escapeHtml(it.code)}</strong>
          <small>第 ${it.line} 行　${it.cells.map(c => c === '' ? '（空）' : escapeHtml(c)).join(' ｜ ')}</small>
          <dl>
            <div><dt>股数</dt><dd>${it.quantity}</dd></div>
            <div><dt>成本价</dt><dd>${it.avg_cost === null ? '待补成本' : fmtNum(it.avg_cost, 4)}</dd></div>
            <div><dt>现价</dt><dd>${it.confirmed_price === null ? '待估值' : fmtNum(it.confirmed_price, priceDigitsForCode(it.code))}</dd></div>
            <div><dt>市值</dt><dd>${fmtMoney(it.market_value)}</dd></div>
            <div><dt>浮动盈亏</dt><dd class="${signClass(it.pnl)}">${it.pnl === null ? '—' : `${fmtMoney(it.pnl)} (${fmtPct(it.pnl_pct)})`}</dd></div>
          </dl>
        </li>`).join('');
      prevBox.innerHTML = `
        <strong>代码 ${col(res.mapping.code)} · 股数 ${col(res.mapping.quantity)} · 成本价 ${col(res.mapping.avg_cost)}</strong>
        <div>可用现金 ${fmtMoney(res.cash_before)} → ${fmtMoney(res.cash_after)}</div>
        <div style="font-size:12px;color:var(--text-sub)">说明：导入持仓成本会同步计入账户期初投入基准，用于准确核算后续盈亏；留空现金时可用现金保持不变。</div>
        <div>清单市值 ${res.total_market_value === null ? '待估值' : fmtMoney(res.total_market_value)} · 保留 ${res.retained.length} 只 ${res.retained.map(escapeHtml).join('、')}</div>
        ${res.preview_token === null ? '<strong class="imp-warn">请修正以下问题后重新预览。</strong>' : ''}
        ${res.warnings.map(msg => `<div class="imp-warn">${escapeHtml(msg)}</div>`).join('')}
        <ul>${rows}</ul>`;
      if (res.preview_token !== null) {
        approved = {...payload, dry_run: false, preview_token: res.preview_token};
        applyBtn.disabled = false;
      }
      prevBox.focus();
    } catch (err) {
      if (current() && revision === selected) prevBox.textContent = displayError(err);
    } finally {
      prevBtn.disabled = false;
      prevBtn.textContent = '预览导入';
    }
  };

  // 只有显式激活确认按钮才能入账，现金输入框的回车不能触发合并。
  form.onsubmit = ev => ev.preventDefault();
  applyBtn.onclick = async () => {
    if (!current() || approved === null) return;
    const submission = approved;
    approved = null;
    for (const el of form.elements) el.disabled = true;
    applyBtn.textContent = '正在合并…';
    try {
      const res = await api('/api/v2/account/import', 'POST', submission);
      if (openSeq !== navGeneration) return;
      if (current()) closeImportPositionsModal();
      showToast(`已合并 ${res.imported_count} 只持仓到手动模拟盘`);
      if (onImported) onImported();
    } catch (err) {
      if (!current()) return;
      for (const el of form.elements) el.disabled = false;
      invalidate();
      prevBox.textContent = displayError(err);
      applyBtn.textContent = '确认合并到模拟盘';
    }
  };
}

function renderStopLossExposureCardHtml(sle) {
  if (!sle || typeof sle !== 'object') return '';
  const items = Array.isArray(sle.items) ? sle.items : [];
  const pendingItems = Array.isArray(sle.pending_items) ? sle.pending_items : [];
  const totalLossYuan = Number(sle.total_max_loss_yuan ?? 0);
  const totalLossPct = Number(sle.total_max_loss_pct ?? 0);
  const protectedCnt = Number(sle.conditional_protected_count ?? 0);
  const unprotectedCnt = Number(sle.unprotected_count ?? 0);
  const pendingCnt = Number(sle.pending_buy_count ?? pendingItems.length);
  const pendingLossYuan = Number(sle.pending_buy_max_loss_yuan ?? 0);
  const pendingLossPct = Number(sle.pending_buy_max_loss_pct ?? 0);

  const pendingBlockHtml = pendingItems.length ? `
    <div class="sl-exposure-pending">
      <div class="sl-exposure-total">
        <span class="pill watch">在途买单预估 ${escapeHtml(pendingCnt)} 笔</span>
        <span>若按挂单价成交并触发止损，预计最多亏损</span>
        <strong class="down">${pendingLossYuan > 0 ? '-' + fmtMoney(pendingLossYuan) : fmtMoney(0)}</strong>
        <small>约占总资产 <b>${fmtNum(pendingLossPct, 2)}%</b>（含双边税费）</small>
      </div>
      <div class="sl-exposure-list">
        ${pendingItems.map(it => {
          const code = String(it.code || '');
          const digits = priceDigitsForCode(code);
          const srcBadge = it.stop_source === 'bracket'
            ? '<span class="pill bull">已挂联动止损</span>'
            : '<span class="pill neutral">按参考止损 (-8%)</span>';
          return `
            <div class="sl-exposure-row">
              <div class="sl-exposure-sym">
                <a href="#watch?code=${encodeURIComponent(code)}">${escapeHtml(it.name || code)}</a>
                <small>${escapeHtml(code)} · 挂买 ${escapeHtml(it.quantity)} 股</small>
                ${srcBadge}
              </div>
              <div class="sl-exposure-px">
                <span>挂单价 <b>${fmtNum(it.order_price, digits)}</b></span>
                <span>止损 <b class="down">${fmtNum(it.stop_price, digits)}</b></span>
              </div>
              <div class="sl-exposure-loss">
                <strong class="down">-${fmtMoney(it.max_loss_yuan || 0)}</strong>
                <small>占资产 ${fmtNum(it.max_loss_pct || 0, 2)}%</small>
              </div>
            </div>
          `;
        }).join('')}
      </div>
    </div>
  ` : '';

  if (!items.length) {
    return `
      <section class="v2-card side-card sl-exposure-card" id="ana-sl-exposure" style="margin-bottom:14px">
        <h2><span>持仓破位最大风险敞口</span><span class="board-tag">${pendingItems.length ? `空仓 · 含 ${pendingCnt} 笔在途买单` : '空仓'}</span></h2>
        <div class="sl-exposure-empty">当前空仓，破位风险敞口 ¥0.00${pendingItems.length ? '（收盘后挂单将在下一交易日开盘撮合，下方为成交后预估风险）' : ''}</div>
        ${pendingBlockHtml}
      </section>
    `;
  }

  const rowsHtml = items.map(it => {
    const code = String(it.code || '');
    const name = String(it.name || code);
    const digits = priceDigitsForCode(code);
    const qty = Number(it.quantity ?? it.qty ?? 0);
    const price = it.price;
    const stopPx = it.stop_price ?? it.stop_loss_price ?? it.effective_stop_price;
    const lossYuan = Number(it.max_loss_yuan ?? 0);
    const lossPct = it.max_loss_pct;
    const src = String(it.source ?? it.stop_source ?? it.protection_type ?? '').toLowerCase();
    const isCond = src === 'conditional' || (it.protected === true && src !== 'reference_8pct' && src !== 'partial');
    const isPartial = src === 'partial' || (Number(it.protected_qty || 0) > 0 && Number(it.protected_qty || 0) < qty);
    const badgeHtml = isCond
      ? '<span class="pill bull">条件止损</span>'
      : (isPartial
          ? '<span class="pill watch">部分条件单 + 参考</span>'
          : '<span class="pill neutral">参考止损 (-8%)</span>');
    return `
      <div class="sl-exposure-row">
        <div class="sl-exposure-sym">
          <a href="#watch?code=${encodeURIComponent(code)}">${escapeHtml(name)}</a>
          <small>${escapeHtml(code)} · ${escapeHtml(qty)} 股</small>
          ${badgeHtml}
        </div>
        <div class="sl-exposure-px">
          <span>现价 <b>${fmtNum(price, digits)}</b></span>
          <span>止损 <b class="down">${fmtNum(stopPx, digits)}</b></span>
        </div>
        <div class="sl-exposure-loss">
          <strong class="down">${lossYuan > 0 ? '-' + fmtMoney(lossYuan) : fmtMoney(0)}</strong>
          ${lossPct !== null && lossPct !== undefined && Number.isFinite(Number(lossPct)) ? `<small>占资产 ${fmtNum(lossPct, 2)}%</small>` : ''}
        </div>
      </div>
    `;
  }).join('');

  return `
    <section class="v2-card side-card sl-exposure-card" id="ana-sl-exposure" style="margin-bottom:14px">
      <h2>
        <span>持仓破位最大风险敞口</span>
        <span class="board-tag">含卖出税费估算</span>
      </h2>
      <div class="sl-exposure-summary">
        <div class="sl-exposure-total">
          <span>若全部持仓触发止损</span>
          <strong class="down">${totalLossYuan > 0 ? '-' + fmtMoney(totalLossYuan) : fmtMoney(0)}</strong>
          <small>约占总资产 <b>${fmtNum(totalLossPct, 2)}%</b></small>
        </div>
        <div class="sl-exposure-counts">
          <span class="pill bull">已设条件止损 ${escapeHtml(protectedCnt)} 只</span>
          <span class="pill ${unprotectedCnt > 0 ? 'watch' : 'neutral'}">仅参考止损 ${escapeHtml(unprotectedCnt)} 只</span>
        </div>
      </div>
      <div class="sl-exposure-list">${rowsHtml}</div>
      ${pendingBlockHtml}
    </section>
  `;
}

function mountTradeAnalyticsDom(screen, seq, ana, params) {
  const att = ana.attribution || {};
  const disc = ana.discipline || {};
  const pr = ana.portfolio_risk || {};
  const corr = pr.correlation || {codes: [], names: [], matrix: [], high_corr_pairs: []};

  const warnBanner = (Array.isArray(pr.risk_warnings) && pr.risk_warnings.length)
    ? `
      <div class="v2-card side-card" style="margin-bottom:12px;border-color:var(--watch-c);background:var(--watch-bg)">
        <div style="font-weight:780;font-size:13.5px;color:var(--watch-c);margin-bottom:4px">⚠ 组合风控与集中度诊断提醒</div>
        <ul class="bullet-list">${pr.risk_warnings.map(w => `<li>${escapeHtml(w)}</li>`).join('')}</ul>
      </div>
    `
    : '';

  const indRows = (pr.industry_exposure || []).map(item => `
    <div class="exposure-row">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(item.industry)}${(item.codes || []).length ? '：' + (item.codes || []).join('、') : ''}"><b>${escapeHtml(formatIndustryDisplay(item.industry))}</b> <small class="flat">(${item.stock_count})</small></span>
      <div class="exposure-track"><div class="exposure-fill${item.classified && item.weight_pct >= 40 ? ' high' : ''}" style="width:${Math.min(100, item.weight_pct)}%"></div></div>
      <b style="text-align:right">${fmtNum(item.weight_pct, 1)}%</b>
    </div>
  `).join('');

  let corrHtml = '<div style="padding:24px 12px;text-align:center;color:var(--text-sub);font-size:12.5px">持有 2 只及以上标的时，自动测算近 60 日走势同涨同跌联动度，避免买成“一荣俱荣、一损俱损”</div>';
  if (Array.isArray(corr.names) && corr.names.length >= 2 && Array.isArray(corr.matrix)) {
    const headThs = corr.names.map(nm => `<th>${escapeHtml(nm.slice(0, 4))}</th>`).join('');
    const bodyTrs = corr.matrix.map((row, i) => {
      const tds = row.map((v, j) => {
        if (v === null || v === undefined) return '<td class="corr-cell-low">—</td>';
        const cls = i === j ? 'corr-cell-low' : (v >= 0.7 ? 'corr-cell-hi' : (v >= 0.35 ? 'corr-cell-mid' : (v < 0 ? 'corr-cell-neg' : 'corr-cell-low')));
        return `<td class="${cls}">${Number(v).toFixed(2)}</td>`;
      }).join('');
      return `<tr><th>${escapeHtml(corr.names[i].slice(0, 4))}</th>${tds}</tr>`;
    }).join('');
    corrHtml = `
      <div class="v2-table-wrap">
        <table class="corr-table">
          <thead><tr><th>标的</th>${headThs}</tr></thead>
          <tbody>${bodyTrs}</tbody>
        </table>
      </div>
      <div style="margin-top:8px;font-size:11.5px;color:var(--text-sub)">
        组合两两平均相关系数：<b>${corr.avg_pairwise_corr !== null && corr.avg_pairwise_corr !== undefined ? fmtNum(corr.avg_pairwise_corr, 2) : '—'}</b>（≥0.70 高共振红色高亮，<0 对冲绿色高亮）
      </div>
    `;
  }

  const vx = pr.volatility_xray || null;
  let xrayHtml = '<div style="padding:18px 12px;text-align:center;color:var(--text-sub);font-size:12.5px">当前空仓，买入或导入实盘持仓后自动拆解每只股票对账户波动的贡献。</div>';
  let xrayTag = '风险透视';
  if (vx) {
    if (vx.status === 'ready' && Array.isArray(vx.items) && vx.items.length) {
      xrayTag = `近 ${vx.sample_days} 日 · 账户年化波动约 ${fmtNum(vx.account_vol_pct, 1)}%`;
      const xrayRows = vx.items.map(it => {
        const share = Number(it.risk_share_pct) || 0;
        const barW = Math.min(100, Math.max(0, Math.abs(share)));
        const fillCls = it.is_hedge ? ' hedge' : (share >= 50 ? ' high' : '');
        const tag = it.is_hedge
          ? ' <span class="pill bull" style="font-size:10.5px">对冲</span>'
          : (share >= 50 && vx.items.length >= 2 ? ' <span class="pill watch" style="font-size:10.5px">主波动源</span>' : '');
        return `
          <div class="xray-row">
            <span class="xray-name" title="${escapeHtml(it.code)} · 个股年化波动 ${fmtNum(it.stock_vol_pct, 1)}%">
              <span><b>${escapeHtml(it.name)}</b>${tag}</span>
              <small class="flat">占持仓 ${fmtNum(it.basket_weight_pct, 1)}% · 个股波动 ${fmtNum(it.stock_vol_pct, 1)}%</small>
            </span>
            <div class="exposure-track"><div class="exposure-fill${fillCls}" style="width:${barW}%"></div></div>
            <b class="${it.is_hedge ? 'down' : (share >= 50 ? 'up' : '')}" style="text-align:right">${fmtNum(share, 1)}%</b>
          </div>
        `;
      }).join('');
      xrayHtml = `
        <p class="xray-summary">${escapeHtml(vx.summary || '')}</p>
        <div class="exposure-list">${xrayRows}</div>
        <div class="xray-foot">口径：按前 10 大持仓近 ${escapeHtml(vx.sample_days)} 个共同交易日的联动涨跌幅度拆解波动占比（合计 100%）。占比明显高于持仓比例的个股是账户主要波动源；负值（绿色）表示与其他持仓走势互补、能平抑波动。</div>
      `;
    } else if (vx.summary) {
      xrayTag = vx.status === 'degraded' ? '估值暂缺' : (vx.status === 'insufficient_history' ? '样本不足' : '风险透视');
      xrayHtml = `<div style="padding:18px 12px;text-align:center;color:var(--text-sub);font-size:12.5px">${escapeHtml(vx.summary)}</div>`;
    }
  }

  const styleRows = (att.by_style || []).map(st => `
    <tr>
      <td><b>${escapeHtml(st.style)}</b></td>
      <td>${st.trades} 笔</td>
      <td><span class="pill ${st.win_rate_pct >= 50 ? 'bull' : 'watch'}">${fmtNum(st.win_rate_pct, 1)}%</span></td>
      <td>${st.payoff_ratio !== null && st.payoff_ratio !== undefined ? fmtNum(st.payoff_ratio, 2) : '—'}</td>
      <td class="${signClass(st.realized_pnl)}"><b>${st.realized_pnl > 0 ? '+' : ''}${fmtMoney(st.realized_pnl)}</b></td>
    </tr>
  `).join('');

  const closedRows = (att.recent_closed || []).map(tr => `
    <tr>
      <td>${escapeHtml(tr.date)}</td>
      <td><a href="#watch?code=${encodeURIComponent(tr.code)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(tr.name)}</a> <small class="flat">${escapeHtml(tr.code)}</small></td>
      <td><details><summary>${escapeHtml(tr.style)}${tr.partial ? ' · 部分卖出' : ''}</summary>
        <small>成本来源 · ${escapeHtml(tr.cost_styles.join('、'))}。股数先匹配可卖的同来源批次，再按买入顺序扣减。盈亏沿用整笔卖单的移动均价口径。</small>
        ${tr.sources.map(lot => `<div>${lot.buy_id ? `买单 #${escapeHtml(lot.buy_id)} · ${escapeHtml(lot.day)}` : '日期待核实'}
          · ${escapeHtml(lot.style)} · ${escapeHtml(lot.quantity)} 股</div>`).join('')}</details></td>
      <td>${tr.hold_days == null ? '未知' : `${fmtNum(tr.hold_days, 1)} 天`}</td>
      <td class="${signClass(tr.pnl)}"><b>${tr.pnl > 0 ? '+' : ''}${fmtMoney(tr.pnl)}</b></td>
    </tr>
  `).join('');

  screen.innerHTML = `
    ${renderTradeModeBarHtml(
      'analytics',
      '<button type="button" class="v2-btn sm" id="ana-import-btn" title="弹窗选择：核对真实券商交割单（记入实盘账本）或导入期初模拟持仓">导入持仓 / 交割单…</button><button type="button" class="v2-btn sm" id="ana-refresh-btn">刷新分析</button>',
      cachedActiveBotCount
    )}
    ${warnBanner}
    <section class="account-metrics" aria-label="交易归因与风控核心指标">
      <div class="v2-card metric-tile">
        <span>卖出成交 / 胜率</span>
        <strong>${att.win_rate_pct !== null && att.win_rate_pct !== undefined ? fmtNum(att.win_rate_pct, 1) + '%' : '—'}</strong>
        <small>共 ${att.closed_trades || 0} 笔（${att.win_trades || 0}胜 / ${att.loss_trades || 0}负）</small>
      </div>
      <div class="v2-card metric-tile">
        <span>平均盈亏比</span>
        <strong>${att.payoff_ratio !== null && att.payoff_ratio !== undefined ? fmtNum(att.payoff_ratio, 2) : '—'}</strong>
        <small>均盈 ${fmtNum(att.avg_win, 2)} / 均亏 ${fmtNum(att.avg_loss, 2)}</small>
      </div>
      <div class="v2-card metric-tile">
        <span>累计已实现盈亏</span>
        <strong class="${signClass(att.total_realized_pnl)}">${(att.total_realized_pnl || 0) > 0 ? '+' : ''}${fmtMoney(att.total_realized_pnl || 0)}</strong>
        <small>平均持仓 ${att.avg_holding_days !== null && att.avg_holding_days !== undefined ? fmtNum(att.avg_holding_days, 1) + ' 天' : '—'} · 累计税费 ${fmtNum(att.total_fees, 2)} 元</small>
      </div>
      <div class="v2-card metric-tile">
        <span>已知行业最高占比</span>
        <strong class="${(pr.top_industry_weight_pct || 0) >= 40 ? 'up' : ''}">${pr.top_industry_weight_pct == null ? '暂无已知行业' : fmtNum(pr.top_industry_weight_pct, 1) + '%'}</strong>
        <small>单票最高权重 ${fmtNum(pr.max_single_weight_pct || 0, 1)}%</small>
      </div>
      <div class="v2-card metric-tile">
        <span>保护条件覆盖全部股数的持仓</span>
        <strong>${pr.position_count ? `${escapeHtml(disc.fully_protected)}/${escapeHtml(pr.position_count)} 只` : '暂无持仓'}</strong>
        <small title="统计本账户全部历史买入计划中已填写止损价的比例">历史买入计划含止损 ${disc.buy_plans ? `${escapeHtml(disc.plans_with_stop)}/${escapeHtml(disc.buy_plans)}` : '—'}</small>
        <details><summary>看保护数量和计划执行</summary>
          ${disc.protection.map(p => `<div>${escapeHtml(p.code)} · 已设 ${escapeHtml(p.configured_qty)} 股，扣除在途卖单后覆盖 ${escapeHtml(p.protected_qty)}/${escapeHtml(p.quantity)} 股，现可卖 ${escapeHtml(p.sellable_qty)} 股</div>`).join('')}
          <small>监控中的保护条件仍受可卖股数和成交条件限制。</small>
          <div>交易计划 ${escapeHtml(disc.actionable_plans)} · 已关联有效委托 ${escapeHtml(disc.linked_plans)} · 已成交 ${escapeHtml(disc.executed_plans)}</div>
        </details>
      </div>
    </section>

    <div class="analytics-grid-2" style="margin-bottom:14px">
      <section class="v2-card side-card">
        <h2><span>行业与板块仓位暴露</span><span class="board-tag">总仓位 ${fmtNum(pr.position_ratio_pct || 0, 1)}%</span></h2>
        ${pr.industry_exposure.some(row=>!row.classified)
          ? '<small>行业待确认和未穿透的 ETF 单独列出，暂不计算为同一行业。</small>' : ''}
        ${indRows ? `<div class="exposure-list">${indRows}</div>` : '<div style="padding:24px 12px;text-align:center;color:var(--text-sub);font-size:12.5px">当前空仓，买入或导入实盘持仓后自动拆解行业集中度</div>'}
      </section>
      <section class="v2-card side-card">
        <h2><span>持仓同涨同跌联动体检</span><span class="board-tag">近 60 日分散度</span></h2>
        ${corrHtml}
      </section>
    </div>

    <section class="v2-card side-card" id="ana-vol-xray" style="margin-bottom:14px">
      <h2><span>持仓波动风险拆解（谁在带动账户起伏）</span><span class="board-tag">${escapeHtml(xrayTag)}</span></h2>
      ${xrayHtml}
    </section>

    ${renderStopLossExposureCardHtml(ana.stop_loss_exposure)}

    <div class="analytics-grid-2">
      <section class="v2-card side-card">
        <h2><span>分交易模式行为归因</span><span class="board-tag">找出你的赚钱打法</span></h2>
        <div class="v2-table-wrap">
          <table class="v2-table">
            <thead><tr><th>交易模式</th><th>样本数</th><th>胜率</th><th>盈亏比</th><th>净已实现盈亏</th></tr></thead>
            <tbody>${styleRows || '<tr><td colspan="5" style="padding:20px;text-align:center;color:var(--text-sub)">完成首笔卖出后自动按「回踩低吸 / 突破追入 / 量化跟单 / 盘中自主」归因统计</td></tr>'}</tbody>
          </table>
        </div>
      </section>
      <section class="v2-card side-card">
        <h2><span>近期卖出复盘</span></h2>
        <div class="v2-table-wrap">
          <table class="v2-table">
            <thead><tr><th>卖出日</th><th>标的</th><th>买入来源</th><th title="按成交股数加权计算的平均持有交易日">平均持有天数</th><th>实现盈亏</th></tr></thead>
            <tbody>${closedRows || '<tr><td colspan="5" style="padding:20px;text-align:center;color:var(--text-sub)">暂无卖出成交记录</td></tr>'}</tbody>
          </table>
        </div>
      </section>
    </div>
  `;

  bindTradeModeBar(screen);
  byId('ana-import-btn').onclick = chooseImport;
  byId('ana-refresh-btn').onclick = () => {
    invalidateDataCache();
    renderRoute(true);
  };
}

async function loadTradeOrderFocus(params, orders) {
  const rawId = params.get('order_id');
  if (rawId === null) return null;
  const id = Number(rawId);
  if (!/^\d+$/.test(rawId) || !Number.isSafeInteger(id) || id <= 0) {
    return {id: null, archivedOrder: null, error: '委托编号无效'};
  }
  if (orders.some(order => order.id === id)) return {id, archivedOrder: null, error: null};
  try {
    const {order} = await api(`/api/v2/orders?order_id=${encodeURIComponent(id)}`);
    return {id, archivedOrder: order, error: null};
  } catch (err) {
    const error = err.status === 404 ? `未找到订单 #${id}` : `订单 #${id} 读取失败 · ${displayError(err)}`;
    return {id, archivedOrder: null, error};
  }
}

function mountTradeDom(screen, seq, acc, quoteInfo, params, orderFocus = null) {
  const s = acc.summary;
  const initCode = normalizeCodeClient(params.get('code') || params.get('stock') || '') || currentCode || (acc.positions[0] ? acc.positions[0].code : 'sh.688256');
  const initSide = params.get('side') === 'sell' ? 'sell' : 'buy';
  const condList = Array.isArray(acc.conditional_orders) ? acc.conditional_orders : [];
  const corpActions = Array.isArray(acc.corporate_actions) ? acc.corporate_actions : [];

  const posRows = acc.positions.map(p => {
    const pDec = priceDigitsForCode(p.code);
    const protHtml = p.has_protection
      ? `<span class="pill bull" title="已挂条件止损保护">止损 ${fmtNum(p.active_stop_price, pDec)}${p.active_take_profit_price ? ' / 止盈 ' + fmtNum(p.active_take_profit_price, pDec) : ''}</span>`
      : '<span class="pill neutral">未设止损</span>';
    const t1Explain = p.locked_today_qty > 0 && p.sellable_qty === 0
      ? '<div style="font-size:11px;color:var(--watch-c)">今日新买 · 明日(T+1)可卖</div>'
      : (p.locked_today_qty ? `<small class="flat"> (T+1锁${p.locked_today_qty})</small>` : '');
    const valTag = p.valuation_status === 'stale'
      ? `<div style="font-size:10.8px;color:var(--watch-c)">沿用 ${escapeHtml(p.price_date || '上次')} 报价</div>`
      : (p.valuation_status === 'unpriced' ? '<div style="font-size:10.8px;color:var(--watch-c)">暂按成本展示</div>' : '');
    const pctCell = (p.pct_change === null || p.pct_change === undefined)
      ? '<span class="flat">待刷</span>'
      : `<b class="${signClass(p.pct_change)}">${fmtPct(p.pct_change)}</b>`;
    return `
      <tr>
        <td>
          <a href="#watch?code=${encodeURIComponent(p.code)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(p.name)}</a>
          <div style="font-size:11.5px;color:var(--text-sub)">${escapeHtml(p.code)} · ${escapeHtml(p.board)} ${protHtml}</div>
        </td>
        <td><b>${p.quantity}</b> / 可卖 ${p.sellable_qty}${t1Explain}</td>
        <td>${fmtNum(p.avg_cost, 3)} / <b>${fmtNum(p.price, pDec)}</b>${valTag}</td>
        <td>${pctCell}</td>
        <td class="${signClass(p.pnl)}">
          <b>${p.pnl > 0 ? '+' : ''}${fmtNum(p.pnl)}</b>
          <div style="font-size:11.5px">${fmtPct(p.pnl_pct)}</div>
        </td>
        <td>${fmtMoney(p.market_value)} <small class="flat">(${fmtNum(p.weight_pct, 1)}%)</small></td>
        <td>
          <div style="display:flex;gap:5px;flex-wrap:wrap">
            <a class="v2-btn sm" href="#watch?code=${encodeURIComponent(p.code)}">看图</a>
            <button type="button" class="v2-btn sm" data-pos-protect="${escapeHtml(p.code)}" data-qty="${p.quantity}">设止盈止损</button>
            <button type="button" class="v2-btn sm" data-pos-trade="${escapeHtml(p.code)}" data-side="buy">加仓</button>
            <button type="button" class="v2-btn sm" data-pos-trade="${escapeHtml(p.code)}" data-side="sell" data-sellable="${p.sellable_qty}">卖出</button>
            <button type="button" class="v2-btn sm" data-pos-adjust="${escapeHtml(p.code)}" title="实盘补仓或做 T 后直接手工校准股数与摊薄成本">调仓/改成本</button>
          </div>
        </td>
      </tr>
    `;
  }).join('');

  const condRowsHtml = condList.map(c => {
    const pDec = priceDigitsForCode(c.code);
    const isPendingCond = c.status === 'active' || c.status === 'waiting_parent';
    const stTone = isPendingCond ? 'watch'
      : c.status === 'triggered' ? 'bull'
      : c.status === 'failed' ? 'bear' : 'neutral';
    const trailInfo = c.cond_type === 'trailing_stop' && c.trail_pct
      ? `（回撤 ${fmtNum(c.trail_pct, 1)}% · 峰值 ${fmtNum(c.extreme_price, pDec)}）`
      : '';
    return `
      <tr>
        <td>#${c.id}${c.oco_group_id ? ' <span class="board-tag" title="双边联动 OCO 条件单：一端触发另一端自动撤销">OCO</span>' : ''}</td>
        <td><a href="#watch?code=${encodeURIComponent(c.code)}" style="font-weight:750;text-decoration:none;color:var(--text)">${escapeHtml(c.name)}</a> <small class="flat">${escapeHtml(c.code)}</small></td>
        <td><span class="pill ${c.side === 'buy' ? 'bull' : 'bear'}">${escapeHtml(c.cond_type_label)}</span></td>
        <td><b>${fmtNum(c.trigger_price, pDec)}</b><small class="flat">${trailInfo}</small></td>
        <td>${c.quantity} 股 · ${c.order_price_mode === 'market' ? '市价' : '按触发价'}</td>
        <td><span class="pill ${stTone}">${escapeHtml(c.status_label)}</span></td>
        <td style="font-size:12px;color:var(--text-sub)">${escapeHtml(c.trigger_note || c.note)}</td>
        <td>
          <div style="display:flex;gap:5px;flex-wrap:wrap">
            ${isPendingCond ? `<button type="button" class="v2-btn sm" data-cancel-cond="${c.id}">撤单</button>` : ''}
            ${isPendingCond && c.oco_group_id ? `<button type="button" class="v2-btn sm" data-cancel-cond="${c.id}" data-cancel-oco="1">撤OCO组</button>` : ''}
          </div>
        </td>
      </tr>
    `;
  }).join('');

  const corpBannerHtml = corpActions.length
    ? `
      <section class="v2-card side-card" style="margin-bottom:12px">
        <h2>公司行动（${corpActions.length}）</h2>
        <div style="display:flex;gap:8px;flex-wrap:wrap;font-size:12px">
          ${corpActions.slice(0, 6).map(ca => {
            const details = [`除权 ${ca.ex_date}`];
            if (ca.record_date) details.push(`登记 ${ca.record_date}`);
            if (ca.share_record_date && ca.share_record_date !== ca.record_date) details.push(`送转登记 ${ca.share_record_date}`);
            if (ca.entitled_qty !== null) details.push(`权益 ${ca.entitled_qty}股`);
            if (ca.post_qty !== ca.pre_qty) details.push(`送转 ${ca.pre_qty}→${ca.post_qty}股`);
            if (ca.share_listing_date) details.push(`股份上市 ${ca.share_listing_date}`);
            if (ca.bonus_status === 'scheduled') details.push(`应收送转 ${ca.bonus_entitled_qty}股`);
            if (ca.bonus_status === 'pending_confirmation') details.push(ca.bonus_entitled_qty === null ? '送转待确认' : `应收送转 ${ca.bonus_entitled_qty}股，上市待确认`);
            if (ca.bonus_status === 'pending_verification') details.push('送转与持仓待核对');
            if (ca.bonus_status === 'included_in_snapshot') details.push('送转已含在导入余额');
            if (ca.bonus_status === 'supplement') details.push(`送转补发 ${ca.bonus_entitled_qty}股`);
            if (ca.bonus_posted_at) details.push(`股份入账 ${ca.bonus_posted_at}`);
            if (ca.pay_date) details.push(`发放 ${ca.pay_date}`);
            if (ca.dividend_status === 'pending_confirmation') details.push('权益待确认');
            if (ca.dividend_status === 'scheduled') details.push('待发放');
            if (ca.dividend_status === 'posted') {
              details.push(`已入账 +¥${fmtNum(ca.cash_credited, 2)}${ca.cash_posted_at ? `（${ca.cash_posted_at}）` : ''}`);
            }
            return `<span class="event-mini-box"><b>${escapeHtml(ca.name)}</b> · ${escapeHtml(ca.plan_text)}<div>${escapeHtml(details.join(' · '))}</div></span>`;
          }).join('')}
        </div>
      </section>
    `
    : '';

  const focusOrderId = orderFocus?.id ?? null;
  const archivedOrder = orderFocus?.archivedOrder;
  const reviewDate = params.get('review_date');
  const returnLink = reviewDate && /^\d{4}-\d{2}-\d{2}$/.test(reviewDate)
    ? `<a class="v2-btn sm" href="#review?date=${encodeURIComponent(reviewDate)}" data-order-return-review>返回 ${escapeHtml(reviewDate)} 复盘</a>`
    : '';

  const visibleOrders = archivedOrder ? [archivedOrder, ...acc.orders] : acc.orders;
  const orderRows = visibleOrders.map(o => {
    const stTone = o.status === 'filled' ? 'bull'
      : o.status === 'pending' ? 'watch'
      : o.status === 'rejected' ? 'bear' : 'neutral';
    const isFocusRow = o.id === focusOrderId;
    const decimals = priceDigitsForCode(o.code);
    const fillDate = o.fill_time_precision === 'second' ? o.filled_at_local : o.filled_trade_date;
    const source = o.source_snapshot_id === null ? '' : `原始标注：候选 #${o.source_snapshot_id} · `;
    const reserved = o.frozen_cash > 0 ? ` · 冻结 ${fmtMoney(o.frozen_cash)}` : '';
    const detail = `<div class="trade-mobile">${source}委托 #${o.id}${reserved}</div>${orderCashLine(o)}${escapeHtml(o.note)}`;
    return `
      <tr id="manual-order-row-${o.id}" data-order-id="${o.id}"${isFocusRow ? ' class="order-row-highlight" tabindex="-1"' : ''}>
        <td class="trade-id">#${o.id}${o === archivedOrder ? '<div class="ledger-sub">历史委托</div>' : ''}</td>
        <td class="trade-symbol"><b>${escapeHtml(o.name)}</b> <small class="flat">${escapeHtml(o.code)}</small></td>
        <td class="trade-side"><span class="pill ${o.side === 'buy' ? 'bull' : 'bear'}">${escapeHtml(o.side_label)} · ${escapeHtml(o.order_type_label)}</span></td>
        <td class="trade-qty" data-label="委托数量">${o.quantity} 股</td>
        <td class="trade-price" data-label="委托价 / 成交价">${o.limit_price === null ? '市价' : fmtNum(o.limit_price, decimals)} / <b>${fmtNum(o.filled_price, decimals)}</b>${o.filled_amount !== null ? `<div class="ledger-sub">成交额 ¥${fmtNum(o.filled_amount, 2)}</div>` : ''}</td>
        <td class="trade-fee" data-label="税费">${o.fee !== null ? fmtNum(o.fee, 2) + '元' : '—'}</td>
        <td class="trade-status"><span class="pill ${stTone}">${escapeHtml(o.status_label)}</span>${o.realized_pnl !== null ? `<strong class="trade-realized ${signClass(o.realized_pnl)}">已实现 ¥${fmtNum(o.realized_pnl, 2)}</strong>` : ''}</td>
        <td class="trade-extra">${tradeDisclosure('manual-fill-' + o.id, '原始委托与说明', detail)}</td>
        <td class="trade-date"><span class="trade-mobile">提交 </span>${escapeHtml(o.submitted_at)}${fillDate ? `<div>成交 ${escapeHtml(fillDate)}</div>` : ''}${o.fill_time_precision === 'date' && o.settled_at ? `<div>处理 ${escapeHtml(o.settled_at)}</div>` : ''}</td>
        <td class="trade-action">
          ${o.status === 'pending' ? `<button type="button" class="v2-btn sm" data-cancel-order="${o.id}">撤单</button>` : ''}
          ${isFocusRow && returnLink && o.status !== 'pending' ? `<a class="trade-mobile trade-back" href="#review?date=${reviewDate}">返回复盘</a>` : ''}
        </td>
      </tr>
    `;
  }).join('');

  activeOrderDirty = false;
  const initDigits = priceDigitsForCode(initCode);
  const initStep = initDigits === 3 ? '0.001' : '0.01';
  const urlPriceRaw = params.get('price');
  const initPriceText = (urlPriceRaw !== null && urlPriceRaw !== '' && Number.isFinite(Number(urlPriceRaw)) && Number(urlPriceRaw) > 0)
    ? Number(urlPriceRaw).toFixed(initDigits)
    : ((quoteInfo && quoteInfo.price !== null && quoteInfo.price !== undefined && Number.isFinite(Number(quoteInfo.price)))
      ? Number(quoteInfo.price).toFixed(initDigits)
      : '');
  const urlSnapIdRaw = (params.get('snapshot_id') || '').trim();
  const urlSnapDate = (params.get('snap_date') || '').trim();
  let linkedSnapshotId = (/^\d+$/.test(urlSnapIdRaw) && Number(urlSnapIdRaw) > 0) ? Number(urlSnapIdRaw) : null;
  let linkedSnapshotCode = linkedSnapshotId ? normalizeCodeClient(initCode) : '';
  let linkedSnapshotDate = linkedSnapshotId ? urlSnapDate : '';

  screen.innerHTML = `
    ${renderTradeModeBarHtml(
      'manual',
      `<span class="session-tag" style="margin:0"><i class="session-dot${acc.session.is_trading_hours ? ' live' : ''}"></i><span>${escapeHtml(acc.session.label)} · A股 T+1 / 除权自动校准</span></span><button type="button" class="v2-btn sm" id="open-import-pos-btn">导入我的实盘数据</button><button type="button" class="v2-btn sm" id="toggle-reset-box">调整本金 / 重置</button>`,
      cachedActiveBotCount
    )}

    <div class="v2-card side-card" id="reset-account-box" hidden style="margin-bottom:12px">
      <form id="reset-account-form" style="display:flex;align-items:flex-end;gap:10px;flex-wrap:wrap">
        <label class="v2-field" style="min-width:220px">
          <span>设定初始模拟本金（元）</span>
          <input type="number" name="initial_cash" step="1" min="10000" max="100000000" value="${Math.max(10000, Math.round(Number(s.initial_cash || 1000000)))}">
        </label>
        <div style="display:flex;gap:6px">
          <button type="button" class="v2-btn sm" data-cap-preset="200000">20万</button>
          <button type="button" class="v2-btn sm" data-cap-preset="500000">50万</button>
          <button type="button" class="v2-btn sm" data-cap-preset="1000000">100万</button>
          <button type="button" class="v2-btn sm" data-cap-preset="5000000">500万</button>
        </div>
        <button type="submit" class="v2-btn">查看重置影响</button>
      </form>
      <div id="reset-impact" role="status" hidden></div>
    </div>

    ${s.valuation_degraded ? `<div class="status-notice-banner warn"><div><span class="pill watch">估值保护中</span> ${escapeHtml(s.valuation_note || '行情源短暂未响应，持仓沿用最近确认报价，日终净值曲线已锁定保护不覆盖写库。')}</div></div>` : ''}
    <section class="account-metrics" aria-label="模拟账户核心资产">
      <div class="v2-card metric-tile">
        <span>总资产（初始 ${fmtNum(s.initial_cash / 10000, 0)} 万）</span>
        <strong>${fmtMoney(s.total_assets)}</strong>
        <small>总仓位 ${fmtNum(s.position_ratio_pct, 1)}%${(() => {
          const refCap = (typeof TodayBrief !== 'undefined' && TodayBrief.RefCapital) ? TodayBrief.RefCapital.get().capital : null;
          if (!refCap || acc.positions.length || acc.orders.length || Math.abs(refCap - Number(s.initial_cash || 0)) < 1) return '';
          return ` · <button type="button" class="link-inline-btn" id="quick-sync-ref-cap" data-sync-cap="${Math.round(refCap)}">改按 ${Math.round(refCap / 10000)}万 模拟</button>`;
        })()}</small>
      </div>
      <div class="v2-card metric-tile">
        <span>累计总盈亏</span>
        <strong class="${signClass(s.total_pnl)}">${s.total_pnl > 0 ? '+' : ''}${fmtMoney(s.total_pnl)}</strong>
        <small class="${signClass(s.total_return_pct)}">盈亏占当前本金 ${fmtPct(s.total_return_pct)}</small>
      </div>
      <div class="v2-card metric-tile">
        <span>当日浮动盈亏</span>
        <strong class="${signClass(s.today_pnl)}">${s.today_pnl > 0 ? '+' : ''}${fmtMoney(s.today_pnl)}</strong>
        <small>持仓浮盈 ${s.unrealized_pnl > 0 ? '+' : ''}${fmtNum(s.unrealized_pnl)}</small>
      </div>
      <div class="v2-card metric-tile">
        <span>持仓总市值</span>
        <strong>${fmtMoney(s.market_value)}</strong>
        <small>持有 ${s.position_count} 只 · 条件监控 ${s.conditional_active_count || 0} 笔</small>
      </div>
      <div class="v2-card metric-tile">
        <span>可用现金</span>
        <strong>${fmtMoney(s.available_cash)}</strong>
        <small>挂单冻结 ${fmtMoney(s.frozen_cash)}</small>
      </div>
    </section>

    <div class="broker-grid">
      <section class="v2-card side-card" aria-label="全A模拟委托下单" id="trade-ticket-card">
        <h2><span>委托交易台</span><span class="board-tag">7×24 预埋 · 盘中巡检</span></h2>
        <div class="ticket-mode-tabs" id="tt-mode-tabs" role="tablist">
          <button type="button" data-tmode="normal" class="active">普通委托</button>
          <button type="button" data-tmode="cond">智能条件单 / OCO</button>
        </div>
        <div class="trade-terms">双边止盈止损 ${Guide.term('oco')}　T+1 锁仓 ${Guide.term('t1')}</div>
        <form id="trade-ticket-form" class="v2-form-grid" novalidate>
          <div id="tt-snap-banner" class="pill bull" ${linkedSnapshotId ? '' : 'hidden'} style="display:flex;align-items:center;gap:6px;justify-self:start">
            <span id="tt-snap-banner-text">📌 关联收盘候选 #${linkedSnapshotId || ''}${linkedSnapshotDate ? ' (' + escapeHtml(linkedSnapshotDate) + ')' : ''} · ${escapeHtml(linkedSnapshotCode)}</span>
            <button type="button" id="tt-snap-clear" style="border:0;background:transparent;color:inherit;cursor:pointer;font-weight:700;padding:0 2px" title="解除候选关联，改为独立自主委托">×</button>
          </div>
          <div class="ticket-sides" id="tt-sides-wrap">
            <button type="button" data-tside="buy" class="${initSide === 'buy' ? 'active-buy' : ''}">买入</button>
            <button type="button" data-tside="sell" class="${initSide === 'sell' ? 'active-sell' : ''}">卖出</button>
          </div>
          <label class="v2-field">
            <span>股票代码（支持6位代码如 600519 / 300750）</span>
            <div style="display:flex;gap:6px">
              <input type="text" id="tt-code" required value="${escapeHtml(initCode)}" placeholder="输入任意A股代码">
              <button type="button" class="v2-btn sm" id="tt-quote-btn">查盘口</button>
            </div>
          </label>
          <div id="tt-quote-box" style="padding:8px 10px;border-radius:7px;background:var(--surface-2);border:1px solid var(--border);font-size:12px"></div>

          <div id="tt-normal-fields" class="v2-form-grid">
            <div class="llm-form-row-2">
              <label class="v2-field">
                <span>委托类型</span>
                <select id="tt-type">
                  <option value="limit">限价单</option>
                  <option value="market">市价单</option>
                </select>
              </label>
              <label class="v2-field" id="tt-price-wrap">
                <span>委托价格（元）</span>
                <input type="number" id="tt-price" step="${initStep}" min="${initStep}" value="${initPriceText}">
              </label>
              <label class="v2-field" id="tt-market-wrap" hidden>
                <span>委托价格</span>
                <input type="text" id="tt-market-hint" value="按实时市价成交" disabled aria-label="市价单按实时盘口成交">
              </label>
            </div>
          </div>

          <div id="tt-cond-fields" class="v2-form-grid" hidden>
            <div class="llm-form-row-2">
              <label class="v2-field">
                <span>智能盯盘策略</span>
                <select id="tc-ctype">
                  <option value="oco">双边自动止盈止损 (OCO · 卖)</option>
                  <option value="stop_loss">破位自动止损单 (卖)</option>
                  <option value="take_profit">目标自动止盈单 (卖)</option>
                  <option value="trailing_stop">最高点回撤移动止盈 (卖)</option>
                  <option value="breakout_buy">突破压力位自动追买 (买)</option>
                </select>
              </label>
              <label class="v2-field">
                <span>触发后报单价</span>
                <select id="tc-pmode">
                  <option value="market">按实时市价成交</option>
                  <option value="trigger">按触发价限价排队</option>
                </select>
              </label>
            </div>
            <div class="llm-form-row-2" id="tc-oco-row">
              <label class="v2-field">
                <span>目标止盈价 (≥)</span>
                <input type="number" id="tc-tp-price" step="${initStep}" min="${initStep}" placeholder="上冲止盈触发价">
              </label>
              <label class="v2-field">
                <span>破位止损价 (≤)</span>
                <input type="number" id="tc-sl-price" step="${initStep}" min="${initStep}" placeholder="跌破止损触发价">
              </label>
            </div>
            <label class="v2-field" id="tc-single-row" hidden>
              <span id="tc-trig-label">触发价格（元）</span>
              <input type="number" id="tc-trig-price" step="${initStep}" min="${initStep}" value="${initPriceText}">
            </label>
            <label class="v2-field" id="tc-trail-row" hidden>
              <span>最高点回撤触发比例（1%–35%）</span>
              <input type="number" id="tc-trail-pct" step="0.5" min="1" max="35" value="6.0">
            </label>
          </div>

          <label class="v2-field">
            <span>委托数量（股） <small id="tt-max-hint"></small></span>
            <input type="number" id="tt-qty" step="${(isStarCode(initCode) || isBseCode(initCode)) ? 1 : 100}" min="${isStarCode(initCode) ? 200 : 100}" value="${isStarCode(initCode) ? 200 : 100}" required>
          </label>
          <div class="qty-presets" id="tt-presets">
            <button type="button" data-tfrac="0.25">1/4仓</button>
            <button type="button" data-tfrac="0.5">半仓</button>
            <button type="button" data-tfrac="0.75">3/4仓</button>
            <button type="button" data-tfrac="0.98">全仓</button>
          </div>
          <div id="tt-impact-box" class="order-impact-box" hidden></div>

          <div class="bracket-box" id="tt-bracket-box">
            <span style="font-size:11.5px;font-weight:700;color:var(--text-sub)">买入顺手设止损/止盈（选填：买单成交后自动激活保护，次日 T+1 起盯盘）</span>
            <div class="llm-form-row-2">
              <label class="v2-field">
                <span>跌破止损价</span>
                <input type="number" id="tt-br-sl" step="${initStep}" min="${initStep}" placeholder="选填">
              </label>
              <label class="v2-field">
                <span>上冲止盈价</span>
                <input type="number" id="tt-br-tp" step="${initStep}" min="${initStep}" placeholder="选填">
              </label>
            </div>
          </div>

          <div id="tt-plain-preview" class="plain-script-box" hidden></div>
          <div id="tt-session-hint"></div>
          <div id="tt-est-fee" style="font-size:12px;color:var(--text-sub)"></div>
          <div id="tt-form-error" class="form-inline-error" role="alert" hidden></div>
          <button type="button" class="v2-btn ${initSide === 'buy' ? 'buy-btn' : 'sell-btn'}" id="tt-submit">
            ${initSide === 'buy' ? '提交买入委托' : '提交卖出委托'}
          </button>
        </form>
      </section>

      <div class="stage-stack">
        <section class="v2-card side-card">
          <h2><span>手动账户 · 累计收益</span><span class="board-tag">已扣除外部资金变动</span></h2>
          ${renderAccountCurve(acc.equity_curve, 'account_return_pct', '我的模拟账户')}
        </section>

        <section class="v2-card side-card">
          <h2><span>当前持仓明细（${acc.positions.length}）</span></h2>
          <div class="v2-table-wrap account-positions">
            <table class="v2-table">
              <thead>
                <tr>
                  <th>股票 / 保护</th>
                  <th>持仓 / 可卖</th>
                  <th>成本 / 现价</th>
                  <th>今日涨跌</th>
                  <th>浮动盈亏</th>
                  <th>市值 / 仓位</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                ${posRows || '<tr><td colspan="7" style="padding:26px;text-align:center;color:var(--text-sub)">当前空仓。可先练习模拟委托，或选择要导入的账本。<div style="margin-top:10px;display:flex;justify-content:center;gap:8px;flex-wrap:wrap"><button type="button" class="v2-btn sm primary" id="empty-import-pos-btn">导入我的实盘数据</button><button type="button" class="v2-btn sm" data-trade-tab="quant">开启自动量化策略 →</button><a class="v2-btn sm" href="#screener">去选股雷达找标的</a></div></td></tr>'}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>

    ${corpBannerHtml}

    <section class="v2-card side-card" style="margin-bottom:12px">
      <h2>
        <span>智能条件单与双边止盈止损队列（待触发 ${s.conditional_active_count || 0} 笔${s.conditional_waiting_count ? ` · 待买单成交后激活 ${s.conditional_waiting_count} 笔` : ''}）</span>
        <span style="display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--text-sub);font-weight:500">
          <span>不提前冻结买单资金 · 盘中每 3 分钟自动巡检</span>
          <a href="#settings?view=alerts" class="v2-btn sm">🔔 绑定飞书/企微触发推送</a>
        </span>
      </h2>
      <div class="v2-table-wrap account-conditions">
        <table class="v2-table">
          <thead>
            <tr>
              <th>编号</th>
              <th>标的</th>
              <th>条件策略</th>
              <th>触发价 / 跟踪峰值</th>
              <th>数量 / 报单方式</th>
              <th>状态</th>
              <th>监控与触发记录</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${condRowsHtml || '<tr><td colspan="8" style="padding:22px;text-align:center;color:var(--text-sub)">暂无条件单。选择「智能条件单 / OCO」可设置止盈、止损或突破买入。</td></tr>'}
          </tbody>
        </table>
      </div>
    </section>

    <section class="v2-card side-card">
      <h2>
        <span>委托与成交交割记录（待撮合挂单 ${s.pending_count} 笔）</span>
        ${returnLink}
      </h2>
      ${orderFocus?.error ? `<p class="ledger-note" role="status">${escapeHtml(orderFocus.error)}</p>` : ''}
      <div class="v2-table-wrap">
        <table class="v2-table trade-cards manual-fills">
          <thead>
            <tr>
              <th>单号</th>
              <th>标的</th>
              <th>方向 / 类型</th>
              <th>数量</th>
              <th>委托价 / 成交价</th>
              <th>税费</th>
              <th>状态</th>
              <th>执行说明</th>
              <th>提交时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${orderRows || '<tr><td colspan="10" style="padding:26px;text-align:center;color:var(--text-sub)">还没有模拟委托。提交后，可以在这里查看成交和费用。<button type="button" class="v2-btn sm" data-start="manual">查看费用示例</button></td></tr>'}
          </tbody>
        </table>
      </div>
    </section>
  `;

  bindTradeModeBar(screen);
  bindTradeDisclosures(screen);
  const openImpBtn = byId('open-import-pos-btn');
  if (openImpBtn) openImpBtn.onclick = chooseImport;
  const emptyImpBtn = byId('empty-import-pos-btn');
  if (emptyImpBtn) emptyImpBtn.onclick = chooseImport;

  const resetForm = byId('reset-account-form');
  const resetBox = byId('reset-account-box');
  const impact = byId('reset-impact');
  const resetPreview = resetForm.querySelector('button[type="submit"]');
  const cancelReset = () => {
    impact.hidden = true;
    impact.replaceChildren();
  };
  resetForm.oninput = cancelReset;
  byId('toggle-reset-box').onclick = () => {
    cancelReset();
    resetBox.hidden = !resetBox.hidden;
  };
  const quickSyncCapBtn = byId('quick-sync-ref-cap');
  if (quickSyncCapBtn) {
    quickSyncCapBtn.onclick = () => {
      cancelReset();
      resetBox.hidden = false;
      resetForm.elements.initial_cash.value = quickSyncCapBtn.dataset.syncCap;
      resetBox.scrollIntoView({behavior: 'smooth', block: 'center'});
      resetForm.elements.initial_cash?.focus();
    };
  }
  if (params && params.get('open_reset') === '1' && resetBox) {
    resetBox.hidden = false;
    requestAnimationFrame(() => {
      if (resetBox.isConnected && !resetBox.hidden) {
        resetBox.scrollIntoView({behavior: 'smooth', block: 'center'});
        resetForm.elements.initial_cash?.focus();
      }
    });
  }
  for (const cb of resetForm.querySelectorAll('[data-cap-preset]')) {
    cb.onclick = () => {
      cancelReset();
      resetForm.elements.initial_cash.value = cb.dataset.capPreset;
    };
  }
  resetForm.onsubmit = async ev => {
    ev.preventDefault();
    if (resetPreview.disabled) return;
    cancelReset();
    const initial_cash = resetForm.elements.initial_cash.valueAsNumber;
    resetPreview.disabled = true;
    try {
      const {counts, preview_token} = await api('/api/v2/account/reset', 'POST', {initial_cash, dry_run: true});
      if (seq !== navGeneration || resetBox.hidden || initial_cash !== resetForm.elements.initial_cash.valueAsNumber) return;
      impact.innerHTML = `
        <p>手动模拟盘将重置为 ${fmtMoney(initial_cash)}。以下记录将清空，无法恢复。</p>
        <p>持仓 ${counts.positions} · 委托 ${counts.orders} · 条件单 ${counts.conditions} · 调整流水 ${counts.events} · 净值 ${counts.equity} · 权益 ${counts.actions}</p>
        <button type="button" class="v2-btn" id="reset-cancel">取消</button>
        <button type="button" class="v2-btn buy-btn" id="reset-confirm">确认清空并重置</button>`;
      impact.hidden = false;
      const cancel = byId('reset-cancel');
      cancel.onclick = () => {
        cancelReset();
        resetPreview.focus();
      };
      cancel.focus();
      byId('reset-confirm').onclick = async () => {
        cancelReset();
        for (const el of resetForm.elements) el.disabled = true;
        try {
          await api('/api/v2/account/reset', 'POST', {initial_cash, preview_token, confirm_reset: true});
          if (seq !== navGeneration) return;
          if (typeof TodayBrief !== 'undefined' && TodayBrief.RefCapital) {
            TodayBrief.RefCapital.set({capital: initial_cash});
          }
          activeOrderDirty = false;
          showToast(`模拟账户已重置为 ${fmtMoney(initial_cash)}`);
          renderRoute(true);
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
          for (const el of resetForm.elements) el.disabled = false;
        }
      };
    } catch (err) {
      if (seq === navGeneration) showToast(displayError(err));
    } finally {
      resetPreview.disabled = false;
    }
  };

  // 委托台联动逻辑（支持普通委托 + 智能条件单 / OCO）
  let ticketMode = 'normal';
  let tSide = initSide;
  let activeQuote = quoteInfo;
  let quoteReqSeq = 0;
  const ttCode = byId('tt-code');
  const ttType = byId('tt-type');
  const ttPrice = byId('tt-price');
  const ttPriceWrap = byId('tt-price-wrap');
  const ttMarketWrap = byId('tt-market-wrap');
  const ttQty = byId('tt-qty');
  const ttQuoteBox = byId('tt-quote-box');
  const ttEst = byId('tt-est-fee');
  const ttFormError = byId('tt-form-error');
  const ttSubmit = byId('tt-submit');
  const setTicketError = msg => {
    if (!ttFormError) return;
    if (msg) {
      ttFormError.textContent = msg;
      ttFormError.hidden = false;
    } else {
      ttFormError.textContent = '';
      ttFormError.hidden = true;
    }
  };
  const ttMaxHint = byId('tt-max-hint');
  const ttSidesWrap = byId('tt-sides-wrap');
  const ttNormalFields = byId('tt-normal-fields');
  const ttCondFields = byId('tt-cond-fields');
  const ttBracketBox = byId('tt-bracket-box');
  const tcCtype = byId('tc-ctype');
  const tcPmode = byId('tc-pmode');
  const tcOcoRow = byId('tc-oco-row');
  const tcSingleRow = byId('tc-single-row');
  const tcTrailRow = byId('tc-trail-row');
  const tcTpPrice = byId('tc-tp-price');
  const tcSlPrice = byId('tc-sl-price');
  const tcTrigPrice = byId('tc-trig-price');
  const tcTrailPct = byId('tc-trail-pct');

  function seedCondDefaultsFromPrice(px, digits) {
    if (!Number.isFinite(px) || px <= 0 || !tcTpPrice) return;
    tcTpPrice.value = (px * 1.12).toFixed(digits);
    tcSlPrice.value = (px * 0.94).toFixed(digits);
    const ct = tcCtype.value;
    if (ct === 'stop_loss') tcTrigPrice.value = (px * 0.94).toFixed(digits);
    else if (ct === 'take_profit') tcTrigPrice.value = (px * 1.12).toFixed(digits);
    else if (ct === 'breakout_buy') tcTrigPrice.value = (px * 1.03).toFixed(digits);
  }
  if (activeQuote && activeQuote.price) {
    seedCondDefaultsFromPrice(Number(activeQuote.price), initDigits);
  }

  function paintQuoteBox() {
    if (!activeQuote) {
      ttQuoteBox.innerHTML = '<span class="flat">输入代码后点「查盘口」同步实时现价与涨跌停价</span>';
      return;
    }
    const cls = signClass(activeQuote.pct_change);
    const digits = priceDigitsForCode(activeQuote.code);
    ttQuoteBox.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:baseline">
        <span><b>${escapeHtml(activeQuote.name)}</b> (${escapeHtml(activeQuote.code)} · ${escapeHtml(activeQuote.board)})</span>
        <strong class="${cls}" style="font-size:15px">${fmtNum(activeQuote.price, digits)} (${fmtPct(activeQuote.pct_change)})</strong>
      </div>
      <div style="margin-top:3px;color:var(--text-sub)">涨停 ${fmtNum(activeQuote.limit_up, digits)} · 跌停 ${fmtNum(activeQuote.limit_down, digits)}</div>
    `;
  }

  function updateEst() {
    const codeStr = normalizeCodeClient(activeQuote ? activeQuote.code : ttCode.value);
    const isStar = isStarCode(codeStr);
    const isBse = isBseCode(codeStr);
    const isEtf = isEtfCode(codeStr);
    const minLot = isStar ? 200 : 100;
    const pStep = isEtf ? '0.001' : '0.01';
    for (const inp of [ttPrice, tcTpPrice, tcSlPrice, tcTrigPrice, byId('tt-br-sl'), byId('tt-br-tp')]) {
      if (inp) { inp.step = pStep; inp.min = pStep; }
    }

    const isCond = ticketMode === 'cond';
    if (ttSidesWrap) ttSidesWrap.hidden = isCond;
    if (ttNormalFields) ttNormalFields.hidden = isCond;
    if (ttCondFields) ttCondFields.hidden = !isCond;
    if (ttBracketBox) ttBracketBox.hidden = isCond || tSide !== 'buy';

    const plainBox = byId('tt-plain-preview');
    const sessHintBox = byId('tt-session-hint');
    const curSess = (acc && acc.session) || (cachedBootstrap && cachedBootstrap.overview ? cachedBootstrap.overview.session : null);
    if (sessHintBox) sessHintBox.innerHTML = renderSessionExpectHtml(curSess, isCond);
    const stockTitle = activeQuote && activeQuote.name ? `${activeQuote.name}(${activeQuote.code})` : (codeStr || '目标股票');
    const qtyNumPreview = Number(ttQty.value || 0);

    if (isCond && tcCtype) {
      const ct = tcCtype.value;
      tcOcoRow.hidden = ct !== 'oco';
      tcTrailRow.hidden = ct !== 'trailing_stop';
      tcSingleRow.hidden = ct === 'oco' || ct === 'trailing_stop';
      const lbl = byId('tc-trig-label');
      if (lbl) {
        lbl.textContent = ct === 'stop_loss' ? '破位止损触发价 (≤)'
          : ct === 'take_profit' ? '目标止盈触发价 (≥)'
          : '突破追买触发价 (≥)';
      }
      const condIsBuy = ct === 'breakout_buy';
      const foundPos = acc.positions.find(p => normalizeCodeClient(p.code) === codeStr);
      const heldQty = foundPos ? Number(foundPos.quantity || 0) : 0;
      const pmodeTxt = tcPmode && tcPmode.value === 'trigger' ? '按触发价限价报单' : '按实时市价报单';
      if (condIsBuy) {
        ttQty.min = String(minLot);
        ttQty.step = (isStar || isBse) ? '1' : '100';
        const refP = Number(tcTrigPrice.value || (activeQuote && activeQuote.price ? activeQuote.price : 0));
        const maxS = refP > 0 ? Math.floor(s.available_cash / (refP * 1.002)) : 0;
        const lotS = isStar ? (maxS >= 200 ? maxS : 0) : (isBse ? (maxS >= 100 ? maxS : 0) : Math.floor(maxS / 100) * 100);
        ttMaxHint.textContent = `触发可买上限约 ${lotS} 股`;
        ttSubmit.className = 'v2-btn buy-btn';
        ttSubmit.textContent = '创建突破追买条件单';
        if (plainBox) {
          const estCost = refP > 0 && qtyNumPreview > 0 ? fmtMoney(refP * qtyNumPreview) : '相应资金';
          plainBox.innerHTML = `📖 <b>白话执行剧本</b>：现在<b>不冻结</b>你的可用现金；仅当 <b>${escapeHtml(stockTitle)}</b> 涨至 <b>≥ ${escapeHtml(tcTrigPrice.value || '触发价')} 元</b> 时，自动动用约 ${estCost} ${pmodeTxt}买入 <b>${qtyNumPreview || '—'} 股</b>。`;
          plainBox.hidden = false;
        }
      } else {
        const allowOdd = heldQty > 0 && (heldQty < minLot || heldQty % 100 !== 0);
        ttQty.min = allowOdd ? String(heldQty) : String(minLot);
        ttQty.step = (isStar || isBse || allowOdd) ? '1' : '100';
        ttMaxHint.textContent = `可保护持仓 ${heldQty} 股`;
        ttSubmit.className = 'v2-btn primary';
        ttSubmit.textContent = ct === 'oco' ? '创建双边自动止盈止损单' : '创建智能保护条件单';
        if (plainBox) {
          if (ct === 'oco') {
            plainBox.innerHTML = `📖 <b>白话执行剧本</b>：后台同时盯住两条线——涨至 <b>≥ ${escapeHtml(tcTpPrice.value || '止盈价')} 元</b> 自动止盈卖出，<b>或</b>跌至 <b>≤ ${escapeHtml(tcSlPrice.value || '止损价')} 元</b> 自动止损卖出（<b>${qtyNumPreview || '—'} 股</b>，${pmodeTxt}）；<b>任一方向成交，另一笔自动撤销</b>。`;
          } else if (ct === 'trailing_stop') {
            const pctStr = escapeHtml(tcTrailPct.value || '6.0');
            plainBox.innerHTML = `📖 <b>白话执行剧本</b>：股价创新高时自动上移保护线（只升不降）；一旦从监控期最高价回撤达到 <b>${pctStr}%</b>，立即${pmodeTxt}卖出 <b>${qtyNumPreview || '—'} 股</b> 锁定利润。`;
          } else {
            const dirWord = ct === 'take_profit' ? `涨至 ≥ ${escapeHtml(tcTrigPrice.value || '止盈价')} 元自动止盈` : `跌至 ≤ ${escapeHtml(tcTrigPrice.value || '止损价')} 元自动止损`;
            plainBox.innerHTML = `📖 <b>白话执行剧本</b>：当 <b>${escapeHtml(stockTitle)}</b> <b>${dirWord}</b> 时，自动${pmodeTxt}卖出 <b>${qtyNumPreview || '—'} 股</b>（监控期间不锁死手动卖出额度）。`;
          }
          plainBox.hidden = false;
        }
      }
      const ttImpCond = byId('tt-impact-box');
      if (ttImpCond) ttImpCond.hidden = true;
      ttEst.textContent = '';
      return;
    }

    const isMarket = ttType.value === 'market';
    ttPrice.disabled = isMarket;
    ttPriceWrap.hidden = isMarket;
    if (ttMarketWrap) ttMarketWrap.hidden = !isMarket;
    const refP = !isMarket ? Number(ttPrice.value || 0) : Number(activeQuote && activeQuote.price ? activeQuote.price : 0);
    const qty = Number(ttQty.value || 0);
    const amt = (Number.isFinite(refP) && refP > 0 && Number.isFinite(qty) && qty > 0) ? refP * qty : 0;
    const estFee = amt > 0 ? calcTradeFeeClient(codeStr, tSide, amt) : 0;
    ttEst.textContent = amt > 0 ? `预估金额 ${fmtMoney(amt)} · 预估佣金税费约 ${fmtNum(estFee)} 元${isEtf ? '（ETF免印花税）' : ''}` : '';

    const ttImpactBox = byId('tt-impact-box');
    if (ttImpactBox) {
      const impact = calcOrderImpactPreview({
        code: codeStr,
        industry: activeQuote && activeQuote.industry ? activeQuote.industry : '—',
        side: tSide,
        orderType: ttType.value,
        price: refP,
        quantity: qty > 0 ? qty : minLot,
        isTradingHours: Boolean(curSess && curSess.is_trading_hours),
        accountSummary: s,
        positions: acc.positions || [],
      });
      ttImpactBox.innerHTML = renderOrderImpactHtml(impact);
      ttImpactBox.hidden = !impact;
    }

    const brSlVal = byId('tt-br-sl')?.value.trim() || '';
    const brTpVal = byId('tt-br-tp')?.value.trim() || '';
    if (plainBox) {
      if (tSide === 'buy' && (brSlVal || brTpVal)) {
        const parts = [];
        if (brTpVal) parts.push(`涨至 ≥ <b>${escapeHtml(brTpVal)} 元</b> 自动止盈`);
        if (brSlVal) parts.push(`跌至 ≤ <b>${escapeHtml(brSlVal)} 元</b> 自动止损`);
        plainBox.innerHTML = `📖 <b>联动风控剧本</b>：本笔买单成交后，系统将自动为你挂出${parts.join('、')}保护单${brSlVal && brTpVal ? '（双边 OCO，一端触发另一端自动撤单）' : ''}，于下一交易日 T+1 解锁后自动盯盘生效。`;
        plainBox.hidden = false;
      } else {
        plainBox.hidden = true;
      }
    }

    if (tSide === 'buy') {
      ttQty.min = String(minLot);
      ttQty.step = (isStar || isBse) ? '1' : '100';
      const maxS = refP > 0 ? Math.floor(s.available_cash / (refP * 1.002)) : 0;
      const lotS = isStar
        ? (maxS >= 200 ? maxS : 0)
        : (isBse ? (maxS >= 100 ? maxS : 0) : Math.floor(maxS / 100) * 100);
      ttMaxHint.textContent = `最大可买 ${lotS} 股`;
    } else {
      const foundPos = acc.positions.find(p => normalizeCodeClient(p.code) === codeStr);
      const sellable = foundPos ? Number(foundPos.sellable_qty || 0) : 0;
      const allowOddSell = sellable > 0 && (sellable < minLot || sellable % 100 !== 0);
      ttQty.min = allowOddSell ? String(sellable) : String(minLot);
      ttQty.step = (isStar || isBse || allowOddSell) ? '1' : '100';
      ttMaxHint.textContent = `可卖 ${sellable} 股`;
    }
    ttSubmit.className = `v2-btn ${tSide === 'buy' ? 'buy-btn' : 'sell-btn'}`;
    ttSubmit.textContent = tSide === 'buy' ? '提交买入委托' : '提交卖出委托';
  }

  function clearSnapshotLink(syncHash = true) {
    if (linkedSnapshotId === null) return;
    linkedSnapshotId = null;
    linkedSnapshotCode = '';
    linkedSnapshotDate = '';
    const bannerEl = byId('tt-snap-banner');
    if (bannerEl) bannerEl.hidden = true;
    if (syncHash && parseRoute().route === 'trade') {
      const nextCode = normalizeCodeClient(ttCode.value) || currentCode;
      window.history.replaceState(null, '', `#trade?code=${encodeURIComponent(nextCode)}&side=${tSide}&tab=manual`);
    }
  }

  function checkSnapshotLinkCode(candidateCode) {
    if (linkedSnapshotId === null) return;
    if (normalizeCodeClient(candidateCode) !== linkedSnapshotCode) {
      clearSnapshotLink(true);
    }
  }

  const snapClearBtn = byId('tt-snap-clear');
  if (snapClearBtn) {
    snapClearBtn.onclick = () => clearSnapshotLink(true);
  }

  async function refreshQuote(codeRaw) {
    const cleaned = String(codeRaw || '').trim();
    if (!cleaned) return false;
    checkSnapshotLinkCode(cleaned);
    const mySeq = ++quoteReqSeq;
    try {
      const ws = await fetchStockWorkspace(cleaned, 'day', currentMode);
      if (mySeq !== quoteReqSeq || seq !== navGeneration || !ttCode.isConnected) return false;
      if (ws.unavailable === 'quote') throw new Error('未取得个股报价，请稍后再试');
      activeQuote = ws.detail;
      currentCode = activeQuote.code;
      ttCode.value = activeQuote.code;
      checkSnapshotLinkCode(activeQuote.code);
      const digits = priceDigitsForCode(activeQuote.code);
      if (activeQuote.price !== null && activeQuote.price !== undefined && Number.isFinite(Number(activeQuote.price))) {
        const pxNum = Number(activeQuote.price);
        ttPrice.value = pxNum.toFixed(digits);
        seedCondDefaultsFromPrice(pxNum, digits);
      } else {
        ttPrice.value = '';
      }
      const isStar = isStarCode(activeQuote.code);
      ttQty.value = isStar ? '200' : '100';
      if (parseRoute().route === 'trade') {
        const snapTail = linkedSnapshotId
          ? `&snapshot_id=${encodeURIComponent(linkedSnapshotId)}${linkedSnapshotDate ? '&snap_date=' + encodeURIComponent(linkedSnapshotDate) : ''}`
          : '';
        window.history.replaceState(null, '', `#trade?code=${encodeURIComponent(currentCode)}&side=${tSide}&tab=manual${snapTail}`);
      }
      paintQuoteBox();
      updateEst();
      return true;
    } catch (err) {
      if (mySeq === quoteReqSeq && seq === navGeneration) {
        showToast(displayError(err));
      }
      return false;
    }
  }

  paintQuoteBox();
  updateEst();

  for (const mb of screen.querySelectorAll('#tt-mode-tabs button')) {
    mb.onclick = () => {
      activeOrderDirty = true;
      setTicketError('');
      ticketMode = mb.dataset.tmode === 'cond' ? 'cond' : 'normal';
      for (const x of screen.querySelectorAll('#tt-mode-tabs button')) {
        x.classList.toggle('active', x === mb);
      }
      if (ticketMode === 'cond') {
        const curCodeStr = normalizeCodeClient(activeQuote ? activeQuote.code : ttCode.value);
        const curPos = acc.positions.find(p => normalizeCodeClient(p.code) === curCodeStr);
        const curHeldQty = curPos ? Number(curPos.quantity || 0) : 0;
        if (curHeldQty <= 0 && tcCtype && tcCtype.value !== 'breakout_buy') {
          tcCtype.value = 'breakout_buy';
        }
        if (activeQuote && activeQuote.price) {
          seedCondDefaultsFromPrice(Number(activeQuote.price), priceDigitsForCode(activeQuote.code));
        }
      }
      updateEst();
    };
  }
  if (tcCtype) {
    tcCtype.onchange = () => {
      activeOrderDirty = true;
      setTicketError('');
      if (activeQuote && activeQuote.price) {
        seedCondDefaultsFromPrice(Number(activeQuote.price), priceDigitsForCode(activeQuote.code));
      }
      updateEst();
    };
  }

  const tradeForm = byId('trade-ticket-form');
  tradeForm.addEventListener('input', () => { activeOrderDirty = true; setTicketError(''); });
  tradeForm.addEventListener('change', () => { activeOrderDirty = true; setTicketError(''); });
  tradeForm.addEventListener('keydown', ev => {
    if (ev.key === 'Enter' && ev.target && ev.target.tagName === 'INPUT') {
      ev.preventDefault();
      if (ev.target === ttCode) refreshQuote(ttCode.value.trim());
    }
  }, true);

  byId('tt-quote-btn').onclick = () => refreshQuote(ttCode.value.trim());
  ttCode.oninput = () => {
    activeOrderDirty = true;
    checkSnapshotLinkCode(ttCode.value);
    if (activeQuote && normalizeCodeClient(ttCode.value) !== activeQuote.code) {
      activeQuote = null;
      paintQuoteBox();
      updateEst();
    }
  };
  ttCode.onchange = () => refreshQuote(ttCode.value.trim());
  ttType.onchange = () => { activeOrderDirty = true; updateEst(); };
  ttPrice.oninput = () => { activeOrderDirty = true; updateEst(); };
  ttQty.oninput = () => { activeOrderDirty = true; updateEst(); };

  for (const b of screen.querySelectorAll('[data-tside]')) {
    b.onclick = () => {
      activeOrderDirty = true;
      tSide = b.dataset.tside;
      for (const x of screen.querySelectorAll('[data-tside]')) {
        x.className = x.dataset.tside === tSide ? (tSide === 'buy' ? 'active-buy' : 'active-sell') : '';
      }
      updateEst();
    };
  }

  for (const pb of screen.querySelectorAll('#tt-presets button')) {
    pb.onclick = () => {
      activeOrderDirty = true;
      const frac = Number(pb.dataset.tfrac);
      const codeStr = normalizeCodeClient(activeQuote ? activeQuote.code : ttCode.value);
      const isStar = isStarCode(codeStr);
      const isBse = isBseCode(codeStr);
      const effectiveBuy = ticketMode === 'cond' ? (tcCtype && tcCtype.value === 'breakout_buy') : (tSide === 'buy');
      const refP = ticketMode === 'cond'
        ? Number((tcTrigPrice && tcTrigPrice.value) || (activeQuote && activeQuote.price ? activeQuote.price : 0))
        : (ttType.value === 'limit' ? Number(ttPrice.value || 0) : Number(activeQuote && activeQuote.price ? activeQuote.price : 0));
      if (effectiveBuy) {
        if (!Number.isFinite(refP) || refP <= 0) {
          showToast('请先查盘口或填写有效委托价');
          return;
        }
        const raw = Math.floor((s.available_cash * frac) / (refP * 1.002));
        const shares = isStar
          ? (raw >= 200 ? raw : 0)
          : (isBse ? (raw >= 100 ? raw : 0) : Math.floor(raw / 100) * 100);
        if (shares > 0) ttQty.value = String(shares);
      } else {
        const foundPos = acc.positions.find(p => normalizeCodeClient(p.code) === codeStr);
        const baseQty = foundPos ? Number((ticketMode === 'cond' ? foundPos.quantity : foundPos.sellable_qty) || 0) : 0;
        if (baseQty > 0) {
          let shares = frac >= 0.95 ? baseQty : Math.floor((baseQty * frac) / 100) * 100;
          if (isStar) {
            shares = frac >= 0.95 ? baseQty : Math.max(Math.min(200, baseQty), Math.floor(baseQty * frac));
          } else {
            shares = Math.max(Math.min(100, baseQty), shares);
          }
          ttQty.value = String(Math.min(baseQty, shares));
        }
      }
      updateEst();
    };
  }

  for (const bEl of [tcPmode, tcTpPrice, tcSlPrice, tcTrigPrice, tcTrailPct, byId('tt-br-sl'), byId('tt-br-tp')]) {
    if (bEl) {
      bEl.addEventListener('input', updateEst);
      bEl.addEventListener('change', updateEst);
    }
  }

  for (const adjBtn of screen.querySelectorAll('[data-pos-adjust]')) {
    adjBtn.onclick = () => {
      const pObj = acc.positions.find(x => x.code === adjBtn.dataset.posAdjust);
      if (pObj) openAdjustPositionModal(pObj, () => renderRoute(true));
    };
  }

  for (const pt of screen.querySelectorAll('[data-pos-trade]')) {
    pt.onclick = async () => {
      const targetCode = pt.dataset.posTrade;
      const targetSide = pt.dataset.side;
      checkSnapshotLinkCode(targetCode);
      activeOrderDirty = true;
      ticketMode = 'normal';
      for (const x of screen.querySelectorAll('#tt-mode-tabs button')) {
        x.classList.toggle('active', x.dataset.tmode === 'normal');
      }
      tSide = targetSide;
      for (const x of screen.querySelectorAll('[data-tside]')) {
        x.className = x.dataset.tside === tSide ? (tSide === 'buy' ? 'active-buy' : 'active-sell') : '';
      }
      byId('trade-ticket-card')?.scrollIntoView({behavior: 'smooth', block: 'center'});
      const ok = await refreshQuote(targetCode);
      if (
        ok
        && seq === navGeneration
        && ticketMode === 'normal'
        && tSide === targetSide
        && normalizeCodeClient(ttCode.value) === normalizeCodeClient(targetCode)
        && tSide === 'sell'
        && pt.dataset.sellable
      ) {
        ttQty.value = pt.dataset.sellable;
        updateEst();
      }
    };
  }

  for (const pp of screen.querySelectorAll('[data-pos-protect]')) {
    pp.onclick = async () => {
      const targetCode = pp.dataset.posProtect;
      checkSnapshotLinkCode(targetCode);
      activeOrderDirty = true;
      ticketMode = 'cond';
      if (tcCtype) tcCtype.value = 'oco';
      for (const x of screen.querySelectorAll('#tt-mode-tabs button')) {
        x.classList.toggle('active', x.dataset.tmode === 'cond');
      }
      ttCode.value = targetCode;
      if (pp.dataset.qty) ttQty.value = pp.dataset.qty;
      updateEst();
      byId('trade-ticket-card')?.scrollIntoView({behavior: 'smooth', block: 'center'});
      const ok = await refreshQuote(targetCode);
      if (
        ok
        && seq === navGeneration
        && ticketMode === 'cond'
        && normalizeCodeClient(ttCode.value) === normalizeCodeClient(targetCode)
        && pp.dataset.qty
      ) {
        ttQty.value = pp.dataset.qty;
        updateEst();
      }
    };
  }

  async function submitTradeTicket() {
    if (ttSubmit.disabled) return;
    setTicketError('');
    const effSnapId = (linkedSnapshotId !== null && normalizeCodeClient(ttCode.value) === linkedSnapshotCode)
      ? linkedSnapshotId
      : null;
    if (ticketMode === 'cond') {
      const ct = tcCtype.value;
      const codeTrim = ttCode.value.trim();
      if (!codeTrim) {
        const msg = '请先输入 6 位 A 股股票代码';
        setTicketError(msg);
        showToast(msg);
        ttCode.focus();
        return;
      }
      const normCodeCond = normalizeCodeClient(codeTrim);
      const foundPosCond = acc.positions.find(p => normalizeCodeClient(p.code) === normCodeCond);
      const heldQtyCond = foundPosCond ? Number(foundPosCond.quantity || 0) : 0;
      if (ct !== 'breakout_buy' && heldQtyCond <= 0) {
        const msg = '当前未持有该股，无法设置卖出止盈/止损条件单；请先买入持仓，或改选「突破压力位自动追买」';
        setTicketError(msg);
        showToast(msg);
        tcCtype?.focus();
        return;
      }
      const qtyNum = Number(ttQty.value);
      if (!Number.isInteger(qtyNum) || qtyNum <= 0) {
        const msg = '请填写有效的正整数委托股数';
        setTicketError(msg);
        showToast(msg);
        ttQty.focus();
        return;
      }
      const body = {
        code: codeTrim,
        quantity: qtyNum,
        order_price_mode: tcPmode.value,
      };
      if (effSnapId) body.source_snapshot_id = effSnapId;
      if (ct === 'oco') {
        if (!(Number(tcTpPrice.value) > 0) || !(Number(tcSlPrice.value) > 0)) {
          const msg = '请填写有效的止盈价和止损价';
          setTicketError(msg);
          showToast(msg);
          (!(Number(tcTpPrice.value) > 0) ? tcTpPrice : tcSlPrice).focus();
          return;
        }
        body.oco_pair = true;
        body.take_profit_price = tcTpPrice.value;
        body.stop_loss_price = tcSlPrice.value;
      } else if (ct === 'trailing_stop') {
        if (!(Number(tcTrailPct.value) >= 1 && Number(tcTrailPct.value) <= 35)) {
          const msg = '最高点回撤触发比例需在 1%–35% 之间';
          setTicketError(msg);
          showToast(msg);
          tcTrailPct.focus();
          return;
        }
        body.cond_type = 'trailing_stop';
        body.trail_pct = tcTrailPct.value;
      } else {
        if (!(Number(tcTrigPrice.value) > 0)) {
          const msg = '请填写有效的触发价格';
          setTicketError(msg);
          showToast(msg);
          tcTrigPrice.focus();
          return;
        }
        body.cond_type = ct;
        body.trigger_price = tcTrigPrice.value;
      }
      ttSubmit.disabled = true;
      try {
        const res = await api('/api/v2/conditional-orders', 'POST', body);
        if (seq !== navGeneration) return;
        activeOrderDirty = false;
        const names = (res.created || []).map(c => `${c.cond_type_label}@${c.trigger_price}`).join(' + ');
        showToast(`条件单已启动监控：${names}`);
        renderRoute(true);
      } catch (err) {
        if (seq !== navGeneration) return;
        const errMsg = displayError(err);
        setTicketError(errMsg);
        showToast(errMsg);
        if (ttSubmit.isConnected) ttSubmit.disabled = false;
      }
      return;
    }

    const normCode = normalizeCodeClient(ttCode.value);
    const foundPos = acc.positions.find(p => normalizeCodeClient(p.code) === normCode);
    const sellable = foundPos ? Number(foundPos.sellable_qty || 0) : 0;
    const check = validateOrderTicketInput({
      code: ttCode.value,
      side: tSide,
      orderType: ttType.value,
      limitPriceRaw: ttPrice.value,
      quantityRaw: ttQty.value,
      sellableQty: sellable,
    });
    if (!check.ok) {
      setTicketError(check.message);
      showToast(check.message);
      if (check.field === 'code') ttCode.focus();
      else if (check.field === 'price') ttPrice.focus();
      else if (check.field === 'qty') ttQty.focus();
      return;
    }
    ttSubmit.disabled = true;
    try {
      const brSl = byId('tt-br-sl')?.value.trim();
      const brTp = byId('tt-br-tp')?.value.trim();
      const orderPayload = {
        code: ttCode.value.trim(),
        side: tSide,
        order_type: ttType.value,
        limit_price: ttType.value === 'limit' ? Number(ttPrice.value) : null,
        quantity: Number(ttQty.value),
      };
      if (effSnapId) orderPayload.source_snapshot_id = effSnapId;
      if (tSide === 'buy') {
        if (brSl) orderPayload.stop_loss_price = Number(brSl);
        if (brTp) orderPayload.take_profit_price = Number(brTp);
      }
      const res = await api('/api/v2/orders', 'POST', orderPayload);
      if (seq !== navGeneration) return;
      activeOrderDirty = false;
      showToast(`已提交：${res.order.name} ${res.order.side_label} ${res.order.quantity}股 · ${res.order.status_label}${res.risk_hint ? '（' + res.risk_hint + '）' : ''}`);
      renderRoute(true);
    } catch (err) {
      if (seq !== navGeneration) return;
      const errMsg = displayError(err);
      setTicketError(errMsg);
      showToast(errMsg);
      if (ttSubmit.isConnected) ttSubmit.disabled = false;
    }
  }

  tradeForm.onsubmit = ev => {
    ev.preventDefault();
  };
  ttSubmit.onclick = submitTradeTicket;

  for (const cb of screen.querySelectorAll('[data-cancel-order]')) {
    cb.onclick = async () => {
      cb.disabled = true;
      try {
        await api('/api/v2/orders/cancel', 'POST', {order_id: Number(cb.dataset.cancelOrder)});
        if (seq !== navGeneration) return;
        showToast('委托已撤单，冻结资金/股数已释放');
        renderRoute(true);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        if (cb.isConnected) cb.disabled = false;
      }
    };
  }

  for (const ccb of screen.querySelectorAll('[data-cancel-cond]')) {
    ccb.onclick = async () => {
      ccb.disabled = true;
      try {
        const cancelOco = ccb.dataset.cancelOco === '1';
        await api('/api/v2/conditional-orders/cancel', 'POST', {
          cond_id: Number(ccb.dataset.cancelCond),
          cancel_oco_group: cancelOco,
        });
        if (seq !== navGeneration) return;
        showToast(cancelOco ? '已撤销整组 OCO 条件单' : '条件单已撤销');
        renderRoute(true);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        if (ccb.isConnected) ccb.disabled = false;
      }
    };
  }

  if (orderFocus && focusOrderId !== null && !orderFocus.error) {
    const targetRow = byId(`manual-order-row-${focusOrderId}`);
    targetRow.focus({preventScroll: true});
    targetRow.scrollIntoView({block: 'center'});
  }
}

/* ==================== 页面 5：模型、推送与空间设置（#settings） ==================== */
const deliveryLabels = {
  queued: '排队中', sending: '发送中', accepted: '渠道已接收', failed: '失败', unknown: '结果未知',
  expired: '已过期', cancelled: '已取消', unsubscribed: '未订阅', retry: '等待重试', sent: '历史发送记录',
};

function renderDeliveryLogs(logs) {
  if (!logs.length) return '<div class="flat">暂无投递记录</div>';
  return `<strong>最近投递记录（${logs.length}）</strong>
    <div class="event-ann-list">${logs.map(log => {
      const tone = log.status === 'accepted' ? 'bull' : ['failed', 'unknown', 'retry'].includes(log.status) ? 'watch' : 'neutral';
      return `<article data-status="${escapeHtml(log.status)}" data-log-id="${log.id}">
        <span class="pill ${tone}">${deliveryLabels[log.status]}</span>
        <strong>${escapeHtml(log.title)}</strong> · ${escapeHtml(log.created_at)}
        ${log.error_msg ? `<div class="pa-reason">${escapeHtml(log.error_msg)}</div>` : ''}
        ${log.status === 'unknown' ? '<div>请在渠道侧核实，系统不会自动重发。</div>' : ''}
        ${log.attempted_at ? `<div>第 ${log.attempts} 次尝试 ${escapeHtml(log.attempted_at)}</div>` : ''}
        ${log.next_attempt_at ? `<div>下次尝试 ${escapeHtml(log.next_attempt_at)}</div>` : ''}
        ${log.expires_at ? `<div>有效期至 ${escapeHtml(log.expires_at)}</div>` : ''}
        <div class="al-actions">
          ${log.read_at ? `<span>已读 ${escapeHtml(log.read_at)}</span>` : '<button class="v2-btn sm" type="button" data-ack="read">标为已读</button>'}
          ${log.handled_at ? `<span>已处理 ${escapeHtml(log.handled_at)}</span>` : '<button class="v2-btn sm" type="button" data-ack="handled">标为已处理</button>'}
        </div>
      </article>`;
    }).join('')}</div>`;
}

function renderAlertSettingsCardHtml(alertCfg, alertLoadErr = null) {
  if (!alertCfg) {
    if (!alertLoadErr) return '';
    return `
      <section class="v2-card side-card" style="grid-column:1 / -1" id="alert-settings-card">
        <h2>
          <span>多通道实时盯盘推送（Webhook）</span>
          <span class="pill bear">加载失败</span>
        </h2>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;font-size:13px;color:var(--up-c)">
          <span>推送配置读取失败：${escapeHtml(alertLoadErr)}</span>
          <button type="button" class="v2-btn sm" id="al-retry-load-btn">重试加载</button><a href="#actions?view=schedule">上班族定时检查</a>
        </div>
      </section>
    `;
  }
  const channels = alertCfg.channels;
  return `
    <section class="v2-card side-card" style="grid-column:1 / -1" id="alert-settings-card">
      <h2>
        <span>通知订阅与投递记录</span>
        <span class="pill ${alertCfg.enabled ? 'bull' : 'neutral'}">${alertCfg.enabled ? '已开启 · ' + escapeHtml(alertCfg.channel_label) : '未启用'}</span>
      </h2>
      <div class="push-link">${alertCfg.has_webhook ? '已绑定渠道' : '尚未绑定渠道'} · 到价提醒只通知，定时摘要需另行开启。<a href="#actions?view=schedule">设置上班族定时摘要 →</a></div>
      <details class="webhook-guide-details">
        <summary>📖 新手 30 秒配置小抄：如何获取飞书 / 企业微信 / 钉钉群机器人 Webhook 地址？</summary>
        <div class="webhook-guide-grid">
          <div class="webhook-guide-col">
            <b>1. 飞书群机器人（推荐）</b>
            <div>电脑端打开任意飞书群（可建 1 人盯盘群）→ 右上角「设置 ···」→「群机器人」→「添加机器人」→「自定义机器人」→ 复制 Webhook 地址粘贴到下方（若开启签名校验，将密钥填到右侧密钥框）。</div>
          </div>
          <div class="webhook-guide-col">
            <b>2. 企业微信群机器人</b>
            <div>打开企业微信内部群 → 右上角「···」→「添加群机器人」→「新创建一个机器人」→ 复制 <code>https://qyapi.weixin.qq.com/...</code> 地址粘贴即可（无需填密钥）。</div>
          </div>
          <div class="webhook-guide-col">
            <b>3. 钉钉群机器人</b>
            <div>电脑端钉钉群 → 右上角「群设置」→「机器人」→「添加 · 自定义」→ 安全设置勾选「加签」并把 <code>SEC...</code> 密钥填到右侧密钥框，粘贴 Webhook 地址后点击「试发一次」，核实后再保存。</div>
          </div>
        </div>
      </details>
      <form id="alert-cfg-form" class="v2-form-grid" autocomplete="off">
        <div class="llm-form-row-2">
          <label class="v2-field">
            <span>推送通道</span>
            <select id="al-channel">
              ${channels.map(ch => `<option value="${escapeHtml(ch.id)}"${ch.id === alertCfg.channel_type ? ' selected' : ''}>${escapeHtml(ch.label)}</option>`).join('')}
            </select>
          </label>
          <div class="v2-field" style="align-content:end">
            <span>全局推送总开关</span>
            <label style="display:inline-flex;align-items:center;gap:7px;min-height:35px;font-size:13px;font-weight:680;cursor:pointer">
              <input type="checkbox" id="al-enabled" ${alertCfg.enabled ? 'checked' : ''} style="width:auto;min-height:auto">
              <span>启用后台盯盘与成交推送</span>
            </label>
          </div>
        </div>
        <div class="llm-form-row-2">
          <label class="v2-field">
            <span>HTTPS Webhook 地址 ${alertCfg.has_webhook ? '<small class="flat">已设置</small>' : ''}</span>
            <input type="url" id="al-url" maxlength="512" placeholder="${alertCfg.has_webhook ? '同一渠道留空保留原地址' : '输入通知渠道地址'}">
          </label>
          <label class="v2-field">
            <span>加签密钥 / Bearer / Telegram ChatID ${alertCfg.has_secret ? '<small class="flat">已设置</small>' : ''}</span>
            <input type="password" id="al-secret" maxlength="256" autocomplete="new-password" placeholder="选填（Telegram 必填目标 chat_id）">
          </label>
        </div>
        <div class="screener-check-row">
          <div class="screener-checks">
            <label><input type="checkbox" id="al-n-fill" ${alertCfg.notify_order_fill ? 'checked' : ''} style="width:auto;min-height:auto"> 模拟挂单撮合成交</label>
            <label><input type="checkbox" id="al-n-price" ${alertCfg.notify_price_alert ? 'checked' : ''} style="width:auto;min-height:auto"> 到价与涨跌提醒</label>
            <label><input type="checkbox" id="al-n-cond" ${alertCfg.notify_cond_trigger ? 'checked' : ''} style="width:auto;min-height:auto"> 条件单 / OCO 触发</label>
            <label><input type="checkbox" id="al-n-warn" ${alertCfg.notify_stop_warning ? 'checked' : ''} style="width:auto;min-height:auto"> 持仓破位回撤预警 (-7%)</label>
            <label><input type="checkbox" id="al-n-quant" ${alertCfg.notify_quant_rebalance ? 'checked' : ''} style="width:auto;min-height:auto"> 自动量化策略舱调仓</label>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            ${alertCfg.has_webhook ? '<button type="button" class="v2-btn sm" id="al-clear-btn">清空地址</button>' : ''}
            <button type="button" class="v2-btn sm" id="al-cancel-btn">取消修改</button>
            <button type="button" class="v2-btn sm" id="al-test-btn">试发一次</button>
            <button type="button" class="v2-btn sm primary" id="al-save-btn">保存推送设置</button>
          </div>
        </div>
        <div id="al-test-result" role="status">试发仅使用本次草稿。更换通道或地址时，请重新填写所需密钥。</div>
      </form>
      <div id="al-log-list">${renderDeliveryLogs(alertCfg.recent_logs)}</div>
    </section>
  `;
}

function renderRequestTimings() {
  // 仅读取此标签页已有的计时。路径只用于匹配，不展示网址、代码或账户内容。
  const names = new Map([
    ['/api/v2/bootstrap', '看盘'], ['/api/v2/stock', '个股'],
    ['/api/v2/screener', '选股'], ['/api/v2/review', '复盘']
  ]);
  const records = [];
  for (const e of performance.getEntriesByType('resource').reverse()) {
    if (e.initiatorType !== 'fetch' || !e.serverTiming?.length) continue;
    const url = new URL(e.name);
    const label = names.get(url.pathname);
    if (url.origin !== location.origin || !label) continue;
    const t = Object.fromEntries(e.serverTiming.map(m => [m.name, m.duration]));
    if (![t.queue,t.db,t.auth,t.app,t.encode].every(Number.isFinite)) continue;
    const server = t.queue + t.db + t.auth + t.app + t.encode;
    const line = label + ' · 请求 ' + Math.round(e.duration) + ' 毫秒 · 服务端已计时 ' + Math.round(server) + ' 毫秒';
    const parts = '排队 ' + t.queue + ' / 数据库连接 ' + t.db + ' / 鉴权 ' + t.auth + ' / 业务 ' + t.app + ' / 编码 ' + t.encode;
    records.push(`<li><strong>${escapeHtml(line)}</strong><br>${escapeHtml(parts)}</li>`);
    if (records.length === 6) break;
  }
  if (!records.length) return '';
  return `<details id="request-timings" class="v2-card side-card" style="grid-column:1 / -1">
    <summary>最近请求耗时（技术诊断，普通用户可忽略）</summary>
    <p class="muted">本页已记录的成功请求，最新在前。差额可能来自网络、代理或未计时的环节。单位为毫秒，不含页面绘制。</p>
    <ol>${records.join('')}</ol>
  </details>`;
}

function mountSettingsDom(screen, seq, llmData, adminData, alertData = null, alertLoadErr = null) {
  let latestAdmin = adminData;
  let latestAlert = alertData;
  let latestAlertErr = alertLoadErr;
  const typeNames = {gemini: 'Gemini API', openai_compat: 'OpenAI 兼容', ollama: '本机 Ollama'};
  if (llmData && llmData.ai_quota) {
    currentAiQuota = llmData.ai_quota;
  }

  function bindAlertHandlers(state) {
    const retryBtn = byId('al-retry-load-btn');
    if (retryBtn) {
      retryBtn.onclick = async () => {
        retryBtn.disabled = true;
        retryBtn.textContent = '加载中…';
        try {
          latestAlert = await api('/api/v2/alerts/settings');
          latestAlertErr = null;
          if (seq !== navGeneration) return;
          buildSettingsDom(state);
        } catch (err) {
          latestAlertErr = displayError(err);
          if (seq !== navGeneration) return;
          showToast(latestAlertErr);
          buildSettingsDom(state);
        }
      };
    }
    const form = byId('alert-cfg-form');
    if (!form) return;
    const notice = byId('al-test-result');
    const logList = byId('al-log-list');
    const setAlertBtnsDisabled = disabled => {
      for (const el of form.elements) el.disabled = disabled;
      for (const btn of logList.querySelectorAll('[data-ack]')) btn.disabled = disabled;
    };
    const hint = notice.textContent;
    form.oninput = () => {
      notice.textContent = hint;
      delete notice.dataset.status;
    };
    byId('al-cancel-btn').onclick = () => {
      form.reset();
      form.oninput();
    };
    logList.onclick = async ev => {
      const btn = ev.target.closest('[data-ack]');
      if (!btn) return;
      const id = Number(btn.closest('[data-log-id]').dataset.logId);
      setAlertBtnsDisabled(true);
      try {
        const settings = await api('/api/v2/alerts/ack', 'POST', {id, action: btn.dataset.ack});
        if (!logList.isConnected) return;
        latestAlert = settings;
        const offset = logList.querySelector('.event-ann-list').scrollTop;
        logList.innerHTML = renderDeliveryLogs(settings.recent_logs);
        logList.querySelector('.event-ann-list').scrollTop = offset;
      } catch (err) {
        if (logList.isConnected) showToast(displayError(err));
      } finally {
        setAlertBtnsDisabled(false);
      }
    };
    const collectAlertPayload = () => {
      const p = {
        enabled: Boolean(byId('al-enabled').checked),
        channel_type: byId('al-channel').value,
        notify_order_fill: Boolean(byId('al-n-fill').checked),
        notify_price_alert: byId('al-n-price').checked,
        notify_cond_trigger: Boolean(byId('al-n-cond').checked),
        notify_stop_warning: Boolean(byId('al-n-warn').checked),
        notify_quant_rebalance: Boolean(byId('al-n-quant').checked),
      };
      const u = byId('al-url').value.trim();
      if (u) p.webhook_url = u;
      const s = byId('al-secret').value.trim();
      if (s) p.secret_token = s;
      return p;
    };
    form.onsubmit = ev => ev.preventDefault();
    byId('al-save-btn').onclick = async () => {
      if (!form.reportValidity()) return;
      const urlVal = byId('al-url').value.trim();
      if (byId('al-enabled').checked && !urlVal && !latestAlert?.has_webhook) {
        const msg = '开启后台推送前，请先填写 HTTPS Webhook 地址';
        notice.textContent = msg;
        notice.dataset.status = 'failed';
        showToast(msg);
        byId('al-url')?.focus();
        return;
      }
      setAlertBtnsDisabled(true);
      try {
        latestAlert = await api('/api/v2/alerts/settings', 'POST', collectAlertPayload());
        latestAlertErr = null;
        if (seq !== navGeneration) return;
        showToast(latestAlert.enabled ? '已保存并开启多通道盯盘推送' : '已保存推送配置');
        buildSettingsDom(state);
      } catch (err) {
        if (seq !== navGeneration) return;
        showToast(displayError(err));
        setAlertBtnsDisabled(false);
      }
    };
    byId('al-test-btn').onclick = async () => {
      if (!form.reportValidity()) return;
      const urlVal = byId('al-url').value.trim();
      if (!urlVal && !latestAlert?.has_webhook) {
        const msg = '请先填写 HTTPS Webhook 地址后再试发';
        notice.textContent = msg;
        notice.dataset.status = 'failed';
        showToast(msg);
        byId('al-url')?.focus();
        return;
      }
      setAlertBtnsDisabled(true);
      notice.textContent = '等待渠道回执…';
      delete notice.dataset.status;
      try {
        const res = await api('/api/v2/alerts/test', 'POST', collectAlertPayload());
        if (!form.isConnected) return;
        latestAlert = res.settings;
        logList.innerHTML = renderDeliveryLogs(res.settings.recent_logs);
        notice.dataset.status = res.status;
        notice.textContent = `试发 · ${deliveryLabels[res.status]}${res.error ? ' · ' + res.error : ''}。正式设置未更改。`;
      } catch (err) {
        notice.textContent = err.status === 400 ? displayError(err) : '未取得试发回执，请先在渠道侧核实。';
      } finally {
        setAlertBtnsDisabled(false);
      }
    };
    const clearBtn = byId('al-clear-btn');
    if (clearBtn) {
      clearBtn.onclick = async () => {
        setAlertBtnsDisabled(true);
        try {
          latestAlert = await api('/api/v2/alerts/settings', 'POST', {
            enabled: false,
            clear_webhook: true,
            clear_secret: true,
          });
          latestAlertErr = null;
          if (seq !== navGeneration) return;
          showToast('已清空 Webhook 地址并关闭推送');
          buildSettingsDom(state);
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
          setAlertBtnsDisabled(false);
        }
      };
    }
  }

  function syncSelfQuotaFromAdmin(state) {
    if (!latestAdmin || !currentUser) return;
    const me = latestAdmin.users.find(u => u.id === currentUser.id);
    if (!me) return;
    const nextQuota = {
      ai_enabled: me.ai_enabled,
      ai_quota_usd: me.ai_quota_usd,
      ai_spent_usd: me.ai_spent_usd,
      ai_remaining_usd: me.ai_remaining_usd,
      call_count: me.ai_calls,
      total_tokens: me.ai_tokens,
    };
    state.ai_quota = nextQuota;
    syncAiQuota(nextQuota);
  }

  function buildSettingsDom(state) {
    if (seq !== navGeneration) return;
    cachedAiPaidEngine = isPaidAiState(state);
    const quotaBlock = renderQuotaBoxHtml(state.ai_quota);
    const alertCardHtml = renderAlertSettingsCardHtml(latestAlert, latestAlertErr);
    if (!state.can_manage) {
      screen.innerHTML = `
        <div class="settings-grid">
          <section class="v2-card side-card" style="grid-column:1 / -1">
            <h2><span>智能投研与量化解读</span><span class="pill bull">已就绪</span></h2>
            <p style="margin:6px 0 0;color:var(--text-sub);font-size:12.5px">个股深度诊断、盘后复盘与小白术语问答均已开箱可用，系统会自动结合本地量化模型与公开行情生成解读，无需额外配置。</p>
            <p style="margin:8px 0 0;color:var(--text-sub);font-size:12.5px">${escapeHtml(state.privacy_note)}</p>
          </section>
          ${alertCardHtml}
          ${renderRequestTimings()}
        </div>
      `;
      bindAlertHandlers(state);
      return;
    }

    const presetOpts = state.presets.map(pr => `<option value="${escapeHtml(pr.preset)}">${escapeHtml(pr.label)}</option>`).join('');
    const rowsHtml = state.providers.map(p => {
      const keyStatus = p.type === 'ollama'
        ? '本机免密钥'
        : (p.has_api_key
          ? '密钥 ' + escapeHtml(p.api_key_masked)
          : (p.env_key_present ? '环境变量 ' + escapeHtml(p.api_key_env || '') + ' 已就绪' : '未配置密钥'));
      return `
      <div style="padding:12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <div>
          <div><strong>${escapeHtml(p.label)}</strong> <span class="board-tag">${escapeHtml(typeNames[p.type] || p.type)}</span> ${p.is_active ? '<span class="pill bull">使用中</span>' : ''}</div>
          <div style="font-size:12px;color:var(--text-sub);margin-top:3px">${escapeHtml(p.model)}${p.thinking_level ? ' · 思考 ' + escapeHtml(p.thinking_level.toUpperCase()) : ''} · ${keyStatus}</div>
          <div class="llm-row-status" style="font-size:12px;color:var(--brand-c)"></div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          ${p.is_active ? '' : `<button type="button" class="v2-btn sm primary" data-llm-act="${escapeHtml(p.id)}">启用</button>`}
          <button type="button" class="v2-btn sm" data-llm-test="${escapeHtml(p.id)}">测联</button>
          <button type="button" class="v2-btn sm" data-llm-edit="${escapeHtml(p.id)}">编辑</button>
          <button type="button" class="v2-btn sm" data-llm-del="${escapeHtml(p.id)}">删除</button>
        </div>
      </div>
    `;
    }).join('');

    const invitesList = (latestAdmin && Array.isArray(latestAdmin.invite_codes)) ? latestAdmin.invite_codes : [];
    const activeInvites = invitesList.filter(item => item.active);
    const inviteRowsHtml = invitesList.length
      ? `
        <div class="v2-table-wrap" style="margin-bottom:14px">
          <table class="v2-table">
            <thead><tr><th>专属邀请码</th><th>备注</th><th>初始配额</th><th>使用情况</th><th>状态</th><th>操作</th></tr></thead>
            <tbody>
              ${invitesList.map(inv => `
                <tr>
                  <td><code style="font-weight:750">${escapeHtml(inv.code)}</code></td>
                  <td>${escapeHtml(inv.label || '—')}</td>
                  <td>${fmtUsd(inv.quota_usd)}</td>
                  <td>${inv.used_count}/${inv.max_uses}${inv.used_by_email ? ' · ' + escapeHtml(inv.used_by_email) : ''}</td>
                  <td>${inv.revoked ? '<span class="pill neutral">已作废</span>' : (inv.active ? '<span class="pill bull">可用</span>' : '<span class="pill neutral">已用完</span>')}</td>
                  <td>
                    <div style="display:flex;gap:6px;flex-wrap:wrap">
                      ${inv.active ? `<button type="button" class="v2-btn sm" data-copy-inv="${escapeHtml(inv.code)}">复制</button>` : ''}
                      ${inv.active ? `<button type="button" class="v2-btn sm" data-revoke-inv="${inv.id}">作废</button>` : '—'}
                    </div>
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      `
      : '';

    const adminHtml = latestAdmin ? `
      <section class="v2-card side-card" style="grid-column:1 / -1">
        <h2>
          <span>成员配额权限与邀请码管理</span>
          <span class="pill ${latestAdmin.registration_open ? 'bull' : 'neutral'}">${latestAdmin.registration_open ? '凭邀请码开放注册' : '已关闭新注册'}</span>
        </h2>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:12px;border-radius:8px;background:var(--surface-2);border:1px solid var(--border);margin-bottom:12px">
          <div>
            <span style="font-size:12px;color:var(--text-sub)">通用受邀码：</span>
            <code style="font-size:16px;font-weight:800;margin-left:6px">${escapeHtml(latestAdmin.invite_code)}</code>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <button type="button" class="v2-btn sm" id="adm-copy">复制邀请码</button>
            <button type="button" class="v2-btn sm" id="adm-rotate">更换邀请码</button>
            <button type="button" class="v2-btn sm ${latestAdmin.registration_open ? '' : 'primary'}" id="adm-toggle">
              ${latestAdmin.registration_open ? '暂停新用户注册' : '开放邀请码注册'}
            </button>
          </div>
        </div>

        <form id="adm-inv-form" class="invite-gen-bar" autocomplete="off">
          <label class="v2-field">
            <span>批量数量</span>
            <select id="inv-count">
              <option value="1">1 个</option>
              <option value="3">3 个</option>
              <option value="5" selected>5 个</option>
              <option value="10">10 个</option>
            </select>
          </label>
          <label class="v2-field">
            <span>每人 AI 配额 ($)</span>
            <input id="inv-quota" type="number" min="0" max="10000" step="0.01" value="${Number(latestAdmin.default_ai_quota_usd || 20)}" required>
          </label>
          <label class="v2-field grow">
            <span>备注（可选）</span>
            <input id="inv-label" type="text" maxlength="40" placeholder="如：同事试用">
          </label>
          <button type="submit" class="v2-btn sm primary" id="inv-gen-btn">生成单次邀请码</button>
          ${activeInvites.length ? `<button type="button" class="v2-btn sm" id="inv-copy-all">复制全部可用码 (${activeInvites.length})</button>` : ''}
        </form>
        ${inviteRowsHtml}

        <div class="v2-table-wrap">
          <table class="v2-table">
            <thead><tr><th>称呼</th><th>邮箱</th><th>角色</th><th>AI 权限</th><th>Gemini 用量 / 配额</th><th>配额调整</th><th>操作</th></tr></thead>
            <tbody>
              ${latestAdmin.users.map(u => `
                <tr>
                  <td><b>${escapeHtml(u.display_name)}</b></td>
                  <td>${escapeHtml(u.email)}</td>
                  <td>${u.role === 'admin' ? '<span class="pill bull">管理员</span>' : '成员'}</td>
                  <td>${u.ai_enabled ? '<span class="pill bull">已启用</span>' : '<span class="pill bear">已暂停</span>'}</td>
                  <td style="font-variant-numeric:tabular-nums">
                    <strong>${fmtUsd(u.ai_spent_usd)}</strong> / ${fmtUsd(u.ai_quota_usd)}
                    <div style="font-size:11px;color:var(--text-sub)">${Number(u.ai_calls || 0)} 次 · 剩 ${fmtUsd(u.ai_remaining_usd)}</div>
                  </td>
                  <td>
                    <div class="quota-edit-cell">
                      <input type="number" class="quota-input" min="0" max="10000" step="0.01" value="${Number(u.ai_quota_usd)}" data-quota-input="${u.id}" aria-label="${escapeHtml(u.display_name)}配额美元">
                      <button type="button" class="v2-btn sm" data-quota-save="${u.id}">保存</button>
                    </div>
                  </td>
                  <td>
                    <div style="display:flex;gap:6px;flex-wrap:wrap">
                      <button type="button" class="v2-btn sm" data-quota-toggle="${u.id}" data-next-enabled="${u.ai_enabled ? '0' : '1'}">${u.ai_enabled ? '停用 AI' : '启用 AI'}</button>
                      ${u.ai_spent_usd > 0 ? `<button type="button" class="v2-btn sm" data-quota-reset="${u.id}">清零已用</button>` : ''}
                    </div>
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      </section>
    ` : '';

    screen.innerHTML = `
      <div class="settings-grid">
        <section class="v2-card side-card">
          <h2><span>当前 AI 投研引擎</span><span class="pill bull" title="${escapeHtml(state.active_mode)}">${escapeHtml(state.active_mode)}</span></h2>
          <div style="display:grid;gap:10px">
            <div style="padding:12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);display:flex;justify-content:space-between;align-items:center">
              <div>
                <strong>本地量化规则引擎（免密钥兜底）</strong>
                <div style="font-size:12px;color:var(--text-sub)">零延迟输出四维评分与标准点位模板</div>
              </div>
              ${!state.active_id ? '<span class="pill bull">使用中</span>' : '<button type="button" class="v2-btn sm" data-llm-act="">切回本地</button>'}
            </div>
            ${rowsHtml}
            ${quotaBlock}
          </div>
        </section>

        <section class="v2-card side-card">
          <h2 id="llm-form-h">添加 / 更新大模型配置</h2>
          <form id="llm-cfg-form" class="v2-form-grid" autocomplete="off">
            <label class="v2-field"><span>快捷预设模板</span><select id="lf-preset">${presetOpts}</select></label>
            <div class="llm-form-row-2">
              <label class="v2-field"><span>显示名称</span><input id="lf-label" required maxlength="60"></label>
              <label class="v2-field"><span>标识 ID</span><input id="lf-id" required maxlength="40" pattern="[a-z0-9][a-z0-9_\\-]{0,39}"></label>
            </div>
            <div class="llm-form-row-2">
              <label class="v2-field"><span>模型名称</span><input id="lf-model" required maxlength="120"></label>
              <label class="v2-field">
                <span>思考程度 (Gemini)</span>
                <select id="lf-thinking">
                  <option value="">默认</option>
                  <option value="low">Low（快）</option>
                  <option value="medium">Medium（均衡）</option>
                  <option value="high">High（深度）</option>
                  <option value="xhigh">XHigh（极限）</option>
                </select>
              </label>
            </div>
            <div class="llm-form-row-2">
              <label class="v2-field">
                <span>协议类型</span>
                <select id="lf-type">
                  <option value="gemini">Gemini 原生 API</option>
                  <option value="openai_compat">OpenAI 兼容接口</option>
                  <option value="ollama">本机 Ollama</option>
                </select>
              </label>
              <label class="v2-field"><span>Base URL</span><input id="lf-url" required maxlength="240"></label>
            </div>
            <div class="llm-form-row-2">
              <label class="v2-field"><span>API Key（留空保留原密钥）</span><input id="lf-key" type="password" autocomplete="new-password"></label>
              <label class="v2-field"><span>或环境变量名</span><input id="lf-env" maxlength="64"></label>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <button type="button" class="v2-btn" id="lf-test">测试连接</button>
              <button type="submit" class="v2-btn primary">保存并启用</button>
            </div>
            <div id="lf-status" style="font-size:12.5px;color:var(--brand-c)"></div>
          </form>
        </section>

        ${alertCardHtml}
        ${adminHtml}
        ${renderRequestTimings()}
      </div>
    `;
    bindAlertHandlers(state);

    function fillPreset(key) {
      const pr = state.presets.find(x => x.preset === key) || state.presets[0];
      if (!pr) return;
      byId('lf-id').readOnly = false;
      byId('lf-id').value = pr.id;
      byId('lf-label').value = pr.label;
      byId('lf-type').value = pr.type;
      byId('lf-model').value = pr.model;
      byId('lf-thinking').value = pr.thinking_level || '';
      byId('lf-url').value = pr.base_url;
      byId('lf-env').value = pr.api_key_env || '';
      byId('lf-key').value = '';
    }
    fillPreset('gemini');
    byId('lf-preset').onchange = ev => fillPreset(ev.target.value);

    function collectPayload(activate) {
      const p = {
        id: byId('lf-id').value.trim().toLowerCase(),
        label: byId('lf-label').value.trim(),
        type: byId('lf-type').value,
        model: byId('lf-model').value.trim(),
        thinking_level: byId('lf-thinking').value,
        base_url: byId('lf-url').value.trim(),
        api_key_env: byId('lf-env').value.trim(),
      };
      const k = byId('lf-key').value.trim();
      if (k) p.api_key = k;
      if (activate !== undefined) p.activate = activate;
      return p;
    }

    byId('lf-test').onclick = async () => {
      const btn = byId('lf-test');
      const st = byId('lf-status');
      btn.disabled = true;
      if (st) st.textContent = '正在测试模型连通性…';
      try {
        const r = await api('/api/llm-config/test', 'POST', collectPayload(undefined));
        if (seq !== navGeneration) return;
        if (st && st.isConnected) st.textContent = `连接成功：${r.model}（${r.latency_ms} ms，回复：${r.reply}）`;
      } catch (err) {
        if (seq !== navGeneration) return;
        if (st && st.isConnected) st.textContent = `连接失败：${displayError(err)}`;
      } finally {
        if (btn.isConnected) btn.disabled = false;
      }
    };

    byId('llm-cfg-form').onsubmit = async ev => {
      ev.preventDefault();
      const form = ev.currentTarget;
      const submitBtn = form.querySelector('button[type="submit"]');
      if (submitBtn && submitBtn.disabled) return;
      if (submitBtn) submitBtn.disabled = true;
      try {
        const next = await api('/api/llm-config/providers', 'POST', collectPayload(true));
        if (seq !== navGeneration) return;
        next.ai_quota = state.ai_quota;
        showToast('已保存并启用模型配置');
        buildSettingsDom(next);
      } catch (err) {
        if (seq !== navGeneration) return;
        const stEl = byId('lf-status');
        if (stEl) stEl.textContent = displayError(err);
        if (submitBtn && submitBtn.isConnected) submitBtn.disabled = false;
      }
    };

    for (const b of screen.querySelectorAll('[data-llm-act]')) {
      b.onclick = async () => {
        b.disabled = true;
        try {
          const next = await api('/api/llm-config/active', 'POST', {id: b.dataset.llmAct || null});
          if (seq !== navGeneration) return;
          next.ai_quota = state.ai_quota;
          showToast('已切换当前模型');
          buildSettingsDom(next);
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
          if (b.isConnected) b.disabled = false;
        }
      };
    }

    for (const b of screen.querySelectorAll('[data-llm-test]')) {
      b.onclick = async () => {
        b.disabled = true;
        try {
          const r = await api('/api/llm-config/test', 'POST', {id: b.dataset.llmTest});
          if (seq !== navGeneration) return;
          showToast(`测联通过：${r.model} (${r.latency_ms} ms)`);
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
        } finally {
          if (b.isConnected) b.disabled = false;
        }
      };
    }

    for (const b of screen.querySelectorAll('[data-llm-edit]')) {
      b.onclick = () => {
        const found = state.providers.find(x => x.id === b.dataset.llmEdit);
        if (!found) return;
        byId('llm-form-h').textContent = `编辑模型：${found.label}`;
        byId('lf-id').value = found.id;
        byId('lf-id').readOnly = true;
        byId('lf-label').value = found.label;
        byId('lf-type').value = found.type;
        byId('lf-model').value = found.model;
        byId('lf-thinking').value = found.thinking_level || '';
        byId('lf-url').value = found.base_url;
        byId('lf-env').value = found.api_key_env || '';
        byId('lf-key').value = '';
      };
    }

    for (const b of screen.querySelectorAll('[data-llm-del]')) {
      b.onclick = async () => {
        b.disabled = true;
        try {
          const next = await api('/api/llm-config/providers/' + encodeURIComponent(b.dataset.llmDel), 'DELETE');
          if (seq !== navGeneration) return;
          next.ai_quota = state.ai_quota;
          showToast('已删除模型配置');
          buildSettingsDom(next);
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
          if (b.isConnected) b.disabled = false;
        }
      };
    }

    if (latestAdmin) {
      byId('adm-copy').onclick = async () => {
        try {
          await navigator.clipboard.writeText(latestAdmin.invite_code);
          showToast('邀请码已复制到剪贴板');
        } catch (_) {
          showToast(`邀请码：${latestAdmin.invite_code}`);
        }
      };
      byId('adm-rotate').onclick = async () => {
        const btn = byId('adm-rotate');
        btn.disabled = true;
        try {
          latestAdmin = await api('/api/auth/admin', 'POST', {rotate_invite: true});
          if (seq !== navGeneration) return;
          showToast('已生成全新邀请码');
          buildSettingsDom(state);
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
          if (btn.isConnected) btn.disabled = false;
        }
      };
      byId('adm-toggle').onclick = async () => {
        const btn = byId('adm-toggle');
        btn.disabled = true;
        try {
          const nextMode = latestAdmin.registration_open ? 'closed' : 'invite';
          latestAdmin = await api('/api/auth/admin', 'POST', {registration_mode: nextMode});
          if (seq !== navGeneration) return;
          showToast(nextMode === 'invite' ? '已开放凭邀请码注册' : '已暂停新用户注册');
          buildSettingsDom(state);
        } catch (err) {
          if (seq !== navGeneration) return;
          showToast(displayError(err));
          if (btn.isConnected) btn.disabled = false;
        }
      };

      const invForm = byId('adm-inv-form');
      if (invForm) {
        invForm.onsubmit = async ev => {
          ev.preventDefault();
          const btn = byId('inv-gen-btn');
          btn.disabled = true;
          try {
            const count = parseInt(byId('inv-count').value, 10);
            const quotaUsd = parseFloat(byId('inv-quota').value);
            const label = byId('inv-label').value.trim();
            latestAdmin = await api('/api/auth/admin/invites', 'POST', {
              action: 'create',
              count,
              max_uses: 1,
              quota_usd: quotaUsd,
              label,
            });
            if (seq !== navGeneration) return;
            showToast(`已生成 ${count} 个单次邀请码（每人 ${fmtUsd(quotaUsd)}）`);
            buildSettingsDom(state);
          } catch (err) {
            if (seq !== navGeneration) return;
            showToast(displayError(err));
            if (btn && btn.isConnected) btn.disabled = false;
          }
        };
      }

      const copyAllBtn = byId('inv-copy-all');
      if (copyAllBtn) {
        copyAllBtn.onclick = async () => {
          const text = activeInvites.map(i => i.code).join('\n');
          try {
            await navigator.clipboard.writeText(text);
            showToast(`已复制 ${activeInvites.length} 个可用邀请码`);
          } catch (_) {
            showToast(text);
          }
        };
      }

      for (const b of screen.querySelectorAll('[data-copy-inv]')) {
        b.onclick = async () => {
          const code = b.dataset.copyInv;
          try {
            await navigator.clipboard.writeText(code);
            showToast(`已复制邀请码 ${code}`);
          } catch (_) {
            showToast(`邀请码：${code}`);
          }
        };
      }

      for (const b of screen.querySelectorAll('[data-revoke-inv]')) {
        b.onclick = async () => {
          b.disabled = true;
          try {
            latestAdmin = await api('/api/auth/admin/invites', 'POST', {
              action: 'revoke',
              id: parseInt(b.dataset.revokeInv, 10),
            });
            if (seq !== navGeneration) return;
            showToast('已作废该邀请码');
            buildSettingsDom(state);
          } catch (err) {
            if (seq !== navGeneration) return;
            showToast(displayError(err));
            if (b.isConnected) b.disabled = false;
          }
        };
      }

      for (const b of screen.querySelectorAll('[data-quota-save]')) {
        b.onclick = async () => {
          const uid = parseInt(b.dataset.quotaSave, 10);
          const inp = screen.querySelector(`[data-quota-input="${uid}"]`);
          const val = parseFloat(inp ? inp.value : '');
          if (!Number.isFinite(val) || val < 0 || val > 10000) {
            showToast('请输入 0–10000 之间的有效美元配额');
            if (inp) inp.focus();
            return;
          }
          b.disabled = true;
          try {
            latestAdmin = await api('/api/auth/admin/user-quota', 'POST', {
              user_id: uid,
              ai_quota_usd: val,
            });
            if (seq !== navGeneration) return;
            syncSelfQuotaFromAdmin(state);
            showToast(`已更新配额上限为 ${fmtUsd(val)}`);
            buildSettingsDom(state);
          } catch (err) {
            if (seq !== navGeneration) return;
            showToast(displayError(err));
            if (b.isConnected) b.disabled = false;
          }
        };
      }

      for (const b of screen.querySelectorAll('[data-quota-toggle]')) {
        b.onclick = async () => {
          const uid = parseInt(b.dataset.quotaToggle, 10);
          const nextEnabled = b.dataset.nextEnabled === '1';
          b.disabled = true;
          try {
            latestAdmin = await api('/api/auth/admin/user-quota', 'POST', {
              user_id: uid,
              ai_enabled: nextEnabled,
            });
            if (seq !== navGeneration) return;
            syncSelfQuotaFromAdmin(state);
            showToast(nextEnabled ? '已启用该成员 AI 权限' : '已暂停该成员 AI 权限');
            buildSettingsDom(state);
          } catch (err) {
            if (seq !== navGeneration) return;
            showToast(displayError(err));
            if (b.isConnected) b.disabled = false;
          }
        };
      }

      for (const b of screen.querySelectorAll('[data-quota-reset]')) {
        b.onclick = async () => {
          const uid = parseInt(b.dataset.quotaReset, 10);
          b.disabled = true;
          try {
            latestAdmin = await api('/api/auth/admin/user-quota', 'POST', {
              user_id: uid,
              reset_spent: true,
            });
            if (seq !== navGeneration) return;
            syncSelfQuotaFromAdmin(state);
            showToast('已清零该成员已用额度');
            buildSettingsDom(state);
          } catch (err) {
            if (seq !== navGeneration) return;
            showToast(displayError(err));
            if (b.isConnected) b.disabled = false;
          }
        };
      }
    }
  }

  buildSettingsDom(llmData);
}

/* 主路由调度（支持 SWR 0ms 秒开直出 + 冷启动会话与业务数据 1-RTT 并发加载） */
function canBackgroundRefreshDom(screen, seq, refreshEpoch) {
  if (seq !== navGeneration || refreshEpoch !== cacheEpoch || redirectingToAuth) return false;
  if (activeOrderDirty || aiRequestInFlight > 0 || hasOpenModal() || Guide.active()) return false;
  if (screen.classList.contains('watch-switching')) return false;
  const active = document.activeElement;
  if (active && screen.contains(active)) {
    const tag = active.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || active.isContentEditable) return false;
    if (active.closest && active.closest('form, .screener-filter-panel')) return false;
  }
  const resetBox = byId('reset-account-box');
  if (resetBox && !resetBox.hidden) return false;
  if (['watch','screener','review'].includes(document.body?.dataset.view) && hasDirtyScreenForm(screen)) return false;
  return true;
}

function tryPaintRouteFromCache(route, params, screen, seq, routeCtx = null) {
  if (!sessionChecked || redirectingToAuth) return false;
  const refreshEpoch = cacheEpoch;

  if (route === 'watch') {
    if (routeCtx && (routeCtx.requestedDate || routeCtx.autoOpenBacktest)) return false;
    const modeSnap = currentMode;
    const periodSnap = currentPeriod;
    const bootHit = readCache(bootCacheKey(modeSnap));
    if (!bootHit) return false;
    const paramCode = normalizeCodeClient(params.get('code') || params.get('stock') || '');
    const targetCode = paramCode
      || currentCode
      || (bootHit.data.watchlist.length ? bootHit.data.watchlist[0].code : 'sh.688256');
    const reqPoolFast = resolveWatchRefPool(params, targetCode);
    const stockHit = readCache(stockCacheKey(targetCode, periodSnap, modeSnap, reqPoolFast));
    if (!stockHit) return false;

    mountWatchDom(screen, seq, bootHit.data, stockHit.data, routeCtx, null);
    screen.setAttribute('aria-busy', 'false');

    if (!bootHit.fresh || !stockHit.fresh) {
      const codeSnap = stockHit.data.detail.code;
      const prevSig = watchRenderSignature(bootHit.data, stockHit.data, currentUser, routeCtx, null);
      const refreshTask = reqPoolFast
        ? Promise.all([
            !bootHit.fresh ? fetchWatchNetwork(codeSnap, periodSnap, modeSnap, true, false).then(r => r.boot) : Promise.resolve(bootHit.data),
            !stockHit.fresh ? fetchStockWorkspace(codeSnap, periodSnap, modeSnap, reqPoolFast) : Promise.resolve(stockHit.data),
          ]).then(([boot, stockWs]) => ({boot, stockWs}))
        : fetchWatchNetwork(codeSnap, periodSnap, modeSnap, !bootHit.fresh, !stockHit.fresh);
      refreshTask
        .then(({boot, stockWs}) => {
          if (
            canBackgroundRefreshDom(screen, seq, refreshEpoch)
            && currentMode === modeSnap
            && currentPeriod === periodSnap
            && currentCode === stockWs.detail.code
          ) {
            const nextSig = watchRenderSignature(boot, stockWs, currentUser, routeCtx, null);
            if (nextSig !== prevSig) {
              mountWatchDom(screen, seq, boot, stockWs, routeCtx, null);
            }
          }
        })
        .catch(logBackgroundWarning);
    }
    return true;
  }

  if (route === 'screener') {
    const poolSnap = screenerPool;
    const modeSnap = currentMode;
    const ratingSnap = screenerRating;
    const qSnap = screenerQuery;
    const limitSnap = screenerLimit;
    const sortBySnap = screenerSortBy;
    const sortDirSnap = screenerSortDir;
    const fSigSnap = screenerFiltersSig(screenerFilters);
    const fSnap = {...screenerFilters};
    const scHit = readCache(screenerCacheKey(poolSnap, modeSnap, ratingSnap, qSnap, limitSnap, sortBySnap, sortDirSnap, fSnap));
    if (!scHit) return false;

    const refreshRows = mountScreenerDom(screen, seq, scHit.data);
    screen.setAttribute('aria-busy', 'false');

    if (!scHit.fresh && !fSnap.enrich_bars && !fSnap.above_ma20) {
      const prevSig = screenerRenderSignature(scHit.data, currentUser);
      fetchScreenerData(poolSnap, modeSnap, ratingSnap, qSnap, limitSnap, sortBySnap, sortDirSnap, fSnap)
        .then(fresh => {
          if (
            canBackgroundRefreshDom(screen, seq, refreshEpoch)
            && screenerPool === poolSnap
            && currentMode === modeSnap
            && screenerRating === ratingSnap
            && screenerQuery === qSnap
            && screenerLimit === limitSnap
            && screenerSortBy === sortBySnap
            && screenerSortDir === sortDirSnap
            && screenerFiltersSig(screenerFilters) === fSigSnap
          ) {
            const nextSig = screenerRenderSignature(fresh, currentUser);
            if (nextSig !== prevSig) {
              refreshRows(fresh);
            }
          }
        })
        .catch(logBackgroundWarning);
    }
    return true;
  }

  if (route === 'review') {
    const modeSnap = currentMode;
    const dateSnap = (params.get('date') || '').trim();
    const revHit = readCache(reviewCacheKey(modeSnap, dateSnap));
    if (!revHit) return false;

    const orderOrigin = reviewOrderOrigin;
    mountReviewDom(screen, seq, revHit.data, params);
    screen.setAttribute('aria-busy', 'false');

    if (!revHit.fresh) {
      const restored = screen.querySelector('a[data-locate-order]:focus');
      const prevSig = reviewRenderSignature(revHit.data, currentUser);
      fetchReviewData(modeSnap, dateSnap)
        .then(fresh => {
          if (canBackgroundRefreshDom(screen, seq, refreshEpoch) && currentMode === modeSnap) {
            const nextSig = reviewRenderSignature(fresh, currentUser);
            if (nextSig !== prevSig) {
              // 刷新会替换整页节点，用户已移走焦点时不再把页面拉回原单。
              if (restored && document.activeElement === restored) reviewOrderOrigin = orderOrigin;
              mountReviewDom(screen, seq, fresh, params);
            }
          }
        })
        .catch(logBackgroundWarning);
    }
    return true;
  }

  if (route === 'trade') {
    const activeTab = resolveTradeTab(params);
    tradeTab = activeTab;
    if (activeTab === 'quant') {
      const qHit = readCache('quant_overview');
      if (!qHit) return false;
      mountQuantAutoDom(screen, seq, qHit.data, params);
      screen.setAttribute('aria-busy', 'false');
      if (!qHit.fresh || qHit.data.strategies.some(s=>!s.available) || qHit.data.bots.some(b=>b.valuation_degraded)) {
        fetchQuantOverview(true)
          .then(fresh => {
            if (canBackgroundRefreshDom(screen, seq, refreshEpoch) && tradeTab === 'quant') {
              mountQuantAutoDom(screen, seq, fresh, params);
            }
          })
          .catch(logBackgroundWarning);
      }
      return true;
    }
    if (activeTab === 'analytics') {
      const aHit = readCache('trade_analytics');
      if (!aHit) return false;
      mountTradeAnalyticsDom(screen, seq, aHit.data, params);
      screen.setAttribute('aria-busy', 'false');
      if (!aHit.fresh) {
        fetchTradeAnalytics(true)
          .then(fresh => {
            if (canBackgroundRefreshDom(screen, seq, refreshEpoch) && tradeTab === 'analytics') {
              mountTradeAnalyticsDom(screen, seq, fresh, params);
            }
          })
          .catch(logBackgroundWarning);
      }
      return true;
    }
    if (params.has('order_id')) return false;
    const modeSnap = currentMode;
    const accHit = readCache('account');
    if (!accHit) return false;
    const initCode = params.get('code')
      || (accHit.data.positions[0] ? accHit.data.positions[0].code : (currentCode || 'sh.688256'));
    const quoteHit = readCache(stockCacheKey(initCode, 'day', modeSnap));
    if (!quoteHit) return false;

    mountTradeDom(screen, seq, accHit.data, quoteHit.data.detail, params);
    screen.setAttribute('aria-busy', 'false');

    if (!accHit.fresh || !quoteHit.fresh) {
      fetchTradeData(params, modeSnap, !accHit.fresh, !quoteHit.fresh)
        .then(({acc, quoteInfo}) => {
          if (canBackgroundRefreshDom(screen, seq, refreshEpoch) && currentMode === modeSnap && tradeTab === 'manual') {
            mountTradeDom(screen, seq, acc, quoteInfo, params);
          }
        })
        .catch(logBackgroundWarning);
    }
    return true;
  }

  return false;
}

async function renderRoute(showSkeleton = true, navOpts = null) {
  const seq = ++navGeneration;
  clearTimeout(screenerSearchTimer);
  cancelScreenerChunkRender();
  const opts = navOpts || {};
  Guide.stop(false);
  closeActionModals();
  const routeCtx = parseRoute();
  const {route, params} = routeCtx;
  const prevRoute = lastRenderedRoute;
  lastRenderedRoute = route;
  if (reviewOrderOrigin && route !== 'review' && location.hash !== reviewOrderOrigin.hash) reviewOrderOrigin = null;
  const paramCode = params.get('code') ? normalizeCodeClient(params.get('code')) : '';
  if (paramCode) {
    currentCode = paramCode;
  }
  if (routeCtx.resolvedMode && routeCtx.resolvedMode !== currentMode) {
    currentMode = routeCtx.resolvedMode;
    syncModeSwitch();
  }
  if (route === 'screener' && params.get('pool')) {
    const nextPool = params.get('pool');
    selectPool(nextPool);
  }
  const view = Guide.identify(route,params);
  document.title = `${ROUTES[route]} · 观市`;

  for (const link of document.querySelectorAll('[data-route]')) {
    const current = link.dataset.route === Guide.parent(view);
    link.classList.toggle('active', current);
    if (current) link.setAttribute('aria-current','page');
    else link.removeAttribute('aria-current');
  }
  const quickGoBtn = byId('quick-go');
  if (quickGoBtn) {
    quickGoBtn.classList.toggle('active', view === 'brief');
  }

  const screen = byId('screen');
  if (route !== 'watch') {
    screen._watchShell = null;
    cleanupActiveChart();
    screen.classList.remove('watch-switching');
    pendingWatchFocus = null;
    watchRailReturn = null;
  } else {
    const explicitFromUrl = Boolean(paramCode) && (
      Boolean(opts.initialLoad)
      || (Boolean(opts.fromHashChange) && (prevRoute !== 'watch' || paramCode !== lastWatchMountedCode))
    );
    if ((opts.explicitStockSwitch || explicitFromUrl) && !routeCtx.requestedDate && !routeCtx.autoOpenBacktest) {
      const switchSource = opts.source || 'route';
      if (switchSource !== 'rail') watchRailReturn = null;
      pendingWatchFocus = {seq, report:explicitFromUrl && params.get('focus') === 'financials'};
    } else {
      pendingWatchFocus = null;
    }
  }

  const selection = route === 'screener' && params.get('view') === 'selection';
  document.body.dataset.view = selection ? 'selection' : route;
  // 先确定工具栏高度，防止定位后页面又下移。冷启动和依赖凭证内容的教学仍等数据就绪。
  const toolsReady = sessionChecked && ['watch','screener','review'].includes(view);
  if (toolsReady) Guide.paint(view);
  else byId('workspace-tools').replaceChildren();
  if (route !== 'watch' && route !== 'screener') screenerReturn=null;
  if (route !== 'screener') screenerKbActiveCode = '';
  const restoreScan = route==='screener' && !selection && prevRoute==='watch' &&
    screenerReturn?.pool===screenerPool && screenerReturn.mode===currentMode;
  const scanId=opts.scanId || (restoreScan ? screenerReturn.token : null);
  if (!selection && !scanId && !opts.newScan && tryPaintRouteFromCache(route, params, screen, seq, routeCtx)) {
    if (!toolsReady) Guide.paint(view);
    Guide.ready();
    return;
  }

  screen.setAttribute('aria-busy', 'true');
  if (showSkeleton) {
    screen._watchShell = null;
    screen.classList.remove('watch-switching');
    const loadingText = route === 'actions'
      ? '正在读取行动记录…'
      : (route === 'brief'
        ? '正在生成 3 分钟今日简报…'
        : (route === 'watch' && paramCode
          ? `正在切换并加载 ${escapeHtml(paramCode)} 行情与 K 线…`
          : '正在同步实时行情与个人数据…'));
    screen.innerHTML = `<div class="v2-loading" role="status">${loadingText}</div>`;
    if (route === 'watch' && pendingWatchFocus && pendingWatchFocus.seq === seq && isCompactWatchViewport() && typeof window.scrollTo === 'function') {
      window.scrollTo(0, 0);
    }
  } else if (route === 'watch' && screen.querySelector('.stock-banner')) {
    beginWatchSwitchFeedback(
      screen,
      opts.targetCode || paramCode || currentCode,
      opts.targetName || '',
      opts.source || 'rail',
    );
  }

  // 只提示仍在等待的这次导航，不重试可能涉及账户核对的请求。
  const slowHint = ['watch','screener','review'].includes(route) && !selection ? setTimeout(() => {
    if (seq !== navGeneration || redirectingToAuth) return;
    const status = screen.querySelector('#watch-switch-status, .v2-loading');
    if (status) status.append(' 响应较慢，仍在等待。可切换页面，无需重复点击。');
  }, 2500) : null;
  try {
    const sessionTask = ensureSession();

    if (selection) {
      if (!await sessionTask || seq !== navGeneration) return;
      await SelectionLab.open(screen, seq);
    } else if (route === 'brief') {
      if (!await sessionTask || seq !== navGeneration) return;
      await TodayBrief.open(screen, seq, params);
    } else if (route === 'actions') {
      if (!await sessionTask || seq !== navGeneration) return;
      await ActionCenter.open(screen, seq, params);
    } else if (route === 'personal') {
      if (!await sessionTask || seq !== navGeneration) return;
      await PersonalRecords.open(screen, seq);
    } else if (route === 'periodic') {
      if (!await sessionTask || seq !== navGeneration) return;
      if (view === 'simulation') await PeriodicReview.simulation(screen,seq);
      else await PeriodicReview.open(screen, seq);
    } else if (route === 'watch') {
      const modeSnap = currentMode;
      const periodSnap = currentPeriod;
      const [authed, bundle] = await Promise.all([sessionTask, loadWatchData(params)]);
      if (!authed || seq !== navGeneration) return;
      mountWatchDom(screen, seq, bundle.boot, bundle.stockWs, routeCtx, bundle.deepLinkArchive);
      if (bundle.bootStale || bundle.stockStale) {
        const refreshEpoch = cacheEpoch;
        const codeSnap = bundle.stockWs.detail.code;
        const prevSig = watchRenderSignature(bundle.boot, bundle.stockWs, currentUser, routeCtx, bundle.deepLinkArchive);
        fetchWatchNetwork(codeSnap, periodSnap, modeSnap, bundle.bootStale, bundle.stockStale)
          .then(({boot, stockWs}) => {
            if (
              canBackgroundRefreshDom(screen, seq, refreshEpoch)
              && currentMode === modeSnap
              && currentPeriod === periodSnap
              && currentCode === stockWs.detail.code
            ) {
              const nextSig = watchRenderSignature(boot, stockWs, currentUser, routeCtx, bundle.deepLinkArchive);
              if (nextSig !== prevSig) {
                mountWatchDom(screen, seq, boot, stockWs, routeCtx, bundle.deepLinkArchive);
              }
            }
          })
          .catch(logBackgroundWarning);
      }
    } else if (route === 'screener') {
      const newList = () => fetchScreenerData(screenerPool, currentMode, screenerRating, screenerQuery,
        screenerLimit, screenerSortBy, screenerSortDir, screenerFilters);
      const [authed, page] = await Promise.all([sessionTask, scanId ? fetchScanPage(scanId) : newList()]);
      if (!authed || seq !== navGeneration) return;
      // 只重建一次，旧名单的偏移量和已核查进度不能套用到新行情。
      const data = page.scan_expired ? await newList() : page;
      if (seq !== navGeneration) return;
      if (page.scan_expired) showToast('原名单已过期，已按原条件重新获取行情');
      if (!data.scan.pending) writeCache(screenerCacheKey(screenerPool,currentMode,screenerRating,screenerQuery,screenerLimit,screenerSortBy,screenerSortDir,screenerFilters),data);
      mountScreenerDom(screen, seq, data);
    } else if (route === 'review') {
      const reqRevDate = (params.get('date') || '').trim();
      const [authed, rev] = await Promise.all([
        sessionTask,
        fetchReviewData(currentMode, reqRevDate),
      ]);
      if (!authed || seq !== navGeneration) return;
      mountReviewDom(screen, seq, rev, params);
    } else if (route === 'trade') {
      const activeTab = resolveTradeTab(params);
      tradeTab = activeTab;
      if (activeTab === 'quant') {
        const [authed, quantData] = await Promise.all([
          sessionTask,
          fetchQuantOverview(false),
        ]);
        if (!authed || seq !== navGeneration) return;
        mountQuantAutoDom(screen, seq, quantData, params);
      } else if (activeTab === 'analytics') {
        const [authed, anaData] = await Promise.all([
          sessionTask,
          fetchTradeAnalytics(false),
        ]);
        if (!authed || seq !== navGeneration) return;
        mountTradeAnalyticsDom(screen, seq, anaData, params);
      } else {
        const [authed, tradeBundle] = await Promise.all([
          sessionTask,
          fetchTradeData(params, currentMode),
        ]);
        if (!authed || seq !== navGeneration) return;
        const orderFocus = await loadTradeOrderFocus(params, tradeBundle.acc.orders);
        if (seq !== navGeneration || redirectingToAuth) return;
        mountTradeDom(screen, seq, tradeBundle.acc, tradeBundle.quoteInfo, params, orderFocus);
      }
    } else {
      const llmTask = api('/api/llm-config');
      let alertLoadErr = null;
      const alertsTask = sessionTask.then(ok => (ok ? api('/api/v2/alerts/settings').catch(err => {
        alertLoadErr = displayError(err);
        return null;
      }) : null));
      const adminTask = sessionTask.then(ok => (ok && currentUser && currentUser.role === 'admin' ? api('/api/auth/admin') : null));
      const [authed, llmData, adminData, alertData] = await Promise.all([sessionTask, llmTask, adminTask, alertsTask]);
      if (!authed || seq !== navGeneration) return;
      mountSettingsDom(screen, seq, llmData, adminData, alertData, alertLoadErr);
      if (params.get('view') === 'alerts') byId('alert-settings-card')?.scrollIntoView({block:'start'});
    }
  } catch (err) {
    if (seq === navGeneration && !redirectingToAuth) {
      screen._watchShell = null;
      screen.classList.remove('watch-switching');
      pendingWatchFocus = null;
      screen.innerHTML = `
        <section class="v2-card side-card" style="max-width:560px;margin:32px auto;text-align:center">
          <h2>行情或服务暂时未能响应</h2>
          <p style="color:var(--text-sub)">${escapeHtml(displayError(err))}</p>
          <button type="button" class="v2-btn primary" id="retry-route-btn">立即重试</button>
        </section>
      `;
      const rb = byId('retry-route-btn');
      if (rb) rb.onclick = () => renderRoute(true,{newScan:true});
      if (route === 'screener' && !selection) {
        const home=document.createElement('button');
        home.className='v2-btn';
        home.textContent='返回沪深 300';
        home.onclick=()=>{selectPool('hs300');navigateTo('screener',{pool:'hs300'})};
        rb.after(home);
      }
    }
  } finally {
    clearTimeout(slowHint);
    if (seq === navGeneration && !redirectingToAuth) {
      screen.setAttribute('aria-busy', 'false');
      if (!toolsReady) Guide.paint(route === 'periodic' && byId('sim-summary') ? 'simulation' : view);
      Guide.ready();
    }
  }
}

/* 初始化绑定 */
initThemeToggle();
initGuideModal();
Onboarding.init();
Guide.init();
initActionModals();
initModeSwitch();
initQuickNavigation();
initCurveInteraction();
initGlobalSearch();
initHoverPrefetch();

const logoutBtn = byId('logout-btn');
if (logoutBtn) {
  logoutBtn.onclick = async () => {
    logoutBtn.disabled = true;
    try {
      await api('/api/auth/logout', 'POST', {});
    } catch (_) {
    } finally {
      // 无论登出请求是否遇到网络抖动，都必须清空客户端全部私密缓存、对话线程与 DOM 快照。
      resetClientSessionState();
      location.replace('/auth.html');
    }
  };
}

// 拦截浏览器 bfcache 往返缓存快照，防止退出登录后按后退按钮恢复私密页面。
window.addEventListener('pageshow', ev => {
  if (ev.persisted) {
    resetClientSessionState();
    location.reload();
  }
});

// 多标签页切换账号检测：重新回到前台时轻量校验会话用户是否一致，防止跨账号状态混染。
let lastSessionRecheckAt = 0;
function recheckSession() {
  if (document.hidden || redirectingToAuth || !sessionChecked || location.protocol === 'file:') return;
  ActionCenter.clearCache();
  const now = Date.now();
  if (now - lastSessionRecheckAt < (researchAssets.size ? 250 : 5000)) return;
  lastSessionRecheckAt = now;
  const prevUid = currentUser ? currentUser.id : null;
  fetch('/api/auth/session', {cache: 'no-store'})
    .then(res => (res.ok && (res.headers.get('content-type') || '').includes('application/json') ? res.json() : null))
    .then(session => {
      if (!session || redirectingToAuth) return;
      if (session.auth_required && !session.authenticated) {
        resetClientSessionState();
        redirectToAuth();
        return;
      }
      const nextUid = session.authenticated && session.user ? session.user.id : null;
      if (prevUid !== nextUid) {
        resetClientSessionState();
        location.reload();
      } else if (session.csrf_token) {
        csrfToken = session.csrf_token;
      }
    })
    .catch(() => {
      if (typeof HithinkView !== 'undefined') HithinkView.invalidateCache();
    });
}
document.addEventListener('visibilitychange', recheckSession);
window.addEventListener('focus', () => {
  if (researchAssets.size) recheckSession();
});

document.querySelector('.skip')?.addEventListener('click', ev => {
  ev.preventDefault();
  byId('content')?.focus();
});

window.addEventListener('hashchange', () => {
  closeGuideModal();
  renderRoute(true, {fromHashChange: true});
});
renderRoute(true, {initialLoad: true});
