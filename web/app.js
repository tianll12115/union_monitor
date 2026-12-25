'use strict';
const $=id=>document.getElementById(id),esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const stateName={open:'开启中',merged:'已合入',closed:'已关闭未合入'},resultName={success:'成功',failure:'失败',running:'执行中',cancelled:'取消',skipped:'跳过',incomplete:'数据不完整'},kindName={create:'创建 PR',push:'推送提交',retest:'重跑请求',unknown:'请求未关联',note:'评论触发',merge_request:'PR 事件'},taskName={x86:'x86 构建',arm:'ARM 构建',dt:'DT 测试','pre-commit':'pre-commit','issue-check':'Issue 关联',other:'其他子任务'};
let snapshot,filtered=[],batchList=[],page=1,view='ubs',detailPR=null,detailRepo=null,detailSnapshot=null,detailChoice=null,tritonDetailBatch=null,repositoryIndex=null,repositorySnapshots={},currentRepository='ubs-engine',tritonStatus='loading',tritonError=null,ubsStatus='loading',catalog=null,release=null,pageSize=15,entity='prs',tritonRecordsMode=false,tritonRecSort='duration',tritonRecPs=15,tritonRecPage=1;
let migrationNotice=null;

const reloadGate=Metrics.createReloadGate();
let ubsOverviewOnly=false, requestUBSDetails=null, ubsShardIndex=null;
let ubsRepositoryDetails=new Map(), ubsRepositoryErrors=new Map();
function num(n,d=2){return Units.number(n,d);}
const date=Units.shanghaiDate;
function minute(ms){return Units.minutesValue(ms);}
function exact(ms){if(ms==null)return '—';return ms<1000?num(ms,0)+' ms':num(ms/1000,3)+' s';}
function submissionText(p){const d=Metrics.submissionDetail(p,snapshot?.meta?.end_ms);if(d.ms==null)return '提交时间未确认';const src=d.source==='PR.created_at'?'创建':d.source==='operate_logs'?'推送提交':'代码提交';return `${date(d.ms)} · ${src}${p.submission_time_profile==='ubs-latest-code-submission-v1'?'':' · 按已采集事件'}`;}
function submissionFields(p){const d=Metrics.submissionDetail(p,snapshot?.meta?.end_ms);return {ms:d.ms,source:d.source,status:d.status};}
function link(url,label){let safe='';try{const u=new URL(url);if(u.protocol==='https:'&&['gitcode.com','api.gitcode.com','ci.openeuler.openatom.cn','github.com'].includes(u.hostname))safe=u.href}catch{}return safe?`<a href="${esc(safe)}" target="_blank" rel="noreferrer">${label} <svg class="icon icon-sm" aria-hidden="true"><use href="#i-external-link"/></svg></a>`:label;}
function pill(key,group=resultName){return `<span class="pill ${esc(key)}">${esc(group[key]||key)}</span>`;}
function counts(bs){return Object.fromEntries(Object.keys(resultName).map(k=>[k,bs.filter(b=>b.status===k).length]));}
function metricHTML(s){return `<div class="metric-value" title="平均 ${exact(s.mean)} / P90 ${exact(s.p90)}">${minute(s.mean)}<span>/ ${minute(s.p90)}</span></div><span class="sample">${s.n} 个有效 PR${s.n===1?' · 样本不足':''}</span>`;}
function resultHTML(bs){const c=counts(bs);const icons={success:'i-check',failure:'i-x',running:'i-clock',cancelled:'i-x',skipped:'i-alert-triangle',incomplete:'i-alert-triangle'};return `<div class="results">${Object.entries(c).filter(([,n])=>n).map(([s,n])=>`<span class="result-dot ${s}" title="${resultName[s]} ${n} 批"><svg class="icon icon-sm" aria-hidden="true"><use href="#${icons[s]}"/></svg>${n}</span>`).join('')||'—'}</div>`;}
function triggerHTML(p){const c=Metrics.triggerCounts(p);return `<div class="trigger-counts"><span>创建 ${c.create}</span><span>推送 ${c.push}</span><span class="${c.retest?'has-retest':''}">重跑 ${c.retest}</span></div><small class="sample">执行 ${p.batches.length} 批${c.other?' · 其他请求 '+c.other:''}${c.unlinked?' · '+c.unlinked+' 个请求未关联门禁':''}${c.unknownBatches?' · '+c.unknownBatches+' 批触发来源未确认':''}</small>`;}
function failedHTML(p){const b=Metrics.failedWait(p);return b?`<small class="failed-wait">失败等待 ${minute(b.e2e_ms)} 分钟 · #${b.number}${b.cancelled?' · 中止/未执行':''}</small>`:'';}
/* EC-012: 质量页模板与视图已退役，但关注模型(qualityRows/exportConcerns)作为
   UDR-019 去重关注口径保留；renderQuality 仅在旧 ubs-quality 视图被路由到时调用，
   该视图已不再可达，故不产生 qualityContent 空引用。 */
function qualityRows(){const rows=[];for(const p of filtered){for(const reason of p.issues||[])rows.push([p.number,'PR',reason]);for(const b of p.batches){for(const reason of b.issues||[])rows.push([p.number,'#'+b.number,reason]);if(b.status==='running')rows.push([p.number,'#'+b.number,'仍在执行：排除主要耗时统计']);}}for(const e of snapshot.meta.errors||[])rows.push(['采集',e.source,e.reason]);return rows;}
let filterUndo=null;
function renderFilterAction(){
  const current=readFilters(), button=$('reset');
  const active=Boolean(current.query.trim()||current.state);
  if(active)filterUndo=null;
  button.hidden=!filterUndo&&!active;
  button.textContent=filterUndo?'撤销清除':'清除筛选';
}
function readFilters(){return {query:$('query').value,state:$('state').value};}
/* UDR-020: the records/quality list state (S/L conditions, sort, page size,
   page) round-trips through the #projects/ubs/{records|quality} query. Default
   values are omitted so the canonical URL stays short and stable. */
function recordsState(){return {q:$('query').value,entity:entity,repository:'gitcode:openeuler/'+currentRepository,branch:snapshot?.meta?.branch||'',from:snapshot?.meta?.start_ms??repositoryIndex?.start_ms??'',to:snapshot?.meta?.end_ms??repositoryIndex?.end_ms??'',basis:'pr_created_at',sort:$('sort').value,tm:$('tableMetric').value,state:$('state').value,ps:pageSize,page:page,pr:detailPR?detailPR.number:'',batch:detailChoice?.batch?.url??''};}
function recordsUrl(){if(view==='ubs'){const state=$('state').value;return '#projects/ubs/overview'+Router.serializeQuery(state?{state}:{});}if(view==='triton'&&tritonRecordsMode){const s={sort:tritonRecSort,ps:tritonRecPs,page:tritonRecPage},def={sort:'duration',ps:15,page:1},clean={};for(const k of Object.keys(s))if(String(s[k])!==String(def[k]))clean[k]=s[k];return '#projects/triton/records'+Router.serializeQuery(clean);}if(view!=='ubs-repo')return null;const task='records',s=recordsState(),def={q:'',entity:'prs',repository:'',branch:'',from:'',to:'',basis:'pr_created_at',sort:entity==='batches'?'duration':'e2e',tm:'total',state:'',tf:'',qf:'',ps:15,page:1,pr:'',batch:''},clean={};for(const k of Object.keys(s))if(String(s[k])!==String(def[k]))clean[k]=s[k];return '#projects/ubs/'+task+Router.serializeQuery(clean);}
function syncRecordsUrl(mode){const url=recordsUrl();if(url==null||url===location.hash)return;(mode==='push'?history.pushState:history.replaceState).call(history,null,'',url);}
function renderActiveConditions(analysisSet){const f=readFilters(),parts=[];if(f.state)parts.push('PR 状态＝'+$('state').selectedOptions[0].textContent);const active=parts.length>0;$('activeConditions').hidden=!active;if(active){$('activeConditions').innerHTML='<span>列表定位：'+parts.map(esc).join(' · ')+'</span><strong>有效分母 '+analysisSet.length+' 个 PR</strong>';}}
/* UDR-018: common records task. The analysis set S stays PR-level (KPI/chart);
   the list L switches entity: batches by default, or PRs where a PR E2E profile
   exists. The batch list derives from S with the stable sort/pagination model. */
function buildBatchList(source,listSet,query,sort){const all=Records.ubsBatchRecords({meta:source.meta,prs:listSet});const searched=QueryState.selectList(all,query,[r=>r.pr,r=>r.title,r=>r.author,r=>r.sha,r=>r.number,r=>r.batch_id]);return Records.sortRecords(searched,sort||'duration','desc');}
const ubsSelection=Records.cacheSelection((source,state,query,entity,sort,actions)=>{
 const listSet=Metrics.filterPRs(source.prs,{state});
 const prSort=entity==='batches'?'e2e':sort;
 const listMetric=actions&&entity!=='batches'?p=>({e2e_ms:Metrics.prRunMaxima(p).duration_ms}):undefined;
 return {
  filtered:Metrics.sortPRs(Metrics.searchPRs(listSet,query),prSort,source.meta?.end_ms,listMetric),
  batchList:entity==='batches'?buildBatchList(source,listSet,query,sort):[],
 };
});
/* UAR-003: the sort select's options depend on the entity, so any code path that
   changes entity must rebuild the options *before* assigning the sort value;
   assigning a value to a select whose options still describe another entity is
   silently dropped by native selects (CP-03). */
