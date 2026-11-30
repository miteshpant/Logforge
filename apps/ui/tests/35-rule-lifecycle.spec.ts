import { test, expect } from '@playwright/test'
import { loginViaUi, watchForProblems } from './support/session'

/**
 * Detection lifecycle (enterprise plan 3.2) on the rules page: staging a
 * rule needs an owner and a backtest (the page shows the gate's answer),
 * a staged rule is marked in the list and counted in the summary, its
 * history lists each step, and enabling it puts it back to alerting.
 */
test('stage a rule after a backtest, then enable it', async ({ page }) => {
  test.setTimeout(180_000)
  const problems = watchForProblems(page)
  await loginViaUi(page)
  await page.goto('/security/rules', { waitUntil: 'load' })
  const row = page.locator('tr', { has: page.getByTestId('rule-lifecycle') }).first()
  await expect(row).toBeVisible()
  const title = (await row.locator('td').nth(1).locator('p').first().innerText()).split('\n')[0].trim()

  await row.getByTestId('rule-lifecycle').click()
  const panel = page.getByTestId('lifecycle-panel')
  await expect(panel.getByTestId('lifecycle-stage')).toHaveText('enabled')

  // The gate's answer is shown: an owner first.
  await panel.getByTestId('lifecycle-owner').fill('')
  await panel.getByTestId('lifecycle-move-staged').click()
  await expect(panel.getByTestId('lifecycle-error')).toContainText('needs an owner')

  // A backtest is the evidence staging needs.
  await panel.getByTestId('lifecycle-owner').fill('dana')
  await panel.getByTestId('lifecycle-review').fill('2027-03-01')
  await panel.getByTestId('lifecycle-backtest').click()
  // A backtest replays the tenant's last 7 days: up to a minute on a busy stack.
  await expect(panel.getByTestId('lifecycle-message')).toContainText(/Backtest over the last 7 days: \d+ alerts? on/, { timeout: 90_000 })
  await panel.getByTestId('lifecycle-note').fill('watch a week before paging')
  await panel.getByTestId('lifecycle-move-staged').click()
  await expect(panel.getByTestId('lifecycle-message')).toContainText('Moved from enabled to staged (backtest:')
  await expect(panel.getByTestId('lifecycle-stage')).toHaveText('staged')
  const history = panel.getByTestId('lifecycle-history-entry')
  await expect(history.first()).toContainText('moved to staged')
  await expect(history.first()).toContainText('watch a week before paging')
  await expect(panel.getByTestId('lifecycle-history')).toContainText('backtest:')

  // Marked in the list and counted.
  await panel.getByRole('button', { name: 'Close' }).click()
  const staged = page.locator('tr', { hasText: title }).first()
  await expect(staged.getByTestId('rule-stage')).toHaveText('staged')
  await expect(page.getByTestId('lifecycle-count-staged')).not.toHaveText(/^0 /)

  // Enabled again: alerting, unmarked.
  await staged.getByTestId('rule-lifecycle').click()
  await expect(panel.getByTestId('lifecycle-stage')).toHaveText('staged')
  await expect(panel.getByTestId('lifecycle-owner')).toHaveValue('dana')
  await panel.getByTestId('lifecycle-move-enabled').click()
  await expect(panel.getByTestId('lifecycle-stage')).toHaveText('enabled')
  await panel.getByRole('button', { name: 'Close' }).click()
  await expect(page.locator('tr', { hasText: title }).first().getByTestId('rule-stage')).toHaveCount(0)

  // The one refused request is the gate's 422 above.
  expect(problems.failedApiCalls.filter(c => !c.startsWith('422 POST /v1/security/rules/'))).toEqual([])
  expect(problems.pageErrors).toEqual([])
})
