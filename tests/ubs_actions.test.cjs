const test = require('node:test');
const assert = require('node:assert/strict');
const actions = require('../web/ubs-actions.js');

const make = (number, created, feedback, run) => ({
  number, created_ms: created, title: 'Fix gate', repository: 'openeuler/ubs-engine',
  base_branch: 'br_UnifiedBus', url: 'https://gitcode.com/openeuler/ubs-engine/pull/9',
  feedback: {feedback_ms: feedback, feedback_status: feedback == null ? null : 'failed',
    feedback_run_id: run?.id, pass_ms: null, rerun: false},
  runs: run ? [run] : [],
});

test('rejects incomplete or mismatched Actions snapshots', () => {
  const start = '2026-11-07T07:30:00+08:00', end = '2026-12-07T07:30:00+08:00';
  const payload = {project_id: 'ubs', collector: 'gitcode-actions-v1', collected_at: end,
    window: {start_at: start, end_at: end}, errors: [],
    repositories: {'gitcode:openeuler/ubs-engine': {meta: {
      profile: 'ubs-actions-first-feedback-v1', repository: 'openeuler/ubs-engine',
      start_ms: Date.parse(start), end_ms: Date.parse(end), expected_prs: 0, collected_prs: 0,
    }, prs: []}}};
  assert.equal(actions.validSnapshot(payload), true);
  assert.equal(actions.validSnapshot({...payload, errors: ['failed']}), false);
  payload.repositories['gitcode:openeuler/ubs-engine'].meta.end_ms--;
  assert.equal(actions.validSnapshot(payload), false);
});

test('only a valid same-version Actions overview can pair with a full snapshot', () => {
  const start = '2026-11-07T07:30:00+08:00', end = '2026-12-07T07:30:00+08:00';
  const repo = 'openeuler/ubs-engine';
  const repositories = [{repository: repo}];
  const overview = {project_id: 'ubs', collector: 'gitcode-actions-v1', collected_at: end,
    snapshot_id: 'a'.repeat(64), window: {start_at: start, end_at: end}, errors: [],
    repositories: {['gitcode:'+repo]: {meta: {profile: 'ubs-actions-first-feedback-v1', repository: repo,
      start_ms: Date.parse(start), end_ms: Date.parse(end), expected_prs: 0, collected_prs: 0}, prs: []}}};
  assert.equal(actions.overviewOf({repositories, actions_overview: overview}), overview);
  assert.equal(actions.overviewOf({repositories}), null);
  assert.equal(actions.overviewOf({repositories, actions_overview: {...overview, snapshot_id: 'invalid'}}), null);
  assert.equal(actions.overviewOf({repositories, actions_overview: {...overview, repositories: {['gitcode:'+repo]: null}}}), null);
  assert.equal(actions.sameSnapshot(overview, structuredClone(overview)), true);
  assert.equal(actions.sameSnapshot(overview, {...overview, snapshot_id: 'b'.repeat(64)}), false);
  assert.equal(actions.sameSnapshot(overview, {...overview, collected_at: start}), false);
  assert.equal(actions.sameSnapshot(overview, {...overview, window: {...overview.window, end_at: start}}), false);
});

test('a shard must use the indexed repository path, version and PR identities', () => {
  const start = '2026-11-07T07:30:00+08:00', end = '2026-12-07T07:30:00+08:00';
  const repository = 'openeuler/OmniStateStore', id = 'gitcode:' + repository;
  const entry = {name: 'OmniStateStore', repository};
  const path = 'repos/actions/OmniStateStore.json';
  const index = {repositories: [entry], actions_shards: {[id]: path}};
  assert.equal(actions.shardPath(index, entry), path);
  assert.equal(actions.shardPath(index, {...entry, name: '../OmniStateStore'}), null);
  assert.equal(actions.shardPath(index, {...entry, name: 'omnistatestore'}), null);
  assert.equal(actions.shardPath(index, {...entry, repository: 42}), null);
  assert.equal(actions.shardPath({...index, actions_shards: {[id]: '../other.json'}}, entry), null);
  assert.equal(actions.shardPath({repositories: [entry]}, entry), null);
  const overview = {project_id: 'ubs', collector: 'gitcode-actions-v1', collected_at: end,
    snapshot_id: 'a'.repeat(64), window: {start_at: start, end_at: end}, errors: [],
    repositories: {[id]: {meta: {profile: 'ubs-actions-first-feedback-v1', repository,
      start_ms: Date.parse(start), end_ms: Date.parse(end), expected_prs: 1, collected_prs: 1},
      prs: [{number: 42, repository, feedback: {}, runs: []}]}}};
  const detail = structuredClone(overview);
  assert.equal(actions.validShard(detail, overview, entry), true);
  assert.equal(actions.validShard(detail, null, entry), false);
  assert.equal(actions.project(detail).snapshots.OmniStateStore.meta.snapshot_id, detail.snapshot_id);
  assert.equal(actions.validShard({...detail, snapshot_id: 'b'.repeat(64)}, overview, entry), false);
  detail.repositories[id].prs[0].number++;
  assert.equal(actions.validShard(detail, overview, entry), false);
});

