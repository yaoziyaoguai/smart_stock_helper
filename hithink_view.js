/* 本机同花顺资料。可选的个人观测库与手动文件互斥。
 * 文件路径仅读取用户主动选择的本地 HTML 文件中固定 JSON script 标签，不执行、不用 HTML 解析器、不联网、不持久化，
 * 仅存于当前标签页内存，仅供当下辅助核对，严禁影响评分或交易，严禁向历史日期回填最新数据。
 */
'use strict';

const HithinkView = (() => {
  const OPEN_TAG = '<script id="data" type="application/json">';
  const CLOSE_TAG = '</script>';
  const MAX_FILE_BYTES = 4 * 1024 * 1024;
  const MAX_LIMIT = 30;
  const MAX_CACHE_LOCAL_LIMIT = 40;
  const MAX_SHARED_LIMIT = 330;
  const MAX_TEXT_LEN = 300;
  const MAX_NUM_ABS = 1e30;

  const OFFICIAL_NOTICE_URL_RE = /^https?:\/\/news\.10jqka\.com\.cn\/field\/sn\/\d{8}\/\d+\.shtml$/;
  const BANK_FINANCE_RE = /银行|保险|证券|多元金融/;
  const CTRL_RE = /[\u0000-\u001f\u007f]/g;
  const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype']);

  const DEFAULT_LABELS = Object.freeze({
    quotes: '行情',
    industry: '行业',
    valuations: '估值',
    'income-statements': '利润表',
    'balance-sheets': '资产负债表',
    'cash-flow-statements': '现金流量表',
    notices: '公告',
    years: '跨表核对',
    close: '收盘核对',
    snapshot: '同花顺行情',
  });
  const ALLOWED_LABEL_KEYS = new Set(Object.keys(DEFAULT_LABELS));
  const YEAR_AMOUNT_FIELDS = Object.freeze([
    'operating_income',
    'net_profit',
    'parent_holder_net_profit',
    'accounts_receivable',
    'assets_total',
    'total_debt',
    'act_cash_flow_net',
  ]);
  const CORE_FIELDS = YEAR_AMOUNT_FIELDS.filter(k => k !== 'accounts_receivable');
  const VALUATION_FIELDS = Object.freeze(['pe_ttm', 'pb_mrq', 'ps_ttm', 'pcf_ttm', 'pe_mrq']);

  let currentReport = null;
  let currentFileName = '';
  let currentOwner = null;
  let sessionEpoch = 0;
  let loadSeq = 0;
  let fileSeq = 0;
  let cacheSource = null;
  let daily = null;
  let lastLoad = 0;
  let cacheError = '';
  let reading = false;
  const mounts = new Set();

  function isPlainObject(v) {
    if (!v || typeof v !== 'object' || Array.isArray(v)) return false;
    const proto = Object.getPrototypeOf(v);
    return proto === Object.prototype || proto === null;
  }

  function assertSafeKeys(obj, maxKeys, label) {
    const keys = Object.keys(obj);
    if (keys.length > maxKeys) {
      throw new Error(`${label}字段数量超出上限（最多 ${maxKeys} 项）`);
    }
    for (const k of keys) {
      if (FORBIDDEN_KEYS.has(k)) {
        throw new Error(`${label}包含非法字段名`);
      }
    }
    return keys;
  }

  function cleanText(raw, maxLen = MAX_TEXT_LEN) {
    if (typeof raw !== 'string') return null;
    const cleaned = raw.replace(CTRL_RE, ' ').trim();
    if (!cleaned) return null;
    return cleaned.length > maxLen ? cleaned.slice(0, maxLen) : cleaned;
  }

  function safeNumber(raw) {
    if (raw === null || raw === undefined) return null;
    if (typeof raw !== 'number' || !Number.isFinite(raw) || Math.abs(raw) > MAX_NUM_ABS) {
      throw new Error('报告包含非有限或越界数值');
    }
    return raw;
  }

  function isValidIsoDate(raw) {
    if (typeof raw !== 'string') return false;
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw);
    if (!m) return false;
    const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
    const dt = new Date(Date.UTC(y, mo - 1, d));
    return dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d;
  }

  function isValidTimestamp(raw) {
    if (typeof raw !== 'string') return false;
    const m = /^(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(raw);
    if (!m || !isValidIsoDate(m[1])) return false;
    const hh = Number(m[2]), mm = Number(m[3]), ss = Number(m[4]);
    return hh >= 0 && hh <= 23 && mm >= 0 && mm <= 59 && ss >= 0 && ss <= 59;
  }

  function isOfficialNoticeUrl(raw) {
    return typeof raw === 'string' && OFFICIAL_NOTICE_URL_RE.test(raw);
  }

  /* 严格校验并标准化报告内的 A 股证券代码；lookup 模式下兼容 6 位纯数字查询 */
  function normalizeCode(raw, allowBareDigits = false) {
    if (typeof raw !== 'string') return null;
    const s = raw.trim();
    let m = /^(\d{6})\.(sh|sz|bj)$/i.exec(s);
    if (m) {
      const num = m[1], mkt = m[2].toLowerCase();
      if (isValidAShareCode(mkt, num)) return `${mkt}.${num}`;
      return null;
    }
    m = /^(sh|sz|bj)\.(\d{6})$/i.exec(s);
    if (m) {
      const mkt = m[1].toLowerCase(), num = m[2];
      if (isValidAShareCode(mkt, num)) return `${mkt}.${num}`;
      return null;
    }
    if (allowBareDigits && /^\d{6}$/.test(s)) {
      const mkt = s.startsWith('6') ? 'sh' : (s.startsWith('0') || s.startsWith('3') ? 'sz' : (/[489]/.test(s[0]) ? 'bj' : ''));
      if (mkt && isValidAShareCode(mkt, s)) return `${mkt}.${s}`;
    }
    return null;
  }

  function isValidAShareCode(mkt, num) {
    if (mkt === 'sh') return num[0] === '6';
    if (mkt === 'sz') return num[0] === '0' || num[0] === '3';
    if (mkt === 'bj') return num[0] === '4' || num[0] === '8' || num[0] === '9';
    return false;
  }

  function toThsCode(canon) {
    if (!canon || canon.length !== 9) return canon || '';
    return `${canon.slice(3)}.${canon.slice(0, 2).toUpperCase()}`;
  }

  function shanghaiToday() {
    try {
      const parts = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
      }).formatToParts(new Date());
      const map = Object.create(null);
      for (const p of parts) map[p.type] = p.value;
      if (map.year && map.month && map.day) return `${map.year}-${map.month}-${map.day}`;
    } catch (_) {
      // 环境无 ICU 时退回 UTC+8 估算
    }
    const d = new Date(Date.now() + 8 * 3600 * 1000);
    return d.toISOString().slice(0, 10);
  }

  function extractJsonFromHtml(htmlText) {
    if (typeof htmlText !== 'string') {
      throw new Error('报告内容必须是文本');
    }
    if (htmlText.length > MAX_FILE_BYTES) {
      throw new Error('文件过大，不是有效的同花顺离线核对报告');
    }
    const start = htmlText.indexOf(OPEN_TAG);
    if (start === -1) {
      throw new Error('未找到离线报告数据标签，请确认选择的是 hithink-check 生成的 HTML 报告');
    }
    const bodyStart = start + OPEN_TAG.length;
    if (htmlText.indexOf(OPEN_TAG, bodyStart) !== -1) {
      throw new Error('报告包含重复的数据标签，已拒绝加载');
    }
    const end = htmlText.indexOf(CLOSE_TAG, bodyStart);
    if (end === -1) {
      throw new Error('离线报告数据标签未正确闭合');
    }
    const rawJson = htmlText.slice(bodyStart, end).trim();
    if (!rawJson || rawJson === '<!--STUDY_DATA-->') {
      throw new Error('当前文件为空白报告模板，不含采集样本');
    }
    try {
      return JSON.parse(rawJson);
    } catch (_) {
      throw new Error('离线报告内置 JSON 格式无效，无法解析');
    }
  }

  function sanitizeIndustry(raw) {
    if (raw === null || raw === undefined) return null;
    if (!isPlainObject(raw)) throw new Error('行业字段格式异常');
    assertSafeKeys(raw, MAX_LIMIT, '行业');
    const code = cleanText(raw.code, 64);
    const name = cleanText(raw.name, 80);
    if (!code || !name) throw new Error('行业代码或名称缺失');
    return {code, name};
  }

  function sanitizeQuotes(raw) {
    if (raw === null || raw === undefined) return null;
    if (!isPlainObject(raw)) throw new Error('行情字段格式异常');
    assertSafeKeys(raw, MAX_LIMIT, '行情');
    const ts = raw.timestamp === null || raw.timestamp === undefined ? null : cleanText(raw.timestamp, 32);
    if (ts !== null && !isValidTimestamp(ts)) throw new Error('行情批次时间格式异常');
    return {
      last_price: safeNumber(raw.last_price),
      price_change_ratio_pct: safeNumber(raw.price_change_ratio_pct),
      volume: safeNumber(raw.volume),
      amount: safeNumber(raw.amount),
      timestamp: ts,
    };
  }

  function sanitizeValuations(raw) {
    if (raw === null || raw === undefined) return null;
    if (!isPlainObject(raw)) throw new Error('估值字段格式异常');
    assertSafeKeys(raw, MAX_LIMIT, '估值');
    const ts = raw.timestamp === null || raw.timestamp === undefined ? null : cleanText(raw.timestamp, 32);
    if (ts !== null && !isValidTimestamp(ts)) throw new Error('估值批次时间格式异常');
    const out = {
      name: raw.name === null || raw.name === undefined ? null : cleanText(raw.name, 80),
      timestamp: ts,
    };
    for (const k of VALUATION_FIELDS) out[k] = safeNumber(raw[k]);
    return out;
  }

  function sanitizeYears(raw) {
    if (raw === null || raw === undefined) return [];
    if (!Array.isArray(raw)) throw new Error('年报列表格式异常');
    if (raw.length > MAX_LIMIT) throw new Error(`年报记录数超过上限（最多 ${MAX_LIMIT} 条）`);
    const seenPeriods = new Set();
    const out = [];
    for (const entry of raw) {
      if (!isPlainObject(entry)) throw new Error('年报条目格式异常');
      assertSafeKeys(entry, MAX_LIMIT, '年报条目');
      const period = cleanText(entry.period, 16);
      if (!period || !isValidIsoDate(period)) throw new Error('年报报告期格式异常');
      if (seenPeriods.has(period)) throw new Error(`年报存在重复报告期 ${period}`);
      seenPeriods.add(period);
      if (!Array.isArray(entry.dates) || entry.dates.length !== 3) {
        throw new Error('年报分表披露日期字段格式异常');
      }
      const dates = entry.dates.map(d => {
        if (d === null || d === undefined || d === '') return null;
        if (!isValidIsoDate(d)) throw new Error('年报披露日期格式异常');
        return d;
      });
      const item = {period, dates};
      for (const k of YEAR_AMOUNT_FIELDS) item[k] = safeNumber(entry[k]);
      const validDates = new Set(dates.filter(Boolean));
      item.mixed_dates = validDates.size > 1;
      item.complete = dates.every(Boolean) && CORE_FIELDS.every(k => item[k] !== null);
      out.push(item);
    }
    out.sort((a, b) => (a.period < b.period ? 1 : a.period > b.period ? -1 : 0));
    return out;
  }

  function sanitizeNotices(raw) {
    if (raw === null || raw === undefined) return [];
    if (!Array.isArray(raw)) throw new Error('公告列表格式异常');
    if (raw.length > MAX_LIMIT) throw new Error(`公告条数超过上限（最多 ${MAX_LIMIT} 条）`);
    const out = [];
    for (const entry of raw) {
      if (!isPlainObject(entry)) throw new Error('公告条目格式异常');
      assertSafeKeys(entry, MAX_LIMIT, '公告条目');
      const day = cleanText(entry.date, 16);
      if (!day || !isValidIsoDate(day)) throw new Error('公告日期格式异常');
      const title = cleanText(entry.title, MAX_TEXT_LEN);
      if (!title) throw new Error('公告标题缺失');
      const url = isOfficialNoticeUrl(entry.url) ? entry.url : null;
      out.push({date: day, title, url});
    }
    return out;
  }

  function sanitizeErrors(raw) {
    const out = Object.create(null);
    if (raw === null || raw === undefined) return out;
    if (!isPlainObject(raw)) throw new Error('错误信息字段格式异常');
    const keys = assertSafeKeys(raw, MAX_LIMIT, '错误信息');
    for (const k of keys) {
      if (!ALLOWED_LABEL_KEYS.has(k)) continue;
      const msg = cleanText(raw[k], MAX_TEXT_LEN);
      if (msg) out[k] = msg;
    }
    return out;
  }

  function validatePayload(raw, limit = MAX_LIMIT) {
    if (!isPlainObject(raw)) throw new Error('离线报告数据结构无效');
    assertSafeKeys(raw, MAX_LIMIT, '报告顶层');

    const observedAt = cleanText(raw.observed_at, 32);
    if (!isValidTimestamp(observedAt)) {
      throw new Error('报告缺少有效的采集时间（observed_at）');
    }

    if (!Array.isArray(raw.rows) || raw.rows.length === 0) {
      throw new Error('报告缺少有效的样本列表（rows）');
    }
    if (raw.rows.length > limit) {
      throw new Error(`单份报告样本数超出上限（最多 ${limit} 只）`);
    }

    const labels = Object.create(null);
    for (const k of ALLOWED_LABEL_KEYS) labels[k] = DEFAULT_LABELS[k];
    if (raw.labels !== null && raw.labels !== undefined) {
      if (!isPlainObject(raw.labels)) throw new Error('标签映射字段格式异常');
      const lkeys = assertSafeKeys(raw.labels, MAX_LIMIT, '标签映射');
      for (const k of lkeys) {
        if (!ALLOWED_LABEL_KEYS.has(k)) continue;
        const txt = cleanText(raw.labels[k], 40);
        if (txt) labels[k] = txt;
      }
    }

    const planned = raw.planned === undefined ? null : safeNumber(raw.planned);
    const succeeded = raw.succeeded === undefined ? null : safeNumber(raw.succeeded);
    if (planned !== null && (!Number.isInteger(planned) || planned < 0)) {
      throw new Error('报告 planned 计数异常');
    }
    if (succeeded !== null && (!Number.isInteger(succeeded) || succeeded < 0)) {
      throw new Error('报告 succeeded 计数异常');
    }

    const rows = [];
    const byCode = new Map();
    const byIndustry = new Map();

    for (const entry of raw.rows) {
      if (!isPlainObject(entry)) throw new Error('样本行格式异常');
      assertSafeKeys(entry, MAX_LIMIT, '样本行');
      const canon = normalizeCode(entry.code, false);
      if (!canon) throw new Error('样本包含无效的 A 股证券代码');
      if (byCode.has(canon)) {
        throw new Error(`报告包含重复证券 ${toThsCode(canon)}，已拒绝加载`);
      }
      const valuations = sanitizeValuations(entry.valuations);
      const industry = sanitizeIndustry(entry.industry);
      const row = {
        canonCode: canon,
        code: toThsCode(canon),
        name: valuations?.name || cleanText(entry.name, 80) || toThsCode(canon),
        industry,
        quotes: sanitizeQuotes(entry.quotes),
        valuations,
        years: sanitizeYears(entry.years),
        notices: sanitizeNotices(entry.notices),
        errors: sanitizeErrors(entry.errors),
      };
      const observedDay = observedAt.slice(0, 10);
      for (const key of ['industry_as_of', 'years_as_of']) {
        const date = entry[key];
        if (date == null) continue;
        if (!isValidIsoDate(date) || date > observedDay) throw new Error('资料核对日期无效或晚于报告');
        row[key] = date;
      }
      if (entry.verification) {
        const check = entry.verification;
        const daily = check.daily_fen, other = check.reference_fen;
        if (check.state === 'missing' || ![daily, other].every(n => Number.isSafeInteger(n) && n > 0)) {
          row.errors.close = '日线与独立报价暂不可比，请打开原报告查看原因';
        } else if (Math.abs(daily - other) > 1) {
          row.errors.close = `日线与独立报价相差 ${Math.abs(daily - other)} 分，请先核对`;
        }
        if (check.snapshot_state === 'missing') row.errors.snapshot = '未能核对快照';
        else if (daily && check.snapshot_fen && check.snapshot_fen !== daily) row.errors.snapshot = '快照与日线价格不同';
      }
      if (row.years.some(y => !y.period.endsWith('-12-31') || y.period > observedDay ||
          y.dates.some(d => d && (d < y.period || d > observedDay)))) {
        throw new Error('年报报告期或披露日期与采集日不符');
      }
      if (row.notices.some(n => n.date > observedDay) ||
          [row.quotes, row.valuations].some(v => v?.timestamp && v.timestamp > observedAt)) {
        throw new Error('行情、估值或公告晚于报告采集日');
      }
      if (!Array.isArray(entry.notices) && !row.errors.notices) row.errors.notices = '报告未提供公告查询结果';
      if (!hasThreeYears(row) && !row.errors.years) row.errors.years = '近三年报表或核心字段未齐';
      rows.push(row);
      byCode.set(canon, row);
      if (industry) {
        let bucket = byIndustry.get(industry.code);
        if (!bucket) {
          bucket = [];
          byIndustry.set(industry.code, bucket);
        }
        bucket.push(row);
      }
    }

    return {
      observedAt,
      observedDate: observedAt.slice(0, 10),
      planned,
      succeeded,
      labels,
      rows,
      byCode,
      byIndustry,
    };
  }

  function parseReportHtml(htmlText, fileName = '') {
    const raw = extractJsonFromHtml(htmlText);
    const report = validatePayload(raw);
    report.fileName = cleanText(fileName, 120) || '本地离线报告.html';
    return report;
  }

  function formatNumber(v, digits = 2) {
    if (v === null || v === undefined || typeof v !== 'number' || !Number.isFinite(v)) return '—';
    const safe = Math.abs(v) < 0.5 * Math.pow(10, -digits) ? 0 : v;
    return safe.toLocaleString('zh-CN', {minimumFractionDigits: digits, maximumFractionDigits: digits});
  }

  function formatYi(v) {
    if (v === null || v === undefined || typeof v !== 'number' || !Number.isFinite(v)) return '—';
    if (v !== 0 && Math.abs(v) < 500000) return formatNumber(v) + ' 元';
    return formatNumber(v / 1e8, 2);
  }

  const hasThreeYears = row => row.years.length === 3 && row.years.every(y => y.complete);

  // 文件生成日和行情日分开，休市日可以读取上次收盘，盘中快照不能标成收盘数据。
  function batchStatus(report, rows, referenceDate) {
    const stamps = rows.flatMap(r => [r.quotes?.timestamp, r.valuations?.timestamp]);
    const days = new Set(stamps.filter(Boolean).map(ts => ts.slice(0,10)));
    if (!rows.length) return compareReportDate(report.observedDate, referenceDate);
    if (stamps.some(ts => !ts) || days.size !== 1) {
      return {kind:'mixed', badge:'时间待核', note:'行情或估值批次缺失、日期不同，请逐股核对。'};
    }
    const status = compareReportDate(stamps[0].slice(0,10), referenceDate);
    if (status.kind === 'same' && stamps.some(ts => ts.slice(11) < '15:00:00')) {
      return {kind:'intraday', badge:'收盘前快照', note:'快照采集于收盘前，价格和估值之后可能有变化。'};
    }
    return status;
  }

  function compareReportDate(observedDate, referenceDate) {
    const ref = isValidIsoDate(referenceDate) ? referenceDate : shanghaiToday();
    if (observedDate < ref) {
      return {
        kind: 'older',
        referenceDate: ref,
        badge: '旧样本',
        note: `早于 ${ref} 的行情，估值和公告可能已经更新。`,
      };
    }
    if (observedDate > ref) {
      return {
        kind: 'newer',
        referenceDate: ref,
        badge: '晚于核对日',
        note: `采集时间晚于 ${ref}，不能视为当时已知的信息。`,
      };
    }
    return {
      kind: 'same',
      referenceDate: ref,
      badge: '同日行情',
      note: `与当前核对日同日（${observedDate}），仅供辅助核对`,
    };
  }

  function summarizeSelection(report, items) {
    const list = Array.isArray(items) ? items : [];
    const seen = new Set();
    const entries = [];
    const unmatched = [];
    const unknownIndustry = [];
    const indMap = new Map();

    for (const item of list) {
      if (!item || typeof item !== 'object') continue;
      const canon = normalizeCode(String(item.code || ''), true);
      if (!canon || seen.has(canon)) continue;
      seen.add(canon);
      const name = cleanText(item.name, 80) || canon;
      const row = report ? (report.byCode.get(canon) || null) : null;
      const entry = {code: canon, name, hit: Boolean(row), row, peersInSelection: 0};
      entries.push(entry);
      if (!row) {
        unmatched.push(entry);
      } else if (!row.industry) {
        unknownIndustry.push(entry);
      } else {
        let group = indMap.get(row.industry.code);
        if (!group) {
          group = {code: row.industry.code, name: row.industry.name, items: []};
          indMap.set(row.industry.code, group);
        }
        group.items.push(entry);
      }
    }

    const overlaps = [];
    let classified = 0;
    for (const group of indMap.values()) {
      classified += group.items.length;
      for (const e of group.items) e.peersInSelection = group.items.length;
      if (group.items.length > 1) overlaps.push(group);
    }
    overlaps.sort((a, b) => b.items.length - a.items.length || a.name.localeCompare(b.name, 'zh-CN'));

    return {
      total: entries.length,
      matched: entries.length - unmatched.length,
      classified,
      overlaps,
      unknownIndustry,
      unmatched,
      entries,
    };
  }

  function isBankOrFinance(row) {
    return Boolean(row?.industry?.name && BANK_FINANCE_RE.test(row.industry.name));
  }

  function el(doc, tag, cls, text) {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text !== null && text !== undefined) node.textContent = String(text);
    return node;
  }

  function appendTable(doc, parent, headers, rows) {
    const wrap = el(doc, 'div', 'ht-table-wrap');
    const tbl = el(doc, 'table', 'ht-table');
    const thead = doc.createElement('thead');
    const hr = doc.createElement('tr');
    for (const h of headers) hr.appendChild(el(doc, 'th', '', h));
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = doc.createElement('tbody');
    for (const cells of rows) {
      const tr = doc.createElement('tr');
      if (cells && cells.__active) tr.className = 'ht-row-active';
      const arr = Array.isArray(cells) ? cells : cells.cells;
      for (const cell of arr) {
        const td = doc.createElement('td');
        if (cell && typeof cell === 'object' && cell.nodeType) {
          td.appendChild(cell);
        } else {
          td.textContent = cell === null || cell === undefined ? '—' : String(cell);
        }
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    wrap.appendChild(tbl);
    parent.appendChild(wrap);
  }

  function syncOwner(ownerId) {
    const normalized = ownerId === undefined || ownerId === null ? null : String(ownerId);
    if (normalized !== currentOwner && (currentOwner !== null || cacheSource || currentReport)) {
      clear();
    }
    currentOwner = normalized;
  }

  function clear(keepMounts = false) {
    sessionEpoch += 1;
    loadSeq += 1;
    currentReport = null;
    currentFileName = '';
    currentOwner = null;
    daily = cacheSource = null;
    cacheError = '';
    lastLoad = 0;
    reading = false;
    for (const rec of mounts) rec.lastError = '';
    rerenderMounts();
    if (!keepMounts) mounts.clear();
  }

  function loadHtmlText(htmlText, fileName = '', ownerId = undefined) {
    if (ownerId !== undefined) syncOwner(ownerId);
    const parsed = parseReportHtml(htmlText, fileName);
    fileSeq += 1;
    loadSeq += 1;
    daily = null;
    cacheError = '';
    reading = false;
    currentReport = parsed;
    currentFileName = parsed.fileName;
    for (const rec of mounts) rec.lastError = '';
    rerenderMounts();
    return parsed;
  }

  function readFileAsText(file) {
    if (!file) return Promise.reject(new Error('未选择文件'));
    if (typeof file.size === 'number' && file.size > MAX_FILE_BYTES) {
      return Promise.reject(new Error('文件过大，不是有效的同花顺离线核对报告'));
    }
    if (typeof file.text === 'function') {
      return file.text();
    }
    if (typeof FileReader !== 'undefined') {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ''));
        reader.onerror = () => reject(new Error('读取本地文件失败'));
        reader.readAsText(file, 'utf-8');
      });
    }
    return Promise.reject(new Error('当前浏览器不支持读取本地文件'));
  }

  async function loadFile(file, opts = {}) {
    if (opts.ownerId !== undefined) syncOwner(opts.ownerId);
    const myEpoch = sessionEpoch;
    const mySeq = ++fileSeq;
    const name = file && typeof file.name === 'string' ? file.name : '';
    let text;
    try {
      text = await readFileAsText(file);
    } catch (err) {
      if (myEpoch !== sessionEpoch || mySeq !== fileSeq) {
        return {stale: true, report: null};
      }
      throw err;
    }
    if (myEpoch !== sessionEpoch || mySeq !== fileSeq) {
      return {stale: true, report: null};
    }
    const parsed = parseReportHtml(text, name);
    if (myEpoch !== sessionEpoch || mySeq !== fileSeq) {
      return {stale: true, report: null};
    }
    loadSeq += 1;
    daily = null;
    cacheError = '';
    reading = false;
    currentReport = parsed;
    currentFileName = parsed.fileName;
    for (const rec of mounts) rec.lastError = '';
    rerenderMounts();
    return {stale: false, report: parsed};
  }

  function enableCache(loader, ownerId) {
    syncOwner(ownerId);
    cacheSource = loader;
  }

  function invalidateCache() {
    if (!cacheSource) return;
    loadSeq += 1;
    reading = false;
    if (lastLoad !== Infinity) lastLoad = 0;
    if (daily) {
      daily = currentReport = null;
      rerenderMounts();
    }
  }

  function sharedCoverage(data, observedDate) {
    const raw = data?.coverage;
    if (data?.shared !== true || !isPlainObject(raw)) return null;
    try {
      assertSafeKeys(raw, 16, '覆盖统计');
    } catch (_) {
      return null;
    }
    if (raw.index !== 'hs300' || !isValidIsoDate(raw.roster_day)) return null;
    if (raw.roster_day !== observedDate) return null;
    if (!Array.isArray(raw.members) || raw.members.length !== 300) return null;
    const seen = new Set();
    for (const c of raw.members) {
      if (typeof c !== 'string' || !/^(sh\.6|sz\.[03]|bj\.[489])\d{5}$/.test(c) || seen.has(c)) return null;
      seen.add(c);
    }
    const rows = data.report?.rows, quality = data.quality;
    if (!Array.isArray(rows) || !Array.isArray(quality) || rows.length > MAX_SHARED_LIMIT
        || rows.length !== quality.length) return null;
    const rowCodes = new Set(rows.map(r => normalizeCode(r?.code, false)));
    const classified = new Set(quality.map(q => q?.code));
    if (rowCodes.has(null) || rowCodes.size !== rows.length || classified.size !== quality.length
        || raw.members.some(c => !rowCodes.has(c)) || rows.some(r => !classified.has(normalizeCode(r.code, false)))) return null;
    const total = raw.members.length;
    const nums = ['prices', 'valuations', 'industries', 'years', 'complete'];
    for (const k of nums) {
      if (!Number.isInteger(raw[k]) || raw[k] < 0 || raw[k] > total) return null;
    }
    if (raw.complete > Math.min(raw.prices, raw.valuations, raw.industries, raw.years)) return null;
    return {
      index: 'hs300',
      memberSet: seen,
      roster_day: raw.roster_day,
      total,
      prices: raw.prices,
      valuations: raw.valuations,
      industries: raw.industries,
      years: raw.years,
      complete: raw.complete,
    };
  }

  async function refreshCache(force = false) {
    if (!cacheSource || reading || (!force && currentReport && !daily)) return;
    const epoch = sessionEpoch, seq = ++loadSeq;
    reading = true;
    try {
      const data = await cacheSource();
      if (epoch !== sessionEpoch || seq !== loadSeq) return;
      if (String(data.owner ?? '') !== String(currentOwner ?? '')) throw new Error('会话已变更');
      const parsed = data.report
        ? validatePayload(data.report, data.shared === true ? MAX_SHARED_LIMIT : MAX_CACHE_LOCAL_LIMIT)
        : null;
      if (!parsed && currentReport && !daily) {
        cacheError = '盘后资料尚未更新，继续显示你选择的文件。';
        return;
      }
      if (force) fileSeq += 1;
      daily = data;
      currentReport = parsed;
      currentFileName = '';
      cacheError = '';
      lastLoad = Date.now();
    } catch (err) {
      if (epoch !== sessionEpoch || seq !== loadSeq) return;
      if (daily) { currentReport = daily = null; }
      cacheError = '未能读取盘后资料，请稍后再试或重新登录。';
    } finally {
      if (epoch === sessionEpoch && seq === loadSeq) {
        reading = false;
        rerenderMounts();
      }
    }
  }

  function createFileControls(doc, mountRec, isLoaded) {
    const wrap = el(doc, 'div', 'ht-actions');
    const input = doc.createElement('input');
    input.type = 'file';
    input.accept = '.html,.htm,text/html';
    input.hidden = true;
    input.setAttribute('data-ht-file', '');
    input.setAttribute('aria-label', '选择本地同花顺离线核对报告 HTML 文件');

    const pickBtn = el(doc, 'button', isLoaded ? 'v2-btn sm' : 'ht-link-btn', isLoaded ? '更换报告' : '加载离线报告');
    pickBtn.type = 'button';
    pickBtn.setAttribute(isLoaded ? 'data-ht-replace' : 'data-ht-load', '');
    pickBtn.onclick = () => input.click();

    input.onchange = async () => {
      const file = input.files && input.files[0];
      input.value = '';
      if (!file || !mounts.has(mountRec) || !isMountAlive(mountRec) || !input.isConnected) return;
      mountRec.lastError = '';
      try {
        const res = await loadFile(file, {ownerId: mountRec.opts.ownerId});
        if (res.stale || !isMountAlive(mountRec)) return;
        mountRec.container.querySelector('[data-ht-replace]')?.focus?.({preventScroll:true});
      } catch (err) {
        if (!isMountAlive(mountRec)) return;
        mountRec.lastError = err && err.message ? String(err.message) : '无法解析所选离线报告';
        if (currentReport) mountRec.lastError += '。仍显示上一份报告。';
        renderMount(mountRec);
      }
    };

    wrap.appendChild(input);
    wrap.appendChild(pickBtn);

    if (cacheSource) {
      const refreshBtn = el(doc,'button','v2-btn sm',daily ? '重新读取' : '查看盘后资料');
      refreshBtn.type = 'button';
      refreshBtn.setAttribute('data-ht-refresh','');
      refreshBtn.onclick = () => { refreshCache(true); };
      wrap.appendChild(refreshBtn);
    }
    if (isLoaded) {
      const removeBtn = el(doc, 'button', 'v2-btn sm', daily ? '暂时隐藏' : '移除');
      removeBtn.type = 'button';
      removeBtn.setAttribute('data-ht-remove', '');
      removeBtn.onclick = () => {
        mountRec.lastError = '';
        const keepOwner = currentOwner, loader = cacheSource, wasDaily = Boolean(daily);
        clear(true);
        currentOwner = keepOwner;
        cacheSource = loader;
        lastLoad = loader ? Infinity : 0;
        rerenderMounts();
        if (typeof mountRec.opts.onMessage === 'function') {
          mountRec.opts.onMessage(wasDaily ? '本标签页已隐藏，观测库保留' : '已移除本地离线报告');
        }
      };
      wrap.appendChild(removeBtn);
    }
    return wrap;
  }

  function appendErrorBanner(doc, parent, message) {
    if (!message) return;
    const p = el(doc, 'p', 'ht-alert', message);
    p.setAttribute('role', 'alert');
    p.setAttribute('data-ht-error', '');
    parent.appendChild(p);
  }

  function renderIdleBar(doc, mountRec, hintText) {
    const bar = el(doc, 'div', 'ht-bar ht-bar-idle');
    bar.appendChild(el(doc, 'span', 'ht-bar-text', hintText));
    bar.appendChild(createFileControls(doc, mountRec, false));
    const items = mountRec.kind === 'watch' ? [mountRec.opts] : mountRec.opts.items || [];
    const codes = [...new Set(items.map(r => normalizeCode(r.code, true)).filter(Boolean))];
    if (codes.length && codes.length <= 10) {
      const help = el(doc, 'details', 'ht-help');
      help.appendChild(el(doc, 'summary', '', '报告从哪来？'));
      help.appendChild(el(doc, 'p', '', '日常看盘无需操作，系统已内置行情与财务评分。仅进阶用户需要对照同花顺本地离线年报时，才需在电脑的观市项目目录运行下面的命令：'));
      help.appendChild(el(doc, 'p', '', '按提示输入同花顺 API Key。只向同花顺查询列出的股票，不发送持仓或金额。'));
      help.appendChild(el(doc, 'code', '', `.venv/bin/python guanshi.py hithink-check --codes ${codes.join(',')} --report "$HOME/guanshi-${codes[0].slice(3)}.html"`));
      help.appendChild(el(doc, 'p', '', '选择生成的 HTML 文件，手机可用电脑传来的原文件。同名文件不会被覆盖，再次生成请换个文件名。报告只在当前标签页使用，刷新后清空。'));
      bar.appendChild(help);
    }
    if (cacheSource && daily && !daily.report) {
      let msg = daily.state ? daily.state.at+' · '+daily.state.note :
        (daily.automatic ? '等待交易日 17:15 后首次更新' : daily.shared ? '尚无盘后资料，请联系管理员' : '本机暂无资料，请先运行 hithink-update');
      if (daily.automatic && daily.health?.retry_at) msg += ' · 预计 '+daily.health.retry_at.slice(11,16)+' 重试';
      if (daily.health?.calls) msg += ` · 今日任务已用 ${daily.health.calls}/${daily.health.limit} 次请求`;
      bar.appendChild(el(doc,'span','ht-bar-text',msg));
    }
    mountRec.container.appendChild(bar);
    appendErrorBanner(doc, mountRec.container, cacheError);
    appendErrorBanner(doc, mountRec.container, mountRec.lastError);
  }

  function buildMetaStrip(doc, report, dateStatus, inSummary = false) {
    const strip = el(doc, 'div', 'ht-meta-strip');
    strip.setAttribute('role', 'status');
    const cov = sharedCoverage(daily, report.observedDate);
    const label = cov
      ? `同花顺 · 收录 ${report.rows.length} 只（沪深300 齐全 ${cov.complete}/${cov.total}）· ${report.observedAt} 采集`
      : `同花顺 · ${report.rows.length} 只 · ${report.observedAt} 采集`;
    const obs = el(doc, 'span', 'ht-obs', label);
    obs.setAttribute('data-ht-observed', report.observedAt);
    strip.appendChild(obs);
    if (!inSummary && dateStatus.kind !== 'same') {
      const badge = el(doc, 'span', 'pill watch', dateStatus.badge);
      badge.setAttribute('data-ht-stale', dateStatus.kind);
      strip.appendChild(badge);
    }
    return strip;
  }

  function ownerDoc(container) {
    return container.ownerDocument || document;
  }

  function updateTonightCardBadges(mountRec, summary) {
    const listRoot = mountRec.opts.cardsRoot;
    if (!listRoot || typeof listRoot.querySelectorAll !== 'function') return;
    const doc = ownerDoc(mountRec.container);
    for (const old of listRoot.querySelectorAll('[data-ht-card-badge]')) {
      old.remove();
    }
    if (!currentReport || !summary) return;
    const byCode = new Map(summary.entries.map(e => [e.code, e]));
    for (const card of listRoot.querySelectorAll('[data-tn-code]')) {
      const canon = normalizeCode(card.getAttribute('data-tn-code') || '', true);
      if (!canon) continue;
      const entry = byCode.get(canon);
      if (!entry) continue;
      const line = el(doc, 'div', 'ht-card-badge');
      line.setAttribute('data-ht-card-badge', canon);
      if (!entry.hit) {
        line.classList.add('is-miss');
        line.textContent = '离线核对：不在报告内';
      } else {
        const r = entry.row;
        const indName = r.industry ? r.industry.name : '行业未知';
        const parts = [`离线核对：${indName}`];
        if (entry.peersInSelection > 1) parts.push(`同业重叠 ${entry.peersInSelection} 只`);
        if (!hasThreeYears(r)) parts.push('年报未齐');
        if (!r.quotes || !r.valuations || r.errors.quotes || r.errors.valuations) parts.push('行情/估值待核');
        else if (r.errors.close || r.errors.snapshot) parts.push('收盘价待核');
        if (r.years.some(y => y.mixed_dates)) parts.push('披露日有差异');
        line.textContent = parts.join(' · ');
      }
      card.appendChild(line);
    }
  }

  function renderTonightMount(mountRec) {
    const container = mountRec.container;
    const doc = ownerDoc(container);
    const opts = mountRec.opts;
    container.replaceChildren();
    container.setAttribute('data-ht-host', 'tonight');

    if (!currentReport) {
      updateTonightCardBadges(mountRec, null);
      renderIdleBar(doc, mountRec, '核对同行与财报 · 文件不上传');
      return;
    }

    const report = currentReport;
    const summary = summarizeSelection(report, opts.items);
    const hits = summary.entries.map(e => e.row).filter(Boolean);
    const dateStatus = batchStatus(report, hits, opts.referenceDate);
    updateTonightCardBadges(mountRec, summary);

    const box = el(doc, 'div', 'ht-tonight-box');
    const head = el(doc, 'div', 'ht-head-row');
    head.appendChild(buildMetaStrip(doc, report, dateStatus));
    head.appendChild(createFileControls(doc, mountRec, true));
    box.appendChild(head);

    if (dateStatus.kind !== 'same') {
      const staleNote = el(doc, 'p', 'ht-note', dateStatus.note);
      staleNote.setAttribute('data-ht-stale', dateStatus.kind);
      box.appendChild(staleNote);
    }

    const sumParts = [];
    if (summary.total === 0) {
      sumParts.push('当前选中 0 只（调整上方预算后自动同步核对）');
    } else {
      sumParts.push(`报告命中 ${summary.matched}/${summary.total} 只`);
      const partial = hits.filter(r => !hasThreeYears(r)).length;
      if (partial) sumParts.push(`年报未齐 ${partial} 只`);
      const priceGap = hits.filter(r => !r.quotes || !r.valuations || r.errors.quotes || r.errors.valuations || r.errors.close || r.errors.snapshot).length;
      if (priceGap) sumParts.push(`价格/估值待核 ${priceGap} 只`);
      if (summary.overlaps.length > 0) {
        const ovTxt = summary.overlaps
          .map(g => `${g.name} ${g.items.length} 只（${g.items.map(i => i.name).join('、')}）`)
          .join('；');
        sumParts.push(`同业重叠：${ovTxt}`);
      } else if (summary.classified > 1) {
        sumParts.push('已识别行业无同业重叠');
      }
      if (summary.unknownIndustry.length > 0) {
        sumParts.push(`行业未知 ${summary.unknownIndustry.length} 只`);
      }
      if (summary.unmatched.length > 0) {
        sumParts.push(`不在报告内 ${summary.unmatched.length} 只`);
      }
    }

    const summaryEl = el(doc, 'p', 'ht-summary-line', sumParts.join(' · '));
    summaryEl.setAttribute('data-ht-tonight-summary', '');
    box.appendChild(summaryEl);

    if (summary.total > 0) {
      const details = el(doc, 'details', 'ht-details');
      details.setAttribute('data-ht-panel', 'tonight');
      details.appendChild(el(doc, 'summary', '', '查看逐股核对结果'));

      const list = el(doc, 'ul', 'ht-check-list');
      for (const entry of summary.entries) {
        const li = el(doc, 'li', 'ht-check-item');
        li.setAttribute('data-ht-code', entry.code);
        const link = el(doc, 'a', 'ht-stock-link', `${entry.name} (${entry.code})`);
        link.href = `#watch?code=${encodeURIComponent(entry.code)}&focus=financials`;
        li.appendChild(link);
        if (!entry.hit) {
          const miss = el(doc, 'span', 'pill neutral', '不在报告内');
          miss.setAttribute('data-ht-miss', '');
          li.appendChild(miss);
        } else {
          const r = entry.row;
          const ind = el(doc, 'span', r.industry ? 'board-tag' : 'pill watch', r.industry ? r.industry.name : '行业未知');
          li.appendChild(ind);
          const completeYears = r.years.filter(y => y.complete).length;
          const meta = [`核心字段齐备 ${completeYears}/3 年`];
          if (entry.peersInSelection > 1) meta.push(`与本批另 ${entry.peersInSelection - 1} 只同业`);
          if (r.years.some(y => y.mixed_dates)) meta.push('披露日有差异');
          if (r.errors.notices && !r.notices.length) meta.push(`公告：${r.errors.notices}`);
          li.appendChild(el(doc, 'span', 'ht-item-meta', meta.join(' · ')));
        }
        list.appendChild(li);
      }
      details.appendChild(list);
      box.appendChild(details);
    }

    appendErrorBanner(doc, box, mountRec.lastError || cacheError);
    container.appendChild(box);
    if (daily && typeof HithinkResearch !== 'undefined') HithinkResearch.tonight(box, daily, report, opts);
  }

  function renderWatchMount(mountRec) {
    const container = mountRec.container;
    const doc = ownerDoc(container);
    const opts = mountRec.opts;
    container.replaceChildren();
    container.setAttribute('data-ht-host', 'watch');

    // 历史详情 / 过去日期严禁关联当下离线报告，防止用最新行业或更正财报回填历史。
    if (opts.isHistorical) {
      if (currentReport) {
        const guard = el(doc, 'div', 'v2-card ht-card ht-guard');
        guard.setAttribute('data-ht-historical-block', '');
        const msg = el(
          doc,
          'p',
          'ht-note',
          `查看 ${opts.requestedDate || '历史'} 记录时隐藏本机报告。回到最新行情可继续核对。`,
        );
        guard.appendChild(msg);
        container.appendChild(guard);
      }
      return;
    }

    if (!currentReport) {
      renderIdleBar(doc, mountRec, '同花顺财报 · 文件不上传');
      return;
    }

    const report = currentReport;
    const canon = normalizeCode(String(opts.code || ''), true);
    const row = canon ? (report.byCode.get(canon) || null) : null;
    const dateStatus = batchStatus(report, row ? [row] : [], opts.referenceDate);

    if (!row) {
      const card = el(doc, 'div', 'v2-card ht-card');
      const head = el(doc, 'div', 'ht-head-row');
      head.appendChild(buildMetaStrip(doc, report, dateStatus));
      head.appendChild(createFileControls(doc, mountRec, true));
      card.appendChild(head);
      const stockLabel = opts.name ? `${opts.name}（${opts.code || ''}）` : String(opts.code || '当前标的');
      const miss = el(doc, 'p', 'ht-miss-line', `${stockLabel} 不在本次本地离线报告内。请换一份含该股的报告。`);
      miss.setAttribute('data-ht-miss', '');
      miss.tabIndex = -1;
      card.appendChild(miss);
      appendErrorBanner(doc, card, mountRec.lastError || cacheError);
      container.appendChild(card);
      return;
    }

    const details = el(doc, 'details', 'v2-card ht-card ht-watch-details');
    details.open = true;
    details.setAttribute('data-ht-panel', 'watch');
    details.setAttribute('data-ht-code', row.canonCode);

    const indLabel = row.industry ? row.industry.name : '行业未知';
    const peers = row.industry ? (report.byIndustry.get(row.industry.code) || []) : [];
    const mixedYears = row.years.filter(y => y.mixed_dates);

    const summary = el(doc, 'summary', 'ht-watch-summary');
    summary.appendChild(el(doc, 'strong', '', `财报核对 · ${row.name}`));
    const indTag = el(doc, 'span', row.industry ? 'board-tag' : 'pill watch', indLabel);
    indTag.setAttribute('data-ht-industry', indLabel);
    summary.appendChild(indTag);
    const sumBadge = el(doc, 'span', dateStatus.kind === 'same' ? 'pill neutral' : 'pill watch', dateStatus.badge);
    if (dateStatus.kind !== 'same') sumBadge.setAttribute('data-ht-stale', dateStatus.kind);
    summary.appendChild(sumBadge);
    if (mixedYears.length > 0) {
      summary.appendChild(el(doc, 'span', 'pill watch', '披露日有差异'));
    }
    details.appendChild(summary);

    const body = el(doc, 'div', 'ht-watch-body');
    const head = el(doc, 'div', 'ht-head-row');
    head.appendChild(buildMetaStrip(doc, report, dateStatus, true));
    head.appendChild(createFileControls(doc, mountRec, true));
    body.appendChild(head);

    if (dateStatus.kind !== 'same') {
      const staleNote = el(doc, 'p', 'ht-note', dateStatus.note);
      staleNote.setAttribute('data-ht-stale', dateStatus.kind);
      body.appendChild(staleNote);
    }

    const refDay = isValidIsoDate(opts.referenceDate) ? opts.referenceDate : shanghaiToday();
    if (daily && typeof HithinkResearch !== 'undefined'
        && (dateStatus.kind === 'same' || (dateStatus.kind === 'mixed' && report.observedDate === refDay))) {
      HithinkResearch.watch(body, daily, canon);
    }
    const stampRow = el(doc, 'div', 'ht-stamps');
    stampRow.appendChild(el(doc, 'span', '', `行情批次：${row.quotes?.timestamp || '未采集/未知'}`));
    stampRow.appendChild(el(doc, 'span', '', `估值批次：${row.valuations?.timestamp || '未采集/未知'}`));
    if (row.industry_as_of || row.years_as_of) {
      stampRow.appendChild(el(doc, 'span', '', `行业核对 ${row.industry_as_of || '待核'}`));
      stampRow.appendChild(el(doc, 'span', '', `年报核对 ${row.years_as_of || '待核'}`));
    }
    body.appendChild(stampRow);

    // 估值四宫格（缺失显 —，非 0）
    const valGrid = el(doc, 'div', 'ht-metrics');
    valGrid.setAttribute('data-ht-section', 'valuations');
    const v = row.valuations || {};
    for (const [label, val] of [
      ['市盈率 TTM', v.pe_ttm],
      ['市净率 MRQ', v.pb_mrq],
      ['市销率 TTM', v.ps_ttm],
      ['市现率 TTM', v.pcf_ttm],
    ]) {
      const cell = el(doc, 'div', 'ht-metric-cell');
      cell.appendChild(el(doc, 'span', '', label));
      cell.appendChild(el(doc, 'strong', '', formatNumber(val, 2)));
      valGrid.appendChild(cell);
    }
    body.appendChild(valGrid);
    body.appendChild(el(doc, 'p', 'ht-sub-hint', 'TTM 看过去十二个月，MRQ 看最近一季。与看盘页动态市盈率的计算口径不同。'));

    // 展示除公告外的采集缺口说明（公告未采集/错误在公告区集中呈现）
    for (const key of Object.keys(row.errors)) {
      if (key === 'notices') continue;
      const lbl = report.labels[key] || DEFAULT_LABELS[key] || key;
      body.appendChild(el(doc, 'p', 'ht-note', `${lbl}：${row.errors[key]}`));
    }

    // 同行估值比较（原生折叠）
    const peerSection = el(doc, 'details', 'ht-sub-details');
    peerSection.setAttribute('data-ht-section', 'peers');
    if (peers.length > 1) {
      peerSection.open = peers.length <= 3;
      peerSection.appendChild(el(doc, 'summary', '', `${indLabel} · 同行估值（本期 ${peers.length} 只，含本股）`));
      appendTable(
        doc,
        peerSection,
        ['样本', '市盈率', '市净率', '市销率', '市现率'],
        peers.map(p => {
          let labelCell;
          if (p.canonCode === row.canonCode) {
            labelCell = el(doc, 'strong', '', `${p.name}（当前）`);
          } else {
            labelCell = el(doc, 'a', 'ht-stock-link', p.name);
            labelCell.href = `#watch?code=${encodeURIComponent(p.canonCode)}&focus=financials`;
          }
          const pv = p.valuations || {};
          if (p.errors.valuations || !pv.timestamp || pv.timestamp !== v.timestamp) {
            const when = pv.timestamp || '时间未知';
            labelCell.appendChild(el(doc, 'small', 'ht-peer-time', `估值待核 · ${when}`));
          }
          return {
            __active: p.canonCode === row.canonCode,
            cells: [
              labelCell,
              formatNumber(pv.pe_ttm, 2),
              formatNumber(pv.pb_mrq, 2),
              formatNumber(pv.ps_ttm, 2),
              formatNumber(pv.pcf_ttm, 2),
            ],
          };
        }),
      );
      peerSection.appendChild(el(doc, 'p', 'ht-sub-hint', '本表列出本次报告中的同行业股票。只比较同批次数据，负市盈率表示亏损。'));
    } else {
      peerSection.appendChild(
        el(doc, 'summary', '', row.industry ? `${indLabel} · 报告内暂无其他同行样本` : '行业未知 · 无法匹配同行估值'),
      );
      peerSection.appendChild(
        el(doc, 'p', 'ht-sub-hint', row.industry ? '本次离线报告该行业仅包含当前 1 只标的。' : '当前标的未识别到唯一行业，暂不能进行同行比较。'),
      );
    }
    body.appendChild(peerSection);

    // 三年合并净利润与经营现金流（金额缺失非 0 + 银行/金融特殊说明）
    const yearsBox = el(doc, 'div', 'ht-block');
    yearsBox.setAttribute('data-ht-section', 'years');
    const yHead = el(doc, 'div', 'ht-block-head');
    yHead.appendChild(el(doc, 'h3', '', '三年合并年报 · 净利润与经营现金流'));
    yHead.appendChild(el(doc, 'span', 'ht-sub-hint', '单位 亿元 · 小额标元 · — 表示缺失'));
    yearsBox.appendChild(yHead);

    if (row.years.length > 0) {
      const bank = isBankOrFinance(row);
      if (bank) {
        const bankNote = el(
          doc,
          'p',
          'ht-note',
          '金融企业（银行/保险/证券等）的经营现金流受存贷款、同业或投资业务影响，不能套用一般企业的利润现金比。',
        );
        bankNote.setAttribute('data-ht-bank-note', '');
        yearsBox.appendChild(bankNote);
      } else {
        const latest = row.years[0];
        if (row.industry && latest.complete) {
          const gap = latest.act_cash_flow_net - latest.net_profit;
          const phrase = Math.abs(gap) < 500000
            ? '两项金额相近'
            : `经营现金流净额比合并净利润${gap > 0 ? '多 ' : '少 '}${formatYi(Math.abs(gap))} 亿元`;
          yearsBox.appendChild(el(doc, 'p', 'ht-sub-hint', `${latest.period.slice(0, 4)} 年${phrase}，可结合应收账款及往年变化核对。`));
        }
      }

      const finiteVals = [];
      for (const y of row.years) {
        if (y.net_profit !== null) finiteVals.push(Math.abs(y.net_profit));
        if (y.act_cash_flow_net !== null) finiteVals.push(Math.abs(y.act_cash_flow_net));
      }
      const scale = Math.max(1, ...finiteVals);

      const legend = el(doc, 'div', 'ht-legend');
      legend.appendChild(el(doc, 'span', 'ht-lg-profit', '合并净利润'));
      legend.appendChild(el(doc, 'span', 'ht-lg-cash', '经营现金流净额'));
      legend.appendChild(el(doc, 'span', 'ht-sub-hint', '条长按绝对值'));
      yearsBox.appendChild(legend);

      for (const y of row.years) {
        const pair = el(doc, 'div', 'ht-pair');
        pair.setAttribute('data-ht-year', y.period.slice(0, 4));
        pair.appendChild(el(doc, 'b', '', y.period.slice(0, 4)));
        for (const [idx, field] of ['net_profit', 'act_cash_flow_net'].entries()) {
          const val = y[field];
          const track = el(doc, 'div', 'ht-track');
          const bar = el(doc, 'i', idx ? 'ht-fill ht-fill-cash' : 'ht-fill ht-fill-profit');
          bar.style.width = val === null ? '0%' : `${Math.min(100, (Math.abs(val) / scale) * 100)}%`;
          track.appendChild(bar);
          const numEl = el(doc, 'strong', val !== null && val < 0 ? 'down' : (val === null ? 'ht-missing' : ''), formatYi(val));
          numEl.setAttribute('data-ht-field', field);
          pair.appendChild(track);
          pair.appendChild(numEl);
        }
        yearsBox.appendChild(pair);
      }

      if (mixedYears.length > 0) {
        const mixNote = el(
          doc,
          'p',
          'ht-note',
          `${mixedYears.map(y => y.period.slice(0, 4)).join('、')} 年三张报表的披露日期不同，可能包含后续更正，不能据此重建历史持仓。`,
        );
        mixNote.setAttribute('data-ht-mixed-dates', '');
        yearsBox.appendChild(mixNote);
      }

      const dateDetails = el(doc, 'details', 'ht-sub-details');
      dateDetails.setAttribute('data-ht-section', 'dates');
      if (mixedYears.length > 0) dateDetails.open = true;
      dateDetails.appendChild(el(doc, 'summary', '', '核对各张报表的披露日'));
      appendTable(
        doc,
        dateDetails,
        ['报告期', '利润表', '资产负债表', '现金流量表'],
        row.years.map(y => [y.period.slice(0, 4), y.dates[0] || '—', y.dates[1] || '—', y.dates[2] || '—']),
      );
      yearsBox.appendChild(dateDetails);

      const extraDetails = el(doc, 'details', 'ht-sub-details');
      extraDetails.setAttribute('data-ht-section', 'extra-years');
      extraDetails.appendChild(el(doc, 'summary', '', '查看收入、归母利润与资产负债'));
      appendTable(
        doc,
        extraDetails,
        ['年报', '营收', '归母利润', '应收账款', '总资产', '总负债'],
        row.years.map(y => [
          y.period.slice(0, 4),
          formatYi(y.operating_income),
          formatYi(y.parent_holder_net_profit),
          formatYi(y.accounts_receivable),
          formatYi(y.assets_total),
          formatYi(y.total_debt),
        ]),
      );
      yearsBox.appendChild(extraDetails);
    } else {
      yearsBox.appendChild(el(doc, 'p', 'ht-sub-hint', '本次报告暂无可核对的年报记录。'));
    }
    body.appendChild(yearsBox);

    // 近期公告（支持 30 股未采集公告，URL 严格官方规则校验）
    const noticeBox = el(doc, 'details', 'ht-sub-details');
    noticeBox.setAttribute('data-ht-section', 'notices');
    noticeBox.open = true;
    const noticeCountTxt = row.notices.length
      ? `同花顺公告（${row.notices.length} 条）`
      : (row.errors.notices ? '同花顺公告（未采集）' : '同花顺公告（0 条）');
    noticeBox.appendChild(el(doc, 'summary', '', noticeCountTxt));

    if (row.notices.length > 0) {
      const nList = el(doc, 'div', 'ht-notice-list');
      for (const item of row.notices) {
        const line = el(doc, 'div', 'ht-notice-item');
        line.appendChild(el(doc, 'span', 'ht-notice-date', item.date));
        if (item.url) {
          const a = el(doc, 'a', 'ht-notice-link', item.title);
          a.href = item.url;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          a.setAttribute('data-ht-notice-link', '');
          line.appendChild(a);
        } else {
          line.appendChild(el(doc, 'span', 'ht-notice-text', item.title));
        }
        nList.appendChild(line);
      }
      noticeBox.appendChild(nList);
      if (row.errors.notices) {
        const warnP = el(doc, 'p', 'ht-note', `公告补充提示：${row.errors.notices}`);
        warnP.setAttribute('data-ht-notice-status', 'partial');
        noticeBox.appendChild(warnP);
      }
      noticeBox.appendChild(el(doc, 'p', 'ht-sub-hint', '仅列报告生成时返回的前两条，范围与看盘页的公告核查不同。'));
    } else if (row.errors.notices) {
      const statusP = el(doc, 'p', 'ht-note', `公告状态：${row.errors.notices}`);
      statusP.setAttribute('data-ht-notice-status', 'uncollected');
      noticeBox.appendChild(statusP);
    } else {
      const statusP = el(doc, 'p', 'ht-sub-hint', '查询范围内没有公告记录。');
      statusP.setAttribute('data-ht-notice-status', 'empty');
      noticeBox.appendChild(statusP);
    }
    body.appendChild(noticeBox);

    appendErrorBanner(doc, body, mountRec.lastError || cacheError);
    details.appendChild(body);
    container.appendChild(details);
  }

  function isMountAlive(rec) {
    if (!rec || !rec.container) return false;
    if (rec.container.isConnected === false) return false;
    if (typeof rec.opts.isActive === 'function' && !rec.opts.isActive()) return false;
    return true;
  }

  function renderMount(rec) {
    if (!isMountAlive(rec)) {
      mounts.delete(rec);
      return;
    }
    if (rec.kind === 'tonight') renderTonightMount(rec);
    else if (rec.kind === 'watch') renderWatchMount(rec);
  }

  function rerenderMounts() {
    for (const rec of Array.from(mounts)) {
      if (!isMountAlive(rec)) {
        mounts.delete(rec);
        continue;
      }
      renderMount(rec);
    }
  }

  function upsertMount(kind, container, opts) {
    if (!container) return null;
    if (opts && opts.ownerId !== undefined) syncOwner(opts.ownerId);
    for (const existing of Array.from(mounts)) {
      if (existing.container === container || !isMountAlive(existing)) {
        mounts.delete(existing);
      }
    }
    const rec = {kind, container, opts: opts || {}, lastError: ''};
    mounts.add(rec);
    const shouldLoad = Date.now() - lastLoad > (kind === 'tonight' ? 10000 : 300000);
    if (cacheSource && shouldLoad && !rec.opts.isHistorical && lastLoad !== Infinity) refreshCache();
    renderMount(rec);
    return rec;
  }

  function mountTonight(container, opts) {
    return upsertMount('tonight', container, opts);
  }

  function mountWatch(container, opts) {
    return upsertMount('watch', container, opts);
  }

  return {
    OPEN_TAG,
    CLOSE_TAG,
    MAX_LIMIT,
    OFFICIAL_NOTICE_URL_RE,
    normalizeCode,
    toThsCode,
    isOfficialNoticeUrl,
    extractJsonFromHtml,
    validatePayload,
    parseReportHtml,
    formatNumber,
    formatYi,
    compareReportDate,
    summarizeSelection,
    isBankOrFinance,
    getReport: () => currentReport,
    getFileName: () => currentFileName,
    loadHtmlText,
    loadFile,
    enableCache,
    invalidateCache,
    sharedCoverage,
    refreshCache,
    clear,
    mountTonight,
    mountWatch,
  };
})();

if (typeof module === 'object' && module.exports) {
  module.exports = HithinkView;
}
