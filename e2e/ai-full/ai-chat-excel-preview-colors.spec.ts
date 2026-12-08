/**
 * 会话 Excel 预览文字颜色（2026-12-03 修复）。
 *
 * 缺陷背景：AI 会话里 xlsx 预览走 @vue-office/excel（exceljs + x-spreadsheet
 * 画布），每格只能一种字体色——富文本 runs（单元格内部分文字着色）全部渲染成
 * 黑色；主题色用硬编码色表、不读工作簿 theme1.xml，主题色模板错色。
 *
 * 真实链路：exceljs 现场造一份带「富文本多色 + 主题色 + 深底白字 + 百分比 +
 * 合并单元格」的 xlsx 放进会话工作区 → 页面点预览 → 断言 HTML 渲染器的
 * computed color（富文本逐段、主题色按工作簿主题解析）。0-LLM。
 */
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { test, expect } from '@playwright/test'
import ExcelJS from 'exceljs'
import { openChatSession, screenshot } from './helpers'
import { seedPlainSession, cleanupSessionsByPrefix } from './db-helpers'

test.setTimeout(240_000)

const WORKSPACE = path.join(os.tmpdir(), `aitest-xlsx-${Date.now()}`)

async function writeFixture(): Promise<void> {
  fs.mkdirSync(path.join(WORKSPACE, 'outputs'), { recursive: true })
  const wb = new ExcelJS.Workbook()
  const ws = wb.addWorksheet('颜色')
  ws.getCell('A1').value = '整格红字'
  ws.getCell('A1').font = { color: { argb: 'FFFF0000' }, size: 14 }
  ws.getCell('B1').value = '主题 accent1'
  // 主题色：exceljs 写出的 theme1.xml 里 accent1=#4F81BD（旧渲染器硬编码
  // 现代主题 #4472C4，会显示成另一个蓝）
  ws.getCell('B1').font = { color: { theme: 4 }, size: 14 }
  ws.getCell('A2').value = {
    richText: [
      { text: '红色', font: { color: { argb: 'FFFF0000' }, size: 14 } },
      { text: '蓝色', font: { color: { argb: 'FF0070C0' }, size: 14 } },
      { text: '绿色', font: { color: { argb: 'FF00B050' }, size: 14 } },
    ],
  }
  ws.getCell('A3').value = '深底白字'
  ws.getCell('A3').font = { color: { argb: 'FFFFFFFF' }, bold: true, size: 14 }
  ws.getCell('A3').fill = { type: 'pattern', pattern: 'solid', fgColor: { argb: 'FF1F4E79' } }
  ws.getCell('A4').value = 0.256
  ws.getCell('A4').numFmt = '0.00%'
  ws.mergeCells('A5:B5')
  ws.getCell('A5').value = '合并单元格'
  const buf = await wb.xlsx.writeBuffer()
  fs.writeFileSync(path.join(WORKSPACE, 'outputs', '文字颜色.xlsx'), Buffer.from(buf as ArrayBuffer))
}

let sid: string

test.describe.serial('会话 Excel 预览文字颜色', () => {
  test.beforeAll(async () => {
    await writeFixture()
    sid = await seedPlainSession({
      key: 'xlsx-color',
      status: 'active',
      workspacePath: WORKSPACE,
      messages: [{ role: 'user', text: '生成一个带文字颜色的 excel' }],
    })
  })

  test.afterAll(() => {
    cleanupSessionsByPrefix()
    fs.rmSync(WORKSPACE, { recursive: true, force: true })
  })

  test('富文本逐段上色 + 主题色按工作簿解析 + 数字格式/合并', async ({ page }) => {
    await openChatSession(page, sid)
    const row = page.locator('.output-file').first()
    await expect(row, '产出文件出现').toBeVisible({ timeout: 90_000 })
    await row.locator('button', { hasText: '预览' }).click()

    const firstCell = page.locator('.file-preview-dialog .xlsx-preview__cell').first()
    await expect(firstCell, '保真渲染器接管 xlsx 预览').toBeVisible({ timeout: 90_000 })

    // 1) 富文本 runs：一个单元格内三段不同颜色（旧渲染器全黑）
    const runs = page.locator('.file-preview-dialog .xlsx-preview__run')
    await expect(runs).toHaveCount(3)
    await expect(runs.nth(0)).toHaveCSS('color', 'rgb(255, 0, 0)')
    await expect(runs.nth(1)).toHaveCSS('color', 'rgb(0, 112, 192)')
    await expect(runs.nth(2)).toHaveCSS('color', 'rgb(0, 176, 80)')

    // 2) 整格字体色 + 主题色（按工作簿 theme1.xml：accent1 = #4F81BD）
    await expect(page.locator('.xlsx-preview__cell', { hasText: '整格红字' }).first())
      .toHaveCSS('color', 'rgb(255, 0, 0)')
    await expect(page.locator('.xlsx-preview__cell', { hasText: '主题 accent1' }).first())
      .toHaveCSS('color', 'rgb(79, 129, 189)')

    // 3) 深底白字（填充 + 字体色同时生效）
    const white = page.locator('.xlsx-preview__cell', { hasText: '深底白字' }).first()
    await expect(white).toHaveCSS('color', 'rgb(255, 255, 255)')
    await expect(white).toHaveCSS('background-color', 'rgb(31, 78, 121)')

    // 4) numFmt 百分比 + 合并单元格
    await expect(page.locator('.xlsx-preview__cell', { hasText: '25.60%' })).toHaveCount(1)
    await expect(page.locator('.xlsx-preview__cell', { hasText: '合并单元格' }).first())
      .toHaveAttribute('colspan', '2')

    await screenshot(page, 'xlsx-preview-colors')
  })
})
