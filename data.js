(() => {
  'use strict';
  function download(day) {
    const fields=['date','id','open','high','low','close','volume','tradable','reported','growth','cashConversion','debtRatio','buyable','sellable'];
    const rows=[fields.join(',')];
    for(let t=0;t<=day;t++){
      for(const stock of Quant.stocks){
        const b=Quant.bar(stock.id,t),f=Quant.fundamentals(stock.id,t);
        rows.push([Quant.dates[t],stock.id,b.open,b.high,b.low,b.close,b.volume,Number(b.tradable),f?.reported,f?.growth,f?.cashConversion,f?.debtRatio,Number(b.buyable),Number(b.sellable)].join(','));
      }
    }
    const link=document.createElement('a');const url=URL.createObjectURL(new Blob([rows.join('\n')+'\n'],{type:'text/csv;charset=utf-8'}));link.href=url;link.download='market-panel.csv';document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),10000);
  }
  function render(out,c){
    const info=Quant.modelInfo('medium'),n=Quant.stocks.length,rows=n*(c.day+1),date=Quant.dates[c.day];

    const periods=Object.entries({short:'短期',medium:'中期',long:'长期'}).map(([key,label])=>`
      <tr><th scope="row">${label}<small>${Quant.horizons[key]} 日</small></th><td>${Quant.modelInfo(key).features.join('、')}</td></tr>`).join('');
    out.innerHTML=`<div class="ds-page">
      <section class="ds-scope" aria-labelledby="ds-scope-title">
        <div class="ds-coverage"><h2 id="ds-scope-title">模拟数据覆盖</h2><p><time>${Quant.dates[0]}</time> 至 <time>${date}</time></p></div>
        <dl class="ds-metrics"><div><dt>虚构股票</dt><dd>${n}<small>只</small></dd></div>
          <div><dt>演示交易日</dt><dd>${(c.day+1).toLocaleString('zh-CN')}<small>日</small></dd></div>
          <div><dt>日线记录</dt><dd>${rows.toLocaleString('zh-CN')}<small>行</small></dd></div></dl>
      </section>
      <div class="ds-columns"><section class="panel ds-workflow">
        <h2>训练自己的中期模型</h2>
        <p class="ds-intro">把当前样本带去 Colab，训练一个 20 日模型，再回来对照同日排名。</p>
        <ol class="ds-steps">
          <li><h3>下载数据与笔记本</h3><p>CSV 截至 ${date}。推进模拟日期后，可以重新导出。</p>
            <div class="ds-actions"><button type="button" class="btn primary" data-csv>导出训练 CSV</button><a class="btn" href="colab_challenger.ipynb" download>下载实验笔记本</a></div></li>
          <li><h3>在 Colab 运行实验</h3><p>打开「文件 → 上传笔记本」，运行单元格，按提示上传 <code>market-panel.csv</code>。</p>
            <a class="ds-link" href="https://colab.research.google.com/" target="_blank" rel="noreferrer">打开 Google Colab <span aria-hidden="true">↗</span></a></li>
          <li data-challenger></li>
        </ol>
      </section>
      <div class="ds-reference">
        <section class="panel ds-method"><h2>模型使用哪些指标</h2>
          <table><thead><tr><th scope="col">观察期</th><th scope="col">预测相对收益的依据</th></tr></thead><tbody>${periods}</tbody></table>
          <p>内置岭回归的训练区间为 ${info.trainStart} 至 ${info.trainEnd}，只使用已走完整个观察期的样本。</p>
          <button class="ds-link" type="button" data-lab>查看策略回测 <span aria-hidden="true">→</span></button>
        </section>
        <section class="panel ds-source"><h2>数据口径</h2>
          <dl><dt>行情</dt><dd>开盘、最高、最低、收盘、成交量和可交易方向。演示日历按工作日生成。</dd>
          <dt>财务披露</dt><dd>经营指标从模拟披露日开始可见，首次披露前留空。</dd>
          <dt>样本范围</dt><dd>固定虚构股票池，真实行情、公告及退市样本尚未接入。</dd></dl>
        </section>
      </div></div></div>`;
    Challenger.render(out.querySelector('[data-challenger]'),c);
    out.querySelector('[data-csv]').onclick=()=>{download(c.day);c.toast('已生成 '+rows.toLocaleString('zh-CN')+' 行模拟行情。');};
    out.querySelector('[data-lab]').onclick=()=>c.navigate('lab');
  }
  window.DataPage={render};
})();
