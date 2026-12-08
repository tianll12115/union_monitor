const {test, expect, allowError} = require('./error-guard');

test('shows Actions feedback, filters repositories, exports evidence and retains stale data', async ({page}) => {
  const collected = new Date();
  const end = new Date(collected.getTime() - 3600000);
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
        runs: [{id: 'run-a', workflow: 'gate.yml', event: 'MR', status: 'failed', start_ms: +start, end_ms: +start + 120000,
          sha: 'abcdef', jobs: [{id: 'job-1', name: slug === 'ubs-engine' ? 'Build_ubs_engine_compile' : 'Compile', status: 'FAILED', queue_ms: 100, duration_ms: 200}]},
          {id: 'run-b', workflow: 'gate.yml', event: 'MR', status: 'passed', start_ms: +start + 200000,
            end_ms: +start + 1927000, jobs: [{id: 'job-2', name: 'Compile', status: 'COMPLETED', queue_ms: 30000}]},
          {id: 'run-c', workflow: 'gate.yml', event: 'MR', status: 'unassociated', outcome: 'cancelled',
            start_ms: +start + 2000000, end_ms: +start + 50509000, jobs: []}]}],
    };
  }
  const payload = {project_id: 'ubs', collector: 'gitcode-actions-v1', collected_at: collected.toISOString(),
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
  await expect(page.locator('#ubs-view')).toBeVisible();
  await expect(page.locator('#repositoryKpis')).toContainText('首次门禁反馈');
  await expect(page.locator('#repositoryRows')).toContainText('ubs-engine');
  await page.locator('#repositoryRows').getByRole('link', {name: /ubs-engine/}).click();
  await expect(page.locator('#recordHead th')).toHaveCount(7);
  await expect(page.locator('#recordHead')).toContainText('最长门禁耗时');
  await expect(page.locator('#recordHead')).toContainText('最长排队耗时');
  await expect(page.locator('#recordHead')).not.toContainText(/首次门禁|构建|单元测试|集成测试/);
  const cutoff = end.toLocaleString('sv-SE', {timeZone: 'Asia/Shanghai'});
  await expect(page.locator('#recordHint')).toContainText(`数据截至 ${cutoff}（北京时间）`);
  const row = page.locator('#prRows tr[data-pr="42"]');
  await expect(row.locator('td')).toHaveCount(7);
  await expect(row.locator('td').nth(4)).toHaveText('28.78');
  await expect(row.locator('td').nth(4).locator('.metric-value')).toHaveAttribute('title', '1,727.000 s');
  await expect(row.locator('td').nth(5)).toHaveText('0.50');
  const aligned = await row.evaluate(tr => {
    const headers = tr.closest('table').tHead.rows[0].cells;
    return [4,5].every(i => {
      const a=headers[i], b=tr.cells[i];
      return a.getBoundingClientRect().right===b.getBoundingClientRect().right &&
        getComputedStyle(a).textAlign==='right' && getComputedStyle(b).textAlign==='right';
    });
  });
  expect(aligned).toBe(true);
  await expect(page.locator('#taskChart .task-bar').first()).toContainText('n=1');
  await page.locator('#backRepositories').click();
  await page.locator('#repositoryRows').getByRole('link', {name: /ubs-virt/}).click();
  await expect(page.locator('#ubs-repo-view')).toBeVisible();
  await expect(page.locator('#trendTitle')).toHaveText('首次门禁反馈趋势');
  await expect(page.locator('#trend svg')).toBeVisible();
  await expect(page.locator('#taskChart')).toBeVisible();
  await expect(page.locator('#prRows')).toContainText('#11');
  await expect(page.locator('#prRows')).not.toContainText('#42');
  await page.locator('#prRows').getByRole('button', {name: /#11/}).click();
  await expect(page.getByRole('link', {name: /查看 Actions 运行/})).toHaveAttribute('href',
    'https://api.gitcode.com/api/v8/repos/openeuler/ubs-virt/actions/runs/run-a');
  await page.keyboard.press('Escape');
  const download = page.waitForEvent('download');
  await page.locator('#export').click();
  const file = await download;
  expect(file.suggestedFilename()).toBe('ubs-virt-pr-summary.csv');
  const contents = require('node:fs').readFileSync(await file.path(),'utf8');
  expect(contents).toContain('最长门禁耗时 ms');
  expect(contents).toContain('"1727000","30000"');
  error = true;
  allowError(page, entry => entry.url?.includes('/data/ubs-actions.json'));
  await page.locator('#reload').click();
  await expect(page.locator('#loading')).toContainText('当前仍显示');
  await expect(page.locator('#prRows')).toContainText('#11');
});
