/**
 * 数据卡片 Widget
 *
 * 支持四种显示模式：
 * - count: 显示统计数字
 * - list: 卡片列表
 * - table: 简化表格
 * - calendar: 按日期字段把记录铺到月历（首页只读，点击日期查看当天记录）
 *
 * 从 API 获取数据，支持点击跳转详情页
 */
<template>
  <el-card v-loading="loading">
    <template #header>
      <div class="card-header">
        <span>{{ title || '数据卡片' }}</span>
        <el-tag v-if="content.displayType === 'count'" type="info" size="small">
          共 {{ totalCount }} 条
        </el-tag>
      </div>
    </template>

    <!-- Count 模式: 显示统计数字 -->
    <div v-if="content.displayType === 'count'" class="count-display">
      <div class="count-number">{{ displayCount }}</div>
      <div class="count-label">{{ countLabel }}</div>
    </div>

    <!-- List 模式: 卡片列表 -->
    <div v-else-if="content.displayType === 'list'" class="list-display">
      <div
        v-for="item in displayData"
        :key="item.id"
        class="list-item"
        :class="{ clickable: content.linkToDetail }"
        @click="handleItemClick(item)"
      >
        <div class="item-title">{{ getItemTitle(item) }}</div>
        <div v-if="displayColumns.length > 1" class="item-fields">
          <span v-for="col in displayColumns.slice(1)" :key="col" class="item-field">
            <span class="field-label">{{ getFieldLabel(col) }}:</span>
            <span class="field-value">{{ formatFieldValue(item, col) }}</span>
          </span>
        </div>
      </div>
      <el-empty v-if="displayData.length === 0" description="暂无数据" :image-size="60" />
    </div>

    <!-- Table 模式: 简化表格 -->
    <el-table v-else-if="content.displayType === 'table'" :data="displayData" size="small">
      <el-table-column
        v-for="col in displayColumns"
        :key="col"
        :prop="col"
        :label="getFieldLabel(col)"
        min-width="120"
      >
        <template #default="{ row }">
          <span
            v-if="col === displayColumns[0] && content.linkToDetail"
            class="table-link"
            @click="handleItemClick(row)"
          >
            {{ formatFieldValue(row, col) }}
          </span>
          <span v-else>{{ formatFieldValue(row, col) }}</span>
        </template>
      </el-table-column>
    </el-table>
    <el-empty v-if="content.displayType === 'table' && displayData.length === 0" description="暂无数据" :image-size="60" />

    <!-- Calendar 模式: 月视图（只读） -->
    <div v-else-if="content.displayType === 'calendar'" class="calendar-display" data-test="data-card-calendar">
      <el-empty
        v-if="!calendarReady"
        description="请先在区块设置中选择日期字段（日期/日期时间）"
        :image-size="50"
      />
      <el-empty
        v-else-if="calendarDenied"
        description="没有该数据页的查看权限"
        :image-size="50"
      />
      <CalendarView
        v-else
        ref="calendarRef"
        :data="rawData"
        :fields="calendarFields"
        :config="calendarConfig"
        :editable="false"
        :height="420"
        :show-view-toggle="false"
        @card-click="handleItemClick"
        @date-click="openDayDialog"
        @range-change="onCalendarRangeChange"
      />
    </div>

    <el-dialog
      v-model="dayDialogVisible"
      :title="dayDialogTitle"
      width="460px"
      append-to-body
      data-test="data-card-day-dialog"
    >
      <div v-if="dayRecords.length" class="day-list">
        <div
          v-for="item in dayRecords"
          :key="item.id"
          class="day-item"
          :class="{ clickable: content.linkToDetail }"
          @click="handleItemClick(item)"
        >
          <span v-if="dayTime(item)" class="day-item__time">{{ dayTime(item) }}</span>
          <span class="day-item__title">{{ getItemTitle(item) }}</span>
        </div>
      </div>
      <el-empty v-else description="当天暂无记录" :image-size="50" />
    </el-dialog>
  </el-card>
</template>

