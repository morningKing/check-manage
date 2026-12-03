/**
 * Univer Sheet 数据转换工具
 *
 * 将 FieldConfig[] + DynamicRecord[] 转换为 Univer 的 IWorkbookData 格式
 */
import { LocaleType } from '@univerjs/core'
import type { IWorkbookData } from '@univerjs/core'
import type { FieldConfig, DynamicRecord } from '@/types'

/**
 * 列宽度映射（像素）
 */
const COLUMN_WIDTH_MAP: Record<string, number> = {
  textarea: 200,
  date: 150,
  datetime: 170,
  autoTimestamp: 170,
  autoSequence: 120,
  select: 120,
  multiSelect: 140,
  reference: 120,
  relation: 180,
  quoteSelect: 180,
  richText: 200,
  default: 150
}

/**
 * 获取列宽度
 */
function getColumnWidth(field: FieldConfig): number {
  return COLUMN_WIDTH_MAP[field.controlType] || COLUMN_WIDTH_MAP.default
}

/**
 * 格式化单元格显示值（导出供测试使用）
 */
export function formatCellValue(value: any, field: FieldConfig, record: DynamicRecord): string {
  if (value === null || value === undefined || value === '') return ''

  switch (field.controlType) {
    case 'select':
    case 'radio':
      return field.options?.find(o => o.value === value)?.label || String(value)

    case 'multiSelect':
    case 'checkbox':
      if (Array.isArray(value)) {
        return value
          .map(v => field.options?.find(o => o.value === v)?.label || String(v))
          .join('、')
      }
      return String(value)

    case 'relation': {
      const labels = record[`_rel_${field.fieldName}_labels`]
      if (Array.isArray(labels) && labels.length > 0) {
        return labels.map((item: any) => item.label).join('、')
      }
      return ''
    }

    case 'reference': {
      const display = record[`_ref_${field.fieldName}_display`]
      return display ? String(display) : String(value)
    }

    case 'quoteSelect': {
      const labels = record[`_quote_${field.fieldName}_labels`]
      if (Array.isArray(labels) && labels.length > 0) {
        return labels.map((item: any) => item.label).join('、')
      }
      return ''
    }

    case 'date':
      return formatDateStr(value, false)

    case 'datetime':
    case 'autoTimestamp':
      return formatDateStr(value, true)

    case 'richText':
      // 去除 HTML 标签
      return String(value).replace(/<[^>]*>/g, '')

    case 'file':
    case 'image':
      return Array.isArray(value) ? `${value.length} 个文件` : ''

    default:
      return String(value)
  }
}

/**
 * 格式化日期字符串
 */
function formatDateStr(value: string, withTime: boolean): string {
  if (!value) return ''
  try {
    const d = new Date(value)
    if (isNaN(d.getTime())) return value
    const y = d.getFullYear()
    const m = String(d.getMonth() + 1).padStart(2, '0')
    const day = String(d.getDate()).padStart(2, '0')
    if (!withTime) return `${y}-${m}-${day}`
    const h = String(d.getHours()).padStart(2, '0')
    const min = String(d.getMinutes()).padStart(2, '0')
    const s = String(d.getSeconds()).padStart(2, '0')
    return `${y}-${m}-${day} ${h}:${min}:${s}`
  } catch {
    return value
  }
}

/**
 * 构建 Univer Workbook 数据
 *
 * @param fields - 字段配置列表
 * @param data - 数据记录列表
 * @returns Univer IWorkbookData
 */
