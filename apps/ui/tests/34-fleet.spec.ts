import { test, expect } from '@playwright/test'
import { API, loginViaUi, watchForProblems } from './support/session'

/**
 * Settings → Fleet (enterprise plan 2.1): an admin creates an enrollment
 * token, a collector enrolls with it and heartbeats (as the supervisor does,
 * through the real API), the page shows it online and running the group's
 * configuration, a new configuration shows as pending until the collector's
 * next heartbeat, and revoking it makes its key stop working.
 */
test('enroll a collector, push a configuration, revoke it', async ({ page, request }) => {
  test.setTimeout(120_000)
  const problems = watchForProblems(page)
  const group = `pw-${Date.now().toString(36)}`
  const host = `pw-host-${Date.now().toString(36)}`
  await loginViaUi(page)
  await page.goto('/settings/fleet', { waitUntil: 'load' })
  await expect(page.getByRole('heading', { level: 1, name: 'Fleet' })).toBeVisible()

  await page.getByTestId('token-name').fill(`${group} hosts`)
  await page.getByTestId('token-group').fill(group)
  await page.getByTestId('token-create').click()
  const command = await page.getByTestId('install-command').textContent()
  const token = /LOGFORGE_ENROLLMENT_TOKEN=(lfenroll_\S+)/.exec(command || '')?.[1]
  expect(token).toBeTruthy()
  await expect(page.getByTestId('token-row').filter({ hasText: `${group} hosts` })).toBeVisible()

  // The collector's side, as packages/collector/logforge_collector.py does it.
  const enrolled = await request.post(`${API}/v1/fleet/agent/enroll`, {
    headers: { Authorization: `Bearer ${token}` }, data: { hostname: host, os: 'Linux 6.1', arch: 'x86_64', labels: { dc: 'fra' } } })
  expect(enrolled.status()).toBe(201)
  const { collector_key: key } = await enrolled.json()
  const beat = async (configHash: string) => (await request.post(`${API}/v1/fleet/agent/heartbeat`, {
    headers: { Authorization: `Bearer ${key}` },
    data: { agent_version: 'vector 0.43.1', supervisor_version: '1.0.0', config_hash: configHash } })).json()
  const first = await beat('')
  expect(first.config).toContain('${LOGFORGE_COLLECTOR_KEY}')
  await beat(first.config_hash)

  await page.reload({ waitUntil: 'load' })
  const row = page.getByTestId('collector-row').filter({ hasText: host })
  await expect(row.getByTestId('collector-health')).toHaveText('online')
  await expect(row.getByTestId('collector-config')).toHaveText('current')
  await expect(row.getByTestId('collector-agent-version')).toHaveText('vector 0.43.1')
  await expect(row).toContainText('dc=fra')

  // A new configuration for the group: pending until the next heartbeat.
  await page.getByTestId('config-group').selectOption(group)
  await expect(page.getByTestId('config-origin')).toContainText(`${group}: the built-in default`)
  const editor = page.getByTestId('config-editor')
  await editor.fill((await editor.inputValue()).replace('read_from = "end"', 'read_from = "beginning"'))
  await page.getByTestId('config-save').click()
  await expect(page.getByTestId('fleet-message')).toContainText('Saved revision 1')
  await expect(row.getByTestId('collector-config')).toHaveText('pending')
  const second = await beat(first.config_hash)
  expect(second.config).toContain('read_from = "beginning"')
  await beat(second.config_hash)
  await page.reload({ waitUntil: 'load' })
  await expect(page.getByTestId('collector-row').filter({ hasText: host }).getByTestId('collector-config')).toHaveText('current')

  // Revoke: the row goes and the key stops working.
  page.once('dialog', d => d.accept())
  await page.getByTestId('collector-row').filter({ hasText: host }).getByTestId('collector-revoke').click()
  await expect(page.getByTestId('fleet-message')).toContainText(`Revoked ${host}`)
  await expect(page.getByTestId('collector-row').filter({ hasText: host })).toHaveCount(0)
  let status = 200
  for (let i = 0; i < 40 && status !== 401; i++) {  // other API workers cache keys for up to 30 s
    status = (await request.post(`${API}/v1/fleet/agent/heartbeat`, { headers: { Authorization: `Bearer ${key}` }, data: {} })).status()
    if (status !== 401) await page.waitForTimeout(1000)
  }
  expect(status).toBe(401)
  expect(problems.failedApiCalls).toEqual([])
  expect(problems.pageErrors).toEqual([])
})
