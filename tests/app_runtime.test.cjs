const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createApp } = require('./helpers/app-harness.cjs');

test('duplicate UBS search parameters retain their first value as the notice promises', () => {
  const app = createApp();
  app.run("navigate('#projects/ubs/records?q=first&q=second')");
  assert.equal(app.element('query').value, 'first');
  assert.match(app.element('notice').textContent, /仅保留首个值/);
});

test('opening a Triton batch resets both retained dialog scroll positions', () => {
  const app = createApp();
  const dialog = app.element('detail');
  dialog.scrollTop = 7790;
  dialog.scrollLeft = 90;
  app.run("openTritonDetail({id:'batch',pr:7,status:'success',duration_seconds:60,workflows:[]})");
  assert.equal(dialog.open, true);
  assert.equal(dialog.scrollTop, 0);
  assert.equal(dialog.scrollLeft, 0);
  assert.match(app.element('detailBody').innerHTML, /PR #7/);
});

test('TA-012: the Triton detail appends the exact source value and unit beside each display value', () => {
  const app = createApp();
  app.run("openTritonDetail({id:'b',pr:7,status:'success',duration_seconds:7,workflows:[],focus_jobs:[{key:'a3-py310',wait_seconds:0.6,run_seconds:7,status:'completed',conclusion:'success'}]})");
  const html = app.element('detailBody').innerHTML;
  assert.match(html, /源精确值 7\.000 s/, 'E2E exact seconds are shown for a 7s batch');
  assert.match(html, /（600 ms）/, 'sub-second wait is shown in milliseconds, not coerced to zero');
  assert.match(html, /（7\.000 s）/, 'job run seconds keep their exact source unit');
  assert.doesNotMatch(html, /源精确值 —/, 'a present duration never renders a missing exact value');
});

test('project Triton route opens its available trend view rather than the workbench', () => {
  const app = createApp();
  app.run("navigate('#projects/triton/trends')");
  assert.equal(app.element('triton-view').hidden, false);
  assert.equal(app.element('workbench-view').hidden, true);
  assert.match(app.context.document.title, /Triton/);
});

test('project UBS repository route opens the matching repository rather than the workbench', () => {
  const app = createApp();
  app.run("navigate('#projects/ubs/overview?repository=gitcode%3Aopeneuler%2Fubs-comm')");
  assert.equal(app.element('ubs-repo-view').hidden, false);
  assert.equal(app.run('currentRepository'), 'ubs-comm');
});

test('unsupported project task and foreign repository are explicit, without borrowing another project view', () => {
  const app = createApp();
  for (const hash of ['#projects/acme/overview', '#projects/ubs/overview?repository=github%3Aforeign%2Fubs-engine']) {
    app.run(`navigate(${JSON.stringify(hash)})`);
    assert.equal(app.element('workbench-view').hidden, true);
    assert.equal(app.element('triton-view').hidden, true);
    assert.equal(app.element('ubs-view').hidden, true);
    assert.equal(app.element('project-task-view').hidden, false);
    assert.match(app.element('project-task-view').innerHTML, /未提供|不支持|未找到/);
  }
});

test('ADR-019: retired Triton method/quality tasks collapse to Triton engineering with a notice', () => {
  const app = createApp();
  for (const hash of ['#projects/triton/method', '#projects/triton/quality', '#projects/triton/collection']) {
    app.run(`navigate(${JSON.stringify(hash)})`);
    assert.equal(app.context.location.hash, '#projects/triton/engineering', `${hash} canonicalizes to triton engineering`);
    assert.equal(app.element('triton-view').hidden, false, `${hash} opens the triton engineering view`);
    assert.equal(app.element('ubs-view').hidden, true);
    assert.match(app.element('notice').textContent, /已并入|已退役/);
  }
});

test('ADR-019: triton records keeps supported conditions without a URL explanation', () => {
  const app = createApp();
  app.run("navigate('#projects/triton/records?sort=start&page=2&q=needle')");
  assert.equal(app.context.location.hash, '#projects/triton/engineering?q=needle', 'supported search survives the collapse');
  assert.equal(app.element('triton-view').hidden, false);
  assert.equal(app.element('notice').hidden, true);
});

test('ADR-019: a legacy UBS repo link preserves its search and scope conditions', () => {
  const app = createApp();
  app.run("navigate('#ubs/repo/ubs-engine?q=needle&state=merged')");
  assert.equal(app.context.location.hash, '#projects/ubs/engineering?q=needle&state=merged&repository=ubs-engine', 'legacy conditions fold into the canonical URL');
  assert.equal(app.element('query').value, 'needle');
  assert.equal(app.run('currentRepository'), 'ubs-engine');
});

test('ADR-018: Triton footer publishes the rerun discovery boundary, not a completeness claim', () => {
  const app = createApp();
  app.context.window.tritonPayload = { collected_at: '2026-10-22T00:00:00Z', batches: [], discovery: { boundary_note: 'run 列表按创建时间回溯 14 天，早于该边界的老 run 若新 attempt 发生在窗口内可能未被拉取，本快照不宣称全量' } };
  app.run("navigate('#triton')");
  assert.match(app.element('footerMeta').textContent, /不宣称全量/);
  assert.match(app.element('footerMeta').textContent, /14 天/);
});

test('unknown project task and unsupported all-repository task never fall back to a different scope', () => {
  const app = createApp();
  for (const hash of ['#projects/triton/metrics', '#projects/ubs/overview?repository=ubs-engine&repository=ubs-comm']) {
    app.run(`navigate(${JSON.stringify(hash)})`);
    assert.equal(app.element('ubs-view').hidden, true);
    assert.equal(app.element('ubs-repo-view').hidden, true);
    assert.equal(app.element('project-task-view').hidden, false);
    assert.match(app.element('project-task-view').innerHTML, /未提供|不支持|未找到/);
  }
});

test('old and new route transitions leave only one view visible', () => {
  const app = createApp();
  app.run("navigate('#workbench');navigate('#triton')");
  assert.equal(app.element('workbench-view').hidden, true);
  assert.equal(app.element('triton-view').hidden, false);
  app.run("navigate('#workbench');navigate('#ubs')");
  assert.equal(app.element('workbench-view').hidden, true);
  assert.equal(app.element('ubs-view').hidden, false);
});

test('workbench transition closes a PR detail and clears bound entity references', () => {
  const app = createApp();
  app.element('detail').open = true;
  app.run("detailPR={number:1};detailRepo='ubs-engine';detailSnapshot={meta:{repository:'openeuler/ubs-engine'}};navigate('#workbench')");
  assert.equal(app.element('detail').open, false);
  assert.equal(app.run('detailPR'), null);
  assert.equal(app.run('detailRepo'), null);
  assert.equal(app.run('detailSnapshot'), null);
});

test('legacy context navigation clears detail references synchronously, before the browser close event', () => {
  const app = createApp();
  app.element('detail').open = true;
  app.run("detailPR={number:1};detailRepo='ubs-engine';detailSnapshot={meta:{repository:'openeuler/ubs-engine'}};navigate('#method')");
  assert.equal(app.element('detail').open, false);
  assert.equal(app.run('detailPR'), null);
  assert.equal(app.run('detailRepo'), null);
  assert.equal(app.run('detailSnapshot'), null);
});

test('leaving the active Triton view invokes its owned resource cleanup', () => {
  const app = createApp();
  let deactivated = 0;
  app.context.window.TritonView = { deactivate() { deactivated++; } };
  app.run("navigate('#triton');navigate('#workbench')");
  assert.equal(deactivated, 1);
});

test('valid zero E2E is not a quality issue, while a missing representative remains an issue', () => {
  const app = createApp();
  app.run("repositoryIndex={generated_at:'2026-10-11T00:00:00Z'};renderAttention([{number:1,issues:[],batches:[{number:1,url:'t/1',eligible:true,e2e_ms:0,status:'success',children:[],issues:[]}]}],[])");
  assert.match(app.element('attention').innerHTML, /<strong>0<\/strong><span>数据质量问题/);
  app.run("renderAttention([{number:2,issues:[],batches:[]}],[])");
  assert.match(app.element('attention').innerHTML, /<strong>1<\/strong><span>数据质量问题/);
});

test('data read timeout covers a stalled JSON body and aborts that request', async () => {
  let expire;
  let signal;
  const app = createApp({
    fetch: async (_url, options) => { signal = options.signal; return { ok: true, json: () => new Promise(() => {}) }; },
    setTimeout(callback) { expire = callback; return 1; }, clearTimeout() {},
  });
  // Run the real fetch callsite as well as its timeout wrapper.
  const reading = app.run("readJSON('data/triton.json','Triton 数据')");
  await Promise.resolve(); await Promise.resolve();
  expire();
  await assert.rejects(reading, /读取超时/);
  assert.equal(signal.aborted, true);
});

test('a failed reread preserves the current valid snapshot and states that it is unchanged', async () => {
  const app = createApp({ fetch: async () => ({ ok: true, json: async () => { throw Error('broken body'); } }) });
  app.run("repositoryIndex={generated_at:'2026-10-11T00:00:00Z',start_ms:1,end_ms:2,repositories:[]};ubsStatus='ok';window.tritonPayload={collected_at:'2026-10-11T00:00:00Z',batches:[]};navigate('#ubs')");
  const previous = app.run('repositoryIndex');
  await app.run('load()');
  assert.equal(app.run('repositoryIndex'), previous);
  assert.equal(app.element('ubs-view').hidden, false);
  assert.match(app.element('loading').textContent, /重新加载快照失败.*数据未更新/);
});

function shardedApp() {
  const repository = 'openeuler/ubs-engine', identity = 'gitcode:' + repository;
  const start = '2026-12-01T00:00:00Z', end = '2026-12-10T00:00:00Z';
  const data = {
    project_id: 'ubs', collector: 'gitcode-actions-v1', snapshot_id: 'a'.repeat(64),
    window: {start_at: start, end_at: end}, collected_at: end, errors: [],
    repositories: {[identity]: {meta: {repository, profile: 'ubs-actions-first-feedback-v1',
      start_ms: Date.parse(start), end_ms: Date.parse(end), expected_prs: 0, collected_prs: 0}, prs: []}},
  };
  const index = {
    actions_snapshot: true, actions_overview: data,
    actions_shards: {[identity]: 'repos/actions/ubs-engine.json'},
    repositories: [{name: 'ubs-engine', repository, status: 'pending'}],
  };
  const responses = {
    'data/repositories.json': index, 'data/repos/actions/ubs-engine.json': data, 'data/ubs-actions.json': data,
    'data/triton.json': require('./fixtures/minimal/triton.json'),
  };
  const app = createApp({fetch: async url => ({ok: true, json: async () => responses[url]})});
  app.context.window.UBSActions = require('../web/ubs-actions.js');
  return {app, data, responses};
}

test('a failed aggregate read leaves valid shards accessible and can be retried', async () => {
  const {app, data, responses} = shardedApp();
  responses['data/ubs-actions.json'] = {...data, snapshot_id: 'b'.repeat(64)};
  await app.run('load()');
  assert.equal(await app.run('requestUBSDetails()'), false);
  assert.equal(await app.run("requestUBSDetails('ubs-engine')"), true);
  assert.equal(app.run('ubsIndexError'), null);
  assert.equal(app.run('ubsStatus'), 'ok');
  assert.equal(app.run("ubsRepositoryDetails.get('ubs-engine').meta.snapshot_id"), data.snapshot_id);
  responses['data/ubs-actions.json'] = data;
  assert.equal(await app.run('requestUBSDetails()'), true);
  assert.equal(app.run('ubsOverviewOnly'), false);
});

test('a failed refresh rebinds detail reads to the retained index and rejects mixed generations', async () => {
  const {app, data, responses} = shardedApp();
  await app.run('load()');
  const request = app.run('requestUBSDetails');
  responses['data/repositories.json'] = {};
  responses['data/ubs-actions.json'] = responses['data/repos/actions/ubs-engine.json'] =
    {...data, snapshot_id: 'b'.repeat(64)};
  await app.run('load(true)');
  assert.notEqual(app.run('requestUBSDetails'), request);
  assert.equal(await app.run("requestUBSDetails('ubs-engine')"), false);
  assert.equal(app.run('ubsRepositoryDetails.size'), 0);
  assert.equal(app.run('repositoryIndex.snapshot_id'), data.snapshot_id);
  responses['data/ubs-actions.json'] = data;
  assert.equal(await app.run('requestUBSDetails()'), true);
  assert.equal(app.run('ubsStatus'), 'failed', 'reading old evidence cannot mark the new index as fresh');
  assert.match(app.element('loading').textContent, /重新加载快照失败.*数据未更新/);
  assert.equal(app.element('loading').hidden, false);
});

test('EC-009: the retired workbench route collapses to the UBS overview', () => {
  const app = createApp();
  app.run("navigate('#workbench')");
  assert.equal(app.context.location.hash, '#projects/ubs/overview');
  assert.equal(app.element('workbench-view').hidden, true);
  assert.equal(app.element('ubs-view').hidden, false);
});

test('EC-001/EC-002: the page heading names the community or repository, not a promo hero', () => {
  const app = createApp();
  app.run("navigate('#ubs')");
  assert.match(app.element('pageTitle').textContent, /UBSCore 总览/);
  app.run("navigate('#ubs/repo/ubs-engine')");
  assert.match(app.element('pageTitle').textContent, /ubs-engine/);
  app.run("navigate('#triton')");
  assert.match(app.element('pageTitle').textContent, /Triton-Ascend 工程效能/);
  const html = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
  assert.doesNotMatch(html, /让每一次提交，清晰可见/, 'promotional hero removed');
});

test('EC-012: the retired method task collapses to the UBS overview and its template is gone', () => {
  const app = createApp();
  app.run("navigate('#projects/ubs/method')");
  assert.equal(app.element('ubs-view').hidden, false, 'method task opens the UBS overview');
  assert.equal(app.element('triton-view').hidden, true);
  const html = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
  assert.doesNotMatch(html, /id="method-view"/, 'method-view template removed from the shell');
});

test('EC-012: the retired quality/collection tasks collapse to overview or repo engineering', () => {
  const app = createApp();
  app.run("navigate('#projects/ubs/quality')");
  assert.equal(app.element('ubs-view').hidden, false, 'quality without a repo opens the overview');
  assert.equal(app.context.location.hash, '#projects/ubs/overview');
  app.run("navigate('#projects/ubs/collection')");
  assert.equal(app.element('ubs-view').hidden, false, 'collection collapses to the overview');
  assert.equal(app.context.location.hash, '#projects/ubs/overview');
  const html = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
  assert.doesNotMatch(html, /id="quality"/, 'quality template removed from the shell');
});

test('EC-003: triton records collapse into the merged engineering page (one URL, charts + list)', () => {
  const app = createApp();
  app.run("navigate('#projects/triton/records')");
  assert.equal(app.context.location.hash, '#projects/triton/engineering', 'records URL canonicalizes to engineering');
  assert.equal(app.element('triton-view').hidden, false);
  assert.equal(app.element('ubs-view').hidden, true);
});

test('a repository reread failure keeps its previous validated snapshot available for detail', async () => {
  const app = createApp({ fetch: async url => ({ ok: true, json: async () => {
    if (url.includes('repos/')) throw Error('repository body failed');
    if (url.includes('triton')) return { batches: [] };
    return { generated_at: '2026-10-11T00:00:00Z', start_ms: 3, end_ms: 4, repositories: [{ name: 'ubs-engine', repository: 'openeuler/ubs-engine', snapshot: 'repos/ubs-engine.json', status: 'success' }] };
  } }) });
  app.context.location.hash = '#workbench';
  app.run("repositorySnapshots={'ubs-engine':{meta:{repository:'openeuler/ubs-engine',start_ms:1,end_ms:2,collected_at:'2026-10-10T00:00:00Z'},prs:[]}}");
  const prior = app.run("repositorySnapshots['ubs-engine']");
  await app.run('load()');
  assert.equal(app.run("repositorySnapshots['ubs-engine']"), prior);
  assert.equal(app.run('repositoryIndex.repositories[0].status'), 'failed');
  assert.equal(app.run('Metrics.repositoryRows(repositoryIndex,repositorySnapshots)[0].included'), false);
});

test('EC-009: reloading a retired workbench hash settles on the UBS overview', async () => {
  const app = createApp({ fetch: async url => ({ ok: true, json: async () => url.includes('triton')
    ? { collected_at: '2026-10-11T00:00:00Z', batches: [] }
    : { generated_at: '2026-10-11T00:00:00Z', start_ms: 1, end_ms: 2, repositories: [] } }) });
  app.context.location.hash = '#workbench';
  await app.run('load()');
  await Promise.resolve();
  assert.equal(app.element('ubs-view').hidden, false);
  assert.equal(app.element('workbench-view').hidden, true);
});

test('mobile layout keeps Triton result and duration columns in a module scrolling region', () => {
  const css = fs.readFileSync(path.join(__dirname, '../web/style.css'), 'utf8');
  assert.doesNotMatch(css, /\.row-main>:nth-child\(4\),\.row-main>:nth-child\(6\)\{display:none\}/);
  assert.match(css, /\.rows\{[^}]*overflow-x:auto/);
});

test('bootstrap cannot overwrite the truthful workbench with a missing release report', () => {
  const html = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
  assert.doesNotMatch(html, /<script src="shell-init.js" defer>/);
});