export function buildWorkbookData(
  fields: FieldConfig[],
  data: DynamicRecord[]
): IWorkbookData {
  // 过滤可见字段并排序
  const visibleFields = fields
    .filter(f => !f.hidden)
    .sort((a, b) => a.order - b.order)

  // 构建列配置（序号列 + 数据列），使用 IColumnData 的 w 属性
  const columns: Record<number, { w: number }> = {}
  columns[0] = { w: 60 } // 序号列
  visibleFields.forEach((field, index) => {
    columns[index + 1] = { w: getColumnWidth(field) }
  })

  // 构建单元格数据
  const cellData: Record<number, Record<number, { v: string | number; s?: string }>> = {}

  // 第 0 行：表头
  cellData[0] = {}
  cellData[0][0] = { v: '#', s: 'header' } // 序号列表头
  visibleFields.forEach((field, index) => {
    cellData[0][index + 1] = { v: field.label, s: 'header' }
  })

  // 第 1..N 行：数据行
  data.forEach((record, rowIndex) => {
    const row = rowIndex + 1
    cellData[row] = {}

    // 序号列
    cellData[row][0] = { v: row }

    // 数据列
    visibleFields.forEach((field, colIndex) => {
      const col = colIndex + 1
      const value = record[field.fieldName]
      const displayValue = formatCellValue(value, field, record)
      cellData[row][col] = { v: displayValue || '' }
    })
  })

  // 构建样式
  const styles: Record<string, any> = {
    header: {
      bl: 1, // bold
      bg: { rgb: '#F5F5F5' } // 灰色背景
    }
  }

  // 构建 Workbook 数据
  const workbookData: IWorkbookData = {
    id: 'excel-view-workbook',
    name: '数据视图',
    appVersion: '0.16.1',
    locale: LocaleType.ZH_CN,
    styles,
    sheetOrder: ['sheet-1'],
    sheets: {
      'sheet-1': {
        id: 'sheet-1',
        name: 'Sheet1',
        rowCount: data.length + 1,
        columnCount: visibleFields.length + 1,
        cellData,
        columnData: columns,
        freeze: {
          xSplit: 1, // 冻结 1 列（序号列）
          ySplit: 1, // 冻结 1 行（表头）
          startRow: 1,
          startColumn: 1
        },
        defaultColumnWidth: 150,
        defaultRowHeight: 24
      }
    }
  }

  return workbookData
}

// ==================== Excel 视图格式状态（服务端持久化） ====================

/** 筛选插件的资源名（@univerjs/sheets-filter 的 SHEET_FILTER_SNAPSHOT_ID） */
const SHEET_FILTER_PLUGIN = 'SHEET_FILTER_PLUGIN'

/** 单元格/行列的样式引用：样式表 id 或内联样式对象（Univer 两种都合法） */
export type ExcelStyleRef = string | Record<string, any>

/**
 * Excel 视图的「格式叠加层」——只含格式，不含数据值。
 *
 * 服务端按 (用户, 页面) 存这份小对象；进入视图时用最新数据 buildWorkbookData
 * 后 applyFormatState 叠加，因此数据永远是新的，格式跨设备/跨会话保留。
 */
export interface ExcelFormatState {
  version: 1
  /** 被引用的样式定义（已裁剪掉 Univer 累积的孤儿样式） */
  styles: Record<string, Record<string, any>>
  /** 每单元格的样式引用（行/列均为 Univer 0 基坐标，键为字符串便于 JSON） */
  cells?: Record<string, Record<string, ExcelStyleRef>>
  /** 列宽/隐藏/列样式（整条替换语义，见 applyFormatState） */
  columns?: Record<string, { w?: number; hd?: boolean; s?: ExcelStyleRef }>
  /** 行高/隐藏/自动行高/行样式 */
  rows?: Record<string, { h?: number; hd?: boolean; ah?: number; s?: ExcelStyleRef }>
  /** 冻结窗格 */
  freeze?: {
    xSplit?: number
    ySplit?: number
    startRow?: number
    startColumn?: number
  }
  /** 合并区域 */
  merges?: any[]
  /** 筛选插件资源（原样保存 data 字符串） */
  filter?: { name: string; data: string } | null
}

function collectStyleRef(ref: ExcelStyleRef | null | undefined,
                          referenced: Set<string>): void {
  if (typeof ref === 'string' && ref) referenced.add(ref)
}

/**
 * 从 workbook.save() 快照提取格式叠加层。
 *
 * 只取第一个 sheet（ExcelView 固定单 sheet），丢弃所有单元格 `v` 值；
 * 样式表按「被单元格/行列引用」裁剪。快照结构异常时返回 null。
 * 注意：必须用 FWorkbook.save()（含 resources，筛选状态在里面），
 * 其内部的 getSnapshot() 不含 resources。
 */
