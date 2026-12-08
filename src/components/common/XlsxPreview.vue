<!--
 * xlsx 表格预览（保真渲染器）。
 *
 * 为什么不用 @vue-office/excel：它基于 exceljs + x-spreadsheet 画布，每格
 * 只能有一种字体色——单元格内「部分文字着色」（富文本 runs）会被渲染成全黑；
 * 主题色走硬编码色表且不读工作簿 theme1.xml，自定义主题/主题色模板必然错色。
 * 本组件用 exceljs 读值 + 样式，按 OOXML 规则（argb / theme+tint / indexed）
 * 解析颜色，渲染成 HTML 表格：
 *   - 富文本 runs 逐段上色；
 *   - 主题色按工作簿 theme1.xml 解析，tint 按 HSL 亮度调整；
 *   - 填充色、字体、边框、对齐、合并单元格、列宽行高、数字格式（cell.text）；
 *   - 大表分批渲染（首批 300 行，滚动到底可继续加载），避免 DOM 爆炸。
 *
 * 只在 .xlsx/.xlsm 走本组件；.xls（BIFF）exceljs 不支持，仍交给
 * @vue-office/excel。图片/图表/公式重算不在预览范围内（公式显示缓存值）。
-->
<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import ExcelJS from 'exceljs'
import { borderToCss, formatExcelValue, parseThemeColors, resolveColor } from '@/utils/xlsxStyle'

const props = defineProps<{ src: string }>()
const emit = defineEmits<{ rendered: []; error: [e: Error] }>()

const ROW_CHUNK = 300
const MAX_ROWS = 20000
const MAX_COLS = 100

interface RunView { text: string; style: Record<string, string> }
interface CellView {
  text: string
  runs: RunView[] | null
  link: string | null
  style: Record<string, string>
  colspan: number
  rowspan: number
}
interface RowView { height: number; hidden: boolean; cells: CellView[] }
interface SheetPlan {
  ws: ExcelJS.Worksheet
  theme: string[]
  cols: number[]
  totalRows: number
  merges: Map<string, { rowspan: number; colspan: number }>
  covered: Set<string>
  mediaCount: number
}

const sheetNames = ref<string[]>([])
const activeSheet = ref(0)
const loadedRows = ref(0)
const plan = shallowRef<SheetPlan | null>(null)
// exceljs workbook / plan 规模大且无需深层响应式，缓存放普通 Map。
let workbook: ExcelJS.Workbook | null = null
let themeXml: string | undefined
const planCache = new Map<number, SheetPlan>()

function cellAddrToRC(addr: string): { r: number; c: number } {
  const m = /^([A-Z]+)(\d+)$/i.exec(addr || '')
  if (!m) return { r: 0, c: 0 }
  let c = 0
  const letters = m[1].toUpperCase()
  for (let i = 0; i < letters.length; i++) c = c * 26 + (letters.charCodeAt(i) - 64)
  return { r: parseInt(m[2], 10), c }
}

/** 判断一个 cell model 是否值得画（有值或带任何视觉样式）。 */
function hasContent(cell: any): boolean {
  const v = cell?.value
  if (v !== null && v !== undefined && v !== '') return true
  const st = cell?.style || {}
  const font = st.font || {}
  if (font.bold || font.italic || font.underline || font.strike || font.color) return true
  const fill = st.fill || {}
  if (fill.pattern || fill.fgColor) return true
  const border = st.border || {}
  if (Object.keys(border).length) return true
  const al = st.alignment || {}
  return !!(al.horizontal || al.vertical || al.wrapText)
}

