/**
 * Excel 视图组件 - 基于 Univer Sheet
 *
 * 职责：
 * - 以真正的电子表格形式展示数据（工具栏、公式栏、Sheet 标签）
 * - 默认只读；editable=true（页面有 update 权限）时放行标量字段的数据单元格编辑，
 *   编辑提交后经显示值回转（parseCellEdit）发 cell-edit 事件，由父组件走
 *   与编辑对话框一致的更新链路落库（单字段 + _version 乐观锁）
 * - 支持列筛选、列宽拖拽、冻结窗格
 * - 双击单元格触发导航事件（可编辑标量列的双击进入单元格编辑，不导航）
 * - 格式状态（着色/列宽/冻结/合并/筛选）提取为「格式叠加层」：
 *   本地 sessionStorage 快速恢复 + 服务端按 (用户, 页面) 持久化，跨设备/刷新保留；
 *   数据永远用最新拉取结果重建，格式按坐标叠加，不把旧快照的数据值带旧。
 */
<template>
  <div ref="excelRootRef" class="excel-view" :data-format-applied="appliedCellCount">
    <!-- 等待服务端/本地格式状态时的轻量占位（数据已就绪，仅差格式合并） -->
    <div v-if="!workbookReady" class="excel-state-loading">
      <span class="excel-state-loading__spinner" aria-hidden="true"></span>
      <span>正在加载 Excel 视图…</span>
    </div>
    <!-- Univer 容器 -->
    <div ref="univerContainerRef" class="univer-container"></div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { createUniver, LocaleType } from '@univerjs/presets'
import { UniverSheetsCorePreset } from '@univerjs/preset-sheets-core'
import { UniverSheetsFilterPreset } from '@univerjs/preset-sheets-filter'
import type { FieldConfig, DynamicRecord } from '@/types'
import {
  buildWorkbookData,
  formatCellValue,
  parseCellEdit,
  cellToTarget,
  isEditableControlType,
  extractFormatState,
  applyFormatState,
  mergeFormatStates,
  countStyledCells,
  type ExcelFormatState
} from '@/utils/univerHelper'
import { getExcelViewState, saveExcelViewState } from '@/api/excelViewState'

// 导入 Univer 样式
import '@univerjs/preset-sheets-core/lib/index.css'
import '@univerjs/preset-sheets-filter/lib/index.css'
import '@univerjs/design/lib/index.css'

// 导入中文语言包
// @ts-ignore - locale files exist at runtime
import sheetsCoreZhCN from '@univerjs/preset-sheets-core/lib/locales/zh-CN'
// @ts-ignore - locale files exist at runtime
import sheetsFilterZhCN from '@univerjs/preset-sheets-filter/lib/locales/zh-CN'

// ==================== 本地格式缓存（sessionStorage 快速路径/离线兜底） ====================

const CACHE_PREFIX = 'check-manage:excel-snapshot:'
const CACHE_INDEX_KEY = 'check-manage:excel-snapshot-index'
const MAX_CACHE_ENTRIES = 20
/** 格式变更后多久落一次（合并连续操作，避免每次点工具栏都做整簿快照） */
const FORMAT_SAVE_DEBOUNCE_MS = 1000
/** 与服务端 excel_view_states 的 2MB 上限对齐 */
const MAX_STATE_BYTES = 2 * 1024 * 1024

interface LocalFormatEntry {
  /** 格式叠加层（新形态） */
  format: ExcelFormatState
  savedAt: number
  /** 上次服务端保存失败，下次加载优先用本地 */
  pending?: boolean
}

/** 生成数据 hash（简单基于记录数和第一条数据）——只用于判断是否重建 workbook */
function generateDataHash(data: DynamicRecord[]): string {
  if (data.length === 0) return 'empty'
  const first = data[0]
  return `${data.length}-${first.id || 'no-id'}`
}

