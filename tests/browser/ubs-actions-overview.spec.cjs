const { test, expect } = require('./error-guard');
const { readFileSync } = require('node:fs');

const start = Date.parse('2026-12-01T00:00:00Z');
const end = Date.parse('2026-12-10T00:00:00Z');
const repository = 'openeuler/ubs-engine';
const repoId = 'gitcode:' + repository;
const triton = require('../fixtures/minimal/triton.json');

function snapshot(version = 'a') {
  const prs = [42, 43].map((number, i) => ({
    number, repository, state: i ? 'opened' : 'closed', merged_ms: i ? null : start + 590000,
    base_branch: 'master', created_ms: start + 1000, title: 'PR title ' + version + number,
    url: 'https://gitcode.com/' + repository + '/pull/' + number,
    feedback: { feedback_ms: 300000 + i * 900000, feedback_run_id: 'gate-' + number, pass_ms: null },
    runs: [{ id: 'gate-' + number, status: i ? 'failed' : 'passed', event: 'MR', sha: 'abc123',
      start_ms: start + 2000, end_ms: start + 180000,
      jobs: [{ id: 'job', name: 'Build_x86-64 evidence', status: 'COMPLETED',
        queue_ms: 37000 + i * 90000, duration_ms: 100000, start_ms: start + 39000, end_ms: start + 139000 }] }],
  }));
  return { project_id: 'ubs', collector: 'gitcode-actions-v1', snapshot_id: version.repeat(64),
    collected_at: new Date(end + 5000).toISOString(),
    window: { start_at: new Date(start).toISOString(), end_at: new Date(end).toISOString() },
    errors: [], repositories: { [repoId]: { prs, meta: { repository, start_ms: start, end_ms: end,
      profile: 'ubs-actions-first-feedback-v1', expected_prs: prs.length, collected_prs: prs.length } } } };
}

function indexFor(data) {
  const overview = structuredClone(data);
  for (const pr of overview.repositories[repoId].prs) {
    delete pr.title;
    for (const run of pr.runs) run.jobs = [];
  }
  return { actions_snapshot: true, actions_overview: overview,
    repositories: [{ name: 'ubs-engine', repository, status: 'pending' }] };
}

function barrier() {
  let release;
  const ready = new Promise(resolve => { release = resolve; });
  return { ready, release };
}

async function serve(page, { index, details, tritonGate }) {
  await page.route('**/data/repositories.json', route => route.fulfill({ json: index() }));
  await page.route('**/data/ubs-actions.json', async route => route.fulfill({ json: await details() }));
  await page.route('**/data/triton.json', async route => {
    if (tritonGate) await tritonGate.ready;
    await route.fulfill({ json: triton });
  });
}

test('Actions overview and filters paint before full data, with fast community switches', async ({ page }) => {
  const source = snapshot(), tritonGate = barrier(), detailsGate = barrier();
  let requests = 0;
  await serve(page, { index: () => indexFor(source), tritonGate, details: async () => {
    requests++;
    await detailsGate.ready;
    return source;
  } });
  await page.goto('./#projects/ubs/overview');
  await expect(page.locator('#repositoryKpis')).toContainText('18.50');
  await expect(page.locator('#repositoryCoverage')).toContainText('2 个 PR / 2 次执行');
  await page.locator('#state').selectOption('merged');
  await expect(page.locator('#repositoryKpis')).toContainText('5.00');
  await expect(page.locator('#repositoryCoverage')).toContainText('1 个 PR / 1 次执行');
  expect(requests).toBe(0);

  await page.locator('[data-nav="triton"]').click();
  tritonGate.release();
  await expect(page.locator('[data-role="chart"]')).toBeVisible();
  await expect.poll(() => requests).toBe(1);
  await page.locator('[data-nav="ubs"]').click();
  await expect(page.locator('#repositoryCoverage')).toContainText('2 个 PR / 2 次执行');

  const paintedRows = await page.locator('#repositoryRows').innerHTML();
  const full = page.waitForResponse(response => response.url().endsWith('/ubs-actions.json'));
  detailsGate.release();
  await full;
  await page.locator('#repositoryRows a').click();
  await expect(page.locator('#prRows tr[data-pr="42"]')).toBeVisible();
  await page.locator('#backRepositories').click();
  expect(await page.locator('#repositoryRows').innerHTML()).toBe(paintedRows);
  expect(requests).toBe(1);
});

