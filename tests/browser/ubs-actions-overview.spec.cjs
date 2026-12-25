const { test, expect, allowError } = require('./error-guard');
const { readFileSync } = require('node:fs');

const start = Date.parse('2026-12-01T00:00:00Z');
const end = Date.parse('2026-12-10T00:00:00Z');
const repository = 'openeuler/ubs-engine';
const repoId = 'gitcode:' + repository;
const otherRepo = 'openeuler/OmniStateStore';
const otherId = 'gitcode:' + otherRepo;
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
  for (const repo of Object.values(overview.repositories)) {
    for (const pr of repo.prs) {
      delete pr.title;
      for (const run of pr.runs) run.jobs = [];
    }
  }
  return { actions_snapshot: true, actions_overview: overview,
    repositories: Object.values(data.repositories).map(({meta}) => ({
      name: meta.repository.split('/').at(-1), repository: meta.repository, status: 'pending',
    })) };
}

function shardedSnapshot(version) {
  const data = snapshot(version);
  data.repositories[otherId] = {
    meta: {...data.repositories[repoId].meta, repository: otherRepo},
    prs: data.repositories[repoId].prs.map(pr => ({
      ...pr, number: pr.number + 10, repository: otherRepo, title: 'Omni title ' + pr.number,
    })),
  };
  return data;
}

function shardedIndex(data) {
  return {...indexFor(data), actions_shards: {
    [repoId]: 'repos/actions/ubs-engine.json', [otherId]: 'repos/actions/OmniStateStore.json',
  }};
}

const shard = (data, id) => ({...data, repositories: {[id]: data.repositories[id]}});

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

test('direct Actions repository and PR routes fetch just their shard and bind CSV to its snapshot', async ({ page }) => {
  const source = shardedSnapshot('a'), tritonGate = barrier(), requests = [];
  await serve(page, {index: () => shardedIndex(source), tritonGate, details: () => {
    requests.push('full');
    return source;
  }});
  await page.route('**/data/repos/actions/*.json', route => {
    const name = route.request().url().split('/').at(-1);
    requests.push(name);
    return route.fulfill({json: shard(source, name === 'ubs-engine.json' ? repoId : otherId)});
  });
  await page.goto('./#projects/ubs/records?repository=ubs-engine&pr=42');
  await expect(page.getByRole('dialog')).toContainText('Build_x86-64 evidence');
  await page.keyboard.press('Escape');
  const metadata = page.waitForEvent('download', file => file.suggestedFilename()==='ubs-engine-pr-summary.export.json');
  await page.locator('#export').click();
  const evidence = JSON.parse(readFileSync(await (await metadata).path(), 'utf8'));
  expect(evidence.snapshot_id).toBe(source.snapshot_id);
  expect(evidence.snapshot_fingerprint).toBe(source.snapshot_id);
  expect(evidence.collected_at).toBe(source.collected_at);
  expect(evidence.profile_version).toBe('ubs-actions-first-feedback-v1');
  expect(requests).toEqual(['ubs-engine.json']);
  tritonGate.release();
});