function buildPlan(ws: ExcelJS.Worksheet, theme: string[]): SheetPlan {
  const model: any = ws.model || {}
  let totalRows = 0
  let totalCols = 0
  for (const row of model.rows || []) {
    let rowHas = false
    for (const cell of row.cells || []) {
      const { c } = cellAddrToRC(cell.address)
      if (c > totalCols && hasContent(cell)) totalCols = c
      if (hasContent(cell)) rowHas = true
    }
    if (rowHas) totalRows = Math.max(totalRows, row.number || 0)
  }

  const merges = new Map<string, { rowspan: number; colspan: number }>()
  const covered = new Set<string>()
  for (const range of model.merges || []) {
    const [startAddr, endAddr] = String(range).split(':')
    const s = cellAddrToRC(startAddr)
    const e = cellAddrToRC(endAddr || startAddr)
    if (!s.r || !s.c) continue
    merges.set(`${s.r}:${s.c}`, {
      rowspan: Math.max(1, e.r - s.r + 1),
      colspan: Math.max(1, e.c - s.c + 1),
    })
    for (let r = s.r; r <= e.r; r++) {
      for (let c = s.c; c <= e.c; c++) {
        if (r !== s.r || c !== s.c) covered.add(`${r}:${c}`)
      }
    }
    totalRows = Math.max(totalRows, s.r)
    totalCols = Math.max(totalCols, s.c)
  }

  totalRows = Math.min(Math.max(totalRows, 1), MAX_ROWS)
  totalCols = Math.min(Math.max(totalCols, 1), MAX_COLS)

  const defaultColWidth = Number(ws.properties?.defaultColWidth) || 8.43
  const widths = new Array(totalCols).fill(Math.round(defaultColWidth * 7 + 5))
  for (const col of model.cols || []) {
    const w = Number(col.width) || defaultColWidth
    const px = Math.min(600, Math.max(0, Math.round(w * 7 + 5)))
    for (let i = Math.max(1, col.min || 1); i <= Math.min(col.max || i, totalCols); i++) {
      widths[i - 1] = col.hidden ? 0 : px
    }
  }

  return {
    ws, theme, cols: widths, totalRows, merges, covered,
    // 图片不参与渲染，但要让用户知道「表里还有内容没画出来」
    mediaCount: Array.isArray(model.media) ? model.media.length : 0,
  }
}

function fontCss(font: any, theme: string[]): Record<string, string> {
  const st: Record<string, string> = {}
  if (!font) return st
  const color = resolveColor(font.color, theme)
  if (color) st.color = color
  if (font.bold) st.fontWeight = 'bold'
  if (font.italic) st.fontStyle = 'italic'
  const deco: string[] = []
  if (font.underline) deco.push('underline')
  if (font.strike) deco.push('line-through')
  if (deco.length) st.textDecoration = deco.join(' ')
  if (typeof font.size === 'number' && font.size > 0) st.fontSize = `${font.size}pt`
  return st
}

function cellStyle(cell: ExcelJS.Cell, theme: string[]): Record<string, string> {
  const st = fontCss(cell.font, theme)
  const fill: any = cell.fill
  if (fill && fill.type === 'pattern' && fill.pattern === 'solid') {
    const bg = resolveColor(fill.fgColor, theme)
    if (bg) st.backgroundColor = bg
  }
  const al: any = cell.alignment
  if (al) {
    if (al.horizontal) st.textAlign = al.horizontal === 'centerContinuous' ? 'center' : al.horizontal
    if (al.vertical) st.verticalAlign = al.vertical
    if (al.wrapText) st.whiteSpace = 'pre-wrap'
  }
  const border: any = cell.border
  if (border) {
    for (const side of ['Top', 'Right', 'Bottom', 'Left'] as const) {
      const bd = border[side.toLowerCase()]
      const css = borderToCss(bd?.style)
      if (css) st[`border${side}`] = `${css} ${resolveColor(bd.color, theme) || '#000000'}`
    }
  }
  return st
}

/** 富文本 runs：逐段取 run.font（未写的属性回落到整格字体）。 */
function richTextRuns(cell: ExcelJS.Cell, theme: string[]): RunView[] | null {
  const value: any = cell.value
  const runs = value && typeof value === 'object' ? value.richText : null
  if (!Array.isArray(runs) || !runs.length) return null
  const baseFont: any = cell.font || {}
  return runs.map((run: any) => ({
    text: String(run.text ?? ''),
    style: fontCss({ ...baseFont, ...(run.font || {}) }, theme),
  }))
}

function hyperlinkOf(cell: ExcelJS.Cell): string | null {
  const v: any = cell.value
  if (v && typeof v === 'object' && typeof v.hyperlink === 'string' && v.hyperlink) return v.hyperlink
  return null
}