test('opening a direct PR deep link fetches matching full evidence before Triton settles', async ({ page }) => {
  const source = snapshot(), tritonGate = barrier(), detailsGate = barrier();
  await serve(page, { index: () => indexFor(source), tritonGate, details: async () => {
    await detailsGate.ready;
    return source;
  } });
  const detailsRequest = page.waitForRequest(request => request.url().endsWith('/ubs-actions.json'));
  await page.goto('./#projects/ubs/records?repository=ubs-engine&pr=42');
  await detailsRequest;
  await expect(page.locator('#loading')).toContainText('正在读取完整');
  await expect(page.getByRole('dialog')).toBeHidden();
  await expect(page.locator('#notice')).not.toContainText('未找到该 PR');
  detailsGate.release();
  await expect(page.getByRole('dialog')).toContainText('PR title a42');
  await expect(page.getByRole('dialog')).toContainText('Build_x86-64 evidence');
  tritonGate.release();
});

test('overview export waits for full job metrics and keeps its click-time state filter', async ({ page }) => {
  const source = snapshot(), tritonGate = barrier(), detailsGate = barrier();
  await serve(page, { index: () => indexFor(source), tritonGate, details: async () => {
    await detailsGate.ready;
    return source;
  } });
  await page.goto('./#projects/ubs/overview');
  await expect(page.locator('#repositoryCoverage')).toContainText('2 个 PR');
  await page.locator('#state').selectOption('merged');
  await page.locator('#exportRepositories').click();
  await expect(page.locator('.export-notice')).toContainText('正在读取仓库明细');
  await page.locator('#state').selectOption('open');
  const download = page.waitForEvent('download', file => file.suggestedFilename()==='repositories-summary.csv');
  detailsGate.release();
  const csv = readFileSync(await (await download).path(), 'utf8');
  expect(csv).toContain('"300000","300000","1","137000","137000","1"');
  expect(csv).not.toContain('"1200000"');
  tritonGate.release();
});

test('a mismatched full snapshot preserves the overview and an explicit reload recovers', async ({ page }) => {
  const previous = snapshot('a'), next = snapshot('b'), tritonGate = barrier();
  let fresh = false;
  await page.addInitScript(() => {
    window.actionsCacheModes=[];
    const fetchSnapshot=window.fetch.bind(window);
    window.fetch=(url, options)=>{
      if(String(url).endsWith('/ubs-actions.json'))window.actionsCacheModes.push(options.cache);
      return fetchSnapshot(url,options);
    };
  });
  await serve(page, { index: () => indexFor(fresh ? next : previous), tritonGate, details: () => next });
  await page.goto('./#projects/ubs/overview');
  await expect(page.locator('#repositoryCoverage')).toContainText('2 个 PR');
  await page.locator('#repositoryRows a').click();
  await expect(page.locator('#loading')).toContainText('快照版本不一致');
  await expect(page.locator('#repoMain')).toBeHidden();
  await page.locator('#backRepositories').click();
  await expect(page.locator('#repositoryCoverage')).toContainText('2 个 PR');

  fresh = true;
  tritonGate.release();
  await page.locator('#reload').click();
  await expect(page.locator('#refreshStatus')).toHaveText('快照已刷新');
  await page.locator('#repositoryRows a').click();
  await expect(page.locator('#prRows')).toContainText('PR title b42');
  expect(await page.evaluate(() => window.actionsCacheModes)).toEqual(['no-cache','reload']);
});

test('a late obsolete detail response cannot overwrite a completed manual refresh', async ({ page }) => {
  const previous = snapshot('a'), next = snapshot('b');
  let fresh = false;
  await page.addInitScript(old => {
    const fetchSnapshot = window.fetch.bind(window);
    let pending = true;
    window.fetch = (url, options) => {
      if(!pending||!String(url).endsWith('/ubs-actions.json'))return fetchSnapshot(url,options);
      pending = false;
      return new Promise(resolve => { window.finishObsolete = () => resolve(new Response(JSON.stringify(old))); });
    };
  }, previous);
  await serve(page, { index: () => indexFor(fresh ? next : previous), details: () => next });
  await page.goto('./#projects/ubs/overview');
  await expect(page.locator('#repositoryCoverage')).toContainText('2 个 PR');
  await page.waitForFunction(() => typeof window.finishObsolete==='function');
  fresh = true;
  await page.locator('#reload').click();
  await expect(page.locator('#refreshStatus')).toHaveText('快照已刷新');
  await page.evaluate(async () => {
    window.finishObsolete();
    await new Promise(requestAnimationFrame);
    await new Promise(requestAnimationFrame);
  });
  await page.locator('#repositoryRows a').click();
  await expect(page.locator('#prRows')).toContainText('PR title b42');
  await expect(page.locator('#prRows')).not.toContainText('PR title a42');
});
