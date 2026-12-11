const {test}=require('node:test');const assert=require('node:assert/strict');const M=require('../web/core.js');
test('trigger counts use distinct platform events and preserve unlinked requests',()=>{
 const p={events:[{id:'c',kind:'create'},{id:'p',kind:'push'},{id:'r',kind:'retest'},{id:'r',kind:'retest'}],batches:[{event_id:'c'},{event_id:'p'},{event_id:null}]};
 assert.deepEqual(M.triggerCounts(p),{create:1,push:1,retest:1,other:0,unlinked:1,unknownBatches:1});
});
test('trigger counts preserve last duplicate event, exact identity and orphan batch counts',()=>{
 const events=[{id:0,kind:'create'},{id:0,kind:'push'},{id:'0',kind:'retest'},
  {id:null,kind:'note'},{kind:'create'},{id:NaN,kind:'create'}];
 const batches=[{event_id:0},{event_id:0},{event_id:null},{event_id:NaN},{event_id:'unknown'},{event_id:'unknown'}];
 assert.deepEqual(M.triggerCounts({events,batches}),{create:2,push:1,retest:1,other:1,unlinked:3,unknownBatches:2});
 assert.deepEqual(M.triggerCounts({}),{create:0,push:0,retest:0,other:0,unlinked:0,unknownBatches:0});
});

test('PR sorting derives each expensive gate metric once per selection',()=>{
 const prs=[3,1,4,2].map(number=>({number,batches:[],events:[]}));
 const calls=new Map();
 const gateMetric=pr=>{
  calls.set(pr.number,(calls.get(pr.number)||0)+1);
  return {e2e_ms:pr.number===4?null:pr.number%2};
 };
 assert.deepEqual(M.sortPRs(prs,'e2e',null,gateMetric).map(pr=>pr.number),[3,1,2,4]);
 assert.deepEqual([...calls.values()],[1,1,1,1]);
 assert.deepEqual(prs.map(pr=>pr.number),[3,1,4,2]);
 assert.deepEqual(M.sortPRs([prs[0]],'e2e',null,()=>assert.fail('single row needs no sort key')),[prs[0]]);
});
test('failed wait surfaces cancellation even when longest representative succeeded',()=>{
 const p={batches:[{number:1,status:'failure',cancelled:true,e2e_ms:11021462},{number:2,status:'success',eligible:true,e2e_ms:12000000,children:[]}]};
 assert.equal(M.failedWait(p).number,1);assert.equal(M.failedWait({batches:[{status:'incomplete',e2e_ms:999}]}),null);
 assert.equal(M.failedWait({batches:[{status:'failure',e2e_ms:null}]}),null);
});

test('retest filter selects PRs without discarding any batches',()=>{const p={events:[{id:'r',kind:'retest'}],batches:[{status:'success'}]},q={events:[{id:'c',kind:'create'}],batches:[]};assert.deepEqual(M.filterPRs([p,q],{trigger:'retest'}),[p]);assert.equal(M.filterPRs([p],{trigger:'retest'})[0].batches,p.batches);});