/** 单元格显示文本：数字/日期按 numFmt 格式化（exceljs 的 text 不套格式）。 */
function cellText(cell: ExcelJS.Cell): string {
  const raw: any = cell.value
  if (raw && typeof raw === 'object') {
    if (Array.isArray(raw.richText)) return ''
    if (raw.hyperlink !== undefined) return String(raw.text ?? '')
    if (raw.result !== undefined) {
      try { return formatExcelValue(raw.result, cell.numFmt) } catch { return String(raw.result ?? '') }
    }
    if (raw.error !== undefined) return String(raw.error)
    return ''
  }
  try { return formatExcelValue(raw, cell.numFmt) } catch { return '' }
}

function buildRows(p: SheetPlan, from: number, to: number): RowView[] {
  const model: any = p.ws.model || {}
  const rowsByNum = new Map<number, any>()
  for (const row of model.rows || []) rowsByNum.set(row.number, row)
  const defaultRowHeight = Number(p.ws.properties?.defaultRowHeight) || 15
  const out: RowView[] = []
  for (let r = from; r <= to; r++) {
    const rowModel = rowsByNum.get(r)
    const byCol = new Map<number, any>()
    for (const cell of rowModel?.cells || []) {
      const { c } = cellAddrToRC(cell.address)
      byCol.set(c, cell)
    }
    const cells: CellView[] = []
    for (let c = 1; c <= p.cols.length; c++) {
      const key = `${r}:${c}`
      if (p.covered.has(key)) continue
      const merge = p.merges.get(key)
      const excelCell = byCol.has(c) || merge ? p.ws.getCell(r, c) : null
      const runs = excelCell ? richTextRuns(excelCell, p.theme) : null
      const text = excelCell ? cellText(excelCell) : ''
      const style = excelCell ? cellStyle(excelCell, p.theme) : {}
      // 单元格内换行（Alt+Enter / 富文本 run 内 \n）即使没设自动换行也要保留
      const hasNewline = text.includes('\n') || !!runs?.some((run) => run.text.includes('\n'))
      if (hasNewline && !style.whiteSpace) style.whiteSpace = 'pre-wrap'
      cells.push({
        text,
        runs,
        link: excelCell ? hyperlinkOf(excelCell) : null,
        style,
        // 合并区跨过已渲染窗口边界时钳制 rowspan，避免表格被撑坏
        colspan: merge?.colspan || 1,
        rowspan: merge ? Math.min(merge.rowspan, to - r + 1) : 1,
      })
    }
    const row = p.ws.getRow(r)
    const hidden = !!row?.hidden
    const heightPt = hidden ? 0 : (Number(row?.height) || defaultRowHeight)
    out.push({ height: Math.min(400, Math.round((heightPt * 4) / 3)), hidden, cells })
  }
  return out
}

const rows = computed<RowView[]>(() => {
  const p = plan.value
  if (!p) return []
  return buildRows(p, 1, loadedRows.value)
})
const colWidths = computed(() => plan.value?.cols || [])
const totalRows = computed(() => plan.value?.totalRows || 0)
const hasMore = computed(() => loadedRows.value < totalRows.value)

function activateSheet(index: number) {
  if (!workbook) return
  activeSheet.value = index
  let p = planCache.get(index)
  if (!p) {
    const ws = workbook.worksheets[index]
    p = buildPlan(ws, parseThemeColors(themeXml))
    planCache.set(index, p)
  }
  plan.value = p
  loadedRows.value = Math.min(ROW_CHUNK, p.totalRows)
}

function loadMore() {
  const p = plan.value
  if (!p) return
  loadedRows.value = Math.min(p.totalRows, loadedRows.value + ROW_CHUNK)
}

async function load() {
  try {
    const resp = await fetch(props.src)
    if (!resp.ok) throw new Error('HTTP ' + resp.status)
    const buf = await resp.arrayBuffer()
    const wb = new ExcelJS.Workbook()
    await wb.xlsx.load(buf)
    workbook = wb
    themeXml = (wb.model as any)?.themes?.theme1
    planCache.clear()
    sheetNames.value = wb.worksheets.map((w) => w.name)
    if (!wb.worksheets.length) throw new Error('工作簿中没有工作表')
    activateSheet(0)
    emit('rendered')
  } catch (e: any) {
    emit('error', e instanceof Error ? e : new Error(String(e)))
  }
}