const SORT_OPTIONS={batches:[['duration','E2E 从长到短'],['start','开始时间从新到旧'],['queue','排队从长到短']],prs:[['e2e','代表 E2E 从长到短'],['batches','批次数从多到少'],['submitted','提交时间从新到旧']]};
function setEntitySort(ent,desired){const key=ent==='batches'?'batches':'prs',opts=key==='prs'&&repositoryIndex?.actions_snapshot?SORT_OPTIONS.prs.map(([key,label])=>[key,key==='e2e'?'最长门禁耗时从长到短':label]):SORT_OPTIONS[key],vals=opts.map(o=>o[0]);if(desired==='created')desired='submitted';$('sort').innerHTML=opts.map(o=>`<option value="${o[0]}">${o[1]}</option>`).join('');$('sort').value=vals.includes(desired)?desired:vals[0];}
function renderEntityChrome(){const actions=repositoryIndex?.actions_snapshot;const batch=entity==='batches',prev=$('sort').value;$('entity').value=entity;$('recordTitle').textContent=batch?'执行批次明细':'PR 效率明细';$('recordHint').textContent=batch?'专家执行批次视图：按 E2E 从长到短；点击批次进入其 PR 详情':actions?`数据截至 ${date(repositoryIndex.end_ms)}（北京时间） · 点击 PR 查看各次运行和子任务`:'默认按代表 E2E 从长到短；点击 PR 展开提交、重跑与子任务';$('tableMetric').hidden=batch||!!actions;$('export').hidden=batch;setEntitySort(entity,prev);$('recordHead').innerHTML=batch?'<tr><th>批次 / PR</th><th>状态</th><th>开始时间</th><th>E2E</th><th>排队</th><th></th></tr>':actions?'<tr><th>PR / 提交时间</th><th>状态</th><th>触发方式 / 执行次数<small>平台事件数</small></th><th>批次结果<small>成功 / 失败 / 不完整</small></th><th class="num" data-run-max title="取同一 PR 已通过或失败的门禁运行时长最大值，按运行开始至结束计算">最长门禁耗时<small>分钟</small></th><th class="num" title="同一 PR 各次门禁中，已观测 Job 排队时长的最大值">最长排队耗时<small>分钟</small></th><th></th></tr>':'<tr><th>PR / 提交时间</th><th>状态</th><th>触发方式 / 执行次数<small>平台事件数</small></th><th>批次结果<small>成功 / 失败 / 不完整</small></th><th>E2E <small>代表批次</small></th><th class="num">x86 <small>代表批次</small></th><th class="num">ARM <small>代表批次</small></th><th class="num">DT <small>代表批次</small></th><th></th></tr>';}
function renderBatchTable(){const pages=Math.max(1,Math.ceil(batchList.length/pageSize));page=Math.min(page,pages);const rows=batchList.slice((page-1)*pageSize,page*pageSize);$('prCount').textContent=batchList.length;$('prRows').innerHTML=rows.map(b=>`<tr data-batch="${esc(b.batch_id)}" data-batch-pr="${b.pr}"><td><button class="pr-title" title="${esc(b.title)}"><b>#${b.pr}</b>${esc(b.title)}</button><small class="pr-meta">Trigger #${esc(b.number??'—')} · ${date(b.start_at)}</small></td><td>${pill(b.status)}</td><td>${date(b.start_at)}</td><td><div class="metric-value">${minute(b.duration_ms)}</div><small class="sample">E2E</small></td><td><div class="metric-value">${minute(b.queue_ms)}</div><small class="sample">排队</small></td><td><svg class="icon icon-sm" style="color:var(--text-3)" aria-hidden="true"><use href="#i-chevron-right"/></svg></td></tr>`).join('')||'<tr><td colspan="6"><div class="empty">当前无匹配批次，请调整筛选条件。</div></td></tr>';$('prRows').querySelectorAll('tr[data-batch]').forEach(r=>r.onclick=()=>openDetail(Number(r.dataset.batchPr),r.dataset.batch));$('pageInfo').textContent=`${page} / ${pages}`;$('prev').disabled=page<=1;$('next').disabled=page>=pages;const label={duration:'E2E 从长到短；未知最后，同值按批次身份',start:'开始时间从新到旧',queue:'排队从长到短'};$('rowInfo').textContent=`显示 ${batchList.length?(page-1)*pageSize+1:0}–${Math.min(page*pageSize,batchList.length)} / ${batchList.length} 条 · ${label[$('sort').value]||''}`;}
const engineTaskNames={build:'构建',ut:'单元测试',it:'集成测试'};
function repoTaskKinds(){
 return repositoryIndex?.actions_snapshot&&snapshot?.meta.repository==='openeuler/ubs-engine'
   ? ['build','ut','it'] : ['x86','arm','dt'];
}
function renderRepoAnalysis(){
 const actions=repositoryIndex?.actions_snapshot;
 if($('trendTitle'))$('trendTitle').textContent=actions?'首次门禁反馈趋势':'E2E 耗时趋势';
 const analysisSet=snapshot.prs;
 const kinds=repoTaskKinds();
 if($('taskChartScope'))$('taskChartScope').textContent=kinds[0]==='build'?'首次反馈运行内，各类取执行最久的任务 · 分钟':'每个 PR 代表批次任务 · 分钟';
 const s=Metrics.aggregate(analysisSet,kinds);
 const c=counts(analysisSet.flatMap(p=>p.batches));
 $('kpis').innerHTML=kpiHTML(analysisSet);
 const pct=analysisSet.length?s.e2e.n/analysisSet.length*100:0;$('coverage').innerHTML=`<strong><svg class="icon icon-sm" aria-hidden="true"><use href="#i-target"/></svg> PR 有效覆盖 ${num(pct,1)}% (${s.e2e.n}/${analysisSet.length})</strong><span class="track"><i style="width:${pct}%"></i></span><span>辅助：全部批次结果 · 成功 ${c.success} · 失败 ${c.failure} · 执行中 ${c.running}${actions?' · 取消 '+c.cancelled+' · 跳过 '+c.skipped:''} · 不完整 ${c.incomplete}</span>`;
 drawTrend(analysisSet);
 drawTasks(s,kinds);
 $('chartMetric').onchange=()=>drawTasks(s,kinds);
}
function render(){
 renderFilterAction();
 if(view==='ubs'){renderRepositories();return}
 if(view!=='ubs-repo'||!snapshot)return;
 const f=readFilters(),analysisSet=snapshot.prs;
 renderActiveConditions(analysisSet);
 ({filtered,batchList}=ubsSelection(snapshot,f.state,f.query,entity,$('sort').value,repositoryIndex?.actions_snapshot));
 if(entity==='batches')renderBatchTable();
 else renderTable();
 $('footerMeta').textContent=entity==='batches'?`${batchList.length} 批次 · ${analysisSet.length} PR · 采集于 ${date(Date.parse(snapshot.meta.collected_at))}`:`${filtered.length} PR · ${filtered.reduce((n,p)=>n+p.batches.length,0)} BATCHES · 采集于 ${date(Date.parse(snapshot.meta.collected_at))}`;
}
function drawTrend(prs){const groups={};for(const p of prs){const m=Metrics.prMetrics(p);if(m.e2e_ms==null)continue;const d=date(p.created_ms,true);(groups[d]??=[]).push(m.e2e_ms)}const series=Object.keys(groups).sort().map(d=>({d,...Metrics.statsWithP50(groups[d])}));if(!series.length){$('trend').innerHTML='<div class="empty">没有可用于趋势的有效耗时样本</div>';return}const W=660,H=196,L=48,R=18,T=14,B=32,max=Math.max(...series.map(s=>s.p90/60000),.01)*1.15;const x=i=>L+(W-L-R)*(series.length===1?.5:i/(series.length-1)),y=v=>T+(H-T-B)*(1-v/60000/max);let svg='';for(let i=0;i<4;i++){const value=max*i/3,yy=y(value*60000);svg+=`<line class="grid-line" x1="${L}" y1="${yy}" x2="${W-R}" y2="${yy}"/><text class="axis-text" x="${L-10}" y="${yy+3}" text-anchor="end">${num(value,1)}</text>`}const points=key=>series.map((s,i)=>`${x(i)},${y(s[key])}`).join(' ');svg+=`<polygon class="area-fill" points="${x(0)},${H-B} ${points('mean')} ${x(series.length-1)},${H-B}"/><line class="guide" id="trendGuide" x1="0" x2="0" y1="${T}" y2="${H-B}" visibility="hidden"/><polyline class="p90-line" points="${points('p90')}"/><polyline class="mean-line" points="${points('mean')}"/><polyline class="median-line" points="${points('p50')}"/>`;const step=series.length>1?(W-L-R)/(series.length-1):W;series.forEach((s,i)=>{svg+=`<g class="mark-hit" tabindex="0" role="img" data-i="${i}" aria-label="日期 ${s.d} · 平均 ${minute(s.mean)} · P50 ${minute(s.p50)} · P90 ${minute(s.p90)} 分钟 · n=${s.n}"><rect class="hit-area" x="${Math.max(L,x(i)-step/2)}" y="${T}" width="${step}" height="${H-T-B}"/><circle class="dot" cx="${x(i)}" cy="${y(s.mean)}" r="3"/></g>`});series.forEach((s,i)=>{if(i===series.length-1||(i%Math.max(1,Math.ceil(series.length/6))===0&&i<series.length-1-Math.ceil(series.length/12)))svg+=`<text class="axis-text" x="${x(i)}" y="${H-9}" text-anchor="middle">${s.d.slice(5)}</text>`});svg+=`<rect class="dot-hit" x="${Math.max(0,L-step/2)}" y="${T}" width="${W-R-L+step}" height="${H-T-B}"/><circle class="dot" id="trendHoverDot" r="4.5" visibility="hidden"/>`;$('trend').innerHTML=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="按 PR 创建日期统计的 E2E 平均与 P90 趋势">${svg}</svg><div class="chart-tip" hidden></div>`;const svgEl=$('trend').querySelector('svg'),tip=$('trend').querySelector('.chart-tip'),hoverDot=$('trendHoverDot'),guide=$('trendGuide');const showTip=i=>{const s=series[i],cx=x(i),cy=y(s.mean);hoverDot.setAttribute('cx',cx);hoverDot.setAttribute('cy',cy);hoverDot.setAttribute('visibility','visible');guide.setAttribute('x1',cx);guide.setAttribute('x2',cx);guide.setAttribute('visibility','visible');tip.hidden=false;tip.innerHTML=`${s.d}<br>平均 <b>${minute(s.mean)}</b> · P50 <b>${minute(s.p50)}</b> · P90 <b>${minute(s.p90)}</b> 分钟<br>n=${s.n}`;const box=$('trend').getBoundingClientRect(),wpx=cx/W*box.width;let left=wpx+12;if(left+160>box.width)left=wpx-172;tip.style.left=Math.max(0,left)+'px';tip.style.top=Math.max(8,cy/H*box.height-14)+'px'},hideTip=()=>{tip.hidden=true;hoverDot.setAttribute('visibility','hidden');guide.setAttribute('visibility','hidden')};svgEl.addEventListener('mousemove',e=>{const r=svgEl.getBoundingClientRect(),px=(e.clientX-r.left)/r.width*W;let i=Math.round((px-L)/step);i=Math.max(0,Math.min(series.length-1,i));showTip(i)});svgEl.addEventListener('mouseleave',hideTip);svgEl.addEventListener('focusin',e=>{const g=e.target.closest&&e.target.closest('.mark-hit');if(g)showTip(+g.dataset.i)});svgEl.addEventListener('focusout',e=>{if(e.target.closest&&e.target.closest('.mark-hit'))hideTip()});}
function drawTasks(s,kinds){const field=$('chartMetric').value;const max=Math.max(...kinds.map(k=>Math.max(s[k][field].p90||0,s[k][field].mean||0)),1)*1.15;$('taskChart').innerHTML=kinds.map(k=>{const z=s[k][field];return `<div class="task-bar"><div class="task-bar-head"><span>${engineTaskNames[k]||taskName[k]}</span><small>${minute(z.mean)} / ${minute(z.p90)} <span title="有效样本数">· n=${z.n}</span></small></div><div class="bar-track" title="平均 ${exact(z.mean)} / P90 ${exact(z.p90)}"><div class="bar-fill" style="width:${(z.mean||0)/max*100}%"></div>${z.p90!=null?`<i class="bar-tick" style="left:${z.p90/max*100}%"></i>`:''}</div></div>`}).join('');}
function renderTable(){const actions=repositoryIndex?.actions_snapshot;const pages=Math.max(1,Math.ceil(filtered.length/pageSize));page=Math.min(page,pages);const rows=filtered.slice((page-1)*pageSize,page*pageSize),field=$('tableMetric').value;$('prCount').textContent=filtered.length;$('prRows').innerHTML=rows.map(p=>{const s=actions?null:Metrics.prMetrics(p);const maxima=actions?Metrics.prRunMaxima(p):null;return `<tr data-pr="${p.number}"><td><button class="pr-title" title="${esc(p.title)}"><b>#${p.number}</b>${esc(p.title)}</button><small class="pr-meta">${submissionText(p)}${p.author?' · '+esc(p.author):''}${p.merged_ms?' · 合入 '+date(p.merged_ms,true):''}</small></td><td>${pill(p.state,stateName)}</td><td>${triggerHTML(p)}</td><td>${resultHTML(p.batches)}${actions?'':failedHTML(p)}</td>${maxima?['duration_ms','queue_ms'].map(field=>`<td class="num"><div class="metric-value" title="${exact(maxima[field])}">${minute(maxima[field])}</div></td>`).join(''):`<td><div class="metric-value" title="${s.representative_batch_number!=null?(p.feedback?'Actions #':'Trigger #')+s.representative_batch_number+' · ':''}${exact(s.e2e_ms)}">${minute(s.e2e_ms)}</div><small class="sample">${s.representative_batch_number!=null?(p.feedback?'Actions #':'Trigger #')+s.representative_batch_number:'无有效批次'}</small></td>${repoTaskKinds().map(k=>`<td class="num"><div class="metric-value" title="${exact(s[k][field+'_ms'])}">${minute(s[k][field+'_ms'])}</div></td>`).join('')}`}<td><svg class="icon icon-sm" style="color:var(--text-3)" aria-hidden="true"><use href="#i-chevron-right"/></svg></td></tr>`}).join('')||'<tr><td colspan="'+(actions?7:9)+'"><div class="empty">当前无匹配 PR，请调整筛选条件。</div></td></tr>';$('prRows').querySelectorAll('tr[data-pr]').forEach(r=>r.onclick=()=>openDetail(Number(r.dataset.pr)));$('pageInfo').textContent=`${page} / ${pages}`;$('prev').disabled=page<=1;$('next').disabled=page>=pages;const label={e2e:repositoryIndex?.actions_snapshot?'最长门禁耗时从长到短':'代表 E2E 从长到短；相同 E2E 按提交时间从新到旧',batches:'批次数从多到少；相同批次数按提交时间从新到旧',submitted:'提交时间从新到旧；未知最后，同值按 PR 编号从大到小'};$('rowInfo').textContent=`显示 ${filtered.length?(page-1)*pageSize+1:0}–${Math.min(page*pageSize,filtered.length)} / ${filtered.length} 条 · ${label[$('sort').value]}`;}
function renderQuality(){const rows=qualityRows();$('qualityContent').innerHTML=`<p class="quality-intro">当前筛选共有 ${rows.length} 条质量提示。无请求时间的批次仍可查看 Jenkins 耗时，但不进入 E2E 平均/P90。</p><div class="quality-list">${rows.map(r=>`<div class="quality-row"><a href="#" data-open="${esc(r[0])}">${typeof r[0]==='number'?'PR #':''}${esc(r[0])}</a><span>${esc(r[1])}</span><span class="reason">${esc(r[2])}</span></div>`).join('')||'<div class="empty">当前筛选无数据质量问题</div>'}</div>`;$('qualityContent').querySelectorAll('[data-open]').forEach(a=>a.onclick=e=>{e.preventDefault();if(Number(a.dataset.open))openDetail(Number(a.dataset.open))});}
function navigate(hash){const newRoute=Router.parseRoute(hash);if(newRoute){if(newRoute.view==='workbench'){history.replaceState(null,'','#projects/ubs/overview');applyProjectRoute({view:'projects',project:'ubs',task:'overview',query:{}});return;}const canonical=Router.formatRoute(newRoute);if(canonical!==location.hash)history.pushState(null,'',canonical);applyProjectRoute(newRoute);return;}const raw=String(hash||'').replace(/^#/,'');if(raw.startsWith('projects/')){const parts=raw.split('?')[0].split('/');if(location.hash!=='#'+raw)history.pushState(null,'','#'+raw);unavailableProjectTask({project:parts[1]||'未知项目',task:parts[2]||'未知任务'},'此项目任务未提供或地址无效。');return;}/* EC-009: 旧哈希先经 legacyIntent 规范化到三规范页，replaceState 更新地址并保留可用条件；非法/未知格式仍走 resolve 兜底。 */const intent=Router.legacyIntent(hash);if(intent&&intent.view==='projects'){const canonical=Router.formatRoute(intent);if(location.hash!==canonical)history.replaceState(null,'',canonical);applyProjectRoute(intent);return;}const canonical=Router.resolve(hash);if(canonical!==location.hash){/* REQ-036: 直接目标导航（选择器切仓、返回总览、列表下钻）推进历史，后退逐步回退；仅旧链接或非法格式的规范化替换当前记录，避免多余中间条目。 */if(hash===canonical)history.pushState(null,'',canonical);else history.replaceState(null,'',canonical);}applyRoute(Router.parseHash(canonical));}
function renderTritonView(){const el=document.getElementById('triton-view');if(!window.TritonView){el.innerHTML=window.tritonPayload?'<div class="notice">Triton 视图脚本未加载</div>':'<div class="empty">Triton 视图脚本未加载</div>';return}if(window.tritonPayload){try{window.TritonView.render(window.tritonPayload,el)}catch(err){console.warn(err);el.innerHTML='<div class="empty">Triton 视图渲染失败</div>';return}let n=el.querySelector('[data-role="tritonError"]');if(tritonStatus==='failed'){if(!n){n=document.createElement('div');n.className='notice';n.setAttribute('role','status');n.setAttribute('data-role','tritonError');el.insertBefore(n,el.firstChild)}n.textContent='Triton 数据重新读取失败：'+(tritonError||'未知错误')+'；当前仍显示上一次成功读取的数据。'}else if(n)n.remove();const route=Router.parseRoute(location.hash);const bid=route&&route.query&&route.query.batch;if(bid!=null){const b=window.tritonPayload.batches.find(x=>String(x.id!=null?x.id:x.action_url)===String(bid));if(b)openTritonDetail(b);else{if(window.TritonView?.clearDetailBatch)window.TritonView.clearDetailBatch();closeDetailContext();}}else if(tritonDetailBatch||$('detail').open){closeDetailContext();}return}if(tritonStatus==='failed'){el.innerHTML='<div class="empty">Triton 数据读取失败：'+esc(tritonError||'未知错误')+'。请重新加载快照。</div>';return}if(tritonStatus==='loading'){el.innerHTML='<div class="empty">正在读取 Triton 数据…</div>';return}el.innerHTML='<div class="empty">暂无 Triton 数据</div>'}
/* UDR-018: Triton 记录任务复用公共记录模型（Records.tritonBatchRecords）——
   同一批次记录任务同时驱动 UBS 与 Triton。批次稳定身份去重，未知 PR 身份保留
   独立来源记录（不伪造 PR 汇总），排序先于分页、未知值恒列末位。 */
function tritonRecordList(){const rows=window.tritonPayload&&Array.isArray(window.tritonPayload.batches)?window.tritonPayload.batches:[];return Records.tritonBatchRecords(rows,'github:triton-lang/triton-ascend');}
function renderTritonRecords(){const el=document.getElementById('triton-view');if(!window.tritonPayload){if(tritonStatus==='failed'){el.innerHTML='<div class="empty">Triton 数据读取失败：'+esc(tritonError||'未知错误')+'。UBS 数据不受影响；请重新加载。</div>';return}if(tritonStatus==='loading'){el.innerHTML='<div class="empty">正在读取 Triton 数据…</div>';return}el.innerHTML='<div class="empty">暂无 Triton 数据</div>';return}const all=tritonRecordList();const raw=window.tritonPayload.batches||[];const batchById=new Map(raw.map(x=>[String(x.id!=null?x.id:x.action_url),x]));const sorted=Records.sortRecords(all,tritonRecSort,'desc');const paged=Records.paginate(sorted,tritonRecPage,tritonRecPs);tritonRecPage=paged.page;const head='<tr><th>批次 / PR</th><th>状态</th><th>开始时间</th><th>E2E</th><th>排队</th><th>来源</th></tr>';const body=paged.rows.map(r=>`<tr data-batch="${esc(r.batch_id)}"${r.pr!=null?' data-pr="'+r.pr+'"':''}><td>${r.pr!=null?`<b class="pr">PR #${r.pr}</b> · ${esc(r.title||'')}<small class="pr-meta">${esc(r.batch_id)}</small>`:`<span class="pr">未知 PR 身份</span><small class="pr-meta">${esc(r.batch_id)}</small>`}</td><td>${pill(r.status)}</td><td>${date(r.start_at)}</td><td><div class="metric-value">${minute(r.duration_ms)}</div><small class="sample">E2E</small></td><td><div class="metric-value">${minute(r.queue_ms)}</div><small class="sample">排队</small></td><td>${link(r.source_url,'查看')}</td></tr>`).join('')||'<tr><td colspan="6"><div class="empty">当前无匹配批次。</div></td></tr>';el.innerHTML=`<section class="panel"><div class="panel-head"><div><h2>批次记录 <span class="count">${paged.total}</span></h2><p>按 Triton 批次稳定身份去重；未知 PR 身份保留独立来源记录，不伪造 PR 汇总。排序先于分页，未知值恒列末位。</p></div></div><div class="table-scroll"><table class="pr-table records"><thead>${head}</thead><tbody>${body}</tbody></table></div><div class="table-foot"><span data-role="rowInfo"></span><div class="pager"><label class="page-size">每页<select data-role="pageSize" aria-label="每页条数"><option value="15">15</option><option value="30">30</option><option value="50">50</option></select></label><label>排序<select data-role="sort" aria-label="排序"><option value="duration">E2E 从长到短</option><option value="start">开始时间从新到旧</option><option value="queue">排队从长到短</option></select></label><button data-role="prev" class="button">上一页</button><span data-role="pageInfo"></span><button data-role="next" class="button">下一页</button></div></div></section>`;const label={duration:'E2E 从长到短；未知最后，同值按批次身份',start:'开始时间从新到旧',queue:'排队从长到短'};el.querySelector('[data-role="rowInfo"]').textContent=`显示 ${paged.total?(paged.page-1)*paged.pageSize+1:0}–${Math.min(paged.page*paged.pageSize,paged.total)} / ${paged.total} 条 · ${label[tritonRecSort]||''}`;el.querySelector('[data-role="pageInfo"]').textContent=`${paged.page} / ${paged.pages}`;el.querySelector('[data-role="prev"]').disabled=paged.page<=1;el.querySelector('[data-role="next"]').disabled=paged.page>=paged.pages;const sortSel=el.querySelector('[data-role="sort"]'),psSel=el.querySelector('[data-role="pageSize"]');sortSel.value=tritonRecSort;psSel.value=String(tritonRecPs);sortSel.onchange=()=>{tritonRecSort=sortSel.value;tritonRecPage=1;renderTritonRecords();syncRecordsUrl('push');};psSel.onchange=()=>{tritonRecPs=Number(psSel.value);tritonRecPage=1;renderTritonRecords();syncRecordsUrl('push');};el.querySelector('[data-role="prev"]').onclick=()=>{tritonRecPage--;renderTritonRecords();syncRecordsUrl('push');};el.querySelector('[data-role="next"]').onclick=()=>{tritonRecPage++;renderTritonRecords();syncRecordsUrl('push');};el.querySelectorAll('tr[data-batch]').forEach(tr=>tr.onclick=e=>{if(e.target.closest('a'))return;const b=batchById.get(tr.dataset.batch);if(b)openTritonDetail(b);});}
function freshnessText(){const parts=[];const ubsTime=repositoryIndex?.generated_at;if(ubsTime)parts.push('UBS '+date(Date.parse(ubsTime)));if(window.tritonPayload?.collected_at)parts.push('TRITON '+date(Date.parse(window.tritonPayload.collected_at)));return parts.join(' · ');}
function updateFreshness(){const t=freshnessText();$('freshness').textContent=t?'快照采集 '+t:(ubsStatus==='loading'||tritonStatus==='loading'?'数据读取中…':'快照未读取');}
/* UDR-017: Triton detail reuses the same #detail skeleton as UBS (batch →
   workflow/attempt → jobs → source evidence), so list/chart/attention can all
   converge on one dialog. Unknown/qualified-out records stay locatable and the
   original workflow/attempt structure and evidence are preserved. */
function tritonBatchDetailHTML(b,collectedAt){const TC=window,w0=(b.workflows&&b.workflows[0])||{},dMin=ms=>Units.minutes(ms==null?null:ms),tStatus={success:'成功',failure:'失败',running:'执行中',cancelled:'取消',unknown:'未知'};const identity=b.pr!=null?`<b class="pr">PR #${b.pr}</b>${b.title?` · ${esc(b.title)}`:''}`:`<span class="pr">未知 PR 身份 · Run #${esc(w0.id||b.id)} · attempt ${esc(w0.attempt||1)}</span>`;const exclReasons={unresolved_pr_batch_identity:'PR 与提交批次身份未确认',running_observation:'执行中观测',non_sample_result:'当前结果不属完成样本',outside_integration_tests:'辅助检查，不属于 Integration Tests E2E',rerun_queue_start_unknown:'重跑前置排队起点未知，仅展示本 attempt 已观测跨度',legacy_metric_unverified:'旧口径尚未重新采集，不纳入 E2E',invalid_or_missing_duration:'时长证据无效或缺失'};const eligible=TC.sampleEligible?TC.sampleEligible(b):true;const excl=eligible?null:(exclReasons[b.e2e_exclusion_reason||(b.pr==null?'unresolved_pr_batch_identity':'non_sample_result')]||b.e2e_exclusion_reason);const sec=b.duration_seconds!=null?b.duration_seconds:null;const exactSec=sec==null?null:Units.exact(sec*1000);const durTxt=(eligible?'':'已观测 ')+dMin(sec==null?null:sec*1000)+(b.approximate?'*':'')+(exactSec!=null?` · 源精确值 ${exactSec}`:'');const startTxt=b.start_at?`${date(Date.parse(b.start_at))}${b.start_source?'（'+(TC.startSourceLabel?TC.startSourceLabel(b):esc(b.start_source))+'）':''}`:'无本次起点证据，E2E 留空';const endTxt=b.end_at?`结束：${date(Date.parse(b.end_at))}`:(b.status==='running'?'截至采集时间仍未结束':'完成端点证据不足');const evidence=`Triton 运行记录 · 采集于 ${collectedAt?date(Date.parse(collectedAt)):'—'} · Integration Tests E2E（单次 workflow 创建→最后 job 完成，含排队；并行不相加）；整套门禁时长未确定`;const focusDefs=[['a3-py310','A3 · py3.10'],['a3-py311','A3 · py3.11'],['a5-py312','A5 · py3.12']];const jobsHtml=focusDefs.map(([key,label])=>{const j=(b.focus_jobs||[]).find(x=>x.key===key);return j?`<div class="tip-job">${j.url?link(j.url,esc(label)):`<span class="link">${esc(label)}</span>`}<span>${j.status==='completed'?(j.conclusion==='success'?'完成':'异常'):esc(j.status||'未知')}</span><span>排队 ${dMin(j.wait_seconds==null?null:j.wait_seconds*1000)}${j.wait_seconds!=null?`（${Units.exact(j.wait_seconds*1000)}）`:''} · 执行 ${dMin(j.run_seconds==null?null:j.run_seconds*1000)}${j.run_seconds!=null?`（${Units.exact(j.run_seconds*1000)}）`:''}</span></div>`:`<div class="tip-job"><b>${esc(label)}</b><span class="missing">未触发或未发现该任务</span></div>`;}).join('');const wfHtml=(b.workflows||[]).map(w=>{const jobs=(w.jobs||[]).length?w.jobs.map(j=>`<span class="${j.conclusion==='failure'?'failed':''}">${esc(j.name)} · 等待 ${dMin(j.wait_seconds==null?null:j.wait_seconds*1000)} / 执行 ${dMin(j.run_seconds==null?null:j.run_seconds*1000)}${(j.failed_steps||[]).length?' · 失败步骤：'+j.failed_steps.map(esc).join('、'):''}</span>`).join(''):'<span>job 明细未获取</span>';return `<div class="workflow"><div class="wf-name">${link(w.url,esc(w.name)+' · attempt #'+w.attempt)}</div><div class="wf-time">${w.created_at?'发起 '+date(Date.parse(w.created_at))+' → '+(w.updated_at?'更新 '+date(Date.parse(w.updated_at)):'进行中'):''}</div><div class="jobs">${jobs}</div></div>`;}).join('');const source=b.action_url||w0.url||b.pr_url;return `<div class="detail-title"><h2>${identity}</h2>${pill(b.status,tStatus)}</div><div class="detail-meta">起点：${startTxt} · 合入分支：${esc(b.base_branch||'未知')} · ${endTxt}<br>SHA ${esc((b.sha||'未知').slice(0,7))}${b.kind==='rerun'?' · 重跑':''} · E2E 第 ${esc(b.e2e_index||1)}/${esc(b.e2e_total||1)} 次</div><div class="detail-evidence" data-role="evidence">${esc(evidence)}</div>${excl?`<div class="batch-issues">E2E 排除：${esc(excl)}</div>`:''}${(b.missing||[]).length?`<div class="batch-issues">${b.missing.map(esc).join('<br>')}</div>`:''}<section class="event-group"><div class="event-heading"><strong>GitHub Actions</strong><span>${(b.workflows||[]).length} workflow/attempt</span></div>${wfHtml||'<div class="batch-context">workflow 明细未获取</div>'}</section><section class="event-group"><div class="event-heading"><strong>重点任务</strong></div>${jobsHtml}</section><div class="detail-footer"><span>Integration Tests E2E ${durTxt}</span>${source?` · ${link(source,'打开 GitHub Actions')}`:''}</div>`;}
function tritonHistoryChoiceHTML(row, selected) {
 return `<button type="button" class="history-choice" data-history-id="${esc(row.id)}" aria-pressed="${row.id===selected.id}">${esc((row.sha||'未知 SHA').slice(0,7))} · ${esc(row.action_name||row.workflows?.[0]?.name||'运行')} · attempt ${esc(row.workflows?.[0]?.attempt||1)} · ${row.start_at?date(Date.parse(row.start_at)):'时间未知'} · ${Units.minutes(row.duration_seconds==null?null:row.duration_seconds*1000)} · ${esc(row.status)}</button>`;
}
function tritonHistoryHTML(b, batches) {
 const groups = window.prHistory(batches, b);
 return `<section class="pr-history" aria-label="PR 提交历史"><strong>已观测提交 · ${groups.length} 个 SHA</strong><p>当前快照中的 Integration Tests 运行；按首次观测排序，含选区外历史，不代表 PR 完整提交记录。</p>${groups.map((g,i)=>`<details ${g.rows.some(row=>row.id===b.id)?'open':''}><summary>提交 ${i+1} · ${esc((g.sha||'未知 SHA').slice(0,7))} · ${g.rows.length} 次运行</summary>${g.rows.map(row=>tritonHistoryChoiceHTML(row,b)).join('')}</details>`).join('')}</section>`;
}
function openTritonDetail(b, candidates) {
 if (!b) return;
 const dialog = $('detail'), body = $('detailBody');
 const { batches = [], collected_at: collectedAt } = window.tritonPayload || {};
 const overlap = candidates?.length > 1
  ? `<section class="pr-history" data-role="tritonHistoryOverlap"><strong>重叠位置：${candidates.length} 条记录</strong><div>${candidates.map(row=>tritonHistoryChoiceHTML(row,b)).join('')}</div></section>`
  : '';
 tritonDetailBatch = b;
 $('exportBatchTasks').hidden = true;
 $('exportBatches').hidden = true;
 body.innerHTML = overlap + `<div data-role="tritonPrHistory">${tritonHistoryHTML(b, batches)}</div><div data-role="tritonBatchEvidence">${tritonBatchDetailHTML(b, collectedAt)}</div>`;
 const selectHistory = event => {
  const button = event.target.closest('[data-history-id]');
  if (!button || !tritonDetailBatch) return;
  const next = batches.find(row => String(row.id) === button.dataset.historyId);
  if (!next || next.id === tritonDetailBatch.id) return;
  const scroll = dialog.scrollTop;
  if (next.pr == null || next.pr !== tritonDetailBatch.pr) {
   body.querySelector('[data-role="tritonPrHistory"]').innerHTML = tritonHistoryHTML(next, batches);
  }
  tritonDetailBatch = next;
  window.TritonView?.setDetailBatch(next.id);
  body.querySelectorAll('[data-history-id]').forEach(choice => {
   choice.setAttribute('aria-pressed', String(choice.dataset.historyId === button.dataset.historyId));
  });
  const evidence = body.querySelector('[data-role="tritonBatchEvidence"]');
  evidence.innerHTML = tritonBatchDetailHTML(next, collectedAt);
  button.focus({ preventScroll: true });
  dialog.scrollTop = scroll;
  if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches && evidence.animate) {
   const activeAnimations = evidence.getAnimations();
   const style = getComputedStyle(evidence);
   const opacity = activeAnimations.length ? Number(style.opacity) : .72;
   activeAnimations.forEach(animation => animation.cancel());
   evidence.animate([{ opacity }, { opacity: 1 }], {
    duration: Number.parseFloat(style.getPropertyValue('--motion-content')),
    easing: style.getPropertyValue('--motion-ease').trim(),
   });
  }
 };
 body.querySelectorAll('[data-role="tritonPrHistory"], [data-role="tritonHistoryOverlap"]').forEach(group => {
  group.addEventListener('click', selectHistory);
 });
 if (!dialog.open) dialog.showModal();
 dialog.scrollTop = 0;
 dialog.scrollLeft = 0;
}
let closingForNavigation=false;function closeDetailContext(){if($('detail').open){closingForNavigation=true;try{$('detail').close();}finally{closingForNavigation=false;}}detailPR=null;detailRepo=null;detailSnapshot=null;detailChoice=null;tritonDetailBatch=null;if(window.TritonView?.clearDetailBatch)window.TritonView.clearDetailBatch();}
function leaveTriton(next){if(view==='triton'&&next!=='triton'&&window.TritonView?.deactivate)window.TritonView.deactivate();}
function markNavActive(project) {
  document.querySelectorAll('.side-nav [data-nav]').forEach(link => {
    const current = link.dataset.nav === project;
    link.classList.toggle('active', current);
    link.setAttribute('aria-current', current ? 'page' : 'false');
  });
}
function markNavActiveFromHash(){const route=Router.parseRoute(location.hash);if(route&&route.view==='projects'){markNavActive(route.project);return;}const raw=String(location.hash||'').replace(/^#/,'');markNavActive(raw.startsWith('triton')?'triton':'ubs');}
function renderSideNav(){const nav=$('sideTasks');if(!nav)return;const communities=(window.Shell&&Shell.COMMUNITIES)||[{id:'ubs',label:'UBSCore',entry:'#projects/ubs/overview',icon:'i-layout-grid'},{id:'triton',label:'Triton-Ascend',entry:'#projects/triton/engineering',icon:'i-target'}];nav.innerHTML=communities.map(c=>`<a href="${esc(c.entry)}" class="nav-item" data-nav="${esc(c.id)}" title="${esc(c.label)}"><svg class="icon"><use href="#${esc(c.icon||'i-chevron-right')}"/></svg>${esc(c.label)}</a>`).join('');nav.onclick=selectCommunity;markNavActiveFromHash();}
function selectCommunity(event) {
  const link = event.target.closest('[data-nav]');
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  if (link.dataset.nav === (view === 'triton' ? 'triton' : 'ubs')) return;
  event.preventDefault();
  navigate(link.hash);
  $('pageTitle').focus({ preventScroll: true });
  window.scrollTo({ top: 0, behavior: 'instant' });
}
function unavailableProjectTask(route,reason){
 leaveTriton(null);closeDetailContext();view='unsupported';filterUndo=null;$('filters').hidden=true;document.querySelectorAll('main > .export-notice').forEach(n=>n.remove());for(const id of ['ubs-view','ubs-repo-view','triton-view'])$(id).hidden=true;$('project-task-view').hidden=false;
 $('project-task-view').innerHTML=`<h2>${esc(route.project)} · ${esc(route.task)}</h2><p role="status">${esc(reason)}</p><a class="button" href="#projects/ubs/overview">返回总览</a>`;
 markNavActive(route.project||null);
 $('crumb').textContent='监控中心 / '+route.project+' / '+route.task;document.title=route.project+' · '+route.task+' · 未提供';$('pageSubtitle').textContent=reason;
}
function applyProjectRoute(route){
 const q=route.query||{};
 const tritonKeys=['repository','branch','q','filter','npu','showAll','unknown','from','to','batch'];
 let retiredFilters=[];let sortUpgraded=false;
 if(q.repository&&typeof q.repository!=='string'){unavailableProjectTask(route,'不支持重复或无效的仓库条件。');return;}
 if(!['ubs','triton'].includes(route.project)){unavailableProjectTask(route,'未找到此项目的已接入视图。');return;}
 /* ADR-019: 退役任务集中迁移表——method 与 Triton 的质量/采集页统一折叠到当前社区的规范页，并给出可见说明。 */
 if(route.task==='method'||((route.task==='quality'||route.task==='collection')&&route.project==='triton')){const triton=route.project==='triton',target=triton?{view:'projects',project:'triton',task:'engineering'}:{view:'projects',project:'ubs',task:'overview'};history.replaceState(null,'',Router.formatRoute(target));migrationNotice=triton?{domain:'triton',text:'此任务页已退役，已并入 Triton-Ascend 工程效能页。'}:{domain:'ubs',text:'此任务页已退役，已回到 UBS 总览。'};applyRoute({domain:triton?'triton':'ubs'});$('notice').hidden=false;$('notice').textContent=migrationNotice.text;return;}
 /* EC-009/EC-012: 退役页(质量/采集)折叠——能确定仓库则回该仓工程效能，否则回所属社区入口。 */
 if((route.task==='quality'||route.task==='collection')&&route.project==='ubs'){let repo=null;if(route.task==='quality'&&typeof q.repository==='string'&&q.repository!=='all'){const st=/^gitcode:openeuler\/([^/]+)$/.exec(q.repository);repo=st?st[1]:(q.repository.includes(':')?null:q.repository);}const target={view:'projects',project:'ubs',task:repo?'engineering':'overview',query:repo?{repository:repo}:{}};history.replaceState(null,'',Router.formatRoute(target));applyRoute({domain:'ubs',...(repo?{repo}:{})});return;}
 if(route.project==='triton'){
  if(q.repository&&q.repository!=='github:triton-lang/triton-ascend'&&q.repository!=='all'){unavailableProjectTask(route,'未找到此项目中的仓库。');return;}
  if(!['overview','engineering','trends','records'].includes(route.task)||q.entity==='prs'){unavailableProjectTask(route,'当前项目未提供此任务视图；已提供趋势与批次综合视图。');return;}
  /* EC-003: batch records merge into the engineering page — one S drives the
     summary, two diagnostic charts and the single records list; the legacy
     #projects/triton/records address collapses to the canonical engineering URL. */
  if(route.task==='records'){const keep={};for(const k of tritonKeys)if(q[k]!=null)keep[k]=q[k];history.replaceState(null,'',Router.formatRoute({view:'projects',project:'triton',task:'engineering',query:keep}));}
  applyRoute({domain:'triton'});
  return;
 }else{
  if(!['overview','engineering','trends','records'].includes(route.task)){unavailableProjectTask(route,'当前兼容页面未提供此任务视图。');return;}
  if(q.repository==='all'&&route.task!=='overview'){unavailableProjectTask(route,'当前兼容页面未提供全仓库的此任务视图，请选择单仓。');return;}
  let repository=q.repository;
  if(repository&&repository!=='all'){
   const stable=/^gitcode:openeuler\/([^/]+)$/.exec(repository);
   if(repository.includes(':')&&!stable){unavailableProjectTask(route,'未找到此项目中的仓库。');return;}
   repository=stable?stable[1]:repository;
   if(repositoryIndex&&!repositoryIndex.repositories.some(r=>r.name===repository)){unavailableProjectTask(route,'未找到此项目中的仓库。');return;}
  }else repository=route.task==='overview'?null:'ubs-engine';
  /* ADR-008/UAR-008: every single-repo work page (engineering/trends/records)
     rebuilds its complete state from explicit defaults, then overlays only
     validated params — an omitted or invalid param never inherits residue from
     a previous route (CP-01/CP-12), so one share link renders identically in a
     fresh tab and a warm tab. */
  if(['engineering','trends','records'].includes(route.task)){$('query').value='';$('state').value='';$('tableMetric').value='total';pageSize=15;$('pageSize').value='15';page=1;}
  entity=(q.entity==='batches')?'batches':'prs';
  if(!repository){$('query').value='';$('state').value='';}
  const listQuery=repository?(Array.isArray(q.q)?q.q[0]:q.q):null;
  if(typeof listQuery==='string')$('query').value=listQuery;
  if(q.sort==='created')sortUpgraded=true;
  setEntitySort(entity,typeof q.sort==='string'?q.sort:undefined);
  if(typeof q.tm==='string'&&['total','queue','duration'].includes(q.tm))$('tableMetric').value=q.tm;
  if(typeof q.state==='string'&&['','open','merged','closed'].includes(q.state))$('state').value=q.state;
  if(typeof q.tf==='string')retiredFilters.push('触发方式');
  if(typeof q.qf==='string')retiredFilters.push('数据完整性');
  if(['15','30','50'].includes(String(q.ps))){pageSize=Number(q.ps);$('pageSize').value=String(q.ps);}
  if(q.page&&/^\d+$/.test(q.page))page=Math.max(1,Number(q.page));
  const pendingPr=(q.pr&&/^\d+$/.test(q.pr))?Number(q.pr):null;
  const pendingBatch=typeof q.batch==='string'?q.batch:null;
  const urlFrom=(q.from&&/^\d+$/.test(q.from))?Number(q.from):null;
  const urlTo=(q.to&&/^\d+$/.test(q.to))?Number(q.to):null;
  const urlBranch=typeof q.branch==='string'?q.branch:null;
  applyRoute({domain:'ubs',...(repository?{repo:repository}:{})});
  let scopeNotice=null;
  if((urlFrom!=null||urlTo!=null||urlBranch!=null)&&snapshot){const meta=snapshot.meta||{};const ok=(urlFrom==null||meta.start_ms===urlFrom)&&(urlTo==null||meta.end_ms===urlTo)&&(urlBranch==null||meta.branch===urlBranch);if(!ok)scopeNotice='URL 中的时间范围或分支与当前快照不符（快照可能已更新），已按当前快照显示。';}
  if(pendingPr!=null){if(snapshot&&snapshot.prs.some(p=>p.number===pendingPr))openDetail(pendingPr,pendingBatch??null,true);else if(snapshot||(!ubsOverviewOnly&&ubsStatus!=='loading')){$('notice').hidden=false;$('notice').textContent='未找到该 PR 详情（可能已过期或不存在），已返回记录列表。';}}
  else{closeDetailContext();if(scopeNotice){$('notice').hidden=false;$('notice').textContent=scopeNotice;}}
 }
 /* TS28-008 AC1: a repeated `branch` is a legitimate multi-branch selection
    (parsed into an array), not a duplicate-value defect; only other repeated
    keys keep the "first value wins" warning. */
 const repeatableKeys=['branch'],knownKeys=['repository','entity','branch','from','to','basis','q','sort','page','tm','state','tf','qf','ps','pr','batch'],unknownKey=Object.keys(q).find(k=>!knownKeys.includes(k)),dupKey=Object.keys(q).find(k=>Array.isArray(q[k])&&!repeatableKeys.includes(k));
 if(sortUpgraded){$('notice').hidden=false;$('notice').textContent='排序口径已升级：原「创建时间从新到旧」已改为按最近代码提交时间排序，地址已规范为 sort=submitted。';}
  else if(retiredFilters.length){$('notice').hidden=false;$('notice').textContent='已精简：'+retiredFilters.join('、')+'筛选已随高级分析面板移除，请在 PR 详情查看相关字段；本次未按这些条件筛选。';}
 else if(unknownKey||dupKey){$('notice').hidden=false;$('notice').textContent=unknownKey?'URL 包含不支持的参数「'+unknownKey+'」，已忽略。':('URL 参数「'+dupKey+'」重复出现，仅保留首个值。');}
}
function applyRoute(route){
  const prevRepo=currentRepository;const prevView=view;
  document.querySelectorAll('main > .export-notice').forEach(n=>n.remove());
 const r=route&&route.domain?route:{domain:'ubs'};
 const domain=r.domain==='triton'?'triton':'ubs';
 const ubs=domain==='ubs',repo=ubs&&r.repo,cross=ubs&&!repo;
 tritonRecordsMode=domain==='triton'&&!!r.records;
 leaveTriton(domain);if(tritonRecordsMode&&window.TritonView?.deactivate)window.TritonView.deactivate();$('project-task-view').hidden=true;
 view=ubs?(repo?'ubs-repo':'ubs'):domain;
 if(repo)currentRepository=r.repo;
  if(view!==prevView||(repo&&prevRepo!==currentRepository))filterUndo=null;
  snapshot=(ubsOverviewOnly?ubsRepositoryDetails.get(currentRepository):repositorySnapshots[currentRepository])||null;
  /* TA-007: 重入同一 Triton 路由（如 Triton 数据与 UBS 索引先后到达各触发一次 navigate）
     不得关闭刚由深链接打开的详情；真正离开 triton 或切换 repo 时才关闭。 */
  if(!(prevView==='triton'&&domain==='triton')&&(detailPR||$('detail').open)&&(domain!=='ubs'||!repo||currentRepository!==detailRepo))closeDetailContext();if(!Router.keepPRPage(prevRepo,view,currentRepository))page=1;
 for(const id of ['ubs-view','ubs-repo-view','triton-view'])$(id).hidden=id!==(ubs?(repo?'ubs-repo-view':'ubs-view'):domain+'-view');
 document.querySelectorAll('.side-nav [data-nav]').forEach(a=>a.classList.toggle('active',false));markNavActive(domain==='triton'?'triton':'ubs');
 if(repo){$('repoMain').hidden=false;}
 $('repositoryControls').hidden=!repo;$('filters').hidden=!ubs||(cross?!repositoryIndex:!snapshot);
 $('query').closest('label').hidden=!repo;$('activeConditions').hidden=true;
 $('repositorySelect').value=currentRepository;
 $('crumb').innerHTML=(domain==='triton'?['监控中心','Triton-Ascend',tritonRecordsMode?'批次记录':'门禁效率趋势']:domain==='method'?['监控中心','参考','统计口径']:cross?['监控中心','openEuler UBS','九仓效率总览']:['监控中心','openEuler UBS',currentRepository]).map(esc).join(' <b>/</b> ');
 $('pageSubtitle').textContent=domain==='triton'?(tritonRecordsMode?'Triton-Ascend 批次记录 · 按稳定批次身份去重，未知 PR 保留独立来源':'Triton-Ascend · Integration Tests 单次运行效率'):domain==='method'?'统计口径与计算规则':cross?'九仓 PR 工程效率 · 每个 PR 的最长有效 E2E 批次作为代表值':currentRepository+' 门禁效率 · 从提交请求到最后一个子任务结束';
 if(ubs&&repositoryIndex?.actions_snapshot){
   $('pageSubtitle').textContent=(cross?'九仓 PR 工程效率':currentRepository+' 门禁效率')+' · GitCode Actions';
 }
 $('pageTitle').textContent=domain==='triton'?'Triton-Ascend 工程效能':domain==='method'?'统计口径':cross?'UBSCore 总览':currentRepository+' · 工程效能';
  document.title=domain==='triton'?(tritonRecordsMode?'Triton-Ascend · 批次记录':'Triton-Ascend · 门禁效率趋势'):domain==='method'?'统计口径 · 监控中心':(cross?'九仓 PR 工程效率':currentRepository)+' · PR 工程效率';
  /* REQ-034: 代码仓链接跟随域——Triton 指向 triton-ascend GitHub；口径页隐藏；跨仓总览为 openEuler 组织目录参考链接；单仓指向当前 GitCode 仓库。 */
  const repoLink=$('repositoryLink'),repoLinkText=$('repositoryLinkText');
  if(domain==='triton'){repoLink.hidden=false;repoLink.href='https://github.com/triton-lang/triton-ascend';repoLinkText.textContent='查看代码仓';repoLink.title='triton-lang/triton-ascend · GitHub';}
  else if(domain==='method')repoLink.hidden=true;
  else if(cross){repoLink.hidden=false;repoLink.href='https://gitcode.com/openeuler';repoLinkText.textContent='openEuler 仓库组';repoLink.title='跨仓总览参考链接：openEuler 组织目录，非单仓对象';}
  else{repoLink.hidden=false;repoLink.href='https://gitcode.com/openeuler/'+encodeURIComponent(currentRepository);repoLinkText.textContent='查看代码仓';repoLink.title=currentRepository+' · GitCode';}
 const entry=repositoryIndex?.repositories.find(x=>x.name===currentRepository);const m=cross?repositoryIndex:snapshot?.meta;
 $('rangeLabel').textContent=domain==='triton'?'门禁采集窗口 · 上海时间':'PR 创建时间范围 · 上海时间';
 $('range').textContent=m?date(m.start_ms,true)+' → '+date(m.end_ms,true):'未获取数据';$('range').title=m?date(m.start_ms)+' → '+date(m.end_ms):'';
 $('snapshotTime').textContent=cross?'各仓采集时间见下表':snapshot?'采集于 '+date(Date.parse(snapshot.meta.collected_at)):'';
 if(domain==='triton'){const p=window.tritonPayload;$('range').textContent=p?date(Date.parse(p.window_start),true)+' → '+date(Date.parse(p.window_end),true):'数据未读取';$('range').title='';$('snapshotTime').textContent=p?'采集于 '+date(Date.parse(p.collected_at)):'';}
  $('dateBox').hidden=domain==='method';
  /* REQ-033: 顶栏分支徽标跟随域——口径页隐藏；UBS 表达快照 meta.branch；Triton 先置默认，视图挂载后按分支选择覆写。 */
  $('branchBadge').hidden=domain==='method';
  if(ubs){
    const bs=cross?Object.values(repositorySnapshots).map(s=>s.meta&&s.meta.branch).filter(Boolean):(snapshot&&snapshot.meta&&snapshot.meta.branch?[snapshot.meta.branch]:[]);
    const uniq=[...new Set(bs)];
    $('branchName').textContent=bs.length?(uniq.length===1?uniq[0]:'多分支'):'—';
  }else if(domain==='triton'){$('branchName').textContent='全部目标分支';$('branchBadge').title='';}
  /* REQ-035: 页脚统计跟随域——口径页与未读取状态清空；Triton 先按快照置默认并标明快照范围，视图挂载后按当前筛选范围（G）覆写；UBS 各视图由渲染函数自写。 */
  if(domain==='method')$('footerMeta').textContent='';
  else if(domain==='triton'){
    const p=window.tritonPayload;
    if(p&&Array.isArray(p.batches)){
      const prs=new Set(p.batches.map(b=>b.pr).filter(pr=>pr!=null)).size;
      let foot=`${p.batches.length} BATCHES · ${prs} PR · 快照范围 · 采集于 ${date(Date.parse(p.collected_at))}`;
      if(p.discovery&&p.discovery.boundary_note)foot+=' · '+p.discovery.boundary_note;
      $('footerMeta').textContent=foot;
    }else if(tritonStatus==='failed')$('footerMeta').textContent='TRITON 数据读取失败';
    else $('footerMeta').textContent='';
  }else if(cross&&!repositoryIndex)$('footerMeta').textContent='';
 $('repositoryStatus').textContent=repo?(ubsOverviewOnly&&!snapshot?'总览已读取':entry?repositoryState(entry,snapshot):''):'';
 if(ubs&&!cross&&!repositoryIndex){$('notice').textContent=ubsStatus==='failed'?'仓库索引未读取，UBS 视图暂不可用':'';$('notice').hidden=ubsStatus!=='failed';}
  else{$('notice').hidden=!ubs||cross||(!entry?.error&&entry?.status==='success'&&snapshot?.meta.start_ms===repositoryIndex?.start_ms&&snapshot?.meta.end_ms===repositoryIndex?.end_ms);$('notice').textContent=ubs?(entry?[repositoryState(entry,snapshot),entry.error].filter(Boolean).join(' · '):'未找到仓库'):'';}
  if(migrationNotice){if(migrationNotice.domain===domain){$('notice').hidden=false;$('notice').textContent=migrationNotice.text;}else migrationNotice=null;}
  $('loading').hidden=!ubs||(cross?!!repositoryIndex:!!snapshot);
  if(ubs&&ubsIndexError){
    $('loading').hidden=false;
    $('loading').textContent=ubsOverviewOnly&&!ubsShardIndex
      ? '无法读取仓库明细：'+ubsIndexError+'。总览仍可查看，请重新加载快照。'
      : repositoryIndex
      ? '重新加载快照失败：'+ubsIndexError+'。当前仍显示 '+freshnessText()+' 采集的快照，数据未更新。'
      : '无法读取看板：'+ubsIndexError+'。请重新加载快照。';
  }
  if(repo&&!snapshot&&repositoryIndex){
    const detailError=ubsRepositoryErrors.get(currentRepository);
    if(detailError)$('loading').textContent='无法读取仓库明细：'+detailError+'。总览仍可查看，请重新加载快照。';
    else if(!ubsIndexError)$('loading').textContent=ubsOverviewOnly?'正在读取完整的仓库快照…':entry?.status==='failed'?'该仓库'+(entry.error||'数据不可用')+'。其他仓库与 Triton 数据不受影响。':'该仓库尚无可用快照。可查看其他仓库，或稍后重新加载。';
    $('repoMain').hidden=true;
    $('footerMeta').textContent=currentRepository+(ubsIndexError||detailError||entry?.status==='failed'?' · 快照读取失败':' · 未获取数据');
    if(ubsOverviewOnly)requestUBSDetails?.(currentRepository);
  }
 if(repo&&snapshot){
  renderRepoAnalysis();
  renderEntityChrome();
 }
 if(ubs)render();else if(domain==='triton')(tritonRecordsMode?renderTritonRecords():renderTritonView());
 updateFreshness();
}
function repositoryState(entry,snap){if(!snap)return entry.status==='failed'?'未获取数据 · 采集失败':'未获取数据 · 待采集';const stale=snap.meta.start_ms!==repositoryIndex.start_ms||snap.meta.end_ms!==repositoryIndex.end_ms;if(stale)return '过期快照 · 不计跨仓汇总';return ({success:'采集完成',partial:'部分采集 · 需关注',failed:'采集失败 · 保留快照',pending:'待采集'})[entry.status]||entry.status;}
function kpiHTML(prs){const actions=repositoryIndex?.actions_snapshot;const firstPass=actions?Metrics.stats(prs.map(p=>p.feedback?.pass_ms)).p90:null;const z=Metrics.statsWithP50(prs.map(p=>Metrics.prMetrics(p).e2e_ms)),exec=prs.reduce((n,p)=>n+(p.batches||[]).length,0);return `<article class="kpi kpi-primary" data-metric="ubs_representative_e2e"><div class="kpi-label">${actions?'首次门禁反馈':'代表门禁 E2E'}</div><div class="kpi-value">${minute(z.p90)}<em>P90 · 分钟</em></div><div class="kpi-aux"><span>P50 ${minute(z.p50)}</span><span>有效 ${z.n}/${prs.length} PR</span>${actions?'<span>首次通过 P90 '+minute(firstPass)+' 分钟</span>':''}</div><small>${actions?'PR 创建至首次明确通过或失败':'每 PR 取最长合格 E2E'} · 已观测 ${prs.length} 个 PR / ${exec} 次执行</small></article>`;}
function crossRows(state=$('state').value,sort=$('repositorySort').value){return Metrics.repositoryRows(repositoryIndex,repositorySnapshots,state).sort((a,b)=>sort==='prs'?b.prs.length-a.prs.length:sort==='name'?a.name.localeCompare(b.name):(b.metrics.e2e.p90??-1)-(a.metrics.e2e.p90??-1));}
function maxE2E(prs){const p=Metrics.sortPRs(prs,'e2e')[0],m=p&&Metrics.prMetrics(p);return {p,m};}
function renderAttention(prs,rows){const failures=prs.reduce((n,p)=>n+p.batches.filter(b=>b.status==='failure').length,0),quality=prs.filter(p=>Metrics.prMetrics(p).e2e_ms==null||(p.issues||[]).length||p.batches.some(b=>b.status==='incomplete'||(b.issues||[]).length)).length,slow=maxE2E(prs),partial=rows.filter(r=>r.status==='partial').length;$('attention').innerHTML=`<div class="attention-head"><div><div class="eyebrow">Action center</div><h2>当前效率概览</h2><p>按可核对的实际耗时、执行次数和批次结果展示。</p></div><span class="snapshot-health">${partial?`注意：${partial} 个仓库部分采集，指标可能低估`:`采集于 ${date(Date.parse(repositoryIndex.generated_at))}`}</span></div><div class="attention-cards"><div class="attention-card"><strong>${prs.length}</strong><span>纳入统计的 PR</span><small>当前筛选范围</small></div><div class="attention-card"><strong>${minute(slow.m?.e2e_ms)}</strong><span>最长代表 E2E</span><small>${slow.p?`${slow.p.number?`PR #${slow.p.number}`:''}`:'无有效样本'}</small></div><div class="attention-card"><strong>${failures}</strong><span>失败门禁批次</span><small>跨全部 PR 批次</small></div><div class="attention-card"><strong>${quality}</strong><span>数据质量问题</span><small>需单独核验</small></div></div>`;}
function renderExceptions(prs,repositoryRows){const repoFor=p=>(repositoryRows.find(r=>r.prs.includes(p))||{}).name||'未知仓库',rows=Metrics.sortPRs(prs,'e2e').filter(p=>Metrics.prMetrics(p).e2e_ms!=null).slice(0,8);$('exceptionRows').innerHTML=rows.length?rows.map(p=>{const m=Metrics.prMetrics(p),failed=p.batches.filter(b=>b.status==='failure').length,repo=repoFor(p);return `<button class="exception-row" data-repo="${esc(repo)}" data-exception="${p.number}"><span class="exception-repo">${esc(repo)}<small>#${p.number} · ${date(p.created_ms,true)}</small></span><span class="exception-title">${esc(p.title)}<small>${pill(p.state,stateName)}${failed?` · 失败批次 ${failed}`:''}</small></span><span class="exception-e2e">${minute(m.e2e_ms)}<small>E2E · Trigger #${m.representative_batch_number??'—'}</small></span><span class="exception-why">${p.submission_count} 次提交 · ${p.batches.length} 批门禁；点击查看全部批次与任务耗时。</span><svg class="icon icon-sm" aria-hidden="true"><use href="#i-chevron-right"/></svg></button>`}).join(''):'<div class="empty">当前没有可比较的 E2E 样本。</div>';$('exceptionRows').querySelectorAll('[data-exception]').forEach(el=>el.onclick=()=>{currentRepository=el.dataset.repo;navigate('#ubs/repo/'+encodeURIComponent(currentRepository));setTimeout(()=>openDetail(Number(el.dataset.exception)),0);});}
function renderFailedWaits(prs,repositoryRows){const rows=prs.map(p=>({p,b:Metrics.failedWait(p),repo:repositoryRows.find(r=>r.prs.includes(p)).name})).filter(x=>x.b).sort((a,b)=>b.b.e2e_ms-a.b.e2e_ms||(b.p.created_ms||0)-(a.p.created_ms||0));$('failedWaitRows').innerHTML=rows.slice(0,8).map(({p,b,repo})=>`<button class="exception-row" data-repo="${esc(repo)}" data-pr="${p.number}" data-batch="${esc(b.url)}"><span class="exception-repo">${esc(repo)}<small>#${p.number} · ${stateName[p.state]}</small></span><span class="exception-title">${esc(p.title)}<small>该批失败${b.cancelled?' · 中止/未执行':''}${p.batches.some(x=>x.status==='success'&&x.request_ms>b.request_ms)?' · 后续批次有成功':''}</small></span><span class="exception-e2e">${minute(b.e2e_ms)} 分钟<small>等待后失败 · #${b.number}</small></span><span class="exception-why">${triggerHTML(p)}</span><span>查看 →</span></button>`).join('')||'<div class="empty">当前筛选没有可确认等待时长的失败批次；耗时未知的记录仍可在 PR 详情和数据质量中查看。</div>';$('failedWaitRows').querySelectorAll('[data-pr]').forEach(el=>el.onclick=()=>{navigate('#ubs/repo/'+encodeURIComponent(el.dataset.repo));openDetail(Number(el.dataset.pr),el.dataset.batch);});}
function renderRepositories(){if(!repositoryIndex)return;const actions=repositoryIndex.actions_snapshot;if($('repositoryMetricTitle'))$('repositoryMetricTitle').textContent=actions?'首次门禁反馈':'代表 E2E';const option=$('repositorySort').querySelector('option[value="p90"]');if(option)option.textContent=actions?'首次反馈 P90 降序':'E2E P90 降序';const rows=crossRows(),prs=rows.flatMap(r=>r.prs),sp=Metrics.statsWithP50(prs.map(p=>Metrics.prMetrics(p).e2e_ms)),exec=prs.reduce((n,p)=>n+(p.batches||[]).length,0);$('repositoryKpis').innerHTML=kpiHTML(prs);$('repositoryCoverage').innerHTML=`<span>已观测 <b>${prs.length}</b> 个 PR / <b>${exec}</b> 次执行</span><span>有效 ${actions?'反馈':'E2E'} <b>${sp.n}/${prs.length}</b></span><span>纳入 <b>${rows.filter(r=>r.included).length}/${rows.length}</b> 仓</span>${actions?'<span>缺少明确反馈 <b>'+(prs.length-sp.n)+'</b> 个 PR</span>':''}`;$('repositoryRows').innerHTML=rows.map(r=>{const z=Metrics.statsWithP50(r.prs.map(p=>Metrics.prMetrics(p).e2e_ms)),bs=r.prs.flatMap(p=>p.batches||[]),c=counts(bs),cc=actions?c.cancelled:bs.filter(b=>b.cancelled).length;return `<tr><td><a href="#ubs/repo/${encodeURIComponent(r.name)}">${esc(r.name)} →</a><small>${esc(r.repository)}</small></td><td>${r.included?`<strong>${r.prs.length}</strong><small>${bs.length} 次执行</small>`:'<strong>—</strong><small>未纳入汇总</small>'}</td><td>${r.included?`<div class="metric-value">${minute(z.p90)}<span>/ ${minute(z.p50)}</span></div><small>P90 / P50 · n=${z.n}${z.n===1?' · 样本不足':''}</small>`:'<div class="metric-value">—</div><small>无有效样本</small>'}</td><td>${r.included?`<strong>${c.success} / ${c.failure} / ${c.running} / ${cc}</strong><small>成功 / 失败 / 执行中 / 取消</small>${actions&&(c.skipped||c.incomplete)?`<small>跳过 ${c.skipped} · 未核实 ${c.incomplete}</small>`:''}`:'<strong>—</strong><small>成功 / 失败 / 执行中 / 取消</small>'}</td><td><span>${repositoryState(r,repositorySnapshots[r.name])}</span></td></tr>`}).join('');$('footerMeta').textContent=`${rows.length} REPOSITORIES · ${prs.length} PR · 采集于 ${date(Date.parse(repositoryIndex.generated_at))}`;}
async function exportRepositories(){
 const state=$('state').value, sort=$('repositorySort').value;
 if(ubsOverviewOnly){
  const request=requestUBSDetails, button=$('exportRepositories'), notice=ensureNotice();
  notice.textContent='正在读取仓库明细以导出 CSV…';
  button.disabled=true;
  const ready=await request?.();
  button.disabled=false;
  if(!ready||view!=='ubs'||requestUBSDetails!==request){
   if(notice.isConnected)notice.textContent='完整仓库快照不可用，请重试或重新加载后导出。';
   return;
  }
 }
 const heads=['仓库','采集状态','纳入跨仓汇总','采集时间','PR数','开启','合入','关闭','有效代表PR数','覆盖率','E2E平均ms','E2EP90ms','E2E有效PR数'];for(const k of ['x86','ARM','DT'])heads.push(k+'总耗时平均ms',k+'总耗时P90ms',k+'有效PR数');const rows=crossRows(state,sort).map(r=>{const a=[r.repository,repositoryState(r,repositorySnapshots[r.name]),r.included,repositorySnapshots[r.name]?.meta.collected_at,r.included?r.prs.length:null,...['open','merged','closed'].map(k=>r.included?r.counts[k]:null),r.metrics.e2e.n,r.included&&r.prs.length?r.metrics.e2e.n/r.prs.length:null,r.metrics.e2e.mean,r.metrics.e2e.p90,r.metrics.e2e.n];for(const k of ['x86','arm','dt'])a.push(r.metrics[k].total.mean,r.metrics[k].total.p90,r.metrics[k].total.n);return a});download([heads,...rows],'repositories-summary.csv',versionedMeta('S 分析汇总','九仓跨仓汇总',rows.length,'仓'));}
function batchHTML(b,mode,expanded=!!mode){const open=expanded,cls=mode==='representative'?'representative':'',label=mode==='representative'?'用于 PR 效率汇总':mode==='entry'?'选中批次':mode==='no-representative'?'无代表 · 最近批次':b.eligible?'有效批次':'未纳入 E2E 统计';const all=[{...b.trigger,kind:'trigger'},...b.children],base=Math.min(...all.map(j=>j.scheduled_ms??j.start_ms).filter(Number.isFinite)),end=Math.max(...all.map(j=>j.end_ms??j.start_ms).filter(Number.isFinite)),span=Math.max(1,end-base);return `<details name="batch-select" data-batch-url="${esc(b.url)}" data-expand-reason="${esc(mode||'')}" class="batch ${cls}" ${open?'open':''}><summary><svg class="icon icon-sm chev" aria-hidden="true"><use href="#i-chevron-right"/></svg>${pill(b.status)}<strong>${b.run_id?'Actions':'Trigger'} #${esc(b.number)}</strong><small>${b.cancelled?'已取消 · ':''}${label}</small><span class="batch-duration">${b.run_id?'运行':'E2E'} ${minute(b.e2e_ms)} min</span></summary><div class="batch-content"><div class="batch-context">${b.run_id?'开始':'请求'}：${date(b.run_id?b.start_ms:b.request_ms)} → 结束：${date(b.end_ms)}<br>${b.run_id?link(b.url,'查看 Actions 运行'):'Jenkins 入队至全批结束：<b>'+minute(b.jenkins_ms)+' min</b> · '+link(b.url,'查看 trigger')}<br>${esc(b.association||'关联信息缺失')}${b.webhook_ms?' · webhook '+date(b.webhook_ms):''}</div><div class="timeline-head"><span>任务 / 构建</span><span>同批时间线（包含排队）</span><span style="text-align:right">排队 min</span><span style="text-align:right">执行 min</span><span style="text-align:right">总计 min</span><span>结果</span></div>${all.map(j=>{const start=j.start_ms??base,known=!b.run_id||Number.isFinite(j.start_ms),queue=known?(j.queue_ms??0):0,dur=known?(j.duration_ms??0):0,offset=(start-queue-base)/span*100;return `<div class="timeline-row"><span>${link(j.url,esc(j.kind==='trigger'?'Trigger':(j.name||taskName[j.kind]))+' #'+esc(j.number||b.number))}</span><div class="timeline-rail" title="排队 ${exact(j.queue_ms)} / 执行 ${exact(j.duration_ms)}"><span class="timeline-queue" style="left:${Math.max(0,offset)}%;width:${queue/span*100}%"></span><span class="timeline-exec ${(j.displayStatus?j.displayStatus==='failure':j.result&&j.result!=='SUCCESS')?'failure':''}" style="left:${Math.max(0,(start-base)/span*100)}%;width:${dur/span*100}%"></span></div><span class="time-number" title="${exact(j.queue_ms)}">${minute(j.queue_ms)}</span><span class="time-number" title="${exact(j.duration_ms)}">${minute(j.duration_ms)}</span><span class="time-number" title="${exact(j.total_ms)}">${minute(j.total_ms)}</span><span>${pill(j.displayStatus??(j.building?'running':j.result==='SUCCESS'?'success':j.result?'failure':'incomplete'))}${j.result&&j.result!=='SUCCESS'?`<small> ${esc(j.result)}</small>`:''}</span></div>`}).join('')}<div class="timeline-legend"><i></i>排队 <i></i>执行 · 精确耗时见悬浮提示</div>${b.issues?.length?`<div class="batch-issues">${b.issues.map(esc).join('<br>')}</div>`:''}</div></details>`;}
function openDetail(n,entryId,skipSync){$('exportBatchTasks').hidden=false;$('exportBatches').hidden=false;detailPR=snapshot.prs.find(p=>p.number===n);if(!detailPR)return;detailRepo=currentRepository;detailSnapshot=snapshot;const p=detailPR,s=Metrics.prMetrics(p),detailGroups=Metrics.detailGroups(p),choice=Detail.defaultExpandedBatch(p.batches,{entryId,representativeUrl:s.representative_batch_url,representativeNumber:s.representative_batch_number}),mode=b=>b.url===s.representative_batch_url?'representative':(choice.batch&&b.url===choice.batch.url?(choice.reason==='no-representative'?'no-representative':'entry'):''),repNote=choice.reason==='no-representative'?`<div class="batch-issues" data-role="no-representative">该 PR 无代表批次：展示最近采集批次 Trigger #${choice.batch?choice.batch.number:'—'}，不伪造代表值。</div>`:(choice.reason==='invalid-entry'?`<div class="batch-issues" data-role="invalid-entry">指定的批次已失效或不在当前采集范围内，未自动替换为其他批次。</div>`:''),evidence=Detail.evidenceLine({snapshot_version:repositoryIndex?.schema_version,collected_at:snapshot.meta.collected_at?date(Date.parse(snapshot.meta.collected_at)):null,boundary:'已采集记录，非平台完整历史'});detailChoice=choice;$('detailBody').innerHTML=`<div class="detail-title"><h2>${link(p.url,'#'+p.number)} ${esc(p.title)}</h2>${pill(p.state,stateName)}</div><div class="detail-meta">${esc(p.author)} · 创建 ${date(p.created_ms)} · 最近代码提交 ${submissionText(p)}<br>合入 ${date(p.merged_ms)} · 关闭 ${date(p.closed_ms)} · ${triggerHTML(p)} · head ${esc(p.head_sha||'未知')}</div><div class="detail-evidence" data-role="evidence">${esc(evidence)}</div>${repNote}${detailGroups.map(({event:e,batches:bs,reason})=>`<section class="event-group"><div class="event-heading">${e.kind==='unmatched'?`<strong>关联未知/失配</strong><span>${bs.length} 批</span><small class="sample">${esc(reason)}${p.feedback?'；保留运行证据':'；批次身份与 Jenkins 链接保留，不伪造事件'}</small>`:`<strong>${esc(kindName[e.kind]||e.kind)}</strong><span>${date(e.time_ms)}</span><code>${esc(e.sha||(e.shas?.length?e.shas.join(' · '):'SHA 未确认'))}</code><span>${bs.length} 批</span>`}</div>${bs.map(b=>batchHTML(b,mode(b),choice.batch===b)).join('')||`<div class="batch-context">此事件未关联到 trigger，详见数据质量提示</div>`}</section>`).join('')}${p.issues?.length?`<div class="batch-issues">${p.issues.map(esc).join('<br>')}</div>`:''}`;if(!$('detail').open)$('detail').showModal();$('detailBody').querySelectorAll('details.batch').forEach(d=>d.addEventListener('toggle',()=>{if(d.open){const p=detailPR;if(p){const b=p.batches.find(x=>x.url===d.dataset.batchUrl);if(b)selectDetailBatch(b);}}}));if(!skipSync)syncRecordsUrl('push');}
function ensureNotice(){const parent=$('detail').open?$('detailBody'):document.querySelector('main');let notice=parent.querySelector('.export-notice');if(!notice){notice=document.createElement('div');notice.className='export-notice';notice.setAttribute('role','status');parent.prepend(notice)}return notice;}
/* ADR-014: expanding a batch accordion entry (native single-select) rebinds the
   selected batch so the task export always matches the visibly expanded entry. */
function selectDetailBatch(b){if(!b)return;detailChoice={batch:b,reason:'expanded'};$('exportBatchTasks').title='导出当前选中批次 Trigger #'+(b.number??'—')+' 的任务';syncRecordsUrl('replace');}
async function download(rows,name,meta){
  const notice=ensureNotice();
  notice.textContent='正在保存 CSV…';
 try{const file=await Metrics.saveCsv(rows,name,window,meta);const summary=file.metadata?Metrics.exportSummary(file.metadata):'';const sidecar=file.sidecar_url?' · <a href="'+esc(file.sidecar_url)+'" download="'+esc(file.sidecar_name)+'">'+esc(file.sidecar_name)+' ↓</a>':'';notice.innerHTML=file.mode==='saved'?'已保存到本地：<a href="'+esc(file.url)+'" download="'+esc(file.name)+'">'+esc(file.name)+' ↓</a>'+sidecar:'已下载：'+esc(file.name)+(summary?'<br><small class="export-meta">'+esc(summary)+'</small>':'');}
 catch(e){notice.innerHTML='导出失败：'+esc(e.message)+' <button type="button" data-role="retry-export">重试</button>';const btn=notice.querySelector('[data-role="retry-export"]');if(btn)btn.onclick=()=>download(rows,name,meta);}
}
/* UDR-019: versioned public export. Each export scope declares its entity,
   analysis scope, count and unit up front, and binds the release/snapshot
   identity at click time (never after navigation or a snapshot swap). */
function versionedMeta(entity,scope,count,unit,snap){
 const s=snap||snapshot;
 const actions=s?s.meta?.profile==='ubs-actions-first-feedback-v1':repositoryIndex?.actions_snapshot;
 const sourceId=s?s.meta?.snapshot_id:repositoryIndex?.snapshot_id;
 const released=release?.projects?.ubs;
 return {entity,scope,count:count==null?null:count,unit:unit||'条',duration_unit:'ms',report_version:'ubs-export-report-v1',
  profile_version:actions?'ubs-actions-first-feedback-v1':'ubs-pr-representative-v1',submission_time_profile:'ubs-latest-code-submission-v1',
  sort_key:entity==='L 记录（PR）'?($('sort').value||''):'',sort_direction:'desc',
  snapshot_id:(actions&&sourceId)||released?.snapshot_version||null,
  snapshot_fingerprint:sourceId||s?.meta?.collected_at||null,
  collected_at:s?.meta?.collected_at||repositoryIndex?.generated_at||null,
  time_basis:actions&&sourceId?'pr_created_at':released?.window?.time_basis||'pr_created_at'};
}
function exportPRs(){
 if(repositoryIndex?.actions_snapshot){
  const heads=['仓库','PR','标题','状态','作者','创建时间','合入时间','执行次数','最长门禁耗时 ms','最长排队耗时 ms'];
  const rows=filtered.map(p=>{
   const maxima=Metrics.prRunMaxima(p);
   return [p.repository,p.number,p.title,stateName[p.state],p.author,date(p.created_ms),date(p.merged_ms),
     p.runs.length,maxima.duration_ms,maxima.queue_ms];
  });
  download([heads,...rows],currentRepository+'-pr-summary.csv',versionedMeta('L 记录（PR）','当前筛选 PR',filtered.length,'条'));
  return;
 }
const heads=['仓库','PR','标题','状态','作者','创建时间','合入时间','提交次数','全部批次数','创建请求数','推送请求数','重跑请求数','代表trigger编号','代表trigger链接','E2E ms'];for(const k of ['x86','ARM','DT'])for(const f of ['排队','执行','总计'])heads.push(`${k}${f}ms`);heads.push('最近提交时间','提交时间ms','提交事件来源','提交时间状态');const rows=filtered.map(p=>{const s=Metrics.prMetrics(p),sub=submissionFields(p),triggers=Metrics.triggerCounts(p),r=[snapshot.meta.repository,p.number,p.title,stateName[p.state],p.author,date(p.created_ms),date(p.merged_ms),p.submission_count,p.batches.length,...['create','push','retest'].map(k=>triggers[k]),s.representative_batch_number,s.representative_batch_url,s.e2e_ms];for(const k of ['x86','arm','dt'])for(const f of ['queue','duration','total'])r.push(s[k][f+'_ms']);r.push(sub.ms==null?'':date(sub.ms),sub.ms==null?'':sub.ms,sub.source,sub.status);return r});download([heads,...rows],currentRepository+'-pr-summary.csv',versionedMeta('L 记录（PR）','当前筛选 PR',filtered.length,'条'));}
function exportBatches(){if(!detailPR||!detailSnapshot){ensureNotice().textContent='无法导出批次：当前没有打开有效的 PR 详情。';return;}const rows=[['仓库','PR','trigger','E2E结果','触发类型','SHA','请求时间','E2E ms','Jenkins ms','有效E2E批次','用于PR效率汇总','子任务','子任务结果','排队ms','执行ms','总计ms','数据问题']];for(const b of detailPR.batches){for(const j of b.children.length?b.children:[{}])rows.push([detailSnapshot.meta.repository,detailPR.number,b.url,resultName[b.status],kindName[b.event_type]||b.event_type,b.sha,date(b.request_ms),b.e2e_ms,b.jenkins_ms,b.eligible,b.url===Metrics.prMetrics(detailPR).representative_batch_url,j.url,j.result,j.queue_ms,j.duration_ms,j.total_ms,(b.issues||[]).join('; ')])}download(rows,`${detailRepo}-pr-${detailPR.number}-batches.csv`,versionedMeta('PR 全部批次','PR #'+detailPR.number+' 全部已采集批次',detailPR.batches.length,'条',detailSnapshot));}
function exportBatchTasks(){if(!detailPR||!detailSnapshot||!detailChoice||!detailChoice.batch){ensureNotice().textContent='无法导出任务：当前没有选中的批次。';return;}const b=detailChoice.batch,tasks=[{...b.trigger,kind:'trigger'},...b.children];const rows=[['仓库','PR','批次','任务类型','任务名称','任务链接','结果','排队ms','执行ms','总计ms']];for(const j of tasks){rows.push([detailSnapshot.meta.repository,detailPR.number,b.number,j.kind==='trigger'?'Trigger':(taskName[j.kind]||j.kind),j.kind==='trigger'?'Trigger':(taskName[j.kind]||j.kind)+' #'+(j.number||b.number),j.url,j.result,j.queue_ms,j.duration_ms,j.total_ms]);}download(rows,`${detailRepo}-pr-${detailPR.number}-batch-${b.number}-tasks.csv`,versionedMeta('选中批次任务','PR #'+detailPR.number+' 选中批次 Trigger #'+b.number,tasks.length,'条',detailSnapshot));}
/* UDR-019 去重关注：关注按稳定批次身份 (PR::批次) 去重，一个批次一行、
   原因去重合并；采集级问题作为其来源自身的批次身份保留，不并入任意 PR。
   EC-012 退役质量页后此导出不再有页面入口，但保留口径供冻结契约核对。 */
function exportConcerns(){if(!snapshot)return;const concerns=qualityRows().map(r=>({batch_id:r[0]+'::'+r[1],reason:r[2],pr:r[0],batch:r[1]}));const dedup=QueryState.dedupeConcerns(concerns,c=>c.batch_id,c=>[c.reason]);const rows=[['仓库','PR','批次','原因']];for(const entry of dedup){const it=entry.item;rows.push([snapshot.meta.repository,it.pr,it.batch,entry.reasons.join('; ')]);}download(rows,currentRepository+'-concerns.csv',versionedMeta('去重关注','当前筛选 PR 的数据质量关注（按批次身份去重）',dedup.length,'条'));}
/* A06 (REQ-010): 悬挂或缓慢的请求不得跨域阻塞健康域——UBS 与 Triton 按域提交当前 generation 的结果；每个读取设超时并给出对应提示；代次保护保持不变。 */
const READ_TIMEOUT_MS=30000;
const activeReads=new Set();
function readWithTimeout(p,label,onTimeout){let timer;const timeout=new Promise((_,rej)=>{timer=setTimeout(()=>{rej(Error(label+'读取超时（'+READ_TIMEOUT_MS/1000+' 秒未完成），请检查网络后重新加载'));if(onTimeout)onTimeout();},READ_TIMEOUT_MS)});return Promise.race([p,timeout]).finally(()=>clearTimeout(timer));}
async function readJSON(url,label,cache='no-cache'){
 const controller=new AbortController();activeReads.add(controller);
 const reading=(async()=>{const response=await fetch(url,{cache,signal:controller.signal});if(!response.ok)throw Error(label+' HTTP '+response.status);return response.json();})();
 try{return await readWithTimeout(reading,label,()=>controller.abort());}finally{activeReads.delete(controller);}
}
let refreshPending=false,ubsIndexError=null;
function renderRefreshedRoute(){
  if($('detail').open)refreshPending=true;
  else navigate(location.hash);
}
function adoptUBS({index,snapshots},{overview=false,refresh=true,details=new Map(),shardIndex=null}={}){
 repositoryIndex=index;
 repositorySnapshots=snapshots;
 ubsOverviewOnly=overview;
 ubsShardIndex=shardIndex;
 ubsRepositoryDetails=details;
 ubsRepositoryErrors=new Map();
 if(!overview&&view==='ubs')snapshot=snapshots[currentRepository]||null;
 // Reading details from a retained generation cannot clear an index refresh failure.
 if(!ubsIndexError)ubsStatus='ok';
 $('repositorySelect').innerHTML=index.repositories.map(r=>`<option value="${esc(r.name)}">${esc(r.name)}</option>`).join('');
 if(!ubsIndexError)$('loading').hidden=true;
 updateFreshness();
 if(refresh&&view!=='triton')renderRefreshedRoute();
}
function failUBS(error){
 ubsStatus='failed';
 ubsIndexError=error.message;
 if(!repositoryIndex)for(const id of ['kpis','repositoryKpis','prRows','repositoryRows'])$(id).innerHTML='';
 if(view!=='triton')renderRefreshedRoute();
}
async function readUBSActions(index,overview,cache){
 const data=await readJSON('data/ubs-actions.json','UBS Actions 快照',cache);
 if(!window.UBSActions.validSnapshot(data,index.repositories))throw Error('Actions 快照格式或仓库范围无效');
 if(overview&&!window.UBSActions.sameSnapshot(overview,data))throw Error('总览与仓库明细的快照版本不一致');
 return window.UBSActions.project(data);
}
function actionsDetailSource(index,overview,cache,gen){
 const actions=window.UBSActions;
 const paths=new Map(index.repositories.map(entry=>[entry.name,actions.shardPath?.(index,entry)]));
 const sharded=[...paths.values()].some(Boolean);
 let full;
 const readFull=()=>full??=readUBSActions(index,overview,cache).then(result=>({result,full:true})).catch(error=>{
  full=undefined;
  throw error;
 });
 async function read(name){
  const path=paths.get(name);
  if(path){
   const entry=index.repositories.find(repo=>repo.name===name);
   try{
    const shard=await readJSON('data/'+path,'仓库明细',cache);
    if(!actions.validShard(shard,overview,entry))throw Error('仓库明细与总览快照不一致');
    return {result:actions.project(shard),full:false};
   }catch(error){
    if(!reloadGate.isCurrent(gen))throw error;
    // An incomplete edge response may still have a verified matching full snapshot.
   }
  }
  return readFull();
 }
 return {read,sharded};
}
function installActionsDetails(source,gen){
 const requests=new Map();
 return name=>{
  if(!source.sharded)name=undefined;
  if(!ubsOverviewOnly||ubsRepositoryDetails.has(name))return Promise.resolve(true);
  if(!requests.has(name)){
   requests.set(name,source.read(name).then(({result,full})=>{
    if(!reloadGate.isCurrent(gen))return false;
    if(!ubsOverviewOnly)return true;
    if(full)adoptUBS(result,{refresh:view==='ubs-repo'});
    else{
     ubsRepositoryDetails.set(name,result.snapshots[name]);
     if(view==='ubs-repo'&&currentRepository===name)renderRefreshedRoute();
    }
    return true;
   }).catch(error=>{
    if(!reloadGate.isCurrent(gen))return false;
    // An aggregate export can retry independently of healthy repository shards.
    if(!name&&source.sharded)requests.delete(name);
    else if(!name)failUBS(error);
    else{
     ubsRepositoryErrors.set(name,error.message);
     if(view==='ubs-repo'&&currentRepository===name)renderRefreshedRoute();
    }
    return false;
   }));
  }
  return requests.get(name);
 };
}
async function load(manual=false){
 const gen=reloadGate.begin();
 const cache=manual?'reload':'no-cache';
 requestUBSDetails=null;
 if(manual){
  $('reload').disabled=true;
  $('refreshStatus').textContent='正在刷新快照…';
 }
 ubsStatus='loading';tritonStatus='loading';tritonError=null;ubsIndexError=null;
 for(const controller of activeReads)controller.abort();activeReads.clear();
 const tritonTask=(async()=>{try{const d=await readJSON('data/triton.json','Triton 数据',cache);if(!d||typeof d!=='object'||!Array.isArray(d.batches))throw Error('Triton 数据格式无效');const ws=Date.parse(d.window_start),we=Date.parse(d.window_end);if(!Number.isFinite(ws)||!Number.isFinite(we)||we<ws)throw Error('Triton 数据时间窗无效（window_end 早于 window_start 或不可解析）');if(reloadGate.isCurrent(gen)){window.tritonPayload=window.normalizeE2ePayload(d);tritonStatus='ok'}}catch(err){if(reloadGate.isCurrent(gen)){tritonStatus='failed';tritonError=err.message}}})();
 tritonTask.then(()=>{if(!reloadGate.isCurrent(gen))return;updateFreshness();if(view==='triton')renderRefreshedRoute();});
 const shellTask=(async()=>{let cat=null,rel=null;try{cat=await readJSON('data/catalog.json','项目目录',cache);}catch(err){}try{rel=await readJSON('data/release.json','发布状态',cache);}catch(err){}if(!reloadGate.isCurrent(gen))return;catalog=cat;release=rel;})();
 try{
 $('loading').hidden=true;const skel=n=>Array.from({length:n},()=>`<div class="skel skel-card"></div>`).join(''),skelRows=(n,c)=>Array.from({length:n},()=>`<tr><td colspan="${c}"><div class="skel skel-row"></div></td></tr>`).join('');if(!repositoryIndex){$('kpis').innerHTML=skel(5);$('repositoryKpis').innerHTML=skel(5);$('prRows').innerHTML=skelRows(5,9);$('repositoryRows').innerHTML=skelRows(5,8);}let index=await readJSON('data/repositories.json','仓库索引',cache);
   if(!reloadGate.isCurrent(gen))return;
   if(!Array.isArray(index.repositories))throw Error('仓库索引格式无效');
   let snapshots={};
   if(index.actions_snapshot===true){
    const overview=window.UBSActions.overviewOf?.(index);
    if(overview){
     const source=actionsDetailSource(index,overview,cache,gen);
     if(source.sharded||!manual){
      const knownDetails=new Map();
      if(manual&&view==='ubs-repo'){
       const name=currentRepository;
       const {result,full}=await source.read(name);
       if(!reloadGate.isCurrent(gen))return;
       if(full){adoptUBS(result);return;}
       knownDetails.set(name,result.snapshots[name]);
      }
      const request=installActionsDetails(source,gen);
      requestUBSDetails=request;
      adoptUBS(window.UBSActions.project(overview),{overview:true,details:knownDetails,shardIndex:source.sharded?index:null});
      if(view==='ubs-repo')await request(currentRepository);
      else if(!source.sharded)tritonTask.then(()=>{
       // Old Actions publications without shards still warm detail after first paint.
       requestAnimationFrame(()=>requestAnimationFrame(()=>{if(reloadGate.isCurrent(gen))request();}));
      });
      return;
     }
    }
    ({index,snapshots}=await readUBSActions(index,overview,cache));
   }else{
    await Promise.all(index.repositories.map(async entry=>{if(!entry.snapshot)return;try{const data=await readJSON('data/'+entry.snapshot,'仓库快照',cache);if(!data.meta||!Array.isArray(data.prs)||data.meta.repository!==entry.repository)throw Error('仓库快照格式或归属不匹配');snapshots[entry.name]=data}catch(error){entry.status='failed';entry.error='快照读取失败：'+error.message;const prior=repositorySnapshots[entry.name];if(prior?.meta?.repository===entry.repository&&Array.isArray(prior.prs))snapshots[entry.name]=prior;}}));
   }
   if(!reloadGate.isCurrent(gen))return;
   adoptUBS({index,snapshots});
 }catch(e){
  if(!reloadGate.isCurrent(gen))return;
  if(ubsShardIndex){
   // Rebind the previous validated index to fresh requests. Old in-flight
   // reads remain invalid and new responses must match the retained overview.
   const source=actionsDetailSource(ubsShardIndex,ubsShardIndex.actions_overview,cache,gen);
   requestUBSDetails=installActionsDetails(source,gen);
   ubsRepositoryErrors=new Map();
  }
  failUBS(e);
 }finally{
  if(manual)await Promise.all([tritonTask,shellTask]);
  if(manual&&reloadGate.isCurrent(gen)){
   $('reload').disabled=false;
   const issues=ubsRepositoryErrors.size||repositoryIndex?.repositories.some(entry=>entry.error?.startsWith('快照读取失败'));
   $('refreshStatus').textContent=ubsStatus==='ok'&&tritonStatus==='ok'&&!issues?'快照已刷新':'刷新遇到问题，请查看页面提示';
  }
 }
}
function toggleFilters(){
  const next=QueryState.toggleListFilters({...readFilters(),page},filterUndo);
  filterUndo=next.undo;
  $('query').value=next.filters.query;
  $('state').value=next.filters.state;
  page=next.filters.page;
  render();
  syncRecordsUrl('push');
}
for(const id of ['query','state'])$(id).addEventListener(id==='query'?'input':'change',()=>{filterUndo=null;page=1;render();syncRecordsUrl(id==='query'?'replace':'push')});
$('query').addEventListener('change',()=>syncRecordsUrl('push'));
for(const id of ['sort','tableMetric'])$(id).onchange=()=>{page=1;render();syncRecordsUrl('push')};
$('entity').onchange=()=>{entity=$('entity').value;page=1;renderEntityChrome();render();syncRecordsUrl('push')};
$('prev').onclick=()=>{page--;render();syncRecordsUrl('push')};
$('next').onclick=()=>{page++;render();syncRecordsUrl('push')};
$('pageSize').onchange=()=>{pageSize=Number($('pageSize').value);page=1;render();syncRecordsUrl('push')};
$('export').onclick=exportPRs;$('exportBatches').onclick=exportBatches;$('exportBatchTasks').onclick=exportBatchTasks;$('closeDetail').onclick=()=>{closeDetailContext();syncRecordsUrl('replace');};$('detail').addEventListener('close',()=>{if(!$('detail').open){detailPR=null;detailSnapshot=null;detailRepo=null;detailChoice=null;tritonDetailBatch=null;if(window.TritonView?.clearDetailBatch)window.TritonView.clearDetailBatch();if(!closingForNavigation)syncRecordsUrl('replace');
if(refreshPending){
  refreshPending=false;
  const row=document.activeElement?.closest('#prRows tr[data-pr], #prRows tr[data-batch]');
  navigate(location.hash);
  if(row&&!$('detail').open){
    const key=row.dataset.pr?'pr':'batch';
    const match=Array.from($('prRows').rows).find(next=>next.dataset[key]===row.dataset[key]);
    match?.querySelector('.pr-title')?.focus({preventScroll:true});
  }
}}});$('detail').addEventListener('click',e=>{if(e.target===$('detail')){const r=$('detail').getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom){closeDetailContext();syncRecordsUrl('replace');}}});$('reset').onclick=toggleFilters;$('reload').onclick=()=>load(true);
$('repositorySelect').onchange=()=>navigate(Router.formatRoute({
  view:'projects',
  project:'ubs',
  task:'engineering',
  query:{repository:$('repositorySelect').value},
}));
$('backRepositories').onclick=()=>navigate('#projects/ubs/overview');$('repositorySort').onchange=renderRepositories;$('exportRepositories').onclick=exportRepositories;window.addEventListener('hashchange',()=>navigate(location.hash));renderSideNav();navigate(location.hash);load();