/** 读取 LRU 索引（最近使用的 collectionId 列表） */
function readCacheIndex(): string[] {
  try {
    const raw = sessionStorage.getItem(CACHE_INDEX_KEY)
    return raw ? JSON.parse(raw) : []
  } catch {
    return []
  }
}

/** 写入 LRU 索引 */
function writeCacheIndex(index: string[]) {
  sessionStorage.setItem(CACHE_INDEX_KEY, JSON.stringify(index))
}

/**
 * 读取本地格式缓存。
 * 兼容历史形态 { snapshot, dataHash }：从完整快照里抽取格式层（旧版本的
 * 着色等格式不丢），新形态直接返回。
 */
function readLocalFormat(): LocalFormatEntry | null {
  if (!props.collectionId) return null
  try {
    const raw = sessionStorage.getItem(CACHE_PREFIX + props.collectionId)
    if (!raw) return null
    const parsed = JSON.parse(raw)
    if (parsed?.format && typeof parsed.format === 'object') {
      return parsed as LocalFormatEntry
    }
    if (parsed?.snapshot) {
      const format = extractFormatState(parsed.snapshot)
      return format ? { format, savedAt: 0 } : null
    }
    return null
  } catch {
    return null
  }
}

/** 写入本地格式缓存并维护 LRU */
function writeLocalFormat(format: ExcelFormatState, flags: { pending?: boolean } = {}) {
  if (!props.collectionId) return
  const entry: LocalFormatEntry = {
    format,
    savedAt: Date.now(),
    pending: !!flags.pending
  }
  try {
    sessionStorage.setItem(CACHE_PREFIX + props.collectionId, JSON.stringify(entry))

    // 更新 LRU 索引：将当前 id 提到最前
    const index = readCacheIndex().filter(id => id !== props.collectionId)
    index.unshift(props.collectionId)

    // 淘汰超出上限的旧条目
    while (index.length > MAX_CACHE_ENTRIES) {
      const evicted = index.pop()!
      sessionStorage.removeItem(CACHE_PREFIX + evicted)
    }

    writeCacheIndex(index)
  } catch {
    // sessionStorage 满了，清理最旧的一半条目后重试
    const index = readCacheIndex()
    const half = Math.ceil(index.length / 2)
    for (let i = half; i < index.length; i++) {
      sessionStorage.removeItem(CACHE_PREFIX + index[i])
    }
    const trimmed = index.slice(0, half)
    writeCacheIndex(trimmed)
    try {
      sessionStorage.setItem(CACHE_PREFIX + props.collectionId, JSON.stringify(entry))
    } catch {
      // 仍然失败则放弃缓存（格式仍已尝试推服务端）
    }
  }
}

// ==================== Props & Emits ====================

interface Props {
  /** 表格数据 */
  data: DynamicRecord[]
  /** 字段配置列表 */
  fields: FieldConfig[]
  /** 加载状态 */
  loading?: boolean
  /** 集合 ID，用于缓存快照 */
  collectionId?: string
  /** 是否允许单元格编辑回写（页面 update 权限；默认 false 保持只读——访客/无权限页面行为与历史版本一致） */
  editable?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  loading: false,
  collectionId: '',
  editable: false
})

/** 单元格编辑回写事件载荷 */
interface ExcelCellEditPayload {
  /** 单元格行号（Univer 行号，0 基） */
  row: number
  /** 单元格列号（Univer 列号，0 基） */
  col: number
  /** 被编辑的记录 */
  record: DynamicRecord
  /** 被编辑的字段 */
  field: FieldConfig
  /** 回转后的原始字段值 */
  value: string | number
  /** 编辑前的单元格显示文本（回写失败时用于还原单元格显示） */
  displayText: string
}

const emit = defineEmits<{
  (e: 'row-click', row: DynamicRecord): void
  (e: 'reference-click', row: DynamicRecord, field: FieldConfig): void
  (e: 'relation-click', relatedRecordId: string, field: FieldConfig): void
  (e: 'quote-click', quotedRecordId: string, field: FieldConfig): void
  (e: 'cell-edit', payload: ExcelCellEditPayload): void
}>()