watch(() => props.src, () => {
  plan.value = null
  loadedRows.value = 0
  void load()
}, { immediate: true })
</script>

<template>
  <div class="xlsx-preview">
    <div class="xlsx-preview__scroll">
      <table class="xlsx-preview__table" cellspacing="0" cellpadding="0">
        <colgroup>
          <col v-for="(w, i) in colWidths" :key="i" :style="{ width: w + 'px' }" />
        </colgroup>
        <tbody>
          <tr
            v-for="(row, ri) in rows" :key="ri"
            :style="row.hidden ? { display: 'none' } : { height: row.height + 'px' }"
          >
            <td
              v-for="(cell, ci) in row.cells" :key="ci"
              class="xlsx-preview__cell"
              :colspan="cell.colspan > 1 ? cell.colspan : undefined"
              :rowspan="cell.rowspan > 1 ? cell.rowspan : undefined"
              :style="cell.style"
            >
              <a
                v-if="cell.link" class="xlsx-preview__link"
                :href="cell.link" target="_blank" rel="noopener noreferrer"
              >{{ cell.text }}</a>
              <template v-else-if="cell.runs">
                <span
                  v-for="(run, rj) in cell.runs" :key="rj"
                  class="xlsx-preview__run" :style="run.style"
                >{{ run.text }}</span>
              </template>
              <template v-else>{{ cell.text }}</template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="hasMore" class="xlsx-preview__more">
      已显示 {{ loadedRows }} / {{ totalRows }} 行
      <button type="button" class="xlsx-preview__more-btn" @click="loadMore">加载更多</button>
    </div>
    <div v-if="plan?.mediaCount" class="xlsx-preview__more">
      该工作表含 {{ plan.mediaCount }} 张图片，预览中不展示（请下载查看）
    </div>
    <div v-if="sheetNames.length > 1" class="xlsx-preview__tabs">
      <button
        v-for="(name, i) in sheetNames" :key="i" type="button"
        class="xlsx-preview__tab" :class="{ active: i === activeSheet }"
        @click="activateSheet(i)"
      >{{ name }}</button>
    </div>
  </div>
</template>

<style scoped>
.xlsx-preview {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: #fff;
}
.xlsx-preview__scroll {
  flex: 1;
  overflow: auto;
  min-height: 0;
}
.xlsx-preview__table {
  border-collapse: collapse;
  table-layout: fixed;
}
.xlsx-preview__cell {
  padding: 0 4px;
  border: 1px solid #e6e6e6;
  font-family: Calibri, 'Segoe UI', 'Microsoft YaHei', 'PingFang SC', sans-serif;
  font-size: 11pt;
  line-height: 1.3;
  color: #000;
  white-space: nowrap;
  overflow: hidden;
  box-sizing: border-box;
  vertical-align: bottom;
}
/* runs 只上色，不改变 td 的换行策略（white-space 会继承；这里覆盖成
   pre-wrap 会让未设置「自动换行」的富文本单元格提前折行） */
.xlsx-preview__run { white-space: inherit; }
.xlsx-preview__link { color: #0563c1; text-decoration: underline; }
.xlsx-preview__more {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  border-top: 1px solid var(--el-border-color-lighter);
}
.xlsx-preview__more-btn {
  padding: 2px 10px;
  font-size: 12px;
  color: var(--el-color-primary);
  background: transparent;
  border: 1px solid var(--el-color-primary);
  border-radius: 4px;
  cursor: pointer;
}
.xlsx-preview__tabs {
  flex: none;
  display: flex;
  gap: 2px;
  padding: 4px 8px;
  overflow-x: auto;
  border-top: 1px solid var(--el-border-color-lighter);
}
.xlsx-preview__tab {
  flex: none;
  padding: 3px 12px;
  font-size: 12px;
  color: var(--el-text-color-regular);
  background: transparent;
  border: 1px solid transparent;
  border-radius: 4px;
  cursor: pointer;
}
.xlsx-preview__tab.active {
  color: var(--el-color-primary);
  border-color: var(--el-color-primary);
}
</style>
