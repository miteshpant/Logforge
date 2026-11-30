import { test, expect } from '@playwright/test'
import { loginViaUi } from './support/session'

/**
 * Cancelling a running query (enterprise plan 1.2). The browser sends its own
 * query id with the query and Cancel asks the real API to kill it. The query
 * is held here, so it is still running when Cancel is clicked; that ClickHouse
 * really stops a query by its id is tested in tests/test_query_isolation_live.py.
 */
test('cancel a running LogforgeQL query', async ({ page }) => {
  test.setTimeout(90_000)
  await loginViaUi(page)
  await page.goto('/observability/logs', { waitUntil: 'load' })
  await page.getByRole('button', { name: 'LogQL', exact: true }).click()

  let sentId = ''
  let release: () => void = () => {}
  const released = new Promise<void>(resolve => { release = resolve })
  await page.route('**/v1/query/logql', async route => {
    sentId = route.request().postDataJSON().query_id
    await released
    await route.fulfill({ status: 409, contentType: 'application/json',
      body: JSON.stringify({ detail: 'The query was cancelled.' }) })
  })

  await page.getByPlaceholder(/^LogforgeQL/).fill('error | stats count() by service')
  await page.getByRole('button', { name: 'Run', exact: true }).click()
  await expect(page.getByTestId('logql-cancel')).toBeVisible()
  expect(sentId).toMatch(/^[0-9a-f-]{36}$/)

  const [cancel] = await Promise.all([
    page.waitForResponse(r => r.url().includes('/v1/query/running/') && r.request().method() === 'DELETE'),
    page.getByTestId('logql-cancel').click(),
  ])
  expect(cancel.status()).toBe(200)
  expect(cancel.url()).toContain(sentId)
  const body = await cancel.json()
  expect(body.cancelled).toBe(true)
  expect(body.query_id).toBe(`lf-${body.query_id.slice(3, 39)}-${sentId.replace(/-/g, '')}`)

  release()
  await expect(page.getByText('The query was cancelled.')).toBeVisible()
  await expect(page.getByTestId('logql-cancel')).toHaveCount(0)
})
