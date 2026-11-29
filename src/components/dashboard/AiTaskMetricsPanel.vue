<template>
  <section class="ai-metrics" data-test="ai-metrics-panel" v-loading="loading && !payload">
    <div class="ai-metrics__header">
      <div class="ai-metrics__title">
        <el-icon><TrendCharts /></el-icon>
        <span>AI 任务指标</span>
        <el-tooltip placement="bottom-start" :show-after="200">
          <template #content>
            <div class="ai-metrics__tip">{{ payload?.meta.scopeNote || '统计批任务 / 定时巡检 / API 批 / 行内动作子会话。' }}</div>
            <div class="ai-metrics__tip">{{ payload?.meta.tokenNote || '输入 Token 为单回合峰值，非跨回合累加。' }}</div>
          </template>
          <el-icon class="ai-metrics__info" data-test="ai-metrics-info"><InfoFilled /></el-icon>
        </el-tooltip>
      </div>
      <div class="ai-metrics__actions">
        <el-radio-group v-model="days" size="small" data-test="ai-metrics-range">
          <el-radio-button :value="7">7 天</el-radio-button>
          <el-radio-button :value="30">30 天</el-radio-button>
          <el-radio-button :value="90">90 天</el-radio-button>
        </el-radio-group>
        <span v-if="lastUpdated" class="ai-metrics__updated" data-test="ai-metrics-updated">
          更新于 {{ lastUpdated }}
        </span>
        <el-button size="small" :loading="loading" data-test="ai-metrics-refresh" @click="reload">
          <el-icon><Refresh /></el-icon>
        </el-button>
      </div>
    </div>

    <el-alert v-if="error" class="ai-metrics__error" type="warning" show-icon
              :closable="false" :title="error" data-test="ai-metrics-error" />

    <template v-if="payload">
      <div class="ai-metrics__kpis">
        <div v-for="card in kpiCards" :key="card.label" class="ai-kpi" data-test="ai-kpi">
          <div class="ai-kpi__label">{{ card.label }}</div>
          <div class="ai-kpi__value">{{ card.value }}</div>
          <div class="ai-kpi__sub" :title="card.sub">{{ card.sub }}</div>
        </div>
      </div>

      <div class="ai-metrics__charts">
        <div class="ai-chart ai-chart--span8">
          <div class="ai-chart__title">
            任务趋势 <span class="ai-chart__hint">新增 / 完成 / 失败</span>
          </div>
          <div class="ai-chart__body">
            <ChartRenderer v-if="chartHasData(charts.taskTrend)" type="line" :result="charts.taskTrend" />
            <el-empty v-else :image-size="34" description="暂无数据" />
          </div>
        </div>

        <div class="ai-chart ai-chart--span4">
          <div class="ai-chart__title">状态分布</div>
          <div class="ai-chart__body">
            <ChartRenderer v-if="chartHasData(charts.statusDist)" type="ring"
                           :result="charts.statusDist" metric-key="任务数" />
            <el-empty v-else :image-size="34" description="暂无数据" />
          </div>
        </div>

        <div class="ai-chart ai-chart--span4">
          <div class="ai-chart__title">
            耗时趋势 <span class="ai-chart__hint">秒</span>
          </div>
          <div class="ai-chart__body">
            <ChartRenderer v-if="chartHasData(charts.durationTrend)" type="line"
                           :result="charts.durationTrend" />
            <el-empty v-else :image-size="34" description="暂无数据" />
          </div>
        </div>

        <div class="ai-chart ai-chart--span4">
          <div class="ai-chart__title">
            Token 趋势 <span class="ai-chart__hint">输入峰值 / 输出</span>
          </div>
          <div class="ai-chart__body">
            <ChartRenderer v-if="chartHasData(charts.tokenTrend)" type="area"
                           :result="charts.tokenTrend" />
            <el-empty v-else :image-size="34" description="暂无数据" />
          </div>
        </div>

        <div class="ai-chart ai-chart--span4">
          <div class="ai-chart__title">
            模型分布 <span class="ai-chart__hint">任务数 / 完成</span>
          </div>
          <div class="ai-chart__body">
            <ChartRenderer v-if="chartHasData(charts.modelDist)" type="bar"
                           :result="charts.modelDist" />
            <el-empty v-else :image-size="34" description="暂无数据" />
          </div>
        </div>

        <div class="ai-chart ai-chart--span6">
          <div class="ai-chart__title">
            工具调用 Top 10 <span class="ai-chart__hint">调用 / 出错</span>
          </div>
          <div class="ai-chart__body">
            <ChartRenderer v-if="chartHasData(charts.toolTop)" type="bar"
                           :result="charts.toolTop" />
            <el-empty v-else :image-size="34" description="暂无数据" />
          </div>
        </div>

        <div class="ai-chart ai-chart--span6">
          <div class="ai-chart__title">
            失败原因 Top 8 <span class="ai-chart__hint">按失败 attempt 统计</span>
          </div>
          <div class="ai-chart__body">
            <ChartRenderer v-if="chartHasData(charts.failureTop)" type="bar"
                           :result="charts.failureTop" metric-key="次数" />
            <el-empty v-else :image-size="34" description="暂无数据" />
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
/**
 * 仪表盘内置区「AI 任务指标」。
 *
 * 固定展示（不写入 dashboard.layout、不可编辑/删除），数据来自
 * `/ai/chat/admin/metrics/overview`；后端直接返回 AggregateResult 形状，
 * 这里只做 KPI 文案与图卡布局，所有图形复用 ChartRenderer。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { InfoFilled, Refresh, TrendCharts } from '@element-plus/icons-vue'
import { getStorage, setStorage, STORAGE_KEYS } from '@/utils/storage'
import type { AggregateResult } from '@/api/dashboard'
import {
  getAiTaskMetrics, type AiTaskMetricsCharts, type AiTaskMetricsPayload,
} from '@/api/aiTaskMetrics'
import ChartRenderer from './ChartRenderer.vue'
import {
  chartHasData, formatCost, formatDuration, formatPercent, formatTokens,
} from './aiTaskMetricsFormat'

const ALLOWED_DAYS = [7, 30, 90]
const storedDays = Number(getStorage<number>(STORAGE_KEYS.AI_TASK_METRICS_RANGE, 30))
const days = ref(ALLOWED_DAYS.includes(storedDays) ? storedDays : 30)

const payload = ref<AiTaskMetricsPayload | null>(null)
const loading = ref(false)
const error = ref('')

const lastUpdated = computed(() => {
  const iso = payload.value?.generatedAt
  if (!iso) return ''
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString('zh-CN', { hour12: false })
})

const kpiCards = computed(() => {
  const k = payload.value?.kpis
  if (!k) return []
  const terminal = k.completed + k.failed
  return [
    {
      label: '任务总数',
      value: k.total.toLocaleString(),
      sub: `完成 ${k.completed} · 失败 ${k.failed}`,
    },
    {
      label: '今日新增',
      value: k.today.toLocaleString(),
      sub: `近 ${days.value} 天窗口`,
    },
    {
      label: '成功率',
      value: formatPercent(k.successRate),
      sub: `${k.completed} / ${terminal} 终端任务`,
    },
    {
      label: '运行中',
      value: String(k.running),
      sub: `排队 ${k.pending} · 暂停 ${k.paused}`,
    },
    {
      label: '平均耗时',
      value: formatDuration(k.avgDurationMs),
      sub: `P95 ${formatDuration(k.p95DurationMs)}`,
    },
    {
      label: 'Token 消耗',
      value: formatTokens(k.tokensInput + k.tokensOutput),
      sub: `成本 ${formatCost(k.cost)}`,
    },
  ]
})

const EMPTY_CHARTS: AiTaskMetricsCharts = {
  taskTrend: { type: 'grouped', data: [] } as AggregateResult,
  statusDist: { type: 'grouped', data: [] } as AggregateResult,
  durationTrend: { type: 'grouped', data: [] } as AggregateResult,
  tokenTrend: { type: 'grouped', data: [] } as AggregateResult,
  modelDist: { type: 'grouped', data: [] } as AggregateResult,
  toolTop: { type: 'grouped', data: [] } as AggregateResult,
  failureTop: { type: 'grouped', data: [] } as AggregateResult,
}

const charts = computed(() => payload.value?.charts ?? EMPTY_CHARTS)

async function reload() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    payload.value = await getAiTaskMetrics(days.value)
  } catch {
    error.value = 'AI 任务指标加载失败，请稍后重试'
  } finally {
    loading.value = false
  }
}

watch(days, (value) => {
  setStorage(STORAGE_KEYS.AI_TASK_METRICS_RANGE, value)
  void reload()
})

onMounted(() => { void reload() })

defineExpose({ reload })
</script>

<style scoped>
.ai-metrics {
  margin-bottom: 16px;
  padding: 12px 14px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 10px;
  background: var(--el-bg-color);
}

.ai-metrics__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.ai-metrics__title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 15px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.ai-metrics__title .el-icon {
  color: var(--el-color-primary);
}

.ai-metrics__info {
  color: var(--el-text-color-secondary);
  cursor: help;
  font-size: 14px;
}

.ai-metrics__tip {
  max-width: 340px;
  line-height: 1.5;
  font-size: 12px;
}

.ai-metrics__actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.ai-metrics__updated {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ai-metrics__error {
  margin-bottom: 12px;
}

.ai-metrics__kpis {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}

.ai-kpi {
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
  min-width: 0;
}

.ai-kpi__label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-bottom: 4px;
}

.ai-kpi__value {
  font-size: 22px;
  font-weight: 700;
  line-height: 1.2;
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
}

.ai-kpi__sub {
  margin-top: 2px;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ai-metrics__charts {
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: 10px;
}

.ai-chart {
  min-width: 0;
  padding: 8px 10px;
  border: 1px solid var(--el-border-color-extra-light);
  border-radius: 8px;
}

.ai-chart--span8 { grid-column: span 8; }
.ai-chart--span6 { grid-column: span 6; }
.ai-chart--span4 { grid-column: span 4; }

.ai-chart__title {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-regular);
  margin-bottom: 4px;
}

.ai-chart__hint {
  margin-left: 6px;
  font-size: 11px;
  font-weight: 400;
  color: var(--el-text-color-secondary);
}

.ai-chart__body {
  height: 220px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.ai-chart__body > .chart-renderer {
  flex: 1;
}

@media (max-width: 1400px) {
  .ai-metrics__kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}

@media (max-width: 1100px) {
  .ai-chart--span8,
  .ai-chart--span6,
  .ai-chart--span4 { grid-column: span 12; }
}

@media (max-width: 720px) {
  .ai-metrics__kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
