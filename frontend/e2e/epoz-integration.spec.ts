import { expect, test } from '@playwright/test'

test('АРМ обменивает ссылку один раз и восстанавливает проверку без входа', async ({ page }) => {
  const calls: string[] = []
  await page.route('**/api/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    calls.push(path)
    if (path === '/api/checks/integration/exchange') {
      expect(req.postDataJSON()).toEqual({ ticket: 'once' })
      return route.fulfill({ json: { run_id: 21 } })
    }
    if (path === '/api/checks/integration/runs/21') {
      return route.fulfill({ json: {
        id: 21, package_id: 71261, status: 'running', created_at: '2026-01-01T10:00:00Z',
        progress: { stage: 'classifying', done: 0 }, files: [], params: {}, results: [], counts: {},
      } })
    }
    return route.fulfill({ status: 403 })
  })
  await page.goto('/epoz/integration/open#ticket=once')
  await expect(page.getByTestId('check-stage')).toContainText('Определение ролей')
  await expect(page).toHaveURL(/open\?run=21$/)
  await page.reload()
  await expect(page.getByTestId('check-stage')).toBeVisible()
  await expect(page.getByText(/Пакет № 71261/)).toBeVisible()
  await expect(page.locator('input[type=file]')).toHaveCount(0)
  expect(calls).toEqual(['/api/checks/integration/exchange', ...Array(2).fill('/api/checks/integration/runs/21')])
})