test('a pending shard does not block another repository and aggregate export requests full evidence once', async ({ page }) => {
  const source = shardedSnapshot('a'), engineGate = barrier(), requests = [];
  await serve(page, {index: () => shardedIndex(source), details: () => {
    requests.push('full');
    return source;
  }});
  await page.route('**/data/repos/actions/ubs-engine.json', async route => {
    requests.push('engine');
    await engineGate.ready;
    await route.fulfill({json: shard(source, repoId)});
  });
  await page.route('**/data/repos/actions/OmniStateStore.json', route => {
    requests.push('omni');
    return route.fulfill({json: shard(source, otherId)});
  });
  await page.goto('./#projects/ubs/overview?state=merged');
  await expect(page.locator('#repositoryCoverage')).toContainText('2 个 PR / 2 次执行');
  await page.locator('[data-nav="triton"]').click();
  await expect(page.locator('[data-role="chart"]')).toBeVisible();
  await page.locator('[data-nav="ubs"]').click();
  expect(requests).toEqual([]);

  await page.locator('#repositoryRows a', {hasText:'ubs-engine'}).click();
  await expect.poll(()=>requests).toEqual(['engine']);
  await page.locator('#repositorySelect').selectOption('OmniStateStore');
  await expect(page.locator('#prRows')).toContainText('Omni title 42');
  const engineResponse = page.waitForResponse(response=>response.url().endsWith('/actions/ubs-engine.json'));
  engineGate.release();
  await engineResponse;
  await expect(page.locator('#prRows')).toContainText('Omni title 42');
  await page.locator('#repositorySelect').selectOption('ubs-engine');
  await expect(page.locator('#prRows')).toContainText('PR title a42');
  expect(requests).toEqual(['engine','omni']);

  await page.locator('#backRepositories').click();
  await page.locator('#state').selectOption('merged');
  const download = page.waitForEvent('download', file=>file.suggestedFilename()==='repositories-summary.csv');
  await page.locator('#exportRepositories').click();
  const csv = readFileSync(await (await download).path(), 'utf8');
  expect(csv).toContain('"300000","300000","1","137000","137000","1"');
  expect(csv).not.toContain('"1200000"');
  expect(requests).toEqual(['engine','omni','full']);
});

test('a failed aggregate export does not flag a healthy Actions shard and can be retried', async ({page}) => {
  const source = shardedSnapshot('a');
  let full = 0;
  await serve(page, {index: () => shardedIndex(source), details: () => ++full === 1 ? shardedSnapshot('b') : source});
  await page.route('**/data/repos/actions/ubs-engine.json', route => route.fulfill({json: shard(source, repoId)}));
  await page.goto('./#projects/ubs/overview');
  await expect(page.locator('#repositoryCoverage')).toContainText('4 个 PR');
  await page.locator('#exportRepositories').click();
  await expect(page.locator('.export-notice')).toContainText('完整仓库快照不可用');
  await page.locator('#repositoryRows a', {hasText:'ubs-engine'}).click();
  await expect(page.locator('#prRows')).toContainText('PR title a42');
  await expect(page.locator('#loading')).toBeHidden();
  await page.locator('#backRepositories').click();
  const download = page.waitForEvent('download', file => file.suggestedFilename() === 'repositories-summary.export.json');
  await page.locator('#exportRepositories').click();
  const evidence = JSON.parse(readFileSync(await (await download).path(), 'utf8'));
  expect(evidence.snapshot_id).toBe(source.snapshot_id);
  expect(full).toBe(2);
});

test('a failed manual index refresh preserves access to unvisited matching shards and aggregate export', async ({page}) => {
  const source = shardedSnapshot('a');
  let invalid = false;
  await serve(page, {index: () => invalid ? {} : shardedIndex(source), details: () => source});
  await page.route('**/data/repos/actions/OmniStateStore.json', route => route.fulfill({json: shard(source, otherId)}));
  await page.goto('./#projects/ubs/overview');
  await expect(page.locator('#repositoryCoverage')).toContainText('4 个 PR');
  invalid = true;
  await page.locator('#reload').click();
  await expect(page.locator('#refreshStatus')).toContainText('刷新遇到问题');
  await page.locator('#repositoryRows a', {hasText:'OmniStateStore'}).click();
  await expect(page.locator('#prRows')).toContainText('Omni title 42');
  await expect(page.locator('#loading')).toContainText('数据未更新');
  await page.locator('#backRepositories').click();
  const download = page.waitForEvent('download', file => file.suggestedFilename() === 'repositories-summary.export.json');
  await page.locator('#exportRepositories').click();
  const evidence = JSON.parse(readFileSync(await (await download).path(), 'utf8'));
  expect(evidence.snapshot_id).toBe(source.snapshot_id);
  await expect(page.locator('#loading')).toContainText('数据未更新');
  await expect(page.locator('#loading')).toBeVisible();
});

