/** 数据卡片日历视图：日期解析/分组/月份范围查询。 */
import { describe, it, expect } from 'vitest'
import {
  buildCalendarQuery, dayKeyFromValue, dayTimeLabel, formatLocalDayKey,
  groupRecordsByDay,
} from '../calendarData'
import type { DynamicRecord } from '@/types'

const rec = (id: string, extra: Record<string, any> = {}): DynamicRecord =>
  ({ id, ...extra } as DynamicRecord)

describe('dayKeyFromValue', () => {
  it('date-only 直接取日期段（不做 UTC 解析）', () => {
    expect(dayKeyFromValue('2026-11-05')).toBe('2026-11-05')
  })

  it('无时区 datetime（空格 / T 分隔）按墙钟取日期', () => {
    expect(dayKeyFromValue('2026-11-05 23:30:00')).toBe('2026-11-05')
    expect(dayKeyFromValue('2026-11-05T01:02:03')).toBe('2026-11-05')
  })

  it('带时区 ISO 按本地时区换算', () => {
    const iso = '2026-11-05T23:30:00Z'
    expect(dayKeyFromValue(iso)).toBe(formatLocalDayKey(new Date(iso)))
  })

  it('空值/非法值返回空串', () => {
    expect(dayKeyFromValue(null)).toBe('')
    expect(dayKeyFromValue('')).toBe('')
    expect(dayKeyFromValue('not-a-date')).toBe('')
  })
})

describe('dayTimeLabel', () => {
  it('datetime 提取 HH:mm；date-only 返回空', () => {
    expect(dayTimeLabel('2026-11-05 09:07:00')).toBe('09:07')
    expect(dayTimeLabel('2026-11-05T21:30:00')).toBe('21:30')
    expect(dayTimeLabel('2026-11-05')).toBe('')
  })

  it('带 Z 的时间按本地时区换算（与日历事件时间一致）', () => {
    const iso = '2026-11-05T09:07:00Z'
    const d = new Date(iso)
    const p = (n: number) => String(n).padStart(2, '0')
    expect(dayTimeLabel(iso)).toBe(`${p(d.getHours())}:${p(d.getMinutes())}`)
  })
})

describe('groupRecordsByDay', () => {
  it('按日期分组，无有效日期的记录丢弃', () => {
    const records = [
      rec('a', { publishDate: '2026-11-05' }),
      rec('b', { publishDate: '2026-11-05' }),
      rec('c', { publishDate: '2026-11-06 08:00:00' }),
      rec('d', { publishDate: '' }),
      rec('e', {}),
    ]
    const grouped = groupRecordsByDay(records, 'publishDate')
    expect(Object.keys(grouped).sort()).toEqual(['2026-11-05', '2026-11-06'])
    expect(grouped['2026-11-05'].map(r => r.id)).toEqual(['a', 'b'])
    expect(grouped['2026-11-06'].map(r => r.id)).toEqual(['c'])
  })

  it('缺 dateField 或空数组返回空对象', () => {
    expect(groupRecordsByDay([rec('a', { d: '2026-11-05' })], '')).toEqual({})
    expect(groupRecordsByDay([], 'd')).toEqual({})
    expect(groupRecordsByDay(null, 'd')).toEqual({})
  })
})

describe('buildCalendarQuery', () => {
  const start = new Date(2026, 10, 1)   // 2026-11-01
  const end = new Date(2026, 11, 1)     // 2026-12-01（排他）

  it('无额外过滤 → 直接返回日期范围', () => {
    expect(buildCalendarQuery({}, 'publishDate', start, end)).toEqual({
      publishDate: { $gte: '2026-11-01', $lt: '2026-12-01' },
    })
  })

  it('已有过滤条件 → 用 $and 合并，不覆盖原条件', () => {
    const q = buildCalendarQuery({ status: 'published' }, 'publishDate', start, end)
    expect(q).toEqual({
      $and: [
        { status: 'published' },
        { publishDate: { $gte: '2026-11-01', $lt: '2026-12-01' } },
      ],
    })
  })

  it('未选日期字段 → 仅返回原过滤条件', () => {
    expect(buildCalendarQuery({ status: 'x' }, '', start, end))
      .toEqual({ status: 'x' })
    expect(buildCalendarQuery(undefined, '', start, end)).toEqual({})
  })
})
