(() => {
  'use strict';
  const termNames = {short:'短线',medium:'中线',long:'长线'};
  const terms = Object.fromEntries(Object.entries(termNames).map(([h,name])=>[h,name+' · '+Quant.horizons[h]+' 日']));
  const methods = {model:'预测模型',rule:'透明规则'};
  const chartColors = {model:'#80adff',rule:'#f4bd72',benchmark:'#b7c5de'};
  const names = {...methods,benchmark:'等额买入持有'};
  const formatReturn = value => (value > 0 ? '+' : '') + (value * 100).toFixed(2) + '%';
  const dateText = date => date.replace(/-/g,'.');
  let applied = null;
  let drafts = null;
  let screenDay = -1;
  let observer;
  let lastTerm;
  let lastMethod;
  let pendingPreset;
  let displayCount = 10;

  function options(entries, current) {
    return entries.map(([value, label]) => '<option value="' + value + '"' + (String(value) === String(current) ? ' selected' : '') + '>' + label + '</option>').join('');
  }

  function outcomeClass(value) {
    return value>0?'ql-up':value<0?'ql-down':'';
  }

  function sampleText(horizon, summary) {
    return '测试区间内每 '+Quant.horizons[horizon]+' 日选一次股，共 '+summary.scheduled+' 期。'+
      summary.completed+' 期已走完整个观察期，'+summary.pending+' 期尚未到期。'+
      (summary.noCandidate?'其中 '+summary.noCandidate+' 期没有符合条件的股票。':'');
  }

  function curveChart(host, dates, series, primary) {
    const svg = host.querySelector('svg');
    const readout = host.querySelector('.ql-readout');
    let width, height, pad, stepX, low, high;
    let index = dates.length - 1;
    function y(value) { return pad.top + (high - value) / (high - low) * (height-pad.top-pad.bottom); }
    function x(i) { return pad.left + i * stepX; }

    function highlight(i) {
      index = Math.max(0, Math.min(dates.length-1, i));
      const px=x(index);
      const tracking = svg.querySelector('.ql-tracking');
      tracking.replaceChildren();
      const line = document.createElementNS(svg.namespaceURI,'line');
      Object.entries({x1:px,x2:px,y1:pad.top,y2:height-pad.bottom,stroke:'#9eb0cf','stroke-dasharray':'3 4'}).forEach(([k,v])=>line.setAttribute(k,v));
      tracking.append(line);
      Object.keys(series).forEach(key => {
        const dot = document.createElementNS(svg.namespaceURI,'circle');
        Object.entries({cx:px,cy:y(series[key][index]),r:3.4,fill:chartColors[key],stroke:'#172642','stroke-width':1.5}).forEach(([k,v])=>dot.setAttribute(k,v));
        tracking.append(dot);
      });
      readout.innerHTML='<strong>'+dateText(dates[index])+'</strong>'+Object.entries(series).map(([key,values])=>'<span><i style="--series:'+chartColors[key]+'"></i>'+names[key]+' <b>'+values[index].toFixed(3)+'</b></span>').join('');
      svg.setAttribute('aria-valuetext',readout.textContent);
      svg.setAttribute('aria-valuenow',index);
    }

    function paint() {
      width = Math.max(225,host.clientWidth);
      height=width<480?185:222;
      pad={top:16,left:41,right:11,bottom:30};
      const all=Object.values(series).flat();
      let rawLow=Math.min(...all,1),rawHigh=Math.max(...all,1);
      const variation=Math.max(0.016,rawHigh-rawLow);
      low=rawLow-variation*0.08; high=rawHigh+variation*0.08;
      stepX=(width-pad.left-pad.right)/Math.max(1,dates.length-1);
      svg.setAttribute('viewBox','0 0 '+width+' '+height);
      svg.setAttribute('height',height);
      const ticks=Array.from({length:5},(_,i)=>{
        const value=high-(high-low)*i/4, yy=y(value);
        return '<line x1="'+pad.left+'" y1="'+yy+'" x2="'+(width-pad.right)+'" y2="'+yy+'" class="ql-grid"/><text x="'+(pad.left-7)+'" y="'+(yy+4)+'" text-anchor="end">'+value.toFixed(2)+'</text>';
      }).join('');
      const labelCount=width<480?3:5;
      const labels=Array.from({length:labelCount},(_,i)=>{
        const idx=Math.round((dates.length-1)*i/(labelCount-1));
        return '<text x="'+x(idx)+'" y="'+(height-6)+'" text-anchor="'+(i===0?'start':i===labelCount-1?'end':'middle')+'">'+(width<480?dates[idx].slice(2):dates[idx]).replace(/-/g,'.')+'</text>';
      }).join('');
      const paths=['benchmark',primary==='model'?'rule':'model',primary].map(key=>{
        const pts=series[key].map((v,i)=>(i?'L':'M')+x(i).toFixed(1)+','+y(v).toFixed(1)).join(' ');
        return '<path d="'+pts+'" stroke="'+chartColors[key]+'" stroke-width="'+(key===primary?2.8:1.7)+'" '+(key==='benchmark'?'stroke-dasharray="4 3"':'')+' fill="none" stroke-linejoin="round"/>';
      }).join('');
      svg.innerHTML=ticks+labels+paths+'<g class="ql-tracking"></g>';
      highlight(index);
    }
    paint();
    svg.onpointermove = e=>{
      const bounds=svg.getBoundingClientRect();
      highlight(Math.round(((e.clientX-bounds.left)*width/bounds.width-pad.left)/stepX));
    };
    svg.onkeydown = e=>{
      const actions={ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:dates.length-1};
      if(Object.hasOwn(actions,e.key)) {e.preventDefault();highlight(actions[e.key]);}
    };
    observer=new ResizeObserver(()=>{
      if(!host.isConnected)observer.disconnect();
      else if(Math.max(225,host.clientWidth)!==width)requestAnimationFrame(()=>{if(host.isConnected)paint();});
    });
    observer.observe(host);
  }

  function render(container,context) {
    if(observer)observer.disconnect();
    if(pendingPreset) {
      applied=pendingPreset; drafts={...applied}; pendingPreset=null; displayCount=10;
    } else if(!applied || lastTerm!==context.horizon || lastMethod!==context.method) {
      applied={horizon:context.horizon,method:context.method,count:3,fee:10};
      drafts={...applied};
    }
    lastTerm=context.horizon;
    lastMethod=context.method;
    if(screenDay!==context.day){displayCount=10;screenDay=context.day;}
    const run=Quant.backtest(applied.horizon,context.day,applied.method,applied.count,applied.fee);
    const model=applied.method==='model'?run:Quant.backtest(applied.horizon,context.day,'model',applied.count,applied.fee);
    const series={model:model.equity,rule:run.rule,benchmark:run.benchmark};
    const excess=run.totalReturn-(run.benchmark.at(-1)-1);
    const trades=run.ledger.slice().reverse();
    const info=Quant.modelInfo(applied.horizon);
    const allocationRows=[1,3,5].map(count=>{
      const comparison=count===applied.count?run:Quant.backtest(applied.horizon,context.day,applied.method,count,applied.fee);
      return '<tr class="'+(count===applied.count?'ql-chosen':'')+'"><th scope="row">'+(count===1?'只取首位':'最多持有 '+count+' 只')+'</th><td class="'+outcomeClass(comparison.totalReturn)+'">'+formatReturn(comparison.totalReturn)+'</td><td>'+(comparison.maxDrawdown*100).toFixed(2)+'%</td></tr>';
    }).join('');
    container.innerHTML=`
      <div class="ql-root">
        <form class="ql-controls" aria-label="回测参数">
          <label>投资周期<select name="horizon">${options(Object.entries(terms),drafts.horizon)}</select></label>
          <label>主策略<select name="method">${options(Object.entries(methods),drafts.method)}</select></label>
          <label>目标持股<select name="count">${options([1,3,5].map(n=>[n,n+' 只']),drafts.count)}</select></label>
          <label>单边费用<select name="fee">${options([[0,'0%'],[5,'0.05%'],[10,'0.10%'],[20,'0.20%']],drafts.fee)}</select></label>
          <button class="ql-run" type="submit"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 2.7 13 8l-9 5.3z"/></svg>运行回测</button>
        </form>
        <div class="ql-status" aria-live="polite"></div>
        <div class="ql-workspace">
        <article class="ql-report" aria-label="回测与组合净值">
        <section class="ql-results" aria-label="主策略回测结果">
          <div class="ql-result-head">
            <h2>${methods[applied.method]}回测</h2>
            <span>${terms[applied.horizon]} · 至多 ${applied.count} 只 · 单边 ${(applied.fee/100).toFixed(2)}%</span>
          </div>
          <div class="ql-kpis">
            <div><span>累计收益</span><strong class="${outcomeClass(run.totalReturn)}">${formatReturn(run.totalReturn)}</strong></div>
            <div><span>与基准收益差</span><strong class="${outcomeClass(excess)}">${formatReturn(excess).slice(0,-1)}<small> 个百分点</small></strong></div>
            <div><span>最大回撤</span><strong>${(run.maxDrawdown*100).toFixed(2)}%</strong></div>
            <div><span>完整观察期</span><strong>${run.sampleSummary.completed}<small> 期</small></strong></div>
          </div>
        </section>
        <section class="ql-chart-card">
          <div class="ql-chart-title"><div><h2>模拟组合净值</h2><p>${dateText(run.dates[0])} — ${dateText(run.dates.at(-1))}</p></div><span class="ql-basis">初始净值 1.00</span></div>
          <div class="ql-chart"><svg role="slider" tabindex="0" aria-label="查看各日模拟净值，左右箭头切换日期" aria-valuemin="0" aria-valuemax="${run.dates.length-1}"></svg><div class="ql-readout"></div></div>
        </section>
        </article>
        <aside class="ql-inspect" aria-label="持股与样本比较">
        <section class="ql-allocation">
          <div class="ql-chart-title"><h2>持股数量对照</h2></div>
          <table aria-label="不同持股数量的收益和最大回撤"><thead><tr><th>合格候选</th><th>累计收益</th><th>最大回撤</th></tr></thead><tbody>${allocationRows}</tbody></table>
        </section>
        <section class="ql-coverage"><h2>回测观察期</h2><div class="ql-period-stats"><div><strong>${run.sampleSummary.completed}</strong><span>期已走完</span></div><div><strong>${run.sampleSummary.pending}</strong><span>期未到期</span></div></div><p class="ql-sample">${sampleText(applied.horizon,run.sampleSummary)}</p></section>
        <details class="ql-detail">
          <summary>回测口径与样本<span>查看依据</span></summary>
          <dl>
            <div><dt>模型</dt><dd>${info.type}</dd></div>
            <div><dt>训练窗口</dt><dd>${dateText(info.trainStart)} — ${dateText(run.trainEnd)}</dd></div>
            <div><dt>训练样本</dt><dd>${info.samples.toLocaleString('zh-CN')} 条</dd></div>
            <div><dt>测试区间</dt><dd>${dateText(run.testStart)} — ${dateText(run.dates.at(-1))}</dd></div>
          </dl><p class="ql-rules"></p>
        </details>
        </aside></div>
        <details class="ql-detail ql-ledger">
          <summary>模拟成交明细<span>${run.trades} 笔</span></summary><div class="ql-ledger-body"></div>
        </details>
      </div>`;
    container.querySelector('.ql-rules').textContent=run.details;
    const root=container.querySelector('.ql-root'),form=root.querySelector('form'),status=root.querySelector('.ql-status');
    function updateStatus(){
      const dirty=Object.keys(applied).some(k=>applied[k]!==drafts[k]);
      status.textContent=dirty?'参数已更改，运行回测后更新下方结果。':'';
      status.hidden=!dirty;
    }
    form.onchange=()=>{
      const values=new FormData(form);
      drafts={horizon:values.get('horizon'),method:values.get('method'),count:Number(values.get('count')),fee:Number(values.get('fee'))};
      updateStatus();
    };
    form.onsubmit=e=>{
      e.preventDefault();
      applied={...drafts};displayCount=10;
      render(container,context);
      container.querySelector('.ql-run').focus();
      context.toast('回测已完成');
    };
    updateStatus();
    curveChart(root.querySelector('.ql-chart'),run.dates,series,applied.method);
    const body=root.querySelector('.ql-ledger-body');
    function paintRows(){
      if(!trades.length){body.innerHTML='<p>所选参数在测试期间没有成交。</p>';return;}
      const rows=trades.slice(0,displayCount).map(t=>{
        const stock=Quant.stocks.find(s=>s.id===t.id);
        return '<tr><td>'+t.signalDate+'</td><td>'+t.date+'</td><td>'+stock.name+'</td><td>'+(t.side==='buy'?'买入':'卖出')+'</td><td>'+t.price.toFixed(2)+'</td><td>'+t.quantity.toLocaleString('zh-CN')+'</td><td>'+t.fee.toFixed(2)+'</td></tr>';
      });
      body.innerHTML='<div class="ql-table-scroll" tabindex="0" role="region" aria-label="成交明细，可横向滚动"><table><thead><tr><th>信号日</th><th>成交日</th><th>股票</th><th>方向</th><th>成交价（元）</th><th>股数</th><th>费用（元）</th></tr></thead><tbody>'+rows.join('')+'</tbody></table></div>'+(displayCount<trades.length?'<button class="ql-more" type="button">查看更多成交（'+Math.min(displayCount,trades.length)+' / '+trades.length+'）</button>':'');
      const more=body.querySelector('.ql-more');
      if(more)more.onclick=()=>{displayCount+=20;paintRows();const next=body.querySelector('.ql-more');(next||root.querySelector('.ql-ledger summary')).focus();};
    }
    paintRows();
  }
  window.Lab={
    render,sampleText,
    getSettings(){return {...applied};},
    setPreset(horizon,count,method='model',fee=10){pendingPreset={horizon,count,method,fee};}
  };
})();
