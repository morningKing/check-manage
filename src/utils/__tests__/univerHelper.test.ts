/**
 * univerHelper — Excel 格式叠加层（extract / apply / count）单元测试。
 *
 * 关注契约：
 * - 提取只含格式（丢弃数据值），并裁剪孤儿样式；
 * - 叠加到新数据时数据值保留、格式按坐标覆盖；
 * - 列/行条目整条替换（能表达「宽高改回默认」）；
 * - 超出行列数的格式忽略；
 * - 筛选资源原样注入 resources。
 */
import { describe, it, expect } from 'vitest'
import type { IWorkbookData } from '@univerjs/core'
import type { FieldConfig, DynamicRecord } from '@/types'
import {
  buildWorkbookData,
  extractFormatState,
  applyFormatState,
  mergeFormatStates,
  countStyledCells,
} from '../univerHelper'

function makeField(overrides: Partial<FieldConfig> = {}): FieldConfig {
  return {
    id: 'f1',
    fieldName: 'name',
    label: '名称',
    controlType: 'text',
    order: 0,
    required: false,
    ...overrides,
  } as FieldConfig
}

const fields: FieldConfig[] = [
  makeField({ id: 'f1', fieldName: 'name', label: '名称', order: 1, controlType: 'text' }),
  makeField({ id: 'f2', fieldName: 'qty', label: '数量', order: 2, controlType: 'number' }),
]

function makeSnapshot() {
  const records: DynamicRecord[] = [
    { id: 'r1', name: 'A', qty: 1 },
    { id: 'r2', name: 'B', qty: 2 },
  ]
  const snapshot = buildWorkbookData(fields, records) as IWorkbookData
  const sheet = snapshot.sheets['sheet-1'] as any

  // 模拟用户操作后的 save() 快照
  snapshot.styles = {
    ...snapshot.styles,
    s1: { bg: { rgb: '#ff0000' }, bl: 1 },
    orphan: { it: 1 }, // 没有任何单元格引用 → 应被裁掉
  }
  sheet.cellData['1']['1'] = { v: 'A', s: 's1' }
  sheet.cellData['2']['2'] = { v: 2, s: 's1' }
  sheet.columnData['1'] = { w: 210 }
  sheet.columnData['2'] = {} // 用户把列宽改回默认（Univer 删掉 w，只留 key）
  sheet.rowData = { '2': { h: 42, hd: true } }
  sheet.freeze = { xSplit: 1, ySplit: 2, startRow: 2, startColumn: 1 }
  sheet.mergeData = [{ startRow: 1, startColumn: 1, endRow: 1, endColumn: 2 }]
  snapshot.resources = [{
    name: 'SHEET_FILTER_PLUGIN',
    data: '{"sheet-1":{"ref":{"startRow":0,"startColumn":0,"endRow":2,"endColumn":2}}}',
  }]
  return snapshot
}

describe('extractFormatState', () => {
  it('空快照返回 null', () => {
    expect(extractFormatState(null)).toBeNull()
    expect(extractFormatState({})).toBeNull()
    expect(extractFormatState({ sheetOrder: [] })).toBeNull()
  })

  it('只提取格式：单元格不含数据值，样式表按引用裁剪', () => {
    const state = extractFormatState(makeSnapshot())!
    expect(state.version).toBe(1)
    expect(state.cells?.['1']?.['1']).toBe('s1')
    // 数据值不进入格式层
    expect((state.cells?.['1']?.['1'] as any)?.v).toBeUndefined()
    // 被引用的样式在，孤儿样式不在
    expect(state.styles.s1).toEqual({ bg: { rgb: '#ff0000' }, bl: 1 })
    expect(state.styles.header).toEqual({ bl: 1, bg: { rgb: '#F5F5F5' } })
    expect(state.styles.orphan).toBeUndefined()
  })

  it('保留列/行条目（含空对象=恢复默认），以及冻结/合并/筛选资源', () => {
    const state = extractFormatState(makeSnapshot())!
    expect(state.columns?.['1']).toEqual({ w: 210 })
    expect(state.columns?.['2']).toEqual({})
    expect(state.rows?.['2']).toEqual({ h: 42, hd: true })
    expect(state.freeze).toEqual({ xSplit: 1, ySplit: 2, startRow: 2, startColumn: 1 })
    expect(state.merges).toEqual([
      { startRow: 1, startColumn: 1, endRow: 1, endColumn: 2 },
    ])
    expect(state.filter?.name).toBe('SHEET_FILTER_PLUGIN')
    expect(state.filter?.data).toContain('"endColumn":2')
  })
})

