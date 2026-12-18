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
const LIST_REFRESH_DEBOUNCE_MS = 3000
// 批事件到达后合并为一次详情拉取：worker 一轮可能连续落多条 child.* 事件，
// 原先逐帧 getBatch（全子会话列表 + 每行门禁统计）会让详情数组被反复替换、
// BatchGroup 整表重渲染。300ms 覆盖同一小批事件，同时保持秒级可见性。
const DETAIL_EVENT_DEBOUNCE_MS = 300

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
    if (JSON.stringify(rows) !== JSON.stringify(items.value)) {
      items.value = rows
    }
    syncEventSubscription()
  }

  function startListPolling() {
    if (listPolling.value) return
    listPolling.value = true
    const tick = async () => {
      if (!listPolling.value) return
      try { await fetchList() } catch { /* swallow during polling */ }
      if (!listPolling.value) return
      // 每轮 tick 后按最新列表刷新订阅（当页非终态集合会变化）
      syncEventSubscription()
      listTimer = setTimeout(tick, LIST_POLL_MS)
    }
    listTimer = setTimeout(tick, LIST_POLL_MS)
  }

  function stopListPolling() {
    listPolling.value = false
    if (listTimer) { clearTimeout(listTimer); listTimer = null }
    clearListRefreshTimer()
    syncEventSubscription()
  }

  // 批任务 SSE 合并（列表级 P3-M11 + 选中批详情）：两者订阅的都是同一
  // /ai/chat/batches/events 端点，选中批次多数时候就在列表前 20 个非终态
  // 集合内。原先各开一条 EventSource（每个页签 2 条批 SSE + 1 条聊天 SSE），
  // 合并后每个页签只占 1 条批 SSE 线程，事件再分别走列表防抖与详情去抖。
  let batchES: BatchEventStream | null = null
  let batchESIds: string[] = []
  let batchESListIds: string[] = []
  let detailStreamId: string | null = null
  let listRefreshTimer: ReturnType<typeof setTimeout> | null = null
  let detailRefreshTimer: ReturnType<typeof setTimeout> | null = null
  let pendingDetailRefreshId: string | null = null

  function syncEventSubscription() {
    const listIds = listPolling.value
      ? items.value
          .filter(b => !TERMINAL_STATUSES.has(b.status))
          .map(b => b.id)
          .slice(0, 20)
      : []
    const ids: string[] = []
    if (detailStreamId) ids.push(detailStreamId)
    for (const id of listIds) {
      if (ids.length >= 20) break
      if (!ids.includes(id)) ids.push(id)
    }
    ids.sort()
    const unchanged = batchES !== null
      && ids.length === batchESIds.length
      && ids.every((id, i) => id === batchESIds[i])
    batchESListIds = listIds
    if (unchanged) return
    batchES?.close()
    batchES = null
    batchESIds = ids
    if (!ids.length) return
    try {
      batchES = new BatchEventStream(ids, {
        onEvent: (bid) => {
          if (detailStreamId && bid === detailStreamId) scheduleDetailRefresh(bid)
          if (listPolling.value && batchESListIds.includes(bid)) scheduleListRefresh()
        },
        onDone: (bid) => {
          if (detailStreamId && bid === detailStreamId) {
            cancelPendingDetailRefresh()
            void _applyRunningDetail(bid)
          }
          if (listPolling.value && batchESListIds.includes(bid)) scheduleListRefresh()
        },
        onError: () => { /* 降级轮询已在运行 */ },
      })
      batchES.open()
    } catch {
      // SSE 不可用（如非浏览器环境/被拦截）→ 既有轮询兜底
      batchES = null
      batchESIds = []
      batchESListIds = []
    }
  }

  function scheduleListRefresh() {
    if (listRefreshTimer) return
    listRefreshTimer = setTimeout(async () => {
      listRefreshTimer = null
      try { await fetchList() } catch { /* swallow */ }
    }, LIST_REFRESH_DEBOUNCE_MS)
  }

  function clearListRefreshTimer() {
    if (listRefreshTimer) { clearTimeout(listRefreshTimer); listRefreshTimer = null }
  }

  function scheduleDetailRefresh(batchId: string) {
    pendingDetailRefreshId = batchId
    if (detailRefreshTimer) return
    detailRefreshTimer = setTimeout(() => {
      detailRefreshTimer = null
      const bid = pendingDetailRefreshId
      pendingDetailRefreshId = null
      if (bid) void _applyRunningDetail(bid)
    }, DETAIL_EVENT_DEBOUNCE_MS)
  }

  function cancelPendingDetailRefresh() {
    if (detailRefreshTimer) { clearTimeout(detailRefreshTimer); detailRefreshTimer = null }
    pendingDetailRefreshId = null
  }

  async function selectBatch(id: string) {
    cancelPendingDetailRefresh()
    const detail = await api.getBatch(id)
    applyDetail(detail)
    if (!TERMINAL_STATUSES.has(detail.batch.status)) {
      startDetailPolling(id)
      watchBatchEvents(id)
    } else {
      stopBatchEvents()
      stopDetailPolling()
    }
  }

  function watchBatchEvents(batchId: string) {
    detailStreamId = batchId
    syncEventSubscription()
  }

  function stopBatchEvents() {
    detailStreamId = null
    cancelPendingDetailRefresh()
    syncEventSubscription()
  }

  // 搜索结果直开（批任务搜索 Spec §8.2）：命中的子会话所属批次可能不在当前
  // 列表分页里，先按 id 拉详情把批次补进列表（分组头可见、可展开），再走
  // 常规 selectBatch。不依赖批次已存在于 items。
  async function ensureBatchInList(id: string) {
    if (items.value.some(b => b.id === id)) return
    const detail = await api.getBatch(id)
    items.value = [detail.batch, ...items.value.filter(b => b.id !== id)]
    syncEventSubscription()
  }

  function sameSessionRow(a: AiChatBatchSession, b: AiChatBatchSession): boolean {
    return a.id === b.id && a.status === b.status && a.batch_seq === b.batch_seq
      && a.batch_input_file === b.batch_input_file
      && a.opencode_session_id === b.opencode_session_id
      && a.error_message === b.error_message
      && a.last_message_preview === b.last_message_preview
      && (a.model ?? null) === (b.model ?? null)
      && (a.gate_failed ?? 0) === (b.gate_failed ?? 0)
      && (a.gate_passed ?? 0) === (b.gate_passed ?? 0)
  }

  // 增量合并：未变化的行/数组保持旧引用，Vue 不会因为每 5s 一次轮询把整批
  // 子会话行重新挂载；只有真正变化的子任务行触发更新。
  function mergeSessions(
    prev: AiChatBatchSession[], next: AiChatBatchSession[],
  ): AiChatBatchSession[] {
    if (prev.length !== next.length) return next
    let changed = false
    const merged = next.map((row, i) => {
      const old = prev[i]
      if (old && sameSessionRow(old, row)) return old
      changed = true
      return row
    })
    return changed ? merged : prev
  }

  function applyDetail(detail: AiChatBatchDetail) {
    const curBatch = activeBatch.value
    if (!curBatch || curBatch.id !== detail.batch.id
        || JSON.stringify(curBatch) !== JSON.stringify(detail.batch)) {
      activeBatch.value = detail.batch
    }
    activeSessions.value = mergeSessions(activeSessions.value, detail.sessions)
    if (TERMINAL_STATUSES.has(detail.batch.status)
        && detailStreamId === detail.batch.id) {
      detailStreamId = null
      stopDetailPolling()
      syncEventSubscription()
    }
  }

  function updateListItem(batchId: string, batch: AiChatBatch) {
    const idx = items.value.findIndex(b => b.id === batchId)
    if (idx < 0) return
    if (JSON.stringify(items.value[idx]) === JSON.stringify(batch)) return
    items.value[idx] = batch
  }

  function startDetailPolling(id: string) {
    stopDetailPolling()
    polling.value = true
    const tick = async () => {
      if (!polling.value) return
      try {
        const detail = await api.getBatch(id)
        if (activeBatch.value?.id !== id) return
        applyDetail(detail)
        if (TERMINAL_STATUSES.has(detail.batch.status)) {
          stopDetailPolling()
          return
        }
      } catch { /* swallow */ }
      if (!polling.value) return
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
    updateListItem(id, detail.batch)
    if (activeBatch.value?.id === id) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(id)
    }
  }

  // _applyRunningDetail: 停止/继续都把批次推回运行态，统一走「刷新列表行 +
  // 详情 + 恢复轮询」的收尾，避免两处各写一份。
  async function _applyRunningDetail(batchId: string) {
    const detail = await api.getBatch(batchId)
    updateListItem(batchId, detail.batch)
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
    else syncEventSubscription()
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
    updateListItem(batchId, detail.batch)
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
    updateListItem(batchId, detail.batch)
    if (activeBatch.value?.id === batchId) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(batchId)
    }
    return detail
  }

  // 单任务继续：只把目标 paused 子任务推回 pending，其余暂停/中断任务不动。
  async function resumeChild(batchId: string, sessionId: string) {
    const detail = await api.resumeChild(batchId, sessionId)
    updateListItem(batchId, detail.batch)
    if (activeBatch.value?.id === batchId) {
      applyDetail(detail)
      if (!TERMINAL_STATUSES.has(detail.batch.status)) startDetailPolling(batchId)
    }
    return detail
  }

  async function updateBatchConfig(id: string, body: Parameters<typeof import('@/api/aiChatBatches').updateBatchConfig>[1]) {
    const detail = await api.updateBatchConfig(id, body)
    updateListItem(id, detail.batch)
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
