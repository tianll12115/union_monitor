const { test, expect } = require('./error-guard');
const fixture = require('../fixtures/minimal/triton.json');

test('changing Triton history keeps the selected control, expanded groups and scroll position', async ({ page }) => {
  const base = fixture.batches[0];
  const batches = Array.from({ length: 20 }, (_, i) => ({
    ...base, id: 'history-' + i, sha: i < 10 ? 'first-change' : 'second-change',
    action_name: 'Integration Tests', workflows: [{ ...base.workflows[0], name: 'Integration Tests' }],
    action_url: 'https://github.com/triton-lang/triton-ascend/actions/runs/' + (1000 + i),
  }));
  await page.route('**/data/triton.json*', route => route.fulfill({ json: { ...fixture, batches } }));
  await page.setViewportSize({ width: 390, height: 500 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('./#projects/triton/engineering?batch=history-0');
  const dialog = page.getByRole('dialog', { name: '记录详情' });
  const history = dialog.getByLabel('PR 提交历史');
  const secondGroup = history.locator('details').last();
  await secondGroup.locator('summary').click();
  const next = secondGroup.locator('[data-history-id="history-16"]');
  await next.scrollIntoViewIfNeeded();
  await next.focus();
  const scroll = await dialog.evaluate(element => element.scrollTop);
  expect(scroll).toBeGreaterThan(0);
  const original = await next.elementHandle();

  await next.press('Enter');
  await expect(next).toHaveAttribute('aria-pressed', 'true');
  await expect(next).toBeFocused();
  expect(await original.evaluate(element => element.isConnected)).toBe(true);
  await expect(history.locator('details[open]')).toHaveCount(2);
  await expect(dialog.locator('.detail-footer a')).toHaveAttribute('href', batches[16].action_url);
  expect(await dialog.evaluate(element => element.scrollTop)).toBe(scroll);
  expect(await dialog.locator('[data-role="tritonBatchEvidence"]').evaluate(element => element.getAnimations().length)).toBe(0);

  await page.emulateMedia({ reducedMotion: 'no-preference' });
  const transition = await dialog.evaluate(element => {
    const evidence = element.querySelector('[data-role="tritonBatchEvidence"]');
    element.querySelector('[data-history-id="history-17"]').click();
    const [previous] = evidence.getAnimations();
    element.querySelector('[data-history-id="history-18"]').click();
    const current = evidence.getAnimations();
    return { canceled: previous?.playState === 'idle', active: current.length };
  });
  expect(transition).toEqual({ canceled: true, active: 1 });
  await expect(secondGroup.locator('[data-history-id="history-18"]')).toBeFocused();
  await expect(dialog.locator('.detail-footer a')).toHaveAttribute('href', batches[18].action_url);
});

test('switching between overlapping PRs preserves the overlap controls and swaps history', async ({ page }) => {
  const base = fixture.batches[0];
  const batches = [101, 202].map(pr => ({
    ...base, id: 'overlap-' + pr, pr, sha: 'commit-' + pr,
    action_name: 'Integration Tests', workflows: [{ ...base.workflows[0], name: 'Integration Tests' }],
    pr_url: 'https://github.com/triton-lang/triton-ascend/pull/' + pr,
  }));
  await page.route('**/data/triton.json*', route => route.fulfill({ json: { ...fixture, batches } }));
  await page.goto('./#projects/triton/engineering');
  await page.locator('[data-role="chart"] .mark-hit').last().click();
  const dialog = page.getByRole('dialog', { name: '记录详情' });
  const overlap = dialog.locator('[data-role="tritonHistoryOverlap"]');
  const next = overlap.locator('[data-history-id][aria-pressed=false]');
  const id = await next.getAttribute('data-history-id');
  await next.click();
  await expect(overlap.locator('[data-history-id="' + id + '"]')).toBeFocused();
  await expect(dialog.getByLabel('PR 提交历史').locator('[data-history-id]')).toHaveAttribute('data-history-id', id);
  await expect(overlap.locator('[data-history-id]')).toHaveCount(2);
});

test('an open Triton detail keeps history from its original snapshot through refresh', async ({ page }) => {
  const base = fixture.batches[0];
  const first = { ...base, id: 'refresh-first' };
  const previousRun = {
    ...base,
    id: 'refresh-previous',
    action_url: 'https://github.com/triton-lang/triton-ascend/actions/runs/2222',
    start_at: '2026-10-07T02:00:00Z',
  };
  let refreshed = false;
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route('**/data/triton.json*', async route => {
    if (refreshed) {
      await pending;
      await route.fulfill({ json: { ...fixture, collected_at: '2026-10-09T01:00:00Z', batches: [first] } });
    } else {
      await route.fulfill({ json: { ...fixture, batches: [first, previousRun] } });
    }
  });

  await page.goto('./#projects/triton/engineering');
  const record = page.locator('[data-batch-id="refresh-first"] .row-toggle');
  await expect(record).toBeVisible();
  refreshed = true;
  await page.locator('#reload').click();
  await record.click();
  const dialog = page.getByRole('dialog', { name: '记录详情' });
  const evidence = dialog.locator('[data-role="evidence"]');
  const originalCollection = await evidence.innerText();
  release();
  await expect(page.locator('#refreshStatus')).toHaveText('快照已刷新');

  const historyRun = dialog.getByLabel('PR 提交历史').locator('[data-history-id="refresh-previous"]');
  await historyRun.click();
  await expect(historyRun).toHaveAttribute('aria-pressed', 'true');
  await expect(dialog.locator('.detail-footer a')).toHaveAttribute('href', previousRun.action_url);
  await expect(evidence).toHaveText(originalCollection);
  await page.keyboard.press('Escape');
  await record.click();
  await expect(dialog.getByLabel('PR 提交历史').locator('[data-history-id]')).toHaveCount(1);
  await expect(evidence).not.toHaveText(originalCollection);
});