<script setup lang="ts">
import { ref, computed, onActivated, onMounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { usePageConfigStore } from '@/stores'
import { useMenuStore } from '@/stores/menu'
import { useJumpNavigationStore } from '@/stores/jumpNavigation'
import CalendarView from '@/components/common/CalendarView.vue'
import { get } from '@/utils/request'
import type { WidgetContentMap, DynamicRecord, CalendarConfig, FieldConfig } from '@/types'
import {
  buildCalendarQuery, dayTimeLabel, formatLocalDayKey, groupRecordsByDay,
} from './calendarData'

const props = defineProps<{
  content: WidgetContentMap['data-card']
  title?: string
}>()

const router = useRouter()
const pageConfigStore = usePageConfigStore()
const menuStore = useMenuStore()
const jumpStore = useJumpNavigationStore()

// 数据状态
const loading = ref(false)
const rawData = ref<DynamicRecord[]>([])
const totalCount = ref(0)
const calendarDenied = ref(false)
const calendarRange = ref<{ start: Date; end: Date } | null>(null)
const calendarRef = ref<{ getApi: () => any } | null>(null)
const dayDialogVisible = ref(false)
const selectedDayKey = ref('')

// 计算属性
const dataSource = computed(() => props.content.dataSource)
const displayColumns = computed(() => props.content.columns || [])

// 显示数量（count 模式）
const displayCount = computed(() => totalCount.value)

// 统计标签
const countLabel = computed(() => {
  const collection = dataSource.value.collection
  // pageConfig id 格式为 page-{collection}
  const pageConfig = pageConfigStore.pageConfigs.find(
    (c) => c.id === `page-${collection}`
  )
  return pageConfig?.name || '记录'
})

// 显示数据（list/table 模式）
const displayData = computed(() => {
  const limit = dataSource.value.limit || 10
  return rawData.value.slice(0, limit)
})

// ---- 日历视图 ----

const calendarFields = computed<FieldConfig[]>(() => {
  const collection = dataSource.value.collection
  if (!collection) return []
  return pageConfigStore.pageConfigs.find(
    (c) => c.id === `page-${collection}`
  )?.fields || []
})

const calendarDateField = computed(() => props.content.calendarDateField || '')

/** 标题字段：配置值 > 首个文本类字段 > 首个显示字段 > id */
const calendarTitleField = computed(() => {
  if (props.content.titleField) return props.content.titleField
  const f = calendarFields.value.find((x) =>
    ['text', 'textarea', 'autoSequence', 'compositeText'].includes(x.controlType))
  return f?.fieldName || displayColumns.value[0] || 'id'
})

const calendarConfig = computed<CalendarConfig>(() => ({
  dateField: calendarDateField.value,
  cardTitle: calendarTitleField.value,
  defaultMode: 'month',
}))

const calendarReady = computed(() =>
  !!dataSource.value.collection
  && !!calendarDateField.value
  && calendarFields.value.some((f) =>
    f.fieldName === calendarDateField.value
    && ['date', 'datetime'].includes(f.controlType)))

const dayRecords = computed(() =>
  groupRecordsByDay(rawData.value, calendarDateField.value)[selectedDayKey.value] || [])

const dayDialogTitle = computed(() =>
  selectedDayKey.value ? `${selectedDayKey.value} 的记录` : '当天记录')

/**
 * 获取字段标签
 */
function getFieldLabel(fieldName: string): string {
  const collection = dataSource.value.collection
  const pageConfig = pageConfigStore.pageConfigs.find(
    (c) => c.id === `page-${collection}`
  )
  if (!pageConfig) return fieldName
  const field = pageConfig.fields.find((f) => f.fieldName === fieldName)
  return field?.label || fieldName
}

/**
 * 获取列表项标题
 */
function getItemTitle(item: DynamicRecord): string {
  const titleField = calendarTitleField.value
  return formatFieldValue(item, titleField)
}

/**
 * 格式化字段值
 */
function formatFieldValue(item: DynamicRecord, fieldName: string): string {
  const value = item[fieldName]
  if (value === null || value === undefined) return ''
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function dayTime(item: DynamicRecord): string {
  return dayTimeLabel(item[calendarDateField.value])
}

function openDayDialog(date: Date) {
  selectedDayKey.value = formatLocalDayKey(date)
  dayDialogVisible.value = true
}

/**
 * 点击记录 → 跳到对应数据页并定位/高亮该行。
 * 既有的 `/dynamic/:collection` 路由不存在，统一走「菜单 + jump store」。
 */
async function handleItemClick(item: DynamicRecord) {
  if (!props.content.linkToDetail) return
  const collection = dataSource.value.collection
  if (!collection || !item?.id) return
  // 菜单可能尚未加载（首页直达场景）
  if (menuStore.menuList.length === 0) {
    try { await menuStore.fetchMenus() } catch { /* non-fatal */ }
  }
  const targetMenu = menuStore.menuList.find((m) => m.pageId === `page-${collection}`)
  if (!targetMenu?.path) {
    ElMessage.warning('未找到对应数据页，无法跳转')
    return
  }
  jumpStore.setJump({
    targetCollection: collection,
    targetRecordId: item.id,
    jumpType: 'reference',
    sourcePageId: '',
  })
  router.push({ path: targetMenu.path })
  dayDialogVisible.value = false
}

function onCalendarRangeChange(range: { start: Date; end: Date }) {
  const prev = calendarRange.value
  // FullCalendar 初始渲染偶尔连发两次相同范围——同范围去重，避免重复请求
  if (prev
    && prev.start.getTime() === range.start.getTime()
    && prev.end.getTime() === range.end.getTime()) return
  calendarRange.value = range
  void fetchData()
}

/**
 * 从 API 获取数据。
 * 日历模式按可视月份范围拉取（pageSize 1000），不再受「显示数量」限制。
 */
async function fetchData() {
  const collection = dataSource.value.collection
  if (!collection) {
    rawData.value = []
    totalCount.value = 0
    return
  }
  const isCalendar = props.content.displayType === 'calendar'
  if (isCalendar && (!calendarReady.value || !calendarRange.value)) {
    rawData.value = []
    totalCount.value = 0
    return
  }
  loading.value = true
  calendarDenied.value = false
  try {
    const params: Record<string, any> = {}
    let q: Record<string, any> | undefined

    if (isCalendar) {
      const range = calendarRange.value!
      q = buildCalendarQuery(
        dataSource.value.filter, calendarDateField.value, range.start, range.end)
      params.pageSize = 1000
    } else {
      params.pageSize = dataSource.value.limit || 100
      q = dataSource.value.filter
    }

    // 添加 branchId 参数
    if (dataSource.value.branchId) {
      params.branchId = dataSource.value.branchId
    }
    if (q && Object.keys(q).length) params.q = JSON.stringify(q)

    const response = await get<{ data: DynamicRecord[]; total: number }>(
      `/${collection}`,
      params,
      { silent: true },
    )

    rawData.value = response.data || []
    totalCount.value = response.total || 0
  } catch (error: any) {
    rawData.value = []
    totalCount.value = 0
    if (error?.response?.status === 403) {
      calendarDenied.value = true
    } else {
      console.error('获取数据卡片数据失败:', error)
    }
  } finally {
    loading.value = false
  }
}

// 初始化：日历模式等 CalendarView 首次 datesSet 再拉当月数据
onMounted(() => {
  if (props.content.displayType !== 'calendar') void fetchData()
})

// 首页 keep-alive：重新激活时修正日历尺寸（隐藏时挂载会量到 0 宽）
onActivated(() => {
  calendarRef.value?.getApi?.()?.updateSize?.()
})

// 设置页修改后回到首页：重新拉取（此前只有 mounted 拉一次）
watch(() => props.content, () => {
  if (props.content.displayType === 'calendar') {
    const view = calendarRef.value?.getApi?.()?.view
    if (view?.activeStart && view?.activeEnd) {
      calendarRange.value = { start: view.activeStart, end: view.activeEnd }
      void fetchData()
    }
    // 否则等 CalendarView 挂载后的 datesSet
  } else {
    void fetchData()
  }
}, { deep: true })
</script>

<style scoped lang="scss">
.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-weight: 600;
}

.count-display {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 24px 0;

  .count-number {
    font-size: 48px;
    font-weight: 600;
    color: #409eff;
    line-height: 1.2;
  }

  .count-label {
    font-size: 14px;
    color: #909399;
    margin-top: 8px;
  }
}

.list-display {
  display: flex;
  flex-direction: column;
  gap: 12px;

  .list-item {
    padding: 12px 16px;
    background-color: #f5f7fa;
    border-radius: 8px;
    transition: all 0.3s ease;

    &.clickable {
      cursor: pointer;

      &:hover {
        background-color: #ecf5ff;
        transform: translateX(4px);
      }
    }

    .item-title {
      font-size: 14px;
      font-weight: 500;
      color: #303133;
    }

    .item-fields {
      margin-top: 8px;
      display: flex;
      flex-wrap: wrap;
      gap: 8px;

      .item-field {
        font-size: 12px;
        color: #606266;

        .field-label {
          color: #909399;
        }

        .field-value {
          margin-left: 4px;
        }
      }
    }
  }
}

.table-link {
  color: #409eff;
  cursor: pointer;

  &:hover {
    text-decoration: underline;
  }
}

/* ==================== 日历视图 ==================== */

.calendar-display {
  min-height: 420px;
}

/* 当天记录弹窗 */
.day-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 50vh;
  overflow-y: auto;
}

.day-item {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
  font-size: 13px;
  color: var(--el-text-color-regular);

  &.clickable {
    cursor: pointer;

    &:hover {
      background: var(--el-color-primary-light-9);
      color: var(--el-color-primary);
    }
  }
}

.day-item__time {
  flex: none;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}

.day-item__title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
