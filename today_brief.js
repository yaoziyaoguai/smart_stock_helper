'use strict';

/* 3 分钟今日简报与全站本金风险仓位试算：纯前端零额外请求重算整手股数与含费止损预算。 */
const TodayBrief = (() => {
  const DEFAULT_CAPITAL = 500000;
  const DEFAULT_RISK_PCT = 0.015;
  const CAPITAL_PRESETS = [200000, 500000, 1000000];
  const RISK_PRESETS = [0.01, 0.015, 0.02];

  function esc(val) {
    if (typeof escapeHtml === 'function') return escapeHtml(val);
    return String(val ?? '').replace(/[&<>"']/g, ch => (
      {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]
    ));
  }

  function normCode(raw) {
    if (typeof normalizeCodeClient === 'function') return normalizeCodeClient(raw);
    const s = String(raw || '').trim().toLowerCase();
    if (/^(sh|sz|bj)\.\d{6}$/.test(s)) return s;
    if (/^\d{6}$/.test(s)) {
      if (s.startsWith('6') || s.startsWith('5')) return 'sh.' + s;
      if (s.startsWith('0') || s.startsWith('3') || s.startsWith('1')) return 'sz.' + s;
      if (s.startsWith('4') || s.startsWith('8') || s.startsWith('9')) return 'bj.' + s;
    }
    return s;
  }

  function isStar(code) {
    const c = normCode(code);
    return c.startsWith('sh.688') || c.startsWith('sh.689');
  }

  function isBse(code) {
    const c = normCode(code);
    return c.startsWith('bj.');
  }

  function isEtf(code) {
    const c = normCode(code);
    return c.startsWith('sh.51') || c.startsWith('sh.56') || c.startsWith('sh.58')
      || c.startsWith('sz.15') || c.startsWith('sz.16');
  }

  function calcFee(code, side, amount) {
    if (typeof calcTradeFeeClient === 'function') {
      return calcTradeFeeClient(code, side, amount);
    }
    const amt = Number(amount || 0);
    if (!Number.isFinite(amt) || amt <= 0) return 0;
    const canon = normCode(code);
    const fen = Math.round(amt * 100);
    let fee = Math.max(500, Math.round(fen / 4000));
    if (!isEtf(canon)) {
      fee += Math.round(fen / 100000);
      if (side === 'sell') fee += Math.round(fen / 2000);
    }
    return (side === 'sell' ? Math.min(fee, fen) : fee) / 100;
  }

  function storageKey() {
    const uid = (typeof currentUser !== 'undefined' && currentUser && currentUser.id != null)
      ? String(currentUser.id)
      : 'local';
    return 'guanshi_ref_capital:' + uid;
  }

  const RefCapital = {
    presets: CAPITAL_PRESETS,
    riskPresets: RISK_PRESETS,
    get() {
      let capital = DEFAULT_CAPITAL;
      let riskPct = DEFAULT_RISK_PCT;
      try {
        if (typeof localStorage !== 'undefined') {
          const raw = localStorage.getItem(storageKey());
          if (raw) {
            const parsed = JSON.parse(raw);
            if (typeof parsed === 'number' && Number.isFinite(parsed) && parsed >= 10000 && parsed <= 100000000) {
              capital = Math.round(parsed);
            } else if (parsed && typeof parsed === 'object') {
              const c = Number(parsed.capital);
              const r = Number(parsed.riskPct);
              if (Number.isFinite(c) && c >= 10000 && c <= 100000000) capital = Math.round(c);
              if (Number.isFinite(r) && r >= 0.005 && r <= 0.1) riskPct = r;
            }
          }
        }
      } catch (_) {}
      return {capital, riskPct};
    },
    set(next) {
      const prev = this.get();
      const rawC = next && next.capital != null ? Number(next.capital) : prev.capital;
      const rawR = next && next.riskPct != null ? Number(next.riskPct) : prev.riskPct;
      const capital = (Number.isFinite(rawC) && rawC >= 10000 && rawC <= 100000000)
        ? Math.round(rawC)
        : prev.capital;
      const riskPct = (Number.isFinite(rawR) && rawR >= 0.005 && rawR <= 0.1)
        ? rawR
        : prev.riskPct;
      try {
        if (typeof localStorage !== 'undefined') {
          localStorage.setItem(storageKey(), JSON.stringify({capital, riskPct}));
        }
      } catch (_) {}
      return {capital, riskPct};
    },
  };

  function fmtWan(yuan) {
    const n = Number(yuan || 0);
    if (!Number.isFinite(n)) return '—';
    if (n >= 10000) {
      const w = n / 10000;
      return (Math.abs(w - Math.round(w)) < 1e-6 ? String(Math.round(w)) : w.toFixed(1)) + '万';
    }
    return Math.round(n).toLocaleString('zh-CN') + '元';
  }

  function fmtMoneyLocal(val) {
    if (typeof fmtMoney === 'function') return fmtMoney(val);
    const n = Number(val);
    if (!Number.isFinite(n)) return '—';
    return '¥' + n.toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  }

  function fmtNumLocal(val, digits = 2) {
    if (typeof fmtNum === 'function') return fmtNum(val, digits);
    const n = Number(val);
    if (!Number.isFinite(n)) return '—';
    return n.toFixed(digits);
  }

  function fmtPctLocal(val, digits = 2) {
    if (typeof fmtPct === 'function') return fmtPct(val, digits);
    const n = Number(val);
    if (!Number.isFinite(n)) return '—';
    return (n > 0 ? '+' : '') + n.toFixed(digits) + '%';
  }

  function signCls(val) {
    if (typeof signClass === 'function') return signClass(val);
    const n = Number(val);
    if (!Number.isFinite(n) || n === 0) return 'flat';
    return n > 0 ? 'up' : 'down';
  }

  function sizePosition({capital, riskPct = DEFAULT_RISK_PCT, posCapPct = 75, code, price, stopLoss}) {
    const cap = Number(capital);
    const px = Number(price);
    const rPct = Number.isFinite(Number(riskPct)) && Number(riskPct) > 0 ? Number(riskPct) : DEFAULT_RISK_PCT;
    const capPctNum = Number.isFinite(Number(posCapPct)) && Number(posCapPct) > 0 ? Number(posCapPct) : 75;
    const canon = normCode(code);
    const minLot = isStar(canon) ? 200 : 100;
    const step = (isStar(canon) || isBse(canon)) ? 1 : 100;

    if (!Number.isFinite(cap) || cap <= 0 || !Number.isFinite(px) || px <= 0) {
      return {
        qty: 0,
        amount: 0,
        weightPct: 0,
        maxLossYuan: 0,
        maxLossPct: 0,
        stopLoss: null,
        minLot,
        minLotCost: 0,
        affordable: false,
        summaryText: '暂无有效现价，暂无法试算手数',
      };
    }

    const rawStop = Number(stopLoss);
    const effStop = (Number.isFinite(rawStop) && rawStop > 0 && rawStop < px)
      ? Number(rawStop.toFixed(isEtf(canon) ? 3 : 2))
      : Number((px * 0.94).toFixed(isEtf(canon) ? 3 : 2));
    const riskPerShare = Math.max(0.001, px - effStop);
    const riskBudget = cap * rPct;
    const singleBudgetCap = Math.min(0.20, capPctNum / 100) * cap;

    const evalQty = q => {
      const amt = q * px;
      const buyFee = calcFee(canon, 'buy', amt);
      const sellFee = calcFee(canon, 'sell', q * effStop);
      const totalCost = amt + buyFee;
      const loss = Number(((px - effStop) * q + buyFee + sellFee).toFixed(2));
      return {amt: Number(amt.toFixed(2)), totalCost: Number(totalCost.toFixed(2)), loss};
    };

    const maxByRisk = Math.floor(riskBudget / riskPerShare);
    const maxByCap = Math.floor(singleBudgetCap / px);
    const rawQty = Math.min(maxByRisk, maxByCap);

    let qty = 0;
    if (rawQty >= minLot) {
      qty = step === 1 ? rawQty : Math.floor(rawQty / step) * step;
    }

    while (qty >= minLot) {
      const check = evalQty(qty);
      if (check.totalCost <= singleBudgetCap + 1e-6 && check.loss <= riskBudget + 1e-6) {
        break;
      }
      qty -= step;
      if (qty < minLot) {
        qty = 0;
        break;
      }
    }

    const oneLot = evalQty(minLot);
    if (qty >= minLot) {
      const res = evalQty(qty);
      const weightPct = Number((res.amt / cap * 100).toFixed(1));
      const maxLossPct = Number((res.loss / cap * 100).toFixed(2));
      return {
        qty,
        amount: res.amt,
        weightPct,
        maxLossYuan: res.loss,
        maxLossPct,
        stopLoss: effStop,
        minLot,
        minLotCost: oneLot.totalCost,
        affordable: true,
        summaryText: `建议 ${qty} 股（约 ${fmtWan(res.amt)}，占比 ${weightPct.toFixed(1)}%）· 止损约亏 ${fmtMoneyLocal(res.loss)}（${maxLossPct.toFixed(2)}%）`,
      };
    }

    const oneLotLossPct = Number((oneLot.loss / cap * 100).toFixed(2));
    return {
      qty: 0,
      amount: 0,
      weightPct: 0,
      maxLossYuan: oneLot.loss,
      maxLossPct: oneLotLossPct,
      stopLoss: effStop,
      minLot,
      minLotCost: oneLot.totalCost,
      affordable: false,
      summaryText: `最低 ${minLot} 股约 ${fmtWan(oneLot.totalCost)}，超出单股预算或止损限额（最低${minLot}股破位约亏 ${fmtMoneyLocal(oneLot.loss)}）`,
    };
  }

  function buildWatchSizingContent(detail, levels, posCapPct) {
    const cfg = RefCapital.get();
    const sized = sizePosition({
      capital: cfg.capital,
      riskPct: cfg.riskPct,
      posCapPct: posCapPct || 75,
      code: detail.code,
      price: detail.price,
      stopLoss: levels?.stop_loss_price,
    });
    const hasPresetMatch = CAPITAL_PRESETS.some(c => Math.abs(cfg.capital - c) < 1);
    const pills = CAPITAL_PRESETS.map(c => {
      const active = Math.abs(cfg.capital - c) < 1;
      return `<button type="button" class="ws-cap-pill${active ? ' active' : ''}" data-ws-cap="${c}" aria-pressed="${active}">${fmtWan(c)}</button>`;
    }).join('') + (hasPresetMatch ? '' : `<span class="ws-cap-pill active" title="当前沿用今日简报自定义参考本金">${esc(fmtWan(cfg.capital))}</span>`);
    const resultHtml = sized.affordable
      ? `<span class="ws-result">参考 <b>${sized.qty} 股</b>（约 ${esc(fmtWan(sized.amount))} · ${sized.weightPct.toFixed(1)}%）· 破位约亏 <b class="down">${esc(fmtMoneyLocal(sized.maxLossYuan))}</b></span>`
      : `<span class="ws-result warn">⚠ ${esc(sized.summaryText)}</span>`;
    return `
      <span class="ws-label">仓位试算 (${(cfg.riskPct * 100).toFixed(1)}%风险)</span>
      <span class="ws-pills" role="group" aria-label="切换参考本金">${pills}</span>
      ${resultHtml}
      <a class="ws-brief-link" href="#brief">3 分钟简报 →</a>
    `;
  }

  function renderWatchSizingBar(detail, levels, posCapPct = 75) {
    if (!detail || detail.price == null || !Number.isFinite(Number(detail.price)) || Number(detail.price) <= 0) {
      return '';
    }
    return `<div class="watch-sizing-bar" id="watch-sizing-bar" data-ws-bar>${buildWatchSizingContent(detail, levels, posCapPct)}</div>`;
  }

  function bindWatchSizingBar(root, detail, levels, posCapPct = 75) {
    if (!root || !detail) return;
    const bar = root.querySelector('#watch-sizing-bar');
    if (!bar) return;
    bar.onclick = ev => {
      const btn = ev.target.closest('[data-ws-cap]');
      if (!btn) return;
      const nextCap = Number(btn.dataset.wsCap);
      if (!Number.isFinite(nextCap)) return;
      RefCapital.set({capital: nextCap});
      bar.innerHTML = buildWatchSizingContent(detail, levels, posCapPct);
    };
  }

  function formatBriefAlphaHtml(item) {
    if (!item || !item.alpha_grade) return '';
    const grade = String(item.alpha_grade);
    const poolLbl = item.alpha_pool_label ? `${item.alpha_pool_label}全池` : '全池';
    const hasPoolPct = item.alpha_percentile !== null && item.alpha_percentile !== undefined && Number.isFinite(Number(item.alpha_percentile));
    const poolTop = hasPoolPct ? Math.max(1, Math.round(100 - Number(item.alpha_percentile))) : null;
    const hasSec = item.sector_ranked === true && item.sector_percentile !== null && item.sector_percentile !== undefined && Number.isFinite(Number(item.sector_percentile));
    const secTop = hasSec ? Math.max(1, Math.round(100 - Number(item.sector_percentile))) : null;
    const tailParts = [];
    if (item.is_st) {
      tailParts.push('ST风险降级');
    } else {
      if (poolTop !== null) tailParts.push(`${poolLbl}前 ${poolTop}%`);
      if (secTop !== null) tailParts.push(`同业前 ${secTop}%`);
    }
    const tailTxt = tailParts.length ? ` · ${esc(tailParts.join(' · '))}` : '';
    const peerNote = hasSec
      ? `所属行业有效同行 ${item.sector_peer_count || '≥3'} 只，并列展示同业前百分比`
      : '所属行业有效同行不足 3 只或缺少行业分类，不展示同业排名';
    const tip = `截面阿尔法分级（按${poolLbl}综合盈利质量、估值、拥挤度与隔夜动量分位）：Alpha A=全池前20%，B=前45%，C=前75%，D=后25%（ST股固定D）；${peerNote}。`;
    return `<span class="alpha-pill alpha-${esc(grade.toLowerCase())}" title="${esc(tip)}" data-alpha-tip="${esc(tip)}">Alpha ${esc(grade)}${tailTxt}<button type="button" class="alpha-tip-btn" data-alpha-tip="${esc(tip)}" title="${esc(tip)}" aria-label="查看Alpha分级说明" style="background:none;border:0;padding:0 0 0 4px;margin:0;color:inherit;font:inherit;cursor:pointer;opacity:.82">ⓘ</button></span>`;
  }

  function renderOpportunityCards(opps, cfg, posCapPct, oppStatus = 'ok', oppNote = '') {
    if (!Array.isArray(opps) || !opps.length) {
      if (oppStatus === 'unavailable') {
        return `<div class="brief-empty warn" role="status">
          <strong>⚠ 今日精选候选暂未加载成功</strong>
          <p style="margin:4px 0 8px">${esc(oppNote || '沪深 300 实时行情暂不可用，暂未生成精选候选。')}</p>
          <div class="brief-inline-links">
            <button type="button" class="v2-btn sm primary" data-brief-retry="1">重试加载简报</button>
            <a class="v2-btn sm" href="#screener">按原条件打开选股雷达</a>
          </div>
        </div>`;
      }
      return '<div class="brief-empty">当前沪深 300 池暂无符合条件的精选候选，可前往 <a href="#screener">选股雷达</a> 切换范围或条件查看。</div>';
    }
    return opps.map(item => {
      const sized = sizePosition({
        capital: cfg.capital,
        riskPct: cfg.riskPct,
        posCapPct: posCapPct || 75,
        code: item.code,
        price: item.price,
        stopLoss: item.stop_loss_price,
      });
      const alphaHtml = formatBriefAlphaHtml(item);
      const basisTag = item.score_basis === 'kline_deep'
        ? '<span class="board-tag" title="已结合近 160 日 K 线趋势、真实波幅止损与同业阿尔法综合评分，与个股详情页口径一致">K线深评</span>'
        : '<span class="board-tag subtle" title="基于当前实时盘口与基本面快照快速评分">盘口快评</span>';
      const stopNote = item.stop_source === 'kline_atr' ? '日K支撑止损' : '比例参考止损';
      return `
        <article class="brief-opp-card" data-brief-code="${esc(item.code)}">
          <div class="brief-opp-head">
            <div>
              <a href="#watch?code=${encodeURIComponent(item.code)}" class="brief-opp-name">${esc(item.name)}</a>
              <small>${esc(item.code)} · ${esc(typeof formatIndustryDisplay === 'function' ? formatIndustryDisplay(item.industry) : item.industry)}</small>
            </div>
            <div class="brief-opp-badges">
              <span class="pill ${esc(item.rating_tone || 'neutral')}">${esc(item.total_score)}分 · ${esc(item.rating_label || '')}</span>
              ${basisTag}
              ${alphaHtml}
            </div>
          </div>
          <div class="brief-opp-prices">
            <span>现价 <strong class="${signCls(item.pct_change)}">${fmtNumLocal(item.price, isEtf(item.code) ? 3 : 2)}</strong> <small class="${signCls(item.pct_change)}">${fmtPctLocal(item.pct_change)}</small></span>
            <span>止损参考 <strong class="down">${fmtNumLocal(sized.stopLoss, isEtf(item.code) ? 3 : 2)}</strong> <small>(${stopNote})</small></span>
          </div>
          <div class="brief-opp-size${sized.affordable ? '' : ' warn'}">
            ${sized.affordable
              ? `<b>参考 ${sized.qty} 股</b> · 约 ${esc(fmtWan(sized.amount))}（占 ${sized.weightPct.toFixed(1)}%）· 破位含费约亏 <b class="down">${esc(fmtMoneyLocal(sized.maxLossYuan))}</b>（${sized.maxLossPct.toFixed(2)}%）`
              : `⚠ ${esc(sized.summaryText)}`}
          </div>
          ${item.highlight ? `<p class="brief-opp-note">${esc(item.highlight)}</p>` : ''}
          <div class="brief-opp-foot">
            <a class="v2-btn sm primary" href="#watch?code=${encodeURIComponent(item.code)}">看K线与点位 →</a>
            <button type="button" class="v2-btn sm" data-brief-plan="${esc(item.code)}">记明日计划</button>
          </div>
        </article>
      `;
    }).join('');
  }

  function renderBriefHtml(data, cfg) {
    const tl = data.traffic_light || {};
    const tlCode = ['green', 'yellow', 'red'].includes(tl.code) ? tl.code : 'yellow';
    const tlIcon = tlCode === 'green' ? '🟢' : tlCode === 'red' ? '🔴' : '🟡';
    const posCapPct = Number(tl.pos_cap_pct || 50);
    const alerts = data.risk_alerts || {status: 'clear', pending_count: 0, holding_risk_count: 0, top_items: []};
    const opps = Array.isArray(data.opportunities) ? data.opportunities : [];
    const featured = Array.isArray(data.featured_strategies) ? data.featured_strategies : [];
    const csList = Array.isArray(data.core_satellite) ? data.core_satellite.filter(x => x && x.available !== false) : [];

    const idxChips = (tl.indices || []).map(idx => {
      const pxStr = idx.price != null ? fmtNumLocal(idx.price, 2) : '—';
      const pctStr = idx.pct_change != null ? fmtPctLocal(idx.pct_change) : '—';
      return `<span class="brief-idx-chip"><span>${esc(idx.name)}</span> <b class="${signCls(idx.pct_change)}">${pxStr} (${pctStr})</b></span>`;
    }).join('');

    const secChips = (tl.leading_sectors || []).map(sec => (
      `<span class="brief-sec-chip">${esc(typeof formatIndustryDisplay === 'function' ? formatIndustryDisplay(sec.name) : sec.name)} <b class="${signCls(sec.pct_change)}">${fmtPctLocal(sec.pct_change, 1)}</b></span>`
    )).join('');

    const oppStatus = String(data.opportunities_status || 'ok');
    const oppNote = String(data.opportunities_note || '');
    const checkupIncomplete = Boolean(alerts.checkup_incomplete || alerts.book_error || Number(alerts.personal_holdings_unchecked || 0) > 0 || Number(alerts.personal_holdings_stale || 0) > 0);
    const alertHeadBadge = alerts.status === 'clear'
      ? '一键报平安'
      : (alerts.pending_count > 0 ? `待处理 ${alerts.pending_count}` : (checkupIncomplete ? '体检待补齐' : '巡检待核对'));

    const alertsBody = alerts.status === 'clear'
      ? `<div class="brief-alert-clear">
          <strong>✅ 持仓与计划暂无警报</strong>
          <p>当前没有待处理的持仓风险、到价或计划异常。${alerts.last_success_at ? `最近巡检：${esc(alerts.last_success_at)}。` : ''}</p>
          ${alerts.coverage_note ? `<p style="font-size:12px;color:var(--text-sub);margin-top:2px">${esc(alerts.coverage_note)}</p>` : ''}
          <div class="brief-inline-links">
            <a class="v2-btn sm" href="#actions">打开今日待办</a>
            <a class="v2-btn sm" href="#review">查看盘后复盘</a>
            ${alerts.coverage_scope === 'sim_and_watch_only' ? '<a class="v2-btn sm" href="#personal">导入实盘持仓</a>' : ''}
          </div>
        </div>`
      : `<div class="brief-alert-warn">
          <div class="brief-alert-summary">
            <span class="pill ${alerts.pending_count > 0 ? 'bear' : 'watch'}">${alerts.pending_count > 0
              ? `待处理 ${esc(alerts.pending_count)} 项${alerts.holding_risk_count ? ` · 含持仓风险 ${esc(alerts.holding_risk_count)} 项` : ''}${checkupIncomplete ? ' · 部分持仓待刷新' : ''}`
              : (checkupIncomplete ? '部分实盘持仓尚未完成最新核验' : '巡检任务待核对')}</span>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              ${(checkupIncomplete || alerts.has_health_issue) ? '<button type="button" class="v2-btn sm" data-brief-retry="1">重试体检</button>' : ''}
              <a class="v2-btn sm primary" href="${alerts.top_items && alerts.top_items[0] && alerts.top_items[0].target_href ? esc(alerts.top_items[0].target_href) : (alerts.book_error ? '#personal' : '#actions')}">前往处理 →</a>
            </div>
          </div>
          ${(alerts.top_items || []).length
            ? `<ul class="brief-alert-list">${alerts.top_items.map(it => {
                const href = it.target_href || ('#actions?id=' + encodeURIComponent(it.id || ''));
                const qTag = it.quality === 'stale'
                  ? ' <span class="pill watch" style="font-size:11px;padding:1px 6px">旧行情参考</span>'
                  : (it.quality === 'unverified' ? ' <span class="pill neutral" style="font-size:11px;padding:1px 6px">时间待核</span>' : '');
                return `<li><a href="${esc(href)}"><b>${esc(it.code || '提醒')}</b>${qTag} <span>${esc(it.reason || '')}</span> <small>${esc(it.observed_at || '时间未知')}</small></a></li>`;
              }).join('')}</ul>`
            : `<p>${checkupIncomplete ? '当前暂无已确认警报，但部分持仓行情暂未取到或仅命中旧缓存，核验完成前不判定为安全。' : '部分巡检任务存在异常，请进入今日待办核对检查状态。'}</p>`}
          ${alerts.coverage_note ? `<p style="font-size:12px;color:var(--text-sub);margin-top:4px">${esc(alerts.coverage_note)}</p>` : ''}
        </div>`;

    const capBtns = CAPITAL_PRESETS.map(c => {
      const active = Math.abs(cfg.capital - c) < 1;
      return `<button type="button" class="v2-btn sm${active ? ' primary' : ''}" data-brief-cap="${c}" aria-pressed="${active}">${fmtWan(c)}</button>`;
    }).join('');

    const riskBtns = RISK_PRESETS.map(r => {
      const active = Math.abs(cfg.riskPct - r) < 1e-6;
      return `<button type="button" class="v2-btn sm${active ? ' primary' : ''}" data-brief-risk="${r}" aria-pressed="${active}">${(r * 100).toFixed(1)}%</button>`;
    }).join('');

    const stratItemsHtml = [
      ...csList.map(cs => `
        <div class="brief-strat-item">
          <div>
            <span class="pill bull">全天候双舱</span>
            <b>${esc(cs.name || cs.preset_id || '双舱组合')}</b>
            <small>年化 ${cs.annual_return_pct != null ? fmtPctLocal(cs.annual_return_pct) : '—'} · 最大回撤 ${cs.max_drawdown_pct != null ? '-' + fmtNumLocal(cs.max_drawdown_pct, 1) + '%' : '—'}</small>
          </div>
          <a class="v2-btn sm primary" href="#trade?tab=quant">前往双舱 →</a>
        </div>
      `),
      ...featured.slice(0, 2).map(st => `
        <div class="brief-strat-item">
          <div>
            <span class="pill watch">${esc(st.badge || '主力策略')}</span>
            <b>${esc(st.name || st.strategy_id)}</b>
            <small>${esc(st.reason || '')}</small>
          </div>
          <a class="v2-btn sm" href="#trade?tab=quant&bt=${encodeURIComponent(st.strategy_id || '')}">查看回测 →</a>
        </div>
      `),
    ].join('');

    return `
      <div class="brief-page" id="brief-page">
        <header class="brief-head">
          <div>
            <h1>3 分钟今日简报</h1>
            <p>${esc(data.trade_date || '')} · ${esc(data.mode_label || '')} · 只读速览，不自动下单</p>
          </div>
          <div class="brief-head-actions">
            <a class="v2-btn sm" href="#watch">返回盯盘</a>
            <a class="v2-btn sm" href="#screener">选股雷达</a>
            <a class="v2-btn sm" href="#trade?tab=quant">自动量化舱</a>
          </div>
        </header>

        <section class="v2-card brief-card" id="brief-traffic" aria-label="今日盘面攻守红绿灯">
          <div class="brief-card-head">
            <h2>1. 今日盘面攻守红绿灯</h2>
            <span class="traffic-pill ${tlCode}">${tlIcon} ${esc(tl.label || '震荡均衡')}</span>
          </div>
          <div class="brief-traffic-main">
            <div class="brief-traffic-kpis">
              <div class="brief-kpi"><span>市场温度</span><strong>${tl.temperature != null ? esc(tl.temperature) + '°' : '暂缺'}</strong></div>
              <div class="brief-kpi"><span>建议总仓位上限</span><strong>≤ ${posCapPct}%</strong></div>
              <div class="brief-kpi"><span>两市成交额</span><strong>${tl.total_turnover_yi ? fmtNumLocal(Number(tl.total_turnover_yi) / 10000, 2) + '万亿' : '—'}</strong></div>
              <div class="brief-kpi"><span>涨 / 平 / 跌</span><strong>${tl.up_count != null ? `<em class="up">${tl.up_count}</em> / ${tl.flat_count ?? 0} / <em class="down">${tl.down_count}</em>` : '—'}</strong></div>
            </div>
            <p class="brief-traffic-summary">${esc(tl.summary || '')}</p>
            ${idxChips ? `<div class="brief-chip-row">${idxChips}</div>` : ''}
            ${secChips ? `<div class="brief-chip-row"><span class="brief-chip-lbl">领涨主线</span>${secChips}</div>` : ''}
          </div>
        </section>

        <section class="v2-card brief-card" id="brief-alerts" aria-label="持仓与计划警报">
          <div class="brief-card-head">
            <h2>2. 持仓与计划警报</h2>
            <span class="pill ${alerts.status === 'clear' ? 'bull' : (alerts.pending_count > 0 ? 'bear' : 'watch')}">${esc(alertHeadBadge)}</span>
          </div>
          ${alertsBody}
        </section>

        <section class="v2-card brief-card" id="brief-opps" aria-label="精选机会与手数试算">
          <div class="brief-card-head">
            <h2>3. 按本金算好手数与止损的精选机会</h2>
            <span class="brief-sub-note">单票上限 min(20%, 盘面仓位上限)，含佣金印花税过户费</span>
          </div>
          <div class="brief-cap-bar" id="brief-cap-bar">
            <div class="brief-cap-group">
              <span>参考本金</span>
              ${capBtns}
              <label class="brief-custom-cap">
                <span class="sr-only">自定义本金（万元）</span>
                <input type="number" id="brief-cap-input" min="1" max="10000" step="1" value="${Math.round(cfg.capital / 10000)}" aria-label="自定义本金（万元）">
                <small>万</small>
              </label>
            </div>
            <div class="brief-cap-group">
              <span>单笔止损预算</span>
              ${riskBtns}
            </div>
          </div>
          ${oppStatus === 'partial' && oppNote ? `<p class="status-notice-banner" role="status" style="margin:0 0 10px;font-size:12px">${esc(oppNote)}</p>` : ''}
          <div class="brief-opp-grid" id="brief-opp-grid">
            ${renderOpportunityCards(opps, cfg, posCapPct, oppStatus, oppNote)}
          </div>
          ${stratItemsHtml ? `<div class="brief-strat-box"><h3>主力策略与双舱直达</h3><div class="brief-strat-list">${stratItemsHtml}</div></div>` : ''}
        </section>
      </div>
    `;
  }

  async function open(arg1, arg2, arg3) {
    const screen = (arg1 && typeof arg1 === 'object' && 'innerHTML' in arg1) ? arg1 : byId('screen');
    const seq = typeof arg1 === 'number' ? arg1 : arg2;
    const mode = typeof currentMode === 'string' ? currentMode : 'swing';
    const cfg = RefCapital.get();
    const qs = new URLSearchParams({mode, capital: String(cfg.capital)});
    const data = await api('/api/v2/brief?' + qs);
    if (seq !== navGeneration || redirectingToAuth) return;
    if (typeof ActionCenter !== 'undefined' && typeof ActionCenter.sameSession === 'function') {
      if (!await ActionCenter.sameSession(seq)) return;
    }
    if (seq !== navGeneration || redirectingToAuth) return;

    const posCapPct = Number(data?.traffic_light?.pos_cap_pct || 50);
    screen.innerHTML = renderBriefHtml(data, cfg);

    const repaintSizing = nextCfg => {
      const grid = screen.querySelector('#brief-opp-grid');
      if (grid) grid.innerHTML = renderOpportunityCards(data.opportunities || [], nextCfg, posCapPct, data.opportunities_status || 'ok', data.opportunities_note || '');
      for (const b of screen.querySelectorAll('[data-brief-cap]')) {
        const active = Math.abs(Number(b.dataset.briefCap) - nextCfg.capital) < 1;
        b.classList.toggle('primary', active);
        b.setAttribute('aria-pressed', String(active));
      }
      for (const b of screen.querySelectorAll('[data-brief-risk]')) {
        const active = Math.abs(Number(b.dataset.briefRisk) - nextCfg.riskPct) < 1e-6;
        b.classList.toggle('primary', active);
        b.setAttribute('aria-pressed', String(active));
      }
      const inp = screen.querySelector('#brief-cap-input');
      if (inp && document.activeElement !== inp) inp.value = String(Math.round(nextCfg.capital / 10000));
    };

    const briefPage = screen.querySelector('#brief-page');
    if (briefPage) {
      briefPage.addEventListener('click', ev => {
        const tipTrigger = ev.target.closest('[data-alpha-tip]');
        if (tipTrigger && tipTrigger.dataset.alphaTip) {
          ev.preventDefault();
          if (typeof showToast === 'function') showToast(tipTrigger.dataset.alphaTip);
          return;
        }
        const retryBtn = ev.target.closest('[data-brief-retry]');
        if (!retryBtn || retryBtn.disabled) return;
        retryBtn.disabled = true;
        retryBtn.textContent = '正在刷新…';
        open(screen, seq).catch(err => {
          if (typeof showToast === 'function' && typeof displayError === 'function') {
            showToast(displayError(err));
          }
          if (retryBtn.isConnected) {
            retryBtn.disabled = false;
            retryBtn.textContent = '重试';
          }
        });
      });
    }

    const gridEl = screen.querySelector('#brief-opp-grid');
    if (gridEl) {
      gridEl.onclick = ev => {
        const planBtn = ev.target.closest('[data-brief-plan]');
        if (!planBtn) return;
        const code = planBtn.dataset.briefPlan;
        const item = (data.opportunities || []).find(it => it && it.code === code);
        if (!item) return;
        const curCfg = RefCapital.get();
        const sized = sizePosition({
          capital: curCfg.capital,
          riskPct: curCfg.riskPct,
          posCapPct,
          code: item.code,
          price: item.price,
          stopLoss: item.stop_loss_price,
        });
        if (typeof openQuickPlanModal === 'function') {
          openQuickPlanModal(
            {code: item.code, name: item.name, price: item.price, trade_date: data.trade_date},
            {
              levels: {
                support_price: item.support_price,
                entry_low: item.support_price,
                stop_loss_price: sized.stopLoss || item.stop_loss_price,
                resistance_price: item.resistance_price,
              },
              action_guide: item.action_guide,
              highlight: item.highlight,
            },
            null,
            sized.minLot,
            sized.qty >= sized.minLot ? sized.qty : sized.minLot,
            () => { open(screen, seq).catch(() => {}); },
          );
        } else if (typeof location !== 'undefined') {
          location.hash = '#review';
        }
      };
    }

    const bar = screen.querySelector('#brief-cap-bar');
    if (bar) {
      bar.onclick = ev => {
        const capBtn = ev.target.closest('[data-brief-cap]');
        if (capBtn) {
          const next = RefCapital.set({capital: Number(capBtn.dataset.briefCap)});
          repaintSizing(next);
          return;
        }
        const riskBtn = ev.target.closest('[data-brief-risk]');
        if (riskBtn) {
          const next = RefCapital.set({riskPct: Number(riskBtn.dataset.briefRisk)});
          repaintSizing(next);
        }
      };
      const inp = bar.querySelector('#brief-cap-input');
      if (inp) {
        inp.oninput = () => {
          const wan = Number(inp.value);
          if (Number.isFinite(wan) && wan >= 1 && wan <= 10000) {
            const next = RefCapital.set({capital: Math.round(wan * 10000)});
            repaintSizing(next);
          }
        };
      }
    }
  }

  return {RefCapital, sizePosition, renderWatchSizingBar, bindWatchSizingBar, open};
})();
