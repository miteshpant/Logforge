import { test, expect, Page } from '@playwright/test'
import AxeBuilder from '@axe-core/playwright'
import { loginViaUi } from './support/session'

/**
 * WCAG 2.1 AA checks (enterprise plan Phase 6, usability; docs/accessibility.md): axe-core's
 * WCAG 2.0 / 2.1 A and AA rules on the sign-in page and the main pages. A serious or critical
 * violation fails the spec. Automated checks find roughly a third of WCAG issues; keyboard and
 * screen-reader review is still manual (the doc lists what was reviewed).
 */
const TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']
const PAGES = [
  '/centrum',
  '/observability/logs',
  '/security/cases',
  '/security/rules',
  '/security/threat-intel',
  '/security/entities',
  '/dashboards',
  '/alerts/rules',
  '/settings/roles',
  '/account',
]

async function violations(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(TAGS).analyze()
  return results.violations
    .filter((v) => v.impact === 'serious' || v.impact === 'critical')
    .map((v) => `${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} element(s), e.g. ${v.nodes[0]?.target.join(' ')}`)
}

test('the sign-in page has no serious WCAG 2.1 AA violations', async ({ page }) => {
  await page.goto('/login', { waitUntil: 'load' })
  await page.waitForSelector('[data-testid="email-input"]')
  expect(await violations(page)).toEqual([])
})

test.describe('signed-in pages', () => {
  test.beforeEach(async ({ page }) => {
    await loginViaUi(page)
  })

  for (const path of PAGES) {
    test(`${path} has no serious WCAG 2.1 AA violations`, async ({ page }) => {
      await page.goto(path, { waitUntil: 'load' })
      await page.waitForTimeout(1500) // pages keep streams open: settle instead of waiting for idle
      expect(await violations(page)).toEqual([])
    })
  }
})
