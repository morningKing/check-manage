/** AI 任务指标面板的纯格式化函数（单测覆盖，组件只做绑定）。 */
import type { AggregateResult } from '@/api/dashboard'

/** 毫秒 → 可读时长：850ms / 12.3s / 2m 5s / 1h 3m */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  const s = ms / 1000
  if (s < 10) return `${s.toFixed(1)}s`
  if (s < 60) return `${Math.round(s)}s`
  const totalMinutes = Math.floor(s / 60)
  const restSeconds = Math.round(s % 60)
  if (totalMinutes < 60) return `${totalMinutes}m ${restSeconds}s`
  return `${Math.floor(totalMinutes / 60)}h ${totalMinutes % 60}m`
}

/** 12345 → 12.3k；1234567 → 1.2M；1234567890 → 1.2B */
export function formatTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return '0'
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)}B`
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`
  if (n >= 1e4) return `${(n / 1e3).toFixed(1)}k`
  return Math.round(n).toLocaleString()
}

/** 0.8712 → 87.1%（入参是 0~1 的比率） */
export function formatPercent(rate: number, digits = 1): string {
  if (!Number.isFinite(rate) || rate <= 0) return '0%'
  // Number(...) 去掉多余的尾零：100.0% → 100%
  return `${Number((rate * 100).toFixed(digits))}%`
}

/** 美元成本：<1 美分保留 4 位，否则 2 位 */
export function formatCost(usd: number): string {
  if (!Number.isFinite(usd) || usd <= 0) return '$0'
  return usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`
}

/** 图表是否有可渲染的行/值（空态用 el-empty 占位）。 */
export function chartHasData(result?: AggregateResult | null): boolean {
  if (!result) return false
  if (result.type === 'single') return Number(result.value) !== 0
  if (result.type === 'grouped') return result.data.length > 0
  return result.data.length > 0
}
