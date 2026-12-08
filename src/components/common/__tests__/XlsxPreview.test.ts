/**
 * XlsxPreview 保真渲染器（2026-12-03 文字颜色修复）。
 *
 * 用 exceljs 现场构造 workbook（写盘再读回，走真实 xlsx 编解码），替身 fetch
 * 供组件加载；验证：
 * - 富文本 runs 逐段上色（旧 @vue-office/excel 会全黑）；
 * - 主题色按工作簿 theme1.xml 解析（exceljs 默认写 classic Office 主题，
 *   accent1=#4F81BD，而不是硬编码的 #4472C4）；
 * - 合并单元格 colspan、numFmt 百分比、多 sheet 切换、加载失败上报。
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ExcelJS from 'exceljs'
import XlsxPreview from '../XlsxPreview.vue'

async function makeXlsx(): Promise<ArrayBuffer> {
  const wb = new ExcelJS.Workbook()
  const ws = wb.addWorksheet('报表')
  ws.getCell('A1').value = '红字'
  ws.getCell('A1').font = { color: { argb: 'FFFF0000' }, size: 14 }
  ws.getCell('B1').value = '主题色'
  ws.getCell('B1').font = { color: { theme: 4 } }
  ws.getCell('A2').value = {
    richText: [
      { text: '红色', font: { color: { argb: 'FFFF0000' } } },
      { text: '绿色', font: { color: { argb: 'FF00B050' } } },
    ],
  }
  ws.mergeCells('A3:B3')
  ws.getCell('A3').value = '合并单元格'
  ws.getCell('A3').font = { color: { argb: 'FF0000FF' } }
  ws.getCell('A4').value = 0.256
  ws.getCell('A4').numFmt = '0.00%'
  const ws2 = wb.addWorksheet('第二页')
  ws2.getCell('A1').value = 'sheet-2'
  return (await wb.xlsx.writeBuffer()) as ArrayBuffer
}

function stubFetch(buffer: ArrayBuffer | null, status = 200) {
  const mock = vi.fn(async () => ({
    ok: status >= 200 && status < 300,
    status,
    arrayBuffer: async () => buffer,
  }))
  vi.stubGlobal('fetch', mock)
  return mock
}

async function mountLoaded() {
  const buf = await makeXlsx()
  stubFetch(buf)
  const wrapper = mount(XlsxPreview, { props: { src: '/api/file.xlsx' } })
  await vi.waitFor(() => {
    expect(wrapper.findAll('.xlsx-preview__cell').length).toBeGreaterThan(0)
  })
  await flushPromises()
  expect(wrapper.emitted('error')).toBeFalsy()
  return wrapper
}

afterEach(() => { vi.unstubAllGlobals() })

describe('XlsxPreview', () => {
  it('富文本 runs 逐段上色（不再整格全黑）', async () => {
    const wrapper = await mountLoaded()
    const runs = wrapper.findAll('.xlsx-preview__run')
    expect(runs).toHaveLength(2)
    expect(runs[0].text()).toBe('红色')
    expect(runs[0].attributes('style')).toContain('rgb(255, 0, 0)')
    expect(runs[1].text()).toBe('绿色')
    expect(runs[1].attributes('style')).toContain('rgb(0, 176, 80)')
  })

  it('整格字体色与主题色（读工作簿 theme，不用硬编码色表）', async () => {
    const wrapper = await mountLoaded()
    const cells = wrapper.findAll('.xlsx-preview__cell')
    const red = cells.find((c) => c.text() === '红字')!
    expect(red.attributes('style')).toContain('rgb(255, 0, 0)')
    const themed = cells.find((c) => c.text() === '主题色')!
    // exceljs 写出的默认主题 accent1 = #4F81BD
    expect(themed.attributes('style')).toContain('rgb(79, 129, 189)')
  })

  it('合并单元格 colspan + numFmt 百分比', async () => {
    const wrapper = await mountLoaded()
    const merged = wrapper.findAll('.xlsx-preview__cell').find((c) => c.text() === '合并单元格')!
    expect(merged.attributes('colspan')).toBe('2')
    const pct = wrapper.findAll('.xlsx-preview__cell').find((c) => c.text() === '25.60%')
    expect(pct, '百分比按 numFmt 渲染').toBeTruthy()
  })

  it('多 sheet 切换', async () => {
    const wrapper = await mountLoaded()
    const tabs = wrapper.findAll('.xlsx-preview__tab')
    expect(tabs.map((t) => t.text())).toEqual(['报表', '第二页'])
    await tabs[1].trigger('click')
    await flushPromises()
    expect(wrapper.find('.xlsx-preview__table').text()).toContain('sheet-2')
  })

  it('加载失败 → emit error（弹窗降级为下载）', async () => {
    stubFetch(null, 500)
    const wrapper = mount(XlsxPreview, { props: { src: '/api/missing.xlsx' } })
    await vi.waitFor(() => {
      expect(wrapper.emitted('error')).toBeTruthy()
    })
  })
})