describe('applyFormatState', () => {
  it('null 状态原样返回', () => {
    const base = buildWorkbookData(fields, [{ id: 'r1', name: 'A', qty: 1 }])
    expect(applyFormatState(base, null)).toBe(base)
  })

  it('数据值用新数据，样式按坐标叠加，列/行整条替换', () => {
    const state = extractFormatState(makeSnapshot())!
    const fresh = buildWorkbookData(
      fields,
      [
        { id: 'r1', name: 'A-新', qty: 11 },
        { id: 'r2', name: 'B-新', qty: 22 },
        { id: 'r3', name: 'C-新', qty: 33 },
      ]
    ) as any

    applyFormatState(fresh, state)
    const sheet = fresh.sheets['sheet-1']

    // 新数据 + 旧格式
    expect(sheet.cellData['1']['1']).toEqual({ v: 'A-新', s: 's1' })
    expect(sheet.cellData['3']['1'].v).toBe('C-新')
    expect(sheet.cellData['3']['1'].s).toBeUndefined()
    // 样式表合并（header 保留 + s1 并入）
    expect(fresh.styles.s1).toBeTruthy()
    expect(fresh.styles.header).toBeTruthy()
    // 列整条替换：1 列 210，2 列空对象（回默认宽）
    expect(sheet.columnData['1']).toEqual({ w: 210 })
    expect(sheet.columnData['2']).toEqual({})
    // 行/冻结/合并/筛选资源
    expect(sheet.rowData['2']).toEqual({ h: 42, hd: true })
    expect(sheet.freeze).toEqual({ xSplit: 1, ySplit: 2, startRow: 2, startColumn: 1 })
    expect(sheet.mergeData).toEqual([
      { startRow: 1, startColumn: 1, endRow: 1, endColumn: 2 },
    ])
    expect(fresh.resources).toEqual([
      { name: 'SHEET_FILTER_PLUGIN', data: state.filter!.data },
    ])
  })

  it('超出行/列数的格式条目被忽略（不扩行数）', () => {
    const state = extractFormatState(makeSnapshot())!
    state.cells!['99'] = { '1': 's1' }
    state.columns!['99'] = { w: 300 }
    const fresh = buildWorkbookData(fields, [{ id: 'r1', name: 'A', qty: 1 }]) as any

    applyFormatState(fresh, state)
    const sheet = fresh.sheets['sheet-1']

    expect(sheet.cellData['99']).toBeUndefined()
    expect(sheet.columnData['99']).toBeUndefined()
    expect(sheet.rowCount).toBe(2)
  })

  it('round-trip：提取→叠加→再提取，格式保持一致', () => {
    const state = extractFormatState(makeSnapshot())!
    const fresh = buildWorkbookData(fields, [{ id: 'r1', name: 'X', qty: 9 }]) as any
    applyFormatState(fresh, state)
    const round = extractFormatState(fresh)!

    expect(round.cells?.['1']?.['1']).toBe('s1')
    expect(round.columns?.['1']).toEqual({ w: 210 })
    expect(round.freeze).toEqual(state.freeze)
    expect(round.filter?.data).toBe(state.filter?.data)
  })
})

describe('countStyledCells', () => {
  it('统计带样式的单元格数', () => {
    const state = extractFormatState(makeSnapshot())!
    // 表头 3 个（# + 2 字段）+ 数据 2 个
    expect(countStyledCells(state)).toBe(5)
    expect(countStyledCells(null)).toBe(0)
  })
})

describe('mergeFormatStates — 数据未就绪时的捕获保护', () => {
  it('空数据 workbook 的捕获不会丢掉范围外的历史样式', () => {
    const base = extractFormatState(makeSnapshot())!
    // 首帧数据未到：用 0 行数据 + 已叠加 base 建 workbook（单元格 1/1 越界被跳过）
    const empty = buildWorkbookData(fields, []) as any
    applyFormatState(empty, base)
    const fresh = extractFormatState(empty)!

    const merged = mergeFormatStates(base, fresh, { rowCount: 1, columnCount: 3 })

    // 范围外的数据单元格样式保留（关键回归：旧实现会被当「清除」丢掉）
    expect(merged.cells?.['1']?.['1']).toBe('s1')
    expect(merged.styles.s1).toBeTruthy()
    // 范围内容器状态（列宽已叠加）以 fresh 为准
    expect(merged.columns?.['1']).toEqual({ w: 210 })
  })

  it('范围内 fresh 缺失 = 用户清除格式 → 丢弃历史样式', () => {
    const base = extractFormatState(makeSnapshot())!
    const fresh = extractFormatState(buildWorkbookData(fields, [
      { id: 'r1', name: 'A', qty: 1 },
      { id: 'r2', name: 'B', qty: 2 },
    ]))! // 没有任何用户样式

    const merged = mergeFormatStates(base, fresh, { rowCount: 3, columnCount: 3 })
    expect(merged.cells?.['1']?.['1']).toBeUndefined()
    // 表头样式由 fresh 带上（buildWorkbookData 默认表头）
    expect(merged.cells?.['0']?.['0']).toBe('header')
  })

  it('超出当前列数的历史列宽保留', () => {
    const base = extractFormatState(makeSnapshot())!
    base.columns!['9'] = { w: 320 }
    const fresh = extractFormatState(buildWorkbookData(fields, []))!

    const merged = mergeFormatStates(base, fresh, { rowCount: 1, columnCount: 3 })
    expect(merged.columns?.['9']).toEqual({ w: 320 })
  })

  it('base 为空时直接返回 fresh', () => {
    const fresh = extractFormatState(makeSnapshot())!
    expect(mergeFormatStates(null, fresh, { rowCount: 1, columnCount: 1 })).toBe(fresh)
  })
})
