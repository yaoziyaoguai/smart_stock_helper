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

test('live.js 量化回测数值输入框默认值严格满足 HTML5 min/step 约束，避免 stepMismatch 阻塞提交',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  const qbtCashMatch=/<input\s+type="number"\s+id="qbt-cash"([^>]*)>/.exec(liveSrc);
  assert.ok(qbtCashMatch,'应存在 #qbt-cash 输入框');
  const attrs=qbtCashMatch[1];
  const min=Number(/min="([^"]+)"/.exec(attrs)[1]);
  const max=Number(/max="([^"]+)"/.exec(attrs)[1]);
  const step=Number(/step="([^"]+)"/.exec(attrs)[1]);
  const val=Number(/value="([^"]+)"/.exec(attrs)[1]);
  assert.ok(val>=min&&val<=max,'默认值应在 min/max 区间内');
  assert.equal((val-min)%step,0,'默认值 100 必须对齐 min+k*step 步长');
  assert.match(liveSrc,/id="qbt-lb"[^>]*min="10"[^>]*max="120"[^>]*step="1"/);
  assert.match(liveSrc,/id="qbt-bth"[^>]*min="0\.2"[^>]*max="1\.5"[^>]*step="0\.05"/);
  assert.match(liveSrc,/id="qbt-sth"[^>]*min="-1\.5"[^>]*max="-0\.2"[^>]*step="0\.05"/);
});

test('live.js 选股排序与委托表单前端校验与后端 A 股手数规则一致',()=>{
  const liveSrc=readFileSync(join(__dirname,'live.js'),'utf8');
  // 提取纯函数段在隔离 VM 中验证，避免触发页面启动 DOM 依赖
  const start=liveSrc.indexOf('function normalizeCodeClient');
  const end=liveSrc.indexOf('// 客户端内存 SWR 缓存');
  assert.ok(start>0&&end>start,'应定位到纯辅助函数定义区');
  const ctx={};
  runInNewContext(
    liveSrc.slice(start,end)+'\n;this.__api={sortScreenerRows,validateOrderTicketInput};',
    ctx,
  );
  const {sortScreenerRows,validateOrderTicketInput}=ctx.__api;

  const rows=[
    {code:'sh.600519',price:1500,pct_change:1.2,total_score:80},
    {code:'sz.300750',price:210,pct_change:null,total_score:70},
    {code:'sh.688256',price:600,pct_change:5.5,total_score:90},
  ];
  assert.deepEqual([...sortScreenerRows(rows,'price','desc').map(r=>r.code)],['sh.600519','sh.688256','sz.300750']);
  assert.deepEqual([...sortScreenerRows(rows,'price','asc').map(r=>r.code)],['sz.300750','sh.688256','sh.600519']);
  // 缺失值无论升序降序都在末尾
  assert.equal(sortScreenerRows(rows,'pct_change','desc')[2].code,'sz.300750');
  assert.equal(sortScreenerRows(rows,'pct_change','asc')[2].code,'sz.300750');

  // 主板/创业板买入 50 股拦截并给中文提示
  const badMain=validateOrderTicketInput({code:'sh.601398',side:'buy',orderType:'limit',limitPriceRaw:'8.5',quantityRaw:'50'});
  assert.equal(badMain.ok,false);
  assert.equal(badMain.field,'qty');
  assert.match(badMain.message,/100 股整数倍/);

  // 科创板 200 股起、可 1 股递增
  assert.equal(validateOrderTicketInput({code:'sh.688256',side:'buy',orderType:'limit',limitPriceRaw:'600',quantityRaw:'150'}).ok,false);
  assert.equal(validateOrderTicketInput({code:'sh.688256',side:'buy',orderType:'limit',limitPriceRaw:'600',quantityRaw:'201'}).ok,true);

  // 零股清仓卖出（150/150）允许，非清仓零股（150/250）拦截
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'sell',orderType:'market',limitPriceRaw:'',quantityRaw:'150',sellableQty:150}).ok,true);
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'sell',orderType:'market',limitPriceRaw:'',quantityRaw:'150',sellableQty:250}).ok,false);

  // 限价单空价格或 0 价格拦截；市价单忽略价格
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'buy',orderType:'limit',limitPriceRaw:'0',quantityRaw:'100'}).field,'price');
  assert.equal(validateOrderTicketInput({code:'sh.601398',side:'buy',orderType:'market',limitPriceRaw:'',quantityRaw:'100'}).ok,true);
});
