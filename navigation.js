/* 页面快捷入口只改变路由，不直接触发委托、导入或提醒。 */
function initQuickNavigation() {
  const dialog = byId('quick-dialog');
  const trigger = byId('quick-go');
  const filter = dialog.querySelector('input');
  const items = [...dialog.querySelectorAll('nav a')];
  const status = dialog.querySelector('[role="status"]');
  const dismiss = () => dialog.close();
  const visible = () => items.filter(item => !item.hidden);

  function refresh() {
    const query = filter.value.trim().toLowerCase();
    for (const item of items) item.hidden = !(item.textContent + ' ' + (item.dataset.keywords || '')).toLowerCase().includes(query);
    status.hidden = visible().length !== 0;
  }

  function toggle() {
    if (dialog.open) return dismiss();
    if (hasOpenModal() || redirectingToAuth || document.querySelector('[aria-modal="true"]:not([hidden])')) return;
    filter.value = '';
    refresh();
    Guide.stop();
    dialog.showModal();
    filter.focus({preventScroll:true});
    dialog.scrollTop = 0;
  }

  dialog.querySelector('[data-help]').onclick = event => {
    event.preventDefault();
    dismiss();
    openGuideModal();
  };
  trigger.onclick = toggle;
  dialog.querySelector('button').onclick = dismiss;
  filter.oninput = refresh;
  dialog.addEventListener('click', ev => {
    if (ev.target.closest('a')) {
      dismiss();
      return;
    }
    if (ev.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (ev.clientX < r.left || ev.clientX > r.right || ev.clientY < r.top || ev.clientY > r.bottom) dismiss();
  });
  dialog.addEventListener('keydown', ev => {
    if (ev.isComposing || ev.keyCode === 229) return;
    const links = visible();
    if (!links.length) return;
    if (ev.key === 'Enter' && ev.target === filter) {
      ev.preventDefault();
      links[0].click();
    } else if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      const i = links.indexOf(document.activeElement);
      const delta = ev.key === 'ArrowDown' ? 1 : -1;
      links[(i < 0 ? (delta === 1 ? 0 : links.length - 1) : (i+delta+links.length)%links.length)].focus();
    }
  });
  document.addEventListener('keydown', ev => {
    if (ev.isComposing || ev.repeat || ev.altKey || ev.shiftKey) return;
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'k') {
      ev.preventDefault();
      toggle();
    }
  });
  window.addEventListener('hashchange', () => { if (dialog.open) dismiss(); });
}

// 各页曲线使用同一条时间轴，缺失值不连线、不吸附到别的交易日。
function initCurveInteraction() {
  const states = new WeakMap();
  function state(root) {
    if (!states.has(root)) {
      const data = JSON.parse(root.dataset.curve);
      data.slider = root.querySelector('input');
      data.lines = root.querySelector('.gs-crosshair');
      data.names = root.querySelectorAll('.q-legend-item');
      data.points = data.lines.querySelectorAll('circle');
      data.output = root.querySelector('output');
      states.set(root, data);
    }
    return states.get(root);
  }
  function setDay(d, i) {
    if (d.current === i) return;
    d.current = i;
    d.slider.value = String(i);
    const x = d.padX + i*d.xStep;
    d.lines.setAttribute('transform','translate('+x+' 0)');
    d.lines.setAttribute('visibility','visible');
    const labels = [];
    d.seriesList.forEach((s,j)=>{
      const v = s.values[i], dot = d.points[j];
      dot.setAttribute('visibility',v===null?'hidden':'visible');
      if (v !== null) dot.setAttribute('cy',d.yBottom-(v-d.minV)*d.yScale);
      const value = v===null ? (s.dashed?'基准缺失':'净值缺失') : fmtPct(v);
      labels.push(s.label+' '+value);
      d.names[j].textContent = '● '+labels[j];
    });
    d.output.textContent = d.dates[i]+' · 第 '+(i+1)+' / '+d.dates.length+' 个观测日';
    d.slider.setAttribute('aria-valuetext', d.dates[i]+'，'+labels.join('，'));
  }
  function point(ev) {
    const box = ev.target.closest?.('.gs-curve .nav-svg-wrap');
    if (!box) return;
    const rect = box.getBoundingClientRect();
    if (!rect.width) return;
    const d = state(box.closest('.gs-curve'));
    const x = (ev.clientX-rect.left)*box.querySelector('svg').viewBox.baseVal.width/rect.width;
    setDay(d,Math.max(0,Math.min(d.dates.length-1,Math.round((x-d.padX)/d.xStep))));
  }
  document.addEventListener('pointerdown',point,{passive:true});
  document.addEventListener('pointermove',point,{passive:true});
  document.addEventListener('input',ev=>{
    if (ev.target.matches('.gs-curve input')) setDay(state(ev.target.closest('.gs-curve')),ev.target.valueAsNumber);
  });
}