export function extractFormatState(
  snapshot: Partial<IWorkbookData> | null | undefined
): ExcelFormatState | null {
  if (!snapshot || !Array.isArray(snapshot.sheetOrder) || !snapshot.sheetOrder.length) {
    return null
  }
  const sheetId = snapshot.sheetOrder[0]
  const sheet = snapshot.sheets?.[sheetId]
  if (!sheet) return null

  const referenced = new Set<string>()
  const cells: Record<string, Record<string, ExcelStyleRef>> = {}

  const cellData = (sheet.cellData || {}) as Record<string, Record<string, any>>
  for (const rowKey of Object.keys(cellData)) {
    const row = cellData[rowKey]
    if (!row) continue
    for (const colKey of Object.keys(row)) {
      const styleRef = row[colKey]?.s
      if (styleRef == null) continue
      if (!cells[rowKey]) cells[rowKey] = {}
      cells[rowKey][colKey] = styleRef
      collectStyleRef(styleRef, referenced)
    }
  }

  // 行列条目：保留 key 本身（空对象表示「宽/高回到默认」——Univer 会把
  // 等于默认值的 w/h 从快照里删掉，key 存在即用户动过这一列/行）
  const columns: NonNullable<ExcelFormatState['columns']> = {}
  const columnData = (sheet.columnData || {}) as Record<string, any>
  for (const key of Object.keys(columnData)) {
    const c = columnData[key] || {}
    const entry: { w?: number; hd?: boolean; s?: ExcelStyleRef } = {}
    if (typeof c.w === 'number') entry.w = c.w
    if (typeof c.hd === 'boolean') entry.hd = c.hd
    if (c.s != null) {
      entry.s = c.s
      collectStyleRef(c.s, referenced)
    }
    columns[key] = entry
  }

  const rows: NonNullable<ExcelFormatState['rows']> = {}
  const rowData = (sheet.rowData || {}) as Record<string, any>
  for (const key of Object.keys(rowData)) {
    const r = rowData[key] || {}
    const entry: { h?: number; hd?: boolean; ah?: number; s?: ExcelStyleRef } = {}
    if (typeof r.h === 'number') entry.h = r.h
    if (typeof r.hd === 'boolean') entry.hd = r.hd
    if (typeof r.ah === 'number') entry.ah = r.ah
    if (r.s != null) {
      entry.s = r.s
      collectStyleRef(r.s, referenced)
    }
    rows[key] = entry
  }

  // 裁掉孤儿样式（Univer 每次改样式都会新增 id，旧 id 可能残留）
  const styles: Record<string, Record<string, any>> = {}
  for (const key of referenced) {
    const def = snapshot.styles?.[key]
    if (def != null) styles[key] = def
  }

  const resource = Array.isArray(snapshot.resources)
    ? snapshot.resources.find(r => r?.name === SHEET_FILTER_PLUGIN
                                     && typeof r?.data === 'string')
    : undefined

  return {
    version: 1,
    styles,
    cells,
    columns,
    rows,
    freeze: sheet.freeze ? { ...sheet.freeze } : undefined,
    merges: Array.isArray(sheet.mergeData) && sheet.mergeData.length
      ? sheet.mergeData.map(m => ({ ...m }))
      : undefined,
    filter: resource
      ? { name: SHEET_FILTER_PLUGIN, data: resource.data as string }
      : null
  }
}

/**
 * 把格式叠加层盖到刚构建的 workbook 数据上（原地修改并返回）。
 *
 * - 单元格只补 `s`，不碰 `v`（数据以本次新拉取为准）；
 * - 列/行条目整条替换：快照里「等于默认宽/高」会缺 w/h，整条替换才能
 *   正确表达「用户把宽度改回默认」；
 * - 超出行/列数的格式条目忽略（不扩行数，避免出现幽灵空行）；
 * - 筛选资源注入 resources，由 Univer 在 createWorkbook 时恢复。
 */
