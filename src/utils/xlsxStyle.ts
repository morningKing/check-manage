/**
 * xlsx 预览的样式解析（纯函数，供 XlsxPreview 组件与单测共用）。
 *
 * 为什么要自己解析颜色：@vue-office/excel（exceljs + x-spreadsheet 画布）
 * 只支持整格单色字体，富文本 runs 的颜色全部丢弃，主题色用硬编码色表且
 * 不读工作簿自带的 theme1.xml——自定义主题/主题色模板必然显示错色。
 * 这里按 OOXML 规则做完整解析：argb / theme+tint / indexed，主题色从
 * wb.model.themes.theme1（原始 XML）取，tint 按 HSL 亮度调整。
 */

export type ExcelColor =
  | { argb?: string; theme?: number; tint?: number; indexed?: number }
  | undefined
  | null

/** 标准 64 色 indexed 调色板（OOXML 默认）。 */
export const INDEXED_COLORS: string[] = [
  '#000000', '#FFFFFF', '#FF0000', '#00FF00', '#0000FF', '#FFFF00', '#FF00FF', '#00FFFF',
  '#000000', '#FFFFFF', '#FF0000', '#00FF00', '#0000FF', '#FFFF00', '#FF00FF', '#00FFFF',
  '#800000', '#008000', '#000080', '#808000', '#800080', '#008080', '#C0C0C0', '#808080',
  '#9999FF', '#993366', '#FFFFCC', '#CCFFFF', '#660066', '#FF8080', '#0066CC', '#CCCCFF',
  '#000080', '#FF00FF', '#FFFF00', '#00FFFF', '#800080', '#800000', '#008080', '#0000FF',
  '#00CCFF', '#CCFFFF', '#CCFFCC', '#FFFF99', '#99CCFF', '#FF99CC', '#CC99FF', '#FFCC99',
  '#3366FF', '#33CCCC', '#99CC00', '#FFCC00', '#FF9900', '#FF6600', '#666699', '#969696',
  '#003366', '#339966', '#003300', '#333300', '#993300', '#993366', '#333399', '#333333',
]

/**
 * 默认主题色（无 theme1.xml 时兜底）：Office 现代主题。
 * 索引语义按 OOXML：0=lt1 1=dk1 2=lt2 3=dk2 4..9=accent1..6 10=hlink 11=folHlink。
 */
export const DEFAULT_THEME_COLORS: string[] = [
  '#FFFFFF', '#000000', '#E7E6E6', '#44546A',
  '#4472C4', '#ED7D31', '#A5A5A5', '#FFC000', '#5B9BD5', '#70AD47',
  '#0563C1', '#954F72',
]

const THEME_ORDER = [
  'lt1', 'dk1', 'lt2', 'dk2',
  'accent1', 'accent2', 'accent3', 'accent4', 'accent5', 'accent6',
  'hlink', 'folHlink',
]

/**
 * 从 theme1.xml 解析主题配色。clrScheme 的 XML 顺序是 dk1/lt1/dk2/lt2/…，
 * 而主题色索引是 lt1/dk1/lt2/dk2/…，两者不同，必须按名字映射再按索引排。
 */
export function parseThemeColors(themeXml?: string | null): string[] {
  if (!themeXml) return [...DEFAULT_THEME_COLORS]
  try {
    const doc = new DOMParser().parseFromString(themeXml, 'application/xml')
    if (doc.getElementsByTagName('parsererror').length) return [...DEFAULT_THEME_COLORS]
    const byName = new Map<string, string>()
    const all = Array.from(doc.getElementsByTagName('*'))
    for (const name of THEME_ORDER) {
      const node = all.find((el) => el.localName === name)
      if (!node) continue
      const children = Array.from(node.getElementsByTagName('*'))
      const srgb = children.find((el) => el.localName === 'srgbClr')?.getAttribute('val')
      const sys = children.find((el) => el.localName === 'sysClr')?.getAttribute('lastClr')
      const val = srgb || sys
      if (val) byName.set(name, '#' + val.replace(/^#/, '').slice(-6).toUpperCase())
    }
    return THEME_ORDER.map((name, i) => byName.get(name) || DEFAULT_THEME_COLORS[i])
  } catch {
    return [...DEFAULT_THEME_COLORS]
  }
}

function clamp01(n: number): number { return Math.min(1, Math.max(0, n)) }

function hexToRgb(hex: string): [number, number, number] {
  const h = hex.replace('#', '')
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)]
}

