/** AI 任务指标（仪表盘内置区）API 与响应类型。 */
import { get } from '@/utils/request'
import type { AggregateResult } from '@/api/dashboard'

export interface AiTaskMetricsKpis {
  total: number
  today: number
  /** 0~1 */
  successRate: number
  completed: number
  failed: number
  running: number
  pending: number
  paused: number
  avgDurationMs: number
  p50DurationMs: number
  p95DurationMs: number
  tokensInput: number
  tokensOutput: number
  cost: number
}

/** 后端直接返回 AggregateResult 形状，前端零转换交给 ChartRenderer。 */
export interface AiTaskMetricsCharts {
  taskTrend: AggregateResult
  statusDist: AggregateResult
  durationTrend: AggregateResult
  tokenTrend: AggregateResult
  modelDist: AggregateResult
  toolTop: AggregateResult
  failureTop: AggregateResult
}

export interface AiTaskMetricsPayload {
  generatedAt: string
  days: number
  kpis: AiTaskMetricsKpis
  charts: AiTaskMetricsCharts
  meta: { scopeNote: string; tokenNote: string }
}

/**
 * 拉取 AI 任务指标。silent=true：面板内联展示错误，不弹全局 toast
 * （仪表盘刷新不应因指标接口短暂失败弹窗）。
 */
export function getAiTaskMetrics(days: number) {
  return get<AiTaskMetricsPayload>('/ai/chat/admin/metrics/overview',
    { days }, { silent: true })
}
