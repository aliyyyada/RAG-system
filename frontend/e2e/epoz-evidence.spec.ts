import { expect, test } from '@playwright/test'
import { loginAs } from './helpers'

test('ЕПоЗ переключает документы с выделенными фрагментами и выгружает Excel', async ({ page }) => {
  await page.route('**/api/auth/me', async route => {
    const response = await route.fetch()
    const user = await response.json()
    await route.fulfill({ response, json: { ...user, permissions: [...(user.permissions ?? []), 'skill.epoz_check.use'] } })
  })
  const names = ['Договор.docx', 'Коммерческое предложение.pdf']
  const files = names.map((name, i) => ({
    id: i + 1, name, role_label: i ? 'КП' : 'Договор', parse_status: 'done',
    pages: 1, ocr_pages: 0, data: {},
  }))
  const quotes = names.map((file, i) => ({ file, file_id: i + 1, page: 1, text: `Количество: ${i + 1} шт.` }))
  await page.route('**/api/checks/config', route => route.fulfill({
    json: { ready: true, roles: [], criteria: [], customer_group: 'I', limits: { max_files: 10, max_file_mb: 20 } },
  }))
  await page.route('**/api/checks/current', route => route.fulfill({
    json: { run: {
      id: 21, status: 'done', created_at: '2026-11-23T12:00:00Z', params: { customer_group: 'I', procurement_type: 'sole_supplier', winner_name: 'ООО Тест' },
      progress: {}, epoz: { edition_id: 1 }, files,
      counts: { ok: 1, fail: 1, warn: 0, manual: 0 },
      results: [{ code: '7.4', block: 7, block_title: 'Сверка', title: 'Количество', status: 'fail',
        summary: 'Разные количества', description: 'Количество должно совпадать',
        items: [], quotes, epoz: [], values: {},
      }, { code: '7.5', block: 7, block_title: 'Сверка', title: 'Полнота', status: 'ok',
        summary: 'Документы в наличии', description: 'Проверить наличие документов',
        items: [], quotes: [], epoz: [], values: {},
      }, ...['warn', 'manual', 'clarify'].map((status,i) => ({
        code: '4.'+(7-i), block: 4, block_title: 'Проверка', title: 'Источники', status,
        description: 'Проверка документа', summary: 'Нет данных',
        items: Array.from({length: 35}, (_,k) => ({label: 'Счёт · строка '+(k+1),status,note:'Нет цены'})),
        quotes: [], values: {}, epoz:[{part_title:'Положение',label:'19.2',text:'Большая нормативная цитата'}],
      }))],
    } },
  }))
  for (const [i, quote] of quotes.entries()) {
    await page.route(`**/api/checks/21/files/${i + 1}/text`, route => route.fulfill({
      json: { text: `--- стр. 1 ---\nНачало документа\n${quote.text.replace(' ', '\n')}\nКонец документа` },
    }))
  }
  await page.route('**/api/checks/21/report.xlsx', route => route.fulfill({
    contentType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', body: 'mock',
  }))
  await loginAs(page, 'T-0004')
  await page.goto('/epoz-check')
  await page.getByTestId('check-open').click()
  await expect(page.getByTestId('check-result')).toContainText('Единственный поставщик')
  await expect(page.getByTestId('check-result')).toContainText('ООО Тест')
  await expect(page.getByTestId('crit-7.5')).toBeVisible()
  const panel = page.getByTestId('check-result')
  await expect(panel.getByRole('button', {name: /Все ·|Требует внимания|Нужна ручная|Запросить уточнение/})).toHaveCount(0)
  await panel.getByRole('button',{name:'3 Недостаточно данных'}).click()
  await expect(page.getByTestId('crit-7.5')).toHaveCount(0)
  const rule = page.getByTestId('crit-4.7')
  await rule.getByRole('button').click()
  await rule.getByText('Детали проверки').click()
  await expect(rule.getByText(/Строк — 35/)).toBeVisible()
  await expect(rule).not.toContainText('Большая нормативная цитата')
  await rule.getByText(/Строк — 35/).click()
  await expect(rule.getByText('Счёт · строка 35',{exact:true})).toBeVisible()
  const filter = page.getByRole('button', { name: '1 Не соответствует', exact: true })
  await filter.click()
  await expect(filter).toHaveAttribute('aria-pressed','true')
  await expect(page.getByTestId('crit-7.5')).toHaveCount(0)
  await filter.click()
  await expect(page.getByTestId('crit-7.5')).toBeVisible()
  await page.getByRole('button', { name: '1 Соответствует', exact: true }).click()
  await expect(page.getByTestId('crit-7.4')).toHaveCount(0)
  await filter.click()
  await expect(page.getByTestId('crit-7.5')).toHaveCount(0)
  await page.getByTestId('crit-7.4').getByRole('button', { name: /7\.4/ }).click()
  const evidence = page.getByRole('complementary', { name: 'Документы по пункту отчёта' })
  for (const quote of quotes) {
    await evidence.getByLabel('Выбор документа').selectOption({ label: quote.file })
    const panel = evidence.getByRole('article').filter({ hasText: quote.file })
    await expect(panel.locator('pre mark')).toHaveText(quote.text)
    await expect(panel.locator('pre')).toContainText('Начало документа')
  }
  const downloadPromise = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Скачать Excel' }).click()
  expect((await downloadPromise).suggestedFilename()).toBe('epoz-21.xlsx')
})
