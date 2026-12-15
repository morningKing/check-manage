import { defineStore } from 'pinia'
import { ref } from 'vue'
import * as api from '@/api/aiChatBatches'
import { BatchEventStream } from '@/api/batchEvents'
import type {
  AiChatBatch, AiChatBatchDetail, AiChatBatchSession,
} from '@/types/aiChatBatch'

// partial（部分失败）也是终态：全部子任务已到终态，轮询可以停止
const TERMINAL_STATUSES = new Set(['completed', 'failed', 'partial'])
const DETAIL_POLL_MS = 5000
const LIST_POLL_MS = 10000

export const useAiChatBatchesStore = defineStore('aiChatBatches', () => {
  const items = ref<AiChatBatch[]>([])
  const activeBatch = ref<AiChatBatch | null>(null)
  const activeSessions = ref<AiChatBatchSession[]>([])
  const polling = ref(false)
  const listPolling = ref(false)

  let detailTimer: ReturnType<typeof setTimeout> | null = null
  let listTimer: ReturnType<typeof setTimeout> | null = null

  async function fetchList() {
    const { items: rows } = await api.listBatches()
    // 内容未变时跳过赋值：10s 轮询 + SSE 防抖刷新都会走这里，无差别替换
    // items 让 AiChatView（3100 行单组件）整树重渲染——实测每次 ~2.2s 主线程
    // 冻结，徽标/错误卡等实时 UI 被系统性推迟（R2 e2e 复测定位）。
    if (JSON.stringify(rows) === JSON.stringify(items.value)) return
    items.value = rows
  }

  function startListPolling() {
    if (listPolling.value) return
    listPolling.value = true
    const tick = async () => {
      if (!listPolling.value) return
      try { await fetchList() } catch { /* swallow during polling */ }
      // 每轮 tick 后按最新列表重建订阅（当页非终态集合会变化）
      subscribeListEvents()
      listTimer = setTimeout(tick, LIST_POLL_MS)
    }
    listTimer = setTimeout(tick, LIST_POLL_MS)
  }

  function stopListPolling() {
    listPolling.value = false
    if (listTimer) { clearTimeout(listTimer); listTimer = null }
    unsubscribeListEvents()
  }

  // 列表级 SSE（P3-M11）：订阅当页非终态批次的事件，收到即防抖刷新列表；
  // 10s 轮询保留为降级路径。
  let listES: BatchEventStream | null = null
  let listRefreshTimer: ReturnType<typeof setTimeout> | null = null
  // 当前 listES 打开时的 ids 快照（排序后）。10s 轮询每轮 tick 都会走到
  // 订阅函数：ids 集合未变时必须复用连接——原先每轮 close+open，后端每次
  // 重建连接（新 waitress 线程 + 归属查询），是生产请求风暴源之一。
  let listIds: string[] = []

  function subscribeListEvents() {
    const active = items.value
      .filter(b => !TERMINAL_STATUSES.has(b.status))
      .map(b => b.id)
      .slice(0, 20)  // 后端 ids 上限 20
    const nextIds = [...active].sort()
    const unchanged = listES !== null
      && nextIds.length === listIds.length
      && nextIds.every((id, i) => id === listIds[i])
    if (unchanged) return
    listES?.close()
    listIds = nextIds
    if (!active.length) { listES = null; return }
    listES = new BatchEventStream(active, {
      onEvent: () => {
        // 防抖：3s 内合并多次事件为一次 fetchList
        if (listRefreshTimer) return
        listRefreshTimer = setTimeout(async () => {
          listRefreshTimer = null
          try { await fetchList() } catch { /* swallow */ }
        }, 3000)
      },
      onDone: () => {},
      onError: () => { /* 降级轮询已在运行 */ },
    })
    listES.open()
  }

  function unsubscribeListEvents() {
    listES?.close()
    listES = null
    listIds = []
    if (listRefreshTimer) { clearTimeout(listRefreshTimer); listRefreshTimer = null }
  }

  async function selectBatch(id: string) {
    const detail = await api.getBatch(id)
    applyDetail(detail)
    if (!TERMINAL_STATUSES.has(detail.batch.status)) {
      startDetailPolling(id)
      watchBatchEvents(id)
    } else {
      stopBatchEvents()
    }
  }

  // 批任务事件流（P1 §7.2，缺口补齐 4.1）：SSE 帧到达即拉详情——把"状态
  // 可见延迟"从轮询间隔降到秒级；detail polling 保留为降级路径。
  let sseStream: BatchEventStream | null = null
  function watchBatchEvents(batchId: string) {
    try {
      sseStream?.close()
      sseStream = new BatchEventStream([batchId], {
        onEvent: (bid) => { void _applyRunningDetail(bid) },
        onDone: (bid) => { void _applyRunningDetail(bid) },
      })
      sseStream.open()
    } catch { /* SSE 不可用 → 既有轮询兜底 */ }
  }
  function stopBatchEvents() {
    sseStream?.close()
    sseStream = null
  }

  // 搜索结果直开（批任务搜索 Spec §8.2）：命中的子会话所属批次可能不在当前
  // 列表分页里，先按 id 拉详情把批次补进列表（分组头可见、可展开），再走
  // 常规 selectBatch。不依赖批次已存在于 items。
  async function ensureBatchInList(id: string) {
    if (items.value.some(b => b.id === id)) return
    const detail = await api.getBatch(id)
    items.value = [detail.batch, ...items.value.filter(b => b.id !== id)]
  }

  function applyDetail(detail: AiChatBatchDetail) {
    activeBatch.value = detail.batch
    activeSessions.value = detail.sessions
  }

  function startDetailPolling(id: string) {
    stopDetailPolling()
    polling.value = true
    const tick = async () => {
      if (!polling.value) return
      try {
        const detail = await api.getBatch(id)
        applyDetail(detail)
        if (TERMINAL_STATUSES.has(detail.batch.status)) {
          stopDetailPolling()
          return
        }
      } catch { /* swallow */ }
      detailTimer = setTimeout(tick, DETAIL_POLL_MS)
    }
    detailTimer = setTimeout(tick, DETAIL_POLL_MS)
  }

  function stopDetailPolling() {
    polling.value = false
    if (detailTimer) { clearTimeout(detailTimer); detailTimer = null }
  }

  function clearSelection() {
    // SSE 订阅随选择一起释放（P1-A4）：否则离开批次页后连接残留，
    // 后端仍持续推送已不可见批次的事件帧。
    stopBatchEvents()
    stopDetailPolling()
    activeBatch.value = null
    activeSessions.value = []
  }

  async function retryFailed(batchId?: string) {
    const id = batchId ?? activeBatch.value?.id
    if (!id) return
    if (activeBatch.value?.id === id && activeBatch.value) activeBatch.value.failed = 0  // optimistic
    await api.retryFailedSessions(id)
    const detail = await api.getBatch(id)
    // reflect new counts in the list row so the group header updates
    const idx = items.value.findIndex(b => b.id === id)
    if (idx >= 0) items.value[idx] = detail.batch
    if (activeBatch.value?.id === id) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(id)
    }
  }

  // _applyRunningDetail: 停止/继续都把批次推回运行态，统一走「刷新列表行 +
  // 详情 + 恢复轮询」的收尾，避免两处各写一份。
  async function _applyRunningDetail(batchId: string) {
    const detail = await api.getBatch(batchId)
    const idx = items.value.findIndex(b => b.id === batchId)
    if (idx >= 0) items.value[idx] = detail.batch
    if (activeBatch.value?.id === batchId) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(batchId)
    }
    return detail
  }

  async function stopBatch(batchId?: string) {
    const id = batchId ?? activeBatch.value?.id
    if (!id) return
    await api.stopBatch(id)
    await _applyRunningDetail(id)
  }

  async function pauseBatch(batchId?: string) {
    const id = batchId ?? activeBatch.value?.id
    if (!id) return
    await api.pauseBatch(id)
    await _applyRunningDetail(id)
  }

  async function resumeBatch(batchId?: string) {
    const id = batchId ?? activeBatch.value?.id
    if (!id) return
    await api.resumeBatch(id)
    await _applyRunningDetail(id)
  }

  async function createAndSelect(body: Parameters<typeof api.createBatch>[0]) {
    const detail = await api.createBatch(body)
    applyDetail(detail)
    items.value = [detail.batch, ...items.value]
    if (!TERMINAL_STATUSES.has(detail.batch.status)) {
      startDetailPolling(detail.batch.id)
    }
    return detail
  }

  async function removeBatch(id: string, opts: { stop?: boolean } = {}) {
    await api.deleteBatch(id, opts.stop === true)
    items.value = items.value.filter(b => b.id !== id)
    if (activeBatch.value?.id === id) clearSelection()
  }

  async function appendToBatch(id: string, files: { name: string; path: string }[]) {
    const detail = await api.appendBatch(id, files)
    await fetchList()
    if (activeBatch.value?.id === id) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(id)
    }
    return detail
  }

  // 页面后台 / keep-alive 失活统一暂停：停两个轮询，并**关闭两个 SSE**
  // （详情流 + 列表流）。ContentArea 用 <keep-alive> 缓存路由，失活时
  // onUnmounted 不触发——旧实现只停轮询、不关 SSE，离开 AI 页后仍整段占着
  // waitress 线程。恢复时先 refetch 一次再重建轮询/SSE，UI 返回即最新。
  let routeActive = true
  let pausedByHidden = false
  let suspended = false
  let pausedDetailId: string | null = null
  let pausedList = false

  function suspendRealtime() {
    pausedDetailId = activeBatch.value?.id ?? null
    pausedList = listPolling.value
    stopDetailPolling()
    stopBatchEvents()
    stopListPolling()
  }

  async function resumeRealtime() {
    const listWas = pausedList
    const detailId = pausedDetailId
    pausedDetailId = null
    pausedList = false
    if (listWas) {
      await fetchList()
      if (pausedByHidden || !routeActive) return
      startListPolling()
    }
    if (detailId) {
      try {
        const d = await api.getBatch(detailId)
        if (pausedByHidden || !routeActive) return
        applyDetail(d)
        if (!TERMINAL_STATUSES.has(d.batch.status)) {
          startDetailPolling(detailId)
          watchBatchEvents(detailId)
        }
      } catch { /* swallow */ }
    }
  }

  function syncRealtimePause() {
    const shouldPause = pausedByHidden || !routeActive
    if (shouldPause && !suspended) {
      suspended = true
      suspendRealtime()
    } else if (!shouldPause && suspended) {
      suspended = false
      void resumeRealtime()
    }
  }

  function setRouteActive(active: boolean) {
    if (routeActive === active) return
    routeActive = active
    syncRealtimePause()
  }

  function attachVisibilityHandler() {
    if (typeof document === 'undefined') return
    document.addEventListener('visibilitychange', () => {
      pausedByHidden = !!document.hidden
      syncRealtimePause()
    })
  }
  attachVisibilityHandler()

  async function reexecuteChild(batchId: string, sessionId: string) {
    const detail = await api.reexecuteChild(batchId, sessionId)
    // 重新执行=全新一轮（2026-09-29）：服务端已清消息/变更登记/工作区——
    // 会话页若正打开着该子会话，本地内存状态（旧消息气泡/变更/产出/工具
    // 调用）必须同步清空，否则页面继续渲染上一轮残留。
    const { useAiChatStore } = await import('./aiChat')
    useAiChatStore().resetSessionRunState(sessionId)
    const idx = items.value.findIndex(b => b.id === batchId)
    if (idx >= 0) items.value[idx] = detail.batch
    if (activeBatch.value?.id === batchId) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(batchId)
    }
    return detail
  }

  // 人工 continuation（P0 §7.1）：终态批子会话的"发送"走批通道，worker 串行
  // 消费；非终态由后端 409 拦截（composer 对非终态已禁用，这里是兜底）。
  async function continueChild(batchId: string, sessionId: string, prompt: string) {
    const detail = await api.continueChild(batchId, sessionId, prompt)
    const idx = items.value.findIndex(b => b.id === batchId)
    if (idx >= 0) items.value[idx] = detail.batch
    if (activeBatch.value?.id === batchId) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(batchId)
    }
    return detail
  }

  // 单任务继续：只把目标 paused 子任务推回 pending，其余暂停/中断任务不动。
  async function resumeChild(batchId: string, sessionId: string) {
    const detail = await api.resumeChild(batchId, sessionId)
    const idx = items.value.findIndex(b => b.id === batchId)
    if (idx >= 0) items.value[idx] = detail.batch
    if (activeBatch.value?.id === batchId) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(batchId)
    }
    return detail
  }

  async function updateBatchConfig(id: string, body: Parameters<typeof import('@/api/aiChatBatches').updateBatchConfig>[1]) {
    const detail = await api.updateBatchConfig(id, body)
    const idx = items.value.findIndex(b => b.id === id)
    if (idx >= 0) items.value[idx] = detail.batch
    if (activeBatch.value?.id === id) applyDetail(detail)
    return detail
  }

  return {
    items, activeBatch, activeSessions, polling, listPolling,
    fetchList, startListPolling, stopListPolling,
    setRouteActive,
    selectBatch, ensureBatchInList, clearSelection, retryFailed, reexecuteChild,
    resumeChild, continueChild, stopBatch, pauseBatch, resumeBatch,
    createAndSelect, removeBatch, appendToBatch, updateBatchConfig,
  }
})
