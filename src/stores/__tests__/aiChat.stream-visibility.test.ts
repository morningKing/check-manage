/**
 * SSE 后台暂停/恢复（饱和线修复）：keep-alive 离页/切后台时关闭 EventSource
 * 释放 waitress 线程；恢复时重连并走 runtime-state 对账。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('@/api/aiChat', () => ({
  createSession: vi.fn(),
  listSessions: vi.fn(),
  getRunningSessions: vi.fn(),
  getMessages: vi.fn(),
  getTurns: vi.fn(async () => ({ turns: [] })),
  getRuntimeState: vi.fn(async () => ({
    sessionId: 'sess_1', sessionStatus: 'active', turnStatus: 'idle',
    opencodeSessionId: 'oc_1', lastMessageId: null, error: null,
  })),
  getPendingQuestion: vi.fn(async () => ({ data: null })),
  getPendingPermission: vi.fn(async () => ({ data: null })),
  listFiles: vi.fn(async () => ({ files: [] })),
  getChanges: vi.fn(async () => ({ changes: [], truncated: false, ok: true })),
  getCommands: vi.fn(async () => ({ commands: [], skills: [] })),
  getSessionSkillFit: vi.fn(async () => ({ data: null })),
  createEventStream: vi.fn(() => ({ close: vi.fn() })),
}))

import { useAiChatStore } from '../aiChat'
import * as api from '@/api/aiChat'

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
})

async function openFixture() {
  vi.mocked(api.createSession).mockResolvedValue({
    id: 'sess_1', title: '新会话', workspacePath: '/ws',
  })
  vi.mocked(api.getMessages).mockResolvedValue({ messages: [] })
  const close = vi.fn()
  let handlers: any
  vi.mocked(api.createEventStream).mockImplementation((_id, h) => {
    handlers = h
    return { close }
  })
  const store = useAiChatStore()
  await store.startNewSession()
  return { store, close, getHandlers: () => handlers }
}

describe('aiChat store SSE suspend/resume', () => {
  it('suspendStream closes the stream and resumeStream reconnects with sync', async () => {
    const { store, close, getHandlers } = await openFixture()
    expect(api.createEventStream).toHaveBeenCalledTimes(1)
    expect(store.streamSid).toBe('sess_1')

    store.suspendStream()
    expect(close).toHaveBeenCalledTimes(1)
    expect(store.streamSid).toBeNull()
    expect(store.streamSuspended).toBe(true)

    store.resumeStream()
    expect(store.streamSuspended).toBe(false)
    expect(store.streamSid).toBe('sess_1')
    expect(api.createEventStream).toHaveBeenCalledTimes(2)
    // 恢复时以 reconnecting 打开：onStatus('open') 必须触发 runtime-state 对账
    expect(store.streamStatus['sess_1']).toBe('reconnecting')
    getHandlers().onStatus('open')
    await Promise.resolve()
    await Promise.resolve()
    expect(api.getRuntimeState).toHaveBeenCalledWith('sess_1')
  })

  it('suspendStream is a no-op when no stream is open', () => {
    const store = useAiChatStore()
    store.suspendStream()
    expect(store.streamSuspended).toBe(false)
    store.resumeStream()  // also no-op
    expect(api.createEventStream).not.toHaveBeenCalled()
  })

  it('_beginTurn reopens a suspended stream for the active session', async () => {
    const { store } = await openFixture()
    store.suspendStream()
    expect(store.streamSuspended).toBe(true)
    const before = vi.mocked(api.createEventStream).mock.calls.length
    store._beginTurn('sess_1')
    expect(store.streamSuspended).toBe(false)
    expect(vi.mocked(api.createEventStream).mock.calls.length).toBe(before + 1)
    expect(store.streaming['sess_1']).toBe(true)
  })
})
