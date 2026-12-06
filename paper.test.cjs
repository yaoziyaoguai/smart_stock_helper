'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {createLedger, place, cancel, advance, totalEquity, positionsOf, reservedCash, nextSellable} = require('./paper.js');
const market = {
  start: 0, end: 6, stocks: [{id:'A'},{id:'B'}],
  bar(id, day) {
    const price = id === 'A' ? [10,11,12,13,14,15,16][day] : 2;
    return {open:price, close:price, tradable:day !== 4, buyable:day !== 3, sellable:day !== 5};
  }
};
test('limits reserve cash for all pending orders and cancel releases it', () => {
  const s = createLedger(0);
  require('./paper.js').setPositionCap(s,100);
  place(s, market, 'A','buy',9000,1100,0);
  assert.equal(reservedCash(s),9909900);
  assert.throws(() => place(s,market,'A','buy',100,1100,0),/现金不足/);
  cancel(s,1);
  assert.equal(reservedCash(s),0);
  assert.throws(() => cancel(s,1),/已处理/);
});
test('buy at next open; T+1 sell, freeze, realized + unrealized equals total return after fees', () => {
  const s = createLedger(0);
  const signal = {stance:'继续等',reason:'测试用条件',invalid:'测试用失效条件'};
  place(s,market,'A','buy',200,1120,0,signal);
  assert.deepEqual(positionsOf(s),{});
  assert.equal(nextSellable(s,'A'),0);
  assert.throws(()=>place(s,market,'A','sell',100,1000,0),/可卖数量/);
  assert.deepEqual(advance(s,market,0),{filled:1,expired:0});
  assert.equal(s.cash,9779780);
  assert.equal(s.orders[0].signal,signal);
  assert.equal(s.orders[0].price,1100);
  assert.equal(nextSellable(s,'A'),200);
  assert.equal(totalEquity(s,market),9999780);
  place(s,market,'A','sell',100,1180,1);
  assert.equal(nextSellable(s,'A'),100);
  assert.throws(()=>place(s,market,'A','sell',200,1160,1),/可卖数量/);
  advance(s,market,1);
  assert.deepEqual(positionsOf(s),{A:100});
  assert.equal(s.orders[1].realized,9770);
  assert.equal(s.lots[0].cost,110110);
  assert.equal(totalEquity(s,market)-10000000,9770+120000-110110);
  assert.equal(s.curve.length,3);
});
test('over-limit, halt and side-specific locked opens expire and release reservations', () => {
  const s = createLedger(0);
  place(s,market,'A','buy',100,1000,0);
  advance(s,market,0);
  assert.equal(s.orders[0].status,'expired');
  assert.match(s.orders[0].note,/限价/);
  place(s,market,'A','buy',200,1250,1);
  advance(s,market,1);
  place(s,market,'A','buy',100,1500,2);
  place(s,market,'A','sell',100,1200,2);
  assert.deepEqual(advance(s,market,2),{filled:1,expired:1});
  place(s,market,'A','sell',100,1150,3);
  advance(s,market,3);
  assert.equal(s.orders[4].status,'expired');
  place(s,market,'A','sell',100,1150,4);
  advance(s,market,4);
  assert.equal(s.orders[5].status,'expired');
  assert.equal(nextSellable(s,'A'),100);
});
test('checks share size, stale date and terminal date before adding orders', () => {
  const s = createLedger(0);
  assert.throws(()=>place(s,market,'A','buy',13,1000,0),/100/);
  assert.throws(()=>place(s,market,'A','buy',100,0,0),/限价/);
  advance(s,market,0);
  assert.throws(()=>place(s,market,'A','buy',100,1000,0),/已改变/);
  assert.throws(()=>advance(s,market,0),/已改变/);
  for(let day=1;day<market.end;day++) advance(s,market,day);
  assert.throws(()=>advance(s,market,6),/已全部回放/);
  assert.throws(()=>place(s,market,'A','buy',100,1000,6),/最后一天/);
});
test('single-stock cap includes existing and pending buys, and a cancellation releases capacity', () => {
  const {setPositionCap, estimatedWeight} = require('./paper.js');
  const s = createLedger(0);
  assert.equal(s.positionCap,25);
  setPositionCap(s,5);
  place(s,market,'A','buy',400,1100,0);
  assert.equal(estimatedWeight(s,market,'A','buy',100,1100),5.5);
  assert.throws(()=>place(s,market,'A','buy',100,1100,0),/超出个人上限 5%/);
  place(s,market,'B','buy',100,200,0);
  cancel(s,1);
  place(s,market,'A','buy',100,1100,0);
  assert.deepEqual(advance(s,market,0),{filled:2,expired:0});
  assert.deepEqual(positionsOf(s),{B:100,A:100});
  place(s,market,'A','sell',100,1000,1);
  assert.throws(()=>place(s,market,'A','buy',400,1100,1),/超出个人上限/);
});
test('changing cap only affects subsequent buy orders; 100% restores normal cash check', () => {
  const {setPositionCap} = require('./paper.js');
  const s = createLedger(0);
  place(s,market,'A','buy',1000,1100,0);
  setPositionCap(s,1);
  assert.equal(s.orders[0].status,'pending');
  assert.deepEqual(advance(s,market,0),{filled:1,expired:0});
  assert.deepEqual(positionsOf(s),{A:1000});
  assert.throws(()=>place(s,market,'A','buy',100,1200,1),/超出个人上限/);
  place(s,market,'A','sell',100,1000,1);
  setPositionCap(s,100);
  place(s,market,'A','buy',100,1200,1);
  assert.throws(()=>setPositionCap(s,1.5),/整数/);
  assert.throws(()=>setPositionCap(s,0),/整数/);
  assert.throws(()=>setPositionCap(s,101),/整数/);
});
test('five-day jump settles the next open and produces the same account as five individual sessions', () => {
  const {advanceBy} = require('./paper.js');
  const state = createLedger(0);
  place(state,market,'A','buy',100,1200,0);
  place(state,market,'B','buy',100,100,0);
  const stepped = JSON.parse(JSON.stringify(state));
  assert.deepEqual(advanceBy(state,market,0,5),{filled:1,expired:1});
  for (let day=0;day<5;day++) advance(stepped,market,day);
  assert.deepEqual(state,stepped);
  assert.equal(state.orders[0].done,1);
  assert.throws(()=>advanceBy(state,market,5,2),/日历/);
  assert.throws(()=>advanceBy(state,market,4,1),/已改变/);
  assert.equal(state.day,5);
});
test('full-day buy and sell use open price when eligible or limit at intraday touch; locked sides expire', () => {
  const ranged = {...market, bar(id,day) {
    const b = market.bar(id,day);
    return {...b, high:b.open+0.50, low:b.open-0.50};
  }};
  const s = createLedger(0);
  place(s,ranged,'A','buy',100,1070,0,null,'open');
  place(s,ranged,'A','buy',100,1070,0,null,'day');
  place(s,ranged,'A','buy',200,1150,0,null,'day');
  place(s,ranged,'A','buy',100,1030,0,null,'day');
  advance(s,ranged,0);
  assert.deepEqual(s.orders.map(o=>o.status),['expired','filled','filled','expired']);
  assert.deepEqual([s.orders[1].price,s.orders[2].price],[1070,1100]);
  assert.equal(s.orders[1].fillPoint,'盘中触价');
  assert.match(s.orders[3].note,/全天价格未触及/);
  place(s,ranged,'A','sell',100,1250,1,null,'day');
  advance(s,ranged,1);
  assert.equal(s.orders.at(-1).price,1250);
  assert.equal(s.orders.at(-1).fillPoint,'盘中触价');
  place(s,ranged,'A','buy',100,1500,2,null,'day');
  advance(s,ranged,2);
  assert.match(s.orders.at(-1).note,/无可成交报价/);
  place(s,ranged,'A','sell',100,1200,3,null,'day');
  advance(s,ranged,3);
  assert.equal(s.orders.at(-1).status,'expired');
  place(s,ranged,'A','sell',100,1200,4,null,'day');
  advance(s,ranged,4);
  assert.equal(s.orders.at(-1).status,'expired');
});
test('open holding signals remain attached to FIFO residual quantities, expire on schedule and preserve legacy snapshots', () => {
  const {holdingSignalsOf} = require('./paper.js');
  const m={...market,horizons:{short:2,medium:3},rank(h,day,method) {
    return [{id:'A',stance:method==='rule'?'继续等':'放弃本次'}];
  }};
  const s=createLedger(0);
  const first={horizon:'short',methodKey:'rule',stance:'考虑买入'};
  const second={period:'中期',method:'预测模型',stance:'继续等'};
  place(s,m,'A','buy',200,1200,0,first);
  place(s,m,'A','buy',100,1200,0,second);
  advance(s,m,0);
  place(s,m,'A','sell',100,1100,1);
  advance(s,m,1);
  assert.deepEqual(holdingSignalsOf(s,m),[
    {id:'A',horizon:'medium',method:'model',before:'继续等',after:'放弃本次',daysLeft:2,buyDay:1,qty:100},
    {id:'A',horizon:'short',method:'rule',before:'考虑买入',after:'继续等',daysLeft:1,buyDay:1,qty:100}
  ]);
  place(s,m,'A','sell',100,1200,2);
  advance(s,m,2); advance(s,m,3);
  assert.equal(holdingSignalsOf(s,m).length,1);
  assert.equal(holdingSignalsOf(s,m)[0].daysLeft,0);
  advance(s,m,4);
  assert.equal(holdingSignalsOf(s,m)[0].daysLeft,-1);
  place(s,m,'A','sell',100,1200,5); advance(s,m,5);
  assert.deepEqual(holdingSignalsOf(s,m),[]);
});

