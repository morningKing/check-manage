/**
 * xlsx 预览样式解析纯函数（2026-12-03 文字颜色修复）。
 *
 * 判别缺陷：
 * - 主题色不读工作簿 theme1.xml、tint 不解析 → 自定义主题/主题色模板错色；
 * - exceljs 的 Cell.text 不套 numFmt → 0.256 显示成 0.256 而不是 25.60%。
 */
import { describe, it, expect } from 'vitest'
import {
  applyTint,
  borderToCss,
  formatExcelDate,
  formatExcelNumber,
  formatExcelValue,
  parseThemeColors,
  resolveColor,
} from '../xlsxStyle'

const THEME_XML = `<?xml version="1.0"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
  <a:themeElements>
    <a:clrScheme name="Custom">
      <a:dk1><a:sysClr val="windowText" lastClr="111111"/></a:dk1>
      <a:lt1><a:sysClr val="window" lastClr="FAFAFA"/></a:lt1>
      <a:dk2><a:srgbClr val="1F497D"/></a:dk2>
      <a:lt2><a:srgbClr val="EEECE1"/></a:lt2>
      <a:accent1><a:srgbClr val="C00000"/></a:accent1>
      <a:accent2><a:srgbClr val="00B050"/></a:accent2>
      <a:accent3><a:srgbClr val="333399"/></a:accent3>
      <a:accent4><a:srgbClr val="FFC000"/></a:accent4>
      <a:accent5><a:srgbClr val="5B9BD5"/></a:accent5>
      <a:accent6><a:srgbClr val="70AD47"/></a:accent6>
      <a:hlink><a:srgbClr val="0563C1"/></a:hlink>
      <a:folHlink><a:srgbClr val="954F72"/></a:folHlink>
    </a:clrScheme>
  </a:themeElements>
</a:theme>`

describe('parseThemeColors', () => {
  it('按 OOXML 索引（lt1/dk1/lt2/dk2/accent…）重排 XML 声明顺序', () => {
    const theme = parseThemeColors(THEME_XML)
    expect(theme[0]).toBe('#FAFAFA')   // lt1
    expect(theme[1]).toBe('#111111')   // dk1
    expect(theme[2]).toBe('#EEECE1')   // lt2
    expect(theme[3]).toBe('#1F497D')   // dk2
    expect(theme[4]).toBe('#C00000')   // accent1（自定义主题，≠ 默认 #4472C4）
    expect(theme[10]).toBe('#0563C1')  // hlink（旧实现 index>9 直接回灰色）
  })

  it('无 theme XML / XML 损坏时回落 Office 默认主题', () => {
    expect(parseThemeColors(undefined)[4]).toBe('#4472C4')
    expect(parseThemeColors('<not-xml')[4]).toBe('#4472C4')
  })
})

describe('resolveColor', () => {
  const theme = parseThemeColors(THEME_XML)

  it('argb 8 位 / 6 位 / indexed / theme', () => {
    expect(resolveColor({ argb: 'FFFF0000' }, theme)).toBe('#FF0000')
    expect(resolveColor({ argb: '00B050' }, theme)).toBe('#00B050')
    expect(resolveColor({ indexed: 2 }, theme)).toBe('#FF0000')
    expect(resolveColor({ theme: 4 }, theme)).toBe('#C00000')
  })

  it('theme + tint 按亮度向白/向黑调整（不是硬编码色表）', () => {
    expect(resolveColor({ theme: 4, tint: 0.5 }, theme)).toBe(applyTint('#C00000', 0.5))
    expect(resolveColor({ theme: 4, tint: -0.5 }, theme)).toBe(applyTint('#C00000', -0.5))
    // 白色 + 正 tint 仍是白；黑色 + 负 tint 仍是黑
    expect(applyTint('#FFFFFF', 0.4)).toBe('#FFFFFF')
    expect(applyTint('#000000', -0.4)).toBe('#000000')
  })

  it('无效颜色返回 null', () => {
    expect(resolveColor(undefined, theme)).toBeNull()
    expect(resolveColor({}, theme)).toBeNull()
  })
})

describe('formatExcelNumber', () => {
  it('百分比 / 小数位 / 千分位', () => {
    expect(formatExcelNumber(0.256, '0.00%')).toBe('25.60%')
    expect(formatExcelNumber(0.5, '0%')).toBe('50%')
    expect(formatExcelNumber(1234567.891, '#,##0.00')).toBe('1,234,567.89')
    expect(formatExcelNumber(1234, '0')).toBe('1234')
  })

  it('货币符号 / 负数括号 / 负数前缀', () => {
    expect(formatExcelNumber(1234.5, '¥#,##0.00')).toBe('¥1,234.50')
    expect(formatExcelNumber(-1234.5, '#,##0.00')).toBe('-1,234.50')
    expect(formatExcelNumber(-12.3, '(0.00)')).toBe('(12.30)')
  })

  it('General / 无格式原样输出', () => {
    expect(formatExcelNumber(0.256, undefined)).toBe('0.256')
    expect(formatExcelNumber(0.256, 'General')).toBe('0.256')
  })
})

describe('formatExcelDate', () => {
  const d = new Date(2026, 11, 3, 15, 4, 5)

  it('yyyy-mm-dd hh:mm:ss 与 m/d/yy', () => {
    expect(formatExcelDate(d, 'yyyy-mm-dd hh:mm:ss')).toBe('2026-12-03 15:04:05')
    expect(formatExcelDate(d, 'm/d/yy')).toBe('12/3/26')
  })

  it('月份名与 AM/PM', () => {
    expect(formatExcelDate(d, 'yyyy年m月d日')).toBe('2026年12月3日')
    expect(formatExcelDate(d, 'h:mm AM/PM')).toBe('3:04 PM')
  })
})

describe('formatExcelValue / borderToCss', () => {
  it('数字走格式、布尔转 TRUE/FALSE、字符串原样', () => {
    expect(formatExcelValue(0.256, '0.00%')).toBe('25.60%')
    expect(formatExcelValue(true)).toBe('TRUE')
    expect(formatExcelValue('文本')).toBe('文本')
    expect(formatExcelValue(null)).toBe('')
  })

  it('边框线型映射到 CSS', () => {
    expect(borderToCss('thin')).toBe('1px solid')
    expect(borderToCss('mediumDashed')).toBe('2px dashed')
    expect(borderToCss('unknown')).toBeNull()
  })
})
