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

test('retains missing feedback in denominator and pools PR rows', () => {
  const rows = [make(9, 200, 300000), make(10, 300, null), make(4, 400, 600000)];
  const stats = actions.summarize(rows);
  assert.equal(stats.feedback.p90, 570000);
  assert.equal(stats.feedback.p50, 450000);
  assert.equal(stats.coverage, 2 / 3);
  assert.equal(stats.withoutFeedback, 1);
  assert.equal(actions.summarize([]).coverage, null);
});

test('exports Actions job and PR evidence even for a PR without Actions', () => {
  const run = {id: 'run-9', attempt: 2, status: 'failed', event: 'MR', workflow: 'gate.yml',
    jobs: [{id: 'job-1', execution_id: 'attempt-2', name: 'Compile', status: 'FAILED',
      queue_ms: 20, duration_ms: 30}]};
  const rows = actions.evidenceRows([make(9, 200, 300000, run), make(10, 300, null)]);
  assert.equal(rows.length, 3);
  assert.ok(rows[1].includes('run-9'));
  assert.ok(rows[1].includes('attempt-2'));
  assert.ok(rows[1].includes(300000));
  assert.ok(rows[1].includes(20));
  assert.equal(rows[1].length, rows[0].length);
  assert.equal(rows[2].length, rows[0].length);
});

test('renders primary feedback, repository filter and escaped job evidence', () => {
  const run = {id: 'run-9', status: 'failed', event: 'MR', jobs: [
    {id: 'job-1', name: '<Compile>', status: 'FAILED', queue_ms: 20, duration_ms: 30},
  ]};
  const pr = make(9, 200, 300000, run);
  const html = actions.markup([pr], [pr.repository], pr.repository, {
    date: String, minute: value => value == null ? '—' : String(value / 60000),
    esc: value => String(value).replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
  });
  assert.match(html, /首次门禁反馈 P90/);
  assert.match(html, /<option[^>]*selected/);
  assert.match(html, /&lt;Compile&gt;/);
  assert.match(html, /run-9/);
  assert.doesNotMatch(html, /<Compile>/);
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