function rgbToHex(r: number, g: number, b: number): string {
  const to = (n: number) => Math.round(clamp01(n / 255) * 255).toString(16).padStart(2, '0').toUpperCase()
  return `#${to(r)}${to(g)}${to(b)}`
}

function rgbToHsl(r: number, g: number, b: number): [number, number, number] {
  const rn = r / 255, gn = g / 255, bn = b / 255
  const max = Math.max(rn, gn, bn), min = Math.min(rn, gn, bn)
  const l = (max + min) / 2
  if (max === min) return [0, 0, l]
  const d = max - min
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min)
  let h = 0
  if (max === rn) h = ((gn - bn) / d + (gn < bn ? 6 : 0)) / 6
  else if (max === gn) h = ((bn - rn) / d + 2) / 6
  else h = ((rn - gn) / d + 4) / 6
  return [h, s, l]
}

function hslToRgb(h: number, s: number, l: number): [number, number, number] {
  if (s === 0) return [l * 255, l * 255, l * 255]
  const hue2rgb = (p: number, q: number, t: number) => {
    let tt = t
    if (tt < 0) tt += 1
    if (tt > 1) tt -= 1
    if (tt < 1 / 6) return p + (q - p) * 6 * tt
    if (tt < 1 / 2) return q
    if (tt < 2 / 3) return p + (q - p) * (2 / 3 - tt) * 6
    return p
  }
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s
  const p = 2 * l - q
  return [hue2rgb(p, q, h + 1 / 3) * 255, hue2rgb(p, q, h) * 255, hue2rgb(p, q, h - 1 / 3) * 255]
}

/** OOXML tint：在 HSL 亮度上向白（tint>0）或向黑（tint<0）插值。 */
export function applyTint(hex: string, tint?: number): string {
  if (!tint) return hex
  try {
    const [r, g, b] = hexToRgb(hex)
    const [h, s, l] = rgbToHsl(r, g, b)
    const nl = tint < 0 ? l * (1 + tint) : l * (1 - tint) + tint
    const [nr, ng, nb] = hslToRgb(h, s, clamp01(nl))
    return rgbToHex(nr, ng, nb)
  } catch {
    return hex
  }
}

/** 解析 exceljs 颜色对象为 #RRGGBB；无有效颜色返回 null。 */
export function resolveColor(color: ExcelColor, theme: string[]): string | null {
  if (!color) return null
  if (typeof color.argb === 'string' && color.argb) {
    const hex = color.argb.replace(/^#/, '')
    // ARGB（8 位）取后 6 位；也兼容 6 位 RGB
    if (/^[0-9a-fA-F]{8}$/.test(hex) || /^[0-9a-fA-F]{6}$/.test(hex)) {
      return '#' + hex.slice(-6).toUpperCase()
    }
  }
  if (typeof color.theme === 'number' && theme[color.theme]) {
    return applyTint(theme[color.theme], color.tint)
  }
  if (typeof color.indexed === 'number' && INDEXED_COLORS[color.indexed]) {
    return INDEXED_COLORS[color.indexed]
  }
  return null
}

/** Excel 边框线型 → CSS border 简写（颜色另拼）。 */
export function borderToCss(style?: string): string | null {
  const map: Record<string, string> = {
    hair: '1px solid',
    thin: '1px solid',
    medium: '2px solid',
    thick: '3px solid',
    double: '3px double',
    dotted: '1px dotted',
    dashed: '1px dashed',
    mediumDashed: '2px dashed',
    dashDot: '1px dashed',
    mediumDashDot: '2px dashed',
    dashDotDot: '1px dotted',
    mediumDashDotDot: '2px dotted',
    slantDashDot: '1px dashed',
  }
  return map[style || ''] || null
}

// ---------------------------------------------------------------------------
// 数字 / 日期格式化
// exceljs 的 Cell.text 对数字/日期只是 value.toString()（不套 numFmt），
// 预览里会出现 0.256 而不是 25.60%、日期变成 "Thu Dec 03 2026 …"。
// 这里覆盖预览常见格式：百分比、小数位、千分位、货币、负号/括号、日期时间。
// ---------------------------------------------------------------------------

const MONTH_NAMES = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
]
const WEEKDAY_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']

function pad2(n: number): string { return String(n).padStart(2, '0') }

