(function (root) {
  'use strict';
  let loaded = null;
  let view = 0;

  function validate(data, day) {
    const q = root.Quant;
    if (data === null || typeof data !== 'object' || Array.isArray(data) || data.version !== 1) {
      throw new RangeError('文件格式或版本不匹配。请导入笔记本最后一格生成的 challenger.json。');
    }
    if (data.horizon !== 20) throw new RangeError('此处仅比较预测期为 20 个交易日的中线模型。');
    const dateIndex = key => {
      const index = q.dates.indexOf(data[key]);
      if (index < 0) throw new RangeError(key + ' 必须是当前演示数据中的交易日期。');
      return index;
    };
    const asOf = dateIndex('asOf'), trainEnd = dateIndex('trainEnd'), testStart = dateIndex('testStart');
    if (asOf > day) throw new RangeError('文件截止日超过当前模拟日期。请先将模拟日期推进至 ' + data.asOf + '。');
    if (trainEnd >= testStart || testStart + data.horizon + 1 > asOf) {
      throw new RangeError('训练与验证日期冲突。最后一个训练标签须在验证开始前兑现，验证期需覆盖完整的 20 日预测。');
    }
    // 训练样本必须先有20日历史，再等到后续第21日开盘的目标揭晓。
    const capacity = (trainEnd - 20 - data.horizon) * q.stocks.length;
    if (asOf < 159 || !Number.isSafeInteger(data.samples) || data.samples < 1 || data.samples > capacity) {
      throw new RangeError('训练样本数与该文件覆盖的演示交易日期不符。');
    }
    if (!Array.isArray(data.entries)) throw new RangeError('文件缺少候选列表 entries。');
    const eligible = new Set(q.stocks.filter(s => q.bar(s.id, asOf).tradable).map(s => s.id));
    const seen = new Set();
    for (const row of data.entries) {
      if (!row || !eligible.has(row.id)) throw new RangeError('候选包含股票池外或当日停牌的股票。');
      if (seen.has(row.id)) throw new RangeError('候选股票 ' + row.id + ' 重复出现。');
      if (!Number.isFinite(row.predictedRelativeReturn) || !Number.isFinite(row.predictedRelativeReturn * 100)) {
        throw new RangeError('候选 ' + row.id + ' 的预测值应为有限的小数。');
      }
      seen.add(row.id);
    }
    if (seen.size !== eligible.size) throw new RangeError('候选列表不完整。请导入包含当日全部可交易样本的原始导出文件。');
    return asOf;
  }

  function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    if (className) el.className = className;
    return el;
  }

  const percent = new Intl.NumberFormat('zh-CN', {style:'percent', minimumFractionDigits:2, maximumFractionDigits:2, signDisplay:'exceptZero'});
  function show(out, data, asOf, day) {
    const q = root.Quant;
    const ranked = data.entries.slice().sort((a,b) => b.predictedRelativeReturn - a.predictedRelativeReturn || a.id.localeCompare(b.id));
    const builtin = q.rank('medium',asOf,'model');
    const results = new Map(ranked.map((r,i) => [r.id,{rank:i+1,score:r.predictedRelativeReturn}]));
    const order = ranked.map(r => r.id).concat(builtin.filter(r => !results.has(r.id)).map(r => r.id));
    const heading = node('h3', (day === asOf ? '当前模拟日' : '历史模拟日') + '对照 · ' + data.asOf);
    const meta = node('p','自训样本 ' + data.samples.toLocaleString('zh-CN') + ' 个股票日，训练标签截至 ' + data.trainEnd +
      '，验证从 ' + data.testStart + ' 开始。', 'subtle');
    const note = node('p');
    note.append(node('strong','先比名次。'),' 自训模型以全池价格表现为基准，内置模型以目标时段可成交的样本为基准。两列预测值的差额不能视为收益优势。');
    const scroll = node('div',undefined,'ds-compare-scroll');
    scroll.tabIndex=0;scroll.setAttribute('role','region');scroll.setAttribute('aria-label','模型排名对照');
    const table = node('table',undefined,'ds-compare');
    table.setAttribute('aria-label',data.asOf + ' 自训与内置模型的同日中线排名');
    const labels = ['虚构股票','自训名次','自训预测','内置名次','内置预测'];
    const headRow = table.createTHead().insertRow();
    labels.forEach(label => {
      const th=node('th',label);th.scope='col';headRow.append(th);
    });
    const body = table.createTBody();
    for (const id of order) {
      const external = results.get(id), index = builtin.findIndex(r => r.id === id);
      const stock = q.stocks.find(s => s.id === id);
      const fields = [stock.name + ' · ' + id,external ? String(external.rank) : '停牌',external ? percent.format(external.score) : '—',
        String(index + 1),percent.format(builtin[index].expected)];
      const row = body.insertRow();
      fields.forEach(field => {
        const cell = row.insertCell();
        cell.textContent=field;
      });
    }
    scroll.append(table);
    out.replaceChildren(heading,meta,note,scroll);
  }

  function render(container,context) {
    const currentView = ++view;
    let attempt = 0;
    const heading = node('h3','导入训练结果');
    const intro = node('p','选择笔记本生成的 challenger.json，核对自训模型与内置模型的中期排名。');
    const file = node('input');file.type='file';file.accept='.json,application/json';file.hidden=true;
    const button = node('button','选择模型文件','btn');button.type='button';
    button.addEventListener('click',() => file.click());
    const status = node('p',undefined,'ds-status');status.setAttribute('role','status');
    const results = node('div',undefined,'ds-results');
    container.replaceChildren(heading,intro,button,file,status,results);
    if (loaded) {
      const index = root.Quant.dates.indexOf(loaded.asOf);
      if (index <= context.day) show(results,loaded,index,context.day);
      else status.textContent='已导入的模型日期晚于当前模拟日。';
    }
    file.addEventListener('change',async () => {
      const item = file.files[0];
      if (!item) return;
      const revision = ++attempt;
      file.value='';
      results.replaceChildren();
      loaded=null;
      delete status.dataset.state;
      status.textContent='正在读取本地模型文件…';
      let data, asOf;
      try {
        if (item.size > 65536) throw new RangeError('文件超过 64 KB。请选择笔记本生成的模型摘要。');
        data=JSON.parse(await item.text());
        asOf=validate(data,context.day);
      } catch (error) {
        if (revision !== attempt || currentView !== view || !container.isConnected) return;
        status.dataset.state='error';
        if (error instanceof SyntaxError) status.textContent='导入失败。文件不是有效的 JSON。';
        else if (error instanceof RangeError || error instanceof DOMException) status.textContent='导入失败。' + error.message;
        else throw error;
        return;
      }
      if (revision !== attempt || currentView !== view || !container.isConnected) return;
      loaded=data;
      status.textContent='已在此设备读取文件。';
      show(results,data,asOf,context.day);
    });
  }
  root.Challenger=Object.freeze({render});
})(globalThis);
