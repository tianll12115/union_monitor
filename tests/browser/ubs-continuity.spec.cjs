const { test, expect } = require('./error-guard');

const repoRoute = './#projects/ubs/records?repository=ubs-engine';

test('UBS list changes keep analysis charts and sort options mounted', async ({ page }) => {
  await page.goto(repoRoute);
  await expect(page.locator('#prRows tr[data-pr]')).toHaveCount(15);

  const trend = await page.locator('#trend svg').elementHandle();
  const taskBar = await page.locator('#taskChart .task-bar').first().elementHandle();
  const sortOption = await page.locator('#sort option').first().elementHandle();
  const search = page.locator('#query');

  await search.fill('31');
  await expect(page.locator('#prRows tr[data-pr]')).toHaveCount(1);
  await expect(search).toBeFocused();
  expect(await trend.evaluate(node => node.isConnected)).toBe(true);
  expect(await taskBar.evaluate(node => node.isConnected)).toBe(true);
  expect(await sortOption.evaluate(node => node.isConnected)).toBe(true);

  await page.locator('#reset').click();
  await page.locator('#next').click();
  await expect(page.locator('#pageInfo')).toHaveText(/^2 \/ /);
  expect(await trend.evaluate(node => node.isConnected)).toBe(true);
  expect(await taskBar.evaluate(node => node.isConnected)).toBe(true);
  expect(await sortOption.evaluate(node => node.isConnected)).toBe(true);
});

test('UBS chart metrics update only the task chart and retain the current list page', async ({ page }) => {
  await page.goto(repoRoute);
  await page.locator('#next').click();
  await expect(page.locator('#pageInfo')).toHaveText(/^2 \/ /);

  const url = page.url();
  const row = await page.locator('#prRows tr[data-pr]').first().elementHandle();
  const trend = await page.locator('#trend svg').elementHandle();
  const taskBar = await page.locator('#taskChart .task-bar').first().elementHandle();
  const chartMetric = page.locator('#chartMetric');

  await chartMetric.focus();
  await chartMetric.selectOption('queue');
  expect(await taskBar.evaluate(node => node.isConnected)).toBe(false);
  expect(await row.evaluate(node => node.isConnected)).toBe(true);
  expect(await trend.evaluate(node => node.isConnected)).toBe(true);
  await expect(chartMetric).toBeFocused();
  await expect(page.locator('#pageInfo')).toHaveText(/^2 \/ /);
  expect(page.url()).toBe(url);
});

test('UBS repository selector keeps the previous repository in browser history', async ({ page }) => {
  const fixture = require('../fixtures/minimal/repositories.json');
  const index = {
    ...fixture,
    repositories: [...fixture.repositories, {
      name: 'ubs-comm',
      repository: 'openeuler/ubs-comm',
      status: 'pending',
    }],
  };
  await page.route('**/data/repositories.json*', route => route.fulfill({ json: index }));

  await page.goto('./#projects/ubs/overview');
  await page.getByRole('link', { name: 'ubs-engine →' }).click();
  const repositories = page.locator('#repositorySelect');
  await expect(repositories).toHaveValue('ubs-engine');
  await repositories.selectOption('ubs-comm');
  await expect(page).toHaveURL(/repository=ubs-comm/);
  await expect(repositories).toHaveValue('ubs-comm');

  await page.goBack();
  await expect(repositories).toHaveValue('ubs-engine');
  await expect(page.locator('#pageTitle')).toContainText('ubs-engine');
});

test('community navigation starts the new page at its heading after a long list', async ({ page }) => {
  await page.goto('./#projects/ubs/records?repository=ubs-engine');
  const lastRecord = page.locator('#prRows .pr-title').last();
  await lastRecord.focus();
  await expect.poll(() => page.evaluate(() => scrollY)).toBeGreaterThan(0);
  const triton = page.locator('#sideTasks [data-nav="triton"]');
  await triton.click();
  await expect(page.locator('#pageTitle')).toBeFocused();
  await expect(triton).toHaveAttribute('aria-current', 'page');
  await expect.poll(() => page.evaluate(() => scrollY)).toBe(0);
  await page.goBack();
  await expect(page.locator('#pageTitle')).toContainText('ubs-engine');
});