const DATE_TOKEN_RE = /^(AM\/PM|A\/P|yyyy|yy|mmmm|mmm|mm|m|dddd|ddd|dd|d|hh|h|ss|s)/i

/** 按 Excel numFmt 渲染日期（覆盖 y/m/d/h/s/am-pm 常见 token）。 */
export function formatExcelDate(date: Date, fmt?: string): string {
  const f = (fmt || '').replace(/\[[^\]]*\]/g, '').replace(/"[^"]*"/g, '')
  if (!f) return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`
  let out = ''
  // h/s 之后的 m 是分钟；日期 token 之后的 m 是月份。
  let timeCtx = false
  // 含 AM/PM 的小时按 12 小时制（15 点 → 3 PM）
  const ampm = /am\/pm|a\/p/i.test(f)
  const hourOf = (d: Date) => (ampm ? (d.getHours() % 12 || 12) : d.getHours())
  let i = 0
  while (i < f.length) {
    const m = f.slice(i).match(DATE_TOKEN_RE)
    if (!m) {
      out += f[i]
      i += 1
      continue
    }
    const tok = m[1].toLowerCase()
    switch (tok) {
      case 'yyyy': out += String(date.getFullYear()); timeCtx = false; break
      case 'yy': out += String(date.getFullYear()).slice(-2); timeCtx = false; break
      case 'mmmm': out += MONTH_NAMES[date.getMonth()]; timeCtx = false; break
      case 'mmm': out += MONTH_NAMES[date.getMonth()].slice(0, 3); timeCtx = false; break
      case 'mm': out += pad2(timeCtx ? date.getMinutes() : date.getMonth() + 1); break
      case 'm': out += String(timeCtx ? date.getMinutes() : date.getMonth() + 1); break
      case 'dddd': out += WEEKDAY_NAMES[date.getDay()]; timeCtx = false; break
      case 'ddd': out += WEEKDAY_NAMES[date.getDay()].slice(0, 3); timeCtx = false; break
      case 'dd': out += pad2(date.getDate()); timeCtx = false; break
      case 'd': out += String(date.getDate()); timeCtx = false; break
      case 'hh': out += pad2(hourOf(date)); timeCtx = true; break
      case 'h': out += String(hourOf(date)); timeCtx = true; break
      case 'ss': out += pad2(date.getSeconds()); timeCtx = true; break
      case 's': out += String(date.getSeconds()); timeCtx = true; break
      case 'am/pm': out += date.getHours() < 12 ? 'AM' : 'PM'; break
      case 'a/p': out += date.getHours() < 12 ? 'A' : 'P'; break
      default: break
    }
    i += m[1].length
  }
  return out
}

/** 按 Excel numFmt 渲染数字（百分比/小数位/千分位/货币/负号与括号）。 */
export function formatExcelNumber(value: number, fmt?: string): string {
  const f = (fmt || '').trim()
  if (!f || f.toLowerCase() === 'general') return String(value)
  const lower = f.toLowerCase()

  if (lower.includes('%')) {
    const dec = lower.match(/0\.(0+)%/)
    const n = dec ? dec[1].length : 0
    return `${(value * 100).toFixed(n)}%`
  }
  if (/e[+-]/.test(lower)) {
    const dec = lower.match(/0\.(0+)e/i)
    return value.toExponential(dec ? dec[1].length : 2).toUpperCase()
  }

  const decMatch = lower.match(/\.(0+)/)
  const decimals = decMatch ? decMatch[1].length : 0
  const thousands = /#,##|0,0|#,0/.test(lower)
  const parenNeg = lower.includes('(') && lower.includes(')')
  const curMatch = f.match(/[¥￥$€£]/)
  const cur = curMatch ? curMatch[0] : ''

  let body = Math.abs(value).toFixed(decimals)
  const parts = body.split('.')
  const ipFmt = thousands ? parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',') : parts[0]
  body = parts.length > 1 ? `${ipFmt}.${parts[1]}` : ipFmt
  if (value < 0) body = parenNeg ? `(${cur}${body})` : `-${cur}${body}`
  else body = `${cur}${body}`
  return body
}

/** 通用单元格文本：数字/日期套 numFmt，其余按原字符串。 */
export function formatExcelValue(value: unknown, numFmt?: string): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'number') return formatExcelNumber(value, numFmt)
  if (value instanceof Date) return formatExcelDate(value, numFmt)
  if (typeof value === 'boolean') return value ? 'TRUE' : 'FALSE'
  return String(value)
}
