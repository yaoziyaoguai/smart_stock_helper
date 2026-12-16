/* 手动模拟盘行业集中度试算与关注公告变化（纯只读、内存态、零请求、安全 DOM）。 */
'use strict';

const HithinkPortfolio = (() => {
  const OFFICIAL_URL_RE = /^https?:\/\/news\.10jqka\.com\.cn\/field\/sn\/\d{8}\/\d+\.shtml$/, ETF_RE = /^(?:sh\.(?:51|56|58)|sz\.(?:15|16))\d{4}$/, CTRL_RE = /[\u0000-\u001f\u007f]/g, MAX_ADDITIONS = 30;
  const clean = (v, max = 160) => (typeof v === 'string' ? v.replace(CTRL_RE, ' ').trim().slice(0, max) : '');
  const normCode = raw => {
    const s = typeof raw === 'string' ? raw.trim().toLowerCase() : '', m = /^(sh|sz|bj)\.(\d{6})$/.exec(s) || /^(\d{6})\.(sh|sz|bj)$/.exec(s);
    return m ? (m[1].length === 2 ? `${m[1]}.${m[2]}` : `${m[2]}.${m[1]}`) : null;
  };
  const isEtfCode = c => typeof c === 'string' && ETF_RE.test(c), isOfficialNoticeUrl = u => typeof u === 'string' && OFFICIAL_URL_RE.test(u);
  const isIsoDate = s => {
    const m = typeof s === 'string' && /^(\d{4})-(\d{2})-(\d{2})$/.exec(s), d = m && new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
    return Boolean(d && d.getUTCFullYear() === +m[1] && d.getUTCMonth() === +m[2] - 1 && d.getUTCDate() === +m[3]);
  };
  const isTimestamp = s => {
    const m = typeof s === 'string' && /^(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(s);
    return Boolean(m && isIsoDate(m[1]) && +m[2] <= 23 && +m[3] <= 59 && +m[4] <= 59);
  };
  const yuanToFen = v => (typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= 1e13 ? Math.round(v * 100) : null);
  const fmtFen = f => (Number.isSafeInteger(f) ? `${f < 0 ? '-' : ''}¥${Math.floor(Math.abs(f) / 100).toLocaleString('zh-CN')}.${String(Math.abs(f) % 100).padStart(2, '0')}` : '—');
  const fmtShare = (p, t) => (Number.isSafeInteger(p) && Number.isSafeInteger(t) && t > 0 ? `${((p * 100) / t).toFixed(1)}%` : '—');
  const el = (doc, tag, cls, text, attrs) => {
    const n = doc.createElement(tag);
    if (cls) n.className = cls; if (text != null) n.textContent = String(text);
    if (attrs) for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
    return n;
  };
  const reportRow = (r, c) => (r?.byCode instanceof Map ? r.byCode.get(c) || null : null);
  const reportIndustry = (r, c) => {
    const ind = reportRow(r, c)?.industry, ic = clean(ind?.code, 64), name = clean(ind?.name, 80);
    return ic && name ? {code: ic, name} : null;
  };

  function normalizeCandidates(items, report, heldSet) {
    const out = [], seen = new Set();
    for (const r of Array.isArray(items) ? items : []) {
      const code = normCode(r?.code);
      if (!code || seen.has(code)) continue;
      seen.add(code);
      const min = r.minimum_fen, fee = r.fee_fen, etf = isEtfCode(code);
      const valid = Number.isSafeInteger(min) && min > 0 && Number.isSafeInteger(fee) && fee >= 0 && fee < min;
      out.push({
        code, name: clean(r.name, 60) || clean(reportRow(report, code)?.name, 60) || code,
        valid, etf, held: heldSet.has(code), industry: etf ? null : reportIndustry(report, code),
        minimumFen: valid ? min : null, feeFen: valid ? fee : null, grossFen: valid ? min - fee : null,
      });
    }
    return out;
  }

  function analyzePortfolio({report = null, items = [], account = null, selectedCodes = []} = {}) {
    const okAcc = Boolean(account && typeof account === 'object' && account.summary && Array.isArray(account.positions));
    const totalAssetsFen = okAcc ? yuanToFen(account.summary.total_assets) : null;
    const availableCashFen = okAcc ? yuanToFen(account.summary.available_cash) : null;
    if (!okAcc || totalAssetsFen === null || availableCashFen === null) {
      return {accountState: 'unavailable', candidates: normalizeCandidates(items, report, new Set()), selectedCodes: [], buckets: [], verifiable: false,
        reasons: ['未读取到手动模拟盘账户，无法核验持仓与集中度（不按空仓处理）。']};
    }

    const holdings = new Map();
    let valuationUnverifiable = Boolean(account.summary.valuation_degraded), staleCount = 0, unknownAmountCount = 0, knownHoldingsFen = 0;
    account.positions.forEach((p, idx) => {
      const code = normCode(p?.code), qty = typeof p?.quantity === 'number' && Number.isFinite(p.quantity) ? p.quantity : null;
      if (qty === 0 && (p?.market_value === 0 || p?.market_value == null)) return;
      const key = code || `raw:${idx}`, mvFen = yuanToFen(p?.market_value), st = clean(p?.valuation_status, 24);
      const unknownAmt = !code || mvFen === null || st === 'unpriced' || (mvFen === 0 && st !== 'live') || qty === null || qty <= 0;
      if (!['live','book','matched'].includes(st) || unknownAmt) valuationUnverifiable = true;
      if (st === 'stale') staleCount += 1;
      if (unknownAmt) unknownAmountCount += 1; else knownHoldingsFen += mvFen;
      const etf = Boolean(code && isEtfCode(code)), prev = holdings.get(key);
      if (prev) {
        prev.beforeFen = (prev.unknownAmt || unknownAmt) ? null : prev.beforeFen + mvFen;
        prev.unknownAmt ||= unknownAmt; prev.stale ||= st === 'stale';
      } else holdings.set(key, {
        code: key, name: clean(p?.name, 60) || clean(reportRow(report, code)?.name, 60) || code || '未识别持仓',
        etf, industry: !code || etf ? null : reportIndustry(report, code),
        beforeFen: unknownAmt ? null : mvFen, addedFen: 0, unknownAmt, stale: st === 'stale', merged: false,
      });
    });

    const assetMismatch = availableCashFen > totalAssetsFen || knownHoldingsFen > totalAssetsFen + 1 || availableCashFen + knownHoldingsFen > totalAssetsFen + 1;
    if (assetMismatch) valuationUnverifiable = true;

    const candidates = normalizeCandidates(items, report, new Set(holdings.keys()));
    const selSet = new Set(Array.isArray(selectedCodes) ? selectedCodes.map(normCode).filter(Boolean) : []);
    let selectedCashNeedFen = 0, selectedFeeFen = 0, addedGrossFen = 0;
    const activeSel = [];
    for (const c of candidates) {
      if (!selSet.has(c.code) || !c.valid) continue;
      activeSel.push(c.code); selectedCashNeedFen += c.minimumFen; selectedFeeFen += c.feeFen; addedGrossFen += c.grossFen;
      const cur = holdings.get(c.code);
      if (cur) { cur.addedFen += c.grossFen; cur.merged = true; }
      else holdings.set(c.code, {code: c.code, name: c.name, etf: c.etf, industry: c.industry, beforeFen: 0, addedFen: c.grossFen, unknownAmt: false, stale: false, merged: false});
    }

    const indMap = new Map(), mkB = (kind, key, label, amt = 0) => ({kind, key, label, beforeFen: amt, addedFen: 0, afterFen: amt, items: []});
    const etfB = mkB('etf', 'etf', '场内 ETF（单列，不归入个股行业）');
    const unkIndB = mkB('unknown-industry', 'unknown-industry', '未知行业（不猜行业）');
    const unkAmtB = mkB('unknown-amount', 'unknown-amount', '未知金额（估值缺失，单列）', null);
    for (const h of holdings.values()) {
      if (h.unknownAmt) { unkAmtB.items.push(h); continue; }
      const t = h.etf ? etfB : (h.industry ? (indMap.get(h.industry.code) || indMap.set(h.industry.code, mkB('industry', h.industry.code, h.industry.name)).get(h.industry.code)) : unkIndB);
      t.beforeFen += h.beforeFen; t.addedFen += h.addedFen; t.afterFen += h.beforeFen + h.addedFen; t.items.push(h);
    }

    const buckets = Array.from(indMap.values()).sort((a, b) => b.afterFen - a.afterFen || b.beforeFen - a.beforeFen || a.label.localeCompare(b.label, 'zh-CN'));
    for (const b of [unkIndB, etfB, unkAmtB]) if (b.items.length) buckets.push(b);

    const postTotalAssetsFen = totalAssetsFen - selectedFeeFen, remainingCashFen = availableCashFen - selectedCashNeedFen;
    const overCash = activeSel.length > 0 && selectedCashNeedFen > availableCashFen;
    const coverageUnverifiable = unkIndB.items.length > 0, denomInvalid = totalAssetsFen <= 0 || postTotalAssetsFen <= 0;
    const reasons = [];
    if (valuationUnverifiable) {
      const d = [staleCount && `${staleCount} 只旧估值`, unknownAmountCount && `${unknownAmountCount} 只缺金额/未定标`, assetMismatch && '总资产与明细口径不一致'].filter(Boolean).join('、');
      reasons.push(`持仓估值降级或口径异常${d ? `（${d}）` : ''}，集中度暂不可核验。`);
    }
    if (coverageUnverifiable) reasons.push(`有 ${unkIndB.items.length} 只 A 股行业未知（不猜行业），真实行业集中度可能更高，暂不可完整核验。`);
    if (denomInvalid) reasons.push('账户试算总资产不大于 0，无法计算占比。');

    return {
      accountState: 'ready', emptyHoldings: account.positions.length === 0, totalAssetsFen, availableCashFen,
      selectedCashNeedFen, selectedFeeFen, addedGrossFen, postTotalAssetsFen, remainingCashFen,
      shortfallFen: overCash ? selectedCashNeedFen - availableCashFen : 0,
      cashStatus: activeSel.length === 0 ? 'idle' : (overCash ? 'insufficient' : 'enough'),
      candidates, selectedCodes: activeSel, buckets, valuationUnverifiable, coverageUnverifiable,
      canShowShare: !valuationUnverifiable && !denomInvalid, verifiable: !valuationUnverifiable && !coverageUnverifiable && !denomInvalid, reasons,
    };
  }

  function analyzeNotices({account = null, watchlist = null, notices = null, day = ''} = {}) {
    const hasAcc = Boolean(account && Array.isArray(account.positions)), hasWatch = Array.isArray(watchlist);
    if (!hasAcc && !hasWatch) return {state: 'no-focus-source', focusCount: 0, entries: [], uncovered: []};
    const focus = new Map();
    const addFocus = (code, name, tag) => {
      const c = normCode(code);
      if (!c) return;
      const cur = focus.get(c);
      if (cur) { if (cur.name === c && name) cur.name = clean(name, 60) || c; cur.tags.add(tag); }
      else focus.set(c, {code: c, name: clean(name, 60) || c, tags: new Set([tag])});
    };
    if (hasAcc) for (const p of account.positions) if (p?.quantity !== 0) addFocus(p?.code, p?.name, '持仓');
    if (hasWatch) for (const w of watchlist) addFocus(w?.code, w?.name, '自选');

    const partialSource = !hasAcc ? '持仓未读取，仅按自选匹配' : (!hasWatch ? '自选未读取，仅按持仓匹配' : '');
    if (!focus.size) return {state: 'empty-focus', partialSource, focusCount: 0, entries: [], uncovered: []};
    if (!Array.isArray(notices)) return {state: 'unavailable', partialSource, focusCount: focus.size, entries: [], uncovered: Array.from(focus.values())};

    const snaps = new Map();
    for (const r of notices) {
      const code = normCode(r?.code);
      if (!code || !focus.has(code)) continue;
      const status = r.status === 'ok' || r.status === 'baseline' || r.status === 'failed' ? r.status : 'failed';
      const checkedAt = isTimestamp(r.checked_at) ? r.checked_at : '', additions = [];
      if (status === 'ok' && Array.isArray(r.additions)) {
        for (const a of r.additions.slice(0, MAX_ADDITIONS)) {
          const title = clean(a?.title, 200);
          if (title) additions.push({date: isIsoDate(a?.date) ? a.date : '日期未知', title, url: isOfficialNoticeUrl(a?.url) ? a.url : null});
        }
      }
      const prev = snaps.get(code);
      if (!prev || checkedAt > prev.checkedAt || (checkedAt === prev.checkedAt && status === 'failed')) snaps.set(code, {code, status, checkedAt, additions});
    }

    const entries = [], uncovered = [], dateSet = new Set();
    let additionCount = 0, changedStocks = 0, baselineCount = 0, failedCount = 0, okCount = 0;
    for (const f of focus.values()) {
      const s = snaps.get(f.code);
      if (!s) { uncovered.push(f); continue; }
      if (s.checkedAt) dateSet.add(s.checkedAt.slice(0, 10));
      if (s.status === 'baseline') baselineCount += 1;
      else if (s.status === 'failed') failedCount += 1;
      else { okCount += 1; if (s.additions.length) { changedStocks += 1; additionCount += s.additions.length; } }
      entries.push({...s, name: f.name, tags: Array.from(f.tags)});
    }
    const rank = e => (e.status === 'ok' && e.additions.length ? 0 : e.status === 'failed' ? 1 : e.status === 'baseline' ? 2 : 3);
    entries.sort((a, b) => rank(a) - rank(b) || a.code.localeCompare(b.code));
    const dates = Array.from(dateSet).sort(), refDay = isIsoDate(day) ? day : '';
    return {
      state: 'ready', partialSource, day: refDay, staleSnapshot: Boolean(refDay && dates.some(d => d !== refDay)),
      focusCount: focus.size, coveredCount: entries.length, uncoveredCount: uncovered.length,
      additionCount, changedStocks, baselineCount, failedCount, okCount, dates, entries, uncovered,
    };
  }

  function renderNoticeSection(mk, parent, n) {
    const sec = parent.appendChild(mk('section', 'hp-sec', null, {'data-hp-section': 'notices', 'data-hp-notice-state': n.state}));
    sec.appendChild(mk('h4', 'hp-title', '公告变化 · 自选或持仓'));
    if (n.partialSource) sec.appendChild(mk('p', 'hp-hint', n.partialSource));
    if (n.state !== 'ready') {
      const m = {'no-focus-source': '暂未读取自选与持仓，无法匹配关注标的公告。', 'empty-focus': '当前自选与持仓均为空，暂无关注标的。',
        unavailable: `暂未读取到本机公告快照（待核对关注标的 ${n.focusCount} 只，不按零变化处理）。`}[n.state];
      return void sec.appendChild(mk('p', 'hp-note', m));
    }
    const sumP = mk('p', 'hp-notice-sum', null, {'data-hp-notice-summary': ''});
    sumP.append(
      mk('span', 'hp-pill', n.okCount ? `已核对 ${n.okCount} 只 · 新增 ${n.additionCount} 条` : '暂时还不能判断公告变化', {'data-hp-notice-additions': n.additionCount}),
      mk('span', 'hp-pill', `首次记录 ${n.baselineCount} 只`, {'data-hp-notice-baseline': n.baselineCount}),
      mk('span', n.failedCount ? 'hp-pill is-warn' : 'hp-pill', n.failedCount ? `失败 ${n.failedCount} 只（变化未知）` : '失败 0 只', {'data-hp-notice-failed': n.failedCount}),
      mk('span', n.uncoveredCount ? 'hp-pill is-warn' : 'hp-pill', `未覆盖 ${n.uncoveredCount} 只`, {'data-hp-notice-uncovered': n.uncoveredCount}));
    const dateTxt = n.dates.length ? `${n.dates.join(' / ')}${n.staleSnapshot ? `（与候选日 ${n.day} 不同）` : ''}` : '无有效日期';
    const det = mk('details', 'hp-ndetails', null, {'data-hp-notice-list': ''}), ul = mk('ul', 'hp-nlist');
    for (const e of n.entries) {
      const li = mk('li', 'hp-nitem', null, {'data-hp-notice-code': e.code, 'data-hp-notice-status': e.status});
      const stTxt = e.status === 'failed' ? '查询失败（不等于无新公告）' : (e.status === 'baseline' ? '首次记录，下次起对比变化'
        : (e.additions.length ? `新增 ${e.additions.length} 条` : '最新两条内暂未见新增'));
      li.appendChild(mk('div', 'hp-nhead', `${e.name}（${e.tags.join('/')}）· ${stTxt}${e.checkedAt ? ` · ${e.checkedAt}` : ''}`));
      for (const a of e.additions) {
        const line = mk('div', 'hp-nadd');
        line.append(mk('span', 'hp-ndate', a.date), a.url
          ? mk('a', 'hp-nlink', a.title, {href: a.url, target: '_blank', rel: 'noopener noreferrer', 'data-hp-notice-link': ''}) : mk('span', '', a.title));
        li.appendChild(line);
      }
      ul.appendChild(li);
    }
    for (const u of n.uncovered) ul.appendChild(mk('li', 'hp-nitem is-uncovered', null, {'data-hp-notice-code': u.code, 'data-hp-notice-status': 'uncovered'}))
      .appendChild(mk('div', 'hp-nhead', `${u.name}（${Array.from(u.tags).join('/')}）· 本机快照未覆盖`));
    det.append(mk('summary', '', `展开关注公告明细（覆盖 ${n.coveredCount}/${n.focusCount} 只）`), ul);
    sec.append(sumP, mk('p', 'hp-hint', `范围：仅比对每只最新两条公告 · 快照日期：${dateTxt}`, {'data-hp-notice-scope': 'latest-2', 'data-hp-notice-dates': n.dates.join(',')}), det);
  }

  function render(host, ctx = {}) {
    if (!host) return null;
    const doc = host.ownerDocument || document, mk = (tag, cls, text, attrs) => el(doc, tag, cls, text, attrs);
    const {report = null, items = [], account = null, watchlist = null, notices = null, day = ''} = ctx || {};
    const selected = new Set(), nData = analyzeNotices({account, watchlist, notices, day});
    const initPort = analyzePortfolio({report, items, account, selectedCodes: []});

    host.replaceChildren();
    const panel = mk('details', 'hp-panel', null, {'data-hp-panel': ''}), summary = mk('summary', 'hp-summary', null, {'data-hp-summary': ''});
    const body = mk('div', 'hp-body'), portSec = mk('section', 'hp-sec', null, {'data-hp-section': 'portfolio'});
    const calcOut = mk('div', 'hp-calc', null, {'data-hp-calc-out': ''});
    function renderCalc() {
      const p = analyzePortfolio({report, items, account, selectedCodes: Array.from(selected)});
      const pTag = p.accountState === 'unavailable' ? '账户未读取' : (!p.verifiable ? '集中度不可核验'
        : (p.buckets[0]?.kind === 'industry' ? `最大行业 ${p.buckets[0].label} ${fmtShare(p.buckets[0].afterFen, p.postTotalAssetsFen)}`
          : (p.emptyHoldings && !p.selectedCodes.length ? '当前空仓' : '已试算')));
      const nTag = nData.state === 'no-focus-source' ? '缺自选/持仓' : (nData.state === 'empty-focus' ? '无关注标的' : (nData.state !== 'ready' ? '公告未读取'
        : ([nData.additionCount && `新公告 ${nData.additionCount} 条`, nData.failedCount && `失败 ${nData.failedCount}`,
          nData.baselineCount && `首次记录 ${nData.baselineCount}`, nData.uncoveredCount && `未覆盖 ${nData.uncoveredCount}`].filter(Boolean).join(' · ')
          || `关注 ${nData.coveredCount} 只暂未见新增`)));
      summary.replaceChildren(mk('strong', '', ctx.shared ? '我的模拟持仓集中度试算' : '持仓集中度试算与关注公告'),
        mk('span', 'hp-pill', p.cashStatus === 'insufficient' ? `${pTag} · 超现金` : pTag));
      if (!ctx.shared) summary.appendChild(mk('span', 'hp-pill', nTag));

      calcOut.replaceChildren();
      calcOut.setAttribute('data-hp-account-state', p.accountState);
      if (p.accountState === 'unavailable') return void calcOut.appendChild(mk('p', 'hp-note', p.reasons[0], {'data-hp-unverifiable': 'account'}));
      const kv = mk('div', 'hp-kv-row', null, {'data-hp-account-summary': ''});
      kv.append(mk('span', '', `总资产 ${fmtFen(p.totalAssetsFen)}`), mk('span', '', `可用现金 ${fmtFen(p.availableCashFen)}`));
      if (p.selectedCodes.length) kv.append(mk('span', '', `勾选买一手共需 ${fmtFen(p.selectedCashNeedFen)}（含买费 ${fmtFen(p.selectedFeeFen)}）`), mk('span', '', `试算总资产 ${fmtFen(p.postTotalAssetsFen)}`));
      else if (p.emptyHoldings) kv.appendChild(mk('span', '', '当前无持仓'));
      calcOut.appendChild(kv);

      if (p.selectedCodes.length) {
        const txt = p.cashStatus === 'insufficient' ? `超出现有可用现金 ${fmtFen(p.shortfallFen)}，当前不可执行（仅作集中度试算，不下单）。`
          : `预计剩余可用现金 ${fmtFen(p.remainingCashFen)}（按收盘价与买费试算，不下单）。`;
        calcOut.appendChild(mk('p', p.cashStatus === 'insufficient' ? 'hp-alert' : 'hp-hint', txt, {'data-hp-cash-status': p.cashStatus}));
      }
      if (!p.verifiable) calcOut.appendChild(mk('p', 'hp-note', p.reasons.join(' '), {'data-hp-unverifiable': p.valuationUnverifiable ? 'valuation' : 'coverage'}));

    const list = mk('div', 'hp-buckets', null, {'data-hp-buckets': ''});
      if (!p.buckets.length) list.appendChild(mk('p', 'hp-hint', '暂无持仓或已勾候选；勾选上方候选可试算买一手后的行业占比。'));
      else for (const b of p.buckets) {
        const row = mk('div', 'hp-bucket', null, b.kind === 'industry' ? {'data-hp-bucket': b.kind, 'data-hp-industry-code': b.key} : {'data-hp-bucket': b.kind});
        const left = mk('div', 'hp-b-main'), right = mk('div', 'hp-b-val');
        left.append(mk('strong', '', `${b.label} · ${b.items.length} 只`), mk('small', '', b.items.map(x => `${x.name}${x.merged ? '(加仓合并)' : ''}${x.stale ? '(旧估值)' : ''}`).join('、')));
        if (b.kind === 'unknown-amount') right.append(mk('strong', '', '金额 —'), mk('small', '', '占比 —'));
        else right.append(mk('strong', '', b.addedFen > 0 ? `${fmtFen(b.beforeFen)} → ${fmtFen(b.afterFen)}` : fmtFen(b.beforeFen)),
          mk('small', '', p.canShowShare ? (b.addedFen > 0 || p.selectedFeeFen > 0 ? `${fmtShare(b.beforeFen, p.totalAssetsFen)} → ${fmtShare(b.afterFen, p.postTotalAssetsFen)}` : fmtShare(b.beforeFen, p.totalAssetsFen)) : '占比 —（不可核验）'));
        row.append(left, right); list.appendChild(row);
      }
      calcOut.appendChild(list);
    }

    portSec.appendChild(mk('h4', 'hp-title', '手动模拟盘 · 行业市值与买一手集中度试算'));
    if (ctx.valuationNote) portSec.appendChild(mk('p','hp-hint',ctx.valuationNote));
    if (initPort.accountState === 'ready' && initPort.candidates.length) {
      const candBox = mk('div', 'hp-cands', null, {'data-hp-candidates': ''}), grid = mk('div', 'hp-cand-grid');
      candBox.appendChild(mk('p', 'hp-hint', '默认不勾选；勾选候选按买 1 手含买费即时试算，同股与现有持仓合并。'));
      for (const c of initPort.candidates) {
        const lbl = mk('label', 'hp-cand', null, {'data-hp-candidate': c.code}), cb = mk('input', '', null, {type: 'checkbox', 'data-hp-toggle': c.code});
        cb.checked = false; cb.disabled = !c.valid;
        cb.onchange = () => { cb.checked ? selected.add(c.code) : selected.delete(c.code); renderCalc(); };
        lbl.append(cb, mk('span', 'hp-cand-txt', `${c.name} · ${c.etf ? '场内ETF' : (c.industry ? c.industry.name : '行业未知')} · ${c.valid ? `含费 ${fmtFen(c.minimumFen)}（买费 ${fmtFen(c.feeFen)}）` : '金额缺失'}${c.held ? ' · 已持仓' : ''}`));
        grid.appendChild(lbl);
      }
      candBox.appendChild(grid); portSec.appendChild(candBox);
    }
    portSec.appendChild(calcOut); renderCalc();
    body.appendChild(portSec);
    if (!ctx.shared) renderNoticeSection(mk, body, nData);
    panel.append(summary, body); host.appendChild(panel);
    return {panel, portfolio: initPort, notices: nData};
  }

  return {render, analyzePortfolio, analyzeNotices, normCode, isEtfCode, isOfficialNoticeUrl, yuanToFen, fmtFen};
})();

if (typeof module === 'object' && module.exports) module.exports = HithinkPortfolio;
