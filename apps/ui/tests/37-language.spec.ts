import { test, expect } from '@playwright/test'
import { loginViaUi } from './support/session'

/**
 * Localisation (enterprise plan Phase 6; docs/localisation.md): the language picker switches the
 * shell (navigation, header, sign-in page) and sets <html lang>; the choice is kept on reload.
 */
test('the shell follows the chosen language and keeps it', async ({ page }) => {
  await loginViaUi(page)
  await page.goto('/security/cases', { waitUntil: 'load' })
  await page.getByTestId('language-select').selectOption('de')
  await expect(page.locator('html')).toHaveAttribute('lang', 'de')
  await expect(page.getByRole('heading', { name: 'Fälle' })).toBeVisible()
  await expect(page.getByText('Erkennungsregeln')).toBeVisible()
  await page.reload({ waitUntil: 'load' })
  await expect(page.getByText('Erkennungsregeln')).toBeVisible()
  await page.getByTestId('language-select').selectOption('en')
  await expect(page.getByText('Detection Rules')).toBeVisible()
  await expect(page.locator('html')).toHaveAttribute('lang', 'en')
})

test('the sign-in page uses the browser language', async ({ browser }) => {
  const context = await browser.newContext({ locale: 'fr-FR' })
  const page = await context.newPage()
  await page.goto('/login', { waitUntil: 'load' })
  await expect(page.getByText('Bon retour')).toBeVisible()
  await expect(page.locator('html')).toHaveAttribute('lang', 'fr')
  await context.close()
})