// ==================== State ====================

const excelRootRef = ref<HTMLElement>()
const univerContainerRef = ref<HTMLElement>()
// @ts-ignore used for cleanup reference
let univerInstance: any = null // eslint-disable-line @typescript-eslint/no-unused-vars
let univerAPI: any = null
let currentDataHash = ''
/** 当前生效的格式叠加层（内存态；每次保存时刷新） */
let currentFormat: ExcelFormatState | null = null
/** 当前 workbook 构建时的行/列数（含表头/序号列）：捕获合并时界定「范围内」 */
let workbookBounds = { rowCount: 0, columnCount: 0 }
/** 格式事件防抖计时器 */
let formatSaveTimer: ReturnType<typeof setTimeout> | null = null
/** 是否已有 workbook 可展示（等待格式状态合并完成） */
const workbookReady = ref(false)
/** 初始格式/服务端状态加载中：期间忽略 data watch 的重建与格式捕获，避免
 *  用「尚未叠加格式的临时 workbook」覆盖服务端状态（首帧竞态） */
let initializing = true
/** 已叠加的样式单元格数（供 E2E/排查观察，不参与业务逻辑） */
const appliedCellCount = ref(0)

// ==================== Lifecycle ====================

onMounted(() => {
  if (univerContainerRef.value) {
    initUniver()
  }
  window.addEventListener('beforeunload', handleBeforeUnload)
})

onBeforeUnmount(() => {
  // 保存最后一次格式（本地同步 + 服务端异步），再销毁实例
  captureAndPersist()
  if (formatSaveTimer) {
    clearTimeout(formatSaveTimer)
    formatSaveTimer = null
  }
  window.removeEventListener('beforeunload', handleBeforeUnload)
  disposeUniver()
})

// 监听数据变化，重新加载 workbook（仅当数据实际变化时）。
// 样式不随数据重建丢失：重建后会用 currentFormat 重新叠加。
watch(() => props.data, (newData) => {
  if (!univerAPI || initializing) return

  const newHash = generateDataHash(newData)
  // 如果数据 hash 变化，才重新加载
  if (newHash !== currentDataHash) {
    reloadWorkbook()
  }
}, { deep: false })

// ==================== Methods ====================

/**
 * 初始化 Univer 实例
 */
function initUniver() {
  if (!univerContainerRef.value) return

  const { univer: _univer, univerAPI: api } = createUniver({
    locale: LocaleType.ZH_CN,
    locales: {
      [LocaleType.ZH_CN]: {
        ...sheetsCoreZhCN,
        ...sheetsFilterZhCN
      }
    },
    presets: [
      UniverSheetsCorePreset({
        container: univerContainerRef.value,
        header: true,
        toolbar: true,
        footer: { sheetBar: true, statisticBar: true },
        formulaBar: false,
      }),
      UniverSheetsFilterPreset()
    ]
  })

  univerInstance = _univer
  univerAPI = api

  // 设置编辑门禁（只读或按字段放行）
  setupEditGate()

  // 监听编辑提交，走回写链路
  setupEditCommitListener()

  // 监听单元格双击事件
  setupCellClickListener()

  // 监听格式变更，防抖持久化
  setupFormatChangeListeners()

  // 异步加载格式状态（本地兜底 + 服务端权威），再创建 workbook
  void loadInitialWorkbook()
}

/**
 * 加载初始格式并创建 workbook。
 *
 * 顺序：本地「上次保存失败(pending)」→ 服务端 → 本地 → 无格式。
 * 服务端不可用/未升级时静默回退本地缓存；服务端有状态时本地只做快速路径，
 * 跨设备以服务端为准。
 */