for (const status of ['missing','wrong version']) {
  test(`a ${status} Actions shard falls back to the verified monolith`, async ({ page }) => {
    const source = shardedSnapshot('a'), tritonGate = barrier();
    let full = 0;
    await serve(page, {index: () => shardedIndex(source), tritonGate, details: () => {
      full++;
      return source;
    }});
    if(status==='missing')allowError(page, error=>error.status===404 && error.url?.endsWith('/actions/ubs-engine.json'));
    await page.route('**/data/repos/actions/ubs-engine.json', route => status==='missing'
      ? route.fulfill({status:404}) : route.fulfill({json:shard(shardedSnapshot('b'),repoId)}));
    await page.goto('./#projects/ubs/records?repository=ubs-engine&pr=42');
    await expect(page.getByRole('dialog')).toContainText('PR title a42');
    await expect(page.getByRole('dialog')).toContainText('Build_x86-64 evidence');
    expect(full).toBe(1);
    tritonGate.release();
  });
}

test('manual refresh keeps current evidence until the selected new shard is ready', async ({page}) => {
  const previous=shardedSnapshot('a'), next=shardedSnapshot('b'), pending=barrier();
  let fresh=false, full=0;
  await page.addInitScript(()=>{
    const fetchSnapshot=window.fetch.bind(window);
    window.repoModes=[];
    window.fetch=(url,options)=>{
      if(String(url).endsWith('/actions/ubs-engine.json'))window.repoModes.push(options.cache);
      return fetchSnapshot(url,options);
    };
  });
  await serve(page,{index:()=>shardedIndex(fresh?next:previous),details:()=>{full++;return next;}});
  await page.route('**/data/repos/actions/ubs-engine.json',async route=>{
    if(fresh)await pending.ready;
    await route.fulfill({json:shard(fresh?next:previous,repoId)});
  });
  await page.goto('./#projects/ubs/engineering?repository=ubs-engine');
  await expect(page.locator('#prRows')).toContainText('PR title a42');
  fresh=true;
  const refreshedShard=page.waitForRequest(request=>request.url().endsWith('/actions/ubs-engine.json'));
  await page.locator('#reload').click();
  await refreshedShard;
  await expect(page.locator('#prRows')).toContainText('PR title a42');
  pending.release();
  await expect(page.locator('#prRows')).toContainText('PR title b42');
  await expect(page.locator('#refreshStatus')).toHaveText('快照已刷新');
  expect(await page.evaluate(()=>window.repoModes)).toEqual(['no-cache','reload']);
  expect(full).toBe(0);
});

test('mixed-version shard and monolith fail closed while another repository remains usable', async ({page}) => {
  const source=shardedSnapshot('a'), otherVersion=shardedSnapshot('b');
  await serve(page,{index:()=>shardedIndex(source),details:()=>otherVersion});
  await page.route('**/data/repos/actions/ubs-engine.json', route=>route.fulfill({json:shard(otherVersion,repoId)}));
  await page.route('**/data/repos/actions/OmniStateStore.json', route=>route.fulfill({json:shard(source,otherId)}));
  await page.goto('./#projects/ubs/engineering?repository=ubs-engine');
  await expect(page.locator('#loading')).toContainText('快照版本不一致');
  await expect(page.locator('#repoMain')).toBeHidden();
  await page.locator('#repositorySelect').selectOption('OmniStateStore');
  await expect(page.locator('#prRows')).toContainText('Omni title 42');
  await expect(page.locator('#loading')).toBeHidden();
});

test('Actions overview reconciles unresolved revisions and non-decisions with observed runs', async ({page}) => {
  const data = snapshot();
  const runs = data.repositories[repoId].prs[0].runs;
  for (const outcome of ['passed','failed','cancelled','pending','skipped','unverified']) {
    runs.push({...runs[0], id: outcome, status: 'unassociated', outcome, sha: null});
  }
  await serve(page, {index: () => indexFor(data), details: () => data});
  await page.goto('./#projects/ubs/overview');
  await expect(page.locator('#repositoryRows')).toContainText('8 次执行');
  await expect(page.locator('#repositoryRows')).toContainText('2 / 2 / 1 / 1');
  await expect(page.locator('#repositoryRows')).toContainText('跳过 1 · 未核实 1');
  await expect(page.locator('#repositoryKpis')).toContainText('18.50');
  await page.locator('#state').selectOption('merged');
  await expect(page.locator('#repositoryRows')).toContainText('2 / 1 / 1 / 1');
});
