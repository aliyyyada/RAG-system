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

test('Подготовка пакета открывается после перезагрузки и требует явного запуска', async ({page})=>{
  let starts=0
  await page.route('**/api/**',async route=>{
    const path=new URL(route.request().url()).pathname
    if(path.endsWith('/prepare')){
      starts++
      expect(route.request().postData()).toContain('"action":"start"')
      return route.fulfill({json:{version:2}})
    }
    const draft={version:1,grounds:['6.6.2(39)'],sole:true,basis:'6.6.2(39)',errors:[],selected:'1234567890',suppliers:{'1234567890':'Тест'},roles:{note:'Записка'},docs:[{file:5,id:'5:0',role:'note',auto:'note',page:1,last:1,start:0,end:90,inns:[],amounts:[{kind:'note',value:'123.00',vat:'с НДС'}]}],matrix:{items:{},comparisons:[],base:[],links:{},fixes:{}}}
    return route.fulfill({json:{id:21,package_id:71261,status:starts?'queued':'preparing',created_at:'2026-01-01T10:00:00Z',progress:{stage:'preparing'},files:[{id:5,name:'abc.pdf',origin:'arm',parse_status:'done',data:{}}],params:{draft},results:[],counts:{}}})
  })
  await page.goto('/epoz/integration/open?run=21')
  await expect(page.getByText(/123.00 ₽/)).toBeVisible()
  await page.reload()
  const button=page.getByRole('button',{name:'Запустить проверку'})
  await expect(button).toBeDisabled()
  await expect(page.getByRole('button',{name:'Удалить',exact:true})).toHaveCount(0)
  expect(starts).toBe(0)
  await page.getByLabel('Подтверждаю поставщика').check()
  await button.click()
  await expect.poll(()=>starts).toBe(1)
})