async function loadInitialWorkbook() {
  if (!univerAPI) return

  const local = readLocalFormat()
  let remote: ExcelFormatState | null = null
  if (props.collectionId) {
    try {
      const resp = await getExcelViewState(props.collectionId)
      remote = (resp?.state as ExcelFormatState) || null
    } catch (e) {
      console.warn('读取 Excel 视图格式失败，使用本地缓存:', e)
    }
  }
  if (!univerAPI) return // 组件已卸载

  const chosen = local?.pending ? local.format : (remote ?? local?.format ?? null)
  currentFormat = chosen
  initializing = false
  createWorkbookWithCurrentData()
  workbookReady.value = true

  if (remote) {
    // 服务端状态是权威：同步回本地（清掉可能残留的 pending 标记）
    writeLocalFormat(remote, { pending: false })
  }
  if (local?.pending && chosen) {
    // 上次保存失败：优先用本地，并补推服务端
    void pushState(chosen)
  } else if (!remote && local?.format) {
    // 服务端还没有该页的状态（首次启用/服务端清空）：把本地格式补传一次
    void pushState(local.format)
  }
}

/** 用当前最新数据 + 当前格式重建 workbook */
function createWorkbookWithCurrentData() {
  if (!univerAPI) return
  // 防御：数据 watch 可能先于初始格式加载创建过临时 workbook，
  // Univer 不允许同 id 重复 create，先销毁旧的再建。
  const existing = univerAPI.getActiveWorkbook()
  if (existing) univerAPI.disposeUnit(existing.getId())

  currentDataHash = generateDataHash(props.data)
  const visibleFieldCount = props.fields.filter(f => !f.hidden).length
  workbookBounds = {
    rowCount: props.data.length + 1,
    columnCount: visibleFieldCount + 1
  }
  const base = buildWorkbookData(props.fields, props.data)
  univerAPI.createWorkbook(applyFormatState(base, currentFormat))
  appliedCellCount.value = countStyledCells(currentFormat)
}

/**
 * 设置编辑门禁（BeforeSheetEditStart）
 *
 * - editable=false（默认，访客/无 update 权限）：拦截一切编辑，行为与历史只读版本一致
 * - editable=true：仅放行标量字段的数据单元格；表头行、序号列与
 *   多选/关联/引用等派生展示列（见 univerHelper EDITABLE_CONTROL_TYPES 注释）仍然拦截
 */
function setupEditGate() {
  univerAPI.addEvent(univerAPI.Event.BeforeSheetEditStart, (params: any) => {
    if (!props.editable || !isEditableCell(params.row, params.column)) {
      params.cancel = true // 阻止编辑
    }
  })
}

/**
 * 监听编辑提交（BeforeSheetEditEnd）→ 显示文本回转（parseCellEdit）→
 * 发 cell-edit 事件，由父组件复用编辑对话框的更新链路落库。
 *
 * 解析失败（非数字/未知选项）时取消提交（单元格保持原值）并 ElMessage 警告；
 * 回写本身是异步的，失败/冲突的还原由父组件调用 restoreCell() 处理。
 * 事件监听在 initUniver 注册一次，回调内动态读取 props（数据/字段随刷新更新）。
 */
function setupEditCommitListener() {
  univerAPI.addEvent(univerAPI.Event.BeforeSheetEditEnd, (params: any) => {
    if (!params.isConfirm) return // ESC 取消的编辑不回写
    if (!props.editable || !isEditableCell(params.row, params.column)) return

    const target = cellToTarget(params.row, params.column, props.fields, props.data)
    if (!target) return

    const text = extractEditedPlainText(params.value)
    const parsed = parseCellEdit(text, target.field)
    if (!parsed.ok) {
      params.cancel = true // 阻止本次编辑写入单元格
      ElMessage.warning(parsed.reason)
      return
    }

    emit('cell-edit', {
      row: params.row,
      col: params.column,
      record: target.record,
      field: target.field,
      value: parsed.value,
      displayText: formatCellValue(target.record[target.field.fieldName], target.field, target.record)
    })
  })
}

/**
 * 提取编辑器纯文本。Univer 文档流以 \r\n 结尾（toPlainText 后为 \n），
 * 需去掉结尾换行才是用户实际输入。
 */