export function applyFormatState(
  base: IWorkbookData,
  state: ExcelFormatState | null | undefined
): IWorkbookData {
  if (!state || typeof state !== 'object') return base
  const sheetId = base.sheetOrder?.[0]
  const sheet = sheetId ? base.sheets?.[sheetId] : undefined
  if (!sheet) return base

  if (state.styles && typeof state.styles === 'object') {
    base.styles = { ...(base.styles || {}), ...state.styles }
  }

  const cellData = (sheet.cellData || (sheet.cellData = {})) as
    Record<string, Record<string, any>>
  const rowLimit = typeof sheet.rowCount === 'number' ? sheet.rowCount : Infinity
  const colLimit = typeof sheet.columnCount === 'number' ? sheet.columnCount : Infinity

  for (const rowKey of Object.keys(state.cells || {})) {
    const rowIndex = Number(rowKey)
    if (!Number.isFinite(rowIndex) || rowIndex < 0 || rowIndex >= rowLimit) continue
    const row = state.cells![rowKey]
    if (!row) continue
    if (!cellData[rowKey]) cellData[rowKey] = {}
    for (const colKey of Object.keys(row)) {
      const colIndex = Number(colKey)
      if (!Number.isFinite(colIndex) || colIndex < 0 || colIndex >= colLimit) continue
      cellData[rowKey][colKey] = { ...(cellData[rowKey][colKey] || {}), s: row[colKey] }
    }
  }

  if (state.columns) {
    const columns = (sheet.columnData || (sheet.columnData = {})) as Record<string, any>
    for (const colKey of Object.keys(state.columns)) {
      const colIndex = Number(colKey)
      if (!Number.isFinite(colIndex) || colIndex < 0 || colIndex >= colLimit) continue
      columns[colKey] = { ...state.columns[colKey] }
    }
  }

  if (state.rows) {
    const rows = (sheet.rowData || (sheet.rowData = {})) as Record<string, any>
    for (const rowKey of Object.keys(state.rows)) {
      const rowIndex = Number(rowKey)
      if (!Number.isFinite(rowIndex) || rowIndex < 0 || rowIndex >= rowLimit) continue
      rows[rowKey] = { ...state.rows[rowKey] }
    }
  }

  if (state.freeze) {
    sheet.freeze = { ...state.freeze } as any
  }
  if (Array.isArray(state.merges)) {
    sheet.mergeData = state.merges.map(m => ({ ...m }))
  }
  if (state.filter && state.filter.name === SHEET_FILTER_PLUGIN
      && typeof state.filter.data === 'string') {
    base.resources = [{ name: SHEET_FILTER_PLUGIN, data: state.filter.data }]
  }

  return base
}

/** 格式叠加层里带样式的单元格数（供 data 属性标记/测试断言） */
export function countStyledCells(state: ExcelFormatState | null | undefined): number {
  if (!state?.cells) return 0
  let count = 0
  for (const rowKey of Object.keys(state.cells)) {
    count += Object.keys(state.cells[rowKey] || {}).length
  }
  return count
}

/**
 * 把「刚提取的格式」合并回已有格式层（用于数据刷新/重载时的捕获）。
 *
 * 场景：ExcelView 首帧可能在数据还没加载完时先建了一个空 workbook，
 * 随后数据到达触发重建。若直接用空 workbook 的提取结果覆盖，服务端
 * 已保存的、落在当前数据范围之外的样式/列宽会被误删。因此：
 * - 以 fresh 为准（范围内缺失 = 用户主动清除格式）；
 * - 历史格式中超出当前 workbook 行/列范围的条目保留（数据尚未到位，
 *   不代表用户删除了格式）。
 *
 * @param bounds - 生成 fresh 的 workbook 当时的行/列数（含表头/序号列）
 */
export function mergeFormatStates(
  base: ExcelFormatState | null,
  fresh: ExcelFormatState,
  bounds: { rowCount: number; columnCount: number }
): ExcelFormatState {
  if (!base) return fresh
  const rowLimit = Math.max(0, bounds.rowCount)
  const colLimit = Math.max(0, bounds.columnCount)

  const inRange = (key: string, limit: number) => {
    const idx = Number(key)
    return Number.isFinite(idx) && idx >= 0 && idx < limit
  }

  const cells: NonNullable<ExcelFormatState['cells']> = {}
  const rowKeys = new Set([
    ...Object.keys(base.cells || {}),
    ...Object.keys(fresh.cells || {}),
  ])
  for (const rowKey of rowKeys) {
    if (!/^\d+$/.test(rowKey)) continue
    if (!inRange(rowKey, rowLimit)) {
      if (base.cells?.[rowKey]) cells[rowKey] = { ...base.cells[rowKey] }
      continue
    }
    const row: Record<string, ExcelStyleRef> = {}
    const colKeys = new Set([
      ...Object.keys(base.cells?.[rowKey] || {}),
      ...Object.keys(fresh.cells?.[rowKey] || {}),
    ])
    for (const colKey of colKeys) {
      if (!/^\d+$/.test(colKey)) continue
      const freshRef = fresh.cells?.[rowKey]?.[colKey]
      if (freshRef != null) {
        row[colKey] = freshRef
      } else if (!inRange(colKey, colLimit) && base.cells?.[rowKey]?.[colKey] != null) {
        // 列不在当前 workbook 里：保留历史格式
        row[colKey] = base.cells[rowKey][colKey]
      }
      // 范围内且 fresh 无该单元格 → 用户清了格式，丢弃
    }
    if (Object.keys(row).length) cells[rowKey] = row
  }

  const columns: NonNullable<ExcelFormatState['columns']> = {
    ...(fresh.columns || {}),
  }
  for (const [key, entry] of Object.entries(base.columns || {})) {
    if (columns[key] === undefined && !inRange(key, colLimit)) {
      columns[key] = { ...entry }
    }
  }

  const rows: NonNullable<ExcelFormatState['rows']> = {
    ...(fresh.rows || {}),
  }
  for (const [key, entry] of Object.entries(base.rows || {})) {
    if (rows[key] === undefined && !inRange(key, rowLimit)) {
      rows[key] = { ...entry }
    }
  }

  return {
    version: 1,
    styles: { ...base.styles, ...fresh.styles },
    cells,
    columns,
    rows,
    freeze: fresh.freeze ?? base.freeze,
    // 合并/筛选以 fresh 为准（用户可能主动取消），不做跨范围保留
    merges: fresh.merges,
    filter: fresh.filter,
  }
}

