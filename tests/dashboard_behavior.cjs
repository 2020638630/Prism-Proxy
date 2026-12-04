// Execute the actual inline dashboard script with an offline DOM/canvas adapter.
// No server, browser navigation, network, or package installation is required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('web/dashboard.html', 'utf8');
const elements = new Map();
class Element {
  constructor(content = '') { this.innerHTML = content; this.style = {}; this.className = ''; this.classList = { add: c => this.classes.add(c), remove: c => this.classes.delete(c), contains: c => this.classes.has(c) }; this.classes = new Set(); this.wrapper = {style:{}}; }
  get textContent() { return this.innerHTML.replace(/<[^>]*>/g, ''); }
  set textContent(value) { this.innerHTML = String(value).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
  closest() { return this.wrapper; }
  addEventListener() {}
  appendChild() {}
  getBoundingClientRect() { return {width:600,height:220}; }
  getContext() { return new Proxy({}, {get: (_, key) => key === 'createLinearGradient' ? () => ({addColorStop(){}}) : key === 'measureText' ? () => ({width:20}) : () => {}}); }
}
const stack = [];
const markup = html.split('<script>')[0];
for (const token of markup.matchAll(/<!--[\s\S]*?-->|<\/?([a-zA-Z][\w-]*)\b[^>]*>/g)) {
  if (!token[1]) continue;
  const tag = token[1].toLowerCase();
  if (token[0].startsWith('</')) {
    const entry = stack.pop();
    assert(entry && entry.tag === tag, `Unbalanced HTML: ${token[0]}`);
    if (entry.id) elements.set(entry.id, new Element(markup.slice(entry.start, token.index)));
  } else {
    const id = token[0].match(/\bid="([^"]+)"/);
    if (/\/>$/.test(token[0]) || ['meta','input','br','hr','img','link'].includes(tag)) continue;
    stack.push({tag, id:id && id[1], start:token.index+token[0].length});
  }
}
assert.deepEqual(stack.map(entry => entry.tag), ['html', 'body'], 'Only document wrappers remain open before script');
elements.set('btn-num', new Element());
const get = id => { assert(elements.has(id), `Unknown DOM id ${id}`); return elements.get(id); };
let fetchImpl = () => new Promise(() => {});
let timer;
let latestTimer=0;
const timers=new Map();
const context = vm.createContext({ document: {getElementById:get, querySelectorAll:()=>[], querySelector:()=>null, addEventListener(){}, body:{}, documentElement:{}}, window:{devicePixelRatio:1,addEventListener(){}}, getComputedStyle:()=>({fontFamily:'sans',getPropertyValue:()=> 'mono'}), localStorage:{getItem(){throw Error('blocked');},setItem(){}}, fetch:(...args)=>fetchImpl(...args), AbortController, encodeURIComponent, setInterval(){}, setTimeout(fn){timer=fn;timers.set(++latestTimer,fn);return latestTimer;}, clearTimeout(id){timers.delete(id);if(id===latestTimer)timer=null;}, Date, console });
vm.runInContext(html.split('<script>')[1].split('</script>')[0], context);
const run = code => vm.runInContext(code, context);
const snapshot = (requests=0) => ({today:{requests, tokens:120,tokens_uncached:100,cost:0.25,limits:{daily_tokens:0,daily_uncached:0,daily_requests:0,rpm:0,hard_multiplier:0}},total:{cost:1.5},daily:[],errors:[],missing_prices:[]});
const load = async data => {fetchImpl=async()=>({ok:true,json:async()=>data}); await run('fetchData()');};
(async()=>{
  assert.equal(get('kpi-cost').textContent, '—');
  assert.match(get('error-list').textContent,/正在加载/);
  assert.equal(run('compactMode'), false); // storage denial cannot stop initialization
  fetchImpl=async()=>{throw Error('offline');}; await run('fetchData()');
  assert.equal(get('status-text').textContent,'首次加载失败');
  assert.equal(get('kpi-cost').textContent,'—');
  assert.match(get('error-list').textContent,/未知/);
  await load(snapshot());
  assert.match(get('status-text').textContent,/暂无调用/);
  assert.match(get('kpi-reqs-sub').textContent,/成功率: —/);
  assert.doesNotMatch(get('error-list').textContent,/运行顺畅/);
  for (const key of ['tokens','uncached','reqs']) {
    assert.match(get('stat-'+key).textContent,/未启用/);
    assert.doesNotMatch(get('stat-'+key).innerHTML,/ls-over/);
    assert.equal(get('bar-'+key).style.width,'0%');
    assert.notEqual(get('bar-'+key).style.color,'var(--rose)');
  }
  assert.match(get('limit-rpm-tag').textContent,/限流: 未启用 · 硬限额: 未启用/);
  assert.equal(get('stat-cost').wrapper.style.display,'none');
  const data=snapshot(10); data.today.fail=2; data.today.limits={daily_tokens:50,daily_uncached:50,daily_requests:5,daily_cost:0.1,rpm:30,hard_multiplier:3};
  data.missing_prices=['old-model','<img src=x onerror="boom">'];
  data.today.by_model={'<img src=x onerror="boom">':10};
  data.errors=[{model:'<svg onload="boom">',err:'" <img>',date:'<b>',ts:'<i>'}];
  await load(data);
  assert.equal(get('kpi-reqs-sub').textContent,'失败: 2 次 · 成功率: 80.0%');
  for (const key of ['tokens','uncached','reqs','cost']) {assert.match(get('stat-'+key).innerHTML,/ls-over/);assert.equal(get('bar-'+key).style.color,'var(--rose)');}
  assert.equal(get('price-warning').style.display,'block');
  assert.match(get('price-warning').textContent,/近7日.*金额不完整.*old-model/);
  assert.doesNotMatch(get('price-warning').innerHTML,/<img/);
  assert.doesNotMatch(get('model-list').innerHTML,/<img/);
  assert.doesNotMatch(get('error-list').innerHTML,/<svg onload/);
  const savedCache=run('rawData');
  const savedWarning=get('price-warning').textContent;
  const savedCost=get('kpi-cost').textContent;
  const malformed = [
    {...snapshot(3), today:{...snapshot(3).today,cost:999}, errors:[null]},
    {...snapshot(3), daily:[null]},
    {...snapshot(3), errors:'bad'},
    {...snapshot(3), today:'bad'},
    {...snapshot(3), missing_prices:[{}]},
  ];
  for (const bad of malformed) {
    await load(bad);
    assert.equal(get('kpi-cost').textContent,savedCost);
    assert.equal(get('price-warning').textContent,savedWarning);
    assert.equal(run('rawData'),savedCache);
    run('toggleCompact()');
    assert.match(get('status-text').textContent,/旧数据/);
  }
  const cost=get('kpi-cost').textContent;
  fetchImpl=async()=>{throw Error('refresh offline');}; await run('fetchData({auto:true})');
  assert.equal(get('kpi-cost').textContent,cost);
  assert.match(get('status-text').textContent,/旧数据/);
  assert.match(get('last-updated').textContent,/旧数据 · 最后成功于/);
  assert.match(get('alert-msg').textContent,/最后成功于/);
  run('toggleCompact()'); assert.match(get('status-text').textContent,/旧数据/); assert(get('alert-banner').classList.contains('show'));
  await load(snapshot(1));
  assert.equal(get('status-text').textContent,'已加载');
  assert(!get('alert-banner').classList.contains('show'));
  assert.equal(get('price-warning').style.display,'none');
  assert.equal(get('price-warning').textContent,'');
  const cacheData=snapshot(5);
  cacheData.today.cache_hit_ratio=0.01; // legacy totals must not override the sampled ratio
  cacheData.today.cache_observation={hit:1,zero:1,unreported:1,unknown:2,invalid:0,sampled_requests:2,sampled_input_tokens:200,sampled_cached_tokens:80,token_hit_ratio:0.4,signature_cache:{observed_requests:2,lookups:3,hits:1,misses:2,degraded_calls:2,evictions:1}};
  await load(cacheData);
  assert.equal(get('kpi-cache').textContent,'40.0%');
  assert.match(get('kpi-cache-sub').textContent,/完整样本: 2 次.*命中 1 \/ 零值 1/);
  assert.match(get('kpi-cache-detail').textContent,/未报告 1.*未知 2/);
  assert.match(get('kpi-cache-detail').title,/历史降级 2.*逐出 1/);
  const incomplete=JSON.parse(JSON.stringify(cacheData));
  incomplete.today.cache_observation.token_hit_ratio=null;
  incomplete.today.cache_observation.sampled_requests=0;
  incomplete.today.cache_observation.sampled_input_tokens=0;
  incomplete.today.cache_observation.sampled_cached_tokens=0;
  await load(incomplete);
  assert.equal(get('kpi-cache').textContent,'—');
  const badCache=JSON.parse(JSON.stringify(cacheData));
  badCache.today.cache_observation.token_hit_ratio=1.1;
  await load(badCache);
  assert.equal(get('kpi-cache').textContent,'—');
  assert.match(get('status-text').textContent,/旧数据/);
  await load(snapshot(1));
  assert.equal(get('kpi-cache-detail').textContent,'旧版统计，报告完整性未知');
  assert.equal(get('kpi-cache-detail').title,'');
  fetchImpl=()=>new Promise(()=>{}); const pending=run('fetchData()'); timer(); await pending;
  assert.equal(run('isFetching'),false); assert.match(get('alert-msg').textContent,/超时/);
  await load(snapshot(2)); assert.equal(run('isFetching'),false); assert.equal(get('status-text').textContent,'已加载');
  const refA='s1.'+'a'.repeat(16)+'.'+'b'.repeat(24);
  const refB='s1.'+'c'.repeat(16)+'.'+'d'.repeat(24);
  const unknownRef='s1.'+'e'.repeat(16)+'.'+'f'.repeat(24);
  const scoped=(scope='', requests=2) => {
    const value=snapshot(requests);
    value.scope={kind:scope==='unattributed'?'unattributed':scope?'session':'all',session:scope&&scope!=='unattributed'?scope:null};
    value.sessions=[
      {ref:refA,source:'explicit',first_seen:'2026-11-13 10:00:00',last_seen:'2026-11-13 11:00:00',requests:2,models:['<img src=x onerror="boom">']},
      {ref:refB,source:'inferred',first_seen:'2026-11-13 12:00:00',last_seen:'2026-11-13 13:00:00',requests:3,models:['second-model']},
    ];
    value.unattributed_requests=7;
    value.global_today={requests:25,tokens_total:1000,tokens_uncached:500,cost:3,mode:'BLOCK',limits:{daily_tokens:2000,daily_uncached:1000,daily_requests:50,daily_cost:2,rpm:30,hard_multiplier:3}};
    value.global_missing_prices=['global-only-model'];
    value.today.by_model=requests?{'selected-model':requests}:{};
    value.today.cost=0.01;
    value.daily=requests?[{date:'2026-11-13',requests,tokens:120,cost:0.01}]:[];
    value.errors=requests?[{model:'selected-model',err:'selected-error',ts:'10:00:00'}]:[];
    return value;
  };
  const urls=[];
  const selectLoad=async(value,data)=>{
    fetchImpl=async(url)=>{urls.push(url);return {ok:true,json:async()=>data};};
    get('session-filter').value=value;
    await run('changeSession()');
  };
  const coverage=scoped(); coverage.skipped_records=2; coverage.read_errors=['2026-11-12'];
  await load(coverage);
  assert.match(get('session-hint').textContent,/部分记录不可读.*跳过 2 条/);
  assert.equal(get('session-filter').disabled,false);
  assert.match(get('session-filter').textContent,/明确ID会话/);
  assert.match(get('session-filter').textContent,/推定会话/);
  assert.doesNotMatch(get('session-filter').innerHTML,/<img/);
  assert.match(get('session-hint').textContent,/无法归属 7 条/);
  const globalBars=['cost','uncached','tokens','reqs'].map(id=>get('bar-'+id).style.width);
  assert.deepEqual(globalBars,['100%','50%','50%','50%']);
  await selectLoad(refA,scoped(refA,2));
  assert.equal(urls.at(-1),'/stats?days=7&session='+encodeURIComponent(refA));
  assert.equal(get('kpi-reqs').textContent,'2');
  assert.equal(get('kpi-cost').textContent,'$0.0100');
  assert.match(get('stat-reqs').textContent,/25/);
  assert.match(get('stat-tokens').textContent,/1,000/);
  assert.match(get('session-hint').textContent,/明确ID会话.*10:00:00/);
  assert.doesNotMatch(get('session-hint').innerHTML,/<img/);
  assert.match(get('price-warning').textContent,/全局近7日.*global-only-model/);
  assert.match(get('model-list').textContent,/selected-model/);
  assert.match(get('error-list').textContent,/selected-error/);
  assert.equal(run('chartPoints.length'),1);
  assert.deepEqual(['cost','uncached','tokens','reqs'].map(id=>get('bar-'+id).style.width),globalBars);
  await selectLoad('unattributed',scoped('unattributed',0));
  assert.equal(urls.at(-1),'/stats?days=7&session=unattributed');
  assert.match(get('session-hint').textContent,/无法归属历史/);
  assert.equal(get('kpi-reqs').textContent,'0');
  assert.match(get('kpi-reqs-sub').textContent,/成功率: —/);
  assert.equal(run('chartPoints.length'),0);
  await selectLoad(unknownRef,scoped(unknownRef,0));
  assert.match(get('session-hint').textContent,/本范围暂无记录/);
  assert.equal(get('session-filter').value,unknownRef);
  assert.equal(get('kpi-reqs').textContent,'0');
  await selectLoad('',scoped('',25));
  assert.equal(urls.at(-1),'/stats?days=7');
  assert.match(get('session-hint').textContent,/当前筛选：全部会话/);

  // A failed switch clears the previous scope instead of relabelling its data.
  fetchImpl=async()=>{throw Error('selected request failed');};
  get('session-filter').value=refB;
  await run('changeSession()');
  assert.equal(get('kpi-reqs').textContent,'—');
  assert.equal(run('rawData'),null);
  assert.match(get('session-hint').textContent,/推定会话.*尚无此筛选数据/);
  assert.equal(run('chartPoints.length'),0);
  run('toggleCompact()');
  assert.equal(get('kpi-reqs').textContent,'—');
  await load(scoped(refB,3));
  fetchImpl=async()=>{throw Error('same scope refresh failed');};
  await run('fetchData()');
  assert.equal(get('kpi-reqs').textContent,'3');
  assert.match(get('session-hint').textContent,/推定会话.*此筛选上次成功数据/);
  run('toggleCompact()');
  assert.match(get('session-hint').textContent,/刷新失败.*此筛选旧数据/);

  // Ignore stale success even when the fake upstream ignores abort.
  const deferred=new Map();
  fetchImpl=url=>new Promise(resolve=>deferred.set(url,resolve));
  get('session-filter').value=refA; const firstSwitch=run('changeSession()');
  get('session-filter').value=''; const lastSwitch=run('changeSession()');
  deferred.get('/stats?days=7')({ok:true,json:async()=>scoped('',31)});
  await lastSwitch;
  deferred.get('/stats?days=7&session='+refA)({ok:true,json:async()=>scoped(refA,999)});
  await firstSwitch;
  assert.equal(get('kpi-reqs').textContent,'31');
  assert.equal(get('session-filter').value,'');
  assert.equal(run('rawData.scope.kind'),'all');

  // An obsolete completion cannot release the current request's fetching guard.
  deferred.clear();
  get('session-filter').value=refA; const obsolete=run('changeSession()');
  get('session-filter').value=refB; const current=run('changeSession()');
  deferred.get('/stats?days=7&session='+refA)({ok:true,json:async()=>scoped(refA,999)});
  await obsolete;
  assert.equal(run('isFetching'),true);
  assert.equal(get('kpi-reqs').textContent,'—');
  deferred.get('/stats?days=7&session='+refB)({ok:true,json:async()=>scoped(refB,4)});
  await current;
  assert.equal(get('kpi-reqs').textContent,'4');
  assert.equal(run('isFetching'),false);
  assert.match(get('session-hint').textContent,/推定会话/);

  // Wrong-scope payloads are rejected, and legacy servers explicitly disable filtering.
  await selectLoad(refA,scoped(refB,500));
  assert.equal(get('kpi-reqs').textContent,'—');
  assert.match(get('alert-msg').textContent,/范围.*不一致/);
  await selectLoad('',snapshot(2));
  assert.equal(get('session-filter').disabled,true);
  assert.match(get('session-hint').textContent,/尚不支持会话筛选/);
  assert.equal(get('kpi-reqs').textContent,'2');
  console.log('Dashboard DOM behavior checks passed');
})().catch(err=>{console.error(err);process.exitCode=1;});