function extractEditedPlainText(value: any): string {
  let text = ''
  if (value && typeof value.toPlainText === 'function') {
    text = value.toPlainText()
  } else if (value !== null && value !== undefined) {
    text = String(value)
  }
  if (text.endsWith('\n')) text = text.slice(0, -1)
  if (text.endsWith('\r')) text = text.slice(0, -1)
  return text
}

/**
 * 监听单元格双击事件
 * 使用 DOM dblclick + Univer 选区来确定双击的单元格
 */
function setupCellClickListener() {
  if (!univerAPI || !univerContainerRef.value) return

  univerContainerRef.value.addEventListener('dblclick', handleCellDoubleClick)
}

/**
 * 监听格式相关事件 → 防抖保存。
 *
 * - SheetValueChanged：着色/字体/边框/对齐/数字格式（都走 set-range-values mutation）
 * - SheetSkeletonChanged：列宽/行高/隐藏列行
 * - SheetRangeFiltered / SheetRangeFilterCleared：筛选条件
 * - CommandExecuted 里匹配 frozen/merge 的命令：冻结/合并（无专属事件）
 *
 * 事件名按 preset 组合可能缺失，逐个判空注册，避免初始化直接报错。
 */
function setupFormatChangeListeners() {
  if (!univerAPI) return
  const events = univerAPI.Event || {}

  const listen = (name: string, handler: (params?: any) => void = scheduleFormatSave) => {
    const ev = events[name]
    if (!ev) return
    try {
      univerAPI.addEvent(ev, handler)
    } catch {
      // 某些 preset 组合下事件未注册：忽略，兜底仍会在切视图/卸载时保存
    }
  }

  listen('SheetValueChanged')
  listen('SheetSkeletonChanged')
  listen('SheetRangeFiltered')
  listen('SheetRangeFilterCleared')
  listen('CommandExecuted', (params: any) => {
    const id = String(params?.id || '')
    if (/frozen|merge/i.test(id)) scheduleFormatSave()
  })
}

/** 格式变更防抖：连续操作只在停手 1s 后做一次整簿提取 */
function scheduleFormatSave() {
  if (formatSaveTimer) clearTimeout(formatSaveTimer)
  formatSaveTimer = setTimeout(() => {
    formatSaveTimer = null
    captureAndPersist()
  }, FORMAT_SAVE_DEBOUNCE_MS)
}

/**
 * 提取当前 workbook 的格式叠加层并持久化：内存 → 本地 → 服务端。
 * options.unload=true 时（页面关闭/刷新）改用 keepalive fetch，尽力在
 * 卸载过程中把最后状态送给服务端。
 */
function captureAndPersist(options: { unload?: boolean } = {}) {
  if (!univerAPI || initializing) return
  const activeWorkbook = univerAPI.getActiveWorkbook()
  if (!activeWorkbook) return

  let state: ExcelFormatState | null = null
  try {
    const extracted = extractFormatState(activeWorkbook.save())
    // 与内存态合并：当前 workbook 建得比数据早（首帧空数据竞态）时，
    // 不能把范围外的历史样式/列宽当成「用户清除」而丢掉
    state = extracted ? mergeFormatStates(currentFormat, extracted, workbookBounds) : null
  } catch (e) {
    console.warn('提取 Excel 格式状态失败:', e)
    return
  }
  if (!state) return

  currentFormat = state
  appliedCellCount.value = countStyledCells(state)
  writeLocalFormat(state, { pending: !!props.collectionId })

  if (!props.collectionId) return
  if (options.unload) {
    pushStateKeepalive(state)
  } else {
    void pushState(state)
  }
}

/**
 * 推送格式状态到服务端。
 *
 * 串行化：格式事件防抖之外的「切视图 flush」可能与在途请求重叠，并发 PUT
 * 到达顺序不定会让旧状态覆盖新状态——这里排队，始终按产生顺序写。
 * 成功清 pending；失败保留本地 pending 供下次进入优先恢复。
 */