test('projects Actions data onto existing repository and PR views without choosing a later run', () => {
  const run = (id, elapsed) => ({id, start_ms: 1000, end_ms: 1000 + elapsed, status: 'failed', jobs: []});
  const pr = make(9, 100, 900, run('first', 20));
  pr.runs.push(run('later', 4000));
  const payload = {
    collected_at: '2026-12-07T09:00:00Z', window: {start_at: '2026-11-07T08:00:00Z', end_at: '2026-12-07T08:00:00Z'},
    repositories: {'gitcode:openeuler/ubs-engine': {meta: {repository: pr.repository}, prs: [pr]}},
  };
  const result = actions.project(payload);
  const row = result.snapshots['ubs-engine'].prs[0];
  const core = require('../web/core.js');
  assert.equal(core.prMetrics(row).e2e_ms, 900);
  assert.equal(core.aggregate([row]).e2e.p90, 900);
  assert.equal(row.batches[1].e2e_ms, 4000);
  assert.equal(result.index.repositories[0].status, 'success');
});

test('keeps unresolved Actions runs visible without inventing timing or PR feedback', () => {
  const unknown = {id: 'unknown-run', status: 'unassociated', event: 'MR',
    jobs: [{id: 'build', name: 'validation_1', display_name: 'Build_x86-64', status: 'COMPLETED', queue_ms: null,
      duration_ms: 20, start_ms: 100, end_ms: 120}]};
  const pr = make(9, 100, null, unknown);
  pr.author = 'contributor';
  const payload = {
    collected_at: '2026-12-07T09:00:00Z', window: {start_at: '2026-11-07T08:00:00Z', end_at: '2026-12-07T08:00:00Z'},
    repositories: {'gitcode:openeuler/ubs-engine': {meta: {repository: pr.repository}, prs: [pr]}},
  };
  const row = actions.project(payload).snapshots['ubs-engine'].prs[0];
  const [batch] = row.batches;
  assert.equal(row.author, 'contributor');
  assert.equal(require('../web/core.js').prMetrics(row).e2e_ms, null);
  assert.equal(batch.status, 'incomplete');
  assert.equal(batch.eligible, false);
  assert.equal(batch.children[0].duration_ms, 20);
  assert.equal(batch.children[0].kind, 'x86');
  assert.equal(batch.children[0].name, 'Build_x86-64');
  assert.equal(batch.children[0].queue_ms, null);
  assert.equal(batch.children[0].total_ms, null);
  assert.match(batch.issues[0], /未核实/);
});

test('uses actual engine build, unit test and integration task durations', () => {
  const run = {id: 'engine-run', sha: 'abcdef', status: 'failed', event: 'MR', jobs: [
    {id: '1', name: 'CI_2', display_name: 'Build_process_mem_compile', status: 'COMPLETED', duration_ms: 20, queue_ms: 3},
    {id: '2', name: 'CI_4', display_name: 'Build_ubs_engine_compile', status: 'COMPLETED', duration_ms: 40, queue_ms: 2},
    {id: '3', name: 'CI_3', display_name: 'UT_process_mem_ut', status: 'FAILED', duration_ms: 15, queue_ms: null},
    {id: 'parent', name: 'CI', display_name: 'Build and UT', status: 'FAILED', duration_ms: 300, queue_ms: 2},
    {id: '4', name: 'CI_1', display_name: 'ubs_engine_it', status: 'FAILED', duration_ms: 90, queue_ms: 1},
  ]};
  const pr = make(9, 100, 300, run);
  const data = {collected_at: '2026-12-07T09:00:00Z',
    window: {start_at: '2026-11-07T08:00:00Z', end_at: '2026-12-07T08:00:00Z'},
    repositories: {'gitcode:openeuler/ubs-engine': {meta: {repository: pr.repository}, prs: [pr]}}};
  const projected = actions.project(data).snapshots['ubs-engine'].prs[0];
  const core = require('../web/core.js');
  const m = core.prMetrics(projected);
  assert.equal(m.build.duration_ms, 40);
  assert.equal(m.ut.total_ms, null);
  assert.equal(m.it.total_ms, 91);
  assert.equal(core.aggregate([projected], ['build','ut','it']).it.total.n, 1);
});

