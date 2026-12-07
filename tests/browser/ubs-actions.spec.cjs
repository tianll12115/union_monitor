const {test, expect, allowError} = require('./error-guard');

test('shows Actions feedback, filters repositories, exports evidence and retains stale data', async ({page}) => {
  const end = new Date();
  const start = new Date(end.getTime() - 30 * 86400000);
  const repos = {};
  for (const [slug, number, latency] of [['ubs-engine', 42, 300000], ['ubs-virt', 11, 600000]]) {
    const repository = 'openeuler/' + slug;
    repos['gitcode:' + repository] = {
      meta: {repository, profile: 'ubs-actions-first-feedback-v1', start_ms: +start,
        end_ms: +end, effective_start_ms: +start, expected_prs: 1, collected_prs: 1},
      prs: [{number, repository, base_branch: 'master', created_ms: +start,
        title: slug + ' gate', url: 'https://gitcode.com/' + repository + '/pull/' + number,
        feedback: {feedback_ms: latency, feedback_status: 'failed', feedback_run_id: 'run-a',
          pass_ms: null, rerun: false},
        runs: [{id: 'run-a', workflow: 'gate.yml', event: 'MR', status: 'failed',
          jobs: [{id: 'job-1', name: 'Compile', status: 'FAILED', queue_ms: 100, duration_ms: 200}]}]}],
    };
  }
  const payload = {project_id: 'ubs', collector: 'gitcode-actions-v1', collected_at: end.toISOString(),
    window: {start_at: start.toISOString(), end_at: end.toISOString()}, errors: [], repositories: repos};
  await page.route('**/data/repositories.json', route => route.fulfill({json: {
    actions_snapshot: true, start_ms: +start, end_ms: +end, generated_at: end.toISOString(),
    repositories: Object.values(repos).map(({meta}) => ({
      name: meta.repository.split('/').at(-1), repository: meta.repository, status: 'pending',
    })),
  }}));
  let error = false;
  await page.route('**/data/ubs-actions.json', route => error
    ? route.fulfill({status: 503, body: 'unavailable'})
    : route.fulfill({json: payload}));
  await page.goto('./#projects/ubs/overview');
  const actions = page.locator('#ubs-actions-view');
  await expect(actions.getByRole('heading', {name: '首次门禁反馈 P90'})).toBeVisible();
  await expect(actions.getByRole('link', {name: /#42/})).toHaveAttribute('href',
    'https://gitcode.com/openeuler/ubs-engine/pull/42');
  await actions.locator('summary').filter({hasText: 'Actions 运行'}).first().click();
  await expect(actions.getByText('run-a', {exact: false}).first()).toBeVisible();
  await actions.locator('select').selectOption('openeuler/ubs-virt');
  await expect(actions.getByRole('link', {name: /#11/})).toBeVisible();
  await expect(actions.getByRole('link', {name: /#42/})).toHaveCount(0);
  const download = page.waitForEvent('download');
  await actions.getByRole('button', {name: '导出 CSV'}).click();
  expect((await download).suggestedFilename()).toBe('ubs-actions-feedback.csv');
  error = true;
  allowError(page, entry => entry.url?.includes('/data/ubs-actions.json'));
  await page.locator('#reload').click();
  await expect(page.locator('#notice')).toContainText('上一次有效的 Actions 快照');
  await expect(actions.getByRole('link', {name: /#11/})).toBeVisible();
});
