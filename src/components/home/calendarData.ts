/** 数据卡片日历视图的纯数据工具（月份范围查询 + 按本地日期分组）。 */
import type { DynamicRecord } from '@/types'

/** Date → 本地 YYYY-MM-DD（日历格子的日键）。 */
export function formatLocalDayKey(date: Date): string {
  const p = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())}`
}

/**
 * 记录日期值 → 本地日键。
 *
 * 值格式来自数据页字段：
 * - `date`：`YYYY-MM-DD`（直接取日期段，避免 new Date 按 UTC 解析导致偏一天）
 * - `datetime`：`YYYY-MM-DD HH:mm:ss` 或无时区的 `YYYY-MM-DDTHH:mm:ss`（墙钟，取日期段）
 * - 系统时间/带时区 ISO：按本地时区换算日期
 */
export function dayKeyFromValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return ''
  if (typeof value === 'number') {
    const d = new Date(value)
    return Number.isNaN(d.getTime()) ? '' : formatLocalDayKey(d)
  }
  const s = String(value).trim()
  if (!s) return ''
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return s
  const hasTime = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(s)
  const hasZone = /([zZ]|[+-]\d{2}:?\d{2})$/.test(s)
  if (hasTime && !hasZone) return s.slice(0, 10)
  const d = new Date(s)
  if (!Number.isNaN(d.getTime())) return formatLocalDayKey(d)
  return /^\d{4}-\d{2}-\d{2}/.test(s) ? s.slice(0, 10) : ''
}

/** 记录时间（HH:mm），date-only 值返回空串。 */
export function dayTimeLabel(value: unknown): string {
  if (value === null || value === undefined) return ''
  const s = String(value).trim()
  if (!s || /^\d{4}-\d{2}-\d{2}$/.test(s)) return ''
  const hasTime = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(s)
  const hasZone = /([zZ]|[+-]\d{2}:?\d{2})$/.test(s)
  // 无时区 datetime 是本地墙钟，直接取时分；带 Z/偏移的按本地时区换算
  if (hasTime && !hasZone) {
    const m = s.match(/[ T](\d{2}:\d{2})/)
    return m ? m[1] : ''
  }
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}`
}

/** 记录按日键分组；无有效日期的记录丢弃。 */
export function groupRecordsByDay(
  records: DynamicRecord[] | null | undefined,
  dateField: string,
): Record<string, DynamicRecord[]> {
  const out: Record<string, DynamicRecord[]> = {}
  if (!dateField || !records?.length) return out
  for (const r of records) {
    const key = dayKeyFromValue(r[dateField])
    if (!key) continue
    ;(out[key] ?? (out[key] = [])).push(r)
  }
  return out
}

/**
 * 合并「用户配置的过滤条件」与「可视月份日期范围」。
 *
 * 动态数据接口的 `q` 支持 Mongo 风格 `$gte/$lt` 与 `$and`；日期值按文本比较，
 * 数据页的 date/datetime 都是日期在前的定长格式，字典序即时间序。
 * start/end 用本地日键（FullCalendar 的 end 为排他边界）。
 */
export function buildCalendarQuery(
  filter: Record<string, any> | undefined | null,
  dateField: string,
  start: Date,
  end: Date,
): Record<string, any> {
  const base = filter && Object.keys(filter).length ? filter : null
  if (!dateField) return base || {}
  const range = {
    [dateField]: { $gte: formatLocalDayKey(start), $lt: formatLocalDayKey(end) },
  }
  return base ? { $and: [base, range] } : range
}
