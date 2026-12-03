/**
 * excelViewState API — URL/方法/payload 契约测试。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('@/utils/request', () => ({ get: vi.fn(), put: vi.fn() }))

import { get, put } from '@/utils/request'
import { getExcelViewState, saveExcelViewState } from '../excelViewState'

const mockGet = vi.mocked(get)
const mockPut = vi.mocked(put)

beforeEach(() => {
  mockGet.mockReset()
  mockPut.mockReset()
})

describe('excelViewState API', () => {
  it('GET 按 pageId 取格式状态，silent 避免全局报错', async () => {
    mockGet.mockResolvedValue({ state: null, updatedAt: null } as any)
    const resp = await getExcelViewState('page-demo')
    expect(mockGet).toHaveBeenCalledWith(
      '/excel-view-states/page-demo',
      undefined,
      { silent: true, timeout: 5000 }
    )
    expect(resp).toEqual({ state: null, updatedAt: null })
  })

  it('PUT 保存格式叠加层，silent 避免全局报错', async () => {
    mockPut.mockResolvedValue({ success: true, updatedAt: 'x' } as any)
    const state = {
      version: 1 as const,
      styles: {},
      cells: { '1': { '1': 's1' } },
    }
    await saveExcelViewState('page-demo', state)
    expect(mockPut).toHaveBeenCalledWith(
      '/excel-view-states/page-demo',
      { state },
      { silent: true }
    )
  })

  it('pageId 做 URL 编码', async () => {
    mockGet.mockResolvedValue({ state: null, updatedAt: null } as any)
    await getExcelViewState('page-带空格')
    expect(mockGet.mock.calls[0][0]).toBe(
      '/excel-view-states/page-%E5%B8%A6%E7%A9%BA%E6%A0%BC'
    )
  })
})
