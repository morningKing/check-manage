/**
 * 族A 扩展：Excel 视图格式（着色）跨设备/跨会话持久化 —— L3 真实链路。
 *
 * 验证链路：
 *  真实工具栏点「单元格颜色」→ 格式事件防抖 → 提取格式叠加层
 *  → PUT /excel-view-states/<pageId> 落库（不含数据值）
 *  → 清 sessionStorage + reload（模拟另一台设备）→ GET 恢复
 *  → workbook 按新数据重建后叠加格式（data-format-applied 标记）
 *  → 新增数据行（行数变化）后再次 reload 仍恢复（格式不依赖数据 hash）。
 *
 * 像素锚点沿用 data-crud.spec.ts 的实测布局：工具栏 ~40px + 列字母行 ~21px
 * + 行头 ~46px + 序号#列 60px；名称列第 2 行中心 = 容器原点 + (179, 90)。
 */
import { test, expect } from '@playwright/test'
import {
  api, createDataPage, createRecord, deleteDataPage, gotoWithAuth, screenshot,
} from './helpers'

test.setTimeout(120_000)

let h: Awaited<ReturnType<typeof createDataPage>>

test.beforeAll(async ({ request }) => {
  h = await createDataPage(request, 'F', 'fmt')
  // createdAt 给早值：Excel 视图按 created_at 升序，第一条固定落在第 2 行
  await createRecord(request, h.collection,
    { name: '格式甲', qty: 1, createdAt: '2020-01-01T00:00:00.000Z' })
  await createRecord(request, h.collection,
    { name: '格式乙', qty: 2, createdAt: '2020-01-02T00:00:00.000Z' })
})

test.afterAll(async ({ request }) => {
  if (h) await deleteDataPage(request, h)
})

async function openExcelView(page: import('@playwright/test').Page) {
  await page.locator('.view-toggle .el-radio-button:has(input[value="excel"])').click()
  await expect(page.locator('.univer-container')).toBeVisible()
  await page.waitForTimeout(3_000) // Univer 渲染稳定
}

test('Excel 着色落库并在清本地缓存后跨会话恢复', async ({ page, request }) => {
  await gotoWithAuth(page, h.path)
  await openExcelView(page)
  await screenshot(page, 'excel-format-before')

  // 选中名称列第 2 行（首行表头、首列序号），点工具栏「单元格颜色」
  const box = await page.locator('.univer-container').boundingBox()
  expect(box, 'Univer 容器应有尺寸').not.toBeNull()
  await page.mouse.click(box!.x + 179, box!.y + 90)
  await page.waitForTimeout(400)
  await page.locator('[data-u-command="sheet.command.set-background-color"]:visible').click()

  // 防抖 1s 后 PUT 落库：轮询服务端，直到目标单元格出现样式引用
  await expect.poll(async () => {
    const got = await api(request, 'GET', `/excel-view-states/${h.pageId}`)
    const state = got.json?.state
    return Object.keys(state?.cells?.['1'] || {}).length
  }, { timeout: 10_000, message: '着色格式应落到 /excel-view-states' }).toBeGreaterThan(0)

  const saved = await api(request, 'GET', `/excel-view-states/${h.pageId}`)
  expect(saved.status).toBe(200)
  const state = saved.json.state
  expect(state.version).toBe(1)
  const styleId = state.cells['1']['1']
  expect(styleId, '名称列第 2 行应有样式引用').toBeTruthy()
  expect(state.styles[styleId]?.bg?.rgb, '样式应含背景色').toBeTruthy()
  expect(state.styles[styleId].bg.rgb, '背景色应不同于表头默认灰').not.toBe('#F5F5F5')
  // 数据值不落库（只存格式）
  expect(state.cells['1']['1'].v).toBeUndefined()

  // 模拟另一台设备/另一个浏览器：新文档一启动就清空 sessionStorage
  // （beforeunload 会回写本地缓存，必须在导航后的文档里清，否则测到的
  //  仍是本地缓存而不是服务端恢复）
  await page.addInitScript(() => {
    sessionStorage.clear()
  })
  const restored = page.waitForResponse(
    (r) => r.url().includes(`/api/excel-view-states/${h.pageId}`)
      && r.request().method() === 'GET'
  )
  await page.reload()
  await openExcelView(page)
  const resp = await restored
  expect(resp.status()).toBe(200)
  const body = await resp.json()
  expect(body.state?.cells?.['1']?.['1'], '恢复应来自服务端状态').toBeTruthy()

  // 叠加成功的可复核标记：样式单元格数（表头 + 着色单元格）
  await expect(page.locator('.excel-view'))
    .toHaveAttribute('data-format-applied', /[1-9]\d*/)
  await screenshot(page, 'excel-format-restored')
})

test('数据行变化后格式仍恢复（不依赖数据 hash）', async ({ page, request }) => {
  // 追加一条记录 → 行数变化，旧实现会因 dataHash 不一致而重建丢样式
  await createRecord(request, h.collection, { name: '格式丙', qty: 3 })

  await gotoWithAuth(page, h.path)
  const restored = page.waitForResponse(
    (r) => r.url().includes(`/api/excel-view-states/${h.pageId}`)
      && r.request().method() === 'GET'
  )
  await openExcelView(page)
  const resp = await restored
  const body = await resp.json()
  expect(body.state?.cells?.['1']?.['1'], '服务端仍应有格式状态').toBeTruthy()
  await expect(page.locator('.excel-view'))
    .toHaveAttribute('data-format-applied', /[1-9]\d*/)
  await screenshot(page, 'excel-format-after-data-change')
})
