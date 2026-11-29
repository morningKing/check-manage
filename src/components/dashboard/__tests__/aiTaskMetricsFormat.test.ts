/** AI 任务指标格式化函数测试（面板 KPI 展示口径）。 */
import { describe, it, expect } from 'vitest'
import {
  chartHasData, formatCost, formatDuration, formatPercent, formatTokens,
} from '../aiTaskMetricsFormat'

describe('formatDuration', () => {
  it('空值/0 显示占位符', () => {
    expect(formatDuration(0)).toBe('—')
    expect(formatDuration(-1)).toBe('—')
    expect(formatDuration(Number.NaN)).toBe('—')
  })

  it('毫秒级', () => {
    expect(formatDuration(850)).toBe('850ms')
  })

  it('秒级（<10s 保留一位小数）', () => {
    expect(formatDuration(1234)).toBe('1.2s')
    expect(formatDuration(12_300)).toBe('12s')
    expect(formatDuration(59_000)).toBe('59s')
  })

  it('分钟/小时', () => {
    expect(formatDuration(125_000)).toBe('2m 5s')
    expect(formatDuration(3_780_000)).toBe('1h 3m')
  })
})

describe('formatTokens', () => {
  it('小数值原样、千位分隔', () => {
    expect(formatTokens(0)).toBe('0')
    expect(formatTokens(999)).toBe('999')
    expect(formatTokens(1234)).toBe('1,234')
  })

  it('k / M / B 缩写', () => {
    expect(formatTokens(12_345)).toBe('12.3k')
    expect(formatTokens(1_234_567)).toBe('1.2M')
    expect(formatTokens(1_234_567_890)).toBe('1.2B')
  })
})

describe('formatPercent', () => {
  it('0~1 比率转百分比', () => {
    expect(formatPercent(0)).toBe('0%')
    expect(formatPercent(0.8712)).toBe('87.1%')
    expect(formatPercent(1)).toBe('100%')
  })
})

describe('formatCost', () => {
  it('美元展示', () => {
    expect(formatCost(0)).toBe('$0')
    expect(formatCost(0.0115)).toBe('$0.01')
    expect(formatCost(0.0012)).toBe('$0.0012')
  })
})

describe('chartHasData', () => {
  it('空结果/全零 single 视为无数据', () => {
    expect(chartHasData(null)).toBe(false)
    expect(chartHasData({ type: 'single', value: 0 })).toBe(false)
    expect(chartHasData({ type: 'single', value: 3 })).toBe(true)
  })

  it('grouped 只要有行就可渲染（趋势图允许全零平线）', () => {
    expect(chartHasData({ type: 'grouped', data: [] })).toBe(false)
    expect(chartHasData({
      type: 'grouped',
      data: [{ key: '11-01', value: 0, metrics: { 新增: 0 } }],
    })).toBe(true)
  })
})
