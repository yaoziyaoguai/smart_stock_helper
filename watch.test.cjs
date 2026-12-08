const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {runInNewContext}=require('node:vm');
const {join}=require('node:path');
const source=readFileSync(join(__dirname,'watch.js'),'utf8');

function harness(stances){
  const records=new Map();
  const storage={
    getItem:key=>records.has(key)?records.get(key):null,
    setItem:(key,value)=>records.set(key,value),
    key:index=>[...records.keys()][index],
    get length(){return records.size;}
  };
  const dates=stances.map((_,index)=>'2026-11-'+String(index+2).padStart(2,'0'));
  const quant={
    stocks:[{id:'A',name:'模拟股'}],horizons:{short:5},dates,
    bar:()=>({close:10.81}),
    rank:(_horizon,day,method)=>[{id:'A',stance:stances[day],reason:method+' 当期 '+dates[day],invalid:'当期改判标准'}]
  };
  const window={};
  runInNewContext(source,{window,localStorage:storage,Quant:quant});
  return {watch:window.Watch,records,quant};
}

test('新自选保存加入时的依据和失效条件，重加不会覆盖原始观察',()=>{
  const {watch,records,quant}=harness(['考虑买入','继续等']);
  assert.equal(watch.add('A','short','model',0),true);
  assert.equal(watch.add('A','short','model',1),false);
  const entry=JSON.parse([...records.values()][0]);
  assert.equal(entry.snapshot.reason,'model 当期 '+quant.dates[0]);
  assert.equal(entry.snapshot.invalid,'当期改判标准');
  assert.equal(entry.snapshot.facts,'当日收盘 10.81 元。rule 当期 '+quant.dates[0]);
  assert.equal(entry.date,quant.dates[0]);
});

test('隔几天回来，昨日与今日相同仍可看到相比加入时已改变的判断',()=>{
  const {watch}=harness(['考虑买入','放弃本次','放弃本次']);
  watch.add('A','short','model',0);
  const [change]=watch.dailyChanges(2);
  assert.equal(change.before,'考虑买入');assert.equal(change.after,'放弃本次');
  assert.equal(change.due,false);assert.equal(change.daysLeft,4);
});

test('旧自选无需迁移，意见未变也会在正确的到期日出现提醒',()=>{
  const {watch,records,quant}=harness(Array(8).fill('继续等'));
  records.set('guanshi.watch.v1.A.short.rule',JSON.stringify({id:'A',horizon:'short',method:'rule',date:quant.dates[0],rank:1,stance:'继续等'}));
  assert.equal(watch.dailyChanges(5).length,0);
  const [due]=watch.dailyChanges(6);
  assert.equal(due.due,true);assert.equal(due.daysLeft,0);
  assert.equal(due.before,due.after);
  assert.equal(watch.dailyChanges(7)[0].daysLeft,-1);
});

test('auth.js safeNextUrl 拦截反斜杠与控制字符开放重定向并保留 hash 深链',()=>{
  const authSrc=readFileSync(join(__dirname,'auth.js'),'utf8');
  const runAuth=(search,hash='')=>{
    const els=new Map();
    const mkEl=id=>{
      const e={
        id,value:'',textContent:'',hidden:false,disabled:false,type:'password',
        dataset:{},classList:{toggle(){}},setAttribute(){},focus(){},
        addEventListener(){},querySelectorAll:()=>[],
      };
      els.set(id,e);
      return e;
    };
    const ctx={
      location:{origin:'https://stock.wangjinkun333.me',search,hash,replace(){}},
      document:{
        title:'',
        getElementById:id=>els.get(id)||mkEl(id),
        querySelectorAll:()=>[],
      },
      URL,URLSearchParams,
      fetch:async()=>({ok:false,headers:{get:()=>''}}),
    };
    runInNewContext(authSrc+'\n;this.__test={safeNextUrl,formatInviteInput};',ctx);
    return ctx.__test;
  };
  assert.equal(runAuth('?next=%2F%5Cevil.com').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2F%09%2Fevil.com').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2F%2Fevil.com').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2Fauth.html').safeNextUrl(),'/live.html');
  assert.equal(runAuth('?next=%2Flive.html%23trade%3Ftab%3Dquant').safeNextUrl(),'/live.html#trade?tab=quant');
  assert.equal(runAuth('','#trade?tab=quant').safeNextUrl(),'/live.html#trade?tab=quant');
  assert.equal(runAuth('').formatInviteInput('abcd1234efgh'),'ABCD-1234-EFGH');
  assert.equal(runAuth('').formatInviteInput('CUSTOM_LONG_INVITE_2026_OK').length,26);
});
