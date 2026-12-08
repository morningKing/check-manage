import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/bulkImport', () => ({
  getImportLocks: vi.fn(),
}))

import { getImportLocks } from '@/api/bulkImport'
import { useImportLockStore } from '@/stores/importLock'
import type { ImportLockInfo } from '@/types/bulkImport'

function lock(overrides: Partial<ImportLockInfo> = {}): ImportLockInfo {
  return {
    jobId: 'job-1',
    collection: 'cases',
    branchId: 'main',
    status: 'importing',
    scope: 'collection',
    groupId: null,
    progress: { parsedRows: 10, totalRows: 100, importedRows: 3 },
    ...overrides,
  }
}

describe('useImportLockStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(getImportLocks).mockReset()
  })

  it('lockFor 只命中同集合同分支', () => {
    const store = useImportLockStore()
    store.locks = [lock()]
    store.systemLocked = false
    expect(store.lockFor('cases', 'main')?.jobId).toBe('job-1')
    expect(store.lockFor('cases', 'branch-x')).toBeNull()
    expect(store.lockFor('other', 'main')).toBeNull()
  })

  it('系统独占锁对所有集合生效，且优先于集合锁', () => {
    const store = useImportLockStore()
    store.locks = [
      lock(),
      lock({ jobId: 'sys-1', scope: 'system', collection: 'other' }),
    ]
    store.systemLocked = true
    expect(store.lockFor('cases', 'main')?.jobId).toBe('sys-1')
    expect(store.lockFor('anything', 'any-branch')?.jobId).toBe('sys-1')
    expect(store.isLocked('other')).toBe(true)
  })

  it('refresh 后 hasAnyLock 跟随接口结果', async () => {
    const store = useImportLockStore()
    vi.mocked(getImportLocks).mockResolvedValue({ locks: [], systemLocked: false })
    await store.refresh()
    expect(store.hasAnyLock).toBe(false)

    vi.mocked(getImportLocks).mockResolvedValue({ locks: [lock()], systemLocked: false })
    await store.refresh()
    expect(store.hasAnyLock).toBe(true)
  })

  it('接口失败时保留上一次状态（不打断浏览）', async () => {
    const store = useImportLockStore()
    store.locks = [lock()]
    store.loaded = true
    vi.mocked(getImportLocks).mockRejectedValue(new Error('network'))
    await store.refresh()
    expect(store.locks).toHaveLength(1)
  })
})