test('record maxima are independent across runs and absent times stay unknown', () => {
  const pr = {runs:[
    {status:'passed', start_ms:100, end_ms:900, jobs:[{queue_ms:0},{queue_ms:200}]},
    {status:'failed', start_ms:1000, end_ms:1300, jobs:[{queue_ms:450}]},
    {status:'pending', start_ms:1400, end_ms:null, jobs:[{queue_ms:null}]},
    {status:'failed', start_ms:1500, end_ms:1450, jobs:[{queue_ms:-40}]},
  ]};
  const core = require('../web/core.js');
  assert.deepEqual(core.prRunMaxima(pr), {duration_ms:800,queue_ms:450});
  assert.deepEqual(core.prRunMaxima({runs:[]}), {duration_ms:null,queue_ms:null});
  assert.deepEqual(core.prRunMaxima({runs:[{status:'passed',start_ms:50,end_ms:50,jobs:[{queue_ms:0}]}]}),
    {duration_ms:0,queue_ms:0});
});

test('PR 1876 uses the longest decided gate, excluding a longer cancelled run', () => {
  const cancelled = {id:'65f5feb3ce4345b39ac2f319cd17ece0', number:227, status:'unassociated', outcome:'cancelled',
    start_ms:1796645727000, end_ms:1796694236000, jobs:[{queue_ms:11000}]};
  const earlier = {id:'0b71e1b7e4cb4a12b1bd5b7d9b0a4208', number:229, status:'unassociated', outcome:'passed',
    start_ms:1796696435000, end_ms:1796697761000, jobs:[]};
  const current = {id:'acd765b5bb514c8490a6ca71d00c1c02', number:232, status:'passed', outcome:'passed',
    start_ms:1796701143000, end_ms:1796702870000, jobs:[{queue_ms:904000}]};
  const pr = make(1876, 1796645694000, null, cancelled);
  const payload = {
    collected_at: '2026-12-08T10:32:45Z', window: {start_at: '2026-11-08T09:00:00Z', end_at: '2026-12-08T09:00:00Z'},
    repositories: {'gitcode:openeuler/ubs-engine': {meta: {repository: pr.repository}, prs: [pr]}},
  };
  const core = require('../web/core.js');
  assert.deepEqual(core.prRunMaxima(pr), {duration_ms:null,queue_ms:11000});
  pr.runs.push(earlier);
  assert.equal(core.prRunMaxima(pr).duration_ms, 1326000);
  pr.runs.push(current, {id:'unverified', status:'unverified', outcome:'unverified', start_ms:1, end_ms:9999999, jobs:[]});
  const row = actions.project(payload).snapshots['ubs-engine'].prs[0];
  assert.deepEqual(core.prRunMaxima(row), {duration_ms:1727000,queue_ms:904000});
  assert.equal(row.batches[0].cancelled, true);
  assert.equal(row.batches[0].eligible, false);
});

test('count every Actions outcome once without promoting unverified revisions to feedback', () => {
  const pr = make(26, 100, null);
  const statuses = ['COMPLETED','FAILED','CANCELED','IGNORED','SKIPPED','PENDING','UNKNOWN'];
  pr.runs = ['passed','failed','cancelled','pending','skipped','unverified'].map((outcome, i) => ({
    id: 'gate-' + i, status: 'unassociated', outcome, start_ms: 110, end_ms: 130,
    jobs: statuses.map(status => ({id: status, name: status, status})),
  }));
  const payload = {window: {}, repositories: {repo: {meta: {repository: pr.repository}, prs: [pr]}}};
  const row = actions.project(payload).snapshots['ubs-engine'].prs[0];
  const expected = ['success','failure','cancelled','running','skipped','incomplete'];
  assert.deepEqual(row.batches.map(b => b.status), expected);
  assert.deepEqual(row.batches.map(b => b.trigger.displayStatus), expected);
  assert.deepEqual(row.batches[0].children.map(j => j.displayStatus),
    ['success','failure','cancelled','skipped','skipped','running','incomplete']);
  assert.ok(row.batches.every(b => !b.eligible && b.issues.includes('运行版本未核实')));
  assert.equal(require('../web/core.js').prMetrics(row).e2e_ms, null);
});
