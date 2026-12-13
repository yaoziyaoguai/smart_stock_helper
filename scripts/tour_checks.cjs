'use strict';
const assert = require('node:assert/strict');

function tourGeometry() {
  const box = selector => document.querySelector(selector).getBoundingClientRect();
  const c = box('.lesson-coach'), r = box('.lesson-ring'), el = document.querySelector('[data-tour-focus]');
  const t = el.getBoundingClientRect();
  const inside = a => a.width>0 && a.height>0 && a.top>=0 && a.left>=0 && a.right<=innerWidth+.5 && a.bottom<=innerHeight+.5;
  const apart = (a,b) => a.bottom<=b.top || b.bottom<=a.top || a.right<=b.left || b.right<=a.left;
  const hit = document.elementFromPoint(t.x+t.width/2,t.y+t.height/2);
  return {inside:inside(r)&&inside(c)&&inside(t), clear:apart(t,c)&&apart(r,c), visible:el.contains(hit),
    aligned:r.top<=t.top+.5&&r.bottom>=t.bottom-.5&&r.left<=t.left+.5&&r.right>=t.right-.5,
    target:el.id||el.className, overlay:hit?.id||hit?.className, width:document.documentElement.scrollWidth-innerWidth,
    bounds:[t,c,r].map(a=>[a.x,a.y,a.width,a.height].map(Math.round))};
}

// 在原业务场景中走查。不得重载、调用接口或改变页面的折叠、数据和筛选状态。
async function checkContextTour(page, activate, evidence, targets) {
  const url = page.url(), start = evidence.requests.length;
  const replay = page.locator('.lesson-replay');
  const coach = page.locator('.lesson-coach');
  const labels = await page.locator('.lesson-path span').evaluateAll(items=>items.map(el=>el.lastChild.textContent));
  await activate(replay);
  for (const [i, selector] of targets.entries()) {
    await page.locator(selector+'[data-tour-focus]').waitFor();
    assert.equal(await coach.getAttribute('data-step'),String(i+1));
    assert.ok((await coach.locator('.coach-meta span').innerText()).includes(labels[i]));
    const box = await page.evaluate(tourGeometry);
    assert.ok(box.inside && box.clear && box.visible && box.aligned && box.width===0, JSON.stringify({selector,box}));
    await activate(coach.locator('[data-next]'));
  }
  assert.equal(await page.locator('.lesson-coach,.lesson-ring,[data-tour-focus]').count(),0);
  assert.ok(await replay.evaluate(el=>el===document.activeElement));
  assert.equal(page.url(),url);
  assert.deepEqual(evidence.requests.slice(start),[]);
  (evidence.tours ??= []).push(targets);
}

module.exports = {tourGeometry, checkContextTour};
