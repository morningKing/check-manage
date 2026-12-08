/**
 * 服务端导入锁状态（M3）。
 *
 * 数据页 / 全局横幅据此展示「只读」提示。锁的权威判定在后端（写入口返回
 * 423），这里只是 UX：轮询 `/importLocks`（有锁时 4s、空闲 20s）。
 * 轮询失败静默——锁状态异常不应打断正常浏览。
 */
import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { getImportLocks } from '@/api/bulkImport'
import type { ImportLockInfo } from '@/types/bulkImport'

const POLL_ACTIVE_MS = 4000
const POLL_IDLE_MS = 20000

export const useImportLockStore = defineStore('importLock', () => {
  const locks = ref<ImportLockInfo[]>([])
  const systemLocked = ref(false)
  const loaded = ref(false)

  let timer: ReturnType<typeof setTimeout> | null = null
  let running = false

  const hasAnyLock = computed(() => systemLocked.value || locks.value.length > 0)

  async function refresh(): Promise<void> {
    try {
      const res = await getImportLocks()
      locks.value = res.locks || []
      systemLocked.value = !!res.systemLocked
      loaded.value = true
    } catch {
      // 锁状态是辅助信息，失败时保留上一次结果
    }
  }

  function schedule(): void {
    if (!running) return
    if (timer) clearTimeout(timer)
    const delay = hasAnyLock.value ? POLL_ACTIVE_MS : POLL_IDLE_MS
    timer = setTimeout(async () => {
      await refresh()
      schedule()
    }, delay)
  }

  /** AppLayout 挂载时启动（整个登录态生命周期只跑一份） */
  function start(): void {
    if (running) return
    running = true
    refresh().finally(schedule)
  }

  function stop(): void {
    running = false
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
  }

  /** 返回阻塞该数据页的锁（全局独占优先），没有则 null */
  function lockFor(collection: string, branchId = 'main'): ImportLockInfo | null {
    if (systemLocked.value) {
      return locks.value.find(l => l.scope === 'system') || null
    }
    return locks.value.find(
      l => l.scope === 'collection' && l.collection === collection && l.branchId === branchId,
    ) || null
  }

  function isLocked(collection: string, branchId = 'main'): boolean {
    return !!lockFor(collection, branchId)
  }

  return { locks, systemLocked, loaded, hasAnyLock, refresh, start, stop, lockFor, isLocked }
})
