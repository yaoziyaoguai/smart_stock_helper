(function (root) {
  'use strict';

  const ns = 'http://www.w3.org/2000/svg';
  const palette = {
    surface: '#14213e', stock: '#81aaff', benchmark: '#ebbb79',
    grid: '#35435d', axis: '#b0bfd9', volume: '#526d99', baseline: '#657798'
  };
  const shareCount = new Intl.NumberFormat('zh-CN');
  let serial = 0;
  const charts = new WeakMap();
  const observer = new ResizeObserver(entries => {
    for (const entry of entries) {
      if (!entry.target.isConnected) observer.unobserve(entry.target);
      else charts.get(entry.target)(entry.contentRect.width);
    }
  });

  function el(tag, attributes, text) {
    const node = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function percent(value, decimals) {
    const rounded = Number((value * 100).toFixed(decimals));
    return (rounded > 0 ? '+' : '') + rounded.toFixed(decimals) + '%';
  }

  function samples(q, id, day, windowSize) {
    const first = Math.max(0, day - windowSize + 1);
    const initial = q.bar(id, first).close;
    let previous, benchmark = 1;
    const points = [];
    for (let d = first; d <= day; d++) {
      const closes = q.stocks.map(s => q.bar(s.id, d).close);
      if (d > first) benchmark *= closes.reduce((sum, close, i) => sum + close / previous[i], 0) / closes.length;
      const bar = q.bar(id, d);
      points.push({date:q.dates[d], stock:bar.close / initial - 1, basket:benchmark - 1, volume:bar.volume});
      previous = closes;
    }
    return points;
  }

  function priceScale(points) {
    const values = points.flatMap(p => [p.stock, p.basket]);
    const min = Math.min(0, ...values), max = Math.max(0, ...values);
    if (max === min) return {low:-1, high:1, step:0.01, places:0};
    const raw = (max - min) / 4, magnitude = 10 ** Math.floor(Math.log10(raw));
    const step = [1, 2, 2.5, 5, 10].find(n => n * magnitude >= raw) * magnitude;
    const places = Number((step * 100).toPrecision(5)).toString().split('.')[1]?.length ?? 0;
    return {low:Math.floor(min / step), high:Math.ceil(max / step), step, places};
  }

  function draw(container, id, day, windowSize) {
    const q = root.Quant;
    if (!Number.isInteger(day) || day < 0 || day > q.end) throw new RangeError('行情日期超出范围');
    if (!Number.isInteger(windowSize) || windowSize < 1) throw new RangeError('窗口长度须为正整数');
    const points = samples(q, id, day, windowSize), last = points.length - 1;
    const name = q.stocks.find(s => s.id === id).name;
    const key = 'price-chart-' + (++serial), scale = priceScale(points);
    const maxVolume = Math.max(...points.map(p => p.volume));
    const ceiling = Math.max(1, Math.ceil(maxVolume / 1000000)) * 1000000;
    const svg = el('svg', {
      tabindex:0, role:'slider', 'aria-label':name + '个股累计涨跌、样本等权基准与成交量，按左右键逐日查看',
      'aria-describedby':key + '-description', 'aria-valuemin':1, 'aria-valuemax':points.length,
      style:'display:block;width:100%;overflow:visible;touch-action:pan-y;font:11px "DM Sans","PingFang SC",sans-serif;font-variant-numeric:tabular-nums'
    });
    const description = el('desc', {id:key + '-description'}, points[0].date + ' 至 ' + points[last].date +
      '。浅蓝实线是个股累计涨跌，琥珀色虚线是 ' + q.stocks.length + ' 只股票每日等权的累计涨跌，两线均从零起算。' +
      '下方量柱表示个股每日模拟成交股数。Home、End 可跳至首末日。');
    const gradient = el('linearGradient', {id:key + '-fill', x1:'0%', y1:'0%', x2:'0%', y2:'100%'});
    gradient.append(el('stop', {offset:'0%', 'stop-color':palette.stock, 'stop-opacity':0.22}),
      el('stop', {offset:'100%', 'stop-color':palette.stock, 'stop-opacity':0.015}));
    const defs = el('defs', {});
    defs.append(gradient);
    let width = 0, left, right, top, bottom, volumeTop, volumeBottom;
    let guide, stockDot, basketDot, highlightBar, tip, hover, readout;
    let active = last, visible = false;
    const x = i => last === 0 ? left : left + i / last * (right - left);
    const y = value => bottom - (value / scale.step - scale.low) / (scale.high - scale.low) * (bottom - top);
    const vy = value => volumeBottom - value / ceiling * (volumeBottom - volumeTop);
    const tipWidth = 175;

    function update(index, shown) {
      active = Math.max(0, Math.min(last, index)); visible = shown;
      const p = points[active], px = x(active);
      readout[0].textContent = p.date;
      readout[1].textContent = name + '　' + percent(p.stock, 2);
      readout[2].textContent = '样本等权　' + percent(p.basket, 2);
      readout[3].textContent = '成交量　' + shareCount.format(p.volume) + ' 股';
      svg.setAttribute('aria-valuenow', active + 1);
      svg.setAttribute('aria-valuetext', readout.map(node => node.textContent).join('，'));
      guide.setAttribute('x1', px); guide.setAttribute('x2', px);
      stockDot.setAttribute('cx', px); stockDot.setAttribute('cy', y(p.stock));
      basketDot.setAttribute('cx', px); basketDot.setAttribute('cy', y(p.basket));
      highlightBar.setAttribute('x1', px); highlightBar.setAttribute('x2', px);
      highlightBar.setAttribute('y1', vy(p.volume));
      const preferred = px + 12 + tipWidth < width ? px + 12 : px - tipWidth - 12;
      tip.setAttribute('transform', 'translate(' + Math.max(2, Math.min(width - tipWidth - 2, preferred)) + ',6)');
      hover.setAttribute('visibility', visible ? 'visible' : 'hidden');
    }

    function render(size) {
      const next = Math.floor(size);
      if (next === width || next <= 0) return;
      width = next;
      const small = width < 500, height = small ? 185 : 225;
      left = 6; right = width - (small ? 55 : 65); top = 10;
      bottom = height - 71; volumeTop = bottom + 23; volumeBottom = height - 24;
      const tick = small ? 10 : 11;
      const text = (a, label) => el('text', {fill:palette.axis, 'font-size':tick, ...a}, label);
      svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
      svg.style.height = height + 'px';
      svg.replaceChildren(description, defs);
      const axis = el('g', {'aria-hidden':true});
      const endY = y(points[last].stock);
      for (let i = scale.low; i <= scale.high; i++) {
        const py = y(i * scale.step);
        axis.append(el('line', {x1:left, x2:right, y1:py, y2:py,
          stroke:i === 0 ? palette.baseline : palette.grid, 'stroke-width':0.8, 'stroke-dasharray':i === 0 ? '4 4' : '2 5'}));
        if (Math.abs(endY - py) > 13) axis.append(text({x:right + 8, y:py + 4}, percent(i * scale.step, scale.places)));
      }
      const n = small ? 3 : 5;
      const marks = new Set(Array.from({length:n}, (_, i) => Math.round(last * i / (n - 1))));
      for (const i of marks) {
        const px = x(i);
        axis.append(el('line', {x1:px, x2:px, y1:top, y2:volumeBottom, stroke:palette.grid, 'stroke-width':0.7, 'stroke-dasharray':'2 5'}),
          text({x:px, y:height - 5, 'text-anchor':i === 0 ? 'start' : i === last ? 'end' : 'middle'}, points[i].date.slice(points.length > 180 ? 2 : 5)));
      }
      svg.append(axis);
      const line = key => points.map((p,i) => (i === 0 ? 'M' : 'L') + x(i).toFixed(2) + ',' + y(p[key]).toFixed(2)).join(' ');
      const stockPath = line('stock');
      svg.append(el('path', {d:stockPath + ' L' + x(last) + ',' + bottom + ' L' + left + ',' + bottom + ' Z', fill:'url(#' + key + '-fill)'}),
        el('path', {d:line('basket'), stroke:palette.benchmark, fill:'none', 'stroke-dasharray':'4 4', 'stroke-width':1.6, 'stroke-linecap':'round', 'stroke-linejoin':'round'}),
        el('path', {d:stockPath, stroke:palette.stock, fill:'none', 'stroke-width':2.45, 'stroke-linecap':'round', 'stroke-linejoin':'round'}),
        el('circle', {cx:x(last), cy:endY, r:3.3, fill:palette.stock, stroke:palette.surface, 'stroke-width':1.5}));
      const tagX = right + 3, tagW = width - tagX - 1;
      svg.append(el('rect', {x:tagX, y:endY - 9, width:tagW, height:18, rx:3, fill:palette.stock}),
        text({x:tagX + tagW / 2, y:endY + 3.5, fill:'#101d36', 'text-anchor':'middle', 'font-weight':700}, percent(points[last].stock, 2)));
      const barWidth = Math.min(10, (right - left) / Math.max(1, last) * 0.72);
      const bars = el('g', {fill:palette.volume, 'aria-hidden':true, 'data-volume-bars':''});
      for (const [i,p] of points.entries()) {
        const py = vy(p.volume);
        bars.append(el('rect', {x:x(i) - barWidth / 2, y:py, width:barWidth, height:volumeBottom - py}));
      }
      svg.append(text({x:left, y:volumeTop - 6}, '成交量 · 万股'), bars,
        el('line', {x1:left, x2:right, y1:volumeBottom, y2:volumeBottom, stroke:palette.grid}),
        text({x:right + 8, y:volumeTop + 3}, String(ceiling / 10000)),
        text({x:right + 8, y:volumeBottom + 3}, '0'));
      hover = el('g', {'aria-hidden':true, 'pointer-events':'none'});
      guide = el('line', {y1:top, y2:volumeBottom, stroke:'#c7d6f0', 'stroke-width':0.8, 'stroke-dasharray':'3 3'});
      stockDot = el('circle', {r:4, fill:palette.stock, stroke:palette.surface, 'stroke-width':1.5});
      basketDot = el('circle', {r:3.2, fill:palette.benchmark, stroke:palette.surface, 'stroke-width':1.3});
      highlightBar = el('line', {y2:volumeBottom, stroke:palette.stock, 'stroke-width':barWidth});
      tip = el('g', {});
      readout = ['#f4f7ff',palette.stock,palette.benchmark,'#d9e1f1'].map((fill,i) =>
        text({x:10, y:18 + 17 * i, fill, 'font-size':11, 'font-weight':i === 0 ? 700 : 500}));
      tip.append(el('rect', {width:tipWidth, height:79, rx:5, fill:'#101a30', stroke:'#627497'}), ...readout);
      hover.append(guide, highlightBar, stockDot, basketDot, tip);
      svg.append(hover);
      update(active, visible);
    }

    function pick(event) {
      const bounds = svg.getBoundingClientRect(), px = (event.clientX - bounds.left) * width / bounds.width;
      update(Math.round((px - left) / (right - left) * last), true);
    }
    svg.addEventListener('pointermove', pick);
    svg.addEventListener('pointerdown', pick);
    svg.addEventListener('pointerleave', () => { if (document.activeElement !== svg) update(active, false); });
    svg.addEventListener('focus', () => update(active, true));
    svg.addEventListener('blur', () => update(active, false));
    svg.addEventListener('keydown', event => {
      const indices = {ArrowLeft:active - 1, ArrowRight:active + 1, Home:0, End:last};
      if (!Object.hasOwn(indices, event.key)) return;
      event.preventDefault();
      update(indices[event.key], true);
    });
    const old = container.firstElementChild;
    if (old && charts.has(old)) observer.unobserve(old);
    container.replaceChildren(svg);
    charts.set(svg, render);
    render(svg.getBoundingClientRect().width);
    observer.observe(svg);
  }

  root.PriceChart = Object.freeze({draw});
})(globalThis);