// ==================== Excel 单元格编辑回写（TD-A18b） ====================

/**
 * 允许在 Excel 视图中直接编辑回写的字段控制类型（标量字段）。
 *
 * 其余类型（multiSelect/checkbox/relation/reference/quoteSelect/richText/
 * markdown/file/image/compositeText/autoSequence/autoTimestamp/statusBadge）
 * 的单元格文本是「派生展示」——标签串、文件计数、去标签摘要、拼接/自增/
 * 时间戳等，无法把编辑后的文本忠实回转成原始字段值，贸然写回会破坏数据；
 * 因此这些列始终保持只读（BeforeSheetEditStart 拦截，双击仍走导航事件）。
 */
const EDITABLE_CONTROL_TYPES: ReadonlySet<string> = new Set([
  'text',
  'textarea',
  'number',
  'radio',
  'select',
  'date',
  'datetime'
])

/**
 * 该字段控制类型是否允许 Excel 单元格编辑回写
 */
export function isEditableControlType(controlType: string): boolean {
  return EDITABLE_CONTROL_TYPES.has(controlType)
}

/** parseCellEdit 结果：ok=false 时 reason 用于 ElMessage 警告文案 */
export type CellEditParseResult =
  | { ok: true; value: string | number }
  | { ok: false; reason: string }

/**
 * 把单元格编辑后的显示文本回转为字段的原始值（显示↔原始 的映射）。
 *
 * 规则：
 * - 空文本 → 清空字段（value ''）
 * - number → Number(text)，NaN 拒绝（绝不猜值）
 * - select/radio → 选项 label→value（直接输入 option value 也接受）；
 *   匹配不到任何选项时拒绝，不发明值
 * - text/textarea/date/datetime → 字符串原样（date 列显示格式即存储格式）
 *
 * @param text - 编辑后的单元格文本
 * @param field - 目标字段配置
 */
export function parseCellEdit(text: string, field: FieldConfig): CellEditParseResult {
  if (text === '') return { ok: true, value: '' }

  switch (field.controlType) {
    case 'number': {
      const num = Number(text)
      if (Number.isNaN(num)) {
        return { ok: false, reason: `「${field.label}」列需要数字，已取消回写` }
      }
      return { ok: true, value: num }
    }

    case 'select':
    case 'radio': {
      const option = field.options?.find(o => o.label === text || o.value === text)
      if (!option) {
        return { ok: false, reason: `「${field.label}」没有选项「${text}」，已取消回写` }
      }
      // FieldOption.value 允许 boolean，选项单元格文本回转只会得到 string/number
      return { ok: true, value: option.value as string | number }
    }

    default:
      return { ok: true, value: text }
  }
}

/**
 * 单元格坐标 → 记录/字段 映射。
 *
 * 与 buildWorkbookData 的布局一一对应：第 0 行是表头、第 0 列是序号列，
 * 数据行 = rowIndex - 1，数据列 = 可见字段（filter hidden + sort order）
 * 中的第 colIndex - 1 个。表头/序号列/越界 返回 null（不可编辑）。
 */
export function cellToTarget(
  rowIndex: number,
  colIndex: number,
  fields: FieldConfig[],
  records: DynamicRecord[]
): { record: DynamicRecord; field: FieldConfig } | null {
  if (rowIndex <= 0 || colIndex <= 0) return null

  const visibleFields = fields
    .filter(f => !f.hidden)
    .sort((a, b) => a.order - b.order)

  const field = visibleFields[colIndex - 1]
  const record = records[rowIndex - 1]
  if (!field || !record) return null

  return { record, field }
}