let pushInFlight = false
let queuedPush: ExcelFormatState | null = null

async function pushState(state: ExcelFormatState) {
  if (!props.collectionId) return
  if (isOversize(state)) {
    console.warn('Excel 格式状态超过 2MB，已跳过服务端保存（本地缓存仍保留）')
    return
  }
  queuedPush = state
  if (pushInFlight) return
  pushInFlight = true
  let lastAttempt: ExcelFormatState | null = null
  try {
    while (queuedPush) {
      const next = queuedPush
      queuedPush = null
      lastAttempt = next
      await saveExcelViewState(props.collectionId, next)
      writeLocalFormat(next, { pending: false })
    }
  } catch (e) {
    const failed = queuedPush || lastAttempt
    if (failed) writeLocalFormat(failed, { pending: true })
    queuedPush = null
    console.warn('Excel 格式保存到服务端失败（已保留本地缓存）:', e)
  } finally {
    pushInFlight = false
  }
}

/** 卸载期的尽力推送（keepalive 允许请求在页面销毁后继续） */
function pushStateKeepalive(state: ExcelFormatState) {
  if (!props.collectionId || isOversize(state)) return
  const token = readAuthToken()
  if (!token) return
  try {
    void fetch(`/api/excel-view-states/${encodeURIComponent(props.collectionId)}`, {
      method: 'PUT',
      keepalive: true,
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`
      },
      body: JSON.stringify({ state })
    }).catch(() => {
      // 卸载期失败无需提示：本地缓存已落，下次进入会补推
    })
  } catch {
    // fetch 不可用（极老浏览器）时忽略
  }
}

/** 从 localStorage 读取 token（与 request.ts 的解析逻辑保持一致） */
function readAuthToken(): string | null {
  const raw = localStorage.getItem('check-manage:token')
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw)
    if (typeof parsed === 'string' && parsed) return parsed
  } catch {
    return raw
  }
  return null
}

function isOversize(state: ExcelFormatState): boolean {
  try {
    return JSON.stringify(state).length > MAX_STATE_BYTES
  } catch {
    return true
  }
}

function handleBeforeUnload() {
  captureAndPersist({ unload: true })
}

/**
 * 该单元格是否允许编辑：数据区（非表头/序号列）+ 标量字段。
 * 引用字段展开出的继承虚拟列（disabled=true）同样是派生展示，不在回写范围。
 */
function isEditableCell(row: number, col: number): boolean {
  const target = cellToTarget(row, col, props.fields, props.data)
  if (!target || target.field.disabled) return false
  return isEditableControlType(target.field.controlType)
}

/**
 * 处理单元格双击
 */
function handleCellDoubleClick() {
  if (!univerAPI) return

  const activeWorkbook = univerAPI.getActiveWorkbook()
  if (!activeWorkbook) return

  const activeSheet = activeWorkbook.getActiveSheet()
  if (!activeSheet) return

  // 获取当前选中的单元格
  const selection = activeSheet.getSelection()
  if (!selection) return

  const range = selection.getActiveRange()
  if (!range) return

  const row = range.getRow()
  const col = range.getColumn()

  // 第 0 行是表头，跳过
  if (row === 0) return

  // editable 模式下，标量字段数据单元格的双击交给 Univer 进入单元格编辑，
  // 不再触发「打开详情」导航；序号列与非标量字段的双击导航行为不变
  if (props.editable && isEditableCell(row, col)) return

  // 第 0 列是序号列，双击触发 row-click
  if (col === 0) {
    const dataIndex = row - 1
    if (dataIndex >= 0 && dataIndex < props.data.length) {
      emit('row-click', props.data[dataIndex])
    }
    return
  }

  // 数据列：根据字段类型触发不同事件
  const visibleFields = props.fields
    .filter(f => !f.hidden)
    .sort((a, b) => a.order - b.order)

  const fieldIndex = col - 1
  if (fieldIndex < 0 || fieldIndex >= visibleFields.length) return

  const field = visibleFields[fieldIndex]
  const dataIndex = row - 1
  if (dataIndex < 0 || dataIndex >= props.data.length) return

  const record = props.data[dataIndex]

  // 根据字段类型触发事件
  if (field.controlType === 'relation') {
    const labels = record[`_rel_${field.fieldName}_labels`]
    if (Array.isArray(labels) && labels.length > 0) {
      // 双击关联字段，跳转到第一个关联记录
      emit('relation-click', labels[0].id, field)
    }
  } else if (field.controlType === 'reference') {
    emit('reference-click', record, field)
  } else if (field.controlType === 'quoteSelect') {
    const labels = record[`_quote_${field.fieldName}_labels`]
    if (Array.isArray(labels) && labels.length > 0) {
      // 双击引用选择字段，跳转到第一个引用记录
      emit('quote-click', labels[0].id, field)
    }
  } else {
    // 其他字段：双击打开详情
    emit('row-click', record)
  }
}

/**
 * 重新加载 Workbook（数据变化时）
 *
 * 先捕获旧 workbook 的格式（落入 currentFormat/本地/服务端），再用新数据 +
 * currentFormat 重建，保证「着色不因数据刷新而丢」。
 */
function reloadWorkbook() {
  if (!univerAPI) return

  captureAndPersist()

  // 销毁与重建统一由 createWorkbookWithCurrentData 处理（含 dispose），
  // 编辑门禁/提交监听/格式监听在 initUniver 注册一次即可，
  // 回调内动态读取 props，数据重载无需重复注册，避免重复回写
  createWorkbookWithCurrentData()
}

/**
 * 销毁 Univer 实例
 */
function disposeUniver() {
  if (univerContainerRef.value) {
    univerContainerRef.value.removeEventListener('dblclick', handleCellDoubleClick)
  }

  univerInstance = null
  univerAPI = null
  currentFormat = null
  if (formatSaveTimer) {
    clearTimeout(formatSaveTimer)
    formatSaveTimer = null
  }
}

// 暴露方法（保持接口兼容）
defineExpose({
  clearAllFilters: () => {
    // Univer 的筛选通过 UI 操作，这里不需要实现
  },
  /** 手动保存格式（供父组件在视图切换时调用） */
  saveSnapshot: () => captureAndPersist(),
  /**
   * 还原单元格显示文本（回写失败/版本冲突时由父组件调用，
   * 避免单元格上残留未落库的编辑值）
   */
  restoreCell: (row: number, col: number, text: string) => {
    if (!univerAPI) return
    const activeWorkbook = univerAPI.getActiveWorkbook()
    if (!activeWorkbook) return
    const activeSheet = activeWorkbook.getActiveSheet()
    if (!activeSheet) return
    activeSheet.getRange(row, col).setValue(text)
  }
})
</script>

<style scoped lang="scss">
.excel-view {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  position: relative;
}

.excel-state-loading {
  position: absolute;
  inset: 0;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  background: var(--el-bg-color, #fff);
  color: var(--el-text-color-secondary, #909399);
  font-size: 13px;
}

.excel-state-loading__spinner {
  width: 14px;
  height: 14px;
  border: 2px solid var(--el-border-color-light, #e4e7ed);
  border-top-color: var(--el-color-primary, #409eff);
  border-radius: 50%;
  animation: excel-state-spin 0.8s linear infinite;
}

@keyframes excel-state-spin {
  to { transform: rotate(360deg); }
}

.univer-container {
  flex: 1;
  overflow: hidden;
  position: relative;

  // 编辑门禁由 BeforeSheetEditStart 控制（默认只读，editable 时放行标量字段）
  :deep(.univer-sheet-container) {
    pointer-events: auto;
  }

  // 隐藏编辑相关的 UI 元素
  :deep(.univer-formula-bar) {
    display: none;
  }
}
</style>