test('FIFO uses the opening fill before the later intraday touch and keeps the matching residual signal after reopening', () => {
  const {holdingSignalsOf}=require('./paper.js');
  const m={...market,horizons:{short:5,medium:20},rank:()=>[{id:'A',stance:'继续等'}],
    bar(id,day){const bar=market.bar(id,day);return {...bar,high:bar.open+0.5,low:bar.open-0.5};}};
  const s=createLedger(0);
  place(s,m,'A','buy',100,1070,0,{horizon:'short',methodKey:'rule',stance:'继续等'},'day');
  place(s,m,'A','buy',100,1150,0,{horizon:'medium',methodKey:'model',stance:'考虑买入'},'open');
  advance(s,m,0);
  assert.deepEqual(s.lots.map(l=>l.cost),[110110,107107]);
  assert.deepEqual(s.orders.map(o=>o.fillSequence),[2,1]);
  const reopened=JSON.parse(JSON.stringify(s));
  place(reopened,m,'A','sell',100,1180,1);
  advance(reopened,m,1);
  assert.equal(reopened.orders[2].realized,9770);
  assert.equal(reopened.lots[0].cost,107107);
  assert.deepEqual(holdingSignalsOf(reopened,m).map(s=>[s.horizon,s.method,s.qty]),[['short','rule',100]]);
  assert.equal(totalEquity(reopened,m)-10000000,9770+120000-107107);

  // 升级前依委托顺序记账的既有持仓，应继续显示原来那笔买入的观察期。
  const legacy=JSON.parse(JSON.stringify(s));
  for(const order of legacy.orders) delete order.fillSequence;
  legacy.lots.reverse();
  place(legacy,m,'A','sell',100,1180,1);
  advance(legacy,m,1);
  assert.equal(legacy.orders[2].realized,12773);
  assert.deepEqual(holdingSignalsOf(legacy,m).map(s=>[s.horizon,s.method,s.qty]),[['medium','model',100]]);
});
